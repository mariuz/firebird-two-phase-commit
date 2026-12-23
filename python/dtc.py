"""The two-phase commit that fbclient does by itself, to compare.

    python dtc.py transfer <from account> <to account> <amount> [--crash prepared] [--pause prepared]
    python dtc.py list
    python dtc.py commit|rollback <bank> <transaction number>

Firebird's client library can run one transaction in several databases, and
commits it with two phases of its own. firebird-driver offers this as
DistributedTransactionManager; PHP's ibase_trans() with several connections,
and every program that calls isc_start_multiple(), get the same.

There is no decision log, and no ID of the program's. fbclient prepares each
database with a description of its own: the computer's name, and the path and
transaction number of every participant. list shows these, and what each
database says about its part. commit and rollback end one such transaction in
every database it names, through a new connection (reconnect). Which of the
two is right, the program has to find out by itself: see docs/drivers.md.

transfer.py and Transfer.java leave these transactions alone: they only
recognise their own descriptions.

Needs firebird-driver and fbclient (FBCLIENT, see native.py).
"""
import argparse
import os
import sys

import firebird.driver
from firebird.driver import DistributedTransactionManager

import native                                   # noqa: F401  finds fbclient
from banks import DATABASES, PASSWORD, USER

HOST_SITE, DATABASE_PATH, TRANSACTION_ID = 1, 2, 3     # items of the description, see src/jrd/dtc.h


def dsn(bank):
    host, port, path = DATABASES[bank].split(':', 2)
    return '%s/%s:%s' % (host, port, path)


def connect(bank):
    return firebird.driver.connect(dsn(bank), user=USER, password=PASSWORD, charset='UTF8')


def parse(description):
    """fbclient's description: the host, and [(path, transaction number)] of the participants.
    None if it is not one of fbclient's."""
    if not description or description[0] != 1:
        return None
    host, participants, path, i = None, [], None, 1
    while i + 1 < len(description):
        tag, length = description[i], description[i + 1]
        value = description[i + 2:i + 2 + length]
        i += 2 + length
        if tag == HOST_SITE:
            host = value.decode('utf-8', 'replace')
        elif tag == DATABASE_PATH:
            path = value.decode('utf-8', 'replace')
        elif tag == TRANSACTION_ID:
            participants.append((path, int.from_bytes(value, 'little')))
        elif tag not in range(1, 8):
            return None                         # not fbclient's
    return (host, participants) if participants else None


def bank_of(path):
    """The bank whose database this path names, as seen by the client."""
    for bank, spec in DATABASES.items():
        if path.endswith(spec.split(':', 2)[2]):
            return bank
    return None


def state(cur, number):
    """What the database says about one of its transactions."""
    cur.execute('select rdb$transaction_state from rdb$transactions where rdb$transaction_id = ?', [number])
    row = cur.fetchone()
    if row:
        return {1: 'in limbo', 2: 'committed by recovery', 3: 'rolled back'}.get(row[0], 'state %s' % row[0])
    # Committed by the connection that prepared it, or never prepared: no row. Firebird 4 and later
    # give a commit number, but also to a transaction whose changes were undone at its rollback.
    return 'not in limbo, no row'


def in_limbo():
    """{(host, participants): {bank: number}} of fbclient's transactions in limbo"""
    found = {}
    for bank in DATABASES:
        con = connect(bank)
        try:
            cur = con.cursor()
            cur.execute('select rdb$transaction_id, rdb$transaction_description from rdb$transactions '
                        'where rdb$transaction_state = 1')
            for number, description in cur.fetchall():
                if hasattr(description, 'read'):
                    description = description.read()
                parsed = parse(bytes(description or b''))
                if parsed:
                    found.setdefault((parsed[0], tuple(parsed[1])), {})[bank] = number
            con.commit()
        finally:
            con.close()
    return found


def resolve(bank, number, commit):
    """End this transaction in every database its description names."""
    for (host, participants), banks in in_limbo().items():
        if banks.get(bank) != number:
            continue
        for path, other_number in participants:
            other = bank_of(path)
            if other is None:
                print('%s: not one of the banks, left alone' % path, file=sys.stderr)
                continue
            con = connect(other)
            try:
                cur = con.cursor()
                current = state(cur, other_number)
                con.commit()
                if current != 'in limbo':
                    print('%s %d: %s' % (other, other_number, current))
                    continue
                transaction = con._att.reconnect_transaction(other_number.to_bytes(8, 'little'))
                if commit:
                    transaction.commit()
                else:
                    transaction.rollback()
                print('%s %d: %s' % (other, other_number, 'committed' if commit else 'rolled back'))
            finally:
                con.close()
        return True
    return False


def transfer(from_account, to_account, amount, crash=None, pause=None):
    cons = {bank: connect(bank) for bank in DATABASES}
    dt = DistributedTransactionManager(list(cons.values()))
    try:
        dt.begin()
        for bank, account, change in (('bank_a', from_account, -amount), ('bank_b', to_account, amount)):
            cur = dt.cursor(cons[bank])
            cur.execute('update accounts set balance = balance + ? where id = ?', [change, account])
            if cur.affected_rows != 1:
                raise LookupError('no account %d in %s' % (account, bank))
        dt.prepare()                            # both phases are fbclient's; here the first one ...
        if pause == 'prepared':
            print('paused: prepared', flush=True)
            sys.stdin.readline()
        if crash == 'prepared':
            print('crash: prepared', flush=True)
            os._exit(1)
        dt.commit()                             # ... and here the second
    except BaseException:
        if dt.is_active():
            try:
                dt.rollback()
            except firebird.driver.Error:
                pass
        raise
    finally:
        for con in cons.values():
            try:
                con.close()
            except firebird.driver.Error:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    t = sub.add_parser('transfer')
    for name in ('from_account', 'to_account', 'amount'):
        t.add_argument(name, type=int)
    t.add_argument('--crash', choices=['prepared'])
    t.add_argument('--pause', choices=['prepared'])
    sub.add_parser('list')
    for name in ('commit', 'rollback'):
        r = sub.add_parser(name)
        r.add_argument('bank', choices=list(DATABASES))
        r.add_argument('number', type=int)
    args = parser.parse_args()

    if args.command == 'transfer':
        try:
            transfer(args.from_account, args.to_account, args.amount, args.crash, args.pause)
        except (firebird.driver.Error, LookupError) as e:
            print('not transferred, or not everywhere: %s' % ' '.join(str(e).split()), file=sys.stderr)
            return 1
        print('transferred %d' % args.amount)
    elif args.command == 'list':
        for (host, participants), banks in in_limbo().items():
            print('from %s:' % host)
            for path, number in participants:
                bank = bank_of(path)
                if bank is None:
                    print('  %s %d: not one of the banks' % (path, number))
                    continue
                con = connect(bank)
                try:
                    print('  %s %d: %s' % (bank, number, state(con.cursor(), number)))
                    con.commit()
                finally:
                    con.close()
    else:
        if not resolve(args.bank, args.number, args.command == 'commit'):
            print('%s has no such transaction of fbclient in limbo' % args.bank, file=sys.stderr)
            return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
