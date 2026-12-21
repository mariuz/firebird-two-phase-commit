"""Both drivers against the same databases: `python -m unittest discover tests -v`.

Needs the servers of compose.yaml and java/target/demo.jar. The tests reset the
tables of the demo.
"""
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'python'))

import firebirdsql                              # noqa: E402
import init                                     # noqa: E402
from banks import FORMAT_ID, connect            # noqa: E402

JAR = str(ROOT / 'java' / 'target' / 'demo.jar')
PROGRAMS = {
    ('python', 'tool'): [sys.executable, str(ROOT / 'python' / 'tool.py')],
    ('java', 'tool'): ['java', '-cp', JAR, 'demo.Tool'],
    ('python', 'transfer'): [sys.executable, str(ROOT / 'python' / 'transfer.py')],
    ('java', 'transfer'): ['java', '-cp', JAR, 'demo.Transfer'],
}
LANGUAGES = ('python', 'java')


def run(language, program, *args, ok=True):
    p = subprocess.run(PROGRAMS[language, program] + [str(a) for a in args],
                       capture_output=True, text=True, encoding='utf-8', timeout=60)
    if ok and p.returncode != 0:
        raise AssertionError('%s %s %s failed:\n%s%s' % (language, program, args, p.stdout, p.stderr))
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
    """What the server says, without the recovery of either driver."""
    return [bytes(row[0]) for row in query(
        bank, 'select rdb$transaction_description from rdb$transactions where rdb$transaction_state = 1')]


def balances():
    """Of account 1 in each bank"""
    return tuple(query(bank, 'select balance from accounts where id = 1')[0][0] for bank in ('bank_a', 'bank_b'))


def new_id():
    return str(uuid.uuid4())


def listed(language, bank):
    out = run(language, 'tool', 'recover', bank).stdout
    return [line.split('\t') for line in out.splitlines()]


def as_listed(gtrid, bqual):
    def to_hex(s):
        return s if s.startswith('hex:') else 'hex:' + s.encode('utf-8').hex()
    return [str(FORMAT_ID), to_hex(gtrid), to_hex(bqual)]


class InteropTest(unittest.TestCase):
    def setUp(self):
        init.init(accounts=5, balance=1000)

    def test_same_bytes(self):
        """Both drivers store the same description for the same ID."""
        gtrid = new_id()
        for i, language in enumerate(LANGUAGES):
            run(language, 'tool', 'prepare', 'bank_a', gtrid, 'branch', i + 1, 1)
        descriptions = in_limbo('bank_a')
        self.assertEqual(len(descriptions), 2)
        self.assertEqual(descriptions[0], descriptions[1])
        self.assertEqual(descriptions[0], (
            b'\x01'                                                         # version
            b'\x05' + FORMAT_ID.to_bytes(4, 'big')                          # format ID
            + b'\x06' + len(gtrid).to_bytes(4, 'big') + gtrid.encode()      # global transaction ID
            + b'\x04' + (6).to_bytes(4, 'big') + b'branch'))                # branch qualifier

    def test_resolve(self):
        """What one driver prepares, the other lists, commits and rolls back."""
        expected = 1000
        for preparer, resolver in (('python', 'java'), ('java', 'python')):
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
        for preparer, resolver in (('python', 'java'), ('java', 'python')):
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
        gtrid = new_id()
        run('python', 'tool', 'prepare', 'bank_a', gtrid, 'bank_a', 1, -100)
        run('java', 'tool', 'prepare', 'bank_b', gtrid, 'bank_b', 1, 100)
        run('java', 'tool', 'commit', 'bank_a', gtrid, 'bank_a')
        run('python', 'tool', 'commit', 'bank_b', gtrid, 'bank_b')
        self.assertEqual(balances(), (900, 1100))

    def test_transfer(self):
        for language in LANGUAGES:
            with self.subTest(language=language):
                a, b = balances()
                run(language, 'transfer', 1, 1, 10)
                self.assertEqual(balances(), (a - 10, b + 10))
                # refused by the check constraint: nothing changes in either database
                p = run(language, 'transfer', 1, 1, 100000, ok=False)
                self.assertIn('nothing transferred', p.stderr)
                self.assertEqual(balances(), (a - 10, b + 10))
                self.assertEqual(in_limbo('bank_a') + in_limbo('bank_b'), [])

    def test_crash_and_recover(self):
        """A transfer interrupted in one language is finished in the other."""
        for crashed, recoverer in (('python', 'java'), ('java', 'python')):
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


if __name__ == '__main__':
    unittest.main()
