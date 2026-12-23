"""All drivers against the same databases: `python -m unittest discover tests -v`.

Needs the servers of compose.yaml and java/target/demo.jar. The tests reset the
tables of the demo. firebird-driver is left out if it finds no client library.
"""
import itertools
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'python'))

import firebirdsql                              # noqa: E402
import init                                     # noqa: E402
from banks import DATABASES, FORMAT_ID, connect # noqa: E402

JAR = str(ROOT / 'java' / 'target' / 'demo.jar')
PROGRAMS = {
    ('python', 'tool'): [sys.executable, str(ROOT / 'python' / 'tool.py')],
    ('java', 'tool'): ['java', '-cp', JAR, 'demo.Tool'],
    ('python', 'transfer'): [sys.executable, str(ROOT / 'python' / 'transfer.py')],
    ('java', 'transfer'): ['java', '-cp', JAR, 'demo.Transfer'],
}
# The same Python programs, but with firebird-driver
PROGRAMS['native', 'tool'] = PROGRAMS['python', 'tool']
PROGRAMS['native', 'transfer'] = PROGRAMS['python', 'transfer']
SIDES = ('python', 'native', 'java')
try:
    import native
    print('firebird-driver with fbclient', native.client_version(), file=sys.stderr)
except Exception as e:
    SIDES = ('python', 'java')
    print('firebird-driver is not tested: %s' % e, file=sys.stderr)
PAIRS = tuple(itertools.permutations(SIDES, 2))
# transfer_aio.py takes part where a whole transfer is made
PROGRAMS['aio', 'transfer'] = [sys.executable, str(ROOT / 'python' / 'transfer_aio.py')]
TRANSFER_SIDES = SIDES + ('aio',)
NARAYANA = ['java', '-cp', JAR, 'demo.NarayanaTransfer']
PROGRAMS['python', 'outbox'] = [sys.executable, str(ROOT / 'python' / 'outbox.py')]
PROGRAMS['native', 'outbox'] = PROGRAMS['python', 'outbox']
OUTBOX_SIDES = tuple(side for side in SIDES if side != 'java')
PROGRAMS['native', 'dtc'] = [sys.executable, str(ROOT / 'python' / 'dtc.py')]


def environment(side, env=None):
    driver = 'firebird-driver' if side == 'native' else 'pyfirebirdsql'
    return dict(os.environ, DRIVER=driver, **(env or {}))


def run(side, program, *args, ok=True, env=None):
    p = subprocess.run(PROGRAMS[side, program] + [str(a) for a in args],
                       capture_output=True, text=True, encoding='utf-8', timeout=60, stdin=subprocess.DEVNULL,
                       env=environment(side, env))
    if ok and p.returncode != 0:
        raise AssertionError('%s %s %s failed:\n%s%s' % (side, program, args, p.stdout, p.stderr))
    return p


def query(bank, sql):
    con = connect(bank)
    try:
        cur = con.cursor()
        cur.execute(sql)
        return [tuple(row) for row in cur.fetchall()]
    finally:
        con.close()


def in_limbo(bank):
    """What the server says, without the recovery of any driver."""
    return [bytes(row[0]) for row in query(
        bank, 'select rdb$transaction_description from rdb$transactions where rdb$transaction_state = 1')]


def balances(account=1):
    return tuple(query(bank, 'select balance from accounts where id = %d' % account)[0][0]
                 for bank in ('bank_a', 'bank_b'))


def formats_in_limbo():
    """The format IDs of the transactions in limbo in both banks"""
    return sorted(int.from_bytes(d[2:6], 'big') for bank in ('bank_a', 'bank_b') for d in in_limbo(bank))


def new_id():
    return str(uuid.uuid4())


def listed(side, bank):
    out = run(side, 'tool', 'recover', bank).stdout
    return [line.split('\t') for line in out.splitlines()]


def as_listed(gtrid, bqual):
    def to_hex(s):
        return s if s.startswith('hex:') else 'hex:' + s.encode('utf-8').hex()
    return [str(FORMAT_ID), to_hex(gtrid), to_hex(bqual)]


class Proxy:
    """Stands between a program and one server, until the line is cut."""
    def __init__(self, bank):
        host, port, self.path = DATABASES[bank].split(':', 2)
        self.server = (host, int(port))
        self.sockets = []
        self.losing = False
        self.frozen = False
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.env = {bank.upper(): '127.0.0.1:%d:%s' % (self.listener.getsockname()[1], self.path)}
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            server = socket.create_connection(self.server)
            self.sockets += [client, server]
            for a, b, answer in ((client, server, False), (server, client, True)):
                threading.Thread(target=self.copy, args=(a, b, answer), daemon=True).start()

    def copy(self, source, target, answer):
        try:
            while data := source.recv(65536):
                if self.frozen:
                    return
                if answer and self.losing:
                    self.losing = False
                    self.drop()             # the request got through, its answer does not
                    return
                target.sendall(data)
            if not self.frozen:
                target.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    @staticmethod
    def _close(sockets):
        # shutdown wakes up the threads that wait in accept() and recv(), close alone does not
        for s in sockets:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            s.close()

    def cut(self):
        """For good: no new connection gets through."""
        self._close([self.listener] + self.sockets)

    def drop(self):
        """The connections of now are lost, new ones get through."""
        sockets, self.sockets = self.sockets, []
        self._close(sockets)

    def freeze(self):
        """The computer of the program vanishes: nothing gets through any more, and the
        server is not told either, as when a machine loses its power or its network."""
        self.frozen = True

    def lose_next_answer(self):
        """The next request reaches the server; then the line drops before the answer."""
        self.losing = True


