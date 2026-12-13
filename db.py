"""SQLite storage for ShopGoodwill items, purchase orders, and order line items."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import DATA_DIR, ensure_data_dir

def _db_path() -> Path:
    """SQLite file (the default database). Relative paths are relative to the app folder."""
    from config import APP_DIR

    raw = os.environ.get("SHOPGOODWILL_DB", "").strip()
    if not raw:
        return (DATA_DIR / "shopgoodwill.sqlite").resolve()
    p = Path(raw).expanduser()
    return (p if p.is_absolute() else APP_DIR / p).resolve()


DB_PATH = _db_path()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS items (
    item_id INTEGER PRIMARY KEY,
    title TEXT,
    category_id INTEGER,
    category_name TEXT,
    seller_id INTEGER,
    seller_name TEXT,
    current_price REAL,
    num_bids INTEGER,
    start_time TEXT,
    end_time TEXT,
    end_time_utc TEXT,
    end_time_est TEXT,
    shipping_cost REAL,
    handling_cost REAL,
    shipping_rule TEXT,
    total_est REAL,
    max_bid REAL,
    max_total REAL,
    image_url TEXT,
    thumbnails_json TEXT,
    images_json TEXT,
    image_count INTEGER DEFAULT 0,
    note TEXT,
    source TEXT,
    is_favorite INTEGER DEFAULT 0,
    url TEXT,
    raw_json TEXT,
    first_seen_at TEXT,
    last_seen_at TEXT,
    updated_at TEXT
);

-- Purchase order header (one ShopGoodwill order number)
CREATE TABLE IF NOT EXISTS purchase_orders (
    order_id INTEGER PRIMARY KEY,
    status TEXT,
    order_date TEXT,
    order_date_est TEXT,
    item_count INTEGER DEFAULT 0,
    subtotal REAL,
    shipping_total REAL,
    handling_total REAL,
    tax_total REAL,
    total_paid REAL,
    seller_names TEXT,
    tracking_numbers TEXT,
    source TEXT,
    raw_json TEXT,
    created_at TEXT,
    updated_at TEXT
);

-- Line items inside a purchase order
CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    item_id INTEGER,
    title TEXT,
    seller_id INTEGER,
    seller_name TEXT,
    quantity INTEGER DEFAULT 1,
    price REAL,
    shipping_cost REAL,
    handling_cost REAL,
    tax REAL,
    line_total REAL,
    tracking_number TEXT,
    shipper_name TEXT,
    shipped_date TEXT,
    order_date TEXT,
    order_date_est TEXT,
    pickup_only INTEGER DEFAULT 0,
    image_url TEXT,
    url TEXT,
    status TEXT,
    raw_json TEXT,
    created_at TEXT,
    updated_at TEXT,
    UNIQUE(order_id, item_id),
    FOREIGN KEY(order_id) REFERENCES purchase_orders(order_id)
);

CREATE TABLE IF NOT EXISTS categories (
    category_id INTEGER PRIMARY KEY,
    parent_id INTEGER,
    name TEXT,
    level_number INTEGER,
    short_name TEXT,
    open_item_count INTEGER DEFAULT 0,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_items_end ON items(end_time_utc);
CREATE INDEX IF NOT EXISTS idx_items_seller ON items(seller_name);
CREATE INDEX IF NOT EXISTS idx_items_cat ON items(category_id);
CREATE INDEX IF NOT EXISTS idx_po_status ON purchase_orders(status);
CREATE INDEX IF NOT EXISTS idx_po_date ON purchase_orders(order_date);
CREATE INDEX IF NOT EXISTS idx_oi_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_oi_item ON order_items(item_id);
"""


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    ensure_data_dir()
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    own = conn is None
    if own:
        conn = connect()
    conn.executescript(SCHEMA)
    # Soft-migrate columns
    cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(items)").fetchall()
    }
    if "dont_care" not in cols:
        conn.execute(
            "ALTER TABLE items ADD COLUMN dont_care INTEGER DEFAULT 0"
        )
    oi_cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(order_items)").fetchall()
    }
    if "category" not in oi_cols:
        conn.execute("ALTER TABLE order_items ADD COLUMN category TEXT")
    if "sub_category" not in oi_cols:
        conn.execute("ALTER TABLE order_items ADD COLUMN sub_category TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_image_phash (
            item_id INTEGER NOT NULL,
            path TEXT NOT NULL,
            mtime REAL,
            size INTEGER,
            ahash TEXT,
            dhash TEXT,
            hist_blob BLOB,
            orb_blob BLOB,
            clip_blob BLOB,
            updated_at TEXT,
            PRIMARY KEY (item_id, path)
        )
        """
    )
    ph_cols = {
        r[1]
        for r in conn.execute("PRAGMA table_info(order_image_phash)").fetchall()
    }
    if "hist_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN hist_blob BLOB")
    if "orb_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN orb_blob BLOB")
    if "clip_blob" not in ph_cols:
        conn.execute("ALTER TABLE order_image_phash ADD COLUMN clip_blob BLOB")
    conn.commit()
    if own:
        return conn
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _j(val: Any) -> str:
    try:
        return json.dumps(val, ensure_ascii=False, default=str)
    except Exception:
        return "[]"


def _positive_money_or_none(val: Any) -> float | None:
    """Do not persist 0/empty as a bid — that would overwrite a real max bid."""
    if val is None or val == "":
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f <= 0:
        return None
    return round(f, 2)


def upsert_item(conn: sqlite3.Connection, row: dict) -> None:
    """Upsert a normalized listing row into items."""
    if not row.get("item_id"):
        return
    now = _now()
    existing = conn.execute(
        "SELECT first_seen_at FROM items WHERE item_id=?", (int(row["item_id"]),)
    ).fetchone()
    first = existing["first_seen_at"] if existing else now
    conn.execute(
        """
        INSERT INTO items (
            item_id, title, category_id, category_name, seller_id, seller_name,
            current_price, num_bids, start_time, end_time, end_time_utc, end_time_est,
            shipping_cost, handling_cost, shipping_rule, total_est,
            max_bid, max_total, image_url, thumbnails_json, images_json, image_count,
            note, source, is_favorite, url, raw_json, first_seen_at, last_seen_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(item_id) DO UPDATE SET
            title=excluded.title,
            category_id=COALESCE(excluded.category_id, items.category_id),
            category_name=COALESCE(excluded.category_name, items.category_name),
            seller_id=COALESCE(excluded.seller_id, items.seller_id),
            seller_name=COALESCE(excluded.seller_name, items.seller_name),
            current_price=excluded.current_price,
            num_bids=excluded.num_bids,
            start_time=COALESCE(excluded.start_time, items.start_time),
            end_time=COALESCE(excluded.end_time, items.end_time),
            end_time_utc=COALESCE(excluded.end_time_utc, items.end_time_utc),
            end_time_est=COALESCE(excluded.end_time_est, items.end_time_est),
            shipping_cost=COALESCE(excluded.shipping_cost, items.shipping_cost),
            handling_cost=COALESCE(excluded.handling_cost, items.handling_cost),
            shipping_rule=COALESCE(excluded.shipping_rule, items.shipping_rule),
            total_est=COALESCE(excluded.total_est, items.total_est),
            max_bid=COALESCE(excluded.max_bid, items.max_bid),
            max_total=COALESCE(excluded.max_total, items.max_total),
            image_url=COALESCE(excluded.image_url, items.image_url),
            thumbnails_json=COALESCE(excluded.thumbnails_json, items.thumbnails_json),
            images_json=COALESCE(excluded.images_json, items.images_json),
            image_count=COALESCE(
                NULLIF(excluded.image_count, 0), items.image_count
            ),
            note=COALESCE(excluded.note, items.note),
            source=excluded.source,
            is_favorite=CASE
              WHEN items.is_favorite=1 OR excluded.is_favorite=1 THEN 1 ELSE 0 END,
            url=COALESCE(excluded.url, items.url),
            raw_json=excluded.raw_json,
            last_seen_at=excluded.last_seen_at,
            updated_at=excluded.updated_at
        """,
        (
            int(row["item_id"]),
            row.get("title"),
            row.get("category_id"),
            row.get("category_name"),
            row.get("seller_id"),
            row.get("seller") or row.get("seller_name"),
            row.get("current_price") or row.get("price") or row.get("won_price"),
            row.get("num_bids"),
            row.get("start_time") or (row.get("raw") or {}).get("startTime"),
            row.get("end_time_raw") or row.get("end_time"),
            row.get("end_time_utc"),
            row.get("end_time_est"),
            row.get("shipping_cost"),
            row.get("handling_cost"),
            row.get("shipping_rule"),
            row.get("total_est") or row.get("line_total") or row.get("total_paid"),
            _positive_money_or_none(row.get("max_bid")),
            _positive_money_or_none(row.get("max_total")),
            row.get("image_url") or None,
            _j(row.get("thumbnails")) if row.get("thumbnails") else None,
            _j(row.get("images")) if row.get("images") else None,
            int(row.get("image_count") or 0) or None,
            (str(row.get("note")).strip() if row.get("note") else None) or None,
            row.get("source"),
            1 if row.get("is_favorite") or row.get("source") == "favorite" else 0,
            row.get("url"),
            _j(row.get("raw") or {}),
            first,
            now,
            now,
        ),
    )


def upsert_items(rows: list[dict]) -> int:
    conn = ensure_schema()
    n = 0
    for r in rows:
        if r.get("item_id"):
            upsert_item(conn, r)
            n += 1
    conn.commit()
    conn.close()
    return n


def delete_catalog_items(item_ids: list[int]) -> int:
    """Delete rows from items by id. Never deletes rows with a max bid/total."""
    ids = sorted({int(i) for i in item_ids if i is not None})
    if not ids:
        return 0
    conn = ensure_schema()
    n = 0
    # chunk for SQLite variable limit
    for i in range(0, len(ids), 400):
        chunk = ids[i : i + 400]
        placeholders = ",".join("?" * len(chunk))
        cur = conn.execute(
            f"""
            DELETE FROM items
            WHERE item_id IN ({placeholders})
              AND max_bid IS NULL
              AND max_total IS NULL
              AND IFNULL(note,'') NOT LIKE '%max_bid%'
              AND IFNULL(note,'') NOT LIKE '%max_total%'
            """,
            chunk,
        )
        n += int(cur.rowcount or 0)
    conn.commit()
    conn.close()
    return n


def set_item_dont_care(item_id: int, dont_care: bool = True) -> dict:
    """Mark/unmark an item as 'don't care' (hidden from Open/Closed items)."""
    iid = int(item_id)
    conn = ensure_schema()
    now = _now()
    flag = 1 if dont_care else 0
    cur = conn.execute(
        """
        UPDATE items SET dont_care=?, updated_at=? WHERE item_id=?
        """,
        (flag, now, iid),
    )
    n = int(cur.rowcount or 0)
    if n == 0:
        # create stub so UI can still track
        conn.execute(
            """
            INSERT INTO items(item_id, dont_care, source, first_seen_at, last_seen_at, updated_at)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(item_id) DO UPDATE SET
                dont_care=excluded.dont_care,
                updated_at=excluded.updated_at
            """,
            (iid, flag, "dont_care", now, now, now),
        )
        n = 1
    conn.commit()
    conn.close()
    return {"ok": True, "item_id": iid, "dont_care": bool(flag), "updated": n}


def list_stale_unbid_catalog_item_ids(*, days: int = 30) -> list[int]:
    """
    Catalog items that closed at least `days` ago, with no max bid / max total
    set by the user, and not present on any purchase order line.
    """
    from datetime import datetime, timedelta, timezone

    days = max(1, int(days))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    conn = ensure_schema()
    rows = conn.execute(
        """
        SELECT item_id, end_time_utc, end_time, max_bid, max_total, is_favorite, source
        FROM items
        WHERE (max_bid IS NULL)
          AND (max_total IS NULL)
          AND IFNULL(note,'') NOT LIKE '%max_bid%'
          AND IFNULL(note,'') NOT LIKE '%max_total%'
          AND item_id NOT IN (
            SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL
          )
        """
    ).fetchall()
    conn.close()

    out: list[int] = []
    for r in rows:
        end_raw = r["end_time_utc"] or r["end_time"]
        if not end_raw:
            continue
        end_dt = None
        s = str(end_raw).strip()
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            end_dt = datetime.fromisoformat(s)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
                try:
                    end_dt = datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
                    break
                except ValueError:
                    continue
        if end_dt is None:
            continue
        if end_dt <= cutoff:
            out.append(int(r["item_id"]))
    return out


def upsert_purchase_order(conn: sqlite3.Connection, order: dict) -> None:
    """Upsert purchase order header."""
    if not order.get("order_id"):
        return
    now = _now()
    conn.execute(
        """
        INSERT INTO purchase_orders (
            order_id, status, order_date, order_date_est, item_count,
            subtotal, shipping_total, handling_total, tax_total, total_paid,
            seller_names, tracking_numbers, source, raw_json, created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(order_id) DO UPDATE SET
            status=excluded.status,
            order_date=COALESCE(excluded.order_date, purchase_orders.order_date),
            order_date_est=COALESCE(excluded.order_date_est, purchase_orders.order_date_est),
            item_count=excluded.item_count,
            subtotal=excluded.subtotal,
            shipping_total=excluded.shipping_total,
            handling_total=excluded.handling_total,
            tax_total=excluded.tax_total,
            total_paid=excluded.total_paid,
            seller_names=excluded.seller_names,
            tracking_numbers=excluded.tracking_numbers,
            source=excluded.source,
            raw_json=excluded.raw_json,
            updated_at=excluded.updated_at
        """,
        (
            int(order["order_id"]),
            order.get("status"),
            order.get("order_date"),
            order.get("order_date_est"),
            order.get("item_count") or 0,
            order.get("subtotal"),
            order.get("shipping_total"),
            order.get("handling_total"),
            order.get("tax_total"),
            order.get("total_paid"),
            order.get("seller_names"),
            order.get("tracking_numbers"),
            order.get("source"),
            _j(order.get("raw") or {}),
            now,
            now,
        ),
    )


def upsert_order_item(conn: sqlite3.Connection, item: dict) -> None:
    """Upsert a line item under a purchase order."""
    if not item.get("order_id") or not item.get("item_id"):
        return
    now = _now()
    conn.execute(
        """
        INSERT INTO order_items (
            order_id, item_id, title, seller_id, seller_name, quantity,
            price, shipping_cost, handling_cost, tax, line_total,
            tracking_number, shipper_name, shipped_date, order_date, order_date_est,
            pickup_only, image_url, url, status, raw_json, created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(order_id, item_id) DO UPDATE SET
            title=excluded.title,
            seller_id=COALESCE(excluded.seller_id, order_items.seller_id),
            seller_name=COALESCE(excluded.seller_name, order_items.seller_name),
            quantity=excluded.quantity,
            price=excluded.price,
            shipping_cost=excluded.shipping_cost,
            handling_cost=excluded.handling_cost,
            tax=excluded.tax,
            line_total=excluded.line_total,
            tracking_number=COALESCE(excluded.tracking_number, order_items.tracking_number),
            shipper_name=COALESCE(excluded.shipper_name, order_items.shipper_name),
            shipped_date=COALESCE(excluded.shipped_date, order_items.shipped_date),
            order_date=COALESCE(excluded.order_date, order_items.order_date),
            order_date_est=COALESCE(excluded.order_date_est, order_items.order_date_est),
            pickup_only=excluded.pickup_only,
            image_url=COALESCE(excluded.image_url, order_items.image_url),
            url=COALESCE(excluded.url, order_items.url),
            status=excluded.status,
            raw_json=excluded.raw_json,
            updated_at=excluded.updated_at
        """,
        (
            int(item["order_id"]),
            int(item["item_id"]),
            item.get("title"),
            item.get("seller_id"),
            item.get("seller_name") or item.get("seller"),
            item.get("quantity") or 1,
            item.get("price") or item.get("won_price") or item.get("current_price"),
            item.get("shipping_cost"),
            item.get("handling_cost"),
            item.get("tax"),
            item.get("line_total"),
            item.get("tracking_number"),
            item.get("shipper_name"),
            item.get("shipped_date"),
            item.get("order_date"),
            item.get("order_date_est"),
            1 if item.get("pickup_only") else 0,
            item.get("image_url"),
            item.get("url"),
            item.get("status"),
            _j(item.get("raw") or {}),
            now,
            now,
        ),
    )


def list_order_item_ids_needing_enrichment(
    *,
    missing_image_only: bool = True,
    source: str = "",
    limit: int = 0,
) -> list[int]:
    """Distinct item_ids on order lines that need SGW enrichment."""
    conn = ensure_schema()
    where = ["oi.item_id IS NOT NULL"]
    params: list = []
    if missing_image_only:
        # sgw:no-image = already checked on ShopGoodwill, no picture available
        where.append(
            "(oi.image_url IS NULL OR TRIM(oi.image_url)='' "
            "OR oi.image_url LIKE '%No-Image%') "
            "AND IFNULL(oi.image_url,'') NOT LIKE 'sgw:%'"
        )
    if source:
        where.append("po.source=?")
        params.append(source)
    sql = f"""
        SELECT DISTINCT oi.item_id
        FROM order_items oi
        JOIN purchase_orders po ON po.order_id = oi.order_id
        WHERE {' AND '.join(where)}
        ORDER BY oi.item_id
    """
    if limit and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = [int(r["item_id"]) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return rows


def patch_order_items_enrichment(item_id: int, patch: dict) -> int:
    """
    Fill missing order_items fields from SGW without overwriting money fields
    (price / shipping / handling / tax / line_total stay as imported).
    """
    iid = int(item_id)
    conn = ensure_schema()
    now = _now()
    title = patch.get("title")
    seller = patch.get("seller_name") or patch.get("seller")
    seller_id = patch.get("seller_id")
    image_url = patch.get("image_url")
    url = patch.get("url")
    pickup = patch.get("pickup_only")
    # Only set pickup_only if explicitly provided
    cur = conn.execute(
        """
        UPDATE order_items SET
            title = CASE
                WHEN ? IS NOT NULL AND ? != '' AND (
                    title IS NULL OR TRIM(title)='' OR title LIKE 'Item %'
                ) THEN ? ELSE title END,
            seller_name = CASE
                WHEN ? IS NOT NULL AND ? != '' AND (
                    seller_name IS NULL OR TRIM(seller_name)=''
                ) THEN ? ELSE seller_name END,
            seller_id = COALESCE(seller_id, ?),
            image_url = CASE
                WHEN ? IS NOT NULL AND ? != '' AND (
                    image_url IS NULL OR TRIM(image_url)='' OR image_url LIKE '%No-Image%'
                ) THEN ? ELSE image_url END,
            url = COALESCE(NULLIF(url, ''), ?),
            pickup_only = CASE WHEN ? IS NOT NULL THEN ? ELSE pickup_only END,
            updated_at = ?
        WHERE item_id = ?
        """,
        (
            title,
            title or "",
            title,
            seller,
            seller or "",
            seller,
            int(seller_id) if seller_id is not None else None,
            image_url,
            image_url or "",
            image_url,
            url,
            1 if pickup is not None else None,
            (1 if pickup else 0) if pickup is not None else None,
            now,
            iid,
        ),
    )
    n = int(cur.rowcount or 0)
    conn.commit()
    conn.close()
    return n


def upsert_categories(tree: list[dict]) -> int:
    """Flatten category tree into categories table."""
    conn = ensure_schema()
    now = _now()
    n = 0

    def walk(nodes: list, parent_id: int | None = None):
        nonlocal n
        for node in nodes or []:
            cid = node.get("categoryId")
            if cid is None:
                continue
            cid_i = int(cid)
            if parent_id is not None and cid_i == int(parent_id):
                kids = node.get("children") or []
                if kids:
                    walk(kids, parent_id)
                continue
            existing = conn.execute(
                "SELECT level_number, name FROM categories WHERE category_id=?",
                (cid_i,),
            ).fetchone()
            new_level = int(node.get("levelNumber") or 1)
            if existing and existing["level_number"] is not None:
                try:
                    if int(existing["level_number"]) < new_level and existing["name"]:
                        kids = node.get("children") or []
                        if kids:
                            walk(kids, cid_i)
                        continue
                except (TypeError, ValueError):
                    pass
            conn.execute(
                """
                INSERT INTO categories(category_id, parent_id, name, level_number, short_name, open_item_count, updated_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(category_id) DO UPDATE SET
                    parent_id=excluded.parent_id,
                    name=excluded.name,
                    level_number=excluded.level_number,
                    short_name=excluded.short_name,
                    open_item_count=excluded.open_item_count,
                    updated_at=excluded.updated_at
                """,
                (
                    cid_i,
                    parent_id if parent_id is not None else node.get("parentId"),
                    node.get("name") or node.get("label"),
                    node.get("levelNumber"),
                    node.get("shortName"),
                    node.get("openItemCount") or 0,
                    now,
                ),
            )
            n += 1
            kids = node.get("children") or []
            if kids:
                walk(kids, cid_i)

    conn.execute("DELETE FROM categories")
    walk(tree)
    conn.commit()
    conn.close()
    return n


def list_categories_db() -> list[dict]:
    conn = ensure_schema()
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT category_id, parent_id, name, level_number, short_name, open_item_count
            FROM categories
            ORDER BY level_number, name
            """
        ).fetchall()
    ]
    conn.close()
    return rows


def list_items_db(
    *,
    q: str = "",
    category_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
    favorites_only: bool = False,
    bidded_only: bool = False,
    unbidded_only: bool = False,
    status: str = "",
    exclude_won: bool = False,
    dont_care: bool | None = False,
    exclude_item_ids: set[int] | list[int] | None = None,
) -> tuple[list[dict], int]:
    """
    status: '' | 'open' | 'closed' — based on end_time_utc vs now (UTC ISO compare).
    bidded_only: max_bid or max_total is set
    unbidded_only: neither max_bid nor max_total set
    exclude_won: hide items that appear on purchase order_items (won/bought)
    dont_care: True = only dont_care items; False = exclude them; None = no filter
    """
    from datetime import datetime, timezone

    conn = ensure_schema()
    where = ["1=1"]
    params: list = []
    if q:
        where.append("(title LIKE ? OR seller_name LIKE ? OR CAST(item_id AS TEXT) LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])
    if category_id:
        where.append("category_id=?")
        params.append(int(category_id))
    if favorites_only:
        where.append("is_favorite=1")
    if bidded_only:
        where.append("(max_bid IS NOT NULL OR max_total IS NOT NULL)")
    if unbidded_only:
        where.append("(max_bid IS NULL AND max_total IS NULL)")
    if dont_care is True:
        where.append("COALESCE(dont_care,0)=1")
    elif dont_care is False:
        where.append("COALESCE(dont_care,0)=0")
    if exclude_won:
        where.append(
            "item_id NOT IN (SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL)"
        )
    if exclude_item_ids:
        ids = sorted({int(x) for x in exclude_item_ids if x is not None})
        if ids:
            # chunk if huge
            placeholders = ",".join("?" * len(ids[:900]))
            where.append(f"item_id NOT IN ({placeholders})")
            params.extend(ids[:900])

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    status = (status or "").strip().lower()
    if status == "open":
        # open: no end time yet, or end time still in the future
        where.append(
            "(end_time_utc IS NULL OR TRIM(end_time_utc)='' OR end_time_utc >= ?)"
        )
        params.append(now_iso)
    elif status == "closed":
        where.append(
            "(end_time_utc IS NOT NULL AND TRIM(end_time_utc)!='' AND end_time_utc < ?)"
        )
        params.append(now_iso)

    wsql = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(*) c FROM items WHERE {wsql}", params).fetchone()["c"]
    order_sql = (
        "ORDER BY COALESCE(end_time_utc, '9999') ASC, item_id DESC"
        if status == "open"
        else "ORDER BY COALESCE(end_time_utc, '') DESC, item_id DESC"
    )
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT * FROM items
            WHERE {wsql}
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    ]
    conn.close()
    return rows, int(total)


def get_items_by_ids(item_ids: list[int] | set[int]) -> dict[int, dict]:
    """Map item_id → items row for a batch of ids."""
    ids = sorted({int(x) for x in item_ids if x is not None})
    if not ids:
        return {}
    conn = ensure_schema()
    out: dict[int, dict] = {}
    chunk = 800
    for i in range(0, len(ids), chunk):
        part = ids[i : i + chunk]
        ph = ",".join("?" * len(part))
        for r in conn.execute(
            f"SELECT * FROM items WHERE item_id IN ({ph})", part
        ).fetchall():
            out[int(r["item_id"])] = dict(r)
    conn.close()
    return out


def delete_purchase_order(order_id: int) -> dict:
    """
    Remove a purchase order header and its line items from local SQLite.
    Does not delete catalog `items` rows (shared across sources).
    """
    oid = int(order_id)
    conn = ensure_schema()
    existed = conn.execute(
        "SELECT order_id, status, source FROM purchase_orders WHERE order_id=?",
        (oid,),
    ).fetchone()
    items_n = conn.execute(
        "SELECT COUNT(*) c FROM order_items WHERE order_id=?",
        (oid,),
    ).fetchone()["c"]
    conn.execute("DELETE FROM order_items WHERE order_id=?", (oid,))
    conn.execute("DELETE FROM purchase_orders WHERE order_id=?", (oid,))
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "order_id": oid,
        "deleted": existed is not None,
        "order_items_removed": int(items_n),
        "status": (existed["status"] if existed else None),
        "source": (existed["source"] if existed else None),
    }


def clear_order_items_for_order(conn: sqlite3.Connection, order_id: int) -> int:
    """Delete line items for an order (before re-import so stale lines don't remain)."""
    cur = conn.execute(
        "DELETE FROM order_items WHERE order_id=?",
        (int(order_id),),
    )
    return int(cur.rowcount or 0)


def list_purchase_orders_db(
    *,
    status: str = "",
    limit: int = 200,
    offset: int = 0,
) -> tuple[list[dict], int]:
    conn = ensure_schema()
    where = ["1=1"]
    params: list = []
    if status:
        where.append("status=?")
        params.append(status)
    wsql = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(*) c FROM purchase_orders WHERE {wsql}", params
    ).fetchone()["c"]
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT * FROM purchase_orders
            WHERE {wsql}
            ORDER BY COALESCE(order_date, '') DESC, order_id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    ]
    conn.close()
    return rows, int(total)


def set_order_item_categories(
    order_id: int,
    item_id: int,
    *,
    category: str | None = None,
    sub_category: str | None = None,
) -> dict:
    """Set free-text category / sub_category on a purchase order line."""
    oid = int(order_id)
    iid = int(item_id)
    conn = ensure_schema()
    existing = conn.execute(
        "SELECT id, category, sub_category FROM order_items WHERE order_id=? AND item_id=?",
        (oid, iid),
    ).fetchone()
    if not existing:
        conn.close()
        return {
            "ok": False,
            "error": f"Order item not found: order={oid} item={iid}",
        }
    # None means leave unchanged; allow empty string to clear
    new_cat = existing["category"] if category is None else str(category).strip()
    new_sub = (
        existing["sub_category"]
        if sub_category is None
        else str(sub_category).strip()
    )
    if new_cat == "":
        new_cat = None
    if new_sub == "":
        new_sub = None
    now = _now()
    conn.execute(
        """
        UPDATE order_items
        SET category=?, sub_category=?, updated_at=?
        WHERE order_id=? AND item_id=?
        """,
        (new_cat, new_sub, now, oid, iid),
    )
    conn.commit()
    conn.close()
    return {
        "ok": True,
        "order_id": oid,
        "item_id": iid,
        "category": new_cat,
        "sub_category": new_sub,
        "message": f"Categories saved for #{iid}",
    }


def list_order_item_category_options() -> dict[str, list[str]]:
    """Distinct free-text category / sub_category values for autocomplete."""
    conn = ensure_schema()
    cats = [
        r["category"]
        for r in conn.execute(
            """
            SELECT DISTINCT category FROM order_items
            WHERE category IS NOT NULL AND TRIM(category) != ''
            ORDER BY category COLLATE NOCASE
            """
        ).fetchall()
        if r["category"]
    ]
    subs = [
        r["sub_category"]
        for r in conn.execute(
            """
            SELECT DISTINCT sub_category FROM order_items
            WHERE sub_category IS NOT NULL AND TRIM(sub_category) != ''
            ORDER BY sub_category COLLATE NOCASE
            """
        ).fetchall()
        if r["sub_category"]
    ]
    conn.close()
    return {"categories": cats, "sub_categories": subs}


def list_order_items_db(
    *,
    order_id: int | None = None,
    q: str = "",
    category: str = "",
    sub_category: str = "",
    limit: int = 500,
    offset: int = 0,
) -> tuple[list[dict], int]:
    conn = ensure_schema()
    where = ["1=1"]
    params: list = []
    if order_id:
        where.append("order_id=?")
        params.append(int(order_id))
    if q:
        where.append(
            "(title LIKE ? OR seller_name LIKE ? OR CAST(item_id AS TEXT) LIKE ?"
            " OR CAST(order_id AS TEXT) LIKE ? OR IFNULL(tracking_number,'') LIKE ?"
            " OR IFNULL(category,'') LIKE ? OR IFNULL(sub_category,'') LIKE ?)"
        )
        like = f"%{q}%"
        params.extend([like, like, like, like, like, like, like])
    if category:
        where.append("IFNULL(category,'') LIKE ?")
        params.append(f"%{category.strip()}%")
    if sub_category:
        where.append("IFNULL(sub_category,'') LIKE ?")
        params.append(f"%{sub_category.strip()}%")
    wsql = " AND ".join(where)
    total = conn.execute(
        f"SELECT COUNT(*) c FROM order_items WHERE {wsql}", params
    ).fetchone()["c"]
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT * FROM order_items
            WHERE {wsql}
            ORDER BY COALESCE(order_date, '') DESC, order_id DESC, item_id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()
    ]
    conn.close()
    return rows, int(total)


