"""Search purchased ShopGoodwill items by a physical photo vs local order pictures."""
from __future__ import annotations

import io
import threading
from pathlib import Path

import numpy as np
from PIL import Image

from config import IMAGES_DIR
from db import _now, ensure_schema, list_order_items_db

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_CLIP_MODEL_NAME = "clip-ViT-B-32"

_heif_registered = False
_clip_model = None
_clip_lock = threading.Lock()


def _ensure_heif() -> bool:
    global _heif_registered
    if _heif_registered:
        return True
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        _heif_registered = True
        return True
    except ImportError:
        return False


def _looks_like_heic(data: bytes | None = None, path: Path | None = None) -> bool:
    name = (path.name if path else "").lower()
    if name.endswith((".heic", ".heif", ".hif")):
        return True
    if data and len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12].lower()
        return brand in {
            b"heic", b"heix", b"heif", b"mif1", b"msf1", b"heim", b"heis", b"hevc",
        }
    return False


def _heif_to_pil(source):
    from pillow_heif import open_heif

    hf = open_heif(source)
    if hasattr(hf, "to_pillow"):
        return hf.to_pillow()
    return Image.frombytes(hf.mode, hf.size, hf.data, "raw")


def _open_pil(data: bytes | None = None, path: Path | None = None) -> Image.Image:
    from PIL import ImageOps

    _ensure_heif()
    last_err: Exception | None = None
    try:
        if data is not None:
            img = Image.open(io.BytesIO(data))
        else:
            img = Image.open(path)
        img = ImageOps.exif_transpose(img)
        return img.convert("RGB")
    except Exception as e:
        last_err = e
    if data is not None or path is not None:
        try:
            src = io.BytesIO(data) if data is not None else path
            img = _heif_to_pil(src)
            img = ImageOps.exif_transpose(img)
            return img.convert("RGB")
        except Exception as e:
            last_err = e
    hint = ""
    if _looks_like_heic(data, path):
        hint = " HEIC needs pillow-heif (pip install pillow-heif) and an app restart."
    raise RuntimeError(f"Could not read image.{hint} ({last_err})") from last_err


def _to_jpeg_image(pil_img: Image.Image) -> Image.Image:
    buf = io.BytesIO()
    pil_img.convert("RGB").save(buf, format="JPEG", quality=92, optimize=True)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB")


def _clip():
    global _clip_model
    if _clip_model is not None:
        return _clip_model
    with _clip_lock:
        if _clip_model is None:
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as e:
                raise RuntimeError(
                    "CLIP search needs sentence-transformers. "
                    "Run: pip install sentence-transformers"
                ) from e
            _clip_model = SentenceTransformer(_CLIP_MODEL_NAME)
        return _clip_model


