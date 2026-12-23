"""A transfer between two databases with two-phase commit, and its recovery.

    python transfer.py <from account> <to account> <amount>
    python transfer.py --recover

The first account is in bank_a, the second one in bank_b. This program is the
coordinator: it decides whether the transfer is committed, and it alone.

Exit status: 0 done, 1 nothing transferred or recovery incomplete, 3 the
transfer is not finished and the next recovery will end it.

A commit of the second phase that fails is tried again at once, through a new
connection, for a few seconds. Only then is it left to the next recovery.

To see what happens when something goes wrong:

    --crash prepared|decided|half       end the program at this point
            between-prepares            ... after the first prepare
            recovering                  ... in the recovery, after the first branch it ends
    --pause working|prepared|decided    wait there for the Enter key; meanwhile stop
                                        a server, or start another coordinator
"""
import argparse
import os
import sys
import time
import uuid

from banks import DATABASES, ERRORS, FORMAT_ID, add_to_balance, balance, connect, cursor_with_lock_timeout


class Unfinished(Exception):
    """The transfer is neither complete nor undone: recovery will end it."""


def message(error):
    return ' '.join(str(error).split()) or type(error).__name__


def close(con):
    try:
        con.close()
    except ERRORS:
        pass                # it was lost before


class CoordinatorLock:
    """Only one coordinator at a time.

    Recovery cannot tell a transfer that crashed from one that another
    coordinator is working on. So every coordinator changes the same row of
    bank_a first, and leaves that transaction open until it ends. If it
    crashes, the server rolls the transaction back, and the lock is gone.
    """
    TIMEOUT = 5             # seconds; the server may need a moment to notice a crash

    def __init__(self):
        self.con = connect('bank_a')
        try:
            self.cur = cursor_with_lock_timeout(self.con, self.TIMEOUT)
            self.cur.execute('update tpc_coordinator set started_at = current_timestamp')
        except ERRORS:
            self.close()
            raise

    def close(self):
        close(self.con)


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
        close(self.con)


RETRY_AFTER = (0.2, 0.5, 1.5)   # seconds before each new try of the second phase


def commit_again(name, gtrid):
    """Commit the branch of this bank through a new connection.

    The first connection may be gone while the server keeps the branch in limbo.
    If the branch is not in limbo, the first commit got through and only its
    answer was lost: nobody else resolves our transactions while we hold the
    CoordinatorLock, and the server never ends a prepared one by itself.
    """
    con = connect(name)
    try:
        for xid in con.tpc_recover():
            if (xid.format_id, xid.gtrid, xid.bqual) == (FORMAT_ID, gtrid, name):
                con.tpc_commit(xid)
                return
    finally:
        close(con)


class Trouble:
    """The mishaps asked for on the command line."""
    def __init__(self, crash=None, pause=None):
        self.crash, self.pause = crash, pause

    def at(self, point):
        if point == self.pause:
            print('paused:', point, flush=True)
            sys.stdin.readline()
        if point == self.crash:
            print('crash:', point, flush=True)
            os._exit(1)     # no clean-up at all, as in a real crash


