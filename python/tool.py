"""One step of a two-phase commit at a time. Tool.java has the same commands.

    python tool.py prepare  <bank> <gtrid> <bqual> <account> <amount>
    python tool.py recover  <bank>
    python tool.py commit   <bank> <gtrid> <bqual>
    python tool.py rollback <bank> <gtrid> <bqual>
    python tool.py balance  <bank> <account>

`prepare` changes a balance, prepares the transaction and disconnects: the
transaction stays in limbo until `commit` or `rollback`, of either tool.
An ID given as hex:... stands for these bytes.
"""
import sys

from banks import FORMAT_ID, add_to_balance, balance, connect


# The driver gives IDs as str. Bytes that are not UTF-8, as other software may
# use, are kept with surrogateescape.
def parse_id(arg):
    if arg.startswith('hex:'):
        return bytes.fromhex(arg[4:]).decode('utf-8', 'surrogateescape')
    return arg


def to_hex(s):
    return s.encode('utf-8', 'surrogateescape').hex()


def main(command, bank, *args):
    con = connect(bank)
    try:
        if command == 'prepare':
            gtrid, bqual, account, amount = args
            con.tpc_begin(con.xid(FORMAT_ID, parse_id(gtrid), parse_id(bqual)))
            add_to_balance(con, int(account), int(amount))
            con.tpc_prepare()
        elif command == 'recover':
            for xid in con.tpc_recover():
                print(xid.format_id, 'hex:' + to_hex(xid.gtrid), 'hex:' + to_hex(xid.bqual), sep='\t')
        elif command == 'commit':
            con.tpc_commit(con.xid(FORMAT_ID, *map(parse_id, args)))
        elif command == 'rollback':
            con.tpc_rollback(con.xid(FORMAT_ID, *map(parse_id, args)))
        elif command == 'balance':
            print(balance(con, int(args[0])))
        else:
            raise SystemExit(__doc__)
    finally:
        con.close()


if __name__ == '__main__':
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
