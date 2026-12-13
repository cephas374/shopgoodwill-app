"""
Enrich purchase order line items from ShopGoodwill (details + pictures).

Does NOT overwrite corrected prices / shipping / handling from Excel import.

Examples:
  py -3.12 enrich_order_items.py
  py -3.12 enrich_order_items.py --delay 2 --limit 50
  py -3.12 enrich_order_items.py --source old_xlsx_prior_2025_08 --delay 3
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from sgw_service import enrich_order_items_from_sgw  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Enrich order items from ShopGoodwill")
    ap.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Extra pause between items (0=rely on global SGW request delay ~1.5s)",
    )
    ap.add_argument("--limit", type=int, default=0, help="Max items (0=all needing enrich)")
    ap.add_argument("--source", type=str, default="", help="Only this purchase_orders.source")
    ap.add_argument(
        "--all",
        action="store_true",
        help="Re-check all order items, not only missing images",
    )
    ap.add_argument("--no-download", action="store_true", help="Skip saving pictures to disk")
    ap.add_argument(
        "--no-homework",
        action="store_true",
        help="Do not fall back to SQL Server archive.SGW_Pictures / local folders",
    )
    args = ap.parse_args()

    log_path = ROOT / "data" / "enrich_order_items_log.jsonl"
    log_path.parent.mkdir(exist_ok=True)

    def progress(n, total, info):
        iid = info.get("item_id")
        img = "img" if info.get("image_url") else "no-img"
        src = info.get("image_source") or info.get("error") or ""
        title = (info.get("title") or "")[:40]
        print(f"[{n}/{total}] #{iid} {img} {src} {title}", flush=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"ts": datetime.now(timezone.utc).isoformat(), "n": n, "total": total, **info},
                    default=str,
                )
                + "\n"
            )

    print(
        f"Starting enrich delay={args.delay}s limit={args.limit or 'all'} "
        f"source={args.source or 'any'}",
        flush=True,
    )
    result = enrich_order_items_from_sgw(
        missing_image_only=not args.all,
        source=args.source,
        limit=args.limit,
        delay_sec=args.delay,
        download=not args.no_download,
        use_homework_fallback=not args.no_homework,
        progress_cb=progress,
    )
    # trim huge items list for summary file
    summary = {k: v for k, v in result.items() if k != "items"}
    summary["sample"] = (result.get("items") or [])[:10]
    out = ROOT / "data" / "enrich_order_items_summary.json"
    out.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(result.get("message"), flush=True)
    print(f"Summary: {out}", flush=True)


if __name__ == "__main__":
    main()
