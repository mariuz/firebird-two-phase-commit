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
```

The two coordinators are the same program in two languages. They share the databases, the format ID, the format of the
transaction ID and the decision log. That is all it takes for one to finish the work of the other.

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
```

`accounts` is in both databases, `tpc_decisions` is used in `bank_a` only. `init.py` creates both tables everywhere, to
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
    C -- error --> X["Leave the entry: recovery finishes"]
```

| Step | `transfer.py` | `Transfer.java` |
|---|---|---|
| work and first phase | `transfer()` | `transfer()`, `work()` |
| decision | `DecisionLog.commit_decided()` | `DecisionLog.commitDecided()` |
| forget | `DecisionLog.forget()` | `DecisionLog.forget()` |
| recovery | `recover()` | `recover()` |
| simulated crash | `crash_if()`, `os._exit` | `crashIf()`, `Runtime.halt` |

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
    N --> G["All databases done:<br/>delete the decisions read at the start"]
    E --> G
    F --> G
```

* **Reading the log first is safe** only because no other coordinator is at work. If one were, a transfer could be
  prepared and decided after the log was read, and would be rolled back by mistake.
* **The entries are deleted last.** If recovery itself crashes, the next one finds everything it needs and starts again.
  What was already resolved is no longer in limbo.

## Design decisions

| Decision | Why | The alternative |
|---|---|---|
| decision log in a table of `bank_a` | no further component, and the database takes care of writing it safely | a file with `fsync`; a third database |
| a connection of its own for the log | a connection has one transaction at a time, and that one is part of the transfer | |
| presumed abort | a failed transfer needs no entry | write down both outcomes |
| a UUID as gtrid | unique without coordination; [reuse causes trouble](interoperability.md#never-use-an-id-twice) | a number from a generator |
| the bank's name as branch qualifier | the log and the tools stay readable | a number |
| prepare one after the other | short code | in parallel, which saves time with distant servers |

The price of the log in `bank_a`: when that server is down, nothing can be decided or recovered. A transfer needs both
servers anyway, but recovery in `bank_b` has to wait.

## The tests

[test_interop.py](../tests/test_interop.py) starts the programs as a user would, as separate processes, and looks at the
databases afterwards with SQL, not with the recovery of either driver.

| Test | Shows |
|---|---|
| `test_same_bytes` | both drivers store the same bytes for the same ID |
| `test_resolve` | each lists, commits and rolls back what the other prepared |
| `test_unusual_ids` | the same with binary, non-ASCII, 64-byte and empty IDs |
| `test_mixed_transaction` | one global transaction, one branch by each driver |
| `test_transfer` | a transfer changes both databases, a refused one neither |
| `test_crash_and_recover` | a crash at three points in one language, recovery in the other |
| `test_resolved_are_kept` | the rows that recovery leaves behind, and what Jaybird makes of them |

What is not tested yet is in the [to-do list](../TODO.md).
