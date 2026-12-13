"""
Check that pictures from SQL Server archive:

  SELECT * FROM SGW_Items_Archive i
  INNER JOIN SGW_Pictures x ON x.ItemID = i.ItemID

exist under the local ShopGoodwill picture store (IMAGES_DIR)
and are known to shopgoodwill.sqlite.

Usage:
  py -3.12 _check_homework_pictures.py
  py -3.12 _check_homework_pictures.py --copy-missing
  py -3.12 _check_homework_pictures.py --sample 50
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

import pyodbc

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import IMAGES_DIR  # noqa: E402
from db import DB_PATH  # noqa: E402


def connect_homework():
    drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
    if not drivers:
        raise RuntimeError("No SQL Server ODBC driver")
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
    return pyodbc.connect(cs, timeout=120)


def scan_images_dir() -> dict[int, int]:
    """
    One pass over IMAGES_DIR: item_id -> count of non-empty image files.
    Much faster than Path.exists per item for 100k+ archive ids.
    """
    counts: dict[int, int] = {}
    if not IMAGES_DIR.is_dir():
        return counts
    img_ext = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
    print(f"  Listing {IMAGES_DIR} …", flush=True)
    try:
        entries = list(IMAGES_DIR.iterdir())
    except OSError as e:
        print(f"  ERROR listing IMAGES_DIR: {e}", flush=True)
        return counts
    print(f"  {len(entries):,} top-level entries", flush=True)
    for i, d in enumerate(entries, 1):
        if i % 2000 == 0:
            print(f"  … scanned {i:,}/{len(entries):,} folders", flush=True)
        if not d.is_dir():
            continue
        try:
            iid = int(d.name)
        except ValueError:
            continue
        n = 0
        try:
            for p in d.iterdir():
                if p.is_file() and p.suffix.lower() in img_ext:
                    try:
                        if p.stat().st_size > 0:
                            n += 1
                    except OSError:
                        pass
        except OSError:
            n = 0
        if n:
            counts[iid] = n
    return counts


def local_image_count(item_id: int, cache: dict[int, int] | None = None) -> int:
    if cache is not None:
        return int(cache.get(int(item_id), 0))
    d = IMAGES_DIR / str(int(item_id))
    if not d.is_dir():
        return 0
    n = 0
    try:
        for p in d.iterdir():
            if (
                p.is_file()
                and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
                and p.stat().st_size > 0
            ):
                n += 1
    except OSError:
        return 0
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--copy-missing", action="store_true")
    ap.add_argument("--sample", type=int, default=0, help="Only check first N picture rows")
    args = ap.parse_args()

    print("IMAGES_DIR:", IMAGES_DIR, "exists=", IMAGES_DIR.is_dir(), flush=True)
    print("SQLite:", DB_PATH, flush=True)

    print("Connecting SQL Server archive…", flush=True)
    h = connect_homework()
    cur = h.cursor()

    print("Counting join…", flush=True)
    cur.execute(
        """
        SELECT COUNT(*) AS c,
               COUNT(DISTINCT i.ItemID) AS items
        FROM dbo.SGW_Items_Archive i
        INNER JOIN dbo.SGW_Pictures x ON x.ItemID = i.ItemID
        """
    )
    row = cur.fetchone()
    join_rows, distinct_items = int(row[0]), int(row[1])
    print(f"  join rows={join_rows:,}  distinct ItemIDs={distinct_items:,}", flush=True)

    # Per-item picture counts from SQL Server archive (server-side, fast)
    print("Loading per-item picture counts from SQL Server archive…", flush=True)
    cur.execute(
        """
        SELECT i.ItemID, COUNT(*) AS pic_count,
               MAX(i.Title) AS Title
        FROM dbo.SGW_Items_Archive i
        INNER JOIN dbo.SGW_Pictures x ON x.ItemID = i.ItemID
        GROUP BY i.ItemID
        ORDER BY i.ItemID
        """
    )
    items = []
    for r in cur.fetchall():
        items.append({"item_id": int(r[0]), "pic_count": int(r[1]), "title": r[2]})
    print(f"  loaded {len(items):,} items", flush=True)

    # SQLite membership
    print("Checking SQLite membership…", flush=True)
    conn = sqlite3.connect(str(DB_PATH))
    catalog = {
        int(r[0])
        for r in conn.execute("SELECT item_id FROM items WHERE item_id IS NOT NULL")
    }
    order_ids = {
        int(r[0])
        for r in conn.execute(
            "SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL"
        )
    }
    # items with usable image_url or image_count
    sqlite_with_img = set()
    for r in conn.execute(
        """
        SELECT item_id FROM items
        WHERE item_id IS NOT NULL
          AND (
            (image_count IS NOT NULL AND image_count > 0)
            OR (
              image_url IS NOT NULL AND TRIM(image_url) != ''
              AND image_url NOT LIKE 'sgw:%'
              AND image_url NOT LIKE '%No-Image%'
            )
          )
        """
    ):
        sqlite_with_img.add(int(r[0]))
    for r in conn.execute(
        """
        SELECT DISTINCT item_id FROM order_items
        WHERE item_id IS NOT NULL
          AND image_url IS NOT NULL AND TRIM(image_url) != ''
          AND image_url NOT LIKE 'sgw:%'
          AND image_url NOT LIKE '%No-Image%'
        """
    ):
        sqlite_with_img.add(int(r[0]))

    print(f"  SQLite catalog={len(catalog):,}  order_items={len(order_ids):,}  with_image_meta={len(sqlite_with_img):,}", flush=True)

    # Local disk scan — one pass over IMAGES_DIR
    print(f"Scanning local folders under {IMAGES_DIR}…", flush=True)
    local_cache = scan_images_dir()
    print(f"  folders with image files: {len(local_cache):,}", flush=True)

    has_local = 0
    missing_local = 0
    missing_items: list[dict] = []
    in_sqlite = 0
    not_in_sqlite = 0
    local_but_no_sqlite = 0
    sqlite_img_ok = 0

    for it in items:
        iid = it["item_id"]
        nfiles = local_image_count(iid, local_cache)
        it["local_files"] = nfiles
        in_sq = iid in catalog or iid in order_ids
        it["in_sqlite"] = in_sq
        it["sqlite_image_meta"] = iid in sqlite_with_img
        if in_sq:
            in_sqlite += 1
        else:
            not_in_sqlite += 1
        if nfiles > 0:
            has_local += 1
            if not in_sq:
                local_but_no_sqlite += 1
        else:
            missing_local += 1
            missing_items.append(it)
        if in_sq and (nfiles > 0 or iid in sqlite_with_img):
            sqlite_img_ok += 1

    print(flush=True)
    print("=== Distinct archive items that have ≥1 SGW_Pictures row ===", flush=True)
    print(f"  Total items:                    {len(items):,}", flush=True)
    print(f"  Local picture folder has files: {has_local:,}", flush=True)
    print(f"  Missing local picture files:    {missing_local:,}", flush=True)
    print(f"  Present in SQLite (items or order_items): {in_sqlite:,}", flush=True)
    print(f"  Not in SQLite at all:                     {not_in_sqlite:,}", flush=True)
    print(f"  In SQLite + (local files OR image meta):  {sqlite_img_ok:,}", flush=True)
    print(f"  Local files but not in SQLite:            {local_but_no_sqlite:,}", flush=True)

    # Optional: detail check for missing — try NetworkFolder copy
    detail_missing: list[dict] = []
    copied = 0
    do_detail = bool(args.copy_missing or args.sample)
    if missing_items and do_detail:
        # Fetch network paths for missing items (use --sample N or --copy-missing)
        miss_ids = [it["item_id"] for it in missing_items]
        if args.sample:
            miss_ids = miss_ids[: args.sample]
        print(
            f"\nFetching SQL Server archive picture paths for {len(miss_ids):,} items missing local files…",
            flush=True,
        )
        # chunk IN lists
        for i in range(0, len(miss_ids), 200):
            chunk = miss_ids[i : i + 200]
            ph = ",".join("?" * len(chunk))
            cur.execute(
                f"""
                SELECT x.ItemID, x.PictureID, x.PictureURL, x.NetworkFolder, x.NetworkFileName
                FROM dbo.SGW_Pictures x
                WHERE x.ItemID IN ({ph})
                ORDER BY x.ItemID, x.PictureID
                """,
                chunk,
            )
            by_item: dict[int, list] = defaultdict(list)
            for r in cur.fetchall():
                by_item[int(r[0])].append(r)
            for iid in chunk:
                pics = by_item.get(iid, [])
                any_ok = False
                for r in pics:
                    _, picture_id, picture_url, net_folder, net_file = r
                    src = None
                    if net_folder and net_file:
                        src = Path(str(net_folder)) / str(net_file)
                    if src and src.is_file() and src.stat().st_size > 0:
                        dest_dir = IMAGES_DIR / str(iid)
                        dest = dest_dir / src.name
                        if dest.is_file() and dest.stat().st_size > 0:
                            any_ok = True
                            continue
                        if args.copy_missing:
                            try:
                                dest_dir.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(src, dest)
                                copied += 1
                                any_ok = True
                                continue
                            except Exception as e:
                                detail_missing.append(
                                    {
                                        "item_id": iid,
                                        "picture_id": picture_id,
                                        "reason": f"copy_failed:{e}",
                                        "source": str(src),
                                        "picture_url": picture_url,
                                    }
                                )
                        else:
                            detail_missing.append(
                                {
                                    "item_id": iid,
                                    "picture_id": picture_id,
                                    "reason": "network_ok_not_in_IMAGES_DIR",
                                    "source": str(src),
                                    "picture_url": picture_url,
                                }
                            )
                    elif src:
                        detail_missing.append(
                            {
                                "item_id": iid,
                                "picture_id": picture_id,
                                "reason": "network_file_missing",
                                "source": str(src),
                                "picture_url": picture_url,
                            }
                        )
                    else:
                        detail_missing.append(
                            {
                                "item_id": iid,
                                "picture_id": picture_id,
                                "reason": "no_network_path",
                                "source": "",
                                "picture_url": picture_url,
                            }
                        )
                # refresh local after copy
                if args.copy_missing and local_image_count(iid, None) > 0:
                    any_ok = True

    h.close()
    conn.close()

    out = ROOT / "data"
    out.mkdir(exist_ok=True)
    summary = {
        "images_dir": str(IMAGES_DIR),
        "sqlite": str(DB_PATH),
        "homework_join_rows": join_rows,
        "homework_distinct_items": distinct_items,
        "local_has_files": has_local,
        "local_missing_files": missing_local,
        "in_sqlite": in_sqlite,
        "not_in_sqlite": not_in_sqlite,
        "sqlite_with_image_or_files": sqlite_img_ok,
        "copied": copied,
        "detail_missing_picture_rows": len(detail_missing),
    }
    (out / "homework_pictures_check_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )

    miss_csv = out / "homework_pictures_missing_items.csv"
    with miss_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "item_id",
                "title",
                "pic_count",
                "local_files",
                "in_sqlite",
                "sqlite_image_meta",
            ],
        )
        w.writeheader()
        for it in missing_items:
            w.writerow(it)

    detail_csv = out / "homework_pictures_missing_rows.csv"
    with detail_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["item_id", "picture_id", "reason", "source", "picture_url"],
        )
        w.writeheader()
        for r in detail_missing:
            w.writerow(r)

    print(flush=True)
    if args.copy_missing:
        print(f"Copied files into IMAGES_DIR: {copied:,}", flush=True)
    print("Wrote:", flush=True)
    print(f"  {out / 'homework_pictures_check_summary.json'}", flush=True)
    print(f"  {miss_csv} ({len(missing_items)} items missing local files)", flush=True)
    print(f"  {detail_csv} ({len(detail_missing)} picture-path details)", flush=True)

    if missing_items[:15]:
        print("\nSample items missing local files:", flush=True)
        for it in missing_items[:15]:
            print(
                f"  #{it['item_id']}  hw_pics={it['pic_count']}  "
                f"sqlite={it['in_sqlite']}  {(it.get('title') or '')[:48]}",
                flush=True,
            )

    # Success if every archive item has at least one local image file
    return 0 if missing_local == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