def transfer_paused(side, point, meanwhile, env=None, options=()):
    """Transfer 10, and call meanwhile() at this point."""
    with subprocess.Popen(PROGRAMS[side, 'transfer'] + ['1', '1', '10', '--pause', point] + list(options),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=environment(side, env)) as p:
        paused = p.stdout.readline()
        if paused.strip() == 'paused: ' + point:
            meanwhile()
        out, err = p.communicate('\n', timeout=60)
    assert paused.strip() == 'paused: ' + point, paused + out + err
    return p.returncode, out, err


def disconnect_others(bank):
    """What an administrator does: end every other connection with DELETE FROM MON$ATTACHMENTS."""
    con = connect(bank)
    try:
        cur = con.cursor()
        cur.execute('delete from mon$attachments where mon$attachment_id <> current_connection '
                    'and mon$remote_address is not null')
        con.commit()
    finally:
        con.close()


def transfer_with_lost_bank(side, bank, point, how='cut', options=()):
    """Transfer 10, and lose the connections to one bank at this point."""
    proxy = Proxy(bank)
    return transfer_paused(side, point, getattr(proxy, how), proxy.env, options)


def compose(*args):
    return subprocess.run(['docker', 'compose'] + list(args), cwd=ROOT, capture_output=True, text=True, timeout=120)


def servers_in_compose():
    try:
        return all(compose('ps', '-q', bank).stdout.strip() for bank in DATABASES)
    except (OSError, subprocess.SubprocessError):
        return False


def restart(*banks):
    """Restart these servers, and wait until their databases can be opened."""
    p = compose('restart', *banks)
    assert p.returncode == 0, p.stderr
    for bank in banks:
        deadline = time.monotonic() + 90
        while True:
            try:
                connect(bank).close()
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)


