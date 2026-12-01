"""Basic post-install verification; run: python scripts/verify_install.py"""
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / 'instance' / 'energopochta.sqlite3'
REQUIRED = ['branches', 'readings', 'tariffs', 'works', 'users', 'dictionaries', 'custom_fields', 'equipment']

if not DB.exists():
    raise SystemExit('Database not found. Start the application once to initialize it.')
with sqlite3.connect(DB) as con:
    existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = sorted(set(REQUIRED) - existing)
    if missing:
        raise SystemExit(f'Missing tables: {missing}')
    counts = {table: con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in REQUIRED}
print('Database schema: OK')
for table, count in counts.items():
    print(f'{table}: {count}')
