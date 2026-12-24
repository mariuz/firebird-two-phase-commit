"""What two-phase commit costs, with pyfirebirdsql or, if DRIVER=firebird-driver is
in the environment, with that. Bench.java does the same with Jaybird.

    python bench.py [--scenarios a,b] [--clients 1] [--seconds 3] [--rounds 3]
                    [--shared N] [--rows N] [--json file]
    python bench.py --recovery <number of transfers> [--json file]

Each client moves money between accounts of its own, in a loop, in these ways:

    one_db                   both accounts in one database, ordinary commit
    one_db_tpc               the same with two-phase commit
    two_db                   one account in each database, two ordinary commits: NOT atomic
    two_db_tpc               the same with two-phase commit
    two_db_tpc_log           and with the decision log: what transfer.py does
    two_db_tpc_log_parallel  prepare and commit both databases at the same time
    two_db_tpc_log_batch     delete the old decisions 100 at a time
    two_db_tpc_log_both      in parallel and in batches

Each client has accounts of its own, unless --shared N: then all of them use the
first N, and wait for each other's rows. A transfer that fails, because Firebird
found an update conflict or a deadlock, is rolled back and made again; the
summary counts these conflicts. --rows N makes larger transactions: each
transfer changes N accounts in each database instead of one.

--recovery leaves transactions in limbo in both databases, every other one of
them decided, and measures how long recover() of transfer.py takes. It needs as
many accounts as transfers. ../benchmark.py runs all of this for both drivers.
"""
import argparse
import contextlib
import io
import json
import multiprocessing
import os
import platform
import random
import statistics
import sys
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from importlib.metadata import version

import firebirdsql
from firebirdsql.fbcore import Cursor, Transaction

import transfer
from banks import DATABASES, DRIVER, ERRORS, FORMAT_ID, NATIVE, connect

if NATIVE:
    from native import client_version

SCENARIOS = ('one_db', 'one_db_tpc', 'two_db', 'two_db_tpc', 'two_db_tpc_log',
             'two_db_tpc_log_parallel', 'two_db_tpc_log_batch', 'two_db_tpc_log_both')
PARTS = ('work', 'prepare', 'log', 'commit')
UPDATE = 'update accounts set balance = balance + ? where id = ?'
BATCH = 100


class Conflict(Exception):
    """An update failed: another client changed the same row."""


class NoRow(Exception):
    """An update ended without an error but changed no row. A server bug: Firebird
    4.0.7 and 5.0.4 do it with snapshot transactions and two-phase commit, see
    "Firebird versions" in docs/benchmark.md. Treated like a conflict, so that
    the transfer is rolled back and made again rather than committed half."""


