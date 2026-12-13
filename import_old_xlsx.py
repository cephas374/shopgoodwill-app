"""
Import historical ShopGoodwill orders from:
  <data dir>/legacy_orders.xlsx  (or pass the path as the first argument)

Sheet 1 "Corrected" — corrected Handling (and fee columns)
Sheet 2 "Original"  — full order rows (seller, qty, order date, etc.)

Join key: Order # + Item Id
"""
from __future__ import annotations

import re
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from db import (  # noqa: E402
    clear_order_items_for_order,
    ensure_schema,
    upsert_item,
    upsert_order_item,
    upsert_purchase_order,
)
from sgw_service import format_est, is_north_georgia_seller, parse_sgw_end_time  # noqa: E402

from config import DATA_DIR  # noqa: E402

# Legacy orders spreadsheet. Override with an argument or SHOPGOODWILL_LEGACY_XLSX.
_default_xlsx = DATA_DIR / "legacy_orders.xlsx"
XLSX = Path(
    (sys.argv[1] if len(sys.argv) > 1 else "")
    or __import__("os").environ.get("SHOPGOODWILL_LEGACY_XLSX", "")
    or _default_xlsx
).expanduser()
SOURCE = "old_xlsx_prior_2025_08"


def _money(v) -> float:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("$", "").replace(",", "").replace("\t", "")
    if not s or s.lower() in ("nan", "none", "-"):
        return 0.0
    try:
        return float(s)
    except ValueError:
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group(0)) if m else 0.0


def _int(v) -> int | None:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _str(v) -> str | None:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).strip().replace("\t", "").strip()
    return s or None


