"""Lost updates with two-phase commit under contention?

    python lost_update.py <database> [--mode commit|prepare] [--isolation rc|snapshot]
                          [--clients 4] [--rows 10] [--seconds 10] [--hold 0]

<database> is a connection string for firebird-driver, such as
inet://localhost:3050//var/lib/firebird/data/repro.fdb; FBCLIENT names the
client library, ISC_USER and ISC_PASSWORD the user.

Each client is a process of its own. In a loop it adds 1 to a random row of the
table LOST_UPDATE with

    update lost_update set n = n + 1 where id = ? returning n

in a transaction of its own, read committed record version wait (or snapshot
wait), and then

    commit    only commits
    prepare   prepares it with isc_prepare_transaction2, then commits it

--hold waits this many milliseconds between prepare (or the update) and the
commit. An update that fails with an update conflict is rolled back and made
again. At the end, every row must hold the number of committed updates of it,
and every update must have changed one row: the row exists, and an update that
cannot change it has to fail with an update conflict. And no two committed
updates of a row may return the same new n.
"""
import argparse
import multiprocessing
import os
import random
import sys
import time

from firebird.driver import Isolation, connect, driver_config, tpb
from firebird.driver.types import DatabaseError

ISOLATIONS = {'rc': Isolation.READ_COMMITTED_RECORD_VERSION, 'snapshot': Isolation.SNAPSHOT}


def configure():
    if os.environ.get('FBCLIENT'):
        driver_config.fb_client_library.value = os.environ['FBCLIENT']


def open_database(database):
    return connect(database, user=os.environ.get('ISC_USER', 'SYSDBA'),
                   password=os.environ.get('ISC_PASSWORD', 'masterkey'))


def setup(database, rows):
    con = open_database(database)
    cur = con.cursor()
    cur.execute("select count(*) from rdb$relations where rdb$relation_name = 'LOST_UPDATE'")
    if cur.fetchone()[0]:
        con.commit()
        con.execute_immediate('drop table lost_update')
        con.commit()
    con.execute_immediate('create table lost_update (id integer not null primary key, n integer not null)')
    con.commit()
    cur = con.cursor()
    for i in range(1, rows + 1):
        cur.execute('insert into lost_update (id, n) values (?, 0)', [i])
    con.commit()
    version = con.info.engine_version, con.info.server_version
    con.close()
    return version


def client(database, args, start_at):
    configure()
    con = open_database(database)
    manager = con.transaction_manager(tpb(ISOLATIONS[args.isolation]))
    manager.begin()
    cur = manager.cursor()
    update = cur.prepare('update lost_update set n = n + ? where id = ? returning n')
    manager.commit()
    committed = [0] * (args.rows + 1)
    values = []                     # (row, n the update returned), of the committed updates
    silent = [0] * (args.rows + 1)  # committed, but the update said it changed no row
    conflicts = 0
    not_one = {}                    # affected rows other than 1: how often
    while time.time() < start_at:
        time.sleep(0.001)
    end = start_at + args.seconds
    k = 0
    while time.time() < end:
        k += 1
        row = random.randint(1, args.rows)
        manager.begin()
        try:
            cur.execute(update, [1, row])
            returned = cur.fetchone()
        except DatabaseError:
            conflicts += 1
            manager.rollback()
            continue
        # 'returning' gives the new n, or no value when the update changed no row
        affected = 1 if returned and returned[0] is not None else 0
        if affected != 1:
            not_one[affected] = not_one.get(affected, 0) + 1
        if args.mode == 'prepare':
            manager._tra.prepare(b'lost_update %d %d' % (os.getpid(), k))
        if args.hold:
            time.sleep(args.hold / 1000)
        manager.commit()
        if affected == 1:
            committed[row] += 1
            values.append((row, returned[0] if returned else None))
        else:
            silent[row] += 1
    con.close()
    return committed, conflicts, not_one, silent, values


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('database')
    parser.add_argument('--mode', choices=['commit', 'prepare'], default='prepare')
    parser.add_argument('--isolation', choices=list(ISOLATIONS), default='rc')
    parser.add_argument('--clients', type=int, default=4)
    parser.add_argument('--rows', type=int, default=10)
    parser.add_argument('--seconds', type=float, default=10)
    parser.add_argument('--hold', type=float, default=0, metavar='MS')
    args = parser.parse_args()
    configure()
    engine, server = setup(args.database, args.rows)

    start_at = time.time() + 2
    with multiprocessing.get_context('spawn').Pool(args.clients) as pool:
        results = pool.starmap(client, [(args.database, args, start_at)] * args.clients)

    expected = [sum(r[0][i] for r in results) for i in range(args.rows + 1)]
    silent = [sum(r[3][i] for r in results) for i in range(args.rows + 1)]
    not_one = {}
    for r in results:
        for k, v in r[2].items():
            not_one[k] = not_one.get(k, 0) + v
    con = open_database(args.database)
    cur = con.cursor()
    cur.execute('select id, n from lost_update order by id')
    actual = dict(cur.fetchall())
    cur.execute('select count(*) from rdb$transactions where rdb$transaction_state = 1')
    limbo = cur.fetchone()[0]
    con.commit()
    con.close()
    # Two committed updates of one row that returned the same new value: one of them is lost
    seen = {}
    for r in results:
        for row, n in r[4]:
            seen.setdefault(row, []).append(n)
    twice = {row: sorted({n for n in ns if ns.count(n) > 1}) for row, ns in seen.items()}
    twice = {row: ns for row, ns in twice.items() if ns}
    if twice:
        print('  committed updates that returned the same new value as another committed update of the row: '
              + '; '.join('row %d: n = %s' % (row, ', '.join(map(str, ns[:5])) + (' ...' if len(ns) > 5 else ''))
                          for row, ns in sorted(twice.items())), flush=True)
    # Counted as done are only the updates that said they changed one row
    wrong = {i: (actual[i], expected[i]) for i in range(1, args.rows + 1) if actual[i] != expected[i]}
    print('Firebird %s (%s), mode %s, isolation %s, %d clients, %d rows, hold %g ms: '
          '%d updates committed, %d conflicts, %d in limbo; '
          'updates without error that changed other than 1 row: %s; %s' % (
              engine, server, args.mode, args.isolation, args.clients, args.rows, args.hold,
              sum(expected) + sum(silent), sum(r[1] for r in results), limbo,
              ', '.join('%d of them %s rows' % (v, k) for k, v in sorted(not_one.items())) or 'none',
              'rows differ from the updates that changed 1 row: '
              + ', '.join('row %d holds %d, expected %d' % (i, a, e) for i, (a, e) in wrong.items())
              if wrong else 'every row holds the number of updates that changed 1 row'), flush=True)
    sys.exit(1 if wrong or not_one or twice else 0)


if __name__ == '__main__':
    main()
