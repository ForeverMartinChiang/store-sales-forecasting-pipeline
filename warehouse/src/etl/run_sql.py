"""Execute SQL, preserving result tables, timings and optional EXPLAIN evidence."""
import argparse
import csv
import json
from pathlib import Path
import time
from src.etl.common import adapted_sql, connect, connection_args, statements

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('sql_file', type=Path)
    connection_args(ap)
    ap.add_argument('--csv-dir', type=Path)
    ap.add_argument('--explain', action='store_true')
    a = ap.parse_args()
    conn = connect(a); cur = conn.cursor()
    records, failed, n = [], 0, 0
    if a.csv_dir: a.csv_dir.mkdir(parents=True, exist_ok=True)
    for statement in statements(adapted_sql(a.sql_file, a.database)):
        if statement.upper().startswith('USE '): continue
        plan = None
        if a.explain and statement.upper().startswith(('SELECT ', 'WITH ')):
            cur.execute('EXPLAIN ' + statement)
            plan = [dict(zip([c[0] for c in cur.description], row)) for row in cur.fetchall()]
        start = time.perf_counter(); cur.execute(statement)
        if cur.description:
            n += 1; columns = [c[0] for c in cur.description]; rows = cur.fetchall()
            elapsed = time.perf_counter() - start
            failed += sum(v == 'FAIL' for row in rows for v in row)
            print(f'Result {n}: {len(rows)} rows, {elapsed:.3f}s')
            if len(rows) < 60:
                print(' | '.join(columns))
                for row in rows: print(' | '.join('NULL' if v is None else str(v) for v in row))
            if a.csv_dir:
                with (a.csv_dir / f'result_{n}.csv').open('w', newline='', encoding='utf-8-sig') as f:
                    writer = csv.writer(f); writer.writerow(columns); writer.writerows(rows)
            records.append({'result': n, 'rows': len(rows), 'seconds': elapsed, 'explain': plan})
        else: conn.commit()
    conn.close()
    if a.csv_dir:
        (a.csv_dir / 'query_performance.json').write_text(json.dumps(records, default=str, indent=2) + '\n')
    print(f'FAIL count: {failed}')
    raise SystemExit(1 if failed else 0)

if __name__ == '__main__': main()
