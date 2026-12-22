# Interoperability

pyfirebirdsql, Jaybird and firebird-driver can list, commit and roll back what another one prepared. This page says how, and
where they differ. Everything here was seen with Jaybird 6.0.7 and pyfirebirdsql with
[pull request #157](https://github.com/nakagami/pyfirebirdsql/pull/157); the tests named below repeat it on every
push. firebird-driver 2.1.2 takes part through [native.py](../python/native.py), which borrows the format and the
comparison of IDs from pyfirebirdsql, so what is said about that driver below holds for both.

## Where the ID is stored

Firebird itself knows nothing about XA transaction IDs. It numbers its transactions. But a program that prepares
one can attach a description, up to the program, and the server keeps it in a system table:

| `RDB$TRANSACTIONS` | |
|---|---|
| `RDB$TRANSACTION_ID` | Firebird's number |
| `RDB$TRANSACTION_STATE` | 1 in limbo, 2 committed, 3 rolled back |
| `RDB$TRANSACTION_DESCRIPTION` | a BLOB with whatever the program sent |

All of them put the ID there, in the same format. To resolve a transaction they look up its number and ask the
server to reconnect to it.

## The format

It was defined by Jaybird. pyfirebirdsql follows it. Numbers are 4 bytes, most significant byte first.

| Bytes | Value | Meaning |
|---|---|---|
| 1 | `01` | version |
| 1 | `05` | a format ID follows |
| 4 | | format ID |
| 1 | `06` | a global transaction ID follows |
| 4 | | its length |
| n | | global transaction ID |
| 1 | `04` | a branch qualifier follows |
| 4 | | its length |
| n | | branch qualifier |

`(20261, 'order-1', 'br')`, prepared by Python and by Java, is in both cases:

```
01 05 00004f25 06 00000007 6f726465722d31 04 00000002 6272
      20261       7        o r d e r - 1     2        b r
```

`test_same_bytes` compares them.

### Text and bytes

An ID is bytes in Java and text in Python, as the respective standards define it. pyfirebirdsql uses UTF-8, so in
Java:

```java
gtrid.getBytes(StandardCharsets.UTF_8)
```

Transaction managers for Java often use binary IDs that are not valid UTF-8. pyfirebirdsql can still resolve them: it
returns the odd bytes as surrogates, and turns them back when the ID is used. To see the bytes:

```python
xid.gtrid.encode('utf-8', 'surrogateescape').hex()
```

`test_unusual_ids` does this with binary, non-ASCII, 64-byte and empty IDs, in both directions.

## Differences

### Resolved transactions stay in the list of Jaybird

When a transaction is resolved by another connection than the one that prepared it, or is rolled back after being
prepared, Firebird keeps its row and only changes the state to 2 or 3. (Prepared and committed by the same
connection, the normal case, it leaves nothing behind.)

* `tpc_recover()` of pyfirebirdsql returns only what is in limbo, state 1.
* `recover()` of Jaybird 6.0.7 returns **all of them**, resolved or not.

So after a recovery, the next `recover()` in Java lists the same transactions again, and the list only grows. Each
costs a round trip to the server: with 1,770 such rows in each database, recovery in Java took 75 seconds on a busy
machine, and the same recovery in Python a fraction of a second. Trying to resolve one gives
`transaction is not in limbo`, Firebird error 335544353. `Transfer.java` treats that error as "nothing to do". A
`select` with `RDB$TRANSACTION_STATE = 1` on the table is another way to tell.

Jaybird reports that error as `XA_HEURCOM`, "heuristically committed", and the XA specification does let `recover()`
return such transactions. But `XAResource.forget()`, which should clear them, fails in Jaybird 6.0.7 with an SQL syntax
error, and the rows cannot be deleted anyway: Firebird 3 and later answer
`DELETE operation is not allowed for system table RDB$TRANSACTIONS`. The details are in
[the reports about Jaybird](jaybird-reports/README.md), with a program that reproduces them, and what Narayana
makes of it.

### Never use an ID twice

Suppose `order-1` was recovered once, so that a row in state 2 remains, and is then prepared again:

* Jaybird looks up the ID, may find the old row first, and fails with `transaction is not in limbo`, although there
  is a transaction in limbo with that ID;
* pyfirebirdsql looks only at those in limbo and resolves the right one. If *two* in limbo have the same ID it
  refuses to guess, and wants one of the objects returned by `tpc_recover()`.

`test_resolved_are_kept` shows both this and the previous point. With a new UUID for every global transaction,
neither matters.

### Smaller ones

| | pyfirebirdsql | Jaybird 6.0.7 |
|---|---|---|
| unknown ID | `ProgrammingError` | `XAException` |
| format ID | 0 to 2147483647 when making one; others are recognised | any `int` |
| other descriptions, for example of Firebird's own multi-database transactions | not listed | not listed, with a warning in the log |

## Is it safe to rely on?

The format is an implementation detail of Jaybird, not a published standard, and a future version could change it.
It carries a version byte, and these tests would notice. The drivers have to be tested together again before
upgrading one of them.
