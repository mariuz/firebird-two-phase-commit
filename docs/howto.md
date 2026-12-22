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

### With firebird-driver

[firebird-driver](https://github.com/FirebirdSQL/python3-driver) is the official driver for Python. It uses Firebird's own
client library, `fbclient`, which has to be installed. It has no `tpc_*` methods, but two ways to do two-phase commit.

**`DistributedTransactionManager`**, its public interface, runs one transaction over several connections:

```python
from firebird.driver import DistributedTransactionManager, connect

with DistributedTransactionManager([con_a, con_b]) as manager:
    manager.begin()
    manager.cursor(con_a).execute('update accounts set balance = balance - 50 where id = 1')
    manager.cursor(con_b).execute('update accounts set balance = balance + 50 where id = 2')
    manager.commit()            # prepares both, then commits both
```

That is short, and enough if a person resolves what a crash leaves behind. But `prepare()` takes no ID: `fbclient` stores the
names of the computer and of the databases instead. A program cannot tell which transfer such a transaction belongs to, there
is no decision log, and the other two drivers do not list it.

**The calls below it** accept an ID. [native.py](../python/native.py) uses them to give firebird-driver the `tpc_*` methods, with
IDs in the same format as the others:

| | |
|---|---|
| `con.main_transaction._tra.prepare(message)` | prepare, and store the message |
| `con._att.reconnect_transaction(number)` | take over a transaction in limbo; the number as 8 bytes, least significant first |

So all programs of this sample run with it:

```bash
DRIVER=firebird-driver python python/transfer.py 1 2 50
```

`FBCLIENT` is the path of the library, if it is not found by itself. That of Firebird 5 works with all servers from 3 to 6. The leading underscores say that `_tra` and `_att` are not
part of the public interface: a new version may change them, so `requirements.txt` names an exact one. One more thing to
know: the driver ends every open transaction when it closes a connection, also a prepared one. `native.py` hides it first.

### With asyncio

pyfirebirdsql has the same methods in `firebirdsql.aio`, as coroutines. [transfer_aio.py](../python/transfer_aio.py) is
`transfer.py` with them: it begins, prepares and commits in both databases at the same time, with `asyncio.gather()`.

```python
con = await firebirdsql.aio.connect(host=..., database=..., user=..., password=...)
await con.tpc_begin(con.xid(FORMAT_ID, gtrid, 'bank_a'))     # xid() is not a coroutine
...
results = await asyncio.gather(*(con.tpc_prepare() for con in banks.values()), return_exceptions=True)
```

With `return_exceptions=True`, one failed prepare does not cancel the other ones, so every branch is in a known state
before the rollback. The rest is the same as in `transfer.py`: the decision is written between the two phases, never at
the same time as one of them. It uses the same decision log and lock, so it can finish what another program left
behind, and the other way round. firebird-driver has no asyncio, so this one runs only with pyfirebirdsql, whose
asyncio `tpc_*` methods came with the same pull request as the others.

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

### Firebird and PostgreSQL

PostgreSQL can prepare a transaction too, and [psycopg](https://www.psycopg.org/psycopg3/) has the same `tpc_*`
methods as the Firebird drivers. So `transfer.py` makes a transfer between Firebird and PostgreSQL without a change:
only [banks.py](../python/banks.py) connects bank_b with psycopg when `BANK_B` is a `postgresql://` URL.

```bash
export BANK_B=postgresql://postgres:masterkey@localhost:13053/bank_b
python python/init.py                     # the accounts in PostgreSQL
python python/transfer.py 1 2 50
python python/transfer.py 1 2 50 --crash decided
python python/transfer.py --recover
```

What to know:

* **PostgreSQL refuses `PREPARE TRANSACTION` unless `max_prepared_transactions` is above 0.** It is 0 by default;
  [compose.yaml](../compose.yaml) sets it to 20. It must be at least the number of transactions that can be prepared
  at the same time.
* **The ID is text.** psycopg turns the three parts into one string,
  `20261_<gtrid in base64>_<bqual in base64>`, the format of PostgreSQL's JDBC driver, and `pg_prepared_xacts` shows it.
  An ID of another program that is not in this format comes back from `tpc_recover()` with `format_id` `None`.
* **`pg_prepared_xacts` lists the prepared transactions of every program and every database of the server.** Recovery
  only touches those with format 20261. `test_others_left_alone` prepares one by hand with `PREPARE TRANSACTION`,
  and checks that it is still there after recovery.
* **The decision log and the lock stay in bank_a**, which must be Firebird.
* A prepared transaction keeps its locks in PostgreSQL as in Firebird, and also holds back `VACUUM`: do not leave one
  behind for long. It survives a restart of the server; `PostgresqlTest` restarts it to check.

Only `transfer.py` and `init.py` work with PostgreSQL; the Java programs, `transfer_aio.py` and `outbox.py` need
Firebird for both banks.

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
        try:
            con.tpc_rollback()
        except ERRORS:
            pass                                    # go on with the others
    raise

try:
    log.commit_decided(gtrid)                       # on disk, in a transaction of its own
except ERRORS as e:
    raise Unfinished(...)                           # written or not? Recovery will see

problems = []
for name, con in banks.items():                     # second phase
    try:
        con.tpc_commit()
    except ERRORS as e:
        problems.append(...)                        # not a "no", only a "not yet"
if problems:
    raise Unfinished(...)                           # the entry stays in the log
log.forget(gtrid)
```

And at start-up, before any new transfer, with the [lock](architecture.md#one-coordinator-at-a-time) held:

```python
decided = log.decided()
for name in DATABASES:
    try:
        con = connect(name)
        for xid in con.tpc_recover():
            if xid.format_id != FORMAT_ID:
                continue                            # another program's
            if xid.gtrid in decided:
                con.tpc_commit(xid)
            else:
                con.tpc_rollback(xid)
    except ERRORS as e:
        problems[name] = e                          # go on with the others
if not problems:
    for gtrid in decided:                           # otherwise they are still needed
        log.forget(gtrid)
```

### What to tell the caller

There are three outcomes, not two:

| Failure | Tell the caller |
|---|---|
| before the decision | nothing was transferred; it can be tried again |
| while the decision is written | unknown until recovery: do **not** try again |
| after the decision | the transfer will be completed: do **not** try again |

Reporting one of the last two as an ordinary failure invites the user to do it again, and to transfer the money twice.

## With a transaction manager

In Java the coordinator is usually not your own code. A transaction manager, such as Narayana inside an application
server, calls `prepare` and `commit`, keeps the decisions in its own log, and runs the recovery.
[NarayanaTransfer.java](../java/src/main/java/demo/NarayanaTransfer.java) makes the same transfer with Narayana 7
alone, outside a server:

```java
TransactionManager tm = com.arjuna.ats.jta.TransactionManager.transactionManager();
tm.begin();
Transaction transaction = tm.getTransaction();
for (var bank : banks.entrySet()) {
    transaction.enlistResource(new BankResource(bank.getKey(), bank.getValue().getXAResource()));
    try (Connection connection = bank.getValue().getConnection()) {
        Banks.addToBalance(connection, ...);
    }
}
tm.commit();        // prepare in both, write the log, commit in both
```

```bash
java -cp java/target/demo.jar demo.NarayanaTransfer 1 1 10
java -cp java/target/demo.jar demo.NarayanaTransfer 1 1 10 --crash decided
java -cp java/target/demo.jar demo.NarayanaTransfer --recover
```

What changes compared with `Transfer.java`:

* **The decision log is a folder of files**, Narayana's object store, given by `NARAYANA_STORE`. It does not live in
  bank_a, so it needs a backup of its own, and it must be on a disk that survives the computer.
* **Narayana makes the transaction IDs.** Their format ID is 131077 and their branch qualifier holds the *node name*
  of the program, `bank-demo` here. Its recovery ends only branches with its own node name, so every process that
  shares the databases needs its own. `transfer.py` and `Transfer.java` skip every format ID but 20261. So the two
  kinds of coordinator can work on the same databases without touching each other's transactions:
  `test_others_left_alone` crashes both and recovers them in either order.
* **Recovery is a scan in two passes**, with a pause between them. The first lists what is in limbo in each database,
  through `XAResourceRecoveryHelper`, which gives Narayana a connection to each bank. The second commits what the log
  has decided, and rolls back the prepared branches of this node that the log does not know (presumed abort).
  Narayana waits a while before that rollback, in case the log of a transaction under way is not written yet; the
  sample sets the wait to 0, since nothing else of its node runs at the same time. In a server the scan runs every
  two minutes in the background.
* **The resource must be `Serializable`.** Otherwise the log keeps only the Xid, and recovery has to find it again in
  the list of `recover()`. A branch that was committed in the usual way leaves no row in Firebird, so after a crash
  between the two commits the branch that went through would never be found, and Narayana would keep the transaction
  in its log for ever. `BankResource` is serializable and only remembers the name of its bank: in recovery it
  connects again, its `commit` gets `XAER_NOTA`, and Narayana takes that as "committed before". In a server, the
  data source's recovery settings do this job.

Jaybird's `recover()` also lists the transactions resolved by an earlier recovery, so on every scan Narayana tries to
roll back the old ones of its node again, and logs two warnings for each. They do no harm; the reason is in
[the reports about Jaybird](jaybird-reports/README.md#3-what-narayana-makes-of-it).

## Without two-phase commit: the outbox

When the second database may change a little later, there is a simpler way. [outbox.py](../python/outbox.py) does
the same transfer with ordinary transactions only:

```bash
python python/outbox.py send 1 1 10       # bank_a: debit, and a message in the table outbox
python python/outbox.py pending           # 1 message(s), 10 on the way
python python/outbox.py deliver           # bank_b: credit, and the message in the table inbox
```

```mermaid
sequenceDiagram
    participant S as send
    participant A as bank_a
    participant D as deliver
    participant B as bank_b
    S->>A: debit account, insert into outbox
    S->>A: commit
    D->>A: pending messages?
    D->>B: seen this message? if not: credit, insert into inbox
    D->>B: commit
    D->>A: mark it delivered
    D->>A: commit
```

Each step is one ordinary transaction in one database. What makes it safe:

* **The debit and the message are one transaction.** There is no money taken without a message, and no message
  without the money.
* **A message can be delivered twice.** If `deliver` crashes after bank_b's commit, the message is still pending, and
  the next run hands it over again. bank_b looks it up in `inbox` first and gives the same answer as the first time,
  without adding the money again. The primary key of `inbox` keeps two deliverers at the same time from crediting it
  twice.
* **There is no undo, only compensation.** When bank_b refuses (here: there is no such account), it notes the refusal
  in `inbox`, and `deliver` gives the money back in bank_a, in the same transaction that marks the message.

How the two compare in this sample:

| | Two-phase commit (`transfer.py`) | Outbox (`outbox.py`) |
|---|---|---|
| when bank_b changes | at the same moment as bank_a | later, when `deliver` runs |
| while bank_b is down | no transfer at all | transfers are sent; they wait |
| a refusal by bank_b | nothing happens anywhere | the money goes out and comes back |
| money in neither account | only after a crash, until recovery | between every send and its delivery |
| rows locked in limbo after a crash | yes, until recovery | never |
| what is needed | prepared transactions, a decision log, a coordinator that comes back | a table in each database, a deliverer that runs again |
| what the receiver must do | nothing special | recognise a message it has seen |

`OutboxTest` in the tests shows each of these points: a crash after the credit, bank_b out of reach, a refund, and
two deliverers at once.

## Mistakes to avoid

**Committing one participant before all are prepared.** Then a failure to prepare the next one leaves half a
transfer. This is the one rule everything depends on.

**Treating an error in the second phase as a failure.** After the decision, an error from `commit` means "not yet",
not "no". Do not roll back the others. Try again through a new connection, as `commit_again()` in `transfer.py` does;
if that fails too, leave the entry in the log and let recovery finish.

**Running recovery beside a coordinator that is working.** Recovery cannot tell a crashed transfer from one that
is between its two phases right now. Run it at start-up, and make sure that there is only one coordinator, for example
[with a lock](architecture.md#one-coordinator-at-a-time).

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
* **Give your `Xid` class `equals()` and `hashCode()`**, or use the same object throughout. A record with arrays in it
  compares them by identity. When Jaybird does not recognise an ID, it commits through a new connection, as in
  recovery. Firebird 3 to 5 accept that, only slower and with a row left behind. Firebird 6 refuses, because the
  first connection still holds the transaction.
* `resource.end()` is needed before `prepare`, `commit` or `rollback`.
* `resource.commit(xid, true)` is the single-phase commit, for a transaction that was not prepared. The second
  phase is `commit(xid, false)`.
