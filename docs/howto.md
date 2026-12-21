# How to use it

The complete programs are [transfer.py](../python/transfer.py) and
[Transfer.java](../java/src/main/java/demo/Transfer.java). This page explains the parts.

## The calls

Python has the two-phase commit methods of the DB API
([PEP 249](https://peps.python.org/pep-0249/#optional-two-phase-commit-extensions)) on the connection. Java has
JTA's `XAResource`, which an `XAConnection` provides.

| Step | Python (`con`) | Java (`resource`) |
|---|---|---|
| connect | `firebirdsql.connect(...)` | `new FBXADataSource()`, then `getXAConnection()` |
| make an ID | `xid = con.xid(format_id, gtrid, bqual)` | your own class that implements `Xid` |
| start | `con.tpc_begin(xid)` | `resource.start(xid, TMNOFLAGS)` |
| end of the work | nothing to call | `resource.end(xid, TMSUCCESS)` |
| first phase | `con.tpc_prepare()` | `resource.prepare(xid)` |
| second phase | `con.tpc_commit()` | `resource.commit(xid, false)` |
| give up | `con.tpc_rollback()` | `resource.rollback(xid)` |
| what is in limbo? | `con.tpc_recover()` | `resource.recover(TMSTARTRSCAN \| TMENDRSCAN)` |
| resolve it | `con.tpc_commit(xid)`, `con.tpc_rollback(xid)` | `resource.commit(xid, false)`, `resource.rollback(xid)` |

### Python

```python
import uuid
import firebirdsql

con = firebirdsql.connect(host='localhost', port=13051, user='SYSDBA', password='masterkey',
                          database='/var/lib/firebird/data/bank_a.fdb')

con.tpc_begin(con.xid(20261, str(uuid.uuid4()), 'bank_a'))
cur = con.cursor()
cur.execute('update accounts set balance = balance - ? where id = ?', [50, 1])
con.tpc_prepare()
con.tpc_commit()
```

`firebirdsql.aio` has the same methods as coroutines (`await con.tpc_begin(...)`), except `xid()`.

### Java

```java
FBXADataSource dataSource = new FBXADataSource();
dataSource.setServerName("localhost");
dataSource.setPortNumber(13051);
dataSource.setDatabaseName("/var/lib/firebird/data/bank_a.fdb");
dataSource.setUser("SYSDBA");
dataSource.setPassword("masterkey");

XAConnection xaConnection = dataSource.getXAConnection();
XAResource resource = xaConnection.getXAResource();
Xid xid = BankXid.of(UUID.randomUUID().toString(), "bank_a");

try (Connection connection = xaConnection.getConnection()) {
    resource.start(xid, XAResource.TMNOFLAGS);
    Banks.addToBalance(connection, 1, -50);     // ordinary JDBC
    resource.end(xid, XAResource.TMSUCCESS);
}
resource.prepare(xid);
resource.commit(xid, false);
```

`BankXid` and `Banks` are classes of this sample.

## The coordinator

The order is what counts. From `transfer.py`:

```python
try:
    for name, con in banks.items():
        con.tpc_begin(con.xid(FORMAT_ID, gtrid, name))
        begun.append(con)
    add_to_balance(banks['bank_a'], from_account, -amount)
    add_to_balance(banks['bank_b'], to_account, amount)
    for con in begun:                               # first phase: all of them ...
        con.tpc_prepare()
except Exception:
    for con in begun:                               # ... or none
        con.tpc_rollback()
    raise

log.commit_decided(gtrid)                           # on disk, in a transaction of its own

for con in begun:                                   # second phase
    con.tpc_commit()
log.forget(gtrid)
```

And at start-up, before any new transfer:

```python
decided = log.decided()
for con in banks.values():
    for xid in con.tpc_recover():
        if xid.format_id != FORMAT_ID:
            continue                                # another program's
        if xid.gtrid in decided:
            con.tpc_commit(xid)
        else:
            con.tpc_rollback(xid)
for gtrid in decided:
    log.forget(gtrid)
```

## Mistakes to avoid

**Committing one participant before all are prepared.** Then a failure to prepare the next one leaves half a
transfer. This is the one rule everything depends on.

**Treating an error in the second phase as a failure.** After the decision, an error from `commit` means "not yet",
not "no". Do not roll back the others. Leave the entry in the log and let recovery finish.

**Running recovery beside a coordinator that is working.** Recovery cannot tell a crashed transfer from one that
is between its two phases right now. Run it at start-up, with one coordinator per format ID.

**Rolling back what is not yours.** Other programs may prepare transactions in the same database. Check the format
ID.

**Reusing an ID.** Firebird does not refuse it, and [Jaybird stumbles over it](interoperability.md#never-use-an-id-twice).
Use a UUID.

**Forgetting recovery altogether.** The first crash then blocks the affected rows for everyone, until an
administrator [resolves it by hand](operations.md).

### In Python

* `commit()`, `rollback()` and `begin()` raise `ProgrammingError` between `tpc_begin()` and the end of the
  transaction, and so does any statement after `tpc_prepare()`.
* `tpc_begin()` must be called outside of a transaction, and a `SELECT` opens one. Call `commit()` first.
* Closing the connection rolls back a transaction that is not prepared, and leaves a prepared one in limbo.

### In Java

* Preparing a statement in auto-commit mode starts a local transaction, after which `resource.start()` fails with
  `Transaction already started`. For statements that are kept over several transactions, prepare them with
  auto-commit off, commit, and switch auto-commit on again, as `Bench.java` does.
* `resource.end()` is needed before `prepare`, `commit` or `rollback`.
* `resource.commit(xid, true)` is the single-phase commit, for a transaction that was not prepared. The second
  phase is `commit(xid, false)`.