def embed(img: Image.Image) -> np.ndarray:
    v = _clip().encode(img.convert("RGB"))
    v = np.asarray(v, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    if n > 0:
        v = v / n
    return v


def _purchased_item_ids() -> set[int]:
    conn = ensure_schema()
    ids = {
        int(r["item_id"])
        for r in conn.execute(
            "SELECT DISTINCT item_id FROM order_items WHERE item_id IS NOT NULL"
        ).fetchall()
    }
    conn.close()
    return ids


def _local_image_files(item_id: int) -> list[Path]:
    d = Path(IMAGES_DIR) / str(int(item_id))
    if not d.is_dir():
        return []
    return [
        p
        for p in d.iterdir()
        if p.is_file() and p.suffix.lower() in _IMAGE_EXTS
    ]


def _ensure_item_vectors(item_id: int) -> list[dict]:
    files = _local_image_files(item_id)
    if not files:
        return []
    conn = ensure_schema()
    cached = {
        r["path"]: dict(r)
        for r in conn.execute(
            """
            SELECT path, mtime, size, clip_blob
            FROM order_image_phash WHERE item_id=?
            """,
            (int(item_id),),
        ).fetchall()
    }
    out: list[dict] = []
    now = _now()
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        key = str(p)
        prev = cached.get(key)
        blob = prev.get("clip_blob") if prev else None
        fresh = (
            prev
            and blob
            and abs(float(prev.get("mtime") or 0) - st.st_mtime) < 0.01
            and int(prev.get("size") or 0) == int(st.st_size)
        )
        if fresh:
            vec = np.frombuffer(blob, dtype=np.float32).copy()
            n = float(np.linalg.norm(vec))
            if n > 0:
                vec = vec / n
            out.append({"item_id": int(item_id), "path": key, "vec": vec})
            continue
        try:
            vec = embed(_to_jpeg_image(_open_pil(path=p)))
        except Exception:
            continue
        conn.execute(
            """
            INSERT INTO order_image_phash(item_id, path, mtime, size, clip_blob, updated_at)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(item_id, path) DO UPDATE SET
                mtime=excluded.mtime,
                size=excluded.size,
                clip_blob=excluded.clip_blob,
                updated_at=excluded.updated_at
            """,
            (int(item_id), key, st.st_mtime, int(st.st_size), vec.astype(np.float32).tobytes(), now),
        )
        out.append({"item_id": int(item_id), "path": key, "vec": vec})
    conn.commit()
    conn.close()
    return out


def search_purchased_items_by_image(
    image_bytes: bytes,
    *,
    limit: int = 24,
    min_score: float = 0.22,
) -> dict:
    """Compare a physical photo to local order pictures using CLIP cosine similarity."""
    if not image_bytes:
        return {"ok": False, "error": "No image data", "matches": [], "indexed": 0}

    try:
        q = embed(_to_jpeg_image(_open_pil(data=image_bytes)))
    except Exception as e:
        return {
            "ok": False,
            "error": f"Could not read image: {e}",
            "matches": [],
            "indexed": 0,
        }

    ids = sorted(_purchased_item_ids())
    gallery: list[tuple[int, int, str, np.ndarray]] = []
    indexed_ids: set[int] = set()
    for iid in ids:
        feats = _ensure_item_vectors(iid)
        if not feats:
            continue
        indexed_ids.add(iid)
        for feat in feats:
            gallery.append((len(gallery), iid, feat["path"], feat["vec"]))

    ranked = sorted(
        ((i, iid, path, float(q @ vec)) for i, iid, path, vec in gallery),
        key=lambda x: x[3],
        reverse=True,
    )

    lines, _total = list_order_items_db(limit=5000, offset=0)
    by_item: dict[int, list[dict]] = {}
    for ln in lines:
        try:
            iid = int(ln.get("item_id"))
        except (TypeError, ValueError):
            continue
        by_item.setdefault(iid, []).append(ln)

    best: dict[int, dict] = {}
    for _i, iid, path, score in ranked:
        if iid in best:
            continue
        item_lines = by_item.get(iid) or []
        primary = item_lines[0] if item_lines else {}
        img = primary.get("image_url") or ""
        if str(img).startswith("sgw:"):
            img = ""
        if not img and path:
            img = f"/api/media/items/{iid}/{Path(path).name}"
        best[iid] = {
            "item_id": iid,
            "score": round(score, 4),
            "percent": int(round(max(0.0, min(1.0, score)) * 100)),
            "path": path,
            "title": primary.get("title") or f"Item {iid}",
            "seller_name": primary.get("seller_name") or "",
            "order_id": primary.get("order_id"),
            "price": primary.get("price"),
            "line_total": primary.get("line_total"),
            "category": primary.get("category") or "",
            "sub_category": primary.get("sub_category") or "",
            "image_url": img,
            "url": primary.get("url") or f"https://shopgoodwill.com/item/{iid}",
            "orders": [
                {
                    "order_id": x.get("order_id"),
                    "order_date_est": x.get("order_date_est") or x.get("order_date"),
                    "price": x.get("price"),
                }
                for x in item_lines[:8]
            ],
        }

    kept = [m for m in best.values() if m["score"] >= min_score]
    if not kept:
        kept = list(best.values())[: min(8, limit)]
    kept = kept[: max(1, min(int(limit or 24), 50))]

    return {
        "ok": True,
        "method": "clip-ViT-B-32",
        "matches": kept,
        "count": len(kept),
        "purchased_items": len(ids),
        "indexed_with_photos": len(indexed_ids),
        "message": (
            f"{len(kept)} CLIP match(es) from {len(indexed_ids)} purchased item(s) with photos"
            if indexed_ids
            else "No local photos found for purchased items. Enrich order pictures first."
        ),
    }