def _parse_date(v) -> tuple[str | None, str | None]:
    """Return (raw_iso_or_str, est_display)."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None, None
    if isinstance(v, datetime):
        raw = v.strftime("%Y-%m-%dT%H:%M:%S")
        dt = parse_sgw_end_time(raw) or v
        return raw, format_est(dt) if dt else raw
    s = str(v).strip()
    if not s or s.lower() == "nan":
        return None, None
    # excel serial as float string?
    try:
        f = float(s)
        if 30000 < f < 60000:  # rough excel day serial
            # Excel epoch 1899-12-30
            base = datetime(1899, 12, 30)
            from datetime import timedelta

            d = base + timedelta(days=int(f))
            raw = d.strftime("%Y-%m-%dT00:00:00")
            return raw, format_est(d) or raw
    except ValueError:
        pass
    # common formats
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%Y %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            d = datetime.strptime(s[:19], fmt)
            raw = d.strftime("%Y-%m-%dT%H:%M:%S")
            return raw, format_est(d) or raw
        except ValueError:
            continue
    dt = parse_sgw_end_time(s)
    if dt:
        return s, format_est(dt)
    return s, None


def load_merged() -> list[dict]:
    corrected = pd.read_excel(XLSX, sheet_name="Corrected")
    original = pd.read_excel(XLSX, sheet_name="Original")

    # normalize column access
    corr_map = {}
    for _, row in corrected.iterrows():
        oid = _int(row.get("Order #"))
        iid = _int(row.get("Item Id"))
        if oid is None or iid is None:
            continue
        corr_map[(oid, iid)] = row

    lines: list[dict] = []
    missing_corr = 0
    for _, row in original.iterrows():
        oid = _int(row.get("Order #"))
        iid = _int(row.get("Item Id"))
        if oid is None or iid is None:
            continue
        c = corr_map.get((oid, iid))
        if c is None:
            missing_corr += 1

        # Prefer original for identity/seller/qty; corrected for handling + fee totals
        price = _money(c.get("Price") if c is not None else None)
        if price == 0.0:
            price = _money(row.get("Item Price"))
        ship = _money(c.get("Shipping") if c is not None else None)
        if c is None:
            ship = _money(row.get("Shipping Price"))
        hand = _money(c.get("Handling") if c is not None else None)
        if c is None:
            hand = _money(row.get("Handling Price"))
        tax = _money(c.get("Tax") if c is not None else None)
        if c is None or (c is not None and pd.isna(c.get("Tax"))):
            tax = _money(row.get("Tax"))
        extra = _money(row.get("Additional Fee"))
        donation = _money(row.get("Donation"))
        qty = _int(row.get("Quantity")) or 1

        seller = _str(row.get("Seller")) or ""
        if is_north_georgia_seller(seller):
            ship = 0.0

        total = _money(c.get("Total") if c is not None else None)
        if total == 0.0:
            total = _money(row.get("Payment Amount"))
        if total == 0.0:
            total = round(price * qty + ship + hand + tax + extra + donation, 2)

        title = _str(c.get("Item") if c is not None else None) or _str(row.get("Item")) or f"Item {iid}"
        category = _str(c.get("Category") if c is not None else None) or _str(row.get("Category"))
        tracking = _str(c.get("Tracking #") if c is not None else None) or _str(row.get("Tracking #"))
        shipper = _str(c.get("Shipping Co") if c is not None else None)

        order_date_raw, order_date_est = _parse_date(row.get("Order Date") or row.get("Payment Date"))
        if not order_date_raw:
            order_date_raw, order_date_est = _parse_date(
                c.get("Payment Date") if c is not None else None
            )
        pay_raw, _ = _parse_date(row.get("Payment Date") or (c.get("Payment Date") if c is not None else None))
        end_raw, end_est = _parse_date(row.get("Item End Time") or (c.get("End Date") if c is not None else None))
        shipped_raw, _ = _parse_date(row.get("Shipped Date") or (c.get("Shipped Date") if c is not None else None))

        shipped_flag = False
        if c is not None and not (isinstance(c.get("Shipped"), float) and pd.isna(c.get("Shipped"))):
            try:
                shipped_flag = bool(int(float(c.get("Shipped"))))
            except (TypeError, ValueError):
                shipped_flag = bool(c.get("Shipped"))
        if shipped_raw or tracking:
            shipped_flag = True

        status = "shipped" if shipped_flag else "paid"

        lines.append(
            {
                "order_id": oid,
                "item_id": iid,
                "title": title,
                "category": category,
                "type": _str(c.get("Type") if c is not None else None),
                "model_number": _str(c.get("Model Number") if c is not None else None),
                "seller_name": seller or None,
                "quantity": qty,
                "price": price,
                "shipping_cost": ship,
                "handling_cost": hand,  # corrected when available
                "tax": tax,
                "additional_fee": extra,
                "donation": donation,
                "line_total": total,
                "tracking_number": tracking,
                "shipper_name": shipper,
                "shipped_date": shipped_raw,
                "order_date": order_date_raw or pay_raw or end_raw,
                "order_date_est": order_date_est or end_est,
                "payment_date": pay_raw,
                "end_date": end_raw,
                "pickup_only": 1 if is_north_georgia_seller(seller) and ship == 0.0 and hand > 0 else 0,
                "url": f"https://shopgoodwill.com/item/{iid}",
                "status": status,
                "source": SOURCE,
                "has_corrected_handling": c is not None,
                "raw": {
                    "original": {k: (None if (isinstance(v, float) and pd.isna(v)) else v) for k, v in row.items()},
                    "corrected_handling": hand if c is not None else None,
                    "from_corrected": c is not None,
                },
            }
        )

    print(f"Original lines: {len(original)}")
    print(f"Corrected rows: {len(corrected)}")
    print(f"Merged lines: {len(lines)}")
    print(f"Missing corrected match: {missing_corr}")
    return lines


def persist(lines: list[dict]) -> dict:
    by_order: dict[int, list[dict]] = defaultdict(list)
    for ln in lines:
        by_order[int(ln["order_id"])].append(ln)

    conn = ensure_schema()
    orders_n = 0
    items_n = 0
    for oid, ols in by_order.items():
        clear_order_items_for_order(conn, oid)
        subtotal = sum(float(x["price"]) * int(x.get("quantity") or 1) for x in ols)
        ship_t = sum(float(x["shipping_cost"] or 0) for x in ols)
        hand_t = sum(float(x["handling_cost"] or 0) for x in ols)
        tax_t = sum(float(x["tax"] or 0) for x in ols)
        total = sum(float(x["line_total"] or 0) for x in ols)
        sellers = sorted({x["seller_name"] for x in ols if x.get("seller_name")})
        tracks = sorted({x["tracking_number"] for x in ols if x.get("tracking_number")})
        # order date: earliest payment/order date among lines
        dates = [x["order_date"] for x in ols if x.get("order_date")]
        order_date = min(dates) if dates else None
        ests = [x["order_date_est"] for x in ols if x.get("order_date_est")]
        order_date_est = ests[0] if ests else None
        statuses = {x.get("status") for x in ols}
        status = "shipped" if "shipped" in statuses else (next(iter(statuses)) if statuses else "paid")

        upsert_purchase_order(
            conn,
            {
                "order_id": oid,
                "status": status,
                "order_date": order_date,
                "order_date_est": order_date_est,
                "item_count": len(ols),
                "subtotal": round(subtotal, 2),
                "shipping_total": round(ship_t, 2),
                "handling_total": round(hand_t, 2),
                "tax_total": round(tax_t, 2),
                "total_paid": round(total, 2),
                "seller_names": ", ".join(sellers) if sellers else None,
                "tracking_numbers": ", ".join(tracks) if tracks else None,
                "source": SOURCE,
                "raw": {
                    "import": SOURCE,
                    "file": str(XLSX.name),
                    "line_count": len(ols),
                    "page_url": f"https://shopgoodwill.com/shopgoodwill/order/{oid}",
                },
            },
        )
        orders_n += 1
        for ln in ols:
            upsert_order_item(conn, ln)
            upsert_item(
                conn,
                {
                    "item_id": ln["item_id"],
                    "title": ln.get("title"),
                    "seller": ln.get("seller_name"),
                    "current_price": ln.get("price"),
                    "shipping_cost": ln.get("shipping_cost"),
                    "handling_cost": ln.get("handling_cost"),
                    "url": ln.get("url"),
                    "source": SOURCE,
                    "is_favorite": 0,
                    "raw": ln.get("raw"),
                },
            )
            items_n += 1

    conn.commit()
    conn.close()
    return {
        "orders": orders_n,
        "order_items": items_n,
        "source": SOURCE,
    }


def main():
    if not XLSX.exists():
        raise SystemExit(
            f"Missing file: {XLSX}\n"
            "Pass the spreadsheet path as the first argument, e.g.\n"
            "  python import_old_xlsx.py /path/to/legacy_orders.xlsx"
        )
    lines = load_merged()
    # stats
    corr_n = sum(1 for x in lines if x.get("has_corrected_handling"))
    total = sum(float(x["line_total"] or 0) for x in lines)
    hand = sum(float(x["handling_cost"] or 0) for x in lines)
    print(f"With corrected handling: {corr_n}/{len(lines)}")
    print(f"Line total sum: ${total:,.2f}")
    print(f"Handling sum (corrected): ${hand:,.2f}")
    print(f"Unique orders: {len({x['order_id'] for x in lines})}")
    result = persist(lines)
    print("Imported:", result)
    # sample
    sample = sorted(lines, key=lambda x: x["order_id"])[:3]
    for s in sample:
        print(
            f"  #{s['order_id']} item {s['item_id']} hand=${s['handling_cost']} "
            f"total=${s['line_total']} {s['title'][:40]}"
        )


if __name__ == "__main__":
    main()