class Bench:
    """One client."""
    def __init__(self, accounts, rows=1):
        self.accounts = accounts
        self.rows = rows
        self.conflicts = 0
        self.a, self.b, self.log = connect('bank_a'), connect('bank_b'), connect('bank_a')
        self.counter = 0
        self.decisions = 0                      # not deleted yet
        self.run_id = uuid.uuid4().hex
        self.cur, self.update = {}, {}
        for con in (self.a, self.b):
            self.cur[con] = con.cursor()
            self.update[con] = self.cur[con].prep(UPDATE)
            con.commit()
        self.log_cur, self.log_cur2, self.log_cur3 = (self.log.cursor() for _ in range(3))
        self.log_insert = self.log_cur.prep('insert into tpc_decisions (gtrid) values (?)')
        self.log_delete = self.log_cur2.prep('delete from tpc_decisions where gtrid = ?')
        # All decisions of this client. Its earlier transfers are complete, so
        # none of them is needed any more.
        self.log_delete_all = self.log_cur3.prep('delete from tpc_decisions where gtrid starting with ?')
        self.log.commit()
        self.helper = ThreadPoolExecutor(1)

    def close(self):
        self.helper.shutdown()
        for con in (self.a, self.b, self.log):
            con.close()

    def each(self, cons, action, parallel):
        """Do something with every connection, one after the other or at the same time."""
        if not parallel:
            for con in cons:
                action(con)
            return
        other = self.helper.submit(action, cons[1])
        try:
            action(cons[0])
        finally:
            other.result()

    def delete_decisions(self):
        if self.decisions:
            self.log_cur3.execute(self.log_delete_all, (self.run_id,))
            self.log.commit()
            self.decisions = 0

    def transfer(self, scenario):
        """One transfer, made again after a conflict; returns the time each of PARTS
        took, in seconds, the failed tries included in 'work'."""
        t0 = time.perf_counter()
        while True:
            try:
                parts = self.try_transfer(scenario)
            except Conflict as e:
                if isinstance(e.__cause__, NoRow):
                    print('warning: %s' % e.__cause__, file=sys.stderr, flush=True)
                self.conflicts += 1
                self.roll_back(scenario)
                continue
            return (parts[0] + (time.perf_counter() - t0 - sum(p for p in parts if p is not None)),) + parts[1:]

    def roll_back(self, scenario):
        """After a conflict. An error here ends the run: going on could commit
        what was meant to be rolled back."""
        for con in [self.a] if scenario.startswith('one_db') else [self.a, self.b]:
            if '_tpc' in scenario:
                con.tpc_rollback()
            else:
                con.rollback()

    def add(self, con, account, amount):
        cur = self.cur[con]
        cur.execute(self.update[con], (amount, account))
        if cur.rowcount != 1:
            raise NoRow('the update of account %d changed %s rows without an error' % (account, cur.rowcount))

    def try_transfer(self, scenario):
        # in either direction, so that no account runs dry. In the order of the
        # accounts, so that two transfers cannot wait for each other in one database.
        amount = random.choice((-1, 1)) * random.randint(1, 5)
        if self.rows == 1:
            firsts, seconds = random.sample(self.accounts, 2)
            firsts, seconds = [firsts], [seconds]
        else:
            firsts, seconds = (sorted(random.sample(self.accounts, self.rows)) for _ in range(2))
        cons = [self.a] if scenario.startswith('one_db') else [self.a, self.b]
        other = cons[-1]
        tpc = '_tpc' in scenario
        t0 = time.perf_counter()
        if tpc:
            self.counter += 1
            gtrid = '%s-%d' % (self.run_id, self.counter)
            for i, con in enumerate(cons):
                con.tpc_begin((FORMAT_ID, gtrid, 'bank_%d' % i))
        try:
            for first in firsts:
                self.add(self.a, first, -amount)
            for second in seconds:
                self.add(other, second, amount)
        except (NoRow,) + ERRORS as e:
            # Only here: an error in the two phases is no conflict, and must not be hidden
            raise Conflict() from e
        t1 = time.perf_counter()
        if not tpc:
            for con in cons:
                con.commit()
            return t1 - t0, None, None, time.perf_counter() - t1
        parallel = scenario.endswith(('_parallel', '_both'))
        self.each(cons, lambda con: con.tpc_prepare(), parallel)
        t2 = time.perf_counter()
        log = '_log' in scenario
        if log:
            self.log_cur.execute(self.log_insert, (gtrid,))
            self.log.commit()
        t3 = time.perf_counter()
        self.each(cons, lambda con: con.tpc_commit(), parallel)
        t4 = time.perf_counter()
        if not log:
            return t1 - t0, t2 - t1, None, t4 - t3
        if scenario.endswith(('_batch', '_both')):
            self.decisions += 1
            if self.decisions == BATCH:
                self.delete_decisions()
        else:
            self.log_cur2.execute(self.log_delete, (gtrid,))
            self.log.commit()
        return t1 - t0, t2 - t1, (t3 - t2) + (time.perf_counter() - t4), t4 - t3

    def run(self, scenario, seconds):
        samples = []
        start = time.perf_counter()
        while time.perf_counter() - start < seconds:
            samples.append(self.transfer(scenario))
        self.delete_decisions()
        conflicts, self.conflicts = self.conflicts, 0
        return samples, time.perf_counter() - start, conflicts


def set_barrier(b):
    global barrier
    barrier = b


def client(accounts, scenarios, seconds, rounds, rows, check_total=None, first=False):
    """A process of its own for each client: threads would share one interpreter
    lock and measure that. All clients do the same scenario at the same time.
    With check_total, the total balance, the first client checks it after each
    scenario, so that a change can be traced to it."""
    try:
        bench = Bench(accounts, rows)
        runs = {scenario: [] for scenario in scenarios}
        for scenario in scenarios:                      # warm up
            barrier.wait(120)
            bench.run(scenario, min(1, seconds))
        for _ in range(rounds):                         # interleaved, so that a slow moment hits them all
            for scenario in scenarios:
                barrier.wait(120)
                runs[scenario].append(bench.run(scenario, seconds))
                if check_total is not None:
                    barrier.wait(120)                   # all of them are done with it
                    if first and total() != check_total:
                        raise SystemExit('the total balance changed in %s: %d -> %d' % (
                            scenario, check_total, total()))
                    barrier.wait(120)
        bench.close()
        return runs
    except Exception:
        barrier.abort()                                 # do not let the others wait
        raise


def query(bank, sql):
    con = connect(bank)
    try:
        cur = con.cursor()
        cur.execute(sql)
        return cur.fetchone()[0]
    finally:
        con.close()


def total():
    """All the money there is: transfers must not change it."""
    return sum(int(query(bank, 'select sum(balance) from accounts')) for bank in ('bank_a', 'bank_b'))


def summary(clients, scenario):
    """`clients` has the runs of each client, one for every round."""
    runs = [c[scenario] for c in clients]
    rates = [sum(len(samples) / elapsed for samples, elapsed, _ in one_round) for one_round in zip(*runs)]
    samples = [s for r in runs for one, _, _ in r for s in one]
    ms = sorted(sum(v for v in s if v is not None) * 1000 for s in samples)
    return {
        'per_second': round(statistics.median(rates), 1),
        'median_ms': round(statistics.median(ms), 3),
        'p95_ms': round(ms[int(len(ms) * 0.95)], 3),
        # The mean, not the median: deleting a batch is rare and slow
        'parts_ms': {name: round(statistics.fmean(s[i] for s in samples) * 1000, 3)
                     for i, name in enumerate(PARTS) if samples[0][i] is not None},
        'transfers': len(ms),
        'conflicts': sum(conflicts for r in runs for _, _, conflicts in r),
    }


