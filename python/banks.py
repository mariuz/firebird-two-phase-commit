"""Where the two databases are, and how to connect to them.

With DRIVER=firebird-driver in the environment, the programs use that driver
instead of pyfirebirdsql, see native.py.

bank_b can also be a PostgreSQL database: BANK_B=postgresql://user:password@host:port/database
Then transfer.py and init.py use psycopg for it, whose tpc_* methods are the
same as those of the Firebird drivers. The other programs need Firebird.
"""
import os

import firebirdsql
from firebirdsql.consts import (
    isc_tpb_lock_timeout, isc_tpb_read_committed, isc_tpb_rec_version, isc_tpb_version3, isc_tpb_wait, isc_tpb_write)
from firebirdsql.fbcore import Cursor, Transaction

DRIVER = os.environ.get('DRIVER', 'pyfirebirdsql')
if DRIVER not in ('pyfirebirdsql', 'firebird-driver'):
    raise SystemExit('DRIVER must be pyfirebirdsql or firebird-driver')
NATIVE = DRIVER == 'firebird-driver'
if NATIVE:
    import native

DATABASES = {
    # host:port:path, or a postgresql:// URL
    'bank_a': os.environ.get('BANK_A', 'localhost:13051:/var/lib/firebird/data/bank_a.fdb'),
    'bank_b': os.environ.get('BANK_B', 'localhost:13052:/var/lib/firebird/data/bank_b.fdb'),
}


def is_postgresql(bank):
    return DATABASES[bank].startswith('postgresql:')


# What the driver raises when the server refuses something, or is gone
ERRORS = (native.Error if NATIVE else firebirdsql.Error, OSError)
if any(map(is_postgresql, DATABASES)):
    import psycopg
    ERRORS += (psycopg.Error,)

# Tells the transactions of this project from those of other programs that
# prepare transactions in the same database. Same number in Banks.java.
FORMAT_ID = 20261

USER = os.environ.get('FB_USER', 'SYSDBA')
PASSWORD = os.environ.get('FB_PASSWORD', 'masterkey')


def connect(bank):
    if is_postgresql(bank):
        return psycopg.connect(DATABASES[bank])
    host, port, path = DATABASES[bank].split(':', 2)
    if NATIVE:
        return native.Connection(host, int(port), path, USER, PASSWORD, 'UTF8')
    return firebirdsql.connect(
        host=host, port=int(port), database=path, user=USER, password=PASSWORD, charset='UTF8')


def cursor_with_lock_timeout(con, seconds):
    """A cursor in a transaction of its own that waits this long for a lock."""
    if NATIVE:
        return con.transaction(lock_timeout=seconds).cursor()
    transaction = Transaction(con)
    # pyfirebirdsql has no lock timeout among its isolation levels
    tpb = bytes([isc_tpb_version3, isc_tpb_write, isc_tpb_read_committed, isc_tpb_rec_version,
                 isc_tpb_wait, isc_tpb_lock_timeout, 4]) + seconds.to_bytes(4, 'little')
    transaction.transaction_parameter_block = [tpb] * len(transaction.transaction_parameter_block)
    transaction.begin()
    return Cursor(transaction)


def sql(con, text):
    """psycopg wants %s where the Firebird drivers want ?"""
    return text.replace('?', '%s') if type(con).__module__.startswith('psycopg') else text


def add_to_balance(con, account, amount):
    """One branch of a transfer: the work done in one database."""
    cur = con.cursor()
    cur.execute(sql(con, 'update accounts set balance = balance + ? where id = ?'), [amount, account])
    if cur.rowcount != 1:
        raise LookupError('no account %s' % account)
    cur.close()


def balance(con, account):
    cur = con.cursor()
    cur.execute(sql(con, 'select balance from accounts where id = ?'), [account])
    row = cur.fetchone()
    cur.close()
    con.commit()        # a SELECT opens a transaction too
    return row[0]