class InteropTest(unittest.TestCase):
    def setUp(self):
        init.init(accounts=5, balance=1000)

    def test_same_bytes(self):
        """All drivers store the same description for the same ID."""
        gtrid = new_id()
        for i, side in enumerate(SIDES):
            run(side, 'tool', 'prepare', 'bank_a', gtrid, 'branch', i + 1, 1)
        descriptions = in_limbo('bank_a')
        self.assertEqual(len(descriptions), len(SIDES))
        self.assertEqual(len(set(descriptions)), 1)
        self.assertEqual(descriptions[0], (
            b'\x01'                                                         # version
            b'\x05' + FORMAT_ID.to_bytes(4, 'big')                          # format ID
            + b'\x06' + len(gtrid).to_bytes(4, 'big') + gtrid.encode()      # global transaction ID
            + b'\x04' + (6).to_bytes(4, 'big') + b'branch'))                # branch qualifier

    def test_resolve(self):
        """What one driver prepares, the other lists, commits and rolls back."""
        expected = 1000
        for preparer, resolver in PAIRS:
            for action in ('commit', 'rollback'):
                with self.subTest(preparer=preparer, resolver=resolver, action=action):
                    gtrid = new_id()
                    run(preparer, 'tool', 'prepare', 'bank_a', gtrid, 'branch', 1, 5)
                    self.assertEqual(len(in_limbo('bank_a')), 1)
                    self.assertIn(as_listed(gtrid, 'branch'), listed(resolver, 'bank_a'))
                    run(resolver, 'tool', action, 'bank_a', gtrid, 'branch')
                    self.assertEqual(in_limbo('bank_a'), [])
                    expected += 5 if action == 'commit' else 0
                    self.assertEqual(balances()[0], expected)

    def test_unusual_ids(self):
        """Binary, non-ASCII, longest and empty."""
        for preparer, resolver in PAIRS:
            unique = uuid.uuid4().bytes         # not valid UTF-8 as a rule
            for gtrid, bqual in (
                    ('hex:00ff80c328' + unique.hex(), 'hex:ff'),
                    ('hex:' + ('tranzacție-取引-' + unique.hex()).encode().hex(), 'hex:' + 'ramură'.encode().hex()),
                    (unique.hex() * 2, 'b' * 64),
                    (new_id(), '')):
                with self.subTest(gtrid=gtrid, preparer=preparer):
                    run(preparer, 'tool', 'prepare', 'bank_a', gtrid, bqual, 1, 1)
                    self.assertIn(as_listed(gtrid, bqual), listed(resolver, 'bank_a'))
                    run(resolver, 'tool', 'commit', 'bank_a', gtrid, bqual)
                    self.assertEqual(in_limbo('bank_a'), [])

    def test_mixed_transaction(self):
        """One global transaction, one branch by each driver."""
        for first, second in PAIRS:
            with self.subTest(first=first, second=second):
                init.init(accounts=5, balance=1000)
                gtrid = new_id()
                run(first, 'tool', 'prepare', 'bank_a', gtrid, 'bank_a', 1, -100)
                run(second, 'tool', 'prepare', 'bank_b', gtrid, 'bank_b', 1, 100)
                run(second, 'tool', 'commit', 'bank_a', gtrid, 'bank_a')
                run(first, 'tool', 'commit', 'bank_b', gtrid, 'bank_b')
                self.assertEqual(balances(), (900, 1100))

    def test_transfer(self):
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                a, b = balances()
                run(side, 'transfer', 1, 1, 10)
                self.assertEqual(balances(), (a - 10, b + 10))
                # refused by the check constraint: nothing changes in either database
                p = run(side, 'transfer', 1, 1, 100000, ok=False)
                self.assertIn('nothing transferred', p.stderr)
                self.assertEqual(balances(), (a - 10, b + 10))
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])

    def test_crash_and_recover(self):
        """A transfer interrupted with one driver is finished with another."""
        for crashed, recoverer in PAIRS + (('aio', SIDES[-1]), (SIDES[0], 'aio')):
            for point, committed, limbo in (('prepared', False, 2), ('decided', True, 2), ('half', True, 1)):
                with self.subTest(crashed=crashed, recoverer=recoverer, point=point):
                    init.init(accounts=5, balance=1000)
                    p = run(crashed, 'transfer', 1, 1, 10, '--crash', point, ok=False)
                    self.assertIn('crash: ' + point, p.stdout)
                    self.assertEqual(len(in_limbo('bank_a') + in_limbo('bank_b')), limbo)
                    run(recoverer, 'transfer', '--recover')
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010) if committed else (1000, 1000))
                    self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_connection_lost_before_prepare(self):
        """One rollback fails, the other is done, nothing stays behind."""
        for side in TRANSFER_SIDES:
            for bank in ('bank_a', 'bank_b'):
                with self.subTest(side=side, bank=bank):
                    status, out, err = transfer_with_lost_bank(side, bank, 'working')
                    self.assertEqual(status, 1, err)
                    self.assertIn('nothing transferred', err)
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (1000, 1000))

    def test_connection_lost_before_decision(self):
        """The decision cannot be written: recovery rolls back."""
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                status, out, err = transfer_with_lost_bank(side, 'bank_a', 'prepared')
                self.assertEqual(status, 3, err)
                self.assertIn('not finished', err)
                self.assertEqual(len(in_limbo('bank_a') + in_limbo('bank_b')), 2)
                run(side, 'transfer', '--recover')
                self.assertEqual(balances(), (1000, 1000))

    def test_connection_lost_before_commit(self):
        """The transfer is decided: it is reported as not finished, the other
        database is committed all the same, and recovery ends it."""
        for side in TRANSFER_SIDES:
            for bank, other in (('bank_a', 'bank_b'), ('bank_b', 'bank_a')):
                with self.subTest(side=side, bank=bank):
                    init.init(accounts=5, balance=1000)
                    status, out, err = transfer_with_lost_bank(side, bank, 'decided')
                    self.assertEqual(status, 3, err)
                    self.assertIn('not committed everywhere: ' + bank, err)
                    self.assertNotIn('nothing transferred', err)
                    self.assertEqual((len(in_limbo(bank)), len(in_limbo(other))), (1, 0))
                    run(side, 'transfer', '--recover')
                    self.assertEqual(balances(), (990, 1010))
                    self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_answer_to_prepare_lost(self):
        """bank_b prepared, but the coordinator does not know: the rest is
        rolled back, and recovery rolls back bank_b."""
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                proxy = Proxy('bank_b')
                status, out, err = transfer_paused(side, 'working', proxy.lose_next_answer, proxy.env)
                self.assertEqual(status, 1, out + err)
                self.assertIn('nothing transferred', err)
                self.assertEqual((len(in_limbo('bank_a')), len(in_limbo('bank_b'))), (0, 1))
                run(side, 'transfer', '--recover')
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (1000, 1000))

    def test_answer_to_commit_lost(self):
        """The commit of bank_b got through, its answer did not: the try
        through a new connection finds nothing left to do."""
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                proxy = Proxy('bank_b')
                status, out, err = transfer_paused(side, 'decided', proxy.lose_next_answer, proxy.env)
                self.assertFalse(proxy.losing, 'no answer was lost')
                self.assertEqual(status, 0, out + err)
                self.assertIn('transferred 10', out)
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_coordinator_vanishes(self):
        """Its connections stay open on the server: the lock is held, until an
        administrator ends them."""
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                proxies = [Proxy(bank) for bank in DATABASES]
                env = {k: v for proxy in proxies for k, v in proxy.env.items()}
                with subprocess.Popen(PROGRAMS[side, 'transfer'] + ['1', '1', '10', '--pause', 'decided'],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, env=environment(side, env)) as p:
                    self.assertEqual(p.stdout.readline().strip(), 'paused: decided')
                    for proxy in proxies:
                        proxy.freeze()
                    p.kill()
                try:
                    p = run(side, 'transfer', '--recover', ok=False)
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn('cannot get the lock', p.stderr)
                    for bank in DATABASES:
                        disconnect_others(bank)
                    run(side, 'transfer', '--recover')
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010))
                    self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])
                finally:
                    for proxy in proxies:
                        proxy.cut()

    def test_crash_between_prepares(self):
        """One branch prepared, the other not: recovery rolls it back."""
        for crashed, recoverer in PAIRS:
            with self.subTest(crashed=crashed, recoverer=recoverer):
                init.init(accounts=5, balance=1000)
                p = run(crashed, 'transfer', 1, 1, 10, '--crash', 'between-prepares', ok=False)
                self.assertIn('crash: between-prepares', p.stdout)
                self.assertEqual((len(in_limbo('bank_a')), len(in_limbo('bank_b'))), (1, 0))
                run(recoverer, 'transfer', '--recover')
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (1000, 1000))

    def test_crash_during_recovery(self):
        """Recovery can be interrupted and run again: the decision stays until
        every branch is ended."""
        for crashed, recoverer in PAIRS:
            for point, committed in (('prepared', False), ('decided', True)):
                with self.subTest(crashed=crashed, recoverer=recoverer, point=point):
                    init.init(accounts=5, balance=1000)
                    run(crashed, 'transfer', 1, 1, 10, '--crash', point, ok=False)
                    p = run(recoverer, 'transfer', '--recover', '--crash', 'recovering', ok=False)
                    self.assertIn('crash: recovering', p.stdout)
                    self.assertEqual(len(in_limbo('bank_a') + in_limbo('bank_b')), 1)
                    self.assertEqual(len(query('bank_a', 'select gtrid from tpc_decisions')), int(committed))
                    run(crashed, 'transfer', '--recover')
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010) if committed else (1000, 1000))
                    self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_parallel_and_batch(self):
        """--batch 3 keeps up to three decisions, and the next recovery deletes them."""
        for side in SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                for count in (1, 2, 3, 1):
                    p = run(side, 'transfer', 1, 1, 10, '--parallel', '--batch', 3)
                    self.assertIn('transferred 10', p.stdout)
                    self.assertEqual(len(query('bank_a', 'select gtrid from tpc_decisions')), count)
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (960, 1040))
                run(side, 'transfer', '--recover')                  # without --batch: all at once
                self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_parallel_crash(self):
        """Both prepared at the same time, then a crash: the others recover it."""
        for crashed, recoverer in PAIRS:
            for point, committed in (('prepared', False), ('decided', True)):
                with self.subTest(crashed=crashed, recoverer=recoverer, point=point):
                    init.init(accounts=5, balance=1000)
                    p = run(crashed, 'transfer', 1, 1, 10, '--parallel', '--crash', point, ok=False)
                    self.assertIn('crash: ' + point, p.stdout)
                    self.assertEqual((len(in_limbo('bank_a')), len(in_limbo('bank_b'))), (1, 1))
                    run(recoverer, 'transfer', '--recover')
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010) if committed else (1000, 1000))

    def test_parallel_commit_tried_again(self):
        """As test_commit_tried_again, with both commits at the same time."""
        for side in SIDES:
            for bank in ('bank_a', 'bank_b'):
                with self.subTest(side=side, bank=bank):
                    init.init(accounts=5, balance=1000)
                    status, out, err = transfer_with_lost_bank(side, bank, 'decided', how='drop',
                                                               options=['--parallel'])
                    self.assertEqual(status, 0, err)
                    self.assertIn('transferred 10', out)
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010))
                    # The connection of the log to bank_a was lost too: the next recovery deletes the decision
                    self.assertEqual(len(query('bank_a', 'select gtrid from tpc_decisions')), int(bank == 'bank_a'))

    def test_commit_tried_again(self):
        """The line drops after the decision and is back at once: the transfer
        ends all the same, through a new connection."""
        for side in TRANSFER_SIDES:
            for bank in ('bank_a', 'bank_b'):
                with self.subTest(side=side, bank=bank):
                    init.init(accounts=5, balance=1000)
                    status, out, err = transfer_with_lost_bank(side, bank, 'decided', how='drop')
                    self.assertEqual(status, 0, err)
                    self.assertIn('transferred 10', out)
                    self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                    self.assertEqual(balances(), (990, 1010))
                    if bank == 'bank_a':
                        # The decision log lost its connection too, and recovery deletes the decision
                        run(side, 'transfer', '--recover')
                    self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_restart_while_prepared(self):
        """A prepared transaction survives the restart of its server."""
        if not servers_in_compose():
            self.skipTest('the servers are not those of compose.yaml')
        for crashed, recoverer in zip(TRANSFER_SIDES, TRANSFER_SIDES[1:] + TRANSFER_SIDES[:1]):
            with self.subTest(crashed=crashed, recoverer=recoverer):
                init.init(accounts=5, balance=1000)
                run(crashed, 'transfer', 1, 1, 10, '--crash', 'decided', ok=False)
                restart('bank_a', 'bank_b')
                self.assertEqual((len(in_limbo('bank_a')), len(in_limbo('bank_b'))), (1, 1))
                run(recoverer, 'transfer', '--recover')
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (990, 1010))

    def test_restart_before_commit(self):
        """A server restarts between the decision and the commit: the commit is
        tried again on the new server."""
        if not servers_in_compose():
            self.skipTest('the servers are not those of compose.yaml')
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                status, out, err = transfer_paused(side, 'decided', lambda: restart('bank_b'))
                self.assertEqual(status, 0, err)
                self.assertIn('transferred 10', out)
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_one_coordinator(self):
        """Recovery keeps away from a transfer that is under way."""
        for first in TRANSFER_SIDES:
            for second in SIDES:
                with self.subTest(first=first, second=second):
                    init.init(accounts=5, balance=1000)
                    with subprocess.Popen(PROGRAMS[first, 'transfer'] + ['1', '1', '10', '--pause', 'prepared'],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                          env=environment(first)) as p:
                        self.assertEqual(p.stdout.readline().strip(), 'paused: prepared')
                        q = run(second, 'transfer', '--recover', ok=False)
                        limbo = len(in_limbo('bank_a') + in_limbo('bank_b'))
                        out, _ = p.communicate('\n', timeout=60)
                    self.assertEqual(q.returncode, 1)
                    self.assertIn('another coordinator', q.stderr)
                    self.assertEqual(limbo, 2)
                    self.assertEqual(p.returncode, 0)
                    self.assertIn('transferred 10', out)
                    self.assertEqual(balances(), (990, 1010))

    def test_recovery_without_one_database(self):
        """What can be resolved is, and the decision is kept for the rest."""
        away = {'BANK_B': 'localhost:1:/nowhere.fdb'}
        for side in TRANSFER_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                run(side, 'transfer', 1, 1, 10, '--crash', 'decided', ok=False)
                p = run(side, 'transfer', '--recover', ok=False, env=away)
                self.assertEqual(p.returncode, 1)
                self.assertIn('recovery not complete, bank_b', p.stderr)
                self.assertEqual((len(in_limbo('bank_a')), len(in_limbo('bank_b'))), (0, 1))
                self.assertEqual(len(query('bank_a', 'select gtrid from tpc_decisions')), 1)
                p = run(side, 'transfer', 1, 1, 10, ok=False, env=away)
                self.assertIn('nothing transferred', p.stderr)
                run(side, 'transfer', '--recover')
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(query('bank_a', 'select gtrid from tpc_decisions'), [])

    def test_walkthrough(self):
        """What docs/internals.md says about the output of walkthrough.py."""
        p = subprocess.run([sys.executable, str(ROOT / 'python' / 'walkthrough.py')], capture_output=True, text=True,
                           encoding='utf-8', timeout=120, env=environment('python'))
        self.assertEqual(p.returncode, 0, p.stderr)
        steps, step = {}, None
        for line in p.stdout.splitlines():
            if line.startswith('    '):
                key, _, value = line.strip().partition('  ')
                steps[step].setdefault(key.strip(), []).append(value.strip())
            elif line.strip():
                step = line.strip()
                steps[step] = {}

        def limbo(rows):
            return [int(t) for t in re.findall(r'transaction (\d+) state 1', rows)]

        work = steps['After the work']
        self.assertEqual(work['sent'], ['bank_a op_transaction, bank_b op_transaction'])
        self.assertEqual(work['others see'], ['bank_a: 1000', 'bank_b: 1000'])

        prepared = steps['bank_b prepared']
        self.assertEqual(prepared['sent'], ['bank_b op_prepare2'])
        self.assertTrue(all(limbo(rows) for rows in prepared['stored']))
        self.assertEqual(prepared['others see'], ['bank_a: 1000', 'bank_b: 1000'])     # the owner is connected

        committed = steps['bank_a committed']
        self.assertEqual(committed['sent'], ['bank_a op_commit'])
        self.assertEqual(limbo(committed['stored'][0]), [])                         # the row is deleted
        self.assertNotIn('transaction %d ' % limbo(prepared['stored'][0])[0], committed['stored'][0])
        self.assertEqual(committed['others see'], ['bank_a: 990', 'bank_b: 1000'])  # 10 are nowhere

        lost = steps['Both prepared, connections lost']
        numbers = [limbo(rows)[0] for rows in lost['stored']]
        self.assertEqual(lost['others see'], ['%s: ERROR record from transaction %d is stuck in limbo' % (bank, n)
                                              for bank, n in zip(('bank_a', 'bank_b'), numbers)])

        recovered = steps['bank_a recovered']
        self.assertEqual(recovered['sent'], ['bank_a op_transaction, bank_a op_rollback, bank_a op_reconnect, '
                                             'bank_a op_commit'])
        self.assertIn('transaction %d state 2' % numbers[0], recovered['stored'][0])    # this time the row stays
        self.assertEqual(recovered['others see'][0], 'bank_a: 980')
        self.assertIn('stuck in limbo', recovered['others see'][1])
        self.assertEqual(steps['bank_b recovered']['others see'], ['bank_a: 980', 'bank_b: 1020'])

    def test_resolved_are_kept(self):
        """Firebird keeps a row for every recovered transaction. Jaybird 6.0.7
        still lists it, and trips over it when the ID is used again."""
        gtrid = new_id()
        run('python', 'tool', 'prepare', 'bank_a', gtrid, 'branch', 1, 1)
        run('java', 'tool', 'commit', 'bank_a', gtrid, 'branch')
        self.assertNotIn(as_listed(gtrid, 'branch'), listed('python', 'bank_a'))
        self.assertIn(as_listed(gtrid, 'branch'), listed('java', 'bank_a'))

        run('python', 'tool', 'prepare', 'bank_a', gtrid, 'branch', 1, 1)
        p = run('java', 'tool', 'commit', 'bank_a', gtrid, 'branch', ok=False)
        self.assertIn('transaction is not in limbo', p.stderr)
        self.assertEqual(len(in_limbo('bank_a')), 1)
        run('python', 'tool', 'commit', 'bank_a', gtrid, 'branch')
        self.assertEqual(in_limbo('bank_a'), [])

        # the rows cannot be deleted, not even by SYSDBA
        with self.assertRaises(firebirdsql.DatabaseError):
            query('bank_a', 'delete from rdb$transactions where rdb$transaction_state = 2')


