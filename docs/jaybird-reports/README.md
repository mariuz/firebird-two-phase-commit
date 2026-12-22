# Reports about Jaybird's XA recovery

Found while testing this project with Jaybird 6.0.7. Both are reproduced by [XaRecovery.java](XaRecovery.java), which
needs nothing but Jaybird, on Firebird 3.0.14, 4.0.7, 5.0.4 and a 6.0.0 snapshot:

```bash
java -cp jaybird-6.0.7.jar XaRecovery.java localhost 3050 /path/to/existing.fdb
```

It creates a table `xa_test` and leaves one transaction in limbo, so use a scratch database.

## 1. `XAResource.forget()` always fails on Firebird 3 and later

```
FBXAException: Dynamic SQL Error; SQL error code = -104; Unexpected end of command
[SQLState:42000, ISC error code:335544851], errorCode -7
```

**Cause.** A stray `"` at the end of a line in the text block of `forgetFindQuery()`, in `XidQueriesFB30` and
`XidQueriesFB60` of `FBManagedConnection`. It becomes part of the statement. `XidQueriesFB25` does not have it.

```java
return FIND_TRANSACTION_FRAGMENT + """
        where RDB$TRANSACTION_STATE in (2, 3)"
        and RDB$TRANSACTION_DESCRIPTION starting with x'0105'""";
```

**Removing the quote is probably not enough:**

* From reading the code, not from a test: `forget()` prepares this query but, unlike `recover()`, does not execute it
  before reading rows. It would then find nothing and throw `XAER_NOTA`.
* The `delete` that follows cannot work. Firebird 3 and later answer
  `DELETE operation is not allowed for system table RDB$TRANSACTIONS`. `tryDeleteTransactionInfo()` in
  `FBManagedConnectionFactory` already takes this into account and does nothing from Firebird 3 on.

So perhaps `forget()` should do nothing on these versions, too.

The code on the `master` branch was the same on 21 December 2026.

## 2. Transactions resolved by recovery are returned by `recover()` for good

After a prepared transaction is committed through another connection, as recovery does, Firebird keeps its row in
`RDB$TRANSACTIONS` with state 2 (committed) or 3 (rolled back).

1. `recover()` does not look at the state and still returns the Xid. A new `commit(xid, false)` throws an
   `XAException` with `XA_HEURCOM`, "transaction is not in limbo; transaction 6 is committed".
2. `forget()` is the answer to a heuristic outcome, but it fails (report 1), and the row cannot be deleted. So every
   later recovery sees the same Xids again, and their number grows.
3. If the same Xid is prepared again, `commit(xid, false)` can find the old row and fail in the same way, while the new
   transaction stays in limbo. Transaction managers make unique Xids, so this matters less.

The XA specification does let `recover()` return heuristically completed branches, so this may be intended. But these
were completed by the transaction manager itself, not heuristically, and the table does not tell the two apart.

**A possible change:** on Firebird 3 and later, restrict the queries of `recover()` and `findSingleXid()` to
`RDB$TRANSACTION_STATE = 1`. The price: a transaction that somebody resolved by hand, with `gfix` for example, would
be reported as unknown (`XAER_NOTA`) and no longer as `XA_HEURCOM`.

## 3. What Narayana makes of it

Seen with Narayana 7.2.2 and [NarayanaTransfer.java](../../java/src/main/java/demo/NarayanaTransfer.java). Each
recovery scan lists, among others, the Xids of Narayana's own transactions that an earlier scan resolved. They are not
in its log, so it takes them for orphans of a crash before the decision, and rolls them back again:

```
WARN: ARJUNA016027: Local XARecoveryModule.xaRecovery got XA exception XAException.XA_HEURCOM
Reason: transaction is not in limbo; transaction 31 is rolled back [SQLState:HY000, ISC error code:335544353]
WARN: ARJUNA016006: Local XARecoveryModule.xaRecovery - forget threw exception
org.firebirdsql.jaybird.xca.FBXAException: Dynamic SQL Error; SQL error code = -104; Unexpected end of command
```

Two warnings for every such transaction, on every scan, for good. Nothing goes wrong, but the log fills up, and with
many rows each scan gets slower (one round trip per row).

The first warning shows one more small thing: `determineLimboCompletionErrorCode()` in `FBManagedConnectionFactory`
returns `XA_HEURCOM` both for "is committed" and for "is rolled back". The second would be `XA_HEURRB`.

A branch that is committed in the usual way, by the connection that prepared it, leaves no row; there Jaybird answers
`XAER_NOTA`, which Narayana handles well, if the resource in its log is `Serializable`.
