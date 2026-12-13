"""Find SGW win/order-like rows in SQL Server archive before local SQLite cutoff."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pyodbc

ROOT = Path(__file__).resolve().parent
db = ROOT / "data" / "shopgoodwill.sqlite"
conn = sqlite3.connect(str(db))
conn.row_factory = sqlite3.Row
local_min_id = conn.execute("SELECT MIN(order_id) FROM purchase_orders").fetchone()[0]
local_max_id = conn.execute("SELECT MAX(order_id) FROM purchase_orders").fetchone()[0]
local_min_date = conn.execute("SELECT MIN(order_date) FROM purchase_orders").fetchone()[0]
local_max_date = conn.execute("SELECT MAX(order_date) FROM purchase_orders").fetchone()[0]
local_ids = {int(r[0]) for r in conn.execute("SELECT order_id FROM purchase_orders")}
local_item_ids = {
    int(r[0])
    for r in conn.execute(
        "SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL"
    )
}
print("local orders", len(local_ids), "items", len(local_item_ids))
print("order_id", local_min_id, "->", local_max_id)
print("order_date", local_min_date, "->", local_max_date)
conn.close()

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
h = pyodbc.connect(cs, timeout=30)
cur = h.cursor()

# Any column named like order
print("\n=== columns matching order/won/purchase ===")
cur.execute(
    """
    SELECT t.name, c.name, ty.name
    FROM sys.tables t
    JOIN sys.columns c ON c.object_id=t.object_id
    JOIN sys.types ty ON ty.user_type_id=c.user_type_id
    WHERE c.name LIKE '%order%' OR c.name LIKE '%Order%'
       OR c.name LIKE '%won%' OR c.name LIKE '%Won%'
       OR c.name LIKE '%purchase%' OR c.name LIKE '%invoice%'
    ORDER BY t.name, c.name
    """
)
for r in cur.fetchall():
    print(f"  {r[0]}.{r[1]} ({r[2]})")

print("\n=== ItemType distinct (SGW_Items) ===")
cur.execute(
    "SELECT ItemType, COUNT(*) n FROM dbo.SGW_Items GROUP BY ItemType ORDER BY n DESC"
)
for r in cur.fetchall():
    print(" ", r)

print("\n=== ItemType distinct (Archive) ===")
cur.execute(
    "SELECT TOP 30 ItemType, COUNT(*) n FROM dbo.SGW_Items_Archive GROUP BY ItemType ORDER BY n DESC"
)
for r in cur.fetchall():
    print(" ", r)

print("\n=== BidHistoryComplete: IsBuyerHighBidder / IsLoggedInBuyer ===")
cur.execute(
    """
    SELECT IsBuyerHighBidder, IsLoggedInBuyer, COUNT(*) n
    FROM dbo.SGW_BidHistoryComplete
    GROUP BY IsBuyerHighBidder, IsLoggedInBuyer
    """
)
for r in cur.fetchall():
    print(" ", r)

print("\n=== BidHistorySummary: IsLoggedInBuyer / QuantityWon ===")
cur.execute(
    """
    SELECT IsLoggedInBuyer, SUM(CASE WHEN QuantityWon>0 THEN 1 ELSE 0 END) won_rows,
           COUNT(*) n, SUM(QuantityWon) qty_won
    FROM dbo.SGW_BidHistorySummary
    GROUP BY IsLoggedInBuyer
    """
)
for r in cur.fetchall():
    print(" ", r)

print("\n=== Sample wins IsLoggedInBuyer=1 QuantityWon>0 ===")
cur.execute(
    """
    SELECT TOP 15 s.ItemID, s.BidNumber, s.BidTime_EST, s.BidAmount, s.bidderName,
           s.QuantityWon, s.BuyNow, i.Title, i.CurrentPrice, i.EndTime_EST, i.ItemType
    FROM dbo.SGW_BidHistorySummary s
    LEFT JOIN dbo.SGW_Items i ON i.ItemID = s.ItemID
    WHERE s.IsLoggedInBuyer = 1 AND s.QuantityWon > 0
    ORDER BY s.BidTime_EST DESC
    """
)
cols = [d[0] for d in cur.description]
for row in cur.fetchall():
    print(" ", {cols[i]: row[i] for i in range(len(cols))})

print("\n=== Count logged-in buyer high bids ===")
cur.execute(
    """
    SELECT COUNT(*) FROM dbo.SGW_BidHistoryComplete
    WHERE IsLoggedInBuyer=1 OR IsBuyerHighBidder=1
    """
)
print(" complete", cur.fetchone()[0])
cur.execute(
    """
    SELECT COUNT(DISTINCT ItemID) FROM dbo.SGW_BidHistorySummary
    WHERE IsLoggedInBuyer=1
    """
)
print(" summary distinct items logged in", cur.fetchone()[0])
cur.execute(
    """
    SELECT COUNT(DISTINCT ItemID) FROM dbo.SGW_BidHistorySummary
    WHERE IsLoggedInBuyer=1 AND QuantityWon > 0
    """
)
print(" summary distinct items won", cur.fetchone()[0])

# OurMaxPrice > 0 items (user tracked)
print("\n=== Items with OurMaxPrice > 0 ===")
cur.execute(
    """
    SELECT COUNT(*) FROM dbo.SGW_Items WHERE OurMaxPrice > 0
    """
)
print(" items", cur.fetchone()[0])
cur.execute(
    """
    SELECT COUNT(*) FROM dbo.SGW_Items_Archive WHERE OurMaxPrice > 0
    """
)
print(" archive", cur.fetchone()[0])

# ItemType containing WON / ORDER / BOUGHT
print("\n=== ItemType like %WON% / %ORDER% / %BUY% ===")
for tbl in ("SGW_Items", "SGW_Items_Archive"):
    cur.execute(
        f"""
        SELECT ItemType, COUNT(*) n FROM dbo.[{tbl}]
        WHERE ItemType LIKE '%WON%' OR ItemType LIKE '%ORDER%'
           OR ItemType LIKE '%BUY%' OR ItemType LIKE '%PAID%'
           OR ItemType LIKE '%SHIP%' OR ItemType LIKE '%WIN%'
        GROUP BY ItemType ORDER BY n DESC
        """
    )
    print(tbl)
    for r in cur.fetchall():
        print(" ", r)

# Cross-check local order item_ids present in SQL Server archive
if local_item_ids:
    sample = list(local_item_ids)[:50]
    # table valued - use IN list
    ids = ",".join(str(i) for i in sample)
    cur.execute(
        f"SELECT COUNT(*) FROM dbo.SGW_Items WHERE ItemID IN ({ids})"
    )
    print("\nlocal sample items in SGW_Items", cur.fetchone()[0], "of", len(sample))
    cur.execute(
        f"SELECT COUNT(*) FROM dbo.SGW_Items_Archive WHERE ItemID IN ({ids})"
    )
    print("local sample items in Archive", cur.fetchone()[0], "of", len(sample))

# Authenticated buyer login in BidHistoryData
print("\n=== BidHistoryData AuthenticatedBuyerLogin distinct ===")
cur.execute(
    """
    SELECT TOP 20 AuthenticatedBuyerLogin, COUNT(*) n
    FROM dbo.SGW_BidHistoryData
    GROUP BY AuthenticatedBuyerLogin
    ORDER BY n DESC
    """
)
for r in cur.fetchall():
    print(" ", r)

h.close()