class NarayanaTest(unittest.TestCase):
    """NarayanaTransfer: the coordinator is a transaction manager, with its own log."""
    def setUp(self):
        init.init(accounts=5, balance=1000)
        store = tempfile.TemporaryDirectory()
        self.addCleanup(store.cleanup)
        self.env = dict(os.environ, NARAYANA_STORE=store.name)

    def narayana(self, *args, ok=True):
        p = subprocess.run(NARAYANA + [str(a) for a in args], capture_output=True, text=True, encoding='utf-8',
                           timeout=120, stdin=subprocess.DEVNULL, env=self.env)
        if ok and p.returncode != 0:
            raise AssertionError('NarayanaTransfer %s failed:\n%s%s' % (args, p.stdout, p.stderr))
        return p

    def test_transfer(self):
        self.narayana(1, 1, 10)
        self.assertEqual(balances(), (990, 1010))
        p = self.narayana(1, 1, 100000, ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn('nothing transferred', p.stderr)
        self.assertEqual(balances(), (990, 1010))
        self.assertEqual(formats_in_limbo(), [])

    def test_crash_and_recover(self):
        for point, committed, limbo in (('prepared', False, 2), ('decided', True, 2), ('half', True, 1)):
            with self.subTest(point=point):
                init.init(accounts=5, balance=1000)
                p = self.narayana(1, 1, 10, '--crash', point, ok=False)
                self.assertIn('crash: ' + point, p.stdout)
                self.assertEqual(len(formats_in_limbo()), limbo)
                p = self.narayana('--recover')
                self.assertIn('left in the log: 0', p.stdout)
                self.assertEqual(formats_in_limbo(), [])
                self.assertEqual(balances(), (990, 1010) if committed else (1000, 1000))

    def test_others_left_alone(self):
        """Narayana recovers only its own branches, and the other programs only theirs."""
        for crashed, recoverer, first in (('python', 'java', 'narayana'), ('java', 'python', 'other')):
            with self.subTest(crashed=crashed, recoverer=recoverer, first=first):
                init.init(accounts=5, balance=1000)
                run(crashed, 'transfer', 1, 1, 10, '--crash', 'decided', ok=False)
                self.narayana(2, 2, 10, '--crash', 'decided', ok=False)
                narayana_format = max(formats_in_limbo())
                self.assertEqual(formats_in_limbo(), [FORMAT_ID] * 2 + [narayana_format] * 2)
                if first == 'narayana':
                    self.narayana('--recover')
                    self.assertEqual(formats_in_limbo(), [FORMAT_ID] * 2)
                    run(recoverer, 'transfer', '--recover')
                else:
                    run(recoverer, 'transfer', '--recover')
                    self.assertEqual(formats_in_limbo(), [narayana_format] * 2)
                    self.narayana('--recover')
                self.assertEqual(formats_in_limbo(), [])
                self.assertEqual(balances(1), (990, 1010))
                self.assertEqual(balances(2), (990, 1010))


class OutboxTest(unittest.TestCase):
    """outbox.py: the same transfer without two-phase commit."""
    def setUp(self):
        init.init(accounts=5, balance=1000)

    def states(self):
        return [row[0].strip() for row in query('bank_a', 'select state from outbox order by id')]

    def test_send_and_deliver(self):
        for side in OUTBOX_SIDES:
            with self.subTest(side=side):
                init.init(accounts=5, balance=1000)
                run(side, 'outbox', 'send', 1, 1, 10)
                self.assertEqual(balances(), (990, 1000))       # on its way
                self.assertIn('1 message(s), 10 on the way', run(side, 'outbox', 'pending').stdout)
                self.assertIn('credited', run(side, 'outbox', 'deliver').stdout)
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(self.states(), ['delivered'])
                self.assertEqual(run(side, 'outbox', 'deliver').stdout, '')     # nothing left
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])

    def test_send_refused(self):
        p = run('python', 'outbox', 'send', 1, 1, 100000, ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn('nothing sent', p.stderr)
        self.assertEqual(self.states(), [])
        self.assertEqual(balances(), (1000, 1000))

    def test_receiver_away(self):
        """Sending needs only bank_a; the messages wait for bank_b."""
        away = {'BANK_B': 'localhost:1:/nowhere.fdb'}
        run('python', 'outbox', 'send', 1, 1, 10, env=away)
        p = run('python', 'outbox', 'deliver', ok=False, env=away)
        self.assertEqual(p.returncode, 1)
        self.assertIn('1 message(s) wait', p.stderr)
        self.assertEqual(self.states(), ['pending'])
        run('python', 'outbox', 'deliver')
        self.assertEqual(balances(), (990, 1010))

    def test_crash_after_receive(self):
        """Delivered again after a crash, credited once."""
        for crashed, deliverer in list(itertools.permutations(OUTBOX_SIDES, 2)) or [('python', 'python')]:
            with self.subTest(crashed=crashed, deliverer=deliverer):
                init.init(accounts=5, balance=1000)
                run(crashed, 'outbox', 'send', 1, 1, 10)
                p = run(crashed, 'outbox', 'deliver', '--crash', 'received', ok=False)
                self.assertIn('crash: received', p.stdout)
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(self.states(), ['pending'])
                run(deliverer, 'outbox', 'deliver')
                self.assertEqual(balances(), (990, 1010))
                self.assertEqual(self.states(), ['delivered'])

    def test_refund(self):
        """bank_b has no account 99: the money goes back."""
        run('python', 'outbox', 'send', 1, 99, 10)
        self.assertEqual(balances(), (990, 1000))
        self.assertIn('refused', run('python', 'outbox', 'deliver').stdout)
        self.assertEqual(balances(), (1000, 1000))
        self.assertEqual(self.states(), ['refunded'])
        run('python', 'outbox', 'deliver')          # once only
        self.assertEqual(balances(), (1000, 1000))

    def test_two_deliverers(self):
        """At the same time: every message is credited once."""
        for i in range(20):
            run('python', 'outbox', 'send', 1 + i % 5, 1 + i % 5, 1)
        run('python', 'outbox', 'send', 1, 99, 5)
        deliverers = [subprocess.Popen(PROGRAMS[side, 'outbox'] + ['deliver'], stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, env=environment(side))
                      for side in (OUTBOX_SIDES * 2)[:2]]
        for p in deliverers:
            p.communicate(timeout=60)
        run('python', 'outbox', 'deliver')          # what the two left, if anything
        self.assertEqual(query('bank_a', 'select sum(balance) from accounts')[0][0], 5000 - 20)
        self.assertEqual(query('bank_b', 'select sum(balance) from accounts')[0][0], 5000 + 20)
        self.assertEqual(self.states(), ['delivered'] * 20 + ['refunded'])


def limbo_numbers(bank):
    return [row[0] for row in query(bank, 'select rdb$transaction_id from rdb$transactions '
                                          'where rdb$transaction_state = 1 order by 1')]


class DtcTest(unittest.TestCase):
    """dtc.py: the two-phase commit of fbclient itself, with no decision log."""
    @classmethod
    def setUpClass(cls):
        if 'native' not in SIDES:
            raise unittest.SkipTest('needs firebird-driver and fbclient')

    def setUp(self):
        self.roll_back_all()                    # init.py does not recognise them
        init.init(accounts=5, balance=1000)
        self.addCleanup(self.roll_back_all)

    def roll_back_all(self):
        for number in limbo_numbers('bank_a'):
            run('native', 'dtc', 'rollback', 'bank_a', number, ok=False)
        for number in limbo_numbers('bank_b'):
            run('native', 'dtc', 'rollback', 'bank_b', number, ok=False)

    def test_transfer(self):
        run('native', 'dtc', 'transfer', 1, 1, 10)
        self.assertEqual(balances(), (990, 1010))
        p = run('native', 'dtc', 'transfer', 1, 1, 100000, ok=False)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(balances(), (990, 1010))
        self.assertEqual(limbo_numbers('bank_a') + limbo_numbers('bank_b'), [])

    def test_crash_left_alone(self):
        """Our recovery does not touch them; dtc.py ends both parts at once."""
        for action, expected in (('rollback', (1000, 1000)), ('commit', (990, 1010))):
            with self.subTest(action=action):
                init.init(accounts=5, balance=1000)
                p = run('native', 'dtc', 'transfer', 1, 1, 10, '--crash', 'prepared', ok=False)
                self.assertIn('crash: prepared', p.stdout)
                a, b = limbo_numbers('bank_a'), limbo_numbers('bank_b')
                self.assertEqual((len(a), len(b)), (1, 1))
                out = run('native', 'dtc', 'list').stdout
                self.assertIn('bank_a %d: in limbo' % a[0], out)
                self.assertIn('bank_b %d: in limbo' % b[0], out)
                # fbclient's description is not in the format of the drivers: no ID, nothing to recognise
                self.assertNotEqual(in_limbo('bank_a')[0][:2], b'\x01\x05')
                for side in TRANSFER_SIDES:
                    run(side, 'transfer', '--recover')
                    self.assertEqual((limbo_numbers('bank_a'), limbo_numbers('bank_b')), (a, b))
                run('native', 'dtc', action, 'bank_a', a[0])
                self.assertEqual(limbo_numbers('bank_a') + limbo_numbers('bank_b'), [])
                self.assertEqual(balances(), expected)

    def test_lost_before_second_phase(self):
        """One database committed, the other in limbo, and nothing written down to say so."""
        proxy = Proxy('bank_b')
        with subprocess.Popen(PROGRAMS['native', 'dtc'] + ['transfer', '1', '1', '10', '--pause', 'prepared'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=environment('native', proxy.env)) as p:
            self.assertEqual(p.stdout.readline().strip(), 'paused: prepared')
            proxy.cut()
            out, err = p.communicate('\n', timeout=60)
        self.assertEqual(p.returncode, 1, out + err)
        a, b = limbo_numbers('bank_a'), limbo_numbers('bank_b')
        listed = run('native', 'dtc', 'list').stdout
        self.assertEqual(len(b), 1)
        self.assertIn('bank_b %d: in limbo' % b[0], listed)
        if not a:
            self.assertIn('not in limbo, no row', listed)       # committed, but it does not say so
            run('native', 'dtc', 'commit', 'bank_b', b[0])
            self.assertEqual(balances(), (990, 1010))


POSTGRESQL = os.environ.get('BANK_PG', 'postgresql://postgres:masterkey@localhost:13053/bank_b')


def pg(sql, *params):
    import psycopg
    with psycopg.connect(POSTGRESQL, autocommit=True) as con:
        cur = con.execute(sql, params)
        return cur.fetchall() if cur.description else None


class PostgresqlTest(unittest.TestCase):
    """transfer.py with bank_b on PostgreSQL: one branch in Firebird, one in PostgreSQL."""
    @classmethod
    def setUpClass(cls):
        try:
            pg('select 1')
        except Exception as e:
            raise unittest.SkipTest('no PostgreSQL at %s: %s' % (POSTGRESQL, e))
        cls.env = {'BANK_B': POSTGRESQL}

    def setUp(self):
        p = subprocess.run([sys.executable, str(ROOT / 'python' / 'init.py'), '5'], capture_output=True, text=True,
                           env=dict(os.environ, **self.env))
        self.assertEqual(p.returncode, 0, p.stderr)

    def balances(self):
        return (query('bank_a', 'select balance from accounts where id = 1')[0][0],
                pg('select balance from accounts where id = 1')[0][0])

    def in_limbo(self):
        return len(in_limbo('bank_a')), len(pg('select gid from pg_prepared_xacts'))

    def test_transfer(self):
        for side in SIDES:
            if side == 'java':
                continue
            with self.subTest(side=side):
                a, b = self.balances()
                run(side, 'transfer', 1, 1, 10, env=self.env)
                self.assertEqual(self.balances(), (a - 10, b + 10))
                p = run(side, 'transfer', 1, 1, 100000, ok=False, env=self.env)
                self.assertIn('nothing transferred', p.stderr)
                p = run(side, 'transfer', 1, 99, 10, ok=False, env=self.env)        # no account in PostgreSQL
                self.assertIn('nothing transferred', p.stderr)
                self.assertEqual(self.balances(), (a - 10, b + 10))
                self.assertEqual(self.in_limbo(), (0, 0))

    def test_crash_and_recover(self):
        recoverers = [side for side in SIDES if side != 'java']
        for crashed, recoverer in itertools.product(recoverers, repeat=2):
            for point, committed, limbo in (('prepared', False, (1, 1)), ('decided', True, (1, 1)),
                                            ('half', True, (0, 1))):
                with self.subTest(crashed=crashed, recoverer=recoverer, point=point):
                    self.setUp()
                    p = run(crashed, 'transfer', 1, 1, 10, '--crash', point, ok=False, env=self.env)
                    self.assertIn('crash: ' + point, p.stdout)
                    self.assertEqual(self.in_limbo(), limbo)
                    run(recoverer, 'transfer', '--recover', env=self.env)
                    self.assertEqual(self.in_limbo(), (0, 0))
                    self.assertEqual(self.balances(), (990, 1010) if committed else (1000, 1000))

    def test_restart_while_prepared(self):
        """A prepared transaction of PostgreSQL survives its restart too."""
        if not servers_in_compose() or not compose('ps', '-q', 'bank_pg').stdout.strip():
            self.skipTest('the servers are not those of compose.yaml')
        run('python', 'transfer', 1, 1, 10, '--crash', 'decided', ok=False, env=self.env)
        self.assertEqual(compose('restart', 'bank_pg').returncode, 0)
        deadline = time.monotonic() + 90
        while True:
            try:
                pg('select 1')
                break
            except Exception:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        self.assertEqual(self.in_limbo(), (1, 1))
        run('python', 'transfer', '--recover', env=self.env)
        self.assertEqual(self.in_limbo(), (0, 0))
        self.assertEqual(self.balances(), (990, 1010))

    def test_others_left_alone(self):
        """PostgreSQL lists the prepared transactions of every program; recovery takes only ours."""
        import psycopg
        con = psycopg.connect(POSTGRESQL)
        try:
            con.execute('update accounts set balance = balance + 1 where id = 2')
            con.execute("prepare transaction 'another-program-1'")
        finally:
            con.close()
        try:
            run('python', 'transfer', 1, 1, 10, '--crash', 'decided', ok=False, env=self.env)
            run('python', 'transfer', '--recover', env=self.env)
            self.assertEqual(pg('select gid from pg_prepared_xacts'), [('another-program-1',)])
            self.assertEqual(self.balances(), (990, 1010))
        finally:
            pg("rollback prepared 'another-program-1'")


if __name__ == '__main__':
    unittest.main()
