# How two-phase commit works

## The problem

A transfer takes 50 from an account in database A and adds 50 to an account in database B. Each database can
guarantee its own half. Nobody guarantees both:

```
commit A   -- done
           -- the program crashes, or the network fails
commit B   -- never happens: 50 are gone
```

Changing the order only changes who loses.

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

* If anything fails **before** the decision, everything is rolled back.
* **After** the decision there is no way back. A database that cannot be reached is told later, as many times as it
  takes. It has promised that it will be able to commit.

The promise is what makes it work, and it is a strong one: a prepared transaction survives the end of its
connection and a restart of the server.

## Transaction IDs

Each database only knows its own part. The ID tells which parts belong together. It has three items, defined by
the X/Open XA standard and used by both PEP 249 and JTA:

| Item | Meaning | In this sample |
|---|---|---|
| format ID | a number that tells whose transaction this is | `20261`, always |
| global transaction ID | the same for all parts of one global transaction; at most 64 bytes | a new UUID for each transfer |
| branch qualifier | tells the parts apart; at most 64 bytes | the name of the bank |

## When it crashes

After a crash the coordinator asks every database for the transactions it holds prepared, and compares them with
its decision log. The option `--crash` stops the program at each of these points:

| Crash | In the decision log | In limbo | Recovery | Result |
|---|---|---|---|---|
| before the first `prepare` | nothing | nothing; the server rolls back | nothing to do | no transfer |
| `--crash prepared` | nothing | both | roll back both | no transfer |
| `--crash decided` | the transfer | both | commit both | transfer complete |
| `--crash half` | the transfer | one, the other is committed | commit the one left | transfer complete |

No line ends with half a transfer.

"No entry means roll back" is called *presumed abort*. It is why nothing needs to be written down for a transfer
that fails.

### The decision log

It is the heart of the matter: a prepared transaction does not know how the story ends. The log has to be

1. **on disk before the first commit** of the second phase,
2. **a separate transaction.** If the entry were part of a transfer branch, it would itself be in limbo;
3. **kept until every participant has committed.**

This sample uses a table in `bank_a`, `tpc_decisions`, written through its own connection. A file with `fsync` would
do too.

## In limbo

Firebird calls a transaction *in limbo* when it is prepared and not resolved. Until somebody resolves it:

* the rows it changed can neither be changed **nor read** by others. They get
  `record from transaction 25 is stuck in limbo`;
* the server never decides by itself. It does not know the decision either.

So an unattended crash blocks other users. Run recovery when the program starts, and see
[Operations](operations.md) for how to notice and fix it by hand.

## When not to use it

* **One database is enough?** An ordinary transaction gives the same guarantee, faster and with nothing to recover.
* **Is a delay acceptable?** Write the change *and* a message about it in one ordinary transaction, and have a
  separate process deliver the message to the other database, repeating it until it succeeds. This "outbox" needs no
  prepared transactions, and a database that is down does not block the other.
* Two-phase commit is right when several databases have to change together, at once, and you control a coordinator
  that is always restarted.
