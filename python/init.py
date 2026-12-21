"""Create the tables, or reset them: `python init.py [accounts] [balance]`."""
import sys

from banks import DATABASES, connect


def init(accounts=100, balance=1000):
    for bank in DATABASES:
        con = connect(bank)
        # Rows changed by a transaction in limbo cannot even be read, so
        # leftovers of an interrupted run have to go first.
        for xid in con.tpc_recover():
            con.tpc_rollback(xid)
        cur = con.cursor()
        cur.execute("""recreate table accounts (
            id integer not null primary key,
            balance bigint not null check (balance >= 0))""")
        # The decision log of the coordinator, see transfer.py
        cur.execute("""recreate table tpc_decisions (
            gtrid varchar(64) character set ascii not null primary key,
            decided_at timestamp default current_timestamp not null)""")
        # The row that a coordinator locks while it runs, see transfer.py
        cur.execute('recreate table tpc_coordinator (started_at timestamp)')
        con.commit()
        cur.execute('insert into tpc_coordinator values (null)')
        cur.execute("""execute block (n integer = ?, b bigint = ?) as
            declare i integer = 1;
            begin
              while (i <= n) do begin
                insert into accounts values (:i, :b);
                i = i + 1;
              end
            end""", [accounts, balance])
        con.commit()
        con.close()


if __name__ == '__main__':
    init(*map(int, sys.argv[1:]))
    print('Tables created in', ', '.join(DATABASES))
