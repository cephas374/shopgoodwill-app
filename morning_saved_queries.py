"""
Morning runner: run *checked* saved queries and cache NEW items + pictures.

Checklist is set in the UI (Saved queries → Morning column) and stored at:
  data/morning_query_checklist.json

Pipeline per query (same as UI search jobs):
  1) list via get_query_results
  2) filter ending within N days; sort earliest end first
  3) phase A: item data (up to 10 concurrent)
  4) phase B: pictures in the same order

Usage (from Shopgoodwill folder):

  py -3.12 morning_saved_queries.py
  py -3.12 morning_saved_queries.py --days 7
  py -3.12 morning_saved_queries.py --all          # ignore checklist; run every query
  py -3.12 morning_saved_queries.py --query Keyboard
  py -3.12 morning_saved_queries.py --list
  py -3.12 morning_saved_queries.py --no-images

Schedule (Task Scheduler, daily 7:00):

  schtasks /Create /TN "ShopGoodwill Morning Queries" /SC DAILY /ST 07:00 ^
    /TR "C:\\Users\\pscha\\project\\Grok-Build-Home\\Shopgoodwill\\morning_saved_queries.bat"
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import (  # noqa: E402
    DATA_DIR,
    ITEM_PIPELINE_CONCURRENCY,
    ITEM_PIPELINE_STAGGER_SEC,
    get_morning_query_checklist,
    get_saved_queries,
)
from db import ensure_schema  # noqa: E402
from sgw_service import (  # noqa: E402
    fetch_item_gallery,
    fetch_search_listing_pages,
    filter_items_ending_within_days,
    get_client,
    list_all_saved_queries,
    normalize_listing,
    process_item_first_time,
    sort_items_by_end_time_asc,
    _is_placeholder_image,
)


def _existing_item_ids() -> set[int]:
    conn = ensure_schema()
    rows = conn.execute("SELECT item_id FROM items").fetchall()
    conn.close()
    out: set[int] = set()
    for r in rows:
        try:
            out.add(int(r["item_id"]))
        except (TypeError, ValueError, KeyError):
            pass
    return out


def _patch_item_images(iid: int, gal: dict) -> None:
    if not gal.get("image_url") or _is_placeholder_image(gal.get("image_url")):
        return
    from db import _j, _now, ensure_schema

    conn = ensure_schema()
    conn.execute(
        """
        UPDATE items SET
            image_url=?,
            thumbnails_json=?,
            images_json=?,
            image_count=?,
            updated_at=?
        WHERE item_id=?
        """,
        (
            gal.get("image_url"),
            _j(gal.get("thumbnails") or []),
            _j(gal.get("images") or []),
            gal.get("image_count") or 0,
            _now(),
            int(iid),
        ),
    )
    conn.commit()
    conn.close()


def run_one_query(
    name: str,
    query: dict,
    *,
    max_pages: int,
    page_size: int | None,
    download_images: bool,
    include_known: bool,
    known_ids: set[int],
    days: int,
) -> dict:
    q = dict(query or {})
    # Prefer newly listed from SGW, then re-sort earliest end for processing
    q["sortColumn"] = "1"
    q["sortDescending"] = "true"
    try:
        ps = int(page_size or q.get("pageSize") or 40)
    except (TypeError, ValueError):
        ps = 40
    ps = max(1, min(ps, 80))
    days_i = max(1, min(int(days or 7), 90))
    workers = max(1, min(int(ITEM_PIPELINE_CONCURRENCY or 10), 10))
    stagger = float(ITEM_PIPELINE_STAGGER_SEC or 0.15)

    print(f"\n=== Query: {name} ===", flush=True)
    print(
        f"  searchText={q.get('searchText')!r}  cat={q.get('selectedCategoryIds') or q.get('catIds')}  "
        f"seller={q.get('selectedSellerIds')}  days≤{days_i}  max_pages={max_pages}  "
        f"page_size={ps}  workers={workers}",
        flush=True,
    )

    t0 = time.time()
    try:
        listings, meta = fetch_search_listing_pages(
            search_text=str(q.get("searchText") or ""),
            page_size=ps,
            max_pages=max_pages,
            query_json=q,
        )
    except Exception as e:
        print(f"  ERROR listing: {e}", flush=True)
        return {
            "name": name,
            "ok": False,
            "error": str(e),
            "listed": 0,
            "new": 0,
            "processed": 0,
            "images_done": 0,
            "failed": 0,
            "seconds": round(time.time() - t0, 1),
        }

    listed = len(listings)
    sgw_n = meta.get("sgw_item_count")
    print(
        f"  listed {listed} item(s)"
        + (f" (SGW total {sgw_n})" if sgw_n is not None else "")
        + f" · pages={meta.get('pages_fetched')}",
        flush=True,
    )

    rows = [normalize_listing(r, source=f"morning:{name}") for r in listings]
    rows = [r for r in rows if r.get("item_id")]
    rows = filter_items_ending_within_days(rows, days_i)
    rows = sort_items_by_end_time_asc(rows)

    if include_known:
        to_process = rows
        skipped = 0
    else:
        to_process = []
        skipped = 0
        for r in rows:
            iid = int(r["item_id"])
            if iid in known_ids:
                skipped += 1
            else:
                to_process.append(r)

    print(
        f"  within {days_i}d · new={len(to_process)}  already_known={skipped}"
        + ("  (include-known)" if include_known else ""),
        flush=True,
    )

    if not to_process:
        elapsed = round(time.time() - t0, 1)
        print(f"  nothing new · {elapsed}s", flush=True)
        return {
            "name": name,
            "ok": True,
            "listed": listed,
            "sgw_item_count": sgw_n,
            "skipped_known": skipped,
            "new": 0,
            "processed": 0,
            "images_done": 0,
            "failed": 0,
            "new_item_ids": [],
            "errors": [],
            "seconds": elapsed,
            "days": days_i,
        }

    client = get_client()
    processed = 0
    failed = 0
    new_ids: list[int] = []
    errors: list[str] = []
    enriched_by_id: dict[int, dict] = {}

    # Phase 1: item data (earliest end first), concurrent
    print(f"  Phase 1/2 · item data ({len(to_process)} new, earliest end first)…", flush=True)

    def _data_one(row: dict) -> tuple[str, dict | None, str]:
        try:
            enriched = process_item_first_time(
                dict(row),
                client=client,
                estimate_shipping=True,
                background_images=False,
            )
            return "ok", enriched, ""
        except Exception as e:
            return "err", dict(row), str(e)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {}
        for i, row in enumerate(to_process):
            if i > 0:
                time.sleep(stagger)
            futs[ex.submit(_data_one, row)] = row
        for fut in as_completed(futs):
            raw = futs[fut]
            status, enriched, err = fut.result()
            iid = int((enriched or raw).get("item_id") or raw.get("item_id") or 0)
            title = ((enriched or raw).get("title") or "")[:50]
            if status == "ok" and enriched and iid:
                enriched_by_id[iid] = enriched
                known_ids.add(iid)
                new_ids.append(iid)
                processed += 1
                print(f"    data OK  #{iid} {title}", flush=True)
            else:
                failed += 1
                errors.append(f"#{iid}: {err}")
                print(f"    data FAIL #{iid}: {err}", flush=True)

    # Preserve earliest-end order for images
    ordered = []
    for r in to_process:
        iid = int(r["item_id"])
        if iid in enriched_by_id:
            ordered.append(enriched_by_id[iid])

    images_done = 0
    if download_images and ordered:
        print(
            f"  Phase 2/2 · pictures ({len(ordered)} items, same order)…",
            flush=True,
        )

        def _img_one(row: dict) -> tuple[int, bool, str]:
            iid = int(row["item_id"])
            try:
                gal = fetch_item_gallery(iid, client=client, download=True)
                _patch_item_images(iid, gal)
                n = int(gal.get("image_count") or 0)
                return iid, True, f"{n} pic(s)"
            except Exception as e:
                return iid, False, str(e)

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {}
            for i, row in enumerate(ordered):
                if i > 0:
                    time.sleep(stagger)
                futs[ex.submit(_img_one, row)] = row
            for fut in as_completed(futs):
                iid, ok, detail = fut.result()
                if ok:
                    images_done += 1
                    print(f"    pics OK  #{iid} {detail}", flush=True)
                else:
                    failed += 1
                    errors.append(f"#{iid} images: {detail}")
                    print(f"    pics FAIL #{iid}: {detail}", flush=True)
    elif not download_images:
        print("  Phase 2/2 · pictures skipped (--no-images)", flush=True)

    elapsed = round(time.time() - t0, 1)
    print(
        f"  done in {elapsed}s · data={processed} images={images_done} failed={failed}",
        flush=True,
    )
    return {
        "name": name,
        "ok": True,
        "listed": listed,
        "sgw_item_count": sgw_n,
        "skipped_known": skipped,
        "new": len(to_process),
        "processed": processed,
        "images_done": images_done,
        "failed": failed,
        "new_item_ids": new_ids,
        "errors": errors[:20],
        "seconds": elapsed,
        "days": days_i,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Run morning checklist saved queries → new items + pictures"
    )
    ap.add_argument(
        "--query",
        action="append",
        dest="queries",
        help="Run only this saved query name (repeatable). Overrides checklist.",
    )
    ap.add_argument(
        "--all",
        action="store_true",
        help="Run every local+API query (ignore checklist)",
    )
    ap.add_argument(
        "--days",
        type=int,
        default=None,
        help="Only auctions ending within N days (default: checklist days or 7)",
    )
    ap.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Max result pages per query (default: scales with days)",
    )
    ap.add_argument(
        "--page-size",
        type=int,
        default=None,
        help="Override page size (default: each query's pageSize or 40)",
    )
    ap.add_argument(
        "--no-images",
        action="store_true",
        help="Skip picture downloads (data only)",
    )
    ap.add_argument(
        "--include-known",
        action="store_true",
        help="Also re-process items already in SQLite (default: new only)",
    )
    ap.add_argument(
        "--list",
        action="store_true",
        help="List queries + checklist status and exit",
    )
    ap.add_argument(
        "--local-only",
        action="store_true",
        help="Only consider config.json queries (skip API saved searches)",
    )
    args = ap.parse_args()

    checklist = get_morning_query_checklist()
    try:
        days = int(args.days if args.days is not None else checklist.get("days") or 7)
    except (TypeError, ValueError):
        days = 7
    days = max(1, min(days, 90))
    default_pages = max(3, min(15, days + 1))
    max_pages = max(1, min(int(args.max_pages or default_pages), 20))
    download_images = not args.no_images

    print("ShopGoodwill morning saved-queries runner", flush=True)
    print(f"  time: {datetime.now(timezone.utc).astimezone().isoformat()}", flush=True)
    print(f"  checklist file: {checklist.get('path')}", flush=True)

    try:
        get_client()
        print("  auth: ok", flush=True)
    except Exception as e:
        print(f"  auth FAILED: {e}", flush=True)
        return 1

    include_api = not args.local_only
    merged = list_all_saved_queries(include_api=include_api)
    if merged.get("api_error"):
        print(f"  API saved searches warning: {merged['api_error']}", flush=True)

    saved: dict[str, dict] = {}
    labels: dict[str, str] = {}
    for entry in merged.get("queries") or []:
        n = entry.get("name")
        q = entry.get("query")
        if n and isinstance(q, dict):
            saved[n] = q
            labels[n] = entry.get("label") or n
    if not saved:
        saved = get_saved_queries()
        labels = {k: k for k in saved}

    enabled_set = set(checklist.get("enabled") or [])

    if args.list:
        print(f"  morning days (checklist): {checklist.get('days')}")
        print(f"  checked for morning: {len(enabled_set)}")
        for n, q in saved.items():
            mark = " [MORNING]" if n in enabled_set else ""
            src = "api" if str(n).startswith("api:") else "local"
            print(
                f"  [{src}]{mark} {labels.get(n, n)}: "
                f"text={q.get('searchText')!r} cat={q.get('selectedCategoryIds')}"
            )
        return 0

    if args.queries:
        run_names = list(args.queries)
        missing = [n for n in run_names if n not in saved]
        if missing:
            print(f"Unknown query name(s): {', '.join(missing)}", flush=True)
            print(f"Available: {', '.join(saved.keys())}", flush=True)
            return 1
    elif args.all:
        run_names = list(saved.keys())
    else:
        # Default: only checklist
        run_names = [n for n in saved.keys() if n in enabled_set]
        if not run_names:
            print(
                "No queries checked for morning.\n"
                "  In the UI: Saved queries → tick Morning boxes → Save morning checklist\n"
                "  Or run with --all / --query NAME",
                flush=True,
            )
            return 1

    print(
        f"  queries to run: {len(run_names)} · days≤{days} · max_pages={max_pages} · "
        f"images={download_images}",
        flush=True,
    )
    for n in run_names:
        print(f"    - {labels.get(n, n)} ({n})", flush=True)

    known = _existing_item_ids()
    print(f"  catalog size: {len(known)} items in SQLite", flush=True)

    results = []
    for name in run_names:
        results.append(
            run_one_query(
                labels.get(name, name),
                saved[name],
                max_pages=max_pages,
                page_size=args.page_size,
                download_images=download_images,
                include_known=bool(args.include_known),
                known_ids=known,
                days=days,
            )
        )

    total_new = sum(r.get("processed") or 0 for r in results)
    total_img = sum(r.get("images_done") or 0 for r in results)
    total_fail = sum(r.get("failed") or 0 for r in results)
    total_listed = sum(r.get("listed") or 0 for r in results)

    summary = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "days": days,
        "queries": len(results),
        "listed": total_listed,
        "processed_new": total_new,
        "images_done": total_img,
        "failed": total_fail,
        "checklist_enabled": list(enabled_set),
        "results": results,
    }

    log_dir = Path(DATA_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "morning_saved_queries_log.jsonl"
    summary_path = log_dir / "morning_saved_queries_summary.json"
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(summary, ensure_ascii=False) + "\n")
    summary_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    print("\n========== SUMMARY ==========", flush=True)
    for r in results:
        status = "OK" if r.get("ok") else "ERR"
        print(
            f"  [{status}] {r.get('name')}: listed={r.get('listed')} "
            f"new_data={r.get('processed')} images={r.get('images_done')} "
            f"failed={r.get('failed')} ({r.get('seconds')}s)",
            flush=True,
        )
    print(
        f"  TOTAL new items: {total_new}  pictures ok: {total_img}  failures: {total_fail}",
        flush=True,
    )
    print(f"  log: {log_path}", flush=True)
    print(f"  summary: {summary_path}", flush=True)
    print("  Review new items later under Open items / Bidding in the UI.", flush=True)

    return 1 if total_fail and not total_new else 0


if __name__ == "__main__":
    raise SystemExit(main())
