# How two-phase commit works

This page explains the protocol without any code. [Internals](internals.md) shows what Firebird does at each step, and
[Architecture](architecture.md) how this sample is built.

* [The problem](#the-problem)
* [The protocol](#the-protocol)
* [The states of a participant](#the-states-of-a-participant)
* [Transaction IDs](#transaction-ids)
* [When something goes wrong](#when-something-goes-wrong)
* [The decision log](#the-decision-log)
* [In limbo](#in-limbo)
* [What it does not give you](#what-it-does-not-give-you)
* [When not to use it](#when-not-to-use-it)
* [Glossary](#glossary)

## The problem

A transfer takes 50 from an account in database A and adds 50 to an account in database B. Each database can
guarantee its own half. Nobody guarantees both:

```mermaid
sequenceDiagram
    participant P as Program
    participant A as bank_a
    participant B as bank_b
    P->>A: balance - 50
    P->>B: balance + 50
    P->>A: commit
    A-->>P: done
    Note over P: crash
    Note over B: never hears of a commit and rolls back
    Note over A,B: 50 are gone
```

Changing the order only changes who loses. Trying again after the crash does not help either, because nobody knows
whether the second commit happened.

## The protocol

The participants (here: the databases) first *promise* to commit, all of them, and only then commit. One program,
the **coordinator**, asks for the promises and takes the decision. In this sample that is `transfer.py` or
`Transfer.java`.

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant A as bank_a
    participant B as bank_b
    C->>A: begin, balance - 50
    C->>B: begin, balance + 50
    Note over C,B: First phase: can you commit?
    C->>A: prepare
    A-->>C: yes, on disk
    C->>B: prepare
    B-->>C: yes, on disk
    Note over C: Decision: write "commit" to the decision log
    Note over C,B: Second phase: do it
    C->>A: commit
    C->>B: commit
    Note over C: forget the decision
```

If a participant says no, or does not answer, the others are rolled back:

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant A as bank_a
    participant B as bank_b
    C->>A: begin, balance - 50
    C->>B: begin, balance + 50
    C->>A: prepare
    A-->>C: yes, on disk
    C->>B: prepare
    B--xC: error
    Note over C: Decision: roll back. Nothing to write down
    C->>A: rollback
    C->>B: rollback
```

* If anything fails **before** the decision, everything is rolled back.
* **After** the decision there is no way back. A database that cannot be reached is told later, as many times as it
  takes. It has promised that it will be able to commit.

The promise is what makes it work, and it is a strong one: a prepared transaction survives the end of its
connection and a restart of the server.

### Who may decide what, and when

| | Before it is prepared | Prepared |
|---|---|---|
| **A participant** | may roll back on its own at any time | must wait for the coordinator, however long it takes |
| **The coordinator** | may roll back | may roll back until the decision is written, and only commit afterwards |

## The states of a participant

```mermaid
stateDiagram-v2
    [*] --> Active: begin
    Active --> Committed: commit, in one phase
    Active --> RolledBack: rollback, lost connection
    Active --> Prepared: prepare
    Prepared --> Committed: commit
    Prepared --> RolledBack: rollback
    Committed --> [*]
    RolledBack --> [*]
    note right of Prepared: survives a lost connection and a restart of the server
```

The difference between *active* and *prepared* is what a crash does. An active transaction disappears. A prepared one
stays, and only an explicit commit or rollback ends it.

## Transaction IDs

Each database only knows its own part. The ID tells which parts belong together. It has three items, defined by
the X/Open XA standard and used by both PEP 249 and JTA:

| Item | Meaning | In this sample |
|---|---|---|
| format ID | a number that tells whose transaction this is | `20261`, always |
| global transaction ID | the same for all parts of one global transaction; at most 64 bytes | a new UUID for each transfer |
| branch qualifier | tells the parts apart; at most 64 bytes | the name of the bank |

```mermaid
flowchart TD
    G["Global transaction<br/>gtrid 6c1c1c0e-..."]
    G --> A["Branch bank_a<br/>an ordinary Firebird transaction, number 40"]
    G --> B["Branch bank_b<br/>an ordinary Firebird transaction, number 20"]
```

Each branch is an ordinary transaction with a number of its own. Only the ID connects them.

## When something goes wrong

After a crash the coordinator asks every database for the transactions it holds prepared, and compares them with
its decision log. The option `--crash` stops the program at each of these points:

| Crash | In the decision log | In limbo | Recovery | Result |
|---|---|---|---|---|
| before the first `prepare` | nothing | nothing; the server rolls back | nothing to do | no transfer |
| `--crash between-prepares` | nothing | the first one | roll it back | no transfer |
| `--crash prepared` | nothing | both | roll back both | no transfer |
| `--crash decided` | the transfer | both | commit both | transfer complete |
| `--crash half` | the transfer | one, the other is committed | commit the one left | transfer complete |
| after the last `commit` | the transfer | nothing | remove the entry | transfer complete |

No line ends with half a transfer.

Recovery itself can be interrupted too (`--crash recovering`, after the first branch it ends). It is simply run again:
a decision stays in the log until every branch of it is committed, and a branch that is already ended is no longer in
limbo. `test_crash_during_recovery` checks this for every pair of drivers.

### Crash before the decision

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant L as Decision log
    participant A as bank_a
    participant B as bank_b
    C->>A: prepare
    C->>B: prepare
    Note over C: crash
    Note over C: restart
    C->>L: which transfers were decided?
    L-->>C: none
    C->>A: what is in limbo?
    A-->>C: this transfer
    C->>A: rollback
    C->>B: what is in limbo?
    B-->>C: this transfer
    C->>B: rollback
```

### Crash halfway through the second phase

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant L as Decision log
    participant A as bank_a
    participant B as bank_b
    C->>A: prepare
    C->>B: prepare
    C->>L: this transfer is decided
    C->>A: commit
    Note over C: crash
    Note over C: restart
    C->>L: which transfers were decided?
    L-->>C: this transfer
    C->>A: what is in limbo?
    A-->>C: nothing
    C->>B: what is in limbo?
    B-->>C: this transfer
    C->>B: commit
    C->>L: forget it
```

### Failures of the others

| What fails | When | What happens |
|---|---|---|
| a database | before its `prepare` | the coordinator gets an error and rolls back the others |
| a database | after its `prepare` | the transaction is still in limbo when the server is back; recovery ends it |
| the coordinator's connection to the log | while the decision is written | it may have been written or not. The coordinator must neither commit nor roll back; recovery reads the log and does the right thing |
| the network | during `prepare` | the coordinator cannot know whether it succeeded. It rolls back; if it did succeed, recovery finds the transaction and rolls it back (`test_answer_to_prepare_lost`) |
| the network | during `commit` | the coordinator cannot know either. The decision stands: if the transaction is still in limbo, the next try or recovery commits it; if not, it was committed (`test_answer_to_commit_lost`) |
| the coordinator, for good | after `prepare` | the databases wait for ever. An administrator has to [resolve it by hand](operations.md) |

The last line is the known weakness of two-phase commit: the participants depend on the coordinator coming back.

## The decision log

It is the heart of the matter: a prepared transaction does not know how the story ends. The log has to be

1. **on disk before the first commit** of the second phase,
2. **a separate transaction.** If the entry were part of a transfer branch, it would itself be in limbo;
3. **kept until every participant has committed.**

This sample uses a table in `bank_a`, `tpc_decisions`, written through its own connection. A file with `fsync` would
do too.

"No entry means roll back" is called *presumed abort*. It is why nothing needs to be written down for a transfer
that fails.

```mermaid
flowchart TD
    X["Transaction found in limbo"] --> F{"Our format ID?"}
    F -- no --> I["Leave it alone:<br/>it belongs to another program"]
    F -- yes --> D{"gtrid in the<br/>decision log?"}
    D -- yes --> C["Commit it"]
    D -- no --> R["Roll it back"]
```

## In limbo

Firebird calls a transaction *in limbo* when it is prepared and not resolved. What other users notice depends on
whether the connection that prepared it is still there:

| | Reading a row it changed | |
|---|---|---|
| its owner is connected | the old value, as with any uncommitted change | the normal case, for milliseconds |
| its owner is gone | `record from transaction 40 is stuck in limbo` | after a crash, until somebody resolves it |

The server never decides by itself. It does not know the decision either.

So an unattended crash blocks other users. Run recovery when the program starts, and see
[Operations](operations.md) for how to notice and fix it by hand.

## What it does not give you

**All or nothing is not the same as at the same moment.** The two databases commit one after the other. In between,
somebody who reads both sees the money leave the first account before it arrives in the second. This is real output
of [walkthrough.py](../python/walkthrough.py), for a transfer of 10 between two accounts with 1000 each:

```
bank_a committed
    others see  bank_a: 990
    others see  bank_b: 1000
```

The total is wrong for a moment, and for longer after a crash at this point. Programs that need the total have to
allow for it, for example by counting the transfers still under way.

**It does not make anything faster or more available.** Every participant has to be up for a transfer to succeed, and
it costs more round trips and disk writes: see the [benchmark](benchmark.md).

**It does not detect deadlocks between databases.** Each server only sees its own locks. Change rows in the same order
everywhere, or use lock timeouts.

## When not to use it

```mermaid
flowchart TD
    Q1{"Must several databases<br/>change together?"}
    Q1 -- no --> O["Ordinary transaction"]
    Q1 -- yes --> Q2{"Could the data live<br/>in one database?"}
    Q2 -- yes --> O
    Q2 -- no --> Q3{"May the second change<br/>come a little later?"}
    Q3 -- yes --> B["Outbox"]
    Q3 -- no --> Q4{"Is there a coordinator that<br/>always comes back?"}
    Q4 -- yes --> T["Two-phase commit"]
    Q4 -- no --> S["Build that first"]
```

* **One database is enough?** An ordinary transaction gives the same guarantee, faster and with nothing to recover.
* **Is a delay acceptable?** Write the change *and* a message about it in one ordinary transaction, and have a
  separate process deliver the message to the other database, repeating it until it succeeds. The receiver has to
  recognise a message it has already seen. This "outbox" needs no prepared transactions, and a database that is down
  does not block the other. [outbox.py](../python/outbox.py) does the same transfer that way, and
  [the how-to](howto.md#without-two-phase-commit-the-outbox) compares the two.
* Two-phase commit is right when several databases have to change together, at once, and you control a coordinator
  that is always restarted.

## Glossary

| Term | Meaning |
|---|---|
| **branch** | the part of a global transaction in one database |
| **coordinator** | the program that asks all participants to prepare, and decides; *transaction manager* in Java |
| **decision log** | where the coordinator writes down what it decided to commit |
| **format ID, gtrid, bqual** | the three items of a transaction ID |
| **global transaction** | all branches together |
| **heuristic decision** | somebody other than the coordinator, usually an administrator, ended a prepared transaction |
| **in limbo** | Firebird's name for prepared and not resolved |
| **participant** | a database that takes part; *resource manager* in XA |
| **prepare** | the first phase: promise to be able to commit |
| **presumed abort** | no entry in the decision log means roll back |
| **recovery** | finding the prepared transactions of an interrupted run, and ending them |
| **XA** | the X/Open standard for all this; JTA brings it to Java |
