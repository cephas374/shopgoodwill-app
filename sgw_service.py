"""Thin service layer over shopgoodwill-scripts Shopgoodwill client."""
from __future__ import annotations

import json
import re
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import (
    DISPLAY_TZ,
    ITEM_PIPELINE_CONCURRENCY,
    ITEM_PIPELINE_STAGGER_SEC,
    NORTH_GEORGIA_SELLER_ID,
    NORTH_GEORGIA_SELLER_MARKERS,
    SCRIPTS_DIR,
    SGW_SHIP_ZIP,
    auth_info_from_env_or_config,
    load_legacy_config,
)

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import shopgoodwill  # noqa: E402

_lock = threading.Lock()
_client: shopgoodwill.Shopgoodwill | None = None
_client_error: str | None = None

EST = ZoneInfo(DISPLAY_TZ)
UTC = ZoneInfo("UTC")


def get_client(force: bool = False) -> shopgoodwill.Shopgoodwill:
    global _client, _client_error
    with _lock:
        if _client is not None and not force:
            return _client
        auth = auth_info_from_env_or_config()
        if not auth:
            _client_error = (
                "No ShopGoodwill credentials. Set SHOPGOODWILL_USERNAME/PASSWORD "
                "in Shopgoodwill/.env or fill auth_info in shopgoodwill-scripts-main/config.json"
            )
            raise RuntimeError(_client_error)
        try:
            _client = shopgoodwill.Shopgoodwill(auth)
            try:
                from rate_limit import install_session_delay

                install_session_delay(_client.shopgoodwill_session)
            except Exception:
                pass
            _client_error = None
            return _client
        except Exception as e:
            _client = None
            _client_error = str(e)
            raise


def client_status() -> dict:
    auth = auth_info_from_env_or_config()
    from rate_limit import sgw_request_delay_sec

    return {
        "configured": auth is not None,
        "logged_in": bool(_client and getattr(_client, "logged_in", False)),
        "error": _client_error,
        "request_delay_sec": sgw_request_delay_sec(),
        "display_tz": DISPLAY_TZ,
        "display_tz_label": "Eastern Time (ET / EST-EDT)",
    }


def parse_sgw_end_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    client = shopgoodwill.Shopgoodwill()  # no auth needed for timestamp helper
    try:
        # Returns UTC-aware datetime
        return client.convert_timestamp_to_datetime(str(raw))
    except Exception:
        pass
    # Fallback ISO
    try:
        s = str(raw).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("America/Los_Angeles"))
        return dt.astimezone(UTC)
    except Exception:
        return None


