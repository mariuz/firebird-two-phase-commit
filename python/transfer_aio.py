"""transfer.py with asyncio: the same transfer and recovery, but every step is
done in all databases at the same time.

    python transfer_aio.py <from account> <to account> <amount>
    python transfer_aio.py --recover

It uses the same decision log and lock as transfer.py and Transfer.java, so
any of them can finish what another one left behind. Options and exit status
are those of transfer.py, with one difference: --crash half commits bank_a
alone before it ends, because done in parallel, the second phase has no
"half way".

Only with pyfirebirdsql: firebird-driver has no asyncio.
"""
import argparse
import asyncio
import sys
import uuid

import firebirdsql
import firebirdsql.aio
from firebirdsql.aio.fbcore import AsyncCursor, AsyncTransaction
from firebirdsql.consts import (
    isc_tpb_lock_timeout, isc_tpb_read_committed, isc_tpb_rec_version, isc_tpb_version3, isc_tpb_wait, isc_tpb_write)

from banks import DATABASES, ERRORS, FORMAT_ID, NATIVE, PASSWORD, USER
from transfer import RETRY_AFTER, Trouble, Unfinished, message

if NATIVE:
    raise SystemExit('transfer_aio.py needs pyfirebirdsql: firebird-driver has no asyncio')


async def connect(bank):
    host, port, path = DATABASES[bank].split(':', 2)
    return await firebirdsql.aio.connect(
        host=host, port=int(port), database=path, user=USER, password=PASSWORD, charset='UTF8')


async def close(con):
    try:
        await con.close()
    except ERRORS:
        pass                # it was lost before


async def each(function, items):
    """function(item) for all items at the same time. Returns the exceptions
    by item; the first one of a kind that is not a database error is raised."""
    results = await asyncio.gather(*(function(item) for item in items), return_exceptions=True)
    errors = dict((item, r) for item, r in zip(items, results) if isinstance(r, BaseException))
    for error in errors.values():
        if not isinstance(error, ERRORS + (LookupError,)):
            raise error
    return errors


class CoordinatorLock:
    """See CoordinatorLock in transfer.py."""
    TIMEOUT = 5

    @classmethod
    async def take(cls):
        self = cls()
        self.con = await connect('bank_a')
        try:
            transaction = AsyncTransaction(self.con)
            # pyfirebirdsql has no lock timeout among its isolation levels
            tpb = bytes([isc_tpb_version3, isc_tpb_write, isc_tpb_read_committed, isc_tpb_rec_version,
                         isc_tpb_wait, isc_tpb_lock_timeout, 4]) + cls.TIMEOUT.to_bytes(4, 'little')
            transaction.transaction_parameter_block = [tpb] * len(transaction.transaction_parameter_block)
            await transaction.begin()
            await AsyncCursor(transaction).execute('update tpc_coordinator set started_at = current_timestamp')
        except ERRORS:
            await self.close()
            raise
        return self

    async def close(self):
        await close(self.con)


class DecisionLog:
    """See DecisionLog in transfer.py."""
    @classmethod
    async def open(cls):
        self = cls()
        self.con = await connect('bank_a')
        return self

    async def _execute(self, sql, gtrid):
        cur = self.con.cursor()
        await cur.execute(sql, [gtrid])
        await cur.close()
        await self.con.commit()

    async def commit_decided(self, gtrid):
        await self._execute('insert into tpc_decisions (gtrid) values (?)', gtrid)

    async def forget(self, gtrid):
        await self._execute('delete from tpc_decisions where gtrid = ?', gtrid)

    async def decided(self):
        cur = self.con.cursor()
        await cur.execute('select gtrid from tpc_decisions')
        gtrids = {row[0] for row in await cur.fetchall()}
        await cur.close()
        await self.con.commit()
        return gtrids

    async def close(self):
        await close(self.con)


async def add_to_balance(con, account, amount):
    cur = con.cursor()
    await cur.execute('update accounts set balance = balance + ? where id = ?', [amount, account])
    if cur.rowcount != 1:
        raise LookupError('no account %s' % account)
    await cur.close()


async def balance(con, account):
    cur = con.cursor()
    await cur.execute('select balance from accounts where id = ?', [account])
    row = await cur.fetchone()
    await cur.close()
    await con.commit()
    return row[0]


async def commit_again(name, gtrid):
    """See commit_again() in transfer.py."""
    con = await connect(name)
    try:
        for xid in await con.tpc_recover():
            if (xid.format_id, xid.gtrid, xid.bqual) == (FORMAT_ID, gtrid, name):
                await con.tpc_commit(xid)
                return
    finally:
        await close(con)


