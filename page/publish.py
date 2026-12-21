"""Add the results of a run to the page: `python publish.py <results> <page> <name> <commit> <url of the run>`.

<results> is a directory with one JSON file of benchmark.py for each Firebird
version, <page> a checkout of the branch gh-pages. A run of the same name is
replaced. index.json lists all runs, the newest first.
"""
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def main(results, page, name, commit, url):
    if not re.fullmatch(r'[\w.+-]+', name):
        raise SystemExit('cannot make a file name of ' + repr(name))
    servers = [json.loads(p.read_text(encoding='utf-8')) for p in Path(results).glob('**/*.json')]
    if not servers:
        raise SystemExit('no results in ' + results)
    servers.sort(key=lambda s: [int(n) for n in re.findall(r'\d+', s['firebird'])])
    entry = {'name': name, 'date': datetime.now(timezone.utc).strftime('%Y-%m-%d'), 'commit': commit, 'run': url}

    page = Path(page)
    data = page / 'data'
    data.mkdir(parents=True, exist_ok=True)
    (data / (name + '.json')).write_text(json.dumps(dict(entry, servers=servers), indent=1), encoding='utf-8')
    index = data / 'index.json'
    runs = json.loads(index.read_text(encoding='utf-8')) if index.exists() else []
    runs = [entry] + [r for r in runs if r['name'] != name]
    index.write_text(json.dumps(runs, indent=1), encoding='utf-8')
    shutil.copy(Path(__file__).parent / 'index.html', page / 'index.html')
    (page / '.nojekyll').touch()


if __name__ == '__main__':
    main(*sys.argv[1:])
