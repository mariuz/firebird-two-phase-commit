"""firebird-driver, the official driver for Python, with the tpc_* methods of the DB-API.

firebird-driver uses Firebird's own client library, fbclient. Its public class
DistributedTransactionManager can prepare and commit transactions in several
databases, but gives them no ID of ours: fbclient notes the names of the
databases instead. A coordinator could not tell after a crash which transfer a
transaction belongs to. One layer below, in firebird.driver.interfaces, are the
calls of fbclient that this needs:

    iTransaction.prepare(message)               the ID is the message
    iAttachment.reconnect_transaction(number)   take over a transaction in limbo

They are reached through the attributes _tra and _att, which are not part of
the public interface: another version of the driver may change them.

Environment: FBCLIENT is the path of the library, if it is not found by itself.
"""
import os

import firebird.driver
from firebird.driver import Isolation, driver_config, tpb
from firebirdsql.tpc import RECOVER_QUERY, Xid, description_to_xid, find_xid, to_xid, xid_to_description

Error = firebird.driver.Error
if os.environ.get('FBCLIENT'):
    driver_config.fb_client_library.value = os.environ['FBCLIENT']


def client_version():
    """Loads the library, so this fails if there is none."""
    return '%d.%d' % firebird.driver.get_api().util.get_client_version()


class Cursor(firebird.driver.Cursor):
    def prep(self, sql):
        return self.prepare(sql)


class Transaction:
    """One transaction at a time. A connection can have several of these."""
    def __init__(self, con, default_tpb):
        self.con = con
        self.manager = con.transaction_manager(default_tpb)
        self.xid = None
        self.prepared = False

    def cursor(self):
        return Cursor(self.con, self.manager)

    def tpc_begin(self, xid):
        if self.manager.is_active():
            # begin() would end it with the default action of firebird-driver: a commit
            raise firebird.driver.InterfaceError('a transaction is still active: commit or roll back first')
        self.manager.begin()
        self.xid = to_xid(xid)

    def tpc_prepare(self):
        self.manager._tra.prepare(xid_to_description(self.xid))
        self.prepared = True

    def commit(self):
        if self.manager.is_active():
            self.manager.commit()
        self.prepared = False

    def rollback(self):
        if self.manager.is_active():
            self.manager.rollback()
        self.prepared = False

    def leave(self):
        """Before a disconnect. What is prepared has to stay in limbo, but the
        driver would end it, and so would fbclient once nothing refers to it.
        So hide it from the driver, and keep it until the connection is closed."""
        if self.prepared:
            self.left, self.manager._tra = self.manager._tra, None
        else:
            self.rollback()


class Connection:
    def __init__(self, host, port, path, user, password, charset):
        self.con = firebird.driver.connect(
            'inet://%s:%d/%s' % (host, port, path), user=user, password=password, charset=charset)
        self.transactions = []
        self.main = self.transaction()

    def transaction(self, isolation=Isolation.READ_COMMITTED_RECORD_VERSION, lock_timeout=-1):
        self.transactions.append(Transaction(self.con, tpb(isolation, lock_timeout)))
        return self.transactions[-1]

    def cursor(self):
        return self.main.cursor()

    def commit(self):
        self.main.commit()

    def rollback(self):
        self.main.rollback()

    @staticmethod
    def xid(format_id, gtrid, bqual):
        return Xid(format_id, gtrid, bqual)

    def tpc_begin(self, xid):
        self.main.tpc_begin(xid)

    def tpc_prepare(self):
        self.main.tpc_prepare()

    def tpc_commit(self, xid=None):
        if xid is None:
            self.main.commit()
        else:
            self._reconnect(xid).commit()

    def tpc_rollback(self, xid=None):
        if xid is None:
            self.main.rollback()
        else:
            self._reconnect(xid).rollback()

    def tpc_recover(self):
        """IDs of the transactions in limbo, oldest first."""
        cur = self.cursor()
        cur.execute(RECOVER_QUERY)
        rows = cur.fetchall()
        cur.close()
        self.commit()
        xids = [description_to_xid(description, transaction_id) for transaction_id, description in rows]
        return [xid for xid in xids if xid is not None]

    def _reconnect(self, xid):
        xid = to_xid(xid)
        # An ID from tpc_recover() knows its transaction
        number = xid.transaction_id or find_xid(xid, self.tpc_recover()).transaction_id
        return self.con._att.reconnect_transaction(number.to_bytes(8, 'little'))

    def close(self):
        try:
            for transaction in self.transactions:
                transaction.leave()
        finally:
            self.con.close()
