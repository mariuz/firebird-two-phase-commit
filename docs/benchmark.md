# Benchmark

What does the guarantee cost, and what makes it cheaper? `bench.py`, with either of two drivers, and
`Bench.java` do the same work with prepared statements; each run checks at the end that no money appeared or disappeared.

**[The results of every release](https://mariuz.github.io/firebird-two-phase-commit/)**, for Firebird 3, 4, 5 and a
snapshot of 6, with charts. The tables below are an example.

## Results

From a [run of the workflow](https://github.com/mariuz/firebird-two-phase-commit/actions/runs/50806273136) on 21 December 2026, on a machine of GitHub Actions with both servers and the
client on it. Firebird 5.0.4; pyfirebirdsql 1.5.1 with pull request #157 on Python 3.12.16,
firebird-driver 2.1.2 with fbclient 5.0, Jaybird 6.0.7 on
Java 21.0.13.1.

### Eight ways to make a transfer

| Transfers per second (median ms) | pyfirebirdsql | firebird-driver | Jaybird |
|---|---:|---:|---:|
| One database, ordinary commit | **1338** (0.71) | **1268** (0.76) | **1430** (0.70) |
| One database, two-phase commit | **764** (1.25) | **747** (1.30) | **822** (1.22) |
| Two databases, two ordinary commits (**not atomic**) | **815** (1.18) | **827** (1.18) | **900** (1.10) |
| Two databases, two-phase commit | **412** (2.38) | **418** (2.36) | **459** (2.17) |
| ... and decision log, as in `transfer.py` | **283** (3.48) | **291** (3.41) | **311** (3.19) |
| ... prepare and commit in parallel | **336** (2.92) | **342** (2.89) | **392** (2.55) |
| ... old decisions deleted in batches of 100 | **330** (2.97) | **339** (2.91) | **367** (2.70) |
| ... both | **406** (2.39) | **406** (2.39) | **481** (2.05) |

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
  library, were within about 5% of each other, and Jaybird 10 to 20% faster. The time goes to the servers.

### Several clients at the same time

Transfers per second of all clients together, pyfirebirdsql / firebird-driver / Jaybird:

| Clients | Two ordinary commits | With log | Parallel and batches |
|---:|---:|---:|---:|
| 1 | 814 / 803 / 875 | 282 / 285 / 303 | 407 / 410 / 465 |
| 2 | 1488 / 1421 / 1766 | 534 / 531 / 613 | 764 / 766 / 942 |
| 4 | 2493 / 2402 / 3532 | 922 / 940 / 1250 | 1174 / 1212 / 1730 |
| 8 | 2864 / 2974 / 4602 | 1124 / 1202 / 1650 | 1337 / 1452 / 1872 |

Two-phase commit scales like ordinary commits here: up to four clients, more clients make more transfers. With eight, the
four processors are busy, and the gain of the parallel version shrinks. Python uses one process for each client, Java one
thread.

### A slower network

Median milliseconds of a transfer, pyfirebirdsql / firebird-driver / Jaybird, with a proxy that delays all data:

| Added to each round trip | Two ordinary commits | With log | Parallel | Parallel and batches |
|---:|---:|---:|---:|---:|
| 0 ms | 1.6 / 1.6 / 1.6 | 4.4 / 4.3 / 4.4 | 3.8 / 3.7 / 3.6 | 3.0 / 2.9 / 2.8 |
| 2 ms | 14.8 / 14.9 / 19.5 | 34.8 / 35.5 / 44.3 | 30.4 / 30.6 / 38.9 | 22.9 / 23.0 / 29.5 |
| 5 ms | 35.3 / 35.8 / 47.5 | 83.1 / 83.0 / 106.3 | 71.3 / 70.9 / 93.6 | 53.3 / 53.4 / 70.6 |
| 10 ms | 66.6 / 66.2 / 89.0 | 155.4 / 155.5 / 201.3 | 133.0 / 132.2 / 177.9 | 99.5 / 99.7 / 133.4 |

* **Between machines, round trips are all that counts.** At 10 ms, two ordinary commits need about 66 ms in Python: six
  round trips and a half. With the log it is 15 round trips.
* Parallel phases and batches together save more than a third.
* Jaybird needed about a third more time than the two Python drivers, which means more round trips for the same transfer. Without a
  delay it was a little faster.

### Recovery with many transactions in limbo

A crash leaves transfers prepared in both databases, half of them with a decision. The time of `recover()`:

| Transfers left in limbo | pyfirebirdsql | firebird-driver | Jaybird |
|---:|---:|---:|---:|
| 10 | 0.08 s (7.7 ms each) | 0.04 s (4.1 ms each) | 0.26 s (25.8 ms each) |
| 50 | 0.55 s (11.0 ms each) | 0.08 s (1.6 ms each) | 0.92 s (18.3 ms each) |
| 100 | 1.82 s (18.2 ms each) | 0.13 s (1.3 ms each) | 1.68 s (16.8 ms each) |
| 200 | 6.65 s (33.2 ms each) | 0.21 s (1.0 ms each) | 3.14 s (15.7 ms each) |
| 400 | 25.11 s (62.8 ms each) | 0.41 s (1.0 ms each) | 6.01 s (15.0 ms each) |

With Jaybird each transfer costs about the same, however many there are, and with firebird-driver very little. **With
pyfirebirdsql, twice as many take almost four times as long**: its `tpc_commit(xid)` and `tpc_rollback(xid)` read the list of all
prepared transactions again each time. [native.py](../python/native.py) uses the number that `tpc_recover()` has already found,
and that makes the difference, not the client library. It does not matter for the few that a crash normally leaves; with
hundreds, recover with `DRIVER=firebird-driver` or with the Java program.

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
