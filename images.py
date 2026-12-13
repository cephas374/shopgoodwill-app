"""Download and cache ShopGoodwill item photos locally."""
from __future__ import annotations

import hashlib
import mimetypes
import re
import threading
from pathlib import Path
from urllib.parse import urlparse

import requests

from config import IMAGES_DIR, ensure_images_dir

_dl_lock = threading.Lock()
_session: requests.Session | None = None

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _session_get() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        s.headers.update(
            {
                "User-Agent": _UA,
                "Referer": "https://shopgoodwill.com/",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
            }
        )
        try:
            from rate_limit import install_session_delay

            # Same global pace as buyer API so CDN pulls don't stampede
            install_session_delay(s)
        except Exception:
            pass
        _session = s
    return _session


def item_image_dir(item_id: int) -> Path:
    ensure_images_dir()
    d = IMAGES_DIR / str(int(item_id))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ext_from_url(url: str) -> str:
    path = urlparse(url).path
    m = re.search(r"\.(jpe?g|png|webp|gif|bmp)(?:$|\?)", path, re.I)
    if m:
        return "." + m.group(1).lower().replace("jpeg", "jpg")
    return ".jpg"


def _safe_stem(kind: str, index: int, url: str) -> str:
    h = hashlib.sha1(url.encode("utf-8", errors="replace")).hexdigest()[:10]
    return f"{kind}_{index:02d}_{h}"


def local_url(item_id: int, filename: str) -> str:
    return f"/api/media/items/{int(item_id)}/{filename}"


def download_one(item_id: int, url: str, kind: str, index: int) -> str | None:
    """
    Download one image to IMAGES_DIR/<item_id>/ (default F:\\ShopGoodwill\\SGW - Pictures).
    Returns local app URL path, or None on failure.
    """
    if not url or not str(url).startswith("http"):
        return None
    url = str(url).replace("\\", "/")
    d = item_image_dir(item_id)
    ext = _ext_from_url(url)
    stem = _safe_stem(kind, index, url)
    # reuse any existing file with same hash prefix
    for existing in d.glob(f"{stem}.*"):
        return local_url(item_id, existing.name)

    dest = d / f"{stem}{ext}"
    with _dl_lock:
        if dest.exists() and dest.stat().st_size > 0:
            return local_url(item_id, dest.name)
        # another extension?
        for existing in d.glob(f"{stem}.*"):
            return local_url(item_id, existing.name)
        try:
            res = _session_get().get(url, timeout=45)
            res.raise_for_status()
            ctype = (res.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype.startswith("image/"):
                guess = mimetypes.guess_extension(ctype) or ext
                if guess == ".jpe":
                    guess = ".jpg"
                if guess and guess != ext:
                    dest = d / f"{stem}{guess}"
            dest.write_bytes(res.content)
            return local_url(item_id, dest.name)
        except Exception:
            return None


def materialize_gallery(
    item_id: int,
    *,
    thumbnails: list[str] | None = None,
    images: list[str] | None = None,
    image_url: str | None = None,
) -> dict:
    """
    Download thumbs + full images for an item; return gallery dict with local URLs.
    Falls back to remote URLs if a download fails.
    """
    thumbs_in = list(thumbnails or [])
    fulls_in = list(images or [])
    if not fulls_in and image_url:
        fulls_in = [image_url]
    if not thumbs_in and fulls_in:
        thumbs_in = list(fulls_in)
    if not fulls_in and thumbs_in:
        fulls_in = list(thumbs_in)

    local_thumbs: list[str] = []
    local_fulls: list[str] = []

    for i, u in enumerate(thumbs_in, start=1):
        loc = download_one(item_id, u, "thumb", i)
        local_thumbs.append(loc or u)

    for i, u in enumerate(fulls_in, start=1):
        loc = download_one(item_id, u, "full", i)
        local_fulls.append(loc or u)

    primary = (
        (local_thumbs[0] if local_thumbs else "")
        or (local_fulls[0] if local_fulls else "")
        or (image_url or "")
    )
    return {
        "thumbnails": local_thumbs,
        "images": local_fulls,
        "image_url": primary,
        "image_count": len(local_fulls) or len(local_thumbs),
        "local": True,
    }


def resolve_media_file(item_id: int, filename: str) -> Path | None:
    """Safe path lookup under IMAGES_DIR/<item_id>/filename."""
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        return None
    # App-downloaded names, plus other simple image files in the item folder
    if not re.fullmatch(
        r"(?:(?:thumb|full)_\d{2}_[a-f0-9]{10}|[A-Za-z0-9._-]{1,180})"
        r"\.(?:jpe?g|png|webp|gif|bmp)",
        filename,
        re.I,
    ):
        return None
    path = (item_image_dir(item_id) / filename).resolve()
    root = item_image_dir(item_id).resolve()
    if not str(path).startswith(str(root)):
        return None
    if path.is_file() and path.stat().st_size > 0:
        return path
    return None