def to_eastern(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(EST)


def format_est(dt: datetime | None) -> str | None:
    et = to_eastern(dt)
    if et is None:
        return None
    # e.g. 2026-07-15 8:01:00 PM ET
    return et.strftime("%Y-%m-%d %I:%M:%S %p ET")


def seconds_until(dt: datetime | None) -> int | None:
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int((dt.astimezone(UTC) - now).total_seconds())


def parse_note_fields(note: str | None) -> dict:
    """Parse favorite note JSON for max_bid / max_total / fee snapshot."""
    out: dict = {
        "max_bid": None,
        "max_total": None,
        "shipping_cost": None,
        "handling_cost": None,
    }
    if not note:
        return out
    note = str(note).strip()
    if not note:
        return out
    try:
        data = json.loads(note)
        if isinstance(data, dict):
            if data.get("max_bid") is not None:
                out["max_bid"] = float(data["max_bid"])
            if data.get("max_total") is not None:
                out["max_total"] = float(data["max_total"])
            if data.get("shipping") is not None:
                out["shipping_cost"] = float(data["shipping"])
            if data.get("shipping_cost") is not None:
                out["shipping_cost"] = float(data["shipping_cost"])
            if data.get("handling") is not None:
                out["handling_cost"] = float(data["handling"])
            if data.get("handling_cost") is not None:
                out["handling_cost"] = float(data["handling_cost"])
            return out
    except Exception:
        pass
    m = re.search(r"max_bid[\"']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", note, re.I)
    if m:
        try:
            out["max_bid"] = float(m.group(1))
        except ValueError:
            pass
    return out


def parse_max_bid_from_note(note: str | None) -> float | None:
    return parse_note_fields(note).get("max_bid")


def is_north_georgia_seller(seller_name: str | None) -> bool:
    s = (seller_name or "").strip().lower()
    if not s:
        return False
    return any(m in s for m in NORTH_GEORGIA_SELLER_MARKERS)


def is_pickup_only(item: dict | None) -> bool:
    """True if listing cannot be shipped (pickup only)."""
    if not item:
        return False
    for key in (
        "pickupOnly",
        "storePickupOnly",
        "pickup_only",
        "store_pickup_only",
        "searchPickupOnly",
    ):
        v = item.get(key)
        if v is True or v == 1 or str(v).lower() in ("true", "1", "yes"):
            return True
    # shipping flag used by some SGW payloads: 0/1/2 — treat unknown carefully
    # pickup-only often pairs with shippingPrice 0 and shipping==0 in detail
    if item.get("shipping") == 0 and item.get("pickupOnly") is True:
        return True
    return False


def allow_item_for_seller_policy(row: dict) -> bool:
    """
    Drop pickup-only items unless seller is Goodwill of North Georgia.
    If pickup status is unknown, keep the item (caller should enrich when possible).
    """
    pickup = row.get("pickup_only")
    if pickup is None:
        # Try raw detail fields if present
        raw = row.get("raw") if isinstance(row.get("raw"), dict) else {}
        if is_pickup_only(row) or is_pickup_only(raw):
            pickup = True
        else:
            return True  # unknown → keep
    if not pickup:
        return True
    return is_north_georgia_seller(row.get("seller") or row.get("seller_name"))


def filter_pickup_policy(rows: list[dict]) -> list[dict]:
    """Exclude non–North-Georgia pickup-only listings."""
    return [r for r in rows if allow_item_for_seller_policy(r)]


def _to_float(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def compute_fees(
    *,
    seller_name: str | None,
    handling_price: float | None = None,
    shipping_price: float | None = None,
    default_shipping_price: float | None = None,
    allow_shipping_calc: bool = False,
    item_id: int | None = None,
    client: shopgoodwill.Shopgoodwill | None = None,
    zip_code: str | None = None,
) -> dict:
    """
    Resolve handling + shipping costs.
    Rule: Goodwill of North Georgia => shipping always $0.
    Other sellers: use sgw.get_item_shipping_estimate(item_id, zip) when
    allow_shipping_calc and item_id are set (ZIP from SHOPGOODWILL_ZIP).
    """
    handling = _to_float(handling_price) or 0.0
    listed_ship = _to_float(shipping_price)
    if listed_ship is None:
        listed_ship = _to_float(default_shipping_price)
    ship = listed_ship
    rule = "listed"
    zip_use = (zip_code or SGW_SHIP_ZIP or "").strip()

    if is_north_georgia_seller(seller_name):
        ship = 0.0
        rule = "north_georgia_free"
    else:
        # Non–North Georgia: prefer live shipping estimate to your ZIP (SHOPGOODWILL_ZIP)
        if allow_shipping_calc and item_id:
            try:
                cl = client or get_client()
                est = cl.get_item_shipping_estimate(int(item_id), zip_use)
                if est is not None:
                    ship = float(est)
                    rule = "estimated"
            except Exception:
                pass
        if ship is None:
            ship = 0.0
            rule = "unknown_zero"

    return {
        "handling_cost": round(float(handling), 2),
        "shipping_cost": round(float(ship), 2),
        "shipping_rule": rule,
        "fees_total": round(float(handling) + float(ship or 0), 2),
        "ship_zip": zip_use,
    }


def max_bid_from_total(
    max_total: float,
    shipping_cost: float = 0.0,
    handling_cost: float = 0.0,
) -> float:
    """
    Max auction bid such that bid + shipping + handling <= max_total.
    Floors at $0.01.
    """
    try:
        mt = float(max_total)
        fees = float(shipping_cost or 0) + float(handling_cost or 0)
        bid = mt - fees
    except (TypeError, ValueError):
        bid = 0.01
    return round(max(0.01, bid), 2)


def build_max_note(
    *,
    max_bid: float,
    max_total: float | None = None,
    shipping_cost: float | None = None,
    handling_cost: float | None = None,
) -> str:
    data: dict = {"max_bid": round(float(max_bid), 2)}
    if max_total is not None:
        data["max_total"] = round(float(max_total), 2)
    if shipping_cost is not None:
        data["shipping"] = round(float(shipping_cost), 2)
    if handling_cost is not None:
        data["handling"] = round(float(handling_cost), 2)
    return json.dumps(data)


def _end_time_field(item: dict) -> str | None:
    for key in (
        "endTime",
        "end_time",
        "auctionEndTime",
        "endDate",
        "endDateTime",
        "remainingTime",
        "ends",
    ):
        if item.get(key):
            return str(item[key])
    return None


def fix_sgw_image_url(url: str | None) -> str:
    """Normalize SGW CDN URLs (often use Windows-style backslashes)."""
    if not url:
        return ""
    u = str(url).strip().replace("\\", "/")
    if u.startswith("//"):
        u = "https:" + u
    return u


def build_image_urls(image_server: str | None, path_string: str | None) -> list[str]:
    """
    Build full image URLs from SGW imageServer + semicolon-separated paths.

    This is what the website feeds ngx-gallery / ngx-gallery-thumbnails:
      thumbnailUrlString -> thumbs
      imageUrlString     -> full-size images
    """
    if not path_string:
        return []
    base = (
        fix_sgw_image_url(
            image_server or "https://shopgoodwillimages.azureedge.net/production/"
        ).rstrip("/")
        + "/"
    )
    out: list[str] = []
    seen: set[str] = set()
    for part in str(path_string).split(";"):
        p = part.strip().replace("\\", "/").lstrip("/")
        if not p:
            continue
        if p.startswith("http://") or p.startswith("https://"):
            u = fix_sgw_image_url(p)
        else:
            u = base + p
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def extract_gallery(item: dict) -> dict:
    """
    Return {thumbnails, images, image_url} from a listing or item-detail dict.

    Prefer thumbnailUrlString (ngx-gallery-thumbnails) for thumbs and
    imageUrlString for full-size; fall back to single imageURL.
    """
    server = item.get("imageServer") or item.get("image_server")
    thumbs = build_image_urls(server, item.get("thumbnailUrlString"))
    fulls = build_image_urls(server, item.get("imageUrlString"))

    single = fix_sgw_image_url(
        item.get("imageURL")
        or item.get("imageUrl")
        or item.get("fullImageURL")
        or item.get("thumbnail")
        or ""
    )
    if single:
        if not thumbs:
            thumbs = [single]
        if not fulls:
            fulls = [single]

    if not fulls and thumbs:
        fulls = list(thumbs)
    if not thumbs and fulls:
        thumbs = list(fulls)

    primary = (thumbs[0] if thumbs else "") or (fulls[0] if fulls else "") or single
    return {
        "thumbnails": thumbs,
        "images": fulls,
        "image_url": primary,
        "image_count": len(fulls) or len(thumbs),
    }


# Cache full gallery by item_id to avoid re-hitting detail API
_image_cache: dict[int, dict] = {}
_image_cache_lock = threading.Lock()


def fetch_item_gallery(
    item_id: int,
    client: shopgoodwill.Shopgoodwill | None = None,
    *,
    download: bool = True,
) -> dict:
    """
    Load ngx-gallery image lists from item detail API.
    When download=True, save files under IMAGES_DIR/<item_id>/
    (default <data dir>/images) and rewrite URLs to /api/media/items/...
    """
    iid = int(item_id)
    with _image_cache_lock:
        cached = _image_cache.get(iid)
        if cached and (not download or cached.get("local")):
            return cached

    client = client or get_client()
    detail = client.get_item_info(iid)
    if isinstance(detail, dict) and isinstance(detail.get("data"), dict):
        detail = {**detail, **detail["data"]}
    gal = extract_gallery(detail if isinstance(detail, dict) else {})

    if download and (gal.get("images") or gal.get("thumbnails") or gal.get("image_url")):
        try:
            from images import materialize_gallery

            gal = materialize_gallery(
                iid,
                thumbnails=gal.get("thumbnails"),
                images=gal.get("images"),
                image_url=gal.get("image_url"),
            )
        except Exception:
            # keep remote URLs if download fails
            pass

    with _image_cache_lock:
        _image_cache[iid] = gal
    return gal


def sort_items_recent_first(rows: list[dict]) -> list[dict]:
    """
    Newest listings first (for saved-query 'recent ones first').
    Prefer start_time / first_seen, then end_time farthest out, then item_id.
    """
    def _ts(r: dict) -> float:
        for key in (
            "start_time_utc",
            "start_time",
            "first_seen_at",
            "end_time_utc",
            "end_time_raw",
            "end_time",
        ):
            raw = r.get(key)
            if not raw:
                continue
            try:
                s = str(raw).replace("Z", "+00:00")
                # strip space form
                if " " in s and "T" not in s:
                    s = s.replace(" ", "T", 1)
                dt = datetime.fromisoformat(s[:26])
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
        # fall back: farther end = more remaining = newer-ish listing
        secs = r.get("seconds_remaining")
        try:
            return float(secs) if secs is not None else -1.0
        except (TypeError, ValueError):
            return -1.0

    return sorted(
        list(rows or []),
        key=lambda r: (
            -_ts(r),
            -(int(r.get("item_id") or 0)),
        ),
    )


def filter_items_ending_within_days(rows: list[dict], days: int) -> list[dict]:
    """Keep open items whose end time is within the next `days` days."""
    days_i = max(1, min(int(days or 1), 90))
    limit = days_i * 86400
    out: list[dict] = []
    for r in rows or []:
        secs = r.get("seconds_remaining")
        if secs is None:
            # unknown end — keep (user can still review)
            out.append(r)
            continue
        try:
            s = float(secs)
        except (TypeError, ValueError):
            out.append(r)
            continue
        if 0 <= s <= limit:
            out.append(r)
    return out


def sort_items_by_end_time_asc(rows: list[dict]) -> list[dict]:
    """
    Earliest auction end first; missing end times last.
    Uses end_time_utc, then end_time_raw / end_time, then item_id.
    """
    def _key(r: dict):
        end = (
            r.get("end_time_utc")
            or r.get("end_time_raw")
            or r.get("end_time")
            or ""
        )
        end_s = str(end).strip()
        # empty end → sort last
        missing = 0 if end_s else 1
        try:
            iid = int(r.get("item_id") or 0)
        except (TypeError, ValueError):
            iid = 0
        return (missing, end_s, iid)

    return sorted(list(rows or []), key=_key)


def enrich_rows_with_galleries(rows: list[dict], *, max_workers: int = 1) -> list[dict]:
    """
    For each row missing multi-image gallery, fetch item detail and attach
    galleries one item at a time (earliest end time first).
    """
    if not rows:
        return rows
    # Process earliest-ending first
    ordered = sort_items_by_end_time_asc(rows)
    client = get_client()
    by_id: dict[int, dict] = {}
    for r in ordered:
        if not r.get("item_id"):
            continue
        if (r.get("image_count") or 0) > 1:
            continue
        try:
            iid = int(r["item_id"])
            gal = fetch_item_gallery(iid, client=client)
            if gal:
                by_id[iid] = gal
        except Exception:
            continue

    for r in rows:
        if not r.get("item_id"):
            continue
        gal = by_id.get(int(r["item_id"]))
        if not gal:
            continue
        if gal.get("thumbnails"):
            r["thumbnails"] = gal["thumbnails"]
        if gal.get("images"):
            r["images"] = gal["images"]
        if gal.get("image_url"):
            r["image_url"] = gal["image_url"]
        r["image_count"] = gal.get("image_count") or len(r.get("images") or [])
    return rows


def normalize_listing(item: dict, *, source: str = "") -> dict:
    """Normalize SGW favorite / search item for the UI."""
    item_id = item.get("itemId") or item.get("itemID") or item.get("id")
    try:
        item_id_i = int(item_id) if item_id is not None else None
    except (TypeError, ValueError):
        item_id_i = None

    raw_end = _end_time_field(item)
    end_utc = parse_sgw_end_time(raw_end)
    note = item.get("notes") or item.get("note") or ""
    note_fields = parse_note_fields(note)
    max_bid = note_fields.get("max_bid")
    max_total = note_fields.get("max_total")
    # favorites sometimes expose maxBid field
    if max_bid is None and item.get("maxBid") not in (None, "", 0, 0.0):
        max_bid = _to_float(item.get("maxBid"))

    price = (
        item.get("currentPrice")
        or item.get("currentBid")
        or item.get("currentBidAmount")
        or item.get("highBid")
        or item.get("highestBid")
        or item.get("price")
        or item.get("minimumBid")
        or item.get("bidAmount")
        or item.get("nextMinimumBid")
    )
    price_f = _to_float(price)

    title = (
        item.get("title")
        or item.get("itemTitle")
        or item.get("description")
        or "(untitled)"
    )
    gal = extract_gallery(item)

    seller = (
        item.get("sellerName")
        or item.get("sellerCompanyName")
        or item.get("seller")
        or item.get("location")
        or ""
    )
    seller_id = item.get("sellerId") or item.get("sellerID")
    category_id = item.get("categoryId") or item.get("category_id")
    category_name = item.get("categoryName") or item.get("catFullName") or item.get("category")

    # Fees from detail fields if present (may be refined by enrich_item_fees)
    handling = _to_float(item.get("handlingPrice") or item.get("handling_cost"))
    if handling is None:
        handling = note_fields.get("handling_cost")
    shipping = _to_float(item.get("shippingPrice") or item.get("shipping_cost"))
    if shipping is None:
        shipping = _to_float(item.get("defaultShippingPrice"))
    if shipping is None:
        shipping = note_fields.get("shipping_cost")

    fees = compute_fees(
        seller_name=seller,
        handling_price=handling if handling is not None else 0.0,
        shipping_price=shipping,
        default_shipping_price=_to_float(item.get("defaultShippingPrice")),
        allow_shipping_calc=False,  # expensive; enrich later when needed
        item_id=item_id_i,
    )
    # If detail already had non-zero ship, keep unless North GA
    if is_north_georgia_seller(seller):
        fees["shipping_cost"] = 0.0
        fees["shipping_rule"] = "north_georgia_free"
        fees["fees_total"] = round(fees["handling_cost"], 2)
    elif shipping is not None and shipping > 0 and fees["shipping_rule"] != "north_georgia_free":
        fees["shipping_cost"] = round(float(shipping), 2)
        fees["fees_total"] = round(fees["handling_cost"] + fees["shipping_cost"], 2)
        fees["shipping_rule"] = "listed"

    total_est = None
    if price_f is not None:
        total_est = round(price_f + fees["fees_total"], 2)

    pickup_only = is_pickup_only(item)

    # Listing text (often HTML from ItemDetail); not the same as title
    description = (
        item.get("description")
        or item.get("itemDescription")
        or item.get("longDescription")
        or item.get("itemDesc")
        or ""
    )
    if isinstance(description, str):
        description = description.strip()
    else:
        description = ""

    secs = seconds_until(end_utc)
    return {
        "item_id": item_id_i,
        "title": title,
        "description": description,
        "current_price": price_f,
        "num_bids": item.get("numBids") or item.get("bidCount") or item.get("numberOfBids"),
        "seller": seller,
        "seller_id": seller_id,
        "category_id": int(category_id) if category_id not in (None, "") else None,
        "category_name": category_name,
        "image_url": gal["image_url"],
        "thumbnails": gal["thumbnails"],
        "images": gal["images"],
        "image_count": gal["image_count"],
        "note": note,
        "max_bid": max_bid,
        "max_total": max_total,
        "handling_cost": fees["handling_cost"],
        "shipping_cost": fees["shipping_cost"],
        "shipping_rule": fees["shipping_rule"],
        "fees_total": fees["fees_total"],
        "total_est": total_est,
        "pickup_only": pickup_only,
        "watchlist_id": item.get("watchlistId"),
        "quantity_won": item.get("quantityWon"),
        "end_time_raw": raw_end,
        "end_time_utc": end_utc.isoformat() if end_utc else None,
        "end_time_est": format_est(end_utc),
        "seconds_remaining": secs,
        "ending_soon": secs is not None and 0 <= secs <= 1800,  # within 30 minutes
        "ended": secs is not None and secs < 0,
        "url": f"https://shopgoodwill.com/item/{item_id_i}" if item_id_i else None,
        "source": source,
        "is_favorite": source == "favorite",
        "raw": item,
    }


def enrich_item_fees(
    row: dict,
    client: shopgoodwill.Shopgoodwill | None = None,
    *,
    estimate_shipping: bool = True,
    download_images: bool = True,
) -> dict:
    """
    Fetch detail for accurate handling/shipping; apply North GA rule.
    Non–North Georgia sellers: always call
      get_item_shipping_estimate(item_id, SGW_SHIP_ZIP)
    when estimate_shipping is True (default).
    """
    if not row.get("item_id"):
        return row
    try:
        cl = client or get_client()
        detail = cl.get_item_info(int(row["item_id"]))
        if isinstance(detail, dict) and isinstance(detail.get("data"), dict):
            detail = {**detail, **detail["data"]}
        seller = (
            detail.get("sellerCompanyName")
            or detail.get("sellerName")
            or row.get("seller")
            or ""
        )
        row["seller"] = seller
        if detail.get("sellerId") is not None:
            row["seller_id"] = detail.get("sellerId")
        if detail.get("categoryId") is not None:
            row["category_id"] = detail.get("categoryId")
        if detail.get("categoryName") or detail.get("catFullName"):
            row["category_name"] = detail.get("categoryName") or detail.get("catFullName")

        # Live price / end time from detail
        price = _to_float(
            detail.get("currentPrice")
            or detail.get("price")
            or detail.get("minimumBid")
        )
        if price is not None:
            row["current_price"] = price
        if detail.get("numBids") is not None or detail.get("numberOfBids") is not None:
            row["num_bids"] = detail.get("numBids") or detail.get("numberOfBids")
        raw_end = _end_time_field(detail)
        if raw_end:
            end_utc = parse_sgw_end_time(raw_end)
            row["end_time_raw"] = raw_end
            row["end_time_utc"] = end_utc.isoformat() if end_utc else row.get("end_time_utc")
            row["end_time_est"] = format_est(end_utc) if end_utc else row.get("end_time_est")
            secs = seconds_until(end_utc)
            row["seconds_remaining"] = secs
            row["ending_soon"] = secs is not None and 0 <= secs <= 1800
            row["ended"] = secs is not None and secs < 0

        row["pickup_only"] = is_pickup_only(detail)
        # Non-NG: always use get_item_shipping_estimate(itemId, SGW_SHIP_ZIP) when estimating
        use_estimate = bool(estimate_shipping) and not (
            row["pickup_only"] and not is_north_georgia_seller(seller)
        )
        # Pickup-only non-NG is filtered later; still try listed fees
        fees = compute_fees(
            seller_name=seller,
            handling_price=_to_float(detail.get("handlingPrice")),
            shipping_price=_to_float(detail.get("shippingPrice")),
            default_shipping_price=_to_float(detail.get("defaultShippingPrice")),
            allow_shipping_calc=use_estimate and not row["pickup_only"],
            item_id=int(row["item_id"]),
            client=cl,
            zip_code=SGW_SHIP_ZIP,
        )
        if row["pickup_only"] and is_north_georgia_seller(seller):
            fees["shipping_cost"] = 0.0
            fees["shipping_rule"] = "north_georgia_pickup"
            fees["fees_total"] = round(fees["handling_cost"], 2)
        row["handling_cost"] = fees["handling_cost"]
        row["shipping_cost"] = fees["shipping_cost"]
        row["shipping_rule"] = fees["shipping_rule"]
        row["fees_total"] = fees["fees_total"]
        row["ship_zip"] = fees.get("ship_zip") or SGW_SHIP_ZIP
        if row.get("current_price") is not None:
            row["total_est"] = round(float(row["current_price"]) + fees["fees_total"], 2)
        # Gallery: reuse local cache or download from SGW for faster reloads
        if download_images:
            gal = extract_gallery(detail)
            iid = int(row["item_id"])
            local = _gallery_from_local_disk(iid)
            if local.get("image_count"):
                gal = local
            elif gal.get("images") or gal.get("thumbnails") or gal.get("image_url"):
                if not _is_placeholder_image(gal.get("image_url")):
                    try:
                        from images import materialize_gallery

                        gal = materialize_gallery(
                            iid,
                            thumbnails=gal.get("thumbnails"),
                            images=gal.get("images"),
                            image_url=gal.get("image_url"),
                        )
                    except Exception:
                        pass
            if gal.get("image_url") and not _is_placeholder_image(gal.get("image_url")):
                row["image_url"] = gal["image_url"]
                row["thumbnails"] = gal.get("thumbnails") or []
                row["images"] = gal.get("images") or []
                row["image_count"] = gal.get("image_count") or len(row["images"])
        # Prefer detail title when search title is empty
        if detail.get("title") and not (row.get("title") or "").strip():
            row["title"] = detail.get("title")
        if detail.get("description") and not row.get("description"):
            row["description"] = detail.get("description")
    except Exception:
        pass
    return row


def refresh_items_live(
    item_ids: list[int],
    *,
    estimate_shipping: bool = True,
    download_images: bool = False,
) -> list[dict]:
    """
    Lightweight live refresh via shopgoodwill.get_item_bid_info (ShowBidModal).
    Faster than full item detail — price, end time, seller, title.
    Non-NG shipping: get_item_shipping_estimate(itemId, SGW_SHIP_ZIP).
    Used when auctions are within 30 minutes of ending.
    """
    from db import ensure_schema, upsert_items

    client = get_client()
    out: list[dict] = []

    # Optional existing rows for max_bid / images we already have
    existing_by_id: dict[int, dict] = {}
    try:
        conn = ensure_schema()
        for raw_id in item_ids:
            try:
                iid = int(raw_id)
            except (TypeError, ValueError):
                continue
            r = conn.execute(
                "SELECT * FROM items WHERE item_id=?", (iid,)
            ).fetchone()
            if r:
                existing_by_id[iid] = dict(r)
        conn.close()
    except Exception:
        existing_by_id = {}

    for iid in item_ids:
        try:
            iid = int(iid)
            bid_info = client.get_item_bid_info(iid)
            if not isinstance(bid_info, dict):
                continue
            # Flatten nested data if present
            if isinstance(bid_info.get("data"), dict):
                merged = {**bid_info, **bid_info["data"]}
            else:
                merged = dict(bid_info)
            merged.setdefault("itemId", iid)

            # Map bid-modal image paths into gallery-friendly fields
            server = (
                merged.get("azureServerPath")
                or merged.get("imageServer")
                or "https://shopgoodwillimages.azureedge.net/production/"
            )
            full_path = merged.get("azureFilePath") or merged.get("imageURL")
            thumb_path = merged.get("thumbFilePath") or merged.get("thumbnail")
            if full_path and not str(full_path).startswith("http"):
                merged["imageURL"] = fix_sgw_image_url(
                    str(server).rstrip("/").replace("\\", "/")
                    + "/"
                    + str(full_path).lstrip("/\\").replace("\\", "/")
                )
            if thumb_path and not str(thumb_path).startswith("http"):
                merged["thumbnail"] = fix_sgw_image_url(
                    str(server).rstrip("/").replace("\\", "/")
                    + "/"
                    + str(thumb_path).lstrip("/\\").replace("\\", "/")
                )

            row = normalize_listing(merged, source="bid_info")
            row["item_id"] = iid

            # Preserve bid / favorite flags from local cache
            prev = existing_by_id.get(iid) or {}
            if row.get("max_bid") is None and prev.get("max_bid") is not None:
                row["max_bid"] = prev.get("max_bid")
            if row.get("max_total") is None and prev.get("max_total") is not None:
                row["max_total"] = prev.get("max_total")
            if prev.get("is_favorite"):
                row["is_favorite"] = True
            if prev.get("note") and not row.get("note"):
                row["note"] = prev.get("note")

            # Shipping: NG free; others use get_item_shipping_estimate(itemId, SGW_SHIP_ZIP)
            seller = row.get("seller") or merged.get("sellerCompanyName") or ""
            handling = _to_float(merged.get("handlingPrice") or prev.get("handling_cost")) or 0.0
            listed_ship = _to_float(
                merged.get("shippingPrice")
                or merged.get("defaultShippingPrice")
                or prev.get("shipping_cost")
            )
            fees = compute_fees(
                seller_name=seller,
                handling_price=handling,
                shipping_price=listed_ship,
                default_shipping_price=listed_ship,
                allow_shipping_calc=bool(estimate_shipping)
                and not bool(row.get("pickup_only")),
                item_id=iid,
                client=client,
                zip_code=SGW_SHIP_ZIP,
            )
            if row.get("pickup_only") and is_north_georgia_seller(seller):
                fees["shipping_cost"] = 0.0
                fees["shipping_rule"] = "north_georgia_pickup"
                fees["fees_total"] = round(fees["handling_cost"], 2)
            row["handling_cost"] = fees["handling_cost"]
            row["shipping_cost"] = fees["shipping_cost"]
            row["shipping_rule"] = fees["shipping_rule"]
            row["fees_total"] = fees["fees_total"]
            row["ship_zip"] = fees.get("ship_zip") or SGW_SHIP_ZIP
            if row.get("current_price") is not None:
                row["total_est"] = round(
                    float(row["current_price"]) + float(fees["fees_total"] or 0), 2
                )

            # Prefer existing local gallery if we skip re-download
            if download_images:
                gal = extract_gallery(merged)
                local = _gallery_from_local_disk(iid)
                if local.get("image_count"):
                    gal = local
                elif gal.get("image_url") and not _is_placeholder_image(gal.get("image_url")):
                    try:
                        from images import materialize_gallery

                        gal = materialize_gallery(
                            iid,
                            thumbnails=gal.get("thumbnails"),
                            images=gal.get("images"),
                            image_url=gal.get("image_url"),
                        )
                    except Exception:
                        pass
                if gal.get("image_url") and not _is_placeholder_image(gal.get("image_url")):
                    row["image_url"] = gal["image_url"]
                    row["thumbnails"] = gal.get("thumbnails") or []
                    row["images"] = gal.get("images") or []
                    row["image_count"] = gal.get("image_count") or 0
            else:
                # Keep prior local images if bid_info has none
                if not row.get("image_url") and prev.get("image_url"):
                    prev_img = prev.get("image_url") or ""
                    if prev_img and not str(prev_img).startswith("sgw:"):
                        row["image_url"] = prev_img
                        try:
                            import json as _json

                            row["thumbnails"] = _json.loads(prev.get("thumbnails_json") or "[]")
                            row["images"] = _json.loads(prev.get("images_json") or "[]")
                        except Exception:
                            pass

            out.append(row)
            try:
                upsert_items([row])
            except Exception:
                pass
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Background image downloads (after full item data is saved)
# ---------------------------------------------------------------------------
_image_pool_lock = threading.Lock()
_image_pool = None  # ThreadPoolExecutor
_image_start_lock = threading.Lock()
_image_last_start_mono = 0.0
_image_pending: set[int] = set()
_image_done_callbacks: list = []  # optional job hooks


def _get_image_pool():
    global _image_pool
    with _image_pool_lock:
        if _image_pool is None:
            from concurrent.futures import ThreadPoolExecutor

            n = max(1, min(int(ITEM_PIPELINE_CONCURRENCY or 10), 10))
            _image_pool = ThreadPoolExecutor(
                max_workers=n, thread_name_prefix="sgw-img"
            )
        return _image_pool


def _stagger_image_start(delay: float | None = None) -> None:
    """Ensure ~0.5s between starting image jobs (and item pipeline starts)."""
    import time as _time

    global _image_last_start_mono
    d = ITEM_PIPELINE_STAGGER_SEC if delay is None else float(delay)
    if d <= 0:
        return
    with _image_start_lock:
        now = _time.monotonic()
        wait = d - (now - _image_last_start_mono)
        if wait > 0:
            _time.sleep(wait)
        _image_last_start_mono = _time.monotonic()


def schedule_background_images(
    item_id: int,
    *,
    client: shopgoodwill.Shopgoodwill | None = None,
    on_done=None,
) -> bool:
    """
    Queue full gallery download for an item after data is already saved.
    Returns False if already queued/running for this item_id.
    """
    iid = int(item_id)
    with _image_pool_lock:
        if iid in _image_pending:
            return False
        _image_pending.add(iid)

    def _work():
        gal: dict = {}
        try:
            _stagger_image_start()
            cl = client or get_client()
            gal = fetch_item_gallery(iid, client=cl, download=True)
            if gal.get("image_url") and not _is_placeholder_image(gal.get("image_url")):
                from db import ensure_schema, _j, _now

                conn = ensure_schema()
                # Patch images only — do not wipe title/price/etc.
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
                        iid,
                    ),
                )
                conn.commit()
                conn.close()
            if on_done:
                try:
                    on_done(iid, gal)
                except Exception:
                    pass
        except Exception:
            if on_done:
                try:
                    on_done(iid, gal or {})
                except Exception:
                    pass
        finally:
            with _image_pool_lock:
                _image_pending.discard(iid)

    _get_image_pool().submit(_work)
    return True


def process_item_first_time(
    row: dict,
    *,
    client: shopgoodwill.Shopgoodwill | None = None,
    estimate_shipping: bool = True,
    background_images: bool = True,
    on_images_done=None,
) -> dict:
    """
    First-time item load:
      1) Get ALL data (detail + shipping estimate) and save immediately
      2) Queue image downloads in the background (multi-worker pool)
    """
    from db import upsert_items

    seed = dict(row)
    # Keep existing max bid/total/note so enrich/upsert cannot drop them
    try:
        iid0 = int(seed.get("item_id"))
        from db import ensure_schema as _es

        conn0 = _es()
        prev = conn0.execute(
            "SELECT max_bid, max_total, note FROM items WHERE item_id=?",
            (iid0,),
        ).fetchone()
        conn0.close()
        if prev:
            if seed.get("max_bid") is None and prev["max_bid"] is not None:
                seed["max_bid"] = prev["max_bid"]
            if seed.get("max_total") is None and prev["max_total"] is not None:
                seed["max_total"] = prev["max_total"]
            if not (seed.get("note") or "").strip() and prev["note"]:
                seed["note"] = prev["note"]
    except Exception:
        pass
    cl = client or get_client()
    enriched = enrich_item_fees(
        seed,
        client=cl,
        estimate_shipping=estimate_shipping,
        download_images=False,  # data first
    )
    if seed.get("max_bid") is not None and enriched.get("max_bid") is None:
        enriched["max_bid"] = seed["max_bid"]
    if seed.get("max_total") is not None and enriched.get("max_total") is None:
        enriched["max_total"] = seed["max_total"]
    if (seed.get("note") or "").strip() and not (enriched.get("note") or "").strip():
        enriched["note"] = seed["note"]
    # Prefer any existing local images for immediate UI
    iid = enriched.get("item_id") or row.get("item_id")
    if iid is not None:
        local = _gallery_from_local_disk(int(iid))
        if local.get("image_count"):
            enriched["image_url"] = local.get("image_url")
            enriched["thumbnails"] = local.get("thumbnails") or []
            enriched["images"] = local.get("images") or []
            enriched["image_count"] = local.get("image_count") or 0
        else:
            enriched["images_pending"] = True
    try:
        if enriched.get("item_id"):
            upsert_items([enriched])
    except Exception:
        pass

    if background_images and iid is not None:
        # Need full gallery from detail — fetch_item_gallery hits detail again;
        # acceptable for background. Mark pending for UI.
        schedule_background_images(
            int(iid), client=cl, on_done=on_images_done
        )
    return enriched


