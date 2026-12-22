"""The same transfer without two-phase commit: with an outbox.

    python outbox.py send <from account> <to account> <amount>
    python outbox.py deliver [--crash received]
    python outbox.py pending

send takes the money from the account in bank_a and, in the same ordinary
transaction, writes a message about it into the table outbox. Only bank_a is
needed. deliver hands every pending message to bank_b, which adds the money and
notes the message in its table inbox, again in one ordinary transaction; then
the message is marked as delivered in bank_a. Nothing is ever prepared.

A delivery can be repeated without harm: bank_b answers a message it has seen
with the answer it gave the first time. That covers a crash between the two
commits of a delivery (--crash received), and two deliverers at the same time.
If bank_b refuses the money, because the account does not exist, deliver gives
it back to the sender in bank_a: the outbox cannot undo, only compensate.

Between send and deliver the money is in neither account: pending shows how
much is on its way.

Exit status: 0 done, 1 refused (send) or not all delivered (deliver), 2 usage.
"""
import argparse
import os
import sys
import uuid

from banks import ERRORS, add_to_balance, connect
from transfer import close, message


def send(from_account, to_account, amount):
    """Returns the ID of the message."""
    con = connect('bank_a')
    try:
        message_id = str(uuid.uuid4())
        add_to_balance(con, from_account, -amount)
        cur = con.cursor()
        cur.execute('insert into outbox (message_id, from_account, to_account, amount) values (?, ?, ?, ?)',
                    [message_id, from_account, to_account, amount])
        con.commit()                # the debit and the message, or neither
        return message_id
    except BaseException:
        try:
            con.rollback()
        except ERRORS:
            pass
        raise
    finally:
        close(con)


def receive(con, message_id, account, amount):
    """The part of bank_b. Returns 'credited' or 'refused', the same answer
    every time for the same message."""
    cur = con.cursor()
    cur.execute('select outcome from inbox where message_id = ?', [message_id])
    row = cur.fetchone()
    if row:
        con.commit()
        return row[0].strip()               # seen before
    try:
        add_to_balance(con, account, amount)
        outcome = 'credited'
    except LookupError:
        con.rollback()
        outcome = 'refused'
        cur = con.cursor()
    # A second deliverer that got here first makes this insert fail on the
    # primary key, and the credit with it.
    cur.execute('insert into inbox (message_id, outcome) values (?, ?)', [message_id, outcome])
    con.commit()
    return outcome


def deliver(crash=None):
    """Returns the number of messages that could not be delivered."""
    sender = connect('bank_a')
    try:
        cur = sender.cursor()
        cur.execute("select message_id, from_account, to_account, amount from outbox "
                    "where state = 'pending' order by id")
        messages = cur.fetchall()
        sender.commit()
        if not messages:
            return 0
        try:
            receiver = connect('bank_b')
        except ERRORS as e:
            print('bank_b: %s; %d message(s) wait' % (message(e), len(messages)), file=sys.stderr)
            return len(messages)
        failed = 0
        try:
            for message_id, from_account, to_account, amount in messages:
                try:
                    outcome = receive(receiver, message_id, to_account, amount)
                except ERRORS as e:
                    print('%s not delivered: %s' % (message_id, message(e)), file=sys.stderr)
                    failed += 1
                    try:
                        receiver.rollback()
                    except ERRORS:
                        pass
                    continue
                if crash == 'received':
                    print('crash: received', flush=True)
                    os._exit(1)
                try:
                    cur = sender.cursor()
                    if outcome == 'refused':
                        add_to_balance(sender, from_account, amount)    # give it back
                    cur.execute("update outbox set state = ? where message_id = ? and state = 'pending'",
                                ['delivered' if outcome == 'credited' else 'refunded', message_id])
                    if cur.rowcount == 1:
                        sender.commit()
                        print('%s %s' % (message_id, outcome))
                    else:
                        sender.rollback()   # another deliverer marked it, and refunded it if needed
                except ERRORS as e:
                    # Most likely another deliverer is marking it now. If not, the next run does it.
                    print('%s %s, not marked: %s' % (message_id, outcome, message(e)), file=sys.stderr)
                    failed += 1
                    try:
                        sender.rollback()
                    except ERRORS:
                        pass
        finally:
            close(receiver)
        return failed
    finally:
        close(sender)


def pending():
    con = connect('bank_a')
    try:
        cur = con.cursor()
        cur.execute("select count(*), coalesce(sum(amount), 0) from outbox where state = 'pending'")
        count, amount = cur.fetchone()
        con.commit()
        return count, amount
    finally:
        close(con)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    s = sub.add_parser('send')
    for name in ('from_account', 'to_account', 'amount'):
        s.add_argument(name, type=int)
    d = sub.add_parser('deliver')
    d.add_argument('--crash', choices=['received'])
    sub.add_parser('pending')
    args = parser.parse_args()

    if args.command == 'send':
        try:
            message_id = send(args.from_account, args.to_account, args.amount)
        except (ERRORS + (LookupError,)) as e:
            print('nothing sent: %s' % message(e), file=sys.stderr)
            return 1
        print('sent %d (%s)' % (args.amount, message_id))
    elif args.command == 'deliver':
        return 1 if deliver(args.crash) else 0
    else:
        count, amount = pending()
        print('pending: %d message(s), %d on the way' % (count, amount))
    return 0


if __name__ == '__main__':
    sys.exit(main())
