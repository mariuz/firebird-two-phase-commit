# Roadmap

Where this project is going. There are no dates. Small, concrete tasks are in [TODO.md](TODO.md).

```mermaid
flowchart TB
    D["Done<br/>transfer, recovery,<br/>both drivers together"] --> N["1. Correct in every failure<br/>errors in the second phase,<br/>servers that go away"]
    N --> R["2. Released drivers<br/>no branch to install"]
    R --> M["3. Closer to real use<br/>transaction manager,<br/>asyncio, several clients"]
    M --> O["4. More participants<br/>other drivers and databases"]
```

## Done

- [x] Transfer between two databases with a decision log, in Python and Java
- [x] Recovery of a crash in one language by the other
- [x] firebird-driver, the official driver for Python, as a third side
- [x] Tests on Firebird 3, 4, 5 and a snapshot of 6, on every push and weekly
- [x] Benchmark of eight ways to make a transfer, with several clients, network delay and recovery
- [x] [Results](https://mariuz.github.io/firebird-two-phase-commit/) of every tag and release, measured by a workflow
- [x] Documentation of the protocol, the internals and the ID format
- [x] Two reports about Jaybird's XA recovery, [posted to firebird-java](https://groups.google.com/g/firebird-java/c/hS7iSoL57ok)

## 1. Correct in every failure

- [x] An error in the second phase is reported as "not finished", and the other databases are committed all the same
- [x] A lost connection does not keep the other databases from being rolled back
- [x] Only one coordinator at a time
- [x] Recovery does what it can when a database is missing
- [x] Tests that cut the connection to a server before `prepare`, before the decision and before `commit`
- [x] The second phase is tried again at once, through a new connection, not only by the next recovery
- [x] Tests that restart a server while a transaction is prepared, and between the decision and the commit

## 2. Released drivers

| Waiting for | What changes here |
|---|---|
| a release of pyfirebirdsql with the `tpc_*` methods of [#157](https://github.com/nakagami/pyfirebirdsql/pull/157), merged on 21 December 2026 | `requirements.txt` names a release instead of a commit of the master branch |
| an answer to the [reports about Jaybird](docs/jaybird-reports/README.md) | `Transfer.java` may no longer need to skip resolved transactions, and `test_resolved_are_kept` changes |
| the release of Firebird 6 | the snapshot in the tests becomes the release |

## 3. Closer to real use

- [x] An example with a transaction manager for Java, Narayana, in place of `Transfer.java`, with a branch
      prepared by Python that it has to leave alone:
      [NarayanaTransfer.java](java/src/main/java/demo/NarayanaTransfer.java)
- [x] An asyncio version that prepares and commits all databases in parallel: [transfer_aio.py](python/transfer_aio.py)
- [x] The outbox as a second sample, to compare the two: [outbox.py](python/outbox.py) and
      [the comparison](docs/howto.md#without-two-phase-commit-the-outbox)

## 4. More participants

- [x] Other Firebird drivers, if they can prepare with a message: [none of them can](docs/drivers.md); fbclient's
      own two-phase commit, which some use, is in [dtc.py](python/dtc.py)
- [x] A transfer between Firebird and PostgreSQL, whose `PREPARE TRANSACTION` serves the same purpose:
      `transfer.py` with `BANK_B=postgresql://...`, [how it works](docs/howto.md#firebird-and-postgresql)

## Not planned

* **A transaction manager.** This is a sample to learn from. For Java there are good ones, and for Python the decision log
  and recovery of `transfer.py` are a starting point.
* **Three-phase commit or consensus protocols.** They solve the problem of the lost coordinator, but Firebird has no
  support for them.

Ideas and corrections are welcome as [issues](https://github.com/mariuz/firebird-two-phase-commit/issues).
