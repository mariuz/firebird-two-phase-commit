"""A transfer between two databases with two-phase commit, and its recovery.

    python transfer.py <from account> <to account> <amount> [--crash prepared|decided|half]
    python transfer.py --recover

The first account is in bank_a, the second one in bank_b. This program is the
coordinator: it decides whether the transfer is committed, and it alone.
"""
import argparse
import os
import uuid

import firebirdsql

from banks import FORMAT_ID, add_to_balance, balance, connect


class DecisionLog:
    """Global transactions whose commit was decided.

    A table of bank_a, written through a connection of its own: the decision
    has to be on disk before the second phase and must not be part of it.
    What is not in the table was not decided, and is rolled back
    ("presumed abort").
    """
    def __init__(self):
        self.con = connect('bank_a')

    def _execute(self, sql, gtrid):
        cur = self.con.cursor()
        cur.execute(sql, [gtrid])
        cur.close()
        self.con.commit()

    def commit_decided(self, gtrid):
        self._execute('insert into tpc_decisions (gtrid) values (?)', gtrid)

    def forget(self, gtrid):
        self._execute('delete from tpc_decisions where gtrid = ?', gtrid)

    def decided(self):
        cur = self.con.cursor()
        cur.execute('select gtrid from tpc_decisions')
        gtrids = {row[0] for row in cur.fetchall()}
        cur.close()
        self.con.commit()
        return gtrids

    def close(self):
        self.con.close()


def crash_if(point, crash):
    if point == crash:
        print('crash:', point, flush=True)
        os._exit(1)         # no clean-up at all, as in a real crash


def transfer(banks, log, from_account, to_account, amount, crash=None):
    gtrid = str(uuid.uuid4())       # the same for all branches of this transfer
    begun = []
    try:
        for name, con in banks.items():
            con.tpc_begin(con.xid(FORMAT_ID, gtrid, name))
            begun.append(con)
        add_to_balance(banks['bank_a'], from_account, -amount)
        add_to_balance(banks['bank_b'], to_account, amount)
        for con in begun:                               # first phase
            con.tpc_prepare()
    except Exception:
        for con in begun:
            con.tpc_rollback()
        raise
    crash_if('prepared', crash)

    log.commit_decided(gtrid)       # from here on there is no way back
    crash_if('decided', crash)

    for con in begun:                                   # second phase
        con.tpc_commit()
        crash_if('half', crash)
    log.forget(gtrid)
    return gtrid


def recover(banks, log):
    """Finish what an interrupted run left behind. Run it at start-up, while no
    other coordinator with the same FORMAT_ID is at work."""
    decided = log.decided()
    for name, con in banks.items():
        for xid in con.tpc_recover():
            if xid.format_id != FORMAT_ID:
                continue            # not ours
            if xid.gtrid in decided:
                con.tpc_commit(xid)
                print('%s: committed %s' % (name, xid.gtrid))
            else:
                con.tpc_rollback(xid)
                print('%s: rolled back %s' % (name, xid.gtrid))
    # Every branch is resolved now
    for gtrid in decided:
        log.forget(gtrid)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('transfer', nargs='*', type=int, metavar='from to amount')
    parser.add_argument('--crash', choices=['prepared', 'decided', 'half'])
    parser.add_argument('--recover', action='store_true', help='only finish interrupted transfers')
    args = parser.parse_args()
    if len(args.transfer) != (0 if args.recover else 3):
        parser.error('give two accounts and an amount, or --recover')

    banks = {name: connect(name) for name in ('bank_a', 'bank_b')}
    log = DecisionLog()
    try:
        recover(banks, log)
        if not args.recover:
            from_account, to_account, amount = args.transfer
            gtrid = transfer(banks, log, from_account, to_account, amount, args.crash)
            print('transferred %d (%s)' % (amount, gtrid))
            print('bank_a account %d: %d' % (from_account, balance(banks['bank_a'], from_account)))
            print('bank_b account %d: %d' % (to_account, balance(banks['bank_b'], to_account)))
    except firebirdsql.DatabaseError as e:
        raise SystemExit('nothing transferred: ' + str(e).strip())
    finally:
        log.close()
        for con in banks.values():
            con.close()


if __name__ == '__main__':
    main()