def transfer(banks, log, from_account, to_account, amount, trouble):
    gtrid = str(uuid.uuid4())       # the same for all branches of this transfer
    begun = []
    try:
        for name, con in banks.items():
            con.tpc_begin(con.xid(FORMAT_ID, gtrid, name))
            begun.append(con)
        add_to_balance(banks['bank_a'], from_account, -amount)
        add_to_balance(banks['bank_b'], to_account, amount)
        trouble.at('working')
        for i, con in enumerate(begun):                 # first phase
            con.tpc_prepare()
            if i == 0:
                trouble.at('between-prepares')
    except Exception:
        for con in begun:
            try:
                con.tpc_rollback()
            except ERRORS:
                # Go on with the others. Without its connection, this branch is
                # rolled back by the server or, if prepared, by the next recovery.
                pass
        raise
    trouble.at('prepared')

    try:
        log.commit_decided(gtrid)   # from here on there is no way back
    except ERRORS as e:
        # Was it written or not? Only the log can tell, so leave it to recovery.
        raise Unfinished('the decision may not have been written: ' + message(e))
    trouble.at('decided')

    failed = {}
    for name, con in banks.items():                     # second phase
        try:
            con.tpc_commit()
        except ERRORS as e:
            failed[name] = e        # not a "no", only a "not yet"
        trouble.at('half')
    for pause in RETRY_AFTER:
        if not failed:
            break
        time.sleep(pause)
        for name in list(failed):
            try:
                commit_again(name, gtrid)
                del failed[name]
            except ERRORS as e:
                failed[name] = e
    if failed:
        raise Unfinished('decided, but not committed everywhere: '
                         + '; '.join('%s: %s' % (name, message(e)) for name, e in failed.items()))
    try:
        log.forget(gtrid)
    except ERRORS:
        pass                        # the transfer is complete, and recovery will tidy up
    return gtrid


def recover(log, trouble=None):
    """Finish what an interrupted run left behind. The caller must hold the
    CoordinatorLock. Returns the connections, and the problems by bank."""
    decided = log.decided()
    banks, problems = {}, {}
    for name in DATABASES:
        try:
            con = banks[name] = connect(name)
            for xid in con.tpc_recover():
                if xid.format_id != FORMAT_ID:
                    continue        # not ours
                if xid.gtrid in decided:
                    con.tpc_commit(xid)
                    print('%s: committed %s' % (name, xid.gtrid))
                else:
                    con.tpc_rollback(xid)
                    print('%s: rolled back %s' % (name, xid.gtrid))
                if trouble:
                    trouble.at('recovering')
        except ERRORS as e:
            problems[name] = message(e)                 # go on with the others
    if not problems:
        # Every branch is resolved. Otherwise the decisions are still needed.
        for gtrid in decided:
            log.forget(gtrid)
    return banks, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('transfer', nargs='*', type=int, metavar='from to amount')
    parser.add_argument('--recover', action='store_true', help='only finish interrupted transfers')
    parser.add_argument('--crash', choices=['between-prepares', 'prepared', 'decided', 'half', 'recovering'])
    parser.add_argument('--pause', choices=['working', 'prepared', 'decided'])
    args = parser.parse_args()
    if len(args.transfer) != (0 if args.recover else 3):
        parser.error('give two accounts and an amount, or --recover')

    try:
        lock = CoordinatorLock()
    except ERRORS as e:
        raise SystemExit('cannot get the lock in bank_a, is another coordinator running? ' + message(e))
    log, banks = None, {}
    try:
        log = DecisionLog()
        trouble = Trouble(args.crash, args.pause)
        banks, problems = recover(log, trouble)
        for name, problem in problems.items():
            print('recovery not complete, %s: %s' % (name, problem), file=sys.stderr)
        if problems:
            raise SystemExit(1 if args.recover else 'nothing transferred: all databases are needed')
        if not args.recover:
            from_account, to_account, amount = args.transfer
            gtrid = transfer(banks, log, from_account, to_account, amount, trouble)
            print('transferred %d (%s)' % (amount, gtrid))
            for name, account in (('bank_a', from_account), ('bank_b', to_account)):
                try:
                    print('%s account %d: %d' % (name, account, balance(banks[name], account)))
                except ERRORS as e:             # the transfer is complete all the same
                    print('%s account %d: %s' % (name, account, message(e)))
    except Unfinished as e:
        print('not finished, run --recover: ' + str(e), file=sys.stderr)
        raise SystemExit(3)
    except (LookupError,) + ERRORS as e:
        raise SystemExit('nothing transferred: ' + message(e))
    finally:
        for con in banks.values():
            close(con)
        if log:
            log.close()
        lock.close()


if __name__ == '__main__':
    main()
