"""
Gather SGW wins from SQL Server archive SQL Server that are prior to (older than)
the earliest purchase order currently in local SQLite — plus any wins
not already present as order line items.
"""
from __future__ import annotations

import csv
import json
import sqlite3
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pyodbc

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "data"
OUT_DIR.mkdir(exist_ok=True)

sqlite_path = OUT_DIR / "shopgoodwill.sqlite"
conn = sqlite3.connect(str(sqlite_path))
conn.row_factory = sqlite3.Row

local_min_date = conn.execute(
    "SELECT MIN(order_date) FROM purchase_orders"
).fetchone()[0]
local_max_date = conn.execute(
    "SELECT MAX(order_date) FROM purchase_orders"
).fetchone()[0]
local_min_id = conn.execute("SELECT MIN(order_id) FROM purchase_orders").fetchone()[0]
local_max_id = conn.execute("SELECT MAX(order_id) FROM purchase_orders").fetchone()[0]
local_item_ids = {
    int(r[0])
    for r in conn.execute(
        "SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL"
    )
}
local_order_ids = {
    int(r[0]) for r in conn.execute("SELECT order_id FROM purchase_orders")
}
print("Local SQLite")
print(f"  orders: {len(local_order_ids)}  item lines: {len(local_item_ids)}")
print(f"  order_id: {local_min_id} .. {local_max_id}")
print(f"  order_date: {local_min_date} .. {local_max_date}")
conn.close()

# Cutoff: prior to the *last* (most recent) local order date means older than max
# User phrasing "prior to the last order that we have" = before most recent order.
# Practically we want history we don't already have:
#   - wins dated before local_min_date (extend history), OR
#   - wins not in local_item_ids
# We'll export BOTH sets clearly.

drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
driver = drivers[-1]
import sys as _sys
_sys.path.insert(0, str(ROOT))
from config import sqlserver_conn_str

cs = sqlserver_conn_str(driver)
if not cs:
    raise SystemExit(
        'Optional SQL Server archive not configured. Set SHOPGOODWILL_SQLSERVER_SERVER '
        '(and SHOPGOODWILL_SQLSERVER_DATABASE) in .env, e.g. via python configure.py.'
    )
h = pyodbc.connect(cs, timeout=60)
cur = h.cursor()

# Deduped wins: one row per ItemID (latest logged-in win)
sql = """
WITH wins AS (
    SELECT
        s.ItemID,
        s.BidNumber,
        s.BidTime_original,
        s.BidTime_EST,
        s.BidAmount,
        s.bidderName,
        s.QuantityWon,
        s.BuyNow,
        s.IsLoggedInBuyer,
        ROW_NUMBER() OVER (
            PARTITION BY s.ItemID
            ORDER BY s.BidTime_EST DESC, s.BidNumber DESC
        ) AS rn
    FROM dbo.SGW_BidHistorySummary s
    WHERE s.IsLoggedInBuyer = 1
      AND s.QuantityWon > 0
)
SELECT
    w.ItemID,
    w.BidNumber,
    w.BidTime_original,
    w.BidTime_EST,
    w.BidAmount,
    w.bidderName,
    w.QuantityWon,
    w.BuyNow,
    COALESCE(i.Title, a.Title) AS Title,
    COALESCE(i.CurrentPrice, a.CurrentPrice) AS CurrentPrice,
    COALESCE(i.HandlingPrice, a.HandlingPrice) AS HandlingPrice,
    COALESCE(i.ShippingPrice, a.ShippingPrice) AS ShippingPrice,
    COALESCE(i.CalculatedShippingPrice, a.CalculatedShippingPrice) AS CalculatedShippingPrice,
    COALESCE(i.pickupOnly, a.pickupOnly) AS pickupOnly,
    COALESCE(i.ItemType, a.ItemType) AS ItemType,
    COALESCE(i.EndTime_EST, a.endTime_EST) AS EndTime_EST,
    COALESCE(i.EndTime_original, a.endTime_original) AS EndTime_original,
    COALESCE(i.StartTime_EST, a.startTime_EST) AS StartTime_EST,
    COALESCE(i.SellerInfoID, a.SellerInfoID) AS SellerInfoID,
    COALESCE(i.SellerLandingPageName, a.SellerLandingPageName) AS SellerLandingPageName,
    COALESCE(i.SellerShipperName, a.SellerShipperName) AS SellerShipperName,
    si.SellerCompanyName AS SellerCompanyName
FROM wins w
LEFT JOIN dbo.SGW_Items i ON i.ItemID = w.ItemID
LEFT JOIN dbo.SGW_Items_Archive a ON a.ItemID = w.ItemID
LEFT JOIN dbo.SGW_SellerInfo si ON si.SellerInfoID = COALESCE(i.SellerInfoID, a.SellerInfoID)
WHERE w.rn = 1
ORDER BY COALESCE(w.BidTime_EST, w.BidTime_original) DESC
"""
cur.execute(sql)
cols = [d[0] for d in cur.description]
rows = []
for row in cur.fetchall():
    d = {}
    for i, name in enumerate(cols):
        v = row[i]
        if isinstance(v, Decimal):
            v = float(v)
        elif isinstance(v, datetime):
            v = v.isoformat(sep=" ")
        d[name] = v
    rows.append(d)

