"""
Delete local catalog items that were NOT won/purchased.

Keeps only item_ids that appear in order_items (real purchase lines).
Also removes local picture folders under IMAGES_DIR for deleted items.

Usage:
  py -3.12 delete_unwon_items.py
  py -3.12 delete_unwon_items.py --dry-run
  py -3.12 delete_unwon_items.py --keep-bidded
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import IMAGES_DIR  # noqa: E402
from db import connect, ensure_schema  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Delete catalog items you did not win")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Show counts only; do not delete",
    )
    ap.add_argument(
        "--keep-bidded",
        action="store_true",
        help="Also keep items that have max_bid or max_total set",
    )
    ap.add_argument(
        "--keep-images",
        action="store_true",
        help="Do not delete local picture folders",
    )
    args = ap.parse_args()

    conn = ensure_schema()
    total = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
    won = conn.execute(
        """
        SELECT COUNT(DISTINCT item_id) c FROM order_items
        WHERE item_id IS NOT NULL
        """
    ).fetchone()["c"]

    if args.keep_bidded:
        to_delete = [
            int(r["item_id"])
            for r in conn.execute(
                """
                SELECT item_id FROM items
                WHERE item_id NOT IN (
                    SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL
                )
                AND max_bid IS NULL
                AND max_total IS NULL
                """
            ).fetchall()
        ]
    else:
        to_delete = [
            int(r["item_id"])
            for r in conn.execute(
                """
                SELECT item_id FROM items
                WHERE item_id NOT IN (
                    SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL
                )
                """
            ).fetchall()
        ]

    keep_n = total - len(to_delete)
    print(f"Items in catalog:     {total}")
    print(f"Won item_ids (orders): {won}")
    print(f"Will keep:            {keep_n}")
    print(f"Will delete:          {len(to_delete)}")
    if args.keep_bidded:
        print("  (keeping bidded items that have max_bid/max_total)")
    if args.dry_run:
        print("DRY RUN — nothing deleted.")
        if to_delete[:15]:
            print("Sample delete ids:", to_delete[:15])
        conn.close()
        return 0

    if not to_delete:
        print("Nothing to delete.")
        conn.close()
        return 0

    # Delete in chunks
    n = 0
    for i in range(0, len(to_delete), 400):
        chunk = to_delete[i : i + 400]
        ph = ",".join("?" * len(chunk))
        cur = conn.execute(f"DELETE FROM items WHERE item_id IN ({ph})", chunk)
        n += int(cur.rowcount or 0)
    conn.commit()
    conn.close()
    print(f"Deleted {n} catalog row(s).")

    removed_dirs = 0
    if not args.keep_images:
        for iid in to_delete:
            d = IMAGES_DIR / str(iid)
            if d.is_dir():
                try:
                    shutil.rmtree(d, ignore_errors=True)
                    removed_dirs += 1
                except Exception:
                    pass
        print(f"Removed {removed_dirs} local image folder(s) under {IMAGES_DIR}")
    else:
        print("Kept local image folders (--keep-images).")

    print("Done. Won purchases remain in Orders / Order items.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