def enrich_rows_with_fees(
    rows: list[dict],
    *,
    max_workers: int | None = None,
    estimate_shipping: bool = True,
    progress_cb=None,
    background_images: bool = True,
) -> list[dict]:
    """
    Fetch item detail + fees first (earliest end time first), save data,
    queue images in background. Processes up to 10 items at a time with
    short stagger between starts.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not rows:
        return rows
    client = get_client()
    ordered = sort_items_by_end_time_asc(rows)
    workers = max(
        1,
        min(int(max_workers or ITEM_PIPELINE_CONCURRENCY or 10), 10),
    )
    total = len(ordered)
    by_id: dict[int, dict] = {}
    completed = 0
    lock = threading.Lock()

    def _one(r: dict, index: int) -> dict:
        return process_item_first_time(
            r,
            client=client,
            estimate_shipping=estimate_shipping,
            background_images=background_images,
        )

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {}
        for i, r in enumerate(ordered):
            if i > 0:
                time.sleep(float(ITEM_PIPELINE_STAGGER_SEC or 0.15))
            futs[ex.submit(_one, r, i)] = i
        for fut in as_completed(futs):
            try:
                enriched = fut.result()
            except Exception:
                idx = futs[fut]
                enriched = dict(ordered[idx])
            iid = enriched.get("item_id")
            with lock:
                if iid is not None:
                    by_id[int(iid)] = enriched
                completed += 1
                if progress_cb:
                    try:
                        progress_cb(completed, total, enriched)
                    except Exception:
                        pass

    out: list[dict] = []
    for r in rows:
        iid = r.get("item_id")
        if iid is not None and int(iid) in by_id:
            out.append(by_id[int(iid)])
        else:
            out.append(r)
    return out


def purge_stale_unbid_items(*, days: int = 30) -> dict:
    """
    Delete cached catalog items that:
      - closed at least `days` ago
      - never had a max bid / max total set
      - are not on any purchase order
    Also removes local image folders under IMAGES_DIR.
    """
    import shutil

    from config import IMAGES_DIR
    from db import delete_catalog_items, list_stale_unbid_catalog_item_ids

    ids = list_stale_unbid_catalog_item_ids(days=days)
    removed_dirs = 0
    for iid in ids:
        d = IMAGES_DIR / str(int(iid))
        if d.is_dir():
            try:
                shutil.rmtree(d, ignore_errors=True)
                removed_dirs += 1
            except Exception:
                pass
    deleted = delete_catalog_items(ids)
    return {
        "ok": True,
        "days": int(days),
        "candidates": len(ids),
        "deleted_items": deleted,
        "removed_image_dirs": removed_dirs,
        "item_ids": ids[:50],
    }


def delete_items_safe(
    item_ids: list[int] | None = None,
    *,
    scope: str | None = None,
    keep_bidded: bool = True,
    keep_won: bool = True,
    delete_images: bool = True,
) -> dict:
    """
    Delete catalog item rows (+ optional local picture folders).

    - keep_bidded (default True): never delete items with max_bid or max_total
    - keep_won (default True): never delete items on purchase order lines
    - scope: "closed" | "dont_care" | "open" | None
      When set and item_ids is empty, select all matching catalog rows for that scope.
    - item_ids: optional explicit list (still filtered by keep_bidded/keep_won)
    """
    import shutil
    from datetime import datetime, timezone

    from config import IMAGES_DIR
    from db import delete_catalog_items, ensure_schema

    scope_s = (scope or "").strip().lower()
    conn = ensure_schema()
    where = ["1=1"]
    params: list = []

    if item_ids:
        ids_in = sorted({int(x) for x in item_ids if x is not None})
        if not ids_in:
            conn.close()
            return {
                "ok": True,
                "deleted_items": 0,
                "skipped_bidded": 0,
                "skipped_won": 0,
                "removed_image_dirs": 0,
                "item_ids": [],
                "message": "No item ids",
            }
        ph = ",".join("?" * len(ids_in))
        where.append(f"item_id IN ({ph})")
        params.extend(ids_in)
    elif scope_s in ("closed", "open", "dont_care", "dont-care", "ignore"):
        if scope_s in ("dont_care", "dont-care", "ignore"):
            where.append("COALESCE(dont_care,0)=1")
        else:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            if scope_s == "closed":
                where.append(
                    "(end_time_utc IS NOT NULL AND TRIM(end_time_utc)!='' AND end_time_utc < ?)"
                )
                params.append(now_iso)
            else:  # open
                where.append(
                    "(end_time_utc IS NULL OR TRIM(end_time_utc)='' OR end_time_utc >= ?)"
                )
                params.append(now_iso)
    else:
        conn.close()
        return {
            "ok": False,
            "error": "Provide item_ids and/or scope=closed|dont_care|open",
            "deleted_items": 0,
        }

    # Candidates before filters (for skip counts)
    wsql = " AND ".join(where)
    candidates = [
        dict(r)
        for r in conn.execute(
            f"SELECT item_id, max_bid, max_total FROM items WHERE {wsql}", params
        ).fetchall()
    ]
    cand_ids = [int(r["item_id"]) for r in candidates]

    skipped_bidded = 0
    if keep_bidded:
        bidded = {
            int(r["item_id"])
            for r in candidates
            if r.get("max_bid") is not None or r.get("max_total") is not None
        }
        skipped_bidded = len(bidded)
        cand_ids = [i for i in cand_ids if i not in bidded]

    skipped_won = 0
    if keep_won and cand_ids:
        won = {
            int(r["item_id"])
            for r in conn.execute(
                """
                SELECT DISTINCT item_id FROM order_items
                WHERE item_id IS NOT NULL
                """
            ).fetchall()
            if r["item_id"] is not None
        }
        before = len(cand_ids)
        cand_ids = [i for i in cand_ids if i not in won]
        skipped_won = before - len(cand_ids)

    conn.close()

    removed_dirs = 0
    if delete_images:
        for iid in cand_ids:
            d = IMAGES_DIR / str(int(iid))
            if d.is_dir():
                try:
                    shutil.rmtree(d, ignore_errors=True)
                    removed_dirs += 1
                except Exception:
                    pass

    deleted = delete_catalog_items(cand_ids) if cand_ids else 0
    scope_label = scope_s or "selected"
    return {
        "ok": True,
        "scope": scope_label,
        "candidates": len(candidates),
        "deleted_items": deleted,
        "skipped_bidded": skipped_bidded,
        "skipped_won": skipped_won,
        "removed_image_dirs": removed_dirs,
        "item_ids": cand_ids[:100],
        "message": (
            f"Deleted {deleted} item(s)"
            + (f" · skipped {skipped_bidded} bidded" if skipped_bidded else "")
            + (f" · skipped {skipped_won} won" if skipped_won else "")
            + (f" · removed {removed_dirs} image folder(s)" if removed_dirs else "")
        ),
    }


def list_favorites(
    favorite_type: str = "open",
    *,
    enrich_images: bool = True,
    enrich_fees: bool = True,
    persist: bool = True,
) -> list[dict]:
    client = get_client()
    favs = client.get_favorites(favorite_type=favorite_type)
    rows = [normalize_listing(v, source="favorite") for v in favs.values()]
    for r in rows:
        r["is_favorite"] = True
    if enrich_fees and rows:
        # One-by-one, earliest end first: detail + fees + all pictures
        rows = sort_items_by_end_time_asc(rows)
        rows = enrich_rows_with_fees(rows, max_workers=1, estimate_shipping=True)
    # Non–North-Georgia pickup-only items are excluded everywhere
    rows = filter_pickup_policy(rows)
    if enrich_images and rows and not enrich_fees:
        # Only if fees path skipped — avoid double item-detail hits
        rows = enrich_rows_with_galleries(rows, max_workers=1)
    if persist and rows:
        try:
            from db import ensure_schema, upsert_item

            conn = ensure_schema()
            for r in rows:
                upsert_item(conn, r)
            conn.commit()
            conn.close()
        except Exception:
            pass
    # Sort open by soonest end first
    rows.sort(
        key=lambda r: (
            r["seconds_remaining"] is None,
            r["seconds_remaining"] if r["seconds_remaining"] is not None else 10**12,
        )
    )
    return rows


def hydrate_db_item(row: dict) -> dict:
    """Turn a SQLite items row into the same shape the UI expects."""
    import json as _json

    def _loads(s, default):
        if s is None or s == "":
            return default
        if isinstance(s, (list, dict)):
            return s
        try:
            return _json.loads(s)
        except Exception:
            return default

    end_raw = row.get("end_time_utc") or row.get("end_time")
    end_utc = None
    if end_raw:
        try:
            s = str(end_raw).strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            end_utc = datetime.fromisoformat(s)
            if end_utc.tzinfo is None:
                end_utc = end_utc.replace(tzinfo=timezone.utc)
        except Exception:
            end_utc = parse_sgw_end_time(str(end_raw))
    secs = seconds_until(end_utc)
    thumbs = _loads(row.get("thumbnails_json"), [])
    images = _loads(row.get("images_json"), [])
    image_url = row.get("image_url") or ""
    if str(image_url).startswith("sgw:"):
        image_url = ""
    if not thumbs and image_url:
        thumbs = [image_url]
    if not images and image_url:
        images = [image_url]
    seller = row.get("seller_name") or row.get("seller") or ""
    price = row.get("current_price")
    ship = float(row.get("shipping_cost") or 0)
    hand = float(row.get("handling_cost") or 0)
    fees_total = round(ship + hand, 2)
    total_est = row.get("total_est")
    if total_est is None and price is not None:
        try:
            total_est = round(float(price) + fees_total, 2)
        except (TypeError, ValueError):
            total_est = None
    return {
        "item_id": row.get("item_id"),
        "title": row.get("title") or "(untitled)",
        "current_price": price,
        "num_bids": row.get("num_bids"),
        "seller": seller,
        "seller_id": row.get("seller_id"),
        "category_id": row.get("category_id"),
        "category_name": row.get("category_name"),
        "image_url": image_url,
        "thumbnails": thumbs if isinstance(thumbs, list) else [],
        "images": images if isinstance(images, list) else [],
        "image_count": row.get("image_count")
        or len(images if isinstance(images, list) else []),
        "note": row.get("note"),
        "max_bid": row.get("max_bid"),
        "max_total": row.get("max_total"),
        "handling_cost": hand,
        "shipping_cost": ship,
        "shipping_rule": row.get("shipping_rule"),
        "fees_total": fees_total,
        "total_est": total_est,
        "pickup_only": False,
        "end_time_raw": row.get("end_time"),
        "end_time_utc": row.get("end_time_utc")
        or (end_utc.isoformat() if end_utc else None),
        "end_time_est": row.get("end_time_est") or format_est(end_utc),
        "seconds_remaining": secs,
        "ending_soon": secs is not None and 0 <= secs <= 1800,
        "ended": secs is not None and secs < 0,
        "url": row.get("url")
        or (
            f"https://shopgoodwill.com/item/{row.get('item_id')}"
            if row.get("item_id")
            else None
        ),
        "source": row.get("source") or "cache",
        "is_favorite": bool(row.get("is_favorite")),
        "dont_care": bool(row.get("dont_care")),
        "from_cache": True,
    }


def list_cached_items(
    *,
    status: str = "open",
    q: str = "",
    category_id: int | None = None,
    limit: int = 300,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """
    Local SQLite catalog for Open items / Closed items tabs.
    - unbidded only (bidded items live under Bidding)
    - exclude won/purchased items (on order_items)
    - exclude dont_care items
    """
    from db import list_items_db

    rows, total = list_items_db(
        q=q,
        category_id=category_id,
        limit=limit,
        offset=offset,
        status=status,
        unbidded_only=True,  # bidded items live under Bidding
        exclude_won=True,  # won purchases never show under Open/Closed items
        dont_care=False,  # hide ignored items
    )
    items = [hydrate_db_item(r) for r in rows]
    return items, total


def list_dont_care_items(
    *,
    q: str = "",
    limit: int = 300,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """Items marked as don't care / ignore."""
    from db import list_items_db

    rows, total = list_items_db(
        q=q,
        limit=limit,
        offset=offset,
        dont_care=True,
        exclude_won=True,
    )
    items = [hydrate_db_item(r) for r in rows]
    for it in items:
        it["dont_care"] = True
    return items, total


def sync_open_favorites_to_bidding(
    *,
    enrich_fees: bool = True,
    enrich_images: bool = True,
) -> dict:
    """
    Pull open favorites from ShopGoodwill API and ensure they are marked in SQLite
    so they appear on the Bidding (EST) tab (favorites + max-bid items).

    Also clears is_favorite for items no longer in the live open favorites list
    (unless they still have max_bid/max_total — they stay on Bidding via bids).
    """
    from db import ensure_schema, upsert_item, _now

    t0 = datetime.now(timezone.utc)
    try:
        rows = list_favorites(
            "open",
            enrich_fees=enrich_fees,
            enrich_images=enrich_images,
            persist=True,
        )
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "favorites": 0,
            "message": f"Favorites sync failed: {e}",
        }

    fav_ids: set[int] = set()
    for r in rows:
        iid = r.get("item_id")
        if iid is not None:
            fav_ids.add(int(iid))

    # Clear stale favorite flags (items no longer favorited on SGW)
    cleared = 0
    try:
        conn = ensure_schema()
        if fav_ids:
            # Clear is_favorite only when not in current open favorites
            placeholders = ",".join("?" * len(fav_ids))
            cur = conn.execute(
                f"""
                UPDATE items SET is_favorite=0, updated_at=?
                WHERE COALESCE(is_favorite,0)=1
                  AND item_id NOT IN ({placeholders})
                """,
                [_now(), *sorted(fav_ids)],
            )
        else:
            cur = conn.execute(
                """
                UPDATE items SET is_favorite=0, updated_at=?
                WHERE COALESCE(is_favorite,0)=1
                """,
                (_now(),),
            )
        cleared = int(cur.rowcount or 0)
        # Ensure all current favorites are flagged (upsert already does this;
        # belt-and-suspenders for thin rows)
        if fav_ids:
            ph = ",".join("?" * len(fav_ids))
            conn.execute(
                f"""
                UPDATE items SET is_favorite=1, updated_at=?
                WHERE item_id IN ({ph})
                """,
                [_now(), *sorted(fav_ids)],
            )
        conn.commit()
        conn.close()
    except Exception:
        pass

    secs = (datetime.now(timezone.utc) - t0).total_seconds()
    return {
        "ok": True,
        "favorites": len(fav_ids),
        "cleared_stale_flags": cleared,
        "item_ids": sorted(fav_ids)[:50],
        "seconds": round(secs, 1),
        "message": (
            f"Synced {len(fav_ids)} open favorite(s) for Bidding"
            + (f" · cleared {cleared} stale flag(s)" if cleared else "")
        ),
    }


def _overlay_cached_item(live: dict, db_row: dict | None) -> dict:
    """Merge a thin live favorite listing with SQLite / local pictures."""
    iid = live.get("item_id")
    cached = hydrate_db_item(db_row) if db_row else {}
    out = dict(cached) if cached else {}
    for k, v in live.items():
        if v in (None, "", []):
            continue
        # Don't let empty live gallery wipe cached photos
        if k in ("images", "thumbnails", "image_url", "image_count"):
            continue
        out[k] = v
    if iid is not None:
        out["item_id"] = iid
    out["is_favorite"] = True

    live_url = live.get("image_url") or ""
    live_ok = bool(live.get("images")) or (
        live_url and not _is_placeholder_image(live_url)
    )
    cache_url = (cached.get("image_url") if cached else "") or ""
    cache_ok = bool(cached.get("images")) or (
        cache_url and not _is_placeholder_image(cache_url)
    )
    if cache_ok:
        out["image_url"] = cached.get("image_url") or ""
        out["thumbnails"] = cached.get("thumbnails") or []
        out["images"] = cached.get("images") or []
        out["image_count"] = cached.get("image_count") or len(out["images"])
    elif live_ok:
        out["image_url"] = live_url
        out["thumbnails"] = live.get("thumbnails") or ([live_url] if live_url else [])
        out["images"] = live.get("images") or ([live_url] if live_url else [])
        out["image_count"] = live.get("image_count") or len(out["images"])
    elif iid is not None:
        local = _gallery_from_local_disk(int(iid))
        if local.get("image_count"):
            out["image_url"] = local.get("image_url") or ""
            out["thumbnails"] = local.get("thumbnails") or []
            out["images"] = local.get("images") or []
            out["image_count"] = local.get("image_count") or 0

    if out.get("max_bid") is None:
        out["max_bid"] = (cached or {}).get("max_bid")
    if out.get("max_total") is None:
        out["max_total"] = (cached or {}).get("max_total")
    if out.get("dont_care") is None:
        out["dont_care"] = bool((cached or {}).get("dont_care"))
    return out