h.close()
print(f"\nSQL Server archive distinct won items (logged-in QuantityWon>0): {len(rows)}")


def parse_dt(s):
    if not s:
        return None
    s = str(s).replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


cutoff_last = parse_dt(local_max_date)  # before most recent local order
cutoff_first = parse_dt(local_min_date)  # before earliest local order

prior_to_last = []  # date < local max (almost everything older than newest)
prior_to_first = []  # date < local min (true history extension)
not_in_local = []
already_in_local = []

for r in rows:
    item_id = int(r["ItemID"])
    dt = parse_dt(r.get("BidTime_EST") or r.get("BidTime_original") or r.get("EndTime_EST"))
    r["_event_dt"] = dt.isoformat(sep=" ") if dt else None
    r["_in_local_orders"] = item_id in local_item_ids

    if item_id in local_item_ids:
        already_in_local.append(r)
    else:
        not_in_local.append(r)

    if dt and cutoff_last and dt < cutoff_last:
        prior_to_last.append(r)
    if dt and cutoff_first and dt < cutoff_first:
        prior_to_first.append(r)

# Primary set: wins not already in local order_items, with event before last local order
primary = [
    r
    for r in not_in_local
    if r.get("_event_dt")
    and cutoff_last
    and parse_dt(r["_event_dt"]) < cutoff_last
]
# Also include not_in_local with unknown date
primary_unknown = [r for r in not_in_local if not r.get("_event_dt")]

print(f"Already in local order_items: {len(already_in_local)}")
print(f"Not in local: {len(not_in_local)}")
print(f"Prior to last local order date ({local_max_date}): {len(prior_to_last)}")
print(f"Prior to first local order date ({local_min_date}): {len(prior_to_first)}")
print(f"PRIMARY (not in local + before last local order): {len(primary)}")
print(f"Not in local, unknown date: {len(primary_unknown)}")

# Totals
def sum_amt(lst, key="BidAmount"):
    return round(sum(float(x.get(key) or 0) for x in lst), 2)

print(f"PRIMARY bid total: ${sum_amt(primary):,.2f}")
print(f"Prior-to-first bid total: ${sum_amt(prior_to_first):,.2f}")

# Write outputs
json_path = OUT_DIR / "homework_wins_prior.json"
csv_path = OUT_DIR / "homework_wins_prior.csv"
summary_path = OUT_DIR / "homework_wins_prior_summary.txt"

export_rows = primary + primary_unknown
# sort oldest first for import convenience
export_rows.sort(key=lambda r: r.get("_event_dt") or "")

