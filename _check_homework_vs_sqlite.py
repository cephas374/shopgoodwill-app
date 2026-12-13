"""One-shot: list HOMEWORK vs shopgoodwill.sqlite gaps."""
from __future__ import annotations

import csv
import sqlite3
from pathlib import Path

import pyodbc

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

# Missing from local (from latest export)
csv_path = DATA / "homework_wins_prior.csv"
rows = list(csv.DictReader(csv_path.open(encoding="utf-8")))
print(f"Missing from local order_items: {len(rows)}")
print(f"{'ItemID':>12}  {'Bid':>8}  {'When':20}  Title")
print("-" * 90)
for r in rows:
    bid = float(r.get("BidAmount") or 0)
    when = (r.get("_event_dt") or "")[:19]
    title = (r.get("Title") or "")[:50]
    print(f"{r['ItemID']:>12}  ${bid:>7.2f}  {when:20}  {title}")

conn = sqlite3.connect(str(DATA / "shopgoodwill.sqlite"))
local = {
    int(r[0])
    for r in conn.execute(
        "SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL"
    )
}
print()
print("local unique order item_ids", len(local))

drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
cs = (
    f"DRIVER={{{drivers[-1]}}};SERVER=localhost\\HOMEWORK;DATABASE=HOMEWORK;"
    "Trusted_Connection=yes;TrustServerCertificate=yes;"
)
h = pyodbc.connect(cs, timeout=30)
cur = h.cursor()
cur.execute(
    """
    SELECT DISTINCT ItemID FROM dbo.SGW_BidHistorySummary
    WHERE IsLoggedInBuyer=1 AND QuantityWon>0
    """
)
hw = {int(r[0]) for r in cur.fetchall()}
h.close()

only_local = sorted(local - hw)
only_hw = sorted(hw - local)
both = local & hw
print("HOMEWORK wins:", len(hw))
print("In both:", len(both))
print("Only HOMEWORK (not local):", len(only_hw))
print("Only local (not HOMEWORK wins):", len(only_local))

if hw:
    placeholders = ",".join("?" * len(hw))
    rows2 = conn.execute(
        f"""
        SELECT oi.item_id, oi.title, oi.price, oi.order_date, oi.order_id
        FROM order_items oi
        WHERE oi.item_id IS NOT NULL
          AND oi.item_id NOT IN ({placeholders})
        ORDER BY oi.order_date DESC
        LIMIT 15
        """,
        sorted(hw),
    ).fetchall()
else:
    rows2 = []
print()
print("Sample of local order items NOT in HOMEWORK wins (newest 15):")
for r in rows2:
    print(
        f"  {r[0]}  order={r[4]}  {str(r[3] or '')[:19]}  "
        f"${r[2] or 0}  {(r[1] or '')[:45]}"
    )
conn.close()
