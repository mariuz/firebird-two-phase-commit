# Two-phase commit with Firebird, from Python and Java

[![Tests](https://github.com/mariuz/firebird-two-phase-commit/actions/workflows/test.yml/badge.svg)](https://github.com/mariuz/firebird-two-phase-commit/actions/workflows/test.yml)

Money moves from an account in one Firebird database to an account in another one. Either both databases
change or neither does, even if the program crashes halfway.

This sample does it twice, with [pyfirebirdsql](https://github.com/nakagami/pyfirebirdsql) (Python) and with
[Jaybird](https://github.com/FirebirdSQL/jaybird) (Java). Both drivers store transaction IDs in the same format,
so the two sides are interchangeable: **a transfer that crashed in Python can be finished in Java, and the other
way round.** The tests prove it on every push, with real servers.

| | |
|---|---|
| [How two-phase commit works](docs/two-phase-commit.md) | the protocol in diagrams, every kind of crash, what it does not give you, glossary |
| [Internals](docs/internals.md) | what is sent to Firebird and what the server writes, step by step |
| [Architecture](docs/architecture.md) | how the sample is built, and why |
| [How to use it](docs/howto.md) | the code in Python and Java, side by side, and the mistakes to avoid |
| [Interoperability](docs/interoperability.md) | the ID format byte by byte, and where the drivers differ |
| [Other drivers](docs/drivers.md) | which other drivers could take part, .NET's `TransactionScope`, and fbclient's own two-phase commit |
| [Operations](docs/operations.md) | finding and resolving transactions in limbo by hand |
| [Benchmark](docs/benchmark.md), [results of every release](https://mariuz.github.io/firebird-two-phase-commit/) | what it costs, and what makes it faster |
| [Roadmap](ROADMAP.md), [to do](TODO.md) | where it is going, and known defects |

> **pyfirebirdsql needs a version with the `tpc_*` methods.** They came with
> [pull request #157](https://github.com/nakagami/pyfirebirdsql/pull/157), merged but not in a release yet;
> `python/requirements.txt` installs the master branch as it was after it. Jaybird is the released version 6.0.7.

The Python programs also run with [firebird-driver](https://github.com/FirebirdSQL/python3-driver), the official driver, which
uses Firebird's own client library: set `DRIVER=firebird-driver`. It is the third side in the tests and in the benchmark.
[How that works](docs/howto.md#with-firebird-driver).

bank_b can also be a PostgreSQL database, so that one transfer changes a Firebird and a PostgreSQL database together:
`BANK_B=postgresql://postgres:masterkey@localhost:13053/bank_b python python/transfer.py 1 2 50`.
[How that works](docs/howto.md#firebird-and-postgresql).

## Quick start

You need Docker, Python 3.10 or later, and Java 17 or later with Maven.

```bash
git clone https://github.com/mariuz/firebird-two-phase-commit
cd firebird-two-phase-commit

docker compose up -d --wait                         # two Firebird servers, ports 13051 and 13052,
                                                    # and PostgreSQL on 13053

python -m venv .venv
. .venv/bin/activate                                # Windows: .venv\Scripts\activate
pip install -r python/requirements.txt
mvn -q -f java/pom.xml package

python python/init.py                               # accounts 1 to 100, with 1000 each
```

A transfer from account 1 in `bank_a` to account 2 in `bank_b`:

```console
$ python python/transfer.py 1 2 50
transferred 50 (0f5e0b0c-...)
bank_a account 1: 950
bank_b account 2: 1050
```

### Crash in Python, recover in Java

`--crash` kills the program at the worst moments. Here both databases have promised to commit, the decision is
written down, and the program dies before telling them:

```console
$ python python/transfer.py 1 2 50 --crash decided
crash: decided
```

The transfer hangs in the air: the two rows cannot even be read. Java finishes it:

```console
$ java -cp java/target/demo.jar demo.Transfer --recover
bank_a: committed 6c1c1c0e-...
bank_b: committed 6c1c1c0e-...
```

Try `--crash prepared` (no decision yet, so recovery rolls back) and `--crash half` (one database committed, the
other did not). `demo.Transfer` takes the same options as `transfer.py`, so you can swap the roles.

### Lose a server in the middle

`--pause` waits for the Enter key at one of the points `working`, `prepared` and `decided`, so that there is time to
break something:

```console
$ python python/transfer.py 1 2 50 --pause decided
paused: decided
```

Now run `docker compose stop bank_b` in another terminal and press Enter. The transfer is decided, so it is not undone.
The program tries the commit again through a new connection for about two seconds, and then gives up:

```console
not finished, run --recover: decided, but not committed everywhere: bank_b: ...
```

Start the server again with `docker compose start bank_b`, and either program finishes the work with `--recover`. Had
the server been back within those two seconds, the transfer would have ended by itself. While
one program is paused, the other one refuses to start: only one coordinator may be at work.

The exit status is 0 if everything is done, 1 if nothing was transferred or recovery is not complete, and 3 if the
transfer is not finished.

### Faster

Two options do what the [benchmark](docs/benchmark.md) found to save the most time, in both programs:

```console
$ python python/transfer.py 1 2 50 --parallel --batch 100
```

`--parallel` prepares both databases at the same time, and commits them at the same time. `--batch 100` leaves the
decision of a finished transfer in the log, and the recovery at the start of a later run deletes them when there are 100,
in one transaction. Neither weakens the guarantee: a decision that stays only means that recovery finds nothing to do
for it. `--crash between-prepares` and `--crash half` have no meaning with `--parallel`.

### One step at a time

`tool.py` and `demo.Tool` have the same commands. One global transaction, with a branch prepared by each driver
and committed by the other one:

```bash
python python/tool.py                      prepare bank_a order-1 bank_a 1 -10
java -cp java/target/demo.jar demo.Tool    prepare bank_b order-1 bank_b 2 10

java -cp java/target/demo.jar demo.Tool    recover bank_a       # Java sees what Python prepared
python python/tool.py                      recover bank_b       # and the other way round

java -cp java/target/demo.jar demo.Tool    commit bank_a order-1 bank_a
python python/tool.py                      commit bank_b order-1 bank_b
```

Use a new ID each time; [this is why](docs/interoperability.md#never-use-an-id-twice).

## What is in here

```
compose.yaml               two Firebird servers
python/
  banks.py                 connections, FORMAT_ID
  init.py                  creates or resets the tables
  native.py                firebird-driver with the same methods
  transfer.py              the coordinator: transfer, decision log, recovery
  transfer_aio.py          the same with asyncio, every step in both databases at once
  outbox.py                the same transfer without two-phase commit, to compare
  dtc.py                   the same with fbclient's own two-phase commit, to compare
  tool.py                  single steps
  walkthrough.py           shows what is sent and stored at each step
  bench.py                 benchmark
  delay_proxy.py           a slower network, for the benchmark
java/src/main/java/demo/
  Banks.java  BankXid.java  Transfer.java  Tool.java  Bench.java      the same in Java
  NarayanaTransfer.java    the transfer with Narayana, a transaction manager, as coordinator
tests/test_interop.py      all drivers against the same databases
benchmark.py               the whole benchmark, for all drivers
report.py                  turns results of bench.py into a table
page/                      the page with the results
docs/
ROADMAP.md  TODO.md
```

## Tests and benchmark

```bash
python -m unittest discover tests -v        # a few minutes; resets the tables

mkdir -p results
python python/init.py
python python/bench.py --json results/python.json
java -cp java/target/demo.jar demo.Bench --json results/java.json
python report.py results/python.json results/java.json

python benchmark.py results/5.json          # everything: clients, network delay, recovery
```

The [workflow](.github/workflows/test.yml) runs the tests on Firebird 3, 4, 5 and a snapshot of 6. For every tag `v*` and
every release, [another one](.github/workflows/benchmark.yml) runs the whole benchmark and adds the results to
[this page](https://mariuz.github.io/firebird-two-phase-commit/). To use another
version locally: `docker compose down -v`, then `FIREBIRD_VERSION=4 docker compose up -d --wait`.

`BANK_A` and `BANK_B` (`host:port:path`), `FB_USER` and `FB_PASSWORD` point both sides to other databases.
**The tests and `init.py` drop and recreate the tables `accounts`, `tpc_decisions`, `tpc_coordinator`, `outbox` and `inbox`, and `init.py` rolls back
every transaction in limbo that it recognises**, so do not point them at a database you care about.

`docker compose down -v` removes everything.

## About

A sample, not a transaction manager: it shows what one has to do. In Java, an application server or a library such
as Narayana or Atomikos does the coordinator's part through the same `XAResource` interface.
[NarayanaTransfer.java](java/src/main/java/demo/NarayanaTransfer.java) does the transfer that way; see
[the how-to](docs/howto.md#with-a-transaction-manager).

An independent project, not an official one of Firebird, Jaybird or pyfirebirdsql. Written with AI assistance
(Claude). [MIT license](LICENSE).