async def transfer(banks, log, from_account, to_account, amount, trouble):
    gtrid = str(uuid.uuid4())
    names = list(banks)
    changes = {'bank_a': (from_account, -amount), 'bank_b': (to_account, amount)}
    begun = []

    async def work(name):
        con = banks[name]
        await con.tpc_begin(con.xid(FORMAT_ID, gtrid, name))
        begun.append(name)
        await add_to_balance(con, *changes[name])

    async def prepare(name):
        await banks[name].tpc_prepare()

    async def rollback(name):
        await banks[name].tpc_rollback()

    errors = await each(work, names)
    if not errors:
        trouble.at('working')
        errors = await each(prepare, names)                 # first phase, in all databases at once
    if errors:
        # Without its connection, a branch is rolled back by the server or, if
        # prepared, by the next recovery.
        await each(rollback, begun)
        raise next(iter(errors.values()))
    trouble.at('prepared')

    try:
        await log.commit_decided(gtrid)     # from here on there is no way back
    except ERRORS as e:
        raise Unfinished('the decision may not have been written: ' + message(e))
    trouble.at('decided')

    async def commit(name):
        await banks[name].tpc_commit()

    if trouble.crash == 'half':
        await commit(names[0])
        trouble.at('half')
    failed = await each(commit, names)                      # second phase, in all databases at once
    for pause in RETRY_AFTER:
        if not failed:
            break
        await asyncio.sleep(pause)
        errors = await each(lambda name: commit_again(name, gtrid), list(failed))
        failed = {name: errors.get(name) for name in failed if name in errors}
    if failed:
        raise Unfinished('decided, but not committed everywhere: '
                         + '; '.join('%s: %s' % (name, message(e)) for name, e in failed.items()))
    try:
        await log.forget(gtrid)
    except ERRORS:
        pass
    return gtrid


async def recover(log):
    """See recover() in transfer.py. The databases are recovered at the same time."""
    decided = await log.decided()
    banks = {}

    async def recover_bank(name):
        con = banks[name] = await connect(name)
        for xid in await con.tpc_recover():
            if xid.format_id != FORMAT_ID:
                continue
            if xid.gtrid in decided:
                await con.tpc_commit(xid)
                print('%s: committed %s' % (name, xid.gtrid))
            else:
                await con.tpc_rollback(xid)
                print('%s: rolled back %s' % (name, xid.gtrid))

    errors = await each(recover_bank, list(DATABASES))
    problems = {name: message(e) for name, e in errors.items()}
    if not problems:
        for gtrid in decided:
            await log.forget(gtrid)
    return banks, problems


async def run(args):
    try:
        lock = await CoordinatorLock.take()
    except ERRORS as e:
        raise SystemExit('cannot get the lock in bank_a, is another coordinator running? ' + message(e))
    log, banks = None, {}
    try:
        log = await DecisionLog.open()
        banks, problems = await recover(log)
        for name, problem in problems.items():
            print('recovery not complete, %s: %s' % (name, problem), file=sys.stderr)
        if problems:
            raise SystemExit(1 if args.recover else 'nothing transferred: all databases are needed')
        if not args.recover:
            from_account, to_account, amount = args.transfer
            gtrid = await transfer(banks, log, from_account, to_account, amount, Trouble(args.crash, args.pause))
            print('transferred %d (%s)' % (amount, gtrid))
            for name, account in (('bank_a', from_account), ('bank_b', to_account)):
                try:
                    print('%s account %d: %d' % (name, account, await balance(banks[name], account)))
                except ERRORS as e:
                    print('%s account %d: %s' % (name, account, message(e)))
    except Unfinished as e:
        print('not finished, run --recover: ' + str(e), file=sys.stderr)
        raise SystemExit(3)
    except (LookupError,) + ERRORS as e:
        raise SystemExit('nothing transferred: ' + message(e))
    finally:
        for con in banks.values():
            await close(con)
        if log:
            await log.close()
        await lock.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('transfer', nargs='*', type=int, metavar='from to amount')
    parser.add_argument('--recover', action='store_true', help='only finish interrupted transfers')
    parser.add_argument('--crash', choices=['prepared', 'decided', 'half'])
    parser.add_argument('--pause', choices=['working', 'prepared', 'decided'])
    args = parser.parse_args()
    if len(args.transfer) != (0 if args.recover else 3):
        parser.error('give two accounts and an amount, or --recover')
    asyncio.run(run(args))


if __name__ == '__main__':
    main()
