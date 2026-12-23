# Architecture of the sample

## The parts

```mermaid
flowchart LR
    subgraph Coordinators
        T1["transfer.py"]
        T2["Transfer.java"]
    end
    subgraph SA["Server of bank_a, port 13051"]
        A[("accounts")]
        L[("tpc_decisions")]
        K[("tpc_coordinator")]
    end
    subgraph SB["Server of bank_b, port 13052"]
        B[("accounts")]
    end
    T1 -- branch --> A
    T1 -- branch --> B
    T1 -. "decision, own connection" .-> L
    T2 -- branch --> A
    T2 -- branch --> B
    T2 -. "decision, own connection" .-> L
    T1 -. "lock, own connection" .-> K
    T2 -. "lock, own connection" .-> K
```

The two coordinators are the same program in two languages. They share the databases, the format ID, the format of the
transaction ID and the decision log. That is all it takes for one to finish the work of the other.

`transfer.py` runs with either of two drivers, chosen by `DRIVER` in the environment: pyfirebirdsql, or firebird-driver through
[native.py](../python/native.py), which gives it the same methods. Only `banks.py` knows the difference.

Two servers, not two databases on one server, because that is the case two-phase commit is for: each can fail on its own.

## The tables

```mermaid
erDiagram
    accounts {
        integer id PK
        bigint balance "check: not negative"
    }
    tpc_decisions {
        varchar gtrid PK "global transaction ID"
        timestamp decided_at
    }
    tpc_coordinator {
        timestamp started_at "a single row"
    }
```

`accounts` is in both databases, the other two are used in `bank_a` only. `init.py` creates all tables everywhere, to
keep it simple. There is no foreign key between them: the decision log knows nothing about accounts.

The check on `balance` is there for the tests. A transfer that is too large fails in `bank_a`, and `bank_b` must not
change either.

## A transfer, in code

```mermaid
flowchart TD
    S["New UUID as gtrid"] --> W["In each database:<br/>tpc_begin, update"]
    W --> P["In each database:<br/>tpc_prepare"]
    P --> D["Insert gtrid into tpc_decisions, commit"]
    D --> C["In each database:<br/>tpc_commit"]
    C --> F["Delete gtrid from tpc_decisions, commit"]
    W -- error --> R["In each database begun:<br/>tpc_rollback"]
    P -- error --> R
    D -- error --> X["Not finished:<br/>leave it to recovery"]
    C -- "error, after trying all" --> T["Try again through a new<br/>connection, for about 2 s"]
    T --> F
    T -- "still an error" --> X
```

| Step | `transfer.py` | `Transfer.java` |
|---|---|---|
| work and first phase | `transfer()` | `transfer()`, `work()` |
| decision | `DecisionLog.commit_decided()` | `DecisionLog.commitDecided()` |
| forget | `DecisionLog.forget()` | `DecisionLog.forget()` |
| recovery | `recover()` | `recover()` |
| lock | `CoordinatorLock` | `CoordinatorLock` |
| simulated crash, pause | `Trouble`, `os._exit` | `Trouble`, `Runtime.halt` |

`os._exit` and `Runtime.halt` end the process without any clean-up: no `finally`, no closing of connections. An
exception would not be a fair test of a crash.

## Recovery

Both programs run it at every start, before a new transfer.

```mermaid
flowchart TD
    A["Read all gtrid from tpc_decisions"] --> B["For each database:<br/>list the transactions in limbo"]
    B --> C{"Format ID 20261?"}
    C -- no --> N["Skip"]
    C -- yes --> D{"gtrid decided?"}
    D -- yes --> E["Commit"]
    D -- no --> F["Roll back"]
    N --> G{"All databases<br/>done?"}
    E --> G
    F --> G
    G -- yes --> H["Delete the decisions<br/>read at the start"]
    G -- "no, one is missing" --> K["Keep them<br/>for the next recovery"]
```

* **Reading the log first is safe** only because no other coordinator is at work, see below. If one were, a transfer
  could be prepared and decided after the log was read, and would be rolled back by mistake.
* **A database that cannot be reached does not stop the others.** Its part stays in limbo, the decisions are kept, and
  no new transfer begins until recovery is complete.
* **The entries are deleted last.** If recovery itself crashes, the next one finds everything it needs and starts again.
  What was already resolved is no longer in limbo.

## One coordinator at a time

Recovery sees a transaction in limbo and cannot tell whether its coordinator has crashed or is just between the two
phases. So there must be no other one. Each program changes the single row of `tpc_coordinator` when it starts and leaves
that transaction open until it ends:

```mermaid
sequenceDiagram
    participant P as transfer.py
    participant A as bank_a
    participant J as Transfer.java
    P->>A: update tpc_coordinator
    A-->>P: done, the row is locked
    J->>A: update tpc_coordinator
    Note over A: waits up to 5 seconds
    A--xJ: lock timeout
    Note over J: another coordinator is running
    P->>A: end of the program, rollback
    J->>A: next try: update tpc_coordinator
    A-->>J: done
```

