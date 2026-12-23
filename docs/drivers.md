# Other drivers

Which Firebird drivers could take part in the transfer of this sample? A participant needs three things:

1. **prepare with a message**, so that the transaction carries an ID of the coordinator (`op_prepare2`, or
   `isc_prepare_transaction2` in fbclient);
2. **a list of the transactions in limbo**, with those messages;
3. **reconnect** to one of them from a new connection, to commit or roll it back (`op_reconnect`, or
   `isc_reconnect_transaction`).

Without 1 a coordinator cannot tell its transactions from others after a crash. Without 2 and 3 another program,
or a tool such as `gfix`, has to do the recovery.

## The survey

From the source code of each driver's default branch on 23 December 2026, and the released versions used here.

| Driver | Language | 1. prepare with a message | 2. list in limbo | 3. reconnect |
|---|---|---|---|---|
| [pyfirebirdsql](https://github.com/nakagami/pyfirebirdsql), master | Python, pure | `tpc_prepare()` | `tpc_recover()` | `tpc_commit(xid)`, `tpc_rollback(xid)` |
| [Jaybird](https://github.com/FirebirdSQL/jaybird) 6.0.7 | Java, pure | `XAResource.prepare()` | `recover()` | `commit()`, `rollback()` |
| [firebird-driver](https://github.com/FirebirdSQL/python3-driver) 2.1.2 | Python, fbclient | only below the public interface (`_tra.prepare(message)`) | a query on `RDB$TRANSACTIONS`; `get_limbo_transaction_ids()` says "Feature not yet implemented" | only below the public interface (`_att.reconnect_transaction()`); by number through the services API |
| [FirebirdClient](https://github.com/FirebirdSQL/NETProvider), master | .NET | `Prepare(byte[])` exists, but is internal | no | no: `op_reconnect` is only a constant |
| [firebirdsql](https://github.com/nakagami/firebirdsql), master | Go | no | `MaintenanceManager.GetLimboTransactions()` | by number: `CommitTransaction()`, `RollbackTransaction()` (services) |
| [node-firebird](https://github.com/hgourvest/node-firebird), master | Node.js, pure | no | no | no |
| [node-firebird-drivers](https://github.com/asfernandes/node-firebird-drivers), master | Node.js, fbclient | no: a transaction has `commit` and `rollback` | no | no |
| [rsfbclient](https://github.com/fernandobatels/rsfbclient), master | Rust | no | `limbo_ids()`, and `limbo_list()` through the services API | no |
| [php-firebird](https://github.com/FirebirdSQL/php-firebird), master | PHP, fbclient | no; but see below | no | no |

So, apart from the three drivers of this sample, **none can prepare with a message of its own**. Go and Rust can be
used as recovery tools, by transaction number, like `gfix`. The others cannot take part in a recovery at all.

## Two things to know

**.NET: `TransactionScope` over two Firebird databases is not atomic.** The provider enlists its connection in
System.Transactions as a *volatile* resource. Its `Prepare` answers "prepared" without preparing anything in Firebird,
and its `Commit` commits the Firebird transaction in one phase (`FbEnlistmentNotification.cs`). With two connections
in one scope, a crash or a lost connection between the two commits leaves one database changed and the other not, and
nothing in limbo to show it. This is from reading the code; there is no .NET program in this sample.

**fbclient has a two-phase commit of its own.** A transaction started over several connections at once
(`isc_start_multiple()`, or `IDtc` in the new interface) is committed by the client library with two phases.
firebird-driver offers it as `DistributedTransactionManager`, and PHP's `ibase_trans()` with several connections gets
it too. [dtc.py](../python/dtc.py) makes the transfer this way.

```bash
python python/dtc.py transfer 1 1 10 --crash prepared
python python/dtc.py list
#   from <computer>:
#     bank_a 1197: in limbo
#     bank_b 889: in limbo
python python/dtc.py rollback bank_a 1197      # or commit: both parts at once
```

fbclient prepares each database with a description of its own: the name of the computer, and the connection string
and transaction number of every participant. That is enough to find the other parts, but not to know the outcome:

* **There is no decision log.** fbclient commits as soon as all are prepared, and writes nothing down.
* **What the other databases say does not settle it.** A prepared transaction that its own connection commits leaves no
  row in `RDB$TRANSACTIONS`. A prepared transaction that its own connection rolls back keeps a row in state 3. But a
  transaction that was never prepared leaves no row either. And on Firebird 4 and later, `RDB$GET_TRANSACTION_CN()`
  gives a commit number to a rolled back transaction too, whenever the server could undo its changes: we measured
  this, and it is also true after `prepare`.

`test_lost_before_second_phase` shows the result. The connection to bank_b is lost after the prepare: fbclient commits
bank_a, bank_b stays in limbo, and `dtc.py list` shows bank_a as "not in limbo, no row". With two participants and
the program known to have called `commit`, that means committed; in general, it might also mean that bank_a never
got as far as `prepare`. `gfix -list` gives advice from the same facts.

These transactions do not get in the way of this sample: their description does not begin like the drivers' format, so
`transfer.py`, `Transfer.java` and `transfer_aio.py` leave them alone (`test_crash_left_alone`). But `init.py` does not
recognise them either.

## What a driver would need

For FirebirdClient and the Go driver the protocol is already there: the .NET provider implements `op_prepare2`
internally, and the Go driver speaks the same wire protocol as pyfirebirdsql, which needed about
500 lines of code for all of it, asyncio included, and as many again of tests and documentation
([#157](https://github.com/nakagami/pyfirebirdsql/pull/157)). The format of the message is in
[interoperability.md](interoperability.md); keeping to it is what lets one driver recover another's transactions.