def list_bidding_items(
    *,
    enrich_fees: bool = False,
    enrich_images: bool = False,
    persist: bool = True,
) -> list[dict]:
    """
    Bidding tab: open favorites from SGW + active (open) bidded items from cache.

    Fast path by default: no per-item detail / picture download.
    Overlay SQLite + local photos so the UI can paint immediately.
    """
    from db import get_items_by_ids, list_items_db

    # 1) Live open favorites (list only — do not persist yet; empty galleries
    # would wipe cached thumbnails via upsert COALESCE)
    try:
        favs = list_favorites(
            "open",
            enrich_fees=False,
            enrich_images=False,
            persist=False,
        )
    except Exception:
        favs = []

    fav_ids = [int(r["item_id"]) for r in favs if r.get("item_id") is not None]
    db_map: dict[int, dict] = {}
    try:
        db_map = get_items_by_ids(fav_ids)
    except Exception:
        db_map = {}

    by_id: dict[int, dict] = {}
    for r in favs:
        iid = r.get("item_id")
        if iid is None:
            continue
        iid = int(iid)
        merged = _overlay_cached_item(r, db_map.get(iid))
        merged["is_favorite"] = True
        merged["bucket"] = "favorite"
        by_id[iid] = merged

    # 2) Active bidded from local DB (open + has max_bid/max_total)
    try:
        bidded_rows, _ = list_items_db(
            status="open",
            bidded_only=True,
            dont_care=False,
            limit=500,
            offset=0,
        )
        for row in bidded_rows:
            iid = int(row["item_id"])
            if iid in by_id:
                # merge bid fields onto favorite
                if by_id[iid].get("max_bid") is None and row.get("max_bid") is not None:
                    by_id[iid]["max_bid"] = row.get("max_bid")
                if by_id[iid].get("max_total") is None and row.get("max_total") is not None:
                    by_id[iid]["max_total"] = row.get("max_total")
                by_id[iid]["bucket"] = "favorite+bid"
                continue
            item = hydrate_db_item(row)
            item["bucket"] = "bidded"
            by_id[iid] = item
    except Exception:
        pass

    # Drop don't-care items (including favorites the user ignored)
    try:
        from db import ensure_schema

        conn = ensure_schema()
        ignore_ids = {
            int(r["item_id"])
            for r in conn.execute(
                "SELECT item_id FROM items WHERE COALESCE(dont_care,0)=1"
            ).fetchall()
        }
        conn.close()
        if ignore_ids:
            by_id = {k: v for k, v in by_id.items() if k not in ignore_ids}
    except Exception:
        pass

    rows = list(by_id.values())
    rows = filter_pickup_policy(rows)
    # Bidding (EST) is ONLY live favorites or items with a max bid/total
    def _on_bidding(r: dict) -> bool:
        if r.get("is_favorite") or r.get("bucket") in ("favorite", "favorite+bid"):
            return True
        try:
            if r.get("max_bid") is not None and float(r["max_bid"]) > 0:
                return True
        except (TypeError, ValueError):
            pass
        try:
            if r.get("max_total") is not None and float(r["max_total"]) > 0:
                return True
        except (TypeError, ValueError):
            pass
        return False

    rows = [r for r in rows if _on_bidding(r)]
    rows.sort(
        key=lambda r: (
            r.get("seconds_remaining") is None,
            r.get("seconds_remaining")
            if r.get("seconds_remaining") is not None
            else 10**12,
        )
    )
    if persist and rows:
        try:
            from db import ensure_schema, upsert_item

            conn = ensure_schema()
            for r in rows:
                upsert_item(conn, r)
            conn.commit()
            conn.close()
        except Exception:
            pass
    # Unused enrich flags: caller starts start_bidding_enrich_job instead
    _ = (enrich_fees, enrich_images)
    return rows


# ---------------------------------------------------------------------------
# Background Bidding enrich (fees + photos after a fast first paint)
# ---------------------------------------------------------------------------
_bidding_enrich_jobs: dict[str, dict] = {}
_bidding_enrich_lock = threading.Lock()


def _bidding_enrich_snapshot(job: dict) -> dict:
    total = int(job.get("total") or 0)
    done = int(job.get("done") or 0)
    status = job.get("status") or "running"
    return {
        "ok": True,
        "job_id": job.get("job_id"),
        "status": status,
        "phase": job.get("phase"),
        "message": job.get("message"),
        "total": total,
        "done": done,
        "errors": job.get("errors") or 0,
        "count": len(job.get("items") or []),
        "items": list(job.get("items") or []),
        "error": job.get("error"),
        "finished": status in ("done", "error", "cancelled"),
        "percent": (
            100
            if status in ("done", "cancelled")
            else (min(99, int(100 * done / total)) if total else 5)
        ),
    }


def get_bidding_enrich_job(job_id: str) -> dict | None:
    with _bidding_enrich_lock:
        job = _bidding_enrich_jobs.get(job_id)
        if not job:
            return None
        return _bidding_enrich_snapshot(job)


def start_bidding_enrich_job(items: list[dict]) -> dict:
    """
    Enrich Bidding items in the background (detail + fees, then pictures).
    Reuses a job already running so tab refreshes don't stack API work.
    """
    rows = [dict(r) for r in (items or []) if r.get("item_id") is not None]
    with _bidding_enrich_lock:
        for job in _bidding_enrich_jobs.values():
            if job.get("status") == "running":
                return _bidding_enrich_snapshot(job)
        job_id = uuid.uuid4().hex[:12]
        job = {
            "job_id": job_id,
            "status": "running",
            "phase": "data",
            "total": len(rows),
            "done": 0,
            "errors": 0,
            "items": rows,
            "message": "Updating fees & photos…",
            "cancel": False,
            "error": None,
        }
        # Drop finished jobs so the map stays small
        dead = [
            k
            for k, v in _bidding_enrich_jobs.items()
            if v.get("status") in ("done", "error", "cancelled")
        ]
        for k in dead:
            _bidding_enrich_jobs.pop(k, None)
        _bidding_enrich_jobs[job_id] = job

    t = threading.Thread(
        target=_run_bidding_enrich_job,
        args=(job_id, rows),
        daemon=True,
        name=f"bidding-enrich-{job_id}",
    )
    t.start()
    with _bidding_enrich_lock:
        return _bidding_enrich_snapshot(job)


def _run_bidding_enrich_job(job_id: str, rows: list[dict]) -> None:
    from concurrent.futures import ThreadPoolExecutor, as_completed

    ordered = sort_items_by_end_time_asc(rows)
    total = len(ordered)
    if not total:
        with _bidding_enrich_lock:
            job = _bidding_enrich_jobs.get(job_id)
            if job:
                job["status"] = "done"
                job["phase"] = "done"
                job["message"] = "Nothing to update"
                job["done"] = 0
        return

    by_id: dict[int, dict] = {}
    for r in ordered:
        try:
            by_id[int(r["item_id"])] = r
        except (TypeError, ValueError, KeyError):
            continue

    workers = max(1, min(int(ITEM_PIPELINE_CONCURRENCY or 10), 10))
    lock = threading.Lock()
    done_n = 0
    err_n = 0

    def _apply(updated: dict) -> None:
        nonlocal done_n
        iid = updated.get("item_id")
        if iid is None:
            return
        iid = int(iid)
        with lock:
            prev = by_id.get(iid) or {}
            merged = {
                **prev,
                **updated,
                "max_bid": prev.get("max_bid")
                if updated.get("max_bid") is None
                else updated.get("max_bid"),
                "max_total": prev.get("max_total")
                if updated.get("max_total") is None
                else updated.get("max_total"),
                "is_favorite": prev.get("is_favorite") or updated.get("is_favorite"),
                "bucket": prev.get("bucket") or updated.get("bucket"),
            }
            by_id[iid] = merged
            done_n += 1
            with _bidding_enrich_lock:
                job = _bidding_enrich_jobs.get(job_id)
                if job:
                    job["done"] = done_n
                    job["errors"] = err_n
                    job["items"] = list(by_id.values())
                    job["message"] = f"Updated {done_n}/{total}"

    def _one(r: dict) -> dict:
        return process_item_first_time(
            r,
            estimate_shipping=True,
            background_images=True,
            on_images_done=lambda iid, gal: _on_images(iid, gal),
        )

    def _on_images(iid, gal):
        if not gal or not (gal.get("images") or gal.get("thumbnails") or gal.get("image_url")):
            return
        with lock:
            prev = by_id.get(int(iid))
            if not prev:
                return
            prev["image_url"] = gal.get("image_url") or prev.get("image_url")
            prev["thumbnails"] = gal.get("thumbnails") or prev.get("thumbnails") or []
            prev["images"] = gal.get("images") or prev.get("images") or []
            prev["image_count"] = gal.get("image_count") or len(prev["images"])
            prev["images_pending"] = False
            with _bidding_enrich_lock:
                job = _bidding_enrich_jobs.get(job_id)
                if job:
                    job["items"] = list(by_id.values())

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = []
            for i, r in enumerate(ordered):
                with _bidding_enrich_lock:
                    job = _bidding_enrich_jobs.get(job_id)
                    if job and job.get("cancel"):
                        break
                # stagger starts slightly
                if i and ITEM_PIPELINE_STAGGER_SEC:
                    import time

                    time.sleep(min(float(ITEM_PIPELINE_STAGGER_SEC), 1.0))
                futs.append(pool.submit(_one, r))
            for fut in as_completed(futs):
                try:
                    updated = fut.result()
                    if updated:
                        _apply(updated)
                except Exception:
                    err_n += 1
                    with _bidding_enrich_lock:
                        job = _bidding_enrich_jobs.get(job_id)
                        if job:
                            job["errors"] = err_n
        with _bidding_enrich_lock:
            job = _bidding_enrich_jobs.get(job_id)
            if job:
                job["status"] = "done"
                job["phase"] = "done"
                job["done"] = done_n
                job["items"] = list(by_id.values())
                job["message"] = (
                    f"Updated {done_n}/{total}"
                    + (f" · {err_n} error(s)" if err_n else "")
                )
    except Exception as e:
        with _bidding_enrich_lock:
            job = _bidding_enrich_jobs.get(job_id)
            if job:
                job["status"] = "error"
                job["error"] = str(e)
                job["message"] = f"Enrich failed: {e}"
                job["items"] = list(by_id.values())


def _seller_id_from_image_path(path: str | None) -> int | None:
    """ShippedOrders often omits sellerName but path is '{sellerId}\\Items\\...'."""
    if not path:
        return None
    s = str(path).replace("\\", "/").lstrip("/")
    first = s.split("/", 1)[0].strip()
    if first.isdigit():
        try:
            n = int(first)
            return n if n > 0 else None
        except ValueError:
            return None
    return None


def _normalize_purchase_line(oi: dict, *, status: str) -> dict:
    """Normalize one ShopGoodwill order line item."""
    item_id = oi.get("itemId") or oi.get("item_id")
    order_id = oi.get("orderId") or oi.get("order_id")
    try:
        item_id_i = int(item_id) if item_id is not None else None
    except (TypeError, ValueError):
        item_id_i = None
    try:
        order_id_i = int(order_id) if order_id is not None else None
    except (TypeError, ValueError):
        order_id_i = None

    price = _to_float(oi.get("price")) or 0.0
    ship = _to_float(oi.get("shippingPrice") or oi.get("shipping_cost")) or 0.0
    hand = _to_float(oi.get("handlingPrice") or oi.get("handling_cost")) or 0.0
    tax = _to_float(oi.get("tax")) or 0.0
    qty = int(oi.get("quantity") or 1)
    seller = (
        oi.get("sellerName")
        or oi.get("sellerCompanyName")
        or oi.get("seller")
        or ""
    )
    if isinstance(seller, str):
        seller = seller.strip()
    else:
        seller = str(seller or "").strip()
    try:
        seller_id = int(oi.get("sellerId")) if oi.get("sellerId") not in (None, "") else None
    except (TypeError, ValueError):
        seller_id = None
    if not seller_id:
        seller_id = _seller_id_from_image_path(
            oi.get("itemImage") or oi.get("imageURL") or oi.get("galleryURL")
        )
    if is_north_georgia_seller(seller):
        ship = 0.0
    title = oi.get("itemTitle") or oi.get("title") or "(untitled)"
    order_date_raw = oi.get("orderDate") or oi.get("order_date")
    order_dt = parse_sgw_end_time(str(order_date_raw) if order_date_raw else None)
    # orderDate from API is often already local-ish; parse_sgw treats as Pacific
    img = ""
    server = oi.get("imageServer") or "https://shopgoodwillimages.azureedge.net/production/"
    path = oi.get("itemImage") or oi.get("imageURL") or ""
    if path:
        if str(path).startswith("http"):
            img = fix_sgw_image_url(path)
        else:
            img = fix_sgw_image_url(
                str(server).rstrip("/").replace("\\", "/")
                + "/"
                + str(path).lstrip("/\\").replace("\\", "/")
            )

    line_total = round(price * qty + ship + hand + tax, 2)
    return {
        "order_id": order_id_i,
        "item_id": item_id_i,
        "title": title,
        "seller_id": seller_id if seller_id else oi.get("sellerId"),
        "seller_name": seller or None,
        "quantity": qty,
        "price": price,
        "shipping_cost": ship,
        "handling_cost": hand,
        "tax": tax,
        "line_total": line_total,
        "tracking_number": oi.get("trackingNumber") or oi.get("tracking_number"),
        "shipper_name": oi.get("shipperName") or oi.get("shipper_name"),
        "shipped_date": str(oi.get("shippedDate") or "") or None,
        "order_date": str(order_date_raw) if order_date_raw else None,
        "order_date_est": format_est(order_dt) if order_dt else None,
        "pickup_only": is_pickup_only(oi),
        "image_url": img,
        "url": f"https://shopgoodwill.com/item/{item_id_i}" if item_id_i else None,
        "status": status,
        "raw": oi,
    }


