"""The whole benchmark, for all drivers: `python benchmark.py results/5.json [--quick]`.

    transfers   eight ways to make a transfer, one client
    clients     several clients at the same time
    contention  several clients that compete for the same accounts
    size        larger transactions
    delay       a slower network between the client and the servers
    recovery    many transactions left in limbo

Needs the servers of compose.yaml, java/target/demo.jar, and a client library for
firebird-driver (see python/native.py); --drivers chooses which to measure. It creates databases
of its own next to bank_a and bank_b, with "_bench" in their names, and drops
them at the end.
"""
import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'python'))

import firebirdsql                                      # noqa: E402
from banks import DATABASES, PASSWORD, USER             # noqa: E402

DRIVERS = {
    'pyfirebirdsql': [sys.executable, str(ROOT / 'python' / 'bench.py')],
    'firebird-driver': [sys.executable, str(ROOT / 'python' / 'bench.py')],
    'Jaybird': ['java', '-cp', str(ROOT / 'java' / 'target' / 'demo.jar'), 'demo.Bench'],
}
CLIENT_SCENARIOS = 'two_db,two_db_tpc_log,two_db_tpc_log_both'
SHARED_ACCOUNTS = 10
SIZE_SCENARIOS = CLIENT_SCENARIOS
DELAY_SCENARIOS = 'two_db,two_db_tpc_log,two_db_tpc_log_parallel,two_db_tpc_log_both'
PROXY_PORTS = {'bank_a': 13061, 'bank_b': 13062}

FULL = {'transfers': (3, 3), 'variants': (2, 2), 'clients': (1, 2, 4, 8), 'contention': (1, 2, 4, 8),
        'size': (1, 10, 50), 'delay': (0, 2, 5, 10), 'recovery': (10, 50, 100, 200, 400)}
QUICK = {'transfers': (0.3, 1), 'variants': (0.3, 1), 'clients': (1, 2), 'contention': (1, 2), 'size': (1, 10),
         'delay': (0, 5), 'recovery': (5, 10)}


def bench_databases():
    """{bank: (host, port, path)}"""
    result = {}
    for bank, address in DATABASES.items():
        host, port, path = address.split(':', 2)
        stem, dot, extension = path.rpartition('.')
        result[bank] = (host, int(port), (stem + '_bench.' + extension) if dot else path + '_bench')
    return result


def drop(databases):
    for host, port, path in databases.values():
        try:
            con = firebirdsql.connect(host=host, port=port, database=path, user=USER, password=PASSWORD)
        except firebirdsql.Error:
            continue                                    # there is none
        con.drop_database()


def environment(addresses):
    return dict(os.environ, **{bank.upper(): '%s:%d:%s' % address for bank, address in addresses.items()})


def recreate(databases):
    """New databases: what recovery leaves in RDB$TRANSACTIONS would slow down the next one."""
    drop(databases)
    for host, port, path in databases.values():
        firebirdsql.create_database(host=host, port=port, database=path, user=USER, password=PASSWORD).close()
    subprocess.run([sys.executable, str(ROOT / 'python' / 'init.py'), '1000'], check=True,
                   env=environment(databases), stdout=subprocess.DEVNULL)


def bench(driver, addresses, *args):
    with tempfile.TemporaryDirectory() as directory:
        output = os.path.join(directory, 'result.json')
        subprocess.run(DRIVERS[driver] + [str(a) for a in args] + ['--json', output], check=True,
                       env=dict(environment(addresses), **({} if driver == 'Jaybird' else {'DRIVER': driver})))
        with open(output, encoding='utf-8') as f:
            return json.load(f)


@contextlib.contextmanager
def slow_network(databases, round_trip):
    """The addresses of the same databases behind delay_proxy.py"""
    routes = ['%d=%s:%d' % (PROXY_PORTS[bank], host, port) for bank, (host, port, _) in databases.items()]
    with subprocess.Popen([sys.executable, str(ROOT / 'python' / 'delay_proxy.py'), str(round_trip)] + routes,
                          stdout=subprocess.PIPE, text=True) as proxy:
        try:
            if proxy.stdout.readline().strip() != 'ready':
                raise SystemExit('the proxy did not start')
            yield {bank: ('127.0.0.1', PROXY_PORTS[bank], path) for bank, (_, _, path) in databases.items()}
        finally:
            proxy.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('output')
    parser.add_argument('--quick', action='store_true', help='only to see whether it works')
    parser.add_argument('--drivers', default=','.join(DRIVERS), help='separated by commas')
    args = parser.parse_args()
    chosen = args.drivers.split(',')
    if set(chosen) - set(DRIVERS):
        parser.error('the drivers are ' + ', '.join(DRIVERS))
    plan = QUICK if args.quick else FULL
    timing = {name: ('--seconds', plan[name][0], '--rounds', plan[name][1]) for name in ('transfers', 'variants')}
    databases = bench_databases()
    drivers = []
    try:
        for driver in chosen:
            print('== %s: transfers' % driver, flush=True)
            recreate(databases)
            result = bench(driver, databases, *timing['transfers'])
            entry = {key: result[key] for key in ('driver', 'version', 'runtime', 'server')}
            entry['transfers'] = result['scenarios']
            entry['clients'], entry['contention'], entry['size'], entry['delay'], entry['recovery'] = [], [], [], [], []
            for clients in plan['clients']:
                print('== %s: %d clients' % (driver, clients), flush=True)
                result = bench(driver, databases, '--scenarios', CLIENT_SCENARIOS, '--clients', clients,
                               *timing['variants'])
                entry['clients'].append({'clients': clients, 'scenarios': result['scenarios']})
            for clients in plan['contention']:
                print('== %s: %d clients on %d accounts' % (driver, clients, SHARED_ACCOUNTS), flush=True)
                result = bench(driver, databases, '--scenarios', CLIENT_SCENARIOS, '--clients', clients,
                               '--shared', SHARED_ACCOUNTS, *timing['variants'])
                entry['contention'].append({'clients': clients, 'accounts': SHARED_ACCOUNTS,
                                            'scenarios': result['scenarios']})
            for rows in plan['size']:
                print('== %s: %d accounts in each database' % (driver, rows), flush=True)
                result = bench(driver, databases, '--scenarios', SIZE_SCENARIOS, '--rows', rows, *timing['variants'])
                entry['size'].append({'rows': rows, 'scenarios': result['scenarios']})
            for round_trip in plan['delay']:
                print('== %s: round trip %g ms longer' % (driver, round_trip), flush=True)
                with slow_network(databases, round_trip) as addresses:
                    result = bench(driver, addresses, '--scenarios', DELAY_SCENARIOS, *timing['variants'])
                entry['delay'].append({'round_trip_ms': round_trip, 'scenarios': result['scenarios']})
            for count in plan['recovery']:
                recreate(databases)
                result = bench(driver, databases, '--recovery', count)
                entry['recovery'].append({'transfers': count, 'seconds': result['recovery_seconds']})
            drivers.append(entry)
    finally:
        drop(databases)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, 'w', encoding='utf-8') as f:
        json.dump({'firebird': drivers[0]['server'], 'cpus': os.cpu_count(), 'quick': args.quick,
                   'transfers': dict(zip(('seconds', 'rounds'), plan['transfers'])),
                   'variants': dict(zip(('seconds', 'rounds'), plan['variants'])),
                   'drivers': drivers}, f, indent=1)


if __name__ == '__main__':
    main()
