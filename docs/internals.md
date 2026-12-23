# Internals: what Firebird does

What travels over the network and what the server writes, from the call in the program to the disk. For the protocol
itself see [How two-phase commit works](two-phase-commit.md).

Two kinds of sources: **observed** means seen with [walkthrough.py](../python/walkthrough.py) on Firebird 3.0.14, 4.0.7,
5.0.4 and a 6.0.0 snapshot, with the same result on all of them. **Source** means read in the source code of Firebird's
development version, with the name of the function; older versions may differ in details.

## The layers

```mermaid
flowchart TB
    subgraph Python
        PY["transfer.py"] --> PA["tpc_* methods, PEP 249"] --> PD["pyfirebirdsql"]
    end
    subgraph Java
        JA["Transfer.java"] --> JX["XAResource, JTA"] --> JD["Jaybird"]
    end
    PD -- "op_prepare2, op_commit, op_reconnect" --> SRV
    JD -- "op_prepare2, op_commit, op_reconnect" --> SRV
    subgraph Firebird
        SRV["Network server"] --> ENG["Engine"]
        ENG --> TIP["Transaction inventory pages:<br/>the state of every transaction"]
        ENG --> TR["RDB$TRANSACTIONS:<br/>the ID, for recovery"]
        ENG --> DATA["Data pages"]
    end
```

