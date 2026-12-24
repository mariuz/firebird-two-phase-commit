# To do

Concrete tasks, the most important first in each group. The larger picture is in [ROADMAP.md](ROADMAP.md).

## Known defects

None at the moment. If you find one, please open an
[issue](https://github.com/mariuz/firebird-two-phase-commit/issues).

## Tests

None at the moment.

## Benchmark

None at the moment.

## Documentation

- [ ] How to back up two databases that are connected by two-phase commit
- [ ] What replication does with prepared transactions
- [ ] Windows commands in the quick start, apart from the activation of the virtual environment

## When something else is ready

- [ ] Install pyfirebirdsql from PyPI, once a release has
      [#157](https://github.com/nakagami/pyfirebirdsql/pull/157), merged on 21 December 2026. Until then
      `requirements.txt` installs the commit of the master branch that follows it
- [ ] Follow the answer to the [reports about Jaybird](docs/jaybird-reports/README.md)
- [ ] Recommend Firebird 4.0.8 and 5.0.5 once they are released: 4.0.7 and 5.0.4 can lose updates under two-phase
      commit, see "Firebird versions" in [docs/benchmark.md](docs/benchmark.md). Find out whether Firebird 3 has the same
      problem with a longer run of `repro/lost_update.py`
