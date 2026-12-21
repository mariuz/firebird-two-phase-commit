"""What two-phase commit costs, with pyfirebirdsql. Bench.java does the same with Jaybird.

    python bench.py [--seconds 3] [--rounds 3] [--json file]

One client moves money between random accounts, in a loop, in five ways:

    one_db          both accounts in one database, ordinary commit
    one_db_tpc      the same with two-phase commit
    two_db          one account in each database, two ordinary commits: NOT atomic
    two_db_tpc      the same with two-phase commit
    two_db_tpc_log  and with the decision log: what transfer.py does
"""
import argparse
import json
import platform
import random
import statistics
import time

import firebirdsql

from banks import FORMAT_ID, connect

SCENARIOS = ('one_db', 'one_db_tpc', 'two_db', 'two_db_tpc', 'two_db_tpc_log')
UPDATE = 'update accounts set balance = balance + ? where id = ?'


class Bench:
    def __init__(self, accounts):
        self.accounts = accounts
        self.a, self.b, self.log = connect('bank_a'), connect('bank_b'), connect('bank_a')
        self.counter = 0
        self.run_id = '%x' % random.getrandbits(48)
        self.cur, self.update = {}, {}
        for con in (self.a, self.b):
            self.cur[con] = con.cursor()
            self.update[con] = self.cur[con].prep(UPDATE)
            con.commit()
        self.log_cur, self.log_cur2 = self.log.cursor(), self.log.cursor()
        self.log_insert = self.log_cur.prep('insert into tpc_decisions (gtrid) values (?)')
        self.log_delete = self.log_cur2.prep('delete from tpc_decisions where gtrid = ?')
        self.log.commit()

    def transfer(self, scenario):
        """One transfer; returns the time each part of it took, in seconds."""
        # in either direction, so that no account runs dry
        amount = random.choice((-1, 1)) * random.randint(1, 5)
        first, second = random.sample(range(1, self.accounts + 1), 2)
        cons = [self.a] if scenario.startswith('one_db') else [self.a, self.b]
        other = cons[-1]
        tpc = '_tpc' in scenario
        t0 = time.perf_counter()
        if tpc:
            self.counter += 1
            gtrid = '%s-%d' % (self.run_id, self.counter)
            for i, con in enumerate(cons):
                con.tpc_begin((FORMAT_ID, gtrid, 'bank_%d' % i))
        self.cur[self.a].execute(self.update[self.a], (-amount, first))
        self.cur[other].execute(self.update[other], (amount, second))
        t1 = time.perf_counter()
        if not tpc:
            for con in cons:
                con.commit()
            return {'work': t1 - t0, 'commit': time.perf_counter() - t1}
        for con in cons:
            con.tpc_prepare()
        t2 = time.perf_counter()
        log = scenario.endswith('_log')
        if log:
            self.log_cur.execute(self.log_insert, (gtrid,))
            self.log.commit()
        t3 = time.perf_counter()
        for con in cons:
            con.tpc_commit()
        t4 = time.perf_counter()
        parts = {'work': t1 - t0, 'prepare': t2 - t1, 'commit': t4 - t3}
        if log:
            self.log_cur2.execute(self.log_delete, (gtrid,))
            self.log.commit()
            parts['log'] = (t3 - t2) + (time.perf_counter() - t4)
        return parts

    def run(self, scenario, seconds):
        samples = []
        start = time.perf_counter()
        while time.perf_counter() - start < seconds:
            samples.append(self.transfer(scenario))
        return samples, time.perf_counter() - start

    def total(self):
        """All the money there is: transfers must not change it."""
        total = 0
        for con in (self.a, self.b):
            cur = con.cursor()
            cur.execute('select sum(balance) from accounts')
            total += int(cur.fetchone()[0])
            cur.close()
            con.commit()
        return total

    def server(self):
        cur = self.a.cursor()
        cur.execute("select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database")
        version = cur.fetchone()[0]
        cur.close()
        self.a.commit()
        return version


def summary(runs):
    ms = sorted(sum(s.values()) * 1000 for samples, _ in runs for s in samples)
    parts = {}
    for samples, _ in runs:
        for s in samples:
            for name, value in s.items():
                parts.setdefault(name, []).append(value * 1000)
    return {
        'per_second': round(statistics.median(len(samples) / elapsed for samples, elapsed in runs), 1),
        'median_ms': round(statistics.median(ms), 3),
        'p95_ms': round(ms[int(len(ms) * 0.95)], 3),
        'parts_ms': {name: round(statistics.median(v), 3) for name, v in parts.items()},
        'transfers': len(ms),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--seconds', type=float, default=3, help='per scenario and round')
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--accounts', type=int, default=100)
    parser.add_argument('--json')
    args = parser.parse_args()

    bench = Bench(args.accounts)
    before = bench.total()
    for scenario in SCENARIOS:                      # warm up
        bench.run(scenario, min(1, args.seconds))
    runs = {scenario: [] for scenario in SCENARIOS}
    for _ in range(args.rounds):                    # interleaved, so that a slow moment hits them all
        for scenario in SCENARIOS:
            runs[scenario].append(bench.run(scenario, args.seconds))
    if bench.total() != before:
        raise SystemExit('the total balance changed: %d -> %d' % (before, bench.total()))

    result = {
        'driver': 'pyfirebirdsql', 'version': firebirdsql.__version__,
        'runtime': 'Python ' + platform.python_version(), 'server': bench.server(),
        'seconds': args.seconds, 'rounds': args.rounds,
        'scenarios': {scenario: summary(r) for scenario, r in runs.items()},
    }
    for scenario, r in result['scenarios'].items():
        print('%-15s %8.1f/s  median %7.3f ms  p95 %7.3f ms  %s' % (
            scenario, r['per_second'], r['median_ms'], r['p95_ms'], r['parts_ms']))
    if args.json:
        with open(args.json, 'w') as f:
            json.dump(result, f, indent=1)


if __name__ == '__main__':
    main()