def sync_purchase_orders(order_ids: set[int] | list[int] | None = None) -> dict:
    """
    Pull real purchased orders from ShopGoodwill:
      - Open (unpaid/unshipped): GET /OpenOrders/GetOpenOrders
      - Shipped history: GET /ShippedOrders/GetAll
    Persist as purchase_orders + order_items (+ items catalog).

    If order_ids is provided, only those order numbers are saved
    (used by the Orders import box).
    """
    from db import (
        ensure_schema,
        upsert_item,
        upsert_order_item,
        upsert_purchase_order,
    )

    wanted: set[int] | None = None
    if order_ids is not None:
        wanted = {int(x) for x in order_ids if x is not None}

    client = get_client()
    s = client.shopgoodwill_session
    base = shopgoodwill.Shopgoodwill.API_ROOT

    open_payload = s.get(base + "/OpenOrders/GetOpenOrders", timeout=60).json()
    shipped_payload = s.get(base + "/ShippedOrders/GetAll", timeout=90).json()

    open_data = open_payload.get("data") or {}
    shipped_data = shipped_payload.get("data") or {}

    # Open: flat orderItems list
    open_lines_raw = open_data.get("orderItems") or []
    if open_lines_raw is None:
        open_lines_raw = []

    # Shipped: details[] groups by order
    shipped_details = shipped_data.get("details") or []
    if shipped_details is None:
        shipped_details = []

    headers: dict[int, dict] = {}
    lines: list[dict] = []

    def _acc_header(order_id: int, status: str, line: dict, raw_group: dict | None = None):
        if wanted is not None and order_id not in wanted:
            return
        h = headers.get(order_id)
        if not h:
            h = {
                "order_id": order_id,
                "status": status,
                "order_date": line.get("order_date"),
                "order_date_est": line.get("order_date_est"),
                "item_count": 0,
                "subtotal": 0.0,
                "shipping_total": 0.0,
                "handling_total": 0.0,
                "tax_total": 0.0,
                "total_paid": 0.0,
                "sellers": set(),
                "trackings": set(),
                "source": "sgw_api",
                "raw": raw_group or {},
            }
            headers[order_id] = h
        h["item_count"] += 1
        h["subtotal"] += float(line.get("price") or 0) * int(line.get("quantity") or 1)
        h["shipping_total"] += float(line.get("shipping_cost") or 0)
        h["handling_total"] += float(line.get("handling_cost") or 0)
        h["tax_total"] += float(line.get("tax") or 0)
        h["total_paid"] += float(line.get("line_total") or 0)
        if line.get("seller_name"):
            h["sellers"].add(line["seller_name"])
        if line.get("tracking_number"):
            h["trackings"].add(str(line["tracking_number"]))
        if not h.get("order_date") and line.get("order_date"):
            h["order_date"] = line.get("order_date")
            h["order_date_est"] = line.get("order_date_est")

    # Open orders
    for oi in open_lines_raw:
        if not isinstance(oi, dict):
            continue
        line = _normalize_purchase_line(oi, status="open")
        if not line.get("order_id") or not line.get("item_id"):
            continue
        oid = int(line["order_id"])
        if wanted is not None and oid not in wanted:
            continue
        lines.append(line)
        _acc_header(oid, "open", line, {"orderItems": [oi]})

    # Shipped orders
    for group in shipped_details:
        if not isinstance(group, dict):
            continue
        # title is order number string
        group_order_id = None
        try:
            group_order_id = int(group.get("title")) if group.get("title") else None
        except (TypeError, ValueError):
            group_order_id = None
        if wanted is not None and group_order_id is not None and group_order_id not in wanted:
            # still check line-level orderId in case title missing
            pass
        for oi in group.get("orderItems") or []:
            if not isinstance(oi, dict):
                continue
            if group_order_id and not oi.get("orderId"):
                oi = {**oi, "orderId": group_order_id}
            line = _normalize_purchase_line(oi, status="shipped")
            if not line.get("order_id") or not line.get("item_id"):
                continue
            oid = int(line["order_id"])
            if wanted is not None and oid not in wanted:
                continue
            lines.append(line)
            _acc_header(oid, "shipped", line, group)

    # ShippedOrders/GetAll often returns sellerId=0 and sellerName=null.
    # Fill missing sellers from Order/ViewOrder (same as order page).
    missing_seller_oids = sorted(
        {
            int(h["order_id"])
            for h in headers.values()
            if not h.get("sellers")
        }
    )
    sellers_filled = 0
    if missing_seller_oids:
        by_oid_lines: dict[int, list[dict]] = {}
        for ln in lines:
            by_oid_lines.setdefault(int(ln["order_id"]), []).append(ln)
        for oid in missing_seller_oids:
            try:
                payload = fetch_view_order(oid)
                if not payload:
                    continue
                header, vlines = _normalize_view_order(payload)
                sellers = header.get("seller_names") or ""
                if not sellers and vlines:
                    sellers = ", ".join(
                        sorted(
                            {
                                (x.get("seller_name") or "").strip()
                                for x in vlines
                                if (x.get("seller_name") or "").strip()
                            }
                        )
                    )
                if not sellers:
                    continue
                # map item_id -> seller from view order lines
                by_item = {
                    int(x["item_id"]): x
                    for x in vlines
                    if x.get("item_id") is not None
                }
                for ln in by_oid_lines.get(oid, []):
                    v = by_item.get(int(ln["item_id"])) if ln.get("item_id") else None
                    if v and v.get("seller_name"):
                        ln["seller_name"] = v.get("seller_name")
                        if v.get("seller_id"):
                            ln["seller_id"] = v.get("seller_id")
                    elif not ln.get("seller_name"):
                        # single-seller order: use header name
                        ln["seller_name"] = sellers.split(",")[0].strip()
                    if ln.get("seller_name"):
                        headers[oid]["sellers"].add(ln["seller_name"])
                sellers_filled += 1
            except Exception:
                continue

    conn = ensure_schema()
    for oid, h in headers.items():
        upsert_purchase_order(
            conn,
            {
                "order_id": oid,
                "status": h["status"],
                "order_date": h.get("order_date"),
                "order_date_est": h.get("order_date_est"),
                "item_count": h["item_count"],
                "subtotal": round(h["subtotal"], 2),
                "shipping_total": round(h["shipping_total"], 2),
                "handling_total": round(h["handling_total"], 2),
                "tax_total": round(h["tax_total"], 2),
                "total_paid": round(h["total_paid"], 2),
                "seller_names": ", ".join(sorted(h["sellers"])) if h["sellers"] else None,
                "tracking_numbers": ", ".join(sorted(h["trackings"])) if h["trackings"] else None,
                "source": "sgw_api" if wanted is None else "import_order_id",
                "raw": h.get("raw"),
            },
        )
    for line in lines:
        upsert_order_item(conn, line)
        # also catalog item
        upsert_item(
            conn,
            {
                "item_id": line["item_id"],
                "title": line.get("title"),
                "seller": line.get("seller_name"),
                "seller_id": line.get("seller_id"),
                "current_price": line.get("price"),
                "shipping_cost": line.get("shipping_cost"),
                "handling_cost": line.get("handling_cost"),
                "image_url": line.get("image_url"),
                "url": line.get("url"),
                "source": "purchase",
                "is_favorite": 0,
                "raw": line.get("raw"),
            },
        )
    conn.commit()
    conn.close()

    found_ids = set(headers.keys())
    missing = sorted(wanted - found_ids) if wanted is not None else []

    return {
        "ok": True,
        "open_orders": sum(1 for h in headers.values() if h["status"] == "open"),
        "shipped_orders": sum(1 for h in headers.values() if h["status"] == "shipped"),
        "orders": len(headers),
        "order_items": len(lines),
        "sellers_filled_via_view_order": sellers_filled,
        "requested": len(wanted) if wanted is not None else None,
        "imported": len(found_ids) if wanted is not None else len(headers),
        "missing_order_ids": missing,
        "found_order_ids": sorted(found_ids),
    }


def backfill_missing_order_sellers(
    *,
    since: str | None = "2026-02-21",
    limit: int = 0,
) -> dict:
    """
    Fill purchase_orders.seller_names + order_items.seller_* for orders that
    are missing sellers (ShippedOrders/GetAll often omits them).

    Uses Order/ViewOrder per order (paced by global request delay).
    """
    from db import ensure_schema, upsert_order_item, upsert_purchase_order

    conn = ensure_schema()
    sql = """
        SELECT order_id, status, order_date, order_date_est, item_count,
               subtotal, shipping_total, handling_total, tax_total, total_paid,
               tracking_numbers, source, raw_json
        FROM purchase_orders
        WHERE (seller_names IS NULL OR TRIM(seller_names)='')
    """
    params: list = []
    if since:
        sql += " AND COALESCE(order_date,'') >= ?"
        params.append(since)
    sql += " ORDER BY order_date DESC, order_id DESC"
    if limit and limit > 0:
        sql += f" LIMIT {int(limit)}"
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()

    fixed = 0
    failed: list[int] = []
    for r in rows:
        oid = int(r["order_id"])
        try:
            payload = fetch_view_order(oid)
            if not payload:
                failed.append(oid)
                continue
            # Prefer full ViewOrder persist (also refreshes lines with sellers)
            info = persist_view_order(payload)
            if info.get("seller_names"):
                fixed += 1
            else:
                failed.append(oid)
        except Exception:
            failed.append(oid)

    return {
        "ok": True,
        "checked": len(rows),
        "fixed": fixed,
        "failed": failed[:30],
        "failed_count": len(failed),
        "since": since,
        "message": f"Filled sellers on {fixed} of {len(rows)} order(s) missing seller names.",
    }


def fetch_view_order(order_id: int) -> dict | None:
    """
    Fetch a single purchase order the same way the site order page does:
      https://shopgoodwill.com/shopgoodwill/order/{orderId}
    → GET buyerapi …/Order/ViewOrder?orderId={orderId}
    """
    client = get_client()
    s = client.shopgoodwill_session
    base = shopgoodwill.Shopgoodwill.API_ROOT
    resp = s.get(
        base + "/Order/ViewOrder",
        params={"orderId": int(order_id)},
        timeout=60,
    )
    try:
        payload = resp.json()
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("status") is False:
        return None
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("order"), dict):
        return None
    # Reject empty shells (wrong id sometimes still returns structure)
    order = data["order"]
    if not order.get("orderId"):
        return None
    return payload


def _normalize_view_order(payload: dict) -> tuple[dict, list[dict]]:
    """
    Convert Order/ViewOrder JSON into (purchase_order_header, order_item_lines).
    """
    data = payload.get("data") or {}
    order = data.get("order") or {}
    seller_detail = data.get("sellerDetail") or {}
    if not isinstance(seller_detail, dict):
        seller_detail = {}

    try:
        order_id = int(order.get("orderId"))
    except (TypeError, ValueError):
        raise ValueError("ViewOrder missing orderId")

    seller_name = (
        seller_detail.get("companyName")
        or order.get("sellerCompanyName")
        or order.get("sellerName")
        or ""
    )
    seller_id = (
        seller_detail.get("sellerId")
        or order.get("sellerId")
        or None
    )

    ship = _to_float(order.get("shippingPrice")) or 0.0
    hand = _to_float(order.get("handlingPrice")) or 0.0
    if is_north_georgia_seller(seller_name):
        ship = 0.0

    subtotal = _to_float(order.get("itemPriceTotal"))
    tax_total = _to_float(order.get("tax")) or 0.0
    total_paid = (
        _to_float(order.get("totalPrice"))
        or _to_float(order.get("paymentAmount"))
        or 0.0
    )

    order_date_raw = order.get("date") or order.get("paymentDate")
    order_dt = parse_sgw_end_time(str(order_date_raw) if order_date_raw else None)

    if order.get("shipped"):
        status = "shipped"
    elif order.get("paymentDate") or order.get("authorized") or order.get("creditPayment"):
        status = "paid"
    else:
        status = "open"

    tracking = order.get("trackingNumber") or ""
    lines_raw = order.get("orderLines") or []
    lines: list[dict] = []
    line_subtotal = 0.0
    line_tax = 0.0

    for i, ol in enumerate(lines_raw):
        if not isinstance(ol, dict):
            continue
        item = ol.get("item") if isinstance(ol.get("item"), dict) else {}
        try:
            item_id = int(ol.get("itemId") or item.get("itemId"))
        except (TypeError, ValueError):
            continue
        qty = int(ol.get("itemQuantity") or ol.get("quantity") or 1)
        price = _to_float(ol.get("itemPrice") or ol.get("discountedPrice")) or 0.0
        tax = _to_float(ol.get("itemTax") or ol.get("tax")) or 0.0
        line_total = _to_float(ol.get("total") or ol.get("discountedLineTotal"))
        if line_total is None:
            line_total = round(price * qty + tax, 2)
        line_subtotal += price * qty
        line_tax += tax

        title = (
            item.get("title")
            or ol.get("itemTitle")
            or ol.get("title")
            or f"Item {item_id}"
        )
        img = item.get("imageURL") or item.get("itemImageURL") or item.get("galleryURL") or ""
        img = fix_sgw_image_url(img) if img else ""

        # Put order-level ship/hand on first line only for display totals
        line_ship = ship if i == 0 else 0.0
        line_hand = hand if i == 0 else 0.0
        line_seller = (
            item.get("sellerCompanyName")
            or item.get("sellerName")
            or seller_name
        )
        line_seller_id = item.get("sellerId") or seller_id
        if is_north_georgia_seller(line_seller):
            line_ship = 0.0

        pickup = bool(
            order.get("pickup")
            or item.get("pickupOnly")
            or is_pickup_only(item)
        )

        lines.append(
            {
                "order_id": order_id,
                "item_id": item_id,
                "title": title,
                "seller_id": line_seller_id,
                "seller_name": line_seller,
                "quantity": qty,
                "price": price,
                "shipping_cost": line_ship,
                "handling_cost": line_hand,
                "tax": tax,
                "line_total": round(float(line_total) + line_ship + line_hand, 2),
                "tracking_number": tracking or None,
                "shipper_name": str(order.get("shipper") or "") or None,
                "shipped_date": str(order.get("shippedDate") or "") or None,
                "order_date": str(order_date_raw) if order_date_raw else None,
                "order_date_est": format_est(order_dt) if order_dt else None,
                "pickup_only": pickup,
                "image_url": img,
                "url": f"https://shopgoodwill.com/item/{item_id}",
                "status": status,
                "raw": ol,
            }
        )

    if subtotal is None:
        subtotal = line_subtotal
    if not tax_total and line_tax:
        tax_total = line_tax

    header = {
        "order_id": order_id,
        "status": status,
        "order_date": str(order_date_raw) if order_date_raw else None,
        "order_date_est": format_est(order_dt) if order_dt else None,
        "item_count": len(lines),
        "subtotal": round(float(subtotal or 0), 2),
        "shipping_total": round(ship, 2),
        "handling_total": round(hand, 2),
        "tax_total": round(float(tax_total or 0), 2),
        "total_paid": round(float(total_paid or 0), 2),
        "seller_names": seller_name or None,
        "tracking_numbers": tracking or None,
        "source": "view_order",
        "raw": {
            "page_url": f"https://shopgoodwill.com/shopgoodwill/order/{order_id}",
            "api": "Order/ViewOrder",
            "order": order,
            "sellerDetail": seller_detail,
        },
    }
    return header, lines


def persist_view_order(payload: dict) -> dict:
    """Write one ViewOrder payload into SQLite (replaces prior lines for that order)."""
    from db import (
        clear_order_items_for_order,
        ensure_schema,
        upsert_item,
        upsert_order_item,
        upsert_purchase_order,
    )

    header, lines = _normalize_view_order(payload)
    oid = int(header["order_id"])
    conn = ensure_schema()
    # Drop stale lines (e.g. wrong item-id fallback) before writing correct ones
    clear_order_items_for_order(conn, oid)
    upsert_purchase_order(conn, header)
    for line in lines:
        upsert_order_item(conn, line)
        upsert_item(
            conn,
            {
                "item_id": line["item_id"],
                "title": line.get("title"),
                "seller": line.get("seller_name"),
                "seller_id": line.get("seller_id"),
                "current_price": line.get("price"),
                "shipping_cost": line.get("shipping_cost"),
                "handling_cost": line.get("handling_cost"),
                "image_url": line.get("image_url"),
                "url": line.get("url"),
                "source": "purchase",
                "is_favorite": 0,
                "raw": line.get("raw"),
            },
        )
    conn.commit()
    conn.close()
    return {
        "order_id": oid,
        "status": header.get("status"),
        "item_count": len(lines),
        "total_paid": header.get("total_paid"),
        "seller_names": header.get("seller_names"),
        "page_url": f"https://shopgoodwill.com/shopgoodwill/order/{oid}",
        "titles": [ln.get("title") for ln in lines],
    }


def import_orders_by_ids(order_ids: list[int]) -> dict:
    """
    Import ShopGoodwill order numbers into SQLite using the same data as
    https://shopgoodwill.com/shopgoodwill/order/{orderId}
    (API: Order/ViewOrder?orderId=…).

    Re-import overwrites any previous local copy of that order (including bad
    item-ID fallbacks).
    """
    ids: list[int] = []
    for x in order_ids:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    seen: set[int] = set()
    uniq: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    ids = uniq
    if not ids:
        raise ValueError("No valid order IDs")

    imported: list[dict] = []
    missing: list[int] = []
    errors: dict[int, str] = {}

    for oid in ids:
        try:
            payload = fetch_view_order(oid)
            if not payload:
                missing.append(oid)
                continue
            info = persist_view_order(payload)
            imported.append(info)
        except Exception as e:
            errors[oid] = f"{type(e).__name__}: {e}"
            missing.append(oid)

    parts: list[str] = []
    if imported:
        samples = []
        for info in imported[:3]:
            t0 = (info.get("titles") or [""])[0] or ""
            samples.append(
                f"{info['order_id']}" + (f" ({t0[:42]})" if t0 else "")
            )
        parts.append(
            f"Imported {len(imported)} order(s) via order page: "
            + ", ".join(samples)
            + ("…" if len(imported) > 3 else "")
        )
    if missing:
        bits = []
        for m in missing[:12]:
            if m in errors:
                bits.append(f"{m} ({errors[m]})")
            else:
                bits.append(str(m))
        parts.append("Could not import: " + ", ".join(bits))
    if not parts:
        parts.append("No orders imported")

    return {
        "ok": True,
        "requested": len(ids),
        "imported": len(imported),
        "found_order_ids": [x["order_id"] for x in imported],
        "missing_order_ids": missing,
        "orders_detail": imported,
        "errors": errors,
        "order_items": sum(int(x.get("item_count") or 0) for x in imported),
        "message": ". ".join(parts) + ".",
    }


def delete_imported_order(order_id: int) -> dict:
    """Delete a local purchase order (and its line items) by order number."""
    from db import delete_purchase_order

    return delete_purchase_order(int(order_id))


def schedule_bid(
    item_id: int,
    bid_amount: float | None = None,
    *,
    max_total: float | None = None,
) -> dict:
    """
    Favorite item + set max bid note (for bid_sniper).

    If max_total is provided, max_bid = max_total - shipping - handling
    (max total includes fees).
    """
    client = get_client()
    row = {"item_id": int(item_id)}
    # When setting max total, get best shipping estimate
    row = enrich_item_fees(row, client=client, estimate_shipping=True)
    if row.get("pickup_only") and not is_north_georgia_seller(row.get("seller")):
        raise ValueError(
            "Pickup-only items are only allowed for Goodwill of North Georgia"
        )
    ship = float(row.get("shipping_cost") or 0)
    hand = float(row.get("handling_cost") or 0)

    if max_total is not None:
        max_bid = max_bid_from_total(float(max_total), ship, hand)
        mt = float(max_total)
    elif bid_amount is not None:
        max_bid = round(float(bid_amount), 2)
        mt = round(max_bid + ship + hand, 2)
    else:
        raise ValueError("max_total or bid_amount required")

    note = build_max_note(
        max_bid=max_bid,
        max_total=mt,
        shipping_cost=ship,
        handling_cost=hand,
    )
    client.add_favorite(int(item_id), note=note)
    try:
        from db import ensure_schema, upsert_item

        conn = ensure_schema()
        row.update(
            {
                "max_bid": max_bid,
                "max_total": mt,
                "note": note,
                "source": "favorite",
                "is_favorite": True,
            }
        )
        # title etc may be missing — fetch light normalize
        try:
            detail = client.get_item_info(int(item_id))
            if isinstance(detail, dict):
                n = normalize_listing(detail, source="favorite")
                n.update(
                    {
                        "shipping_cost": ship,
                        "handling_cost": hand,
                        "fees_total": round(ship + hand, 2),
                        "max_bid": max_bid,
                        "max_total": mt,
                        "note": note,
                        "is_favorite": True,
                    }
                )
                if n.get("current_price") is not None:
                    n["total_est"] = round(float(n["current_price"]) + ship + hand, 2)
                upsert_item(conn, n)
            else:
                upsert_item(conn, row)
        except Exception:
            upsert_item(conn, row)
        conn.commit()
        conn.close()
    except Exception:
        pass
    return {
        "ok": True,
        "item_id": int(item_id),
        "max_bid": max_bid,
        "max_total": mt,
        "shipping_cost": ship,
        "handling_cost": hand,
        "fees_total": round(ship + hand, 2),
        "note": note,
        "message": (
            f"Max total ${mt:.2f} => bid ${max_bid:.2f} "
            f"(ship ${ship:.2f} + hand ${hand:.2f})"
        ),
    }