* **A crash releases the lock**, because the server rolls back the transaction of a lost connection. A lock file, or a
  column "running", would stay.
* **The timeout of 5 seconds** gives the server time to notice a crash. If the computer of the coordinator disappears
  without closing its connections, it takes much longer, see below.
* The lock is in the same database as the decision log. Without `bank_a` nothing can be decided anyway.

### When the coordinator's computer disappears

A program that crashes is noticed at once: its operating system closes the connections. A computer that loses its power
or its network closes nothing, and the server keeps the connection, its transaction and the lock until TCP keepalive
gives up on it. Measured by cutting the network of a coordinator that had written its decision, with
`net.ipv4.tcp_keepalive_time=10`, `intvl=5`, `probes=3` in the containers of the servers:

| | lock free after | |
|---|---:|---|
| Firebird 5.0.4 | 22 s | about 10 + 3 × 5 seconds, as the settings say |
| Firebird 6.0.0 snapshot | 25 s | |
| deleting the connections from `MON$ATTACHMENTS` | 1 s | on both versions |

With the default of Linux, 7200 seconds and 9 probes 75 seconds apart, that is more than two hours; we did not wait
for it. Until then recovery stops with `cannot get the lock`, and the rows of the transfer stay
[stuck in limbo](internals.md#reading-a-record-of-a-transaction-in-limbo). On Firebird 6 the lost connection also
holds on to its prepared transaction in `bank_b`: `op_reconnect` answers `transaction is in use`
([internals.md](internals.md#recovery-reconnect)).

Two ways out:

* **Lower the keepalive time of the database servers**, for example to a minute or two. On Linux with the `sysctl`s
  above, on Windows with `KeepAliveTime` in the registry.
* **End the connections by hand**, once it is certain that the coordinator is gone: as SYSDBA or the owner,
  `delete from mon$attachments where mon$attachment_id = ...` in each database, then run recovery. Doing it to a
  coordinator that is still alive breaks its transfer; recovery will finish that one too, since the decision log decides.

`test_coordinator_vanishes` keeps the connections of a paused transfer open on the servers while the program is killed,
checks that recovery cannot get the lock, ends the connections and recovers, for every program.

## Design decisions

| Decision | Why | The alternative |
|---|---|---|
| decision log in a table of `bank_a` | no further component, and the database takes care of writing it safely | a file with `fsync`; a third database |
| a connection of its own for the log | a connection has one transaction at a time, and that one is part of the transfer | |
| presumed abort | a failed transfer needs no entry | write down both outcomes |
| a UUID as gtrid | unique without coordination; [reuse causes trouble](interoperability.md#never-use-an-id-twice) | a number from a generator |
| the bank's name as branch qualifier | the log and the tools stay readable | a number |
| prepare one after the other, by default | short code, and each crash point means one thing | `--parallel`, which saves time with distant servers |
| delete a decision at once, by default | the log stays empty, easy to read | `--batch N`: one transaction for N decisions |

The price of the log in `bank_a`: when that server is down, nothing can be decided or recovered. A transfer needs both
servers anyway, but recovery in `bank_b` has to wait.

The lock allows one transfer at a time, which is fine for a program that is started for each transfer. A server that makes
many at once would take the lock once, recover once, and then run its transfers in parallel.

## The tests

[test_interop.py](../tests/test_interop.py) starts the programs as a user would, as separate processes, and looks at the
databases afterwards with SQL, not with the recovery of a driver. There are three sides:
Python with pyfirebirdsql, Python with firebird-driver, and Java. Where one acts after another, every pair is tested in both orders.

| Test | Shows |
|---|---|
| `test_same_bytes` | all drivers store the same bytes for the same ID |
| `test_resolve` | each lists, commits and rolls back what the other prepared |
| `test_unusual_ids` | the same with binary, non-ASCII, 64-byte and empty IDs |
| `test_mixed_transaction` | one global transaction, its two branches by different drivers |
| `test_transfer` | a transfer changes both databases, a refused one neither |
| `test_crash_and_recover` | a crash at three points with one driver, recovery with another |
| `test_connection_lost_before_prepare` | nothing is transferred, and nothing stays in limbo |
| `test_connection_lost_before_decision` | the outcome is unknown, and recovery rolls back |
| `test_connection_lost_before_commit` | the other database is committed, and recovery ends the transfer |
| `test_one_coordinator` | recovery refuses to run during a transfer, in all combinations |
| `test_recovery_without_one_database` | what can be resolved is, and the decision is kept for the rest |
| `test_resolved_are_kept` | the rows that recovery leaves behind, and what Jaybird makes of them |

For the lost connections the test puts a small proxy between the program and a server, pauses the program at the point in
question, and cuts the line.

What is not tested yet is in the [to-do list](../TODO.md).