def import_won_orders(entries: list[dict], *, enrich_fn=None) -> dict:
    """
    Bulk-import past wins as purchase orders + order items.
    Each entry needs item_id; optional order_id, won_price, title, etc.
    """
    conn = ensure_schema()
    imported = 0
    failed = 0
    errors: list[str] = []
    for ent in entries:
        try:
            item_id = int(ent.get("item_id") or ent.get("id") or ent.get("itemId"))
        except (TypeError, ValueError):
            failed += 1
            errors.append(f"bad id: {ent!r}")
            continue
        order_id = ent.get("order_id") or ent.get("orderId")
        try:
            order_id = int(order_id) if order_id not in (None, "") else item_id
        except (TypeError, ValueError):
            order_id = item_id

        row = {
            "item_id": item_id,
            "order_id": order_id,
            "title": ent.get("title"),
            "seller": ent.get("seller_name") or ent.get("seller"),
            "seller_name": ent.get("seller_name") or ent.get("seller"),
            "seller_id": ent.get("seller_id"),
            "price": ent.get("won_price") or ent.get("price") or ent.get("current_price"),
            "shipping_cost": ent.get("shipping_cost"),
            "handling_cost": ent.get("handling_cost"),
            "quantity": ent.get("quantity") or 1,
            "status": ent.get("order_status") or "won",
            "source": ent.get("source") or "import",
            "url": ent.get("url") or f"https://shopgoodwill.com/item/{item_id}",
            "image_url": ent.get("image_url"),
            "order_date": ent.get("order_date"),
            "order_date_est": ent.get("order_date_est") or ent.get("end_time_est"),
            "raw": ent,
        }
        if enrich_fn:
            try:
                live = enrich_fn(item_id) or {}
                for k in (
                    "title",
                    "seller",
                    "seller_id",
                    "image_url",
                    "shipping_cost",
                    "handling_cost",
                    "url",
                ):
                    if live.get(k) not in (None, "", []):
                        if k == "seller":
                            row["seller_name"] = live.get(k)
                        row[k] = live.get(k)
                if row.get("price") is None and live.get("current_price") is not None:
                    row["price"] = live.get("current_price")
            except Exception as e:
                errors.append(f"{item_id}: enrich {e}")

        price = float(row.get("price") or 0)
        ship = float(row.get("shipping_cost") or 0)
        hand = float(row.get("handling_cost") or 0)
        qty = int(row.get("quantity") or 1)
        row["line_total"] = round(price * qty + ship + hand, 2)

        try:
            upsert_item(
                conn,
                {
                    **row,
                    "current_price": row.get("price"),
                    "seller": row.get("seller_name"),
                    "source": "won_import",
                    "is_favorite": 0,
                },
            )
            upsert_purchase_order(
                conn,
                {
                    "order_id": order_id,
                    "status": row.get("status") or "won",
                    "order_date": row.get("order_date"),
                    "order_date_est": row.get("order_date_est"),
                    "item_count": 1,
                    "subtotal": price * qty,
                    "shipping_total": ship,
                    "handling_total": hand,
                    "tax_total": 0,
                    "total_paid": row["line_total"],
                    "seller_names": row.get("seller_name"),
                    "source": "import",
                    "raw": ent,
                },
            )
            upsert_order_item(conn, row)
            imported += 1
        except Exception as e:
            failed += 1
            errors.append(f"{item_id}: {e}")
    conn.commit()
    conn.close()
    return {"imported": imported, "failed": failed, "errors": errors[:20]}