def set_max_bid_note(
    item_id: int,
    bid_amount: float | None = None,
    *,
    max_total: float | None = None,
) -> dict:
    """Set max bid; prefer max_total (includes shipping+handling)."""
    return schedule_bid(item_id, bid_amount=bid_amount, max_total=max_total)


def place_bid_now(item_id: int, bid_amount: float, dry_run: bool = False) -> dict:
    """Place a bid on ShopGoodwill. dry_run=True validates only (no bid)."""
    client = get_client()
    bid_info = client.get_item_bid_info(int(item_id))
    # Response shape varies — dig for sellerId
    seller_id = (
        bid_info.get("sellerId")
        or bid_info.get("sellerID")
        or (bid_info.get("data") or {}).get("sellerId")
        or (bid_info.get("item") or {}).get("sellerId")
    )
    if seller_id is None:
        detail = client.get_item_info(int(item_id))
        seller_id = (
            detail.get("sellerId")
            or detail.get("sellerID")
            or (detail.get("data") or {}).get("sellerId")
        )
    if seller_id is None:
        raise RuntimeError("Could not resolve sellerId for bid")

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "item_id": int(item_id),
            "bid_amount": float(bid_amount),
            "seller_id": int(seller_id),
            "message": "Dry-run only — no bid placed",
        }

    client.place_bid(int(item_id), float(bid_amount), int(seller_id))
    return {
        "ok": True,
        "dry_run": False,
        "item_id": int(item_id),
        "bid_amount": float(bid_amount),
        "seller_id": int(seller_id),
        "message": f"Bid of ${float(bid_amount):.2f} submitted for #{int(item_id)}",
    }


def get_item(item_id: int) -> dict:
    client = get_client()
    detail = client.get_item_info(int(item_id))
    # Flatten common nesting
    if isinstance(detail, dict) and "data" in detail and isinstance(detail["data"], dict):
        merged = {**detail, **detail["data"]}
    else:
        merged = detail if isinstance(detail, dict) else {"raw": detail}
    merged.setdefault("itemId", item_id)
    row = normalize_listing(merged, source="detail")
    row = enrich_item_fees(row, client=client)
    # Always prefer gallery from detail fields + download locally
    gal = fetch_item_gallery(int(item_id), client=client, download=True)
    row["thumbnails"] = gal.get("thumbnails") or []
    row["images"] = gal.get("images") or []
    row["image_url"] = gal.get("image_url") or ""
    row["image_count"] = gal.get("image_count") or 0
    try:
        from db import ensure_schema, upsert_item

        conn = ensure_schema()
        upsert_item(conn, row)
        conn.commit()
        conn.close()
    except Exception:
        pass
    return row


def _is_placeholder_image(url: str | None) -> bool:
    u = (url or "").lower().replace("\\", "/")
    if not u:
        return True
    return "no-image" in u or "noimage" in u or "no_image" in u


def _gallery_from_local_disk(item_id: int) -> dict:
    """Use photos already under IMAGES_DIR/<item_id>/ if present."""
    try:
        from images import item_image_dir, local_url
    except Exception:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
    d = item_image_dir(int(item_id))
    if not d.is_dir():
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
    files = sorted(
        f
        for f in d.iterdir()
        if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif")
    )
    if not files:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
    urls = [local_url(int(item_id), f.name) for f in files]
    return {
        "thumbnails": urls,
        "images": urls,
        "image_url": urls[0],
        "image_count": len(urls),
        "local": True,
        "source": "local_disk",
    }


def _gallery_from_homework(item_id: int) -> dict:
    """
    Optional fallback: a legacy SQL Server archive (SGW_Pictures) (CDN paths + local network files).
    Used only when ShopGoodwill has no real image.
    """
    try:
        import pyodbc
    except ImportError:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}

    try:
        drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
        if not drivers:
            return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
        driver = drivers[-1]
        from config import sqlserver_conn_str

        cs = sqlserver_conn_str(driver)
        if not cs:
            return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
        h = pyodbc.connect(cs, timeout=10)
        cur = h.cursor()
        cur.execute(
            "SELECT TOP 1 ImageServer FROM dbo.SGW_ImageServer ORDER BY ImageServerID"
        )
        row = cur.fetchone()
        base = (
            fix_sgw_image_url(row[0] if row else None)
            or "https://shopgoodwillimages.azureedge.net/production/"
        ).rstrip("/") + "/"
        cur.execute(
            """
            SELECT PictureURL, NetworkFolder, NetworkFileName
            FROM dbo.SGW_Pictures
            WHERE ItemID=?
            ORDER BY PictureID
            """,
            int(item_id),
        )
        pics = cur.fetchall()
        h.close()
    except Exception:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}

    if not pics:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}

    # Prefer already-downloaded network files
    from images import download_one, local_url

    urls: list[str] = []
    remote: list[str] = []
    for picture_url, net_folder, net_file in pics:
        if net_folder and net_file:
            p = Path(str(net_folder)) / str(net_file)
            if p.is_file() and p.stat().st_size > 0:
                # copy/link into standard IMAGES_DIR layout if needed
                try:
                    from images import item_image_dir

                    dest_dir = item_image_dir(int(item_id))
                    dest = dest_dir / p.name
                    if not dest.exists():
                        import shutil

                        shutil.copy2(p, dest)
                    urls.append(local_url(int(item_id), dest.name))
                    continue
                except Exception:
                    pass
        if picture_url:
            u = str(picture_url).strip().replace("\\", "/")
            if u.startswith("http"):
                remote.append(fix_sgw_image_url(u))
            else:
                remote.append(base + u.lstrip("/"))

    for i, u in enumerate(remote):
        if _is_placeholder_image(u):
            continue
        local = download_one(int(item_id), u, "hw", i)
        urls.append(local or u)

    if not urls:
        return {"thumbnails": [], "images": [], "image_url": "", "image_count": 0}
    return {
        "thumbnails": urls,
        "images": urls,
        "image_url": urls[0],
        "image_count": len(urls),
        "local": True,
        "source": "homework_pictures",
    }


def enrich_one_order_item_from_sgw(
    item_id: int,
    *,
    download: bool = True,
    use_homework_fallback: bool = True,
) -> dict:
    """
    Pull item detail + pictures from ShopGoodwill for one item_id and patch
    order_items / items (does not change price/shipping/handling/totals).
    """
    from db import ensure_schema, patch_order_items_enrichment, upsert_item

    iid = int(item_id)
    client = get_client()
    detail_raw = client.get_item_info(iid)
    if isinstance(detail_raw, dict) and isinstance(detail_raw.get("data"), dict):
        detail = {**detail_raw, **detail_raw["data"]}
    else:
        detail = detail_raw if isinstance(detail_raw, dict) else {}

    row = normalize_listing(detail, source="order_enrich") if detail else {"item_id": iid}
    row["item_id"] = iid

    gal = extract_gallery(detail)
    if download and not _is_placeholder_image(gal.get("image_url")):
        try:
            from images import materialize_gallery

            gal = materialize_gallery(
                iid,
                thumbnails=gal.get("thumbnails"),
                images=gal.get("images"),
                image_url=gal.get("image_url"),
            )
        except Exception:
            pass

    if _is_placeholder_image(gal.get("image_url")):
        local = _gallery_from_local_disk(iid)
        if local.get("image_count"):
            gal = local
        elif use_homework_fallback:
            hw = _gallery_from_homework(iid)
            if hw.get("image_count"):
                gal = hw

    image_url = gal.get("image_url") or ""
    if _is_placeholder_image(image_url):
        image_url = ""
    # Mark checked-but-empty so re-runs skip forever-missing SGW archives
    store_image = image_url if image_url else "sgw:no-image"

    title = (row.get("title") or detail.get("title") or "").strip()
    seller = (
        row.get("seller")
        or detail.get("sellerCompanyName")
        or detail.get("sellerName")
        or ""
    ).strip()
    seller_id = row.get("seller_id") or detail.get("sellerId")
    url = row.get("url") or f"https://shopgoodwill.com/item/{iid}"
    pickup = bool(row.get("pickup_only") or detail.get("pickupOnly"))

    patched = patch_order_items_enrichment(
        iid,
        {
            "title": title or None,
            "seller_name": seller or None,
            "seller_id": seller_id,
            "image_url": store_image,
            "url": url,
            "pickup_only": pickup,
        },
    )

    # Catalog item: store gallery + meta, don't force prices over purchase lines
    try:
        conn = ensure_schema()
        upsert_item(
            conn,
            {
                **row,
                "item_id": iid,
                "title": title or row.get("title"),
                "seller": seller or row.get("seller"),
                "seller_id": seller_id,
                "image_url": image_url or None,
                "thumbnails": gal.get("thumbnails") or [],
                "images": gal.get("images") or [],
                "image_count": gal.get("image_count") or (1 if image_url else 0),
                "url": url,
                "source": "order_enrich",
                "is_favorite": 0,
            },
        )
        conn.commit()
        conn.close()
    except Exception:
        pass

    return {
        "item_id": iid,
        "title": title,
        "seller": seller,
        "image_url": image_url,
        "image_count": gal.get("image_count") or (1 if image_url else 0),
        "image_source": gal.get("source") or ("none" if not image_url else "shopgoodwill"),
        "order_rows_patched": patched,
        "ok": bool(title or seller or image_url or patched),
    }


def enrich_order_items_from_sgw(
    *,
    missing_image_only: bool = True,
    source: str = "",
    limit: int = 0,
    delay_sec: float = 0.0,
    download: bool = True,
    use_homework_fallback: bool = True,
    progress_cb=None,
) -> dict:
    """
    Enrich order line items from ShopGoodwill item pages (details + pictures).

    delay_sec: extra pause between items. Global HTTP throttle (~1.5s) always
    applies via rate_limit on the SGW session.
    """
    import time

    from db import list_order_item_ids_needing_enrichment

    ids = list_order_item_ids_needing_enrichment(
        missing_image_only=missing_image_only,
        source=source or "",
        limit=limit,
    )
    results = {
        "ok": True,
        "requested": len(ids),
        "enriched": 0,
        "with_image": 0,
        "no_image": 0,
        "errors": 0,
        "items": [],
        "delay_sec": delay_sec,
    }
    for i, iid in enumerate(ids):
        try:
            info = enrich_one_order_item_from_sgw(
                iid,
                download=download,
                use_homework_fallback=use_homework_fallback,
            )
            if info.get("ok"):
                results["enriched"] += 1
            if info.get("image_url"):
                results["with_image"] += 1
            else:
                results["no_image"] += 1
            results["items"].append(info)
            if progress_cb:
                progress_cb(i + 1, len(ids), info)
        except Exception as e:
            results["errors"] += 1
            err = {"item_id": iid, "ok": False, "error": f"{type(e).__name__}: {e}"}
            results["items"].append(err)
            if progress_cb:
                progress_cb(i + 1, len(ids), err)
        if i < len(ids) - 1 and delay_sec > 0:
            time.sleep(float(delay_sec))

    results["message"] = (
        f"Enriched {results['enriched']}/{results['requested']} items "
        f"({results['with_image']} with images, {results['no_image']} no image, "
        f"{results['errors']} errors)."
    )
    return results


def _base_search_query() -> dict:
    return {
        "isSize": False,
        "isWeddingCatagory": "false",
        "isMultipleCategoryIds": False,
        "isFromHeaderMenuTab": False,
        "layout": "",
        "searchText": "",
        "selectedGroup": "",
        "selectedCategoryIds": "",
        "selectedSellerIds": "",
        "lowPrice": "0",
        "highPrice": "999999",
        "searchBuyNowOnly": "",
        "searchPickupOnly": "false",
        "searchNoPickupOnly": "false",
        "searchOneCentShippingOnly": "false",
        "searchDescriptions": "false",
        "searchClosedAuctions": "false",
        "closedAuctionEndingDate": "1/1/1",
        "closedAuctionDaysBack": "7",
        "searchCanadaShipping": "false",
        "searchInternationalShippingOnly": "false",
        "sortColumn": "1",
        "sortDescending": "false",
        "savedSearchId": 0,
        "useBuyerPrefs": "false",
        "searchUSOnlyShipping": "false",
        "categoryLevelNo": "1",
        "categoryLevel": 1,
        "categoryId": 0,
        "partNumber": "",
        "catIds": "",
    }


def _build_search_query(
    search_text: str = "",
    *,
    category_id: int | None = None,
    low_price: float | None = None,
    high_price: float | None = None,
) -> dict:
    query = _base_search_query()
    query["searchText"] = search_text or ""
    if category_id:
        query["categoryId"] = int(category_id)
        query["selectedCategoryIds"] = str(int(category_id))
        query["catIds"] = str(int(category_id))
    if low_price is not None:
        query["lowPrice"] = str(low_price)
    if high_price is not None:
        query["highPrice"] = str(high_price)
    return query


# --- Saved searches (config.json local + ShopGoodwill API) ---

_SAVED_SEARCH_DROP_ATTRS = {
    "price",
    "sort",
    "categoryName",
    "sellerName",
    "layout",
    "searchOption",
}

_SAVED_SEARCH_RENAME = {
    # API field -> ItemListing field
    "categoryLevelNum": "categoryLevelNo",
    "isWedding": "isWeddingCatagory",  # SGW typo is intentional
    "selectedCategoryIds": "catIds",
}

_SAVED_QUERY_DEFAULTS = {
    "isSize": False,
    "isWeddingCatagory": "false",
    "isMultipleCategoryIds": False,
    "isFromHeaderMenuTab": False,
    "layout": "",
    "searchText": "",
    "selectedGroup": "",
    "selectedCategoryIds": "",
    "selectedSellerIds": "",
    "lowPrice": "0",
    "highPrice": "999999",
    "searchBuyNowOnly": "",
    "searchPickupOnly": "false",
    "searchNoPickupOnly": "false",
    "searchOneCentShippingOnly": "false",
    "searchDescriptions": "false",
    "searchClosedAuctions": "false",
    "closedAuctionEndingDate": "1/1/1",
    "closedAuctionDaysBack": "7",
    "searchCanadaShipping": "false",
    "searchInternationalShippingOnly": "false",
    "sortColumn": "1",
    "page": "1",
    "pageSize": "40",
    "sortDescending": "false",
    "savedSearchId": 0,
    "useBuyerPrefs": "true",
    "searchUSOnlyShipping": "false",
    "categoryLevelNo": "1",
    "categoryLevel": 1,
    "categoryId": 0,
    "partNumber": "",
    "catIds": "",
}


def saved_search_to_query(saved_search: dict) -> dict:
    """
    Contort a GetSaveSearches row into an ItemListing query body
    for get_query_results / start_search_job.
    """
    q = dict(saved_search or {})
    for attr in list(_SAVED_SEARCH_DROP_ATTRS):
        q.pop(attr, None)

    # Apply renames without destroying values we still need
    # selectedCategoryIds in API may be the same as catIds path
    if "categoryLevelNum" in q and "categoryLevelNo" not in q:
        q["categoryLevelNo"] = q.get("categoryLevelNum")
    if "categoryLevelNum" in q and "categoryLevel" not in q:
        try:
            q["categoryLevel"] = int(q.get("categoryLevelNum") or 1)
        except (TypeError, ValueError):
            q["categoryLevel"] = 1
    if "isWedding" in q and "isWeddingCatagory" not in q:
        q["isWeddingCatagory"] = q.get("isWedding")

    # catIds / selectedCategoryIds
    cat_ids_raw = (
        q.get("catIds")
        or q.get("selectedCategoryIds")
        or q.get("categoryId")
        or ""
    )
    cat_ids_str = str(cat_ids_raw).strip()
    if cat_ids_str:
        q["catIds"] = cat_ids_str
        # ItemListing often wants selectedCategoryIds as the leaf (max) id
        try:
            parts = [int(x) for x in cat_ids_str.replace(" ", "").split(",") if x]
            if parts:
                leaf = max(parts)
                q["selectedCategoryIds"] = str(leaf)
                q["categoryId"] = leaf
        except ValueError:
            q["selectedCategoryIds"] = cat_ids_str

    for k, default in _SAVED_QUERY_DEFAULTS.items():
        if k not in q or q[k] is None or q[k] == "":
            # keep explicit false/0
            if k not in q:
                q[k] = default

    # Stringify common SGW string-bool fields lightly
    for k, v in list(q.items()):
        if isinstance(v, bool):
            q[k] = "true" if v else "false"
    return q


def api_saved_search_name(saved_search_id: int | str) -> str:
    return f"api:{int(saved_search_id)}"


def parse_api_saved_search_name(name: str) -> int | None:
    """Return savedSearchId if name is api:<id> or plain digits; else None."""
    s = (name or "").strip()
    if not s:
        return None
    if s.lower().startswith("api:"):
        s = s[4:].strip()
    if s.isdigit():
        try:
            return int(s)
        except ValueError:
            return None
    return None


