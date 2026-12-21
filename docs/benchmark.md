# Benchmark

What does the guarantee cost, and what makes it cheaper? `bench.py` and `Bench.java` do the same work with prepared
statements; each run checks at the end that no money appeared or disappeared.

**[The results of every release](https://mariuz.github.io/firebird-two-phase-commit/)**, for Firebird 3, 4, 5 and a
snapshot of 6, with charts. The tables below are an example.

## Results

From a [run of the workflow](https://github.com/mariuz/firebird-two-phase-commit/actions/runs/50800459359) on 21 December 2026, on a machine of GitHub Actions with both servers and the
client on it. Firebird 5.0.4; pyfirebirdsql 1.5.1 with pull request #157 on Python 3.12.16, Jaybird 6.0.7 on
Java 21.0.13.1.

### Eight ways to make a transfer

| Transfers per second (median ms) | pyfirebirdsql | Jaybird |
|---|---:|---:|
| One database, ordinary commit | **1366** (0.69) | **1502** (0.67) |
| One database, two-phase commit | **777** (1.24) | **865** (1.17) |
| Two databases, two ordinary commits (**not atomic**) | **821** (1.17) | **935** (1.06) |
| Two databases, two-phase commit | **416** (2.36) | **474** (2.11) |
| ... and decision log, as in `transfer.py` | **285** (3.45) | **323** (3.09) |
| ... prepare and commit in parallel | **336** (2.90) | **401** (2.47) |
| ... old decisions deleted in batches of 100 | **334** (2.93) | **379** (2.61) |
| ... both | **409** (2.37) | **492** (2.00) |

* **Two-phase commit took twice as long as two ordinary commits.** But the ordinary commits do not do the same thing:
  they can lose money in a crash.
* **With the decision log, which a real coordinator needs, three times as long.** The log is two more ordinary
  transactions, one to write the decision and one to forget it.
* **Two simple changes win back a third of that**: to prepare and commit both databases at the same time, and to delete old
  decisions in batches. Together they make the whole thing as fast as two-phase commit without a log. Neither weakens the
  guarantee: a decision that is deleted late only means that recovery finds nothing to do for it.
* **One database is much cheaper than two.** If the data can live together, an ordinary transaction gives the same
  guarantee in a fifth of the time.

### Several clients at the same time

Transfers per second of all clients together, pyfirebirdsql / Jaybird:

| Clients | Two ordinary commits | With log | Parallel and batches |
|---:|---:|---:|---:|
| 1 | 826 / 922 | 286 / 320 | 412 / 484 |
| 2 | 1488 / 1791 | 535 / 637 | 767 / 971 |
| 4 | 2481 / 3558 | 922 / 1243 | 1179 / 1732 |
| 8 | 2895 / 4620 | 1122 / 1667 | 1338 / 1865 |

Two-phase commit scales like ordinary commits here: up to four clients, more clients make more transfers. With eight, the
four processors are busy, and the gain of the parallel version shrinks. Python uses one process for each client, Java one
thread.

### A slower network

Median milliseconds of a transfer, pyfirebirdsql / Jaybird, with a proxy that delays all data:

| Added to each round trip | Two ordinary commits | With log | Parallel | Parallel and batches |
|---:|---:|---:|---:|---:|
| 0 ms | 1.5 / 1.6 | 4.3 / 4.2 | 3.6 / 3.5 | 2.9 / 2.8 |
| 2 ms | 14.7 / 19.2 | 35.0 / 44.0 | 29.7 / 38.6 | 22.4 / 29.2 |
| 5 ms | 34.7 / 46.3 | 81.6 / 104.1 | 69.7 / 91.7 | 52.3 / 68.8 |
| 10 ms | 65.5 / 87.3 | 154.2 / 196.8 | 131.6 / 174.6 | 98.6 / 131.1 |

* **Between machines, round trips are all that counts.** At 10 ms, two ordinary commits need about 65 ms in Python: six
  round trips and a half. With the log it is 15 round trips.
* Parallel phases and batches together save more than a third.
* Jaybird needed about a third more time than pyfirebirdsql, which means more round trips for the same transfer. Without a
  delay it was a little faster.

### Recovery with many transactions in limbo

A crash leaves transfers prepared in both databases, half of them with a decision. The time of `recover()`:

| Transfers left in limbo | pyfirebirdsql | Jaybird |
|---:|---:|---:|
| 10 | 0.07 s (7.5 ms each) | 0.24 s (23.5 ms each) |
| 50 | 0.55 s (10.9 ms each) | 0.86 s (17.3 ms each) |
| 100 | 1.78 s (17.8 ms each) | 1.59 s (15.9 ms each) |
| 200 | 6.43 s (32.1 ms each) | 3.07 s (15.3 ms each) |
| 400 | 24.46 s (61.2 ms each) | 5.91 s (14.8 ms each) |

In Java each transfer costs about the same, however many there are. **In Python, twice as many take almost four times as
long**: `tpc_commit(xid)` and `tpc_rollback(xid)` of pyfirebirdsql read the list of all prepared transactions again each time.
That does not matter for the few that a crash normally leaves; with thousands, use Jaybird or `gfix`
([operations](operations.md)).

## How to read it

* These are tiny transactions and short runs. They show proportions, not what your system will do. In real
  transactions, with more work in them, the two phases weigh less.
* The clients share the machine with the servers, and never compete for the same accounts.
* The workflow measures every Firebird version and every release on a machine of its own, and those differ, sometimes by a
  factor of two or more. In this run, the machine of Firebird 3 was slow and unsteady. Compare the numbers within one
  selection, not one selection with another.
* The two drivers are measured one after the other on the same machine.

## Run it yourself

Everything, about ten minutes, or two with `--quick`, which only shows that it works:

```bash
python benchmark.py results/5.json
```

It works in databases of its own, `bank_a_bench` and `bank_b_bench`, and drops them at the end. To look at the result as a page:

```bash
mkdir -p results/runs && mv results/5.json results/runs/
python page/publish.py results/runs results/site preview 0000000 https://example.org
python -m http.server -d results/site
```

Single measurements, which use the databases of the sample:

```bash
python python/init.py
python python/bench.py --clients 4 --scenarios two_db,two_db_tpc_log --json results/python.json
java -cp java/target/demo.jar demo.Bench --clients 4 --scenarios two_db,two_db_tpc_log --json results/java.json
python report.py results/python.json results/java.json
python python/bench.py --recovery 50
```

## How the page is made

```mermaid
flowchart LR
    T["Tag v*<br/>or release"] --> M["measure<br/>one machine for each<br/>Firebird version"]
    M -->|JSON files| P["publish<br/>page/publish.py"]
    P --> G["branch gh-pages<br/>data/&lt;tag&gt;.json"]
    G --> W["results page"]
```

[benchmark.yml](../.github/workflows/benchmark.yml) starts for every tag that begins with `v` and for every published release. The
results of older releases stay on the page. Started by hand (`gh workflow run benchmark.yml`), the results appear as
"preview" and replace the previous preview. If a version of Firebird fails, the others are published all the same.