payload = {
    "generated_at": datetime.utcnow().isoformat() + "Z",
    "source": "SQL Server archive.SGW_BidHistorySummary (IsLoggedInBuyer=1, QuantityWon>0)",
    "note": (
        "SQL Server archive has no ShopGoodwill order numbers — these are won auction items "
        "from bid history. Local SQLite holds real purchase_orders via SGW Order/ViewOrder."
    ),
    "local": {
        "order_count": len(local_order_ids),
        "item_line_count": len(local_item_ids),
        "order_id_min": local_min_id,
        "order_id_max": local_max_id,
        "order_date_min": local_min_date,
        "order_date_max": local_max_date,
    },
    "counts": {
        "homework_wins_total": len(rows),
        "already_in_local": len(already_in_local),
        "not_in_local": len(not_in_local),
        "prior_to_last_local_order": len(prior_to_last),
        "prior_to_first_local_order": len(prior_to_first),
        "export_primary": len(export_rows),
        "export_bid_total": sum_amt(export_rows),
    },
    "wins": export_rows,
}
json_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

fieldnames = [
    "ItemID",
    "Title",
    "BidAmount",
    "CurrentPrice",
    "HandlingPrice",
    "ShippingPrice",
    "CalculatedShippingPrice",
    "QuantityWon",
    "BuyNow",
    "BidTime_EST",
    "EndTime_EST",
    "SellerCompanyName",
    "SellerLandingPageName",
    "ItemType",
    "pickupOnly",
    "_event_dt",
    "_in_local_orders",
]
with csv_path.open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
    w.writeheader()
    for r in export_rows:
        w.writerow(r)

# Also full prior-to-first list for history extension focus
prior_first_path = OUT_DIR / "homework_wins_before_local_start.csv"
prior_first = sorted(
    [r for r in prior_to_first if int(r["ItemID"]) not in local_item_ids],
    key=lambda r: r.get("_event_dt") or "",
)
with prior_first_path.open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
    w.writeheader()
    for r in prior_first:
        w.writerow(r)

summary = f"""SQL Server archive → local SGW order gap report
=====================================
Local orders: {len(local_order_ids)}  (order_id {local_min_id} .. {local_max_id})
Local order dates: {local_min_date} .. {local_max_date}
Local unique item_ids in order_items: {len(local_item_ids)}

SQL Server archive won items (bid history, logged-in + QuantityWon>0): {len(rows)}
  Already present as order line items: {len(already_in_local)}
  Not in local: {len(not_in_local)}
  With date before LAST local order ({local_max_date}): {len(prior_to_last)}
  With date before FIRST local order ({local_min_date}): {len(prior_to_first)}

EXPORT (not in local + before last local order, + undated):
  Rows: {len(export_rows)}
  Bid total: ${sum_amt(export_rows):,.2f}
  Files:
    {json_path}
    {csv_path}

History extension (not in local + before first local order):
  Rows: {len(prior_first)}
  Bid total: ${sum_amt(prior_first):,.2f}
  File: {prior_first_path}

NOTE: SQL Server archive does not store ShopGoodwill order numbers.
These are auction wins from bid history, not Order/ViewOrder records.
"""
summary_path.write_text(summary, encoding="utf-8")
print("\n" + summary)

# Sample of oldest and newest in export
if export_rows:
    print("Oldest 5 in export:")
    for r in export_rows[:5]:
        print(
            f"  {r.get('ItemID')}  {r.get('_event_dt')}  ${r.get('BidAmount')}  "
            f"{(r.get('Title') or '')[:50]}"
        )
    print("Newest 5 in export:")
    for r in export_rows[-5:]:
        print(
            f"  {r.get('ItemID')}  {r.get('_event_dt')}  ${r.get('BidAmount')}  "
            f"{(r.get('Title') or '')[:50]}"
        )