def fetch_api_saved_searches() -> list[dict]:
    """
    Live saved searches from ShopGoodwill (SaveSearches/GetSaveSearches).
    Each entry: name, source='api', saved_search_id, query, summary fields.
    """
    client = get_client()
    raw = client.get_saved_searches()
    if not raw:
        return []
    if isinstance(raw, dict):
        # some responses nest under data already unwrapped by client
        raw = raw.get("data") or raw.get("items") or []
    if not isinstance(raw, list):
        return []

    out: list[dict] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        sid = (
            row.get("savedSearchId")
            or row.get("savedSearchID")
            or row.get("id")
        )
        if sid is None:
            continue
        try:
            sid_i = int(sid)
        except (TypeError, ValueError):
            continue
        query = saved_search_to_query(row)
        # Prefer a human label when SGW provides one
        label = (
            row.get("searchName")
            or row.get("name")
            or row.get("title")
            or (query.get("searchText") or "").strip()
            or f"Saved search #{sid_i}"
        )
        name = api_saved_search_name(sid_i)
        out.append(
            {
                "name": name,
                "label": str(label)[:120],
                "source": "api",
                "saved_search_id": sid_i,
                "searchText": query.get("searchText") or "",
                "selectedCategoryIds": query.get("selectedCategoryIds")
                or query.get("catIds")
                or "",
                "selectedSellerIds": query.get("selectedSellerIds") or "",
                "lowPrice": query.get("lowPrice"),
                "highPrice": query.get("highPrice"),
                "pageSize": query.get("pageSize") or 40,
                "searchNoPickupOnly": query.get("searchNoPickupOnly"),
                "searchDescriptions": query.get("searchDescriptions"),
                "query": query,
                "editable": False,
                "deletable": False,
            }
        )
    out.sort(key=lambda x: (str(x.get("label") or "").lower(), x.get("saved_search_id") or 0))
    return out


def list_local_saved_query_summaries() -> list[dict]:
    """Summaries for config.json saved_queries."""
    from config import get_saved_queries

    sq = get_saved_queries()
    out: list[dict] = []
    for name in sorted(sq.keys(), key=str.lower):
        q = sq[name] or {}
        if not isinstance(q, dict):
            q = {}
        out.append(
            {
                "name": name,
                "label": name,
                "source": "local",
                "saved_search_id": None,
                "searchText": q.get("searchText") or "",
                "selectedCategoryIds": q.get("selectedCategoryIds")
                or q.get("categoryId")
                or q.get("catIds")
                or "",
                "selectedSellerIds": q.get("selectedSellerIds") or "",
                "lowPrice": q.get("lowPrice"),
                "highPrice": q.get("highPrice"),
                "pageSize": q.get("pageSize") or 40,
                "searchNoPickupOnly": q.get("searchNoPickupOnly"),
                "searchDescriptions": q.get("searchDescriptions"),
                "query": q,
                "editable": True,
                "deletable": True,
            }
        )
    return out


