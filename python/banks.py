"""Where the two databases are, and how to connect to them."""
import os

import firebirdsql

# Tells the transactions of this project from those of other programs that
# prepare transactions in the same database. Same number in Banks.java.
FORMAT_ID = 20261

DATABASES = {
    # host:port:path
    'bank_a': os.environ.get('BANK_A', 'localhost:13051:/var/lib/firebird/data/bank_a.fdb'),
    'bank_b': os.environ.get('BANK_B', 'localhost:13052:/var/lib/firebird/data/bank_b.fdb'),
}
USER = os.environ.get('FB_USER', 'SYSDBA')
PASSWORD = os.environ.get('FB_PASSWORD', 'masterkey')


def connect(bank):
    host, port, path = DATABASES[bank].split(':', 2)
    return firebirdsql.connect(
        host=host, port=int(port), database=path, user=USER, password=PASSWORD, charset='UTF8')


def add_to_balance(con, account, amount):
    """One branch of a transfer: the work done in one database."""
    cur = con.cursor()
    cur.execute('update accounts set balance = balance + ? where id = ?', [amount, account])
    if cur.rowcount != 1:
        raise LookupError('no account %s' % account)
    cur.close()


def balance(con, account):
    cur = con.cursor()
    cur.execute('select balance from accounts where id = ?', [account])
    row = cur.fetchone()
    cur.close()
    con.commit()        # a SELECT opens a transaction too
    return row[0]
