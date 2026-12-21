# To do

Concrete tasks, the most important first in each group. The larger picture is in [ROADMAP.md](ROADMAP.md).

## Known defects

- [ ] **A failure in the second phase is reported wrongly.** If `tpc_commit()` fails after the decision, `transfer.py`
      prints "nothing transferred", although the transfer will be completed by the next recovery. `Transfer.java` ends
      with a stack trace in this case. Both should say that the transfer is decided and not finished.
- [ ] **One failed rollback stops the others.** In `transfer.py`, an error in `tpc_rollback()` leaves the loop, so the
      remaining databases are not told. Nothing is lost, since closing the connection or the next recovery rolls them
      back, but it takes longer than necessary and hides the original error.
- [ ] **Nothing prevents two coordinators.** Recovery of one could roll back a transfer of the other between its two
      phases. A lock held on a row of `bank_a` while the program runs would do.
- [ ] **Recovery needs every database.** If `bank_b` is down, what is in limbo in `bank_a` is not resolved either.

## Tests

- [ ] Restart a server while a transaction is prepared. Tried by hand on Firebird 5, where it worked
- [ ] Lose the connection during `prepare` and during `commit`
- [ ] Crash during recovery, then recover again
- [ ] Crash between the two `prepare`
- [ ] A transaction with another format ID is left alone by recovery
- [ ] Run `walkthrough.py` and compare its output with [internals.md](docs/internals.md)

## Benchmark

- [ ] Several clients at the same time
- [ ] Prepare and commit in parallel
- [ ] A delay between client and servers
- [ ] Delete old decisions in batches instead of one by one
- [ ] The time of a recovery with many transactions in limbo

## Documentation

- [ ] How to back up two databases that are connected by two-phase commit
- [ ] What replication does with prepared transactions
- [ ] Windows commands in the quick start, apart from the activation of the virtual environment

## When something else is ready

- [ ] Install pyfirebirdsql from PyPI, once a release has
      [#157](https://github.com/nakagami/pyfirebirdsql/pull/157)
- [ ] Follow the answer to the [reports about Jaybird](docs/jaybird-reports/README.md)