def _parse_id_list(raw: Any) -> list[int]:
    """Parse comma/space-separated category or seller id strings into ints."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[int] = []
        for x in raw:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
        return out
    s = str(raw).strip()
    if not s:
        return []
    out = []
    for part in re.split(r"[,;\s]+", s):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            continue
    return out


def category_ids_display_label(raw_ids: Any) -> str:
    """
    Human category name(s) for a saved-query category filter.
    Uses leaf ids (ignores path placeholders -1/0). Falls back to id if unknown.
    """
    ids = [i for i in _parse_id_list(raw_ids) if i > 0]
    if not ids:
        return "All"
    # Distinct positive ids in order (path placeholders -1/0 already dropped)
    seen: set[int] = set()
    unique: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            unique.append(i)
    try:
        from db import list_categories_db

        name_by_id = {
            int(r["category_id"]): (r.get("name") or "").strip()
            for r in list_categories_db()
            if r.get("category_id") is not None
        }
    except Exception:
        name_by_id = {}

    labels: list[str] = []
    for cid in unique:
        name = name_by_id.get(cid)
        labels.append(name if name else str(cid))
    return labels[0] if len(labels) == 1 else ", ".join(labels)


def seller_ids_display_label(raw_ids: Any) -> str:
    """
    Saved-query seller filter as GA vs non-GA.
    GA = only Goodwill of North Georgia (sellerId 339).
    Anything else (all sellers, other sellers, empty) = non-GA.
    """
    ids = [i for i in _parse_id_list(raw_ids) if i > 0]
    if not ids:
        return "non-GA"
    ng = int(NORTH_GEORGIA_SELLER_ID)
    if all(i == ng for i in ids):
        return "GA"
    return "non-GA"


def enrich_saved_query_summary(q: dict) -> dict:
    """Add category_label / seller_label for UI (mutates and returns q)."""
    cat_raw = (
        q.get("selectedCategoryIds")
        or q.get("categoryId")
        or q.get("catIds")
        or ""
    )
    seller_raw = q.get("selectedSellerIds") or ""
    # Prefer full query body when present (local/API summaries embed it)
    body = q.get("query") if isinstance(q.get("query"), dict) else None
    if body:
        cat_raw = (
            body.get("selectedCategoryIds")
            or body.get("categoryId")
            or body.get("catIds")
            or cat_raw
        )
        seller_raw = body.get("selectedSellerIds") or seller_raw
    q["category_label"] = category_ids_display_label(cat_raw)
    q["seller_label"] = seller_ids_display_label(seller_raw)
    return q


def list_all_saved_queries(*, include_api: bool = True) -> dict:
    """
    Merged list: local config.json queries + optional SGW API saved searches.
    API failures are non-fatal (returned in api_error).
    """
    local = list_local_saved_query_summaries()
    api_list: list[dict] = []
    api_error = None
    if include_api:
        try:
            api_list = fetch_api_saved_searches()
        except Exception as e:
            api_error = str(e)
            api_list = []
    # Local first, then API (skip API names that collide with local keys)
    local_names = {x["name"] for x in local}
    merged = list(local)
    for a in api_list:
        if a["name"] in local_names:
            # rare: user named a local query "api:123"
            a = dict(a)
            a["name"] = f"api:{a['saved_search_id']}:sgw"
        merged.append(a)
    for q in merged:
        enrich_saved_query_summary(q)
    return {
        "ok": True,
        "queries": merged,
        "count": len(merged),
        "local_count": len(local),
        "api_count": len(api_list),
        "api_error": api_error,
        "names": [q["name"] for q in merged],
    }


def resolve_saved_query(name: str) -> dict:
    """
    Resolve a saved query by name.
    Returns {ok, name, source, query, label, ...} or raises KeyError/RuntimeError.
    """
    from config import get_saved_queries

    name = (name or "").strip()
    if not name:
        raise KeyError("empty query name")

    # Prefer local config first
    sq = get_saved_queries()
    if name in sq and isinstance(sq[name], dict):
        return {
            "ok": True,
            "name": name,
            "label": name,
            "source": "local",
            "saved_search_id": None,
            "query": dict(sq[name]),
        }

    sid = parse_api_saved_search_name(name)
    if sid is not None:
        for entry in fetch_api_saved_searches():
            if entry.get("saved_search_id") == sid or entry.get("name") == name:
                return {
                    "ok": True,
                    "name": entry["name"],
                    "label": entry.get("label") or entry["name"],
                    "source": "api",
                    "saved_search_id": entry.get("saved_search_id"),
                    "query": dict(entry.get("query") or {}),
                }
        raise KeyError(f"API saved search not found: {name}")

    # Fallback: match API by label
    try:
        for entry in fetch_api_saved_searches():
            if (entry.get("label") or "").lower() == name.lower():
                return {
                    "ok": True,
                    "name": entry["name"],
                    "label": entry.get("label") or entry["name"],
                    "source": "api",
                    "saved_search_id": entry.get("saved_search_id"),
                    "query": dict(entry.get("query") or {}),
                }
    except Exception:
        pass

    raise KeyError(f"Not found: {name}")


def fetch_search_listing_pages(
    search_text: str = "",
    page_size: int = 40,
    max_pages: int = 2,
    *,
    category_id: int | None = None,
    low_price: float | None = None,
    high_price: float | None = None,
    query_json: dict | None = None,
    progress_cb=None,
) -> tuple[list[dict], dict]:
    """
    Fetch search results using Shopgoodwill.get_query_results().
    Returns (raw_item_dicts, meta) where meta includes sgw_item_count.
    progress_cb(message, meta) optional.

    If query_json is provided (saved_queries entry), use it as the base
    SGW ItemListing body instead of building from search_text/category.
    """
    client = get_client()
    if isinstance(query_json, dict) and query_json:
        query = dict(query_json)
        # normalize a few common fields
        if search_text:
            query["searchText"] = search_text
        try:
            page_size = int(query.get("pageSize") or page_size or 40)
        except (TypeError, ValueError):
            page_size = page_size or 40
    else:
        query = _build_search_query(
            search_text,
            category_id=category_id,
            low_price=low_price,
            high_price=high_price,
        )
    page_size = max(1, min(int(page_size or 40), 80))
    max_pages_i = max(1, min(int(max_pages or 2), 50))

    listings = client.get_query_results(
        query,
        page_size=page_size,
        max_pages=max_pages_i,
        progress_callback=progress_cb,
    )
    meta = getattr(client, "_last_query_meta", None) or {}
    meta = {
        "sgw_item_count": meta.get("sgw_item_count"),
        "pages_fetched": meta.get("pages_fetched") or 0,
        "listed": len(listings),
        "page_size": page_size,
        "max_pages": max_pages_i,
        "via": "get_query_results",
    }
    if progress_cb:
        n = len(listings)
        sgw_n = meta.get("sgw_item_count")
        progress_cb(
            f"get_query_results finished: {n} item(s)"
            + (f" (SGW reports {sgw_n} total)" if sgw_n is not None else ""),
            {
                "phase": "listing",
                "pages_fetched": meta.get("pages_fetched") or 0,
                "sgw_item_count": sgw_n,
                "listed": n,
            },
        )
    return listings, meta


def search_listings(
    search_text: str = "",
    page_size: int = 40,
    max_pages: int = 2,
    *,
    category_id: int | None = None,
    low_price: float | None = None,
    high_price: float | None = None,
    enrich_fees: bool = True,
    persist: bool = True,
) -> list[dict]:
    """Fetch new items via shopgoodwill.Shopgoodwill.get_query_results()."""
    raw_listings, meta = fetch_search_listing_pages(
        search_text,
        page_size=page_size,
        max_pages=max_pages,
        category_id=category_id,
        low_price=low_price,
        high_price=high_price,
    )
    rows = [normalize_listing(r, source="search") for r in raw_listings]
    if category_id:
        for r in rows:
            if not r.get("category_id"):
                r["category_id"] = int(category_id)
    # Earliest end first, then one-by-one info + all pictures
    rows = sort_items_by_end_time_asc(rows)
    if enrich_fees and rows:
        # Detail for handling/listed ship + pickupOnly + download images for cache
        # Enrich all rows so pickup-only can be filtered reliably
        rows = enrich_rows_with_fees(rows, estimate_shipping=True, max_workers=1)
    rows = filter_pickup_policy(rows)
    if persist and rows:
        try:
            from db import upsert_items

            upsert_items(rows)
        except Exception:
            pass
    # Drop old unbid closed listings from local cache (and their pictures)
    try:
        purge = purge_stale_unbid_items(days=30)
    except Exception:
        purge = None
    # Return rows; purge summary is separate via search API wrapper
    if purge is not None:
        # stash on empty list via attribute so API can read without mutating items
        try:
            setattr(search_listings, "_last_purge", purge)
            setattr(search_listings, "_last_list_meta", meta)
        except Exception:
            pass
    return rows


# ---------------------------------------------------------------------------
# Progressive browse/search jobs (live UI progress)
# ---------------------------------------------------------------------------
_search_jobs: dict[str, dict] = {}
_search_jobs_lock = threading.Lock()


def _search_job_snapshot(job: dict) -> dict:
    total = int(job.get("total") or 0)
    done = int(job.get("done") or 0)
    return {
        "ok": True,
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "phase": job.get("phase"),
        "message": job.get("message"),
        "total": total,
        "done": done,
        "sgw_item_count": job.get("sgw_item_count"),
        "pages_fetched": job.get("pages_fetched") or 0,
        "listed": job.get("listed") or 0,
        "listed_before_filter": job.get("listed_before_filter"),
        "days": job.get("days"),
        "recent_first": job.get("recent_first"),
        "errors": job.get("errors") or 0,
        "removed_pickup": job.get("removed_pickup") or 0,
        "current_item_id": job.get("current_item_id"),
        "current_title": job.get("current_title"),
        "active": list(job.get("active") or []),  # currently processing
        "recent_done": list(job.get("recent_done") or [])[-8:],
        "images_pending": int(job.get("images_pending") or 0),
        "query_name": job.get("query_name"),
        "source_label": job.get("source_label"),
        "count": len(job.get("items") or []),
        "items": list(job.get("items") or []),
        "purge_stale": job.get("purge_stale"),
        "error": job.get("error"),
        "finished": job.get("status") in ("done", "error", "cancelled"),
        "percent": (
            100
            if job.get("status") in ("done", "cancelled")
            else (
                min(55, int(15 + (40 * done / total)))
                if total and job.get("phase") in ("data", "enriching")
                else (
                    min(99, int(55 + (44 * done / total)))
                    if total and job.get("phase") == "images"
                    else (
                        min(40, 5 + 10 * int(job.get("pages_fetched") or 0))
                        if job.get("phase") == "listing"
                        else 5
                    )
                )
            )
        ),
    }


def get_search_job(job_id: str) -> dict | None:
    with _search_jobs_lock:
        job = _search_jobs.get(job_id)
        if not job:
            return None
        return _search_job_snapshot(job)


def cancel_search_job(job_id: str) -> bool:
    with _search_jobs_lock:
        job = _search_jobs.get(job_id)
        if not job:
            return False
        job["cancel"] = True
        if job.get("status") == "running":
            job["message"] = "Cancel requested…"
        return True


def start_search_job(
    search_text: str = "",
    page_size: int = 40,
    max_pages: int = 2,
    *,
    category_id: int | None = None,
    low_price: float | None = None,
    high_price: float | None = None,
    query_json: dict | None = None,
    query_name: str | None = None,
    days: int | None = None,
    recent_first: bool = False,
) -> dict:
    """
    Start a progressive search:
      1) quick listing from SGW search API (get_query_results)
      2) background detail+image cache per item (paced)
    Returns job snapshot with initial items immediately.

    query_json: optional full SGW query body (from config saved_queries).
    days: if set, only keep items ending within that many days.
    recent_first: SGW sort = Newly Listed; process/display newest first
                  (default pipeline is earliest end first).
    """
    import uuid

    days_i = None
    if days is not None:
        try:
            days_i = max(1, min(int(days), 90))
        except (TypeError, ValueError):
            days_i = None

    job_id = uuid.uuid4().hex[:12]
    job: dict = {
        "job_id": job_id,
        "status": "running",
        "phase": "listing",
        "message": "Getting item count from ShopGoodwill…",
        "total": 0,
        "done": 0,
        "sgw_item_count": None,
        "pages_fetched": 0,
        "listed": 0,
        "errors": 0,
        "removed_pickup": 0,
        "current_item_id": None,
        "current_title": None,
        "active": [],  # [{item_id, title, status}]
        "recent_done": [],  # last few completed lines
        "images_pending": 0,
        "items": [],
        "purge_stale": None,
        "cancel": False,
        "error": None,
        "query_name": query_name,
        "source_label": query_name or "search",
        "days": days_i,
        "recent_first": bool(recent_first),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with _search_jobs_lock:
        # prune old finished jobs (keep last 8)
        finished = [k for k, v in _search_jobs.items() if v.get("status") in ("done", "error", "cancelled")]
        for k in finished[:-8]:
            _search_jobs.pop(k, None)
        _search_jobs[job_id] = job

    def _run():
        try:
            def on_list_progress(message: str, meta: dict | None = None):
                with _search_jobs_lock:
                    if job.get("cancel"):
                        return
                    job["phase"] = "listing"
                    job["message"] = message
                    if meta:
                        if meta.get("sgw_item_count") is not None:
                            job["sgw_item_count"] = meta.get("sgw_item_count")
                        if meta.get("pages_fetched") is not None:
                            job["pages_fetched"] = meta.get("pages_fetched")
                        if meta.get("listed") is not None:
                            job["listed"] = meta.get("listed")

            with _search_jobs_lock:
                job["message"] = "get_query_results: getting item count from ShopGoodwill…"
                job["phase"] = "listing"

            # Optionally force SGW "Time: Newly Listed" (sortColumn 1 | descending)
            qj = dict(query_json) if isinstance(query_json, dict) else None
            if recent_first:
                if qj is None:
                    qj = _build_search_query(
                        search_text,
                        category_id=category_id,
                        low_price=low_price,
                        high_price=high_price,
                    )
                qj["sortColumn"] = "1"
                qj["sortDescending"] = "true"

            raw_listings, list_meta = fetch_search_listing_pages(
                search_text,
                page_size=page_size,
                max_pages=max_pages,
                category_id=category_id,
                low_price=low_price,
                high_price=high_price,
                query_json=qj if qj is not None else query_json,
                progress_cb=on_list_progress,
            )
            source_label = f"saved_query:{query_name}" if query_name else "search"
            rows = [normalize_listing(r, source=source_label) for r in raw_listings]
            if category_id:
                for r in rows:
                    if not r.get("category_id"):
                        r["category_id"] = int(category_id)
            # Prefer categoryId from saved query when present
            if isinstance(query_json, dict) or isinstance(qj, dict):
                src_q = qj if isinstance(qj, dict) else query_json
                try:
                    qcid = int(src_q.get("categoryId") or src_q.get("selectedCategoryIds") or 0)
                except (TypeError, ValueError):
                    qcid = 0
                if qcid:
                    for r in rows:
                        if not r.get("category_id"):
                            r["category_id"] = qcid

            listed_before_filter = len(rows)
            if days_i is not None:
                rows = filter_items_ending_within_days(rows, days_i)

            # Always process by bid end date — earliest ending first.
            # (SGW listing may still use Newly Listed for discovery when recent_first.)
            rows = sort_items_by_end_time_asc(rows)

            # Persist thin listings so UI can show them immediately
            try:
                from db import upsert_items

                if rows:
                    upsert_items(rows)
            except Exception:
                pass

            order_label = "earliest end first"
            days_label = f", ending within {days_i}d" if days_i else ""

            with _search_jobs_lock:
                if job.get("cancel"):
                    job["status"] = "cancelled"
                    job["message"] = "Cancelled"
                    job["phase"] = "cancelled"
                    return
                n = len(rows)
                sgw_n = list_meta.get("sgw_item_count")
                job["items"] = list(rows)
                job["total"] = n
                job["listed"] = n
                job["listed_before_filter"] = listed_before_filter
                job["sgw_item_count"] = sgw_n
                job["pages_fetched"] = list_meta.get("pages_fetched") or 0
                job["done"] = 0
                job["phase"] = "data"
                if not rows:
                    job["message"] = (
                        f"No listings found{days_label}."
                        if days_i
                        else "No listings found."
                    )
                elif sgw_n and sgw_n > listed_before_filter:
                    job["message"] = (
                        f"Found {n} item(s) ({order_label}{days_label}). "
                        f"Listed {listed_before_filter} of SGW {sgw_n}. "
                        f"Phase 1/2: item data…"
                    )
                else:
                    job["message"] = (
                        f"Found {n} item(s) ({order_label}{days_label}). "
                        f"Phase 1/2: item data…"
                    )

            if not rows:
                with _search_jobs_lock:
                    job["status"] = "done"
                    job["phase"] = "done"
                    job["message"] = "No listings found."
                try:
                    job["purge_stale"] = purge_stale_unbid_items(days=30)
                except Exception:
                    pass
                return

            client = get_client()
            # Two phases:
            #   1) ALL item data (earliest end first), up to N concurrent
            #   2) ALL pictures in the same order (earliest end first)
            import time
            from concurrent.futures import ThreadPoolExecutor, as_completed

            workers = max(1, min(int(ITEM_PIPELINE_CONCURRENCY or 10), 10))
            stagger = float(ITEM_PIPELINE_STAGGER_SEC or 0.15)
            results_by_id: dict[int, dict] = {}
            done_count = 0
            pub_lock = threading.Lock()

            def _ordered_items() -> list[dict]:
                ordered = []
                for r in rows:
                    iid = r.get("item_id")
                    if iid is not None and int(iid) in results_by_id:
                        ordered.append(results_by_id[int(iid)])
                    else:
                        ordered.append(r)
                return ordered

            def _publish_state(message: str | None = None, *, done: int | None = None):
                with _search_jobs_lock:
                    job["items"] = _ordered_items()
                    if done is not None:
                        job["done"] = done
                    else:
                        job["done"] = done_count
                    if message:
                        job["message"] = message

            def _set_active(iid, title: str, status: str, detail: str):
                with _search_jobs_lock:
                    active = [
                        a
                        for a in (job.get("active") or [])
                        if int(a.get("item_id") or 0) != int(iid or 0)
                    ]
                    active.append(
                        {
                            "item_id": iid,
                            "title": (title or str(iid))[:48],
                            "status": status,
                            "detail": detail,
                        }
                    )
                    job["active"] = active[-12:]
                    job["current_item_id"] = iid
                    job["current_title"] = (title or str(iid))[:48]

            def _clear_active(iid):
                with _search_jobs_lock:
                    job["active"] = [
                        a
                        for a in (job.get("active") or [])
                        if int(a.get("item_id") or 0) != int(iid or 0)
                    ]

            # ---------- Phase 1: item data only (no images) ----------
            def _process_data(raw: dict) -> tuple[str, dict | None, str]:
                title = (raw.get("title") or "")[:48]
                iid = raw.get("item_id")
                _set_active(iid, title, "data", "fetching detail + shipping…")
                try:
                    enriched = process_item_first_time(
                        dict(raw),
                        client=client,
                        estimate_shipping=True,
                        background_images=False,  # images in phase 2
                    )
                    _clear_active(iid)
                    if not allow_item_for_seller_policy(enriched):
                        return (
                            "skip",
                            None,
                            f"skipped pickup-only — {title or raw.get('item_id')}",
                        )
                    enriched = dict(enriched)
                    enriched["images_pending"] = True
                    return (
                        "ok",
                        enriched,
                        f"data saved — {title or enriched.get('item_id')}",
                    )
                except Exception as e:
                    _clear_active(iid)
                    return (
                        "err",
                        dict(raw),
                        f"error {type(e).__name__} — {title or raw.get('item_id')}",
                    )

            with _search_jobs_lock:
                job["phase"] = "data"
                job["message"] = (
                    f"Phase 1/2 · Item data ({workers} concurrent, "
                    f"earliest end first)…"
                )
                job["active"] = []
                job["recent_done"] = []
                job["images_pending"] = 0

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {}
                for i, raw in enumerate(list(rows)):
                    with _search_jobs_lock:
                        if job.get("cancel"):
                            break
                    if i > 0:
                        time.sleep(stagger)
                    with _search_jobs_lock:
                        if job.get("cancel"):
                            break
                        title = (raw.get("title") or "")[:48]
                        end_lbl = (
                            raw.get("end_time_est")
                            or raw.get("end_time_utc")
                            or ""
                        )[:22]
                        job["message"] = (
                            f"Phase 1/2 · data {i + 1}/{job['total']}: "
                            f"{title or raw.get('item_id')}"
                            + (f" · ends {end_lbl}" if end_lbl else "")
                            + f" · {workers} concurrent"
                        )
                    futs[ex.submit(_process_data, raw)] = (i, raw)

                for fut in as_completed(futs):
                    i, raw = futs[fut]
                    try:
                        status, enriched, msg_bit = fut.result()
                    except Exception as e:
                        status, enriched, msg_bit = (
                            "err",
                            dict(raw),
                            f"error {type(e).__name__}",
                        )
                    with pub_lock:
                        done_count += 1
                        title = (
                            (enriched or raw).get("title")
                            or raw.get("title")
                            or str(raw.get("item_id"))
                        )[:48]
                        with _search_jobs_lock:
                            rd = list(job.get("recent_done") or [])
                            rd.append(
                                {
                                    "item_id": raw.get("item_id"),
                                    "title": title,
                                    "status": status,
                                    "detail": msg_bit,
                                }
                            )
                            job["recent_done"] = rd[-12:]
                        if status == "skip":
                            with _search_jobs_lock:
                                job["removed_pickup"] = (
                                    job.get("removed_pickup") or 0
                                ) + 1
                        elif status == "err":
                            with _search_jobs_lock:
                                job["errors"] = (job.get("errors") or 0) + 1
                            if enriched and enriched.get("item_id") is not None:
                                results_by_id[int(enriched["item_id"])] = enriched
                        else:
                            if enriched and enriched.get("item_id") is not None:
                                results_by_id[int(enriched["item_id"])] = enriched
                        active_titles = [
                            a.get("title") or str(a.get("item_id"))
                            for a in (job.get("active") or [])
                            if a.get("status") == "data"
                        ]
                        _publish_state(
                            f"Phase 1/2 · data {done_count}/{job['total']}: {msg_bit}"
                            + (
                                f" · now: {', '.join(active_titles[:4])}"
                                if active_titles
                                else ""
                            )
                        )

            # Rebuild rows in earliest-end order using enriched data only
            kept: list[dict] = []
            for r in rows:
                iid = r.get("item_id")
                if iid is None:
                    continue
                iid = int(iid)
                if iid in results_by_id:
                    kept.append(results_by_id[iid])
            kept = sort_items_by_end_time_asc(kept)

            with _search_jobs_lock:
                if job.get("cancel"):
                    job["status"] = "cancelled"
                    job["phase"] = "cancelled"
                    job["message"] = (
                        f"Cancelled after data phase "
                        f"({done_count}/{job['total']})"
                    )
                    job["items"] = kept
                    return
                job["items"] = list(kept)
                job["total"] = len(kept)
                job["done"] = 0
                job["phase"] = "images"
                job["message"] = (
                    f"Phase 2/2 · Pictures for {len(kept)} item(s) "
                    f"(earliest end first, {workers} concurrent)…"
                )
                job["active"] = []
                job["images_pending"] = len(kept)

            if not kept:
                try:
                    purge = purge_stale_unbid_items(days=30)
                except Exception:
                    purge = None
                with _search_jobs_lock:
                    job["status"] = "done"
                    job["phase"] = "done"
                    job["purge_stale"] = purge
                    job["message"] = "Done: no items after filters."
                return

            # ---------- Phase 2: pictures in same order (earliest end first) ----------
            def _download_images(row: dict) -> tuple[int, dict, str]:
                iid = int(row["item_id"])
                title = (row.get("title") or str(iid))[:48]
                _set_active(iid, title, "images", "downloading pictures…")
                try:
                    gal = fetch_item_gallery(iid, client=client, download=True)
                    if gal.get("image_url") and not _is_placeholder_image(
                        gal.get("image_url")
                    ):
                        from db import ensure_schema, _j, _now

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
                                iid,
                            ),
                        )
                        conn.commit()
                        conn.close()
                        merged = dict(row)
                        merged["image_url"] = gal.get("image_url")
                        merged["thumbnails"] = gal.get("thumbnails") or []
                        merged["images"] = gal.get("images") or []
                        merged["image_count"] = gal.get("image_count") or 0
                        merged["images_pending"] = False
                        nimg = merged["image_count"]
                        _clear_active(iid)
                        return iid, merged, f"{nimg} picture(s) — {title}"
                    _clear_active(iid)
                    merged = dict(row)
                    merged["images_pending"] = False
                    return iid, merged, f"no pictures — {title}"
                except Exception as e:
                    _clear_active(iid)
                    merged = dict(row)
                    merged["images_pending"] = False
                    return iid, merged, f"image error {type(e).__name__} — {title}"

            img_done = 0
            img_by_id: dict[int, dict] = {int(r["item_id"]): dict(r) for r in kept}

            # Submit image jobs in earliest-end order; pool runs up to `workers`
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {}
                for i, row in enumerate(kept):
                    with _search_jobs_lock:
                        if job.get("cancel"):
                            break
                    if i > 0:
                        time.sleep(stagger)
                    with _search_jobs_lock:
                        if job.get("cancel"):
                            break
                        title = (row.get("title") or "")[:48]
                        end_lbl = (
                            row.get("end_time_est") or row.get("end_time_utc") or ""
                        )[:22]
                        job["message"] = (
                            f"Phase 2/2 · pictures {i + 1}/{len(kept)}: "
                            f"{title or row.get('item_id')}"
                            + (f" · ends {end_lbl}" if end_lbl else "")
                            + f" · {workers} concurrent"
                        )
                    futs[ex.submit(_download_images, row)] = (i, row)

                for fut in as_completed(futs):
                    try:
                        iid, merged, msg_bit = fut.result()
                    except Exception as e:
                        i, row = futs[fut]
                        iid = int(row.get("item_id") or 0)
                        merged = dict(row)
                        merged["images_pending"] = False
                        msg_bit = f"image error {type(e).__name__}"
                    with pub_lock:
                        img_done += 1
                        if iid:
                            img_by_id[int(iid)] = merged
                        # rebuild items in earliest-end order
                        ordered = [
                            img_by_id.get(int(r["item_id"]), r)
                            for r in kept
                            if r.get("item_id") is not None
                        ]
                        with _search_jobs_lock:
                            job["items"] = ordered
                            job["done"] = img_done
                            job["images_pending"] = max(0, len(kept) - img_done)
                            rd = list(job.get("recent_done") or [])
                            rd.append(
                                {
                                    "item_id": iid,
                                    "title": (merged.get("title") or str(iid))[:48],
                                    "status": "images_done",
                                    "detail": msg_bit,
                                }
                            )
                            job["recent_done"] = rd[-12:]
                            job["message"] = (
                                f"Phase 2/2 · pictures {img_done}/{len(kept)}: "
                                f"{msg_bit}"
                            )

            kept = sort_items_by_end_time_asc(
                [
                    img_by_id.get(int(r["item_id"]), r)
                    for r in kept
                    if r.get("item_id") is not None
                ]
            )

            try:
                purge = purge_stale_unbid_items(days=30)
            except Exception:
                purge = None
            with _search_jobs_lock:
                if job.get("cancel"):
                    job["status"] = "cancelled"
                    job["phase"] = "cancelled"
                    job["message"] = (
                        f"Cancelled during pictures "
                        f"({img_done}/{len(kept) or job.get('total')})"
                    )
                    job["items"] = kept
                    return
                job["items"] = kept
                job["done"] = len(kept)
                job["total"] = len(kept)
                job["images_pending"] = 0
                job["purge_stale"] = purge
                job["status"] = "done"
                job["phase"] = "done"
                job["current_item_id"] = None
                job["current_title"] = None
                job["active"] = []
                purged_n = (purge or {}).get("deleted_items") or 0
                job["message"] = (
                    f"Done: {len(kept)} item(s) — data then pictures "
                    f"(earliest end first)"
                    + (
                        f", {job['removed_pickup']} pickup-only hidden"
                        if job.get("removed_pickup")
                        else ""
                    )
                    + (f", {job['errors']} error(s)" if job.get("errors") else "")
                    + (f", purged {purged_n} old unbid" if purged_n else "")
                    + "."
                )
        except Exception as e:
            with _search_jobs_lock:
                job["status"] = "error"
                job["phase"] = "error"
                job["error"] = f"{type(e).__name__}: {e}"
                job["message"] = f"Search failed: {e}"

    t = threading.Thread(target=_run, name=f"sgw-search-{job_id}", daemon=True)
    t.start()
    return get_search_job(job_id) or _search_job_snapshot(job)


def get_categories(*, refresh: bool = False) -> list[dict]:
    """
    Category tree for Browse tab.
    Cached in SQLite; refresh pulls from a lightweight search response.
    """
    from db import list_categories_db, upsert_categories

    if not refresh:
        cached = list_categories_db()
        if cached:
            return _build_category_tree(cached)

    client = get_client()
    query = _base_search_query()
    query["page"] = 1
    query["pageSize"] = 1
    res = client.shopgoodwill_session.post(
        shopgoodwill.Shopgoodwill.API_ROOT + "/Search/ItemListing", json=query
    )
    data = res.json()
    clm = data.get("categoryListModel") or {}
    models = clm.get("categoryModel") or []
    if models:
        upsert_categories(models)
    # re-read flat + tree
    flat = list_categories_db()
    return _build_category_tree(flat) if flat else models


def _build_category_tree(flat: list[dict]) -> list[dict]:
    by_id: dict[int, dict] = {}
    for r in flat:
        try:
            cid = int(r["category_id"])
        except (TypeError, ValueError, KeyError):
            continue
        name = (r.get("name") or "").strip()
        if cid == 0 and not name:
            continue
        by_id[cid] = {
            "categoryId": cid,
            "parentId": r.get("parent_id"),
            "name": name or f"Category {cid}",
            "levelNumber": int(r.get("level_number") or 1),
            "shortName": r.get("short_name"),
            "openItemCount": r.get("open_item_count") or 0,
            "children": [],
        }

    # Attach non-root nodes to parents; roots are level 1 (or parent -1/0/missing)
    roots: list[dict] = []
    for cid, node in by_id.items():
        level = int(node.get("levelNumber") or 1)
        try:
            pid_i = int(node.get("parentId")) if node.get("parentId") is not None else -1
        except (TypeError, ValueError):
            pid_i = -1

        if level == 1 or pid_i in (-1, 0) or pid_i not in by_id:
            if level == 1:
                roots.append(node)
            continue
        parent = by_id.get(pid_i)
        if parent is not None and node not in parent["children"]:
            parent["children"].append(node)

    # Fallback: any level-1 not already in roots
    root_ids = {n["categoryId"] for n in roots}
    for cid, node in by_id.items():
        if int(node.get("levelNumber") or 0) == 1 and cid not in root_ids:
            roots.append(node)

    roots.sort(key=lambda n: (n.get("name") or "").lower())
    for n in by_id.values():
        n["children"].sort(key=lambda c: (c.get("name") or "").lower())
    return roots


def sniper_settings() -> dict:
    cfg = load_legacy_config()
    bs = cfg.get("bid_sniper") or {}
    return {
        "refresh_seconds": bs.get("refresh_seconds", 300),
        "bid_snipe_time_delta": bs.get("bid_snipe_time_delta", "30 seconds"),
        "alert_time_deltas": bs.get("alert_time_deltas") or [],
        "friend_list": bs.get("friend_list") or [],
        "favorite_default_note": bs.get("favorite_default_note"),
    }
