"""
Fetch the 38 (or listed) SQL Server archive archive items missing from IMAGES_DIR:
  1) copy from SGW_Pictures.NetworkFolder/NetworkFileName when present
  2) else download from PictureURL / ImageServer CDN

Usage:
  py -3.12 _fetch_missing_homework_pictures.py
  py -3.12 _fetch_missing_homework_pictures.py --from-csv data/homework_pictures_missing_items.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from pathlib import Path

import pyodbc

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import IMAGES_DIR  # noqa: E402
from images import download_one, item_image_dir  # noqa: E402
from sgw_service import fix_sgw_image_url  # noqa: E402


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
    return pyodbc.connect(cs, timeout=60)


def local_file_count(item_id: int) -> int:
    d = IMAGES_DIR / str(int(item_id))
    if not d.is_dir():
        return 0
    n = 0
    for p in d.iterdir():
        if p.is_file() and p.suffix.lower() in {
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
            ".bmp",
        }:
            try:
                if p.stat().st_size > 0:
                    n += 1
            except OSError:
                pass
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--from-csv",
        default=str(ROOT / "data" / "homework_pictures_missing_items.csv"),
        help="CSV with item_id column (default: last check report)",
    )
    ap.add_argument(
        "--item-id",
        action="append",
        type=int,
        dest="item_ids",
        help="Extra item id(s) to fetch (repeatable)",
    )
    args = ap.parse_args()

    ids: list[int] = []
    csv_path = Path(args.from_csv)
    if csv_path.is_file():
        with csv_path.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                try:
                    ids.append(int(r["item_id"]))
                except (KeyError, TypeError, ValueError):
                    pass
    if args.item_ids:
        ids.extend(args.item_ids)
    # unique preserve order
    seen: set[int] = set()
    item_ids: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            item_ids.append(i)

    if not item_ids:
        print("No item ids to fetch.")
        return 1

    print(f"IMAGES_DIR: {IMAGES_DIR}", flush=True)
    print(f"Fetching pictures for {len(item_ids)} item(s)…", flush=True)

    h = connect_homework()
    cur = h.cursor()
    cur.execute(
        "SELECT TOP 1 ImageServer FROM dbo.SGW_ImageServer ORDER BY ImageServerID"
    )
    row = cur.fetchone()
    base = (
        fix_sgw_image_url(row[0] if row else None)
        or "https://shopgoodwillimages.azureedge.net/production/"
    ).rstrip("/") + "/"
    print(f"CDN base: {base}", flush=True)

    # Load all picture rows for these items
    pics_by_item: dict[int, list[dict]] = {i: [] for i in item_ids}
    for i in range(0, len(item_ids), 100):
        chunk = item_ids[i : i + 100]
        ph = ",".join("?" * len(chunk))
        cur.execute(
            f"""
            SELECT ItemID, PictureID, PictureURL, NetworkFolder, NetworkFileName
            FROM dbo.SGW_Pictures
            WHERE ItemID IN ({ph})
            ORDER BY ItemID, PictureID
            """,
            chunk,
        )
        for r in cur.fetchall():
            iid = int(r[0])
            pics_by_item.setdefault(iid, []).append(
                {
                    "picture_id": r[1],
                    "picture_url": r[2],
                    "network_folder": r[3],
                    "network_file": r[4],
                }
            )
    h.close()

    summary_rows = []
    total_copied = 0
    total_downloaded = 0
    still_missing = 0

    for n, iid in enumerate(item_ids, 1):
        pics = pics_by_item.get(iid) or []
        print(f"\n[{n}/{len(item_ids)}] Item #{iid}  SQL Server archive pics={len(pics)}", flush=True)
        before = local_file_count(iid)
        copied = 0
        downloaded = 0
        errors: list[str] = []

        dest_dir = item_image_dir(iid)

        for idx, pic in enumerate(pics):
            net_folder = pic.get("network_folder")
            net_file = pic.get("network_file")
            picture_url = pic.get("picture_url")

            # 1) network copy
            if net_folder and net_file:
                src = Path(str(net_folder)) / str(net_file)
                if src.is_file() and src.stat().st_size > 0:
                    dest = dest_dir / src.name
                    if dest.is_file() and dest.stat().st_size > 0:
                        continue
                    try:
                        shutil.copy2(src, dest)
                        copied += 1
                        print(f"  copy  {src.name}", flush=True)
                        continue
                    except Exception as e:
                        errors.append(f"copy {src}: {e}")

            # 2) CDN download
            remote = None
            if picture_url:
                u = str(picture_url).strip().replace("\\", "/")
                if u.startswith("http"):
                    remote = fix_sgw_image_url(u)
                elif u:
                    remote = base + u.lstrip("/")
            if remote:
                try:
                    local = download_one(iid, remote, "hw", idx)
                    if local:
                        downloaded += 1
                        print(f"  dl    {remote[-60:]}", flush=True)
                    else:
                        errors.append(f"download failed: {remote}")
                except Exception as e:
                    errors.append(f"download {remote}: {e}")
            else:
                errors.append(f"no path for picture_id={pic.get('picture_id')}")

        after = local_file_count(iid)
        total_copied += copied
        total_downloaded += downloaded
        ok = after > 0
        if not ok:
            still_missing += 1
        status = "OK" if ok else "STILL MISSING"
        print(
            f"  → {status}  files {before}→{after}  copied={copied}  downloaded={downloaded}",
            flush=True,
        )
        if errors and not ok:
            for e in errors[:5]:
                print(f"     ! {e}", flush=True)

        summary_rows.append(
            {
                "item_id": iid,
                "homework_pics": len(pics),
                "files_before": before,
                "files_after": after,
                "copied": copied,
                "downloaded": downloaded,
                "ok": ok,
                "errors": "; ".join(errors[:10]),
            }
        )

    out = ROOT / "data" / "homework_pictures_fetch_report.json"
    payload = {
        "images_dir": str(IMAGES_DIR),
        "items": len(item_ids),
        "total_copied": total_copied,
        "total_downloaded": total_downloaded,
        "still_missing": still_missing,
        "rows": summary_rows,
    }
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    csv_out = ROOT / "data" / "homework_pictures_fetch_report.csv"
    with csv_out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "item_id",
                "homework_pics",
                "files_before",
                "files_after",
                "copied",
                "downloaded",
                "ok",
                "errors",
            ],
        )
        w.writeheader()
        for r in summary_rows:
            w.writerow(r)

    print("\n========== SUMMARY ==========", flush=True)
    print(f"  items: {len(item_ids)}", flush=True)
    print(f"  files copied from network: {total_copied}", flush=True)
    print(f"  files downloaded from CDN: {total_downloaded}", flush=True)
    print(f"  still missing local files: {still_missing}", flush=True)
    print(f"  report: {out}", flush=True)
    print(f"  csv:    {csv_out}", flush=True)
    return 0 if still_missing == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
