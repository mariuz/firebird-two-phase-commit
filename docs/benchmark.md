# Benchmark

What does the guarantee cost, and what makes it cheaper? `bench.py`, with either of two drivers, and
`Bench.java` do the same work with prepared statements; each run checks at the end that no money appeared or disappeared.

**[The results of every release](https://mariuz.github.io/firebird-two-phase-commit/)**, for Firebird 3, 4, 5 and a
snapshot of 6, with charts. The tables below are an example.

## Results

From a [run of the workflow](https://github.com/mariuz/firebird-two-phase-commit/actions/runs/50899507000) on 21 December 2026, on a machine of GitHub Actions with both servers and the
client on it. Firebird 4.0.7; pyfirebirdsql 1.5.1 with pull request #157 on Python 3.12.16,
firebird-driver 2.1.2 with fbclient 5.0, Jaybird 6.0.7 on
Java 21.0.13.1.

### Eight ways to make a transfer

| Transfers per second (median ms) | pyfirebirdsql | firebird-driver | Jaybird |
|---|---:|---:|---:|
| One database, ordinary commit | **1321** (0.72) | **1264** (0.77) | **1421** (0.70) |
| One database, two-phase commit | **745** (1.29) | **721** (1.34) | **822** (1.23) |
| Two databases, two ordinary commits (**not atomic**) | **796** (1.21) | **806** (1.21) | **877** (1.12) |
| Two databases, two-phase commit | **397** (2.45) | **407** (2.42) | **454** (2.18) |
| ... and decision log, as in `transfer.py` | **274** (3.58) | **284** (3.50) | **307** (3.24) |
| ... prepare and commit in parallel | **326** (3.01) | **331** (2.97) | **378** (2.60) |
| ... old decisions deleted in batches of 100 | **323** (3.03) | **332** (2.98) | **361** (2.73) |
| ... both | **397** (2.45) | **404** (2.42) | **474** (2.09) |

* **Two-phase commit took twice as long as two ordinary commits.** But the ordinary commits do not do the same thing:
  they can lose money in a crash.
* **With the decision log, which a real coordinator needs, three times as long.** The log is two more ordinary
  transactions, one to write the decision and one to forget it.
* **Two simple changes win back a third of that**: to prepare and commit both databases at the same time, and to delete old
  decisions in batches. Together they make the whole thing as fast as two-phase commit without a log. Neither weakens the
  guarantee: a decision that is deleted late only means that recovery finds nothing to do for it.
* **One database is much cheaper than two.** If the data can live together, an ordinary transaction gives the same
  guarantee in a fifth of the time.
* **The driver hardly matters here.** pyfirebirdsql, written in Python alone, and firebird-driver, with Firebird's own client
  library, were within about 5% of each other, and Jaybird 5 to 20% faster. The time goes to the servers.

### Several clients at the same time

Transfers per second of all clients together, pyfirebirdsql / firebird-driver / Jaybird:

| Clients | Two ordinary commits | With log | Parallel and batches |
|---:|---:|---:|---:|
| 1 | 796 / 813 / 882 | 277 / 282 / 308 | 398 / 404 / 470 |
| 2 | 1463 / 1392 / 1753 | 521 / 520 / 611 | 744 / 754 / 940 |
| 4 | 2423 / 2422 / 3500 | 894 / 912 / 1213 | 1144 / 1196 / 1694 |
| 8 | 2813 / 2917 / 4551 | 1086 / 1170 / 1657 | 1304 / 1399 / 1837 |

Two-phase commit scales like ordinary commits here: up to four clients, more clients make more transfers. With eight, the
four processors are busy, and the gain of the parallel version shrinks. Python uses one process for each client, Java one
thread.

### A slower network

Median milliseconds of a transfer, pyfirebirdsql / firebird-driver / Jaybird, with a proxy that delays all data:

| Added to each round trip | Two ordinary commits | With log | Parallel | Parallel and batches |
|---:|---:|---:|---:|---:|
| 0 ms | 1.6 / 1.6 / 1.6 | 4.5 / 4.4 / 4.4 | 3.8 / 3.8 / 3.6 | 3.0 / 3.0 / 2.9 |
| 2 ms | 14.6 / 14.9 / 19.3 | 35.3 / 35.6 / 44.7 | 30.1 / 29.9 / 39.1 | 22.6 / 22.7 / 29.3 |
| 5 ms | 35.2 / 35.0 / 46.8 | 82.6 / 82.9 / 104.9 | 70.3 / 70.5 / 92.8 | 52.6 / 52.7 / 69.6 |
| 10 ms | 65.9 / 65.9 / 87.6 | 154.7 / 154.6 / 197.8 | 132.4 / 131.7 / 175.2 | 99.6 / 99.2 / 131.7 |

* **Between machines, round trips are all that counts.** At 10 ms, two ordinary commits need about 66 ms in Python: six
  round trips and a half. With the log it is 15 round trips.
* Parallel phases and batches together save more than a third.
* Jaybird needed a quarter to a third more time than the two Python drivers, which means more round trips for the same transfer. Without a
  delay it was a little faster.

### Recovery with many transactions in limbo

A crash leaves transfers prepared in both databases, half of them with a decision. The time of `recover()`:

| Transfers left in limbo | pyfirebirdsql | firebird-driver | Jaybird |
|---:|---:|---:|---:|
| 10 | 0.07 s (6.8 ms each) | 0.04 s (4.4 ms each) | 0.23 s (23.2 ms each) |
| 50 | 0.20 s (3.9 ms each) | 0.09 s (1.8 ms each) | 0.89 s (17.8 ms each) |
| 100 | 0.36 s (3.6 ms each) | 0.13 s (1.3 ms each) | 1.63 s (16.3 ms each) |
| 200 | 0.70 s (3.5 ms each) | 0.26 s (1.3 ms each) | 3.08 s (15.4 ms each) |
| 400 | 1.35 s (3.4 ms each) | 0.47 s (1.2 ms each) | 5.95 s (14.9 ms each) |

Each transfer costs about the same, however many there are. Before
[a correction](https://github.com/nakagami/pyfirebirdsql/pull/157) that is in the version used here, pyfirebirdsql read the list of
all prepared transactions again for each one, and 400 took 25 seconds.

## How to read it

* These are tiny transactions and short runs. They show proportions, not what your system will do. In real
  transactions, with more work in them, the two phases weigh less.
* The clients share the machine with the servers, and never compete for the same accounts.
* The workflow measures every Firebird version and every release on a machine of its own, and those differ, sometimes by a
  factor of two or more. Compare the numbers within one
  selection, not one selection with another.
* The drivers are measured one after the other on the same machine.

## Run it yourself

Everything, about a quarter of an hour, or two minutes with `--quick`, which only shows that it works:

```bash
python benchmark.py results/5.json
```

Without a client library for firebird-driver, add `--drivers pyfirebirdsql,Jaybird`.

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
