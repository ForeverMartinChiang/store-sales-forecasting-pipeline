"""Create the final warehouse. Rebuilding requires an explicit flag and a verified dump."""
import argparse
import gzip
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.etl.common import ROOT, adapted_sql, connect, connection_args, statements

ap = argparse.ArgumentParser(description=__doc__)
connection_args(ap)
ap.add_argument('--rebuild', action='store_true')
ap.add_argument('--backup', type=Path, help='Existing pre-rebuild .sql.gz backup')
a = ap.parse_args()
conn = connect(a, database=False)
cur = conn.cursor()
cur.execute('SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=%s', (a.database,))
existing = cur.fetchone()[0]
if existing:
    if not a.rebuild or not a.backup:
        raise SystemExit('Database is not empty. Supply --rebuild and --backup pointing to a verified dump.')
    with gzip.open(a.backup, 'rb') as f:
        dump = f.read()
    if b'CREATE TABLE' not in dump or b'Dump completed' not in dump:
        raise SystemExit('Backup is incomplete; refusing to rebuild')
    if a.database != 'store_sales_dw' and not a.database.startswith('pal_t2_verify'):
        raise SystemExit('Rebuild is limited to the project warehouse or verification schemas')
    cur.execute(f'DROP DATABASE `{a.database}`')
for sql in statements(adapted_sql(ROOT / 'sql/01_ddl.sql', a.database)):
    cur.execute(sql)
    if cur.description:
        cur.fetchall()
conn.commit()
cur.execute('SELECT VERSION()')
print(json.dumps({'database': a.database, 'mysql_version': cur.fetchone()[0], 'ddl_applied': True}))
conn.close()
