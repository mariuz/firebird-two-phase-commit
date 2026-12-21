# Benchmark

What does the guarantee cost? One client makes transfers in a loop, in five ways. `bench.py` and `Bench.java` do the
same work with prepared statements; each run checks at the end that no money appeared or disappeared.

## Results

From a [run of the workflow](https://github.com/mariuz/firebird-two-phase-commit/actions/runs/50767951929) on
21 December 2026, on a machine of GitHub Actions with both servers and the client on it.

Firebird 5.0.4; pyfirebirdsql 1.5.1 with pull request #157 on Python 3.12.16, Jaybird 6.0.7 on Java 21.0.13.1. 3 rounds of 3 seconds for each line.

| Transfers per second (median ms, 95th percentile) | pyfirebirdsql | Jaybird |
|---|---:|---:|
| One database, ordinary commit | **759** (1.26, 1.62) | **667** (1.44, 1.76) |
| One database, two-phase commit | **401** (2.42, 2.85) | **386** (2.50, 2.97) |
| Two databases, two ordinary commits (**not atomic**) | **442** (2.21, 2.72) | **417** (2.35, 2.73) |
| Two databases, two-phase commit | **212** (4.60, 5.33) | **223** (4.44, 5.07) |
| Two databases, two-phase commit and decision log | **139** (6.95, 7.87) | **152** (6.46, 7.38) |

Where the time goes, median milliseconds:

| | Driver | work | prepare | log | commit |
|---|---|---:|---:|---:|---:|
| One database, ordinary commit | pyfirebirdsql | 0.81 |  |  | 0.45 |
| One database, ordinary commit | Jaybird | 0.90 |  |  | 0.52 |
| One database, two-phase commit | pyfirebirdsql | 0.85 | 0.85 |  | 0.70 |
| One database, two-phase commit | Jaybird | 0.92 | 0.91 |  | 0.65 |
| Two databases, two ordinary commits (**not atomic**) | pyfirebirdsql | 1.28 |  |  | 0.93 |
| Two databases, two ordinary commits (**not atomic**) | Jaybird | 1.36 |  |  | 0.98 |
| Two databases, two-phase commit | pyfirebirdsql | 1.31 | 1.78 |  | 1.48 |
| Two databases, two-phase commit | Jaybird | 1.21 | 1.80 |  | 1.42 |
| Two databases, two-phase commit and decision log | pyfirebirdsql | 1.31 | 1.82 | 2.26 | 1.49 |
| Two databases, two-phase commit and decision log | Jaybird | 1.18 | 1.80 | 2.06 | 1.40 |

## What it says

* **Two-phase commit across two databases took about twice as long as two ordinary commits** (4.6 against 2.2 ms in
  Python, 4.4 against 2.4 ms in Java). But the ordinary commits do not do the same thing: they can lose money in a
  crash.
* **With the decision log, which a real coordinator needs, about three times as long.** The log is two more ordinary
  transactions, one to write the decision and one to forget it. A coordinator could save the second by deleting old
  entries in batches.
* **The driver hardly matters.** The time goes to the servers, which have to write to disk in both phases. Python and
  Java were within about 15% of each other.
* **One database is much cheaper than two.** If the data can live together, an ordinary transaction gives the same
  guarantee in a fifth of the time.

## How to read it

* It is a small benchmark: one client, tiny transactions, one short run. It shows proportions, not what your system
  will do.
* There is no network in between. Each phase needs a round trip to every database, so between machines the distance
  adds to every one of them. A coordinator can prepare the databases in parallel, which this one does not do.
* In real transactions, with more work in them, the cost of the two phases weighs less.
* The workflow measures every Firebird version, but each on a machine of its own, and those differ. Compare the lines
  within one table, not one table with another. All of them are in the
  [summary of each run](https://github.com/mariuz/firebird-two-phase-commit/actions/workflows/test.yml).

## Run it yourself

```bash
mkdir -p results
python python/init.py
python python/bench.py --json results/python.json
java -cp java/target/demo.jar demo.Bench --json results/java.json
python report.py results/python.json results/java.json
```

About a minute for each driver. `--seconds` and `--rounds` make it longer; the default is 3 rounds of 3 seconds for
each line.