Both drivers speak the network protocol themselves and send the same operations. That, and the same
[format of the ID](interoperability.md#the-format), is why they work together.

## The operations

| Python | Java | Sent to the server | Number |
|---|---|---|---:|
| `tpc_begin(xid)` | `start(xid, ...)` | `op_transaction`; the ID is not sent yet | 29 |
| `tpc_prepare()` | `prepare(xid)` | `op_prepare2`, with the ID as the message | 51 |
| `tpc_commit()` | `commit(xid, false)` | `op_commit` | 30 |
| `tpc_rollback()` | `rollback(xid)` | `op_rollback` | 31 |
| `tpc_recover()` | `recover(...)` | an ordinary `SELECT` on `RDB$TRANSACTIONS` | |
| `tpc_commit(xid)` | `commit(xid, false)` | the `SELECT`, `op_reconnect` with the transaction's number, `op_commit` | 33, 30 |

So before `prepare`, the server does not know that this is part of something bigger. The ID stays in the driver.

There is also `op_prepare` (32), without a message. Such a transaction gets no row in `RDB$TRANSACTIONS`, and
recovery by ID cannot find it.

## Where the state is kept

In two places, for two purposes:

| | Transaction inventory page (TIP) | `RDB$TRANSACTIONS` |
|---|---|---|
| holds | two bits for every transaction: active, in limbo, rolled back, committed | a row for transactions prepared with a message |
| decides | whether the changes of a transaction count | nothing |
| used by | the engine, for every record it reads | programs that recover |

The TIP is the truth. The table only helps to find out which number belongs to which ID. That is why a row can still be
there although the transaction ended long ago.

## Prepare

Source: `TRA_prepare`.

```mermaid
sequenceDiagram
    participant D as Driver
    participant E as Engine
    participant P as Disk
    D->>E: op_prepare2 with the ID
    E->>E: insert the row in RDB$TRANSACTIONS, state 1
    E->>E: do the deferred metadata work
    E->>P: flush the changed pages
    E->>P: set the state in the TIP to "in limbo"
    E-->>D: done
```

The order matters. Everything that a later commit needs is written before the state changes. Then commit has hardly
anything left that could fail, and the promise can be kept.

## Commit

Source: `TRA_commit` and `MET_update_transaction`.

```mermaid
sequenceDiagram
    participant D as Driver
    participant E as Engine
    participant P as Disk
    D->>E: op_commit
    alt same connection as prepare
        E->>E: delete the row in RDB$TRANSACTIONS
    else reconnected
        E->>E: set the row to state 2, committed
    end
    E->>P: flush
    E->>P: set the state in the TIP to "committed"
    E-->>D: done
```

The branch in the middle explains something that looks odd at first: **a normal two-phase commit leaves no trace, and
a recovery does.** The engine deletes the row only if the transaction was prepared by the same connection and is now
committed. In all other cases it changes the state:

| Ended by | Commit | Rollback |
|---|---|---|
| the connection that prepared it | row deleted | row stays, state 3 |
| another one, after `op_reconnect` | row stays, state 2 | row stays, state 3 |

Firebird 3 and later do not let anybody delete these rows. They do no harm to pyfirebirdsql, which looks only at state
1, but [Jaybird still lists them](interoperability.md#differences).

```mermaid
stateDiagram-v2
    [*] --> Limbo: op_prepare2 inserts the row
    Limbo --> [*]: commit, same connection
    Limbo --> Committed: commit after reconnect
    Limbo --> RolledBack: any rollback
    Limbo: state 1, in limbo
    Committed: state 2, committed
    RolledBack: state 3, rolled back
```

## When the connection is lost

Source: the network server, `server.cpp`. When a client disappears, the server goes through its transactions:

* not prepared: roll back,
* prepared: let go of it. The transaction stays in the database as it is, in limbo.

## Recovery: reconnect

Source: `TRA_reconnect`. `op_reconnect` takes the number of a transaction in limbo and gives the caller a handle, as if
it had started the transaction itself. It can then commit it or roll it back, and nothing else.

```mermaid
sequenceDiagram
    participant D as Driver
    participant E as Engine
    D->>E: SELECT number and ID of the rows in state 1
    E-->>D: number 40, ID 01 05 00004f25 06 ...
    Note over D: find the ID, take its number
    D->>E: op_reconnect 40
    alt in limbo, and nobody uses it
        E-->>D: handle
        D->>E: op_commit or op_rollback
    else already ended
        E-->>D: transaction is not in limbo
    else in limbo, owner still connected
        Note over E,D: Firebird 6: error after about 15 seconds<br/>Firebird 3 to 5: handle, no check
    end
```

The last case is a trap before Firebird 6: recovery can take a transaction away from a coordinator that is still working
on it.

| | Firebird 3, 4, 5 | Firebird 6 snapshot |
|---|---|---|
| the owner is still connected | reconnects at once | tries for about 15 seconds, then `cannot reconnect, transaction is in use` |

## Reading a record of a transaction in limbo

Firebird keeps old versions of a record, and each version carries the number of the transaction that wrote it. A reader
looks up the state of that transaction to decide which version it may see.

```mermaid
flowchart TD
    R["Read a record written by transaction 40"] --> S{"State of 40?"}
    S -- committed --> N["Use it, if the reader's<br/>isolation level allows"]
    S -- "rolled back" --> O["Use the older version"]
    S -- active --> O
    S -- prepared --> L{"Owner connected?"}
    L -- yes --> O
    L -- no --> E["Error: record from transaction 40<br/>is stuck in limbo"]
```

With the owner gone, the server can neither show the new version, which may be rolled back, nor the old one, which may
be out of date already. So it refuses. Observed with a plain `SELECT` from another connection.

## See it yourself

```bash
python python/init.py
python python/walkthrough.py
```

The program makes a transfer of 10 step by step. After each step it prints the operations sent, the rows stored, and what
another connection reads. The essential part of the output on Firebird 5.0.4:

```
=== An ordinary transfer

After the work
    sent        bank_a op_transaction, bank_b op_transaction
    stored      bank_a: -
    stored      bank_b: -
    others see  bank_a: 1000
    others see  bank_b: 1000

bank_b prepared
    sent        bank_b op_prepare2
    stored      bank_a: transaction 28 state 1
    stored      bank_b: transaction 8 state 1
    others see  bank_a: 1000                          the owner is connected: old values
    others see  bank_b: 1000

bank_a committed
    sent        bank_a op_commit
    stored      bank_a: -                             the row is deleted
    stored      bank_b: transaction 8 state 1
    others see  bank_a: 990                           for a moment, 10 are nowhere
    others see  bank_b: 1000

=== A crash after the first phase

Both prepared, connections lost
    stored      bank_a: transaction 40 state 1
    stored      bank_b: transaction 20 state 1
    others see  bank_a: ERROR record from transaction 40 is stuck in limbo
    others see  bank_b: ERROR record from transaction 20 is stuck in limbo

bank_a recovered
    sent        bank_a op_transaction, bank_a op_rollback, bank_a op_reconnect, bank_a op_commit
    stored      bank_a: transaction 40 state 2        this time the row stays
    stored      bank_b: transaction 20 state 1
    others see  bank_a: 980
    others see  bank_b: ERROR record from transaction 20 is stuck in limbo
```

The comments on the right were added here, steps were left out, and so were the rows of older transactions. The first
two operations of the recovery are a short transaction in which pyfirebirdsql checks that the transaction is still in
limbo. Your transaction numbers will be different. `test_walkthrough` runs the program and checks each of these points,
on every Firebird version of the tests.

## What it costs

Each phase is a round trip to every database and makes the server write to disk. For *n* databases:

| | Round trips to end the transaction | With the decision log |
|---|---:|---:|
| ordinary commits | n | |
| two-phase commit | 2n | 2n, and two short transactions |

The [benchmark](benchmark.md) has the times.