def order_reports_db(*, top_sellers: int = 25, top_items: int = 25) -> dict:
    """
    Aggregate purchase_orders + order_items for the Order reports tab.
    """
    conn = ensure_schema()
    top_sellers = max(1, min(int(top_sellers or 25), 100))
    top_items = max(1, min(int(top_items or 25), 100))

    summary_row = conn.execute(
        """
        SELECT
            COUNT(*) AS order_count,
            COALESCE(SUM(item_count), 0) AS item_count_header,
            COALESCE(SUM(subtotal), 0) AS subtotal,
            COALESCE(SUM(shipping_total), 0) AS shipping_total,
            COALESCE(SUM(handling_total), 0) AS handling_total,
            COALESCE(SUM(tax_total), 0) AS tax_total,
            COALESCE(SUM(total_paid), 0) AS total_paid
        FROM purchase_orders
        """
    ).fetchone()
    line_count = conn.execute("SELECT COUNT(*) c FROM order_items").fetchone()["c"]
    line_qty = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) c FROM order_items"
    ).fetchone()["c"]

    by_status = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                COALESCE(NULLIF(TRIM(status), ''), '(none)') AS status,
                COUNT(*) AS order_count,
                COALESCE(SUM(item_count), 0) AS item_count,
                COALESCE(SUM(total_paid), 0) AS total_paid,
                COALESCE(SUM(subtotal), 0) AS subtotal,
                COALESCE(SUM(shipping_total), 0) AS shipping_total,
                COALESCE(SUM(handling_total), 0) AS handling_total
            FROM purchase_orders
            GROUP BY COALESCE(NULLIF(TRIM(status), ''), '(none)')
            ORDER BY total_paid DESC
            """
        ).fetchall()
    ]

    by_source = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                COALESCE(NULLIF(TRIM(source), ''), '(none)') AS source,
                COUNT(*) AS order_count,
                COALESCE(SUM(total_paid), 0) AS total_paid
            FROM purchase_orders
            GROUP BY COALESCE(NULLIF(TRIM(source), ''), '(none)')
            ORDER BY order_count DESC
            """
        ).fetchall()
    ]

    # Month bucket from order_date / order_date_est (ISO-ish prefixes)
    by_month = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                COALESCE(
                    substr(
                        COALESCE(
                            NULLIF(TRIM(order_date), ''),
                            NULLIF(TRIM(order_date_est), ''),
                            ''
                        ),
                        1, 7
                    ),
                    '(unknown)'
                ) AS month,
                COUNT(*) AS order_count,
                COALESCE(SUM(item_count), 0) AS item_count,
                COALESCE(SUM(total_paid), 0) AS total_paid,
                COALESCE(SUM(subtotal), 0) AS subtotal
            FROM purchase_orders
            GROUP BY 1
            ORDER BY 1 DESC
            """
        ).fetchall()
    ]
    # Clean empty month key
    for row in by_month:
        if not row.get("month") or row["month"] in ("", "(unknown)"):
            row["month"] = "(unknown)"
        elif len(str(row["month"])) < 7:
            row["month"] = "(unknown)"

    by_seller = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                COALESCE(NULLIF(TRIM(seller_name), ''), '(unknown)') AS seller,
                COUNT(*) AS line_count,
                COALESCE(SUM(quantity), 0) AS quantity,
                COALESCE(SUM(price * COALESCE(quantity, 1)), 0) AS item_spend,
                COALESCE(SUM(shipping_cost), 0) AS shipping,
                COALESCE(SUM(handling_cost), 0) AS handling,
                COALESCE(SUM(line_total), 0) AS total
            FROM order_items
            GROUP BY COALESCE(NULLIF(TRIM(seller_name), ''), '(unknown)')
            ORDER BY total DESC
            LIMIT ?
            """,
            (top_sellers,),
        ).fetchall()
    ]

    top_line_items = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                order_id, item_id, title, seller_name, quantity,
                price, shipping_cost, handling_cost, line_total,
                status, order_date_est, order_date
            FROM order_items
            ORDER BY COALESCE(line_total, 0) DESC, COALESCE(price, 0) DESC
            LIMIT ?
            """,
            (top_items,),
        ).fetchall()
    ]

    recent_orders = [
        dict(r)
        for r in conn.execute(
            """
            SELECT
                order_id, status, order_date, order_date_est, item_count,
                subtotal, shipping_total, handling_total, total_paid,
                seller_names, source
            FROM purchase_orders
            ORDER BY COALESCE(order_date, '') DESC, order_id DESC
            LIMIT 20
            """
        ).fetchall()
    ]

    pickup_n = conn.execute(
        "SELECT COUNT(*) c FROM order_items WHERE pickup_only=1"
    ).fetchone()["c"]

    conn.close()
    return {
        "summary": {
            "order_count": int(summary_row["order_count"] or 0),
            "line_count": int(line_count or 0),
            "item_qty": int(line_qty or 0),
            "item_count_header": int(summary_row["item_count_header"] or 0),
            "subtotal": float(summary_row["subtotal"] or 0),
            "shipping_total": float(summary_row["shipping_total"] or 0),
            "handling_total": float(summary_row["handling_total"] or 0),
            "tax_total": float(summary_row["tax_total"] or 0),
            "total_paid": float(summary_row["total_paid"] or 0),
            "pickup_only_lines": int(pickup_n or 0),
            "avg_order": (
                float(summary_row["total_paid"] or 0)
                / int(summary_row["order_count"])
                if int(summary_row["order_count"] or 0)
                else 0.0
            ),
        },
        "by_status": by_status,
        "by_source": by_source,
        "by_month": by_month,
        "by_seller": by_seller,
        "top_line_items": top_line_items,
        "recent_orders": recent_orders,
    }


def db_stats() -> dict:
    conn = ensure_schema()
    out = {
        "items": conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"],
        "orders": conn.execute("SELECT COUNT(*) c FROM purchase_orders").fetchone()["c"],
        "order_items": conn.execute("SELECT COUNT(*) c FROM order_items").fetchone()["c"],
        "categories": conn.execute("SELECT COUNT(*) c FROM categories").fetchone()["c"],
        "favorites": conn.execute(
            "SELECT COUNT(*) c FROM items WHERE is_favorite=1"
        ).fetchone()["c"],
        "open_orders": conn.execute(
            "SELECT COUNT(*) c FROM purchase_orders WHERE status='open'"
        ).fetchone()["c"],
        "shipped_orders": conn.execute(
            "SELECT COUNT(*) c FROM purchase_orders WHERE status='shipped'"
        ).fetchone()["c"],
        "db_path": str(DB_PATH),
    }
    conn.close()
    return out
