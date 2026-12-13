"""
Re-fetch all cached catalog items from ShopGoodwill and update SQLite.

Fixes bad/missing cached fields: price, end time, seller, shipping
(using get_item_shipping_estimate for non–North Georgia to your ZIP (SHOPGOODWILL_ZIP)),
handling, and pictures.

Usage (from Shopgoodwill folder):

  py -3.12 refresh_cached_items.py
  py -3.12 refresh_cached_items.py --status open
  py -3.12 refresh_cached_items.py --status closed
  py -3.12 refresh_cached_items.py --limit 50
  py -3.12 refresh_cached_items.py --no-images
  py -3.12 refresh_cached_items.py --include-bidded
  py -3.12 refresh_cached_items.py --include-won

Defaults:
  - all open + closed catalog items
  - skip items with max_bid/max_total (bidded → Bidding tab)
  - skip won/purchased (on order_items)
  - download images when missing or placeholder
  - uses global SGW request delay (~1.5s) between API calls
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from db import list_items_db, upsert_items  # noqa: E402
from sgw_service import (  # noqa: E402
    get_client,
    process_item_first_time,
    sort_items_by_end_time_asc,
)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Refresh all cached ShopGoodwill items in SQLite"
    )
    ap.add_argument(
        "--status",
        choices=("all", "open", "closed"),
        default="all",
        help="Which catalog items to refresh (default: all)",
    )
    ap.add_argument("--limit", type=int, default=0, help="Max items (0=all)")
    ap.add_argument("--offset", type=int, default=0, help="Skip first N item_ids")
    ap.add_argument(
        "--include-bidded",
        action="store_true",
        help="Also refresh items that have max_bid/max_total",
    )
    ap.add_argument(
        "--include-won",
        action="store_true",
        help="Also refresh items present on purchase order lines",
    )
    ap.add_argument(
        "--no-images",
        action="store_true",
        help="Skip picture download (faster; still updates fees/price/end)",
    )
    ap.add_argument(
        "--no-estimate",
        action="store_true",
        help="Do not call get_item_shipping_estimate (use listed ship only)",
    )
    ap.add_argument(
        "--extra-delay",
        type=float,
        default=0.0,
        help="Extra seconds between items (global SGW delay still applies)",
    )
    args = ap.parse_args()

    status = "" if args.status == "all" else args.status
    # Pull a large page; process earliest end time first, one by one
    limit = args.limit if args.limit and args.limit > 0 else 50000
    rows, total = list_items_db(
        status=status,
        limit=limit,
        offset=max(0, args.offset),
        unbidded_only=not args.include_bidded,
        exclude_won=not args.include_won,
    )
    rows = sort_items_by_end_time_asc(rows)
    ids = [int(r["item_id"]) for r in rows if r.get("item_id")]

    print(f"Catalog match: {total}  (refreshing {len(ids)})", flush=True)
    print(
        f"Order: earliest end first · data then background images "
        f"(up to 10 concurrent)",
        flush=True,
    )
    print(
        f"status={args.status}  images={not args.no_images}  "
        f"shipping_estimate={not args.no_estimate}  "
        f"include_bidded={args.include_bidded}  include_won={args.include_won}",
        flush=True,
    )
    if rows:
        first = rows[0]
        last = rows[-1]
        print(
            f"  first: #{first.get('item_id')} ends {first.get('end_time_utc') or first.get('end_time') or '?'}",
            flush=True,
        )
        print(
            f"  last:  #{last.get('item_id')} ends {last.get('end_time_utc') or last.get('end_time') or '?'}",
            flush=True,
        )
    if not ids:
        print("Nothing to refresh.")
        return 0

    # Warm auth once
    print("Logging in to ShopGoodwill…", flush=True)
    client = get_client()
    print(f"  logged_in={getattr(client, 'logged_in', None)}", flush=True)

    log_path = ROOT / "data" / "refresh_cached_items_log.jsonl"
    summary_path = ROOT / "data" / "refresh_cached_items_summary.json"
    log_path.parent.mkdir(exist_ok=True)

    ok = 0
    errors = 0
    with_ship_est = 0
    with_image = 0
    error_samples: list[dict] = []

    from concurrent.futures import ThreadPoolExecutor, as_completed
    from config import ITEM_PIPELINE_CONCURRENCY, ITEM_PIPELINE_STAGGER_SEC, SGW_SHIP_ZIP

    workers = max(1, min(int(ITEM_PIPELINE_CONCURRENCY or 10), 10))
    stagger = float(ITEM_PIPELINE_STAGGER_SEC or 0.15)
    if args.extra_delay > 0:
        stagger = max(stagger, float(args.extra_delay))

    print(f"Concurrency={workers} stagger={stagger}s", flush=True)

    def _seed_for(iid: int) -> dict:
        seed = {"item_id": iid}
        for r in rows:
            if int(r.get("item_id") or 0) == iid:
                if r.get("max_bid") is not None:
                    seed["max_bid"] = r.get("max_bid")
                if r.get("max_total") is not None:
                    seed["max_total"] = r.get("max_total")
                if r.get("is_favorite"):
                    seed["is_favorite"] = r.get("is_favorite")
                if r.get("note"):
                    seed["note"] = r.get("note")
                if r.get("title"):
                    seed["title"] = r.get("title")
                break
        return seed

    def _one(iid: int) -> dict:
        updated = process_item_first_time(
            _seed_for(iid),
            client=client,
            estimate_shipping=not args.no_estimate,
            background_images=not args.no_images,
        )
        if not updated.get("item_id"):
            raise RuntimeError("empty enrich result")
        if not updated.get("source") or updated.get("source") in ("detail", "image_bg"):
            updated["source"] = "cache_refresh"
        try:
            upsert_items([updated])
        except Exception:
            pass
        return updated

    t0 = time.monotonic()
    completed = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {}
        for i, iid in enumerate(ids):
            if i > 0:
                time.sleep(stagger)
            title_hint = ""
            for r in rows:
                if int(r.get("item_id") or 0) == iid:
                    title_hint = (r.get("title") or "")[:40]
                    break
            print(f"start [{i+1}/{len(ids)}] #{iid} {title_hint}", flush=True)
            futs[ex.submit(_one, iid)] = iid

        for fut in as_completed(futs):
            iid = futs[fut]
            completed += 1
            try:
                updated = fut.result()
                ok += 1
                if (updated.get("shipping_rule") or "") == "estimated":
                    with_ship_est += 1
                img = updated.get("image_url") or ""
                if img and not str(img).startswith("sgw:") and "No-Image" not in img:
                    with_image += 1
                print(
                    f"[{completed}/{len(ids)}] #{iid} OK  "
                    f"price={updated.get('current_price')} "
                    f"ship={updated.get('shipping_cost')} "
                    f"({updated.get('shipping_rule')})  "
                    f"{(updated.get('title') or '')[:36]}  "
                    f"[images in background]",
                    flush=True,
                )
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "ts": datetime.now(timezone.utc).isoformat(),
                                "n": completed,
                                "total": len(ids),
                                "item_id": iid,
                                "ok": True,
                                "title": updated.get("title"),
                                "current_price": updated.get("current_price"),
                                "shipping_cost": updated.get("shipping_cost"),
                                "shipping_rule": updated.get("shipping_rule"),
                            },
                            default=str,
                        )
                        + "\n"
                    )
            except Exception as e:
                errors += 1
                msg = f"{type(e).__name__}: {e}"
                print(f"[{completed}/{len(ids)}] #{iid} ERR {msg}", flush=True)
                if len(error_samples) < 20:
                    error_samples.append({"item_id": iid, "error": msg})
                with log_path.open("a", encoding="utf-8") as f:
                    f.write(
                        json.dumps(
                            {
                                "ts": datetime.now(timezone.utc).isoformat(),
                                "n": completed,
                                "total": len(ids),
                                "item_id": iid,
                                "ok": False,
                                "error": msg,
                            },
                            default=str,
                        )
                        + "\n"
                    )

    # Give background image pool a short moment to finish
    print("Waiting briefly for background image downloads…", flush=True)
    time.sleep(2.0)

    elapsed = round(time.monotonic() - t0, 1)
    summary = {
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "requested": len(ids),
        "ok": ok,
        "errors": errors,
        "with_shipping_estimate": with_ship_est,
        "with_image": with_image,
        "elapsed_sec": elapsed,
        "status": args.status,
        "include_bidded": args.include_bidded,
        "include_won": args.include_won,
        "estimate_shipping": not args.no_estimate,
        "download_images": not args.no_images,
        "ship_zip": SGW_SHIP_ZIP,
        "error_samples": error_samples,
        "log": str(log_path),
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(flush=True)
    print(
        f"Done: {ok}/{len(ids)} ok, {errors} errors, "
        f"{with_ship_est} estimated ship, {with_image} with images, "
        f"{elapsed}s",
        flush=True,
    )
    print(f"Log: {log_path}", flush=True)
    print(f"Summary: {summary_path}", flush=True)
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
