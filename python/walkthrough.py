"""Watch two-phase commit from the outside: `python walkthrough.py`.

Makes a transfer from account 1 in bank_a to account 1 in bank_b, one step at a
time, and shows after each step

    sent        the protocol operations that the driver sent to the servers
    stored      the rows of RDB$TRANSACTIONS: 1 in limbo, 2 committed, 3 rolled back
    others see  what another connection gets when it reads the two accounts

First with an ordinary end, then with a crash after the first phase and
recovery. docs/internals.md explains the output.
"""
import uuid

import firebirdsql

from banks import DATABASES, FORMAT_ID, add_to_balance, connect

# The driver's methods that send an operation, and the names in Firebird's protocol.h
OPERATIONS = {
    '_op_transaction': 'op_transaction',
    '_op_prepare2': 'op_prepare2',
    '_op_commit': 'op_commit',
    '_op_rollback': 'op_rollback',
    '_op_reconnect': 'op_reconnect',
    '_op_detach': 'op_detach',
}


def watch(con, bank, sent):
    """Write down every operation of interest that this connection sends."""
    def wrap(method, name):
        def call(*args, **kwargs):
            sent.append('%s %s' % (bank, name))
            return method(*args, **kwargs)
        return call
    for attribute, name in OPERATIONS.items():
        if hasattr(con, attribute):
            setattr(con, attribute, wrap(getattr(con, attribute), name))
    return con


def query(bank, sql):
    con = connect(bank)
    try:
        cur = con.cursor()
        cur.execute(sql)
        return cur.fetchall()
    finally:
        con.close()


def read_balance(bank):
    try:
        return str(query(bank, 'select balance from accounts where id = 1')[0][0])
    except firebirdsql.DatabaseError as e:
        return 'ERROR ' + ' '.join(str(e).split())


def show(step, sent):
    print('\n' + step)
    print('    sent        ' + (', '.join(sent) or '-'))
    sent.clear()
    for bank in DATABASES:
        rows = query(bank, 'select rdb$transaction_id, rdb$transaction_state from rdb$transactions order by 1')
        print('    stored      %s: %s' % (bank, ', '.join('transaction %d state %d' % tuple(r) for r in rows) or '-'))
    for bank in DATABASES:
        print('    others see  %s: %s' % (bank, read_balance(bank)))


def main():
    sent = []
    print('Firebird', query('bank_a', "select rdb$get_context('SYSTEM', 'ENGINE_VERSION') from rdb$database")[0][0])

    print('\n=== An ordinary transfer')
    banks = {bank: watch(connect(bank), bank, sent) for bank in DATABASES}
    show('Before', sent)
    gtrid = str(uuid.uuid4())
    for bank, con in banks.items():
        con.tpc_begin((FORMAT_ID, gtrid, bank))
    add_to_balance(banks['bank_a'], 1, -10)
    add_to_balance(banks['bank_b'], 1, 10)
    show('After the work', sent)
    for bank, con in banks.items():
        con.tpc_prepare()
        show('%s prepared' % bank, sent)
    for bank, con in banks.items():
        con.tpc_commit()
        show('%s committed' % bank, sent)

    print('\n=== A crash after the first phase')
    gtrid = str(uuid.uuid4())
    for bank, con in banks.items():
        con.tpc_begin((FORMAT_ID, gtrid, bank))
    add_to_balance(banks['bank_a'], 1, -10)
    add_to_balance(banks['bank_b'], 1, 10)
    for con in banks.values():
        con.tpc_prepare()
    for con in banks.values():
        con.sock.close()        # the network is gone, or the program
    show('Both prepared, connections lost', sent)
    banks = {bank: watch(connect(bank), bank, sent) for bank in DATABASES}
    for bank, con in banks.items():
        for xid in con.tpc_recover():
            if xid.gtrid == gtrid:
                sent.clear()    # without the search for it
                con.tpc_commit(xid)
        show('%s recovered' % bank, sent)
    for con in banks.values():
        con.close()


if __name__ == '__main__':
    main()
