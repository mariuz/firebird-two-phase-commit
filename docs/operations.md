# Operations

What to do when a transaction is stuck in limbo and no program is taking care of it.

## The symptom

The program that prepared the transaction is gone. Somebody reads or changes a row, and gets

```
record from transaction 25 is stuck in limbo
```

## 1. Let the coordinator do it

It is the only one that knows the decision. Restart it, or run its recovery:

```bash
python python/transfer.py --recover
# or
java -cp java/target/demo.jar demo.Transfer --recover
```

## 2. Look at what is there

With SQL, from any tool:

```sql
select rdb$transaction_id, rdb$transaction_description
from rdb$transactions
where rdb$transaction_state = 1;
```

With the tools of this sample, which decode the ID (as hexadecimal digits):

```bash
python python/tool.py recover bank_a
```

With `gfix`, which comes with the server:

```console
$ docker compose exec bank_a /opt/firebird/bin/gfix -list -user SYSDBA -password masterkey \
      /var/lib/firebird/data/bank_a.fdb
Transaction 25 is in limbo.
Transaction description item unknown
```

The second line only says that `gfix` does not know the format of the ID. It is harmless.

## 3. Find out the decision

**Do not guess.** Committing one part and rolling back the other produces exactly the damage two-phase commit is
there to prevent. Take the global transaction ID and look in the decision log, here in `bank_a`:

```sql
select * from tpc_decisions;
```

* The ID is there: **commit** it, in every database that has it in limbo.
* It is not there: **roll it back** everywhere.

If the log is lost, look at the other databases: if any of them has committed its part, commit the rest.

## 4. Resolve it

By ID, with either driver:

```bash
python python/tool.py commit bank_a <gtrid> <bqual>
java -cp java/target/demo.jar demo.Tool rollback bank_a <gtrid> <bqual>
```

IDs copied from the output of `recover` can be used as they are, with the prefix `hex:`.

By Firebird's number, with `gfix`:

```bash
gfix -commit   25 -user SYSDBA -password masterkey /var/lib/firebird/data/bank_a.fdb
gfix -rollback 25 -user SYSDBA -password masterkey /var/lib/firebird/data/bank_a.fdb
```

## Is its owner still connected?

A transaction in limbo may belong to a coordinator that is just between the two phases. Make sure that it is gone
before resolving anything by hand. Firebird 6 protects you: it refuses, after about 15 seconds, with
`cannot reconnect, transaction is in use`. Firebird 3, 4 and 5 do what they are told.

## Watching for it

A transaction should be in limbo for milliseconds. Check for old ones regularly: run the query of step 2 twice, some
seconds apart. A number that appears both times needs attention.

## Who may do this

Do not count on privileges for protection. In a test on Firebird 3, 4, 5 and 6, an ordinary user without any special
role could list a transaction prepared by SYSDBA, and commit it.
