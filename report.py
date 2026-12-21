"""Turn benchmark results into Markdown tables: `python report.py results/python.json results/java.json`."""
import json
import sys

SCENARIOS = {
    'one_db': 'One database, ordinary commit',
    'one_db_tpc': 'One database, two-phase commit',
    'two_db': 'Two databases, two ordinary commits (**not atomic**)',
    'two_db_tpc': 'Two databases, two-phase commit',
    'two_db_tpc_log': 'Two databases, two-phase commit and decision log',
    'two_db_tpc_log_parallel': '... prepare and commit in parallel',
    'two_db_tpc_log_batch': '... old decisions deleted in batches',
    'two_db_tpc_log_both': '... both',
}
PARTS = ('work', 'prepare', 'log', 'commit')


def main(files):
    results = []
    for name in files:
        with open(name, encoding='utf-8') as f:
            results.append(json.load(f))
    scenarios = {key: title for key, title in SCENARIOS.items() if all(key in r['scenarios'] for r in results)}
    print('Firebird %s; %s. %d rounds of %g seconds for each line.\n' % (
        results[0]['server'],
        ', '.join('%s %s on %s' % (r['driver'], r['version'], r['runtime']) for r in results),
        results[0]['rounds'], results[0]['seconds']))

    print('| Transfers per second (median ms, 95th percentile) |' + ''.join(' %s |' % r['driver'] for r in results))
    print('|---|' + '---:|' * len(results))
    for key, title in scenarios.items():
        cells = [r['scenarios'][key] for r in results]
        print('| %s |' % title + ''.join(
            ' **%.0f** (%.2f, %.2f) |' % (c['per_second'], c['median_ms'], c['p95_ms']) for c in cells))

    print('\nWhere the time goes, mean milliseconds:\n')
    print('| | Driver | %s |' % ' | '.join(PARTS))
    print('|---|---|' + '---:|' * len(PARTS))
    for key, title in scenarios.items():
        for r in results:
            parts = r['scenarios'][key]['parts_ms']
            print('| %s | %s | %s |' % (
                title, r['driver'], ' | '.join('%.2f' % parts[p] if p in parts else '' for p in PARTS)))


if __name__ == '__main__':
    main(sys.argv[1:])
