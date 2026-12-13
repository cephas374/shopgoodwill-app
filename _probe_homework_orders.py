"""Probe SQL Server archive SQL Server for order history older than local SQLite."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# --- local SQLite ---
db = ROOT / "data" / "shopgoodwill.sqlite"
conn = sqlite3.connect(str(db))
conn.row_factory = sqlite3.Row
print("=== LOCAL SQLITE ===")
print("orders", conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0])
mx = conn.execute("SELECT MAX(order_id) FROM purchase_orders").fetchone()[0]
mn = conn.execute("SELECT MIN(order_id) FROM purchase_orders").fetchone()[0]
print("order_id range", mn, "->", mx)
dates = conn.execute(
    "SELECT MIN(order_date) mind, MAX(order_date) maxd FROM purchase_orders"
).fetchone()
print("order_date range", dates["mind"], "->", dates["maxd"])
print("latest local:")
for r in conn.execute(
    """
    SELECT order_id, status, order_date, total_paid, seller_names, source
    FROM purchase_orders
    ORDER BY COALESCE(order_date, '') DESC, order_id DESC
    LIMIT 8
    """
):
    print(" ", dict(r))
local_ids = {
    int(r[0])
    for r in conn.execute("SELECT order_id FROM purchase_orders").fetchall()
}
print("local id count", len(local_ids))
conn.close()

# --- SQL Server archive SQL Server ---
try:
    import pyodbc
except ImportError:
    print("pyodbc missing, installing...")
    import subprocess

    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "-q", "pyodbc"]
    )
    import pyodbc

drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
print("ODBC drivers", drivers)
driver = drivers[-1] if drivers else "ODBC Driver 17 for SQL Server"
import sys as _sys
_sys.path.insert(0, str(ROOT))
from config import sqlserver_conn_str

cs = sqlserver_conn_str(driver)
if not cs:
    raise SystemExit(
        'Optional SQL Server archive not configured. Set SHOPGOODWILL_SQLSERVER_SERVER '
        '(and SHOPGOODWILL_SQLSERVER_DATABASE) in .env, e.g. via python configure.py.'
    )
print("Connecting", cs)
h = pyodbc.connect(cs, timeout=15)
cur = h.cursor()

print("\n=== SQL Server archive TABLES ===")
cur.execute(
    """
    SELECT TABLE_SCHEMA, TABLE_NAME
    FROM INFORMATION_SCHEMA.TABLES
    WHERE TABLE_TYPE='BASE TABLE'
    ORDER BY TABLE_NAME
    """
)
for row in cur.fetchall():
    print(" ", row[0], row[1])

# Columns for each interesting table
for table in (
    "SGW_Items",
    "SGW_Items_Archive",
    "SGW_BidHistoryComplete",
    "SGW_BidHistorySummary",
    "SGW_BidHistoryData",
):
    print(f"\n=== COLUMNS {table} ===")
    try:
        cur.execute(
            f"""
            SELECT COLUMN_NAME, DATA_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME = ?
            ORDER BY ORDINAL_POSITION
            """,
            table,
        )
        cols = cur.fetchall()
        for c in cols:
            print(f"  {c[0]} ({c[1]})")
        # sample row
        cur.execute(f"SELECT TOP 1 * FROM dbo.[{table}]")
        row = cur.fetchone()
        if row:
            names = [d[0] for d in cur.description]
            sample = {n: row[i] for i, n in enumerate(names)}
            # truncate long values
            for k, v in list(sample.items()):
                s = str(v)
                if len(s) > 80:
                    sample[k] = s[:80] + "..."
            print(" sample:", json.dumps(sample, default=str)[:1200])
    except Exception as e:
        print("  ERR", e)

h.close()
