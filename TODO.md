# To do

Concrete tasks, the most important first in each group. The larger picture is in [ROADMAP.md](ROADMAP.md).

## Known defects

None at the moment. If you find one, please open an
[issue](https://github.com/mariuz/firebird-two-phase-commit/issues).

## Tests

- [ ] Restart a server while a transaction is prepared. Tried by hand on Firebird 5, where it worked
- [ ] Lose the connection while the answer to `prepare` or `commit` is on its way. The tests cut it just before
- [ ] Crash during recovery, then recover again
- [ ] Crash between the two `prepare`
- [ ] A transaction with another format ID is left alone by recovery
- [ ] Run `walkthrough.py` and compare its output with [internals.md](docs/internals.md)
- [ ] The coordinator's computer disappears without closing its connections: how long does the server keep the lock?

## Benchmark

- [ ] `transfer.py` and `Transfer.java` prepare and commit in parallel and delete old decisions in batches, as the
      benchmark does
- [ ] Recovery in Python reads the list of prepared transactions again for each one, so many of them take long. This is
      in `tpc_commit(xid)` of [pyfirebirdsql #157](https://github.com/nakagami/pyfirebirdsql/pull/157)
- [ ] Clients that compete for the same accounts
- [ ] Larger transactions, in which the two phases weigh less

## Documentation

- [ ] How to back up two databases that are connected by two-phase commit
- [ ] What replication does with prepared transactions
- [ ] Windows commands in the quick start, apart from the activation of the virtual environment

## When something else is ready

- [ ] Install pyfirebirdsql from PyPI, once a release has
      [#157](https://github.com/nakagami/pyfirebirdsql/pull/157)
- [ ] Follow the answer to the [reports about Jaybird](docs/jaybird-reports/README.md)