def bench_transfers(args):
    scenarios = args.scenarios.split(',')
    unknown = set(scenarios) - set(SCENARIOS)
    if unknown:
        raise SystemExit('no such scenario: ' + ', '.join(unknown))
    size = args.accounts // args.clients
    if args.shared:
        ranges = [range(1, args.shared + 1)] * args.clients
    else:
        ranges = [range(i * size + 1, (i + 1) * size + 1) for i in range(args.clients)]
    if args.rows > len(ranges[0]):
        raise SystemExit('--rows %d needs as many accounts for each client' % args.rows)
    before = total()
    context = multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(args.clients, context, set_barrier, (context.Barrier(args.clients),)) as pool:
        futures = [pool.submit(client, accounts, scenarios, args.seconds, args.rounds, args.rows,
                               before if args.shared else None, i == 0)
                   for i, accounts in enumerate(ranges)]
        clients = [f.result() for f in futures]
    if total() != before:
        raise SystemExit('the total balance changed: %d -> %d' % (before, total()))
    result = {'clients': args.clients, 'seconds': args.seconds, 'rounds': args.rounds,
              'shared': args.shared, 'rows': args.rows,
              'scenarios': {scenario: summary(clients, scenario) for scenario in scenarios}}
    for scenario, r in result['scenarios'].items():
        print('%-24s %8.1f/s  median %7.3f ms  p95 %7.3f ms  %s  %d conflicts' % (
            scenario, r['per_second'], r['median_ms'], r['p95_ms'], r['parts_ms'], r['conflicts']))
    return result


def new_transaction(con):
    """There can be many of them on one connection, in both drivers."""
    if NATIVE:
        transaction = con.transaction()
        return transaction, transaction.cursor
    transaction = Transaction(con)
    return transaction, lambda: Cursor(transaction)


def leave_in_limbo(count):
    cons = {bank: connect(bank) for bank in ('bank_a', 'bank_b')}
    log = transfer.DecisionLog()
    for i in range(count):
        gtrid = str(uuid.uuid4())
        for bank, amount in (('bank_a', -1), ('bank_b', 1)):
            transaction, cursor = new_transaction(cons[bank])
            transaction.tpc_begin((FORMAT_ID, gtrid, bank))
            cur = cursor()
            cur.execute(UPDATE, (amount, i + 1))
            cur.close()
            transaction.tpc_prepare()
        if i % 2 == 0:
            log.commit_decided(gtrid)
    os._exit(0)                         # a crash: nothing is closed


def bench_recovery(count):
    before = total()
    process = multiprocessing.get_context('spawn').Process(target=leave_in_limbo, args=(count,))
    process.start()
    process.join()
    if process.exitcode:
        raise SystemExit('could not prepare the transactions')
    time.sleep(1)                       # let the server notice

    with contextlib.redirect_stdout(io.StringIO()):
        start = time.perf_counter()
        log = transfer.DecisionLog()
        banks, problems = transfer.recover(log)
        seconds = time.perf_counter() - start
    for con in banks.values():
        con.close()
    log.close()
    left = sum(query(bank, 'select count(*) from rdb$transactions where rdb$transaction_state = 1') for bank in DATABASES)
    if problems or left or total() != before:
        raise SystemExit('recovery failed: %s, %d left in limbo' % (problems, left))
    print('recovery of %d transfers: %.3f s, %.2f ms each' % (count, seconds, seconds * 1000 / count))
    return {'transfers': count, 'recovery_seconds': round(seconds, 4)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--scenarios', default=','.join(SCENARIOS), help='separated by commas')
    parser.add_argument('--clients', type=int, default=1)
    parser.add_argument('--seconds', type=float, default=3, help='per scenario and round')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--accounts', type=int, default=100)
    parser.add_argument('--shared', type=int, default=0, metavar='N', help='all clients use the first N accounts')
    parser.add_argument('--rows', type=int, default=1, metavar='N', help='accounts changed in each database')
    parser.add_argument('--recovery', type=int, metavar='N')
    parser.add_argument('--json')
    args = parser.parse_args()
    result = {
        'driver': DRIVER, 'version': version('firebird-driver') if NATIVE else firebirdsql.__version__,
        'runtime': 'Python ' + platform.python_version() + (' and fbclient ' + client_version() if NATIVE else ''),
        'server': query('bank_a', "select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database"),
    }
    result.update(bench_recovery(args.recovery) if args.recovery else bench_transfers(args))
    if args.json:
        with open(args.json, 'w') as f:
            json.dump(result, f, indent=1)


if __name__ == '__main__':
    main()
