"""
ShopGoodwill review / bidding UI (Flask).

  python app.py

Listens on 0.0.0.0:5056 by default (see config.py / .env).
"""
from __future__ import annotations

import sys
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

from config import (
    LOCAL_STORES,
    DISPLAY_TZ,
    HOST,
    LEGACY_CONFIG,
    PORT,
    SGW_SHIP_ZIP,
    STATIC_DIR,
    delete_saved_query,
    ensure_data_dir,
    ensure_images_dir,
    get_morning_query_checklist,
    get_saved_queries,
    set_morning_query_checklist,
    set_saved_query,
)
from db import (
    db_stats,
    ensure_schema,
    list_items_db,
    list_order_item_category_options,
    list_order_items_db,
    list_purchase_orders_db,
    order_reports_db,
    set_item_dont_care,
    set_order_item_categories,
)
from image_search import search_purchased_items_by_image
from images import resolve_media_file
from sgw_service import (
    backfill_missing_order_sellers,
    cancel_search_job,
    client_status,
    delete_imported_order,
    enrich_order_items_from_sgw,
    fetch_item_gallery,
    format_est,
    get_bidding_enrich_job,
    get_categories,
    get_item,
    get_search_job,
    import_orders_by_ids,
    list_all_saved_queries,
    list_bidding_items,
    list_cached_items,
    list_dont_care_items,
    list_favorites,
    delete_items_safe,
    place_bid_now,
    process_item_first_time,
    purge_stale_unbid_items,
    refresh_items_live,
    resolve_saved_query,
    schedule_bid,
    search_listings,
    set_max_bid_note,
    sniper_settings,
    start_bidding_enrich_job,
    start_search_job,
    sync_open_favorites_to_bidding,
    sync_purchase_orders,
)

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/health")
def health():
    ensure_data_dir()
    ensure_schema()
    st = client_status()
    now_et = datetime.now(ZoneInfo(DISPLAY_TZ))
    stats = db_stats()
    return jsonify(
        {
            "ok": True,
            "service": "shopgoodwill",
            "auth": st,
            "db": stats,
            "ship_zip": SGW_SHIP_ZIP,
            "local_stores": LOCAL_STORES,
            "server_time_utc": datetime.now(timezone.utc).isoformat(),
            "server_time_est": format_est(datetime.now(timezone.utc)),
            "clock_et": now_et.strftime("%Y-%m-%d %I:%M:%S %p %Z"),
        }
    )


@app.get("/api/bidding")
def api_bidding():
    """
    Bidding tab: open favorites + active bidded items.
    type=close still returns closed favorites only (legacy Closed favorites tab).
    """
    fav_type = (request.args.get("type") or "open").strip().lower()
    if fav_type not in ("open", "close", "all"):
        fav_type = "open"
    try:
        if fav_type == "open":
            items = list_bidding_items(enrich_fees=False, enrich_images=False)
            fav_n = sum(1 for i in items if i.get("is_favorite"))
            bid_n = sum(
                1
                for i in items
                if i.get("max_bid") is not None or i.get("max_total") is not None
            )
            enrich = (request.args.get("enrich") or "1").lower() not in (
                "0",
                "false",
                "no",
            )
            enrich_job = None
            if enrich and items:
                enrich_job = start_bidding_enrich_job(items)
            return jsonify(
                {
                    "ok": True,
                    "type": "open",
                    "mode": "favorites_and_bids",
                    "count": len(items),
                    "favorites_count": fav_n,
                    "bidded_count": bid_n,
                    "items": items,
                    "enrich_job_id": (enrich_job or {}).get("job_id"),
                    "enrich_status": (enrich_job or {}).get("status"),
                    "display_tz": DISPLAY_TZ,
                    "display_tz_label": "Eastern Time (ET)",
                    "sniper": sniper_settings(),
                    "fetched_at_est": format_est(datetime.now(timezone.utc)),
                    "db": db_stats(),
                }
            )
        items = list_favorites(fav_type)
        return jsonify(
            {
                "ok": True,
                "type": fav_type,
                "count": len(items),
                "items": items,
                "display_tz": DISPLAY_TZ,
                "display_tz_label": "Eastern Time (ET)",
                "sniper": sniper_settings(),
                "fetched_at_est": format_est(datetime.now(timezone.utc)),
                "db": db_stats(),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "items": []}), 401


@app.get("/api/bidding/enrich/<job_id>")
def api_bidding_enrich_job(job_id: str):
    job = get_bidding_enrich_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "unknown job", "job_id": job_id}), 404
    return jsonify(job)


@app.get("/api/cached")
def api_cached():
    """
    Open items / Closed items from local SQLite (browse/search cache).
    status=open|closed
    Won purchases (order_items) are excluded.
    """
    status = (request.args.get("status") or "open").strip().lower()
    if status not in ("open", "closed"):
        status = "open"
    q = (request.args.get("q") or "").strip()
    cat = request.args.get("category_id")
    category_id = None
    if cat not in (None, ""):
        try:
            category_id = int(cat)
        except (TypeError, ValueError):
            return jsonify({"error": "invalid category_id"}), 400
    limit = min(int(request.args.get("limit") or 300), 500)
    offset = max(int(request.args.get("offset") or 0), 0)
    try:
        items, total = list_cached_items(
            status=status,
            q=q,
            category_id=category_id,
            limit=limit,
            offset=offset,
        )
        return jsonify(
            {
                "ok": True,
                "status": status,
                "count": len(items),
                "total": total,
                "items": items,
                "display_tz": DISPLAY_TZ,
                "fetched_at_est": format_est(datetime.now(timezone.utc)),
                "db": db_stats(),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "items": []}), 400


@app.get("/api/items/<int:item_id>")
def api_item(item_id: int):
    try:
        return jsonify({"ok": True, "item": get_item(item_id)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/items/refresh-live")
def api_items_refresh_live():
    """
    Live-refresh via shopgoodwill.get_item_bid_info (ShowBidModal) — faster
    than full item detail. Updates price / end time / seller; other sellers' shipping
    uses get_item_shipping_estimate(id, SGW_SHIP_ZIP).
    Body: { "item_ids": [123, 456], "max": 40, "estimate_shipping": false }
    Caller should pass ids soonest-ending first.
    """
    data = request.get_json(force=True, silent=True) or {}
    raw_ids = data.get("item_ids") or data.get("ids") or []
    ids: list[int] = []
    for x in raw_ids:
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    # de-dupe preserve order (soonest first from client)
    seen: set[int] = set()
    uniq: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            uniq.append(i)
    try:
        max_n = int(data.get("max") or 40)
    except (TypeError, ValueError):
        max_n = 40
    max_n = max(1, min(max_n, 50))
    uniq = uniq[:max_n]
    est_ship = data.get("estimate_shipping")
    if est_ship is None:
        estimate_shipping = True
    else:
        estimate_shipping = str(est_ship).lower() not in ("0", "false", "no")
    if not uniq:
        return jsonify({"ok": True, "items": [], "count": 0})
    try:
        items = refresh_items_live(
            uniq, estimate_shipping=estimate_shipping, download_images=False
        )
        # Re-check Don't care AFTER the (slow) live fetch: an item the user
        # dismissed while this request was in flight must not be sent back,
        # or the page would re-insert it.
        try:
            from db import ensure_schema

            conn = ensure_schema()
            ignored = {
                int(r["item_id"])
                for r in conn.execute(
                    "SELECT item_id FROM items WHERE COALESCE(dont_care,0)=1"
                ).fetchall()
            }
            conn.close()
        except Exception:
            ignored = set()
        if ignored:
            items = [
                it for it in items
                if int(it.get("item_id") or 0) not in ignored
            ]
        return jsonify(
            {
                "ok": True,
                "count": len(items),
                "items": items,
                "ship_zip": SGW_SHIP_ZIP,
                "fetched_at_est": format_est(datetime.now(timezone.utc)),
                "db": db_stats(),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "items": []}), 400


@app.get("/api/items/<int:item_id>/images")
def api_item_images(item_id: int):
    try:
        download = request.args.get("download", "1") not in ("0", "false", "no")
        gal = fetch_item_gallery(item_id, download=download)
        return jsonify(
            {
                "ok": True,
                "item_id": item_id,
                "thumbnails": gal.get("thumbnails") or [],
                "images": gal.get("images") or [],
                "image_url": gal.get("image_url") or "",
                "image_count": gal.get("image_count") or 0,
                "local": bool(gal.get("local")),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/media/items/<int:item_id>/<path:filename>")
def api_media_item(item_id: int, filename: str):
    path = resolve_media_file(item_id, filename)
    if not path:
        abort(404)
    return send_file(path, conditional=True)


@app.post("/api/items/<int:item_id>/download-images")
def api_download_images(item_id: int):
    try:
        from sgw_service import _image_cache, _image_cache_lock

        with _image_cache_lock:
            _image_cache.pop(int(item_id), None)
        gal = fetch_item_gallery(item_id, download=True)
        return jsonify(
            {
                "ok": True,
                "item_id": item_id,
                "thumbnails": gal.get("thumbnails") or [],
                "images": gal.get("images") or [],
                "image_url": gal.get("image_url") or "",
                "image_count": gal.get("image_count") or 0,
                "local": bool(gal.get("local")),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/bidding/schedule")
@app.post("/api/bidding/max-bid")
def api_schedule_or_max_bid():
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_id = int(data.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "item_id required"}), 400

    max_total = data.get("max_total")
    max_bid = data.get("max_bid") if data.get("max_bid") is not None else data.get("bid_amount")

    try:
        if max_total is not None and str(max_total).strip() != "":
            result = schedule_bid(item_id, max_total=float(max_total))
        elif max_bid is not None and str(max_bid).strip() != "":
            result = schedule_bid(item_id, bid_amount=float(max_bid))
        else:
            return jsonify({"error": "max_total (preferred) or max_bid required"}), 400
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/bidding/place")
def api_place_bid():
    """Place a bid. dry_run defaults to False (real bid) unless explicitly true."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_id = int(data.get("item_id"))
        amount = float(data.get("bid_amount") or data.get("max_bid"))
    except (TypeError, ValueError):
        return jsonify({"error": "item_id and bid_amount required"}), 400
    # Default to REAL bid unless client sends dry_run=true
    dry_run = data.get("dry_run", False)
    if isinstance(dry_run, str):
        dry_run = dry_run.lower() in ("1", "true", "yes")
    try:
        return jsonify(place_bid_now(item_id, amount, dry_run=bool(dry_run)))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/dont-care")
def api_dont_care_list():
    q = (request.args.get("q") or "").strip()
    limit = min(int(request.args.get("limit") or 300), 500)
    offset = max(int(request.args.get("offset") or 0), 0)
    try:
        items, total = list_dont_care_items(q=q, limit=limit, offset=offset)
        return jsonify(
            {
                "ok": True,
                "count": len(items),
                "total": total,
                "items": items,
                "fetched_at_est": format_est(datetime.now(timezone.utc)),
                "db": db_stats(),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "items": []}), 400


@app.post("/api/items/<int:item_id>/dont-care")
def api_item_dont_care(item_id: int):
    """Move item to Don't care tab (or restore with dont_care=false)."""
    data = request.get_json(force=True, silent=True) or {}
    flag = data.get("dont_care", True)
    if isinstance(flag, str):
        flag = flag.lower() not in ("0", "false", "no")
    try:
        result = set_item_dont_care(int(item_id), bool(flag))
        result["db"] = db_stats()
        result["message"] = (
            f"Item #{item_id} moved to Don't care"
            if flag
            else f"Item #{item_id} restored from Don't care"
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/items/<int:item_id>/refresh")
def api_item_refresh(item_id: int):
    """Refresh one item: full data + queue images (missing pics/info)."""
    data = request.get_json(force=True, silent=True) or {}
    download = data.get("download_images", True)
    if isinstance(download, str):
        download = download.lower() not in ("0", "false", "no")
    try:
        # Keep dont_care / max bid if present
        seed = {"item_id": int(item_id)}
        try:
            from db import ensure_schema

            conn = ensure_schema()
            prev = conn.execute(
                "SELECT * FROM items WHERE item_id=?", (int(item_id),)
            ).fetchone()
            conn.close()
            if prev:
                prev = dict(prev)
                for k in ("max_bid", "max_total", "note", "is_favorite", "dont_care"):
                    if prev.get(k) is not None:
                        seed[k] = prev.get(k)
        except Exception:
            pass
        row = process_item_first_time(
            seed,
            estimate_shipping=True,
            background_images=bool(download),
        )
        if seed.get("dont_care"):
            set_item_dont_care(int(item_id), True)
        return jsonify(
            {
                "ok": True,
                "item": row,
                "message": f"Refreshed #{item_id}"
                + (" · images downloading" if download else ""),
                "db": db_stats(),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/search")
def api_search():
    """
    Progressive search (default): starts a job and returns job_id + initial items.
    Poll GET /api/search/jobs/<job_id> for live progress.

    Pass sync=1 for the old blocking response (fully enriched before return).
    """
    q = (request.args.get("q") or "").strip()
    cat = request.args.get("category_id") or request.args.get("category")
    category_id = None
    if cat not in (None, ""):
        try:
            category_id = int(cat)
        except (TypeError, ValueError):
            return jsonify({"error": "invalid category_id"}), 400
    if not q and not category_id:
        return jsonify({"ok": True, "items": [], "count": 0})
    try:
        page_size = min(int(request.args.get("page_size") or 40), 80)
        max_pages = min(int(request.args.get("max_pages") or 2), 5)
        low = request.args.get("low_price")
        high = request.args.get("high_price")
        low_f = float(low) if low not in (None, "") else None
        high_f = float(high) if high not in (None, "") else None
        sync = request.args.get("sync") in ("1", "true", "yes")

        if not sync:
            label = "search"
            if category_id and q:
                label = f"browse+search cat={category_id}"
            elif category_id:
                label = f"browse cat={category_id}"
            elif q:
                label = f"search “{q[:40]}”"
            job = start_search_job(
                q,
                page_size=page_size,
                max_pages=max_pages,
                category_id=category_id,
                low_price=low_f,
                high_price=high_f,
                query_name=label,
            )
            job["q"] = q
            job["category_id"] = category_id
            job["source_label"] = label
            job["db"] = db_stats()
            return jsonify(job)

        items = search_listings(
            q,
            page_size=page_size,
            max_pages=max_pages,
            category_id=category_id,
            low_price=low_f,
            high_price=high_f,
        )
        purge = getattr(search_listings, "_last_purge", None)
        return jsonify(
            {
                "ok": True,
                "q": q,
                "category_id": category_id,
                "count": len(items),
                "items": items,
                "cached_images": True,
                "purge_stale": purge,
                "db": db_stats(),
                "finished": True,
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "items": []}), 400


@app.get("/api/search/jobs/<job_id>")
def api_search_job(job_id: str):
    job = get_search_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "Unknown or expired search job"}), 404
    job["db"] = db_stats()
    return jsonify(job)


@app.post("/api/search/jobs/<job_id>/cancel")
def api_search_job_cancel(job_id: str):
    if not cancel_search_job(job_id):
        return jsonify({"ok": False, "error": "Unknown job"}), 404
    job = get_search_job(job_id) or {"job_id": job_id, "status": "cancelled"}
    return jsonify({"ok": True, **job})


@app.get("/api/categories")
def api_categories():
    refresh = request.args.get("refresh") in ("1", "true", "yes")
    try:
        tree = get_categories(refresh=refresh)
        out = {"ok": True, "categories": tree, "db": db_stats()}
        if refresh:
            try:
                out["purge_stale"] = purge_stale_unbid_items(days=30)
            except Exception:
                pass
        return jsonify(out)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "categories": []}), 400


@app.get("/api/saved-queries")
def api_saved_queries_list():
    """
    List saved queries: local config.json + ShopGoodwill API saved searches.
    Query: include_api=0 to skip live API pull.
    """
    include_api = request.args.get("include_api", "1").lower() not in (
        "0",
        "false",
        "no",
    )
    try:
        result = list_all_saved_queries(include_api=include_api)
        checklist = get_morning_query_checklist()
        enabled = set(checklist.get("enabled") or [])
        # UI summaries without full query bodies (lighter payload)
        summaries = []
        for q in result.get("queries") or []:
            name = q.get("name")
            summaries.append(
                {
                    "name": name,
                    "label": q.get("label") or name,
                    "source": q.get("source") or "local",
                    "saved_search_id": q.get("saved_search_id"),
                    "searchText": q.get("searchText") or "",
                    "selectedCategoryIds": q.get("selectedCategoryIds") or "",
                    "selectedSellerIds": q.get("selectedSellerIds") or "",
                    "category_label": q.get("category_label")
                    or q.get("selectedCategoryIds")
                    or "All",
                    "seller_label": q.get("seller_label") or "other",
                    "lowPrice": q.get("lowPrice"),
                    "highPrice": q.get("highPrice"),
                    "pageSize": q.get("pageSize") or 40,
                    "searchNoPickupOnly": q.get("searchNoPickupOnly"),
                    "searchDescriptions": q.get("searchDescriptions"),
                    "editable": bool(q.get("editable")),
                    "deletable": bool(q.get("deletable")),
                    "morning": name in enabled,
                }
            )
        return jsonify(
            {
                "ok": True,
                "count": len(summaries),
                "local_count": result.get("local_count") or 0,
                "api_count": result.get("api_count") or 0,
                "api_error": result.get("api_error"),
                "names": [s["name"] for s in summaries],
                "queries": summaries,
                "config_path": str(LEGACY_CONFIG),
                "morning_checklist": checklist,
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/saved-queries/morning-checklist")
def api_morning_checklist_get():
    """Names checked for morning_saved_queries.py."""
    try:
        return jsonify({"ok": True, **get_morning_query_checklist()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.put("/api/saved-queries/morning-checklist")
@app.post("/api/saved-queries/morning-checklist")
def api_morning_checklist_set():
    """
    Body: { "enabled": ["name1", "api:123", ...], "days": 7 }
    Partial updates allowed (omit a field to keep it).
    """
    data = request.get_json(force=True, silent=True) or {}
    enabled = data.get("enabled")
    days = data.get("days")
    try:
        result = set_morning_query_checklist(
            enabled if enabled is not None else None,
            days=int(days) if days is not None else None,
        )
        result["ok"] = True
        result["message"] = (
            f"Morning checklist: {len(result.get('enabled') or [])} query(s), "
            f"{result.get('days')} day(s)"
        )
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/saved-queries/<path:name>")
def api_saved_queries_get(name: str):
    """Get one saved query (local config or SGW API api:<id>)."""
    try:
        resolved = resolve_saved_query(name)
        return jsonify(resolved)
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/saved-queries")
def api_saved_queries_save():
    """
    Add or update a saved query in config.json (local only).
    Body: { "name": "MyQuery", "query": { ... SGW ItemListing JSON ... } }
    Or: { "name": "...", "query_text": "{...}" }
    """
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    query = data.get("query")
    if query is None and data.get("query_text") is not None:
        try:
            import json as _json

            query = _json.loads(data.get("query_text") or "{}")
        except Exception as e:
            return jsonify({"ok": False, "error": f"Invalid query_text JSON: {e}"}), 400
    if not name:
        return jsonify({"ok": False, "error": "name is required"}), 400
    if name.lower().startswith("api:"):
        return jsonify(
            {
                "ok": False,
                "error": "Cannot overwrite API saved searches here — use a local name, or Save as local from an API query",
            }
        ), 400
    if not isinstance(query, dict):
        return jsonify({"ok": False, "error": "query must be a JSON object"}), 400
    try:
        sq = set_saved_query(name, query)
        return jsonify(
            {
                "ok": True,
                "name": name,
                "source": "local",
                "count": len(sq),
                "names": sorted(sq.keys(), key=str.lower),
                "message": f"Saved query “{name}” to config.json",
                "config_path": str(LEGACY_CONFIG),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/saved-queries/<path:name>/import-local")
def api_saved_queries_import_local(name: str):
    """Copy an API saved search into local config.json under a chosen name."""
    data = request.get_json(force=True, silent=True) or {}
    local_name = (data.get("local_name") or data.get("as") or "").strip()
    try:
        resolved = resolve_saved_query(name)
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    if resolved.get("source") != "api":
        return jsonify({"ok": False, "error": "Only API saved searches can be imported"}), 400
    query = resolved.get("query") or {}
    if not local_name:
        # default local name from label
        local_name = (resolved.get("label") or f"api_{resolved.get('saved_search_id')}").strip()
        local_name = re.sub(r"[^\w\s\-]+", "", local_name).strip() or f"api_{resolved.get('saved_search_id')}"
    if local_name.lower().startswith("api:"):
        return jsonify({"ok": False, "error": "Pick a local name (not api:…)"}), 400
    try:
        sq = set_saved_query(local_name, dict(query))
        return jsonify(
            {
                "ok": True,
                "name": local_name,
                "source": "local",
                "from": resolved.get("name"),
                "count": len(sq),
                "message": f"Imported API search as local “{local_name}”",
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.delete("/api/saved-queries/<path:name>")
def api_saved_queries_delete(name: str):
    """Delete a local config.json query only (API searches are managed on ShopGoodwill)."""
    if (name or "").strip().lower().startswith("api:"):
        return jsonify(
            {
                "ok": False,
                "error": "API saved searches must be deleted on ShopGoodwill.com",
            }
        ), 400
    try:
        sq = delete_saved_query(name)
        return jsonify(
            {
                "ok": True,
                "deleted": name,
                "count": len(sq),
                "names": sorted(sq.keys(), key=str.lower),
                "message": f"Removed query “{name}” from config.json",
            }
        )
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/saved-queries/<path:name>/run")
def api_saved_queries_run(name: str):
    """
    Run a saved query (local or API) via progressive get_query_results job.

    Body:
      days: only include items ending within this many days (default 7)
      recent_first: true (default) → Newly Listed order, newest first
      max_pages: optional page cap (default scales with days)
    """
    try:
        resolved = resolve_saved_query(name)
    except KeyError as e:
        return jsonify({"ok": False, "error": str(e)}), 404
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    query = dict(resolved.get("query") or {})
    data = request.get_json(force=True, silent=True) or {}
    try:
        days = int(data.get("days") if data.get("days") is not None else 7)
    except (TypeError, ValueError):
        days = 7
    days = max(1, min(days, 90))
    recent_first = data.get("recent_first", True)
    if isinstance(recent_first, str):
        recent_first = recent_first.lower() not in ("0", "false", "no")
    # Scale pages with day window so "recent" has enough candidates
    default_pages = max(3, min(15, days + 1))
    try:
        max_pages = min(
            int(data.get("max_pages") or request.args.get("max_pages") or default_pages),
            20,
        )
    except (TypeError, ValueError):
        max_pages = default_pages
    try:
        page_size = min(
            int(query.get("pageSize") or data.get("page_size") or 40), 80
        )
    except (TypeError, ValueError):
        page_size = 40
    # Force newly-listed sort when recent_first
    if recent_first:
        query["sortColumn"] = "1"
        query["sortDescending"] = "true"
    run_name = resolved.get("label") or resolved.get("name") or name
    try:
        job = start_search_job(
            search_text=str(query.get("searchText") or ""),
            page_size=page_size,
            max_pages=max_pages,
            query_json=query,
            query_name=str(run_name),
            days=days,
            recent_first=bool(recent_first),
        )
        job["db"] = db_stats()
        job["source"] = resolved.get("source")
        job["saved_query_name"] = resolved.get("name")
        job["days"] = days
        job["recent_first"] = bool(recent_first)
        return jsonify(job)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/items/purge-stale")
def api_purge_stale_items():
    """Delete unbid catalog items closed 30+ days (and their local pictures)."""
    data = request.get_json(force=True, silent=True) or {}
    try:
        days = int(data.get("days") or request.args.get("days") or 30)
    except (TypeError, ValueError):
        days = 30
    try:
        result = purge_stale_unbid_items(days=days)
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/items/delete")
def api_items_delete():
    """
    Delete catalog item info (+ local pictures).
    Never deletes bidded items (max_bid/max_total) unless keep_bidded=false.
    Body:
      { "item_ids": [123, 456] }
      { "scope": "closed" }       // all closed catalog rows
      { "scope": "dont_care" }    // all don't-care rows
    """
    data = request.get_json(force=True, silent=True) or {}
    raw_ids = data.get("item_ids") or data.get("ids") or []
    if not isinstance(raw_ids, list):
        raw_ids = [raw_ids] if raw_ids not in (None, "") else []
    item_ids: list[int] = []
    for x in raw_ids:
        try:
            item_ids.append(int(x))
        except (TypeError, ValueError):
            pass
    scope = data.get("scope") or request.args.get("scope")
    keep_bidded = data.get("keep_bidded", True)
    if isinstance(keep_bidded, str):
        keep_bidded = keep_bidded.lower() not in ("0", "false", "no")
    keep_won = data.get("keep_won", True)
    if isinstance(keep_won, str):
        keep_won = keep_won.lower() not in ("0", "false", "no")
    delete_images = data.get("delete_images", True)
    if isinstance(delete_images, str):
        delete_images = delete_images.lower() not in ("0", "false", "no")
    if not item_ids and not scope:
        return jsonify({"ok": False, "error": "item_ids or scope required"}), 400
    try:
        result = delete_items_safe(
            item_ids or None,
            scope=scope,
            keep_bidded=bool(keep_bidded),
            keep_won=bool(keep_won),
            delete_images=bool(delete_images),
        )
        if not result.get("ok", True) and result.get("error"):
            return jsonify(result), 400
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/orders/sync")
def api_orders_sync():
    """Pull real Open + Shipped purchase orders from ShopGoodwill into SQLite."""
    try:
        result = sync_purchase_orders()
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/orders/backfill-sellers")
def api_orders_backfill_sellers():
    """
    Fill missing seller names on purchase orders (ViewOrder).
    Optional body: { "since": "2026-02-21", "limit": 0 }
    """
    data = request.get_json(force=True, silent=True) or {}
    since = data.get("since")
    if since is None:
        since = request.args.get("since") or "2026-02-21"
    if since in ("", "all", "*"):
        since = None
    try:
        limit = int(data.get("limit") or request.args.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    try:
        result = backfill_missing_order_sellers(since=since, limit=limit)
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/orders")
def api_orders():
    """List purchase order headers (real SGW open/shipped orders)."""
    status = (request.args.get("status") or "").strip().lower()
    if status not in ("", "open", "shipped", "won", "import"):
        status = ""
    limit = min(int(request.args.get("limit") or 200), 500)
    offset = max(int(request.args.get("offset") or 0), 0)
    rows, total = list_purchase_orders_db(status=status, limit=limit, offset=offset)
    return jsonify(
        {
            "ok": True,
            "total": total,
            "orders": rows,
            "limit": limit,
            "offset": offset,
            "db": db_stats(),
        }
    )


@app.get("/api/orders/<int:order_id>/items")
def api_order_items_for_order(order_id: int):
    rows, total = list_order_items_db(order_id=order_id, limit=500, offset=0)
    return jsonify({"ok": True, "order_id": order_id, "total": total, "items": rows})


@app.delete("/api/orders/<int:order_id>")
def api_orders_delete(order_id: int):
    """Delete a purchase order and its line items from the local database."""
    try:
        result = delete_imported_order(int(order_id))
        result["db"] = db_stats()
        if not result.get("deleted"):
            return jsonify({**result, "error": f"Order {order_id} not in database"}), 404
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/order-items")
def api_order_items():
    """List all purchased line items (optional filter by order_id)."""
    order_id = request.args.get("order_id")
    oid = int(order_id) if order_id not in (None, "") else None
    q = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    sub_category = (
        request.args.get("sub_category")
        or request.args.get("subcategory")
        or ""
    ).strip()
    limit = min(int(request.args.get("limit") or 500), 1000)
    offset = max(int(request.args.get("offset") or 0), 0)
    rows, total = list_order_items_db(
        order_id=oid,
        q=q,
        category=category,
        sub_category=sub_category,
        limit=limit,
        offset=offset,
    )
    return jsonify(
        {
            "ok": True,
            "total": total,
            "items": rows,
            "order_id": oid,
            "category": category or None,
            "sub_category": sub_category or None,
            "limit": limit,
            "offset": offset,
            "db": db_stats(),
        }
    )


@app.post("/api/order-items/search-image")
def api_order_items_search_image():
    """Find purchased/ordered items that look like an uploaded or camera photo."""
    f = request.files.get("image") or request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "Choose a photo (camera or file)"}), 400
    data = f.read()
    if not data:
        return jsonify({"ok": False, "error": "Empty image"}), 400
    if len(data) > 12 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Image too large (max 12 MB)"}), 400
    try:
        limit = int(request.form.get("limit") or request.args.get("limit") or 24)
    except (TypeError, ValueError):
        limit = 24
    try:
        result = search_purchased_items_by_image(data, limit=limit)
        status = 200 if result.get("ok") else 400
        return jsonify(result), status
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "matches": []}), 400


@app.get("/api/order-items/category-options")
def api_order_item_category_options():
    """Distinct category / sub_category values used on order items (for datalists)."""
    try:
        opts = list_order_item_category_options()
        return jsonify({"ok": True, **opts})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/order-items/categories")
def api_order_item_set_categories():
    """
    Set free-text category and/or sub_category on an order line.
    Body: { "order_id": 1, "item_id": 2, "category": "Keys", "sub_category": "Yamaha" }
    Pass empty string to clear a field.
    """
    data = request.get_json(force=True, silent=True) or {}
    try:
        order_id = int(data.get("order_id"))
        item_id = int(data.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "order_id and item_id required"}), 400
    # Only update fields the client actually sent
    kwargs: dict = {}
    if "category" in data:
        kwargs["category"] = data.get("category")
    if "sub_category" in data or "subcategory" in data:
        kwargs["sub_category"] = data.get("sub_category", data.get("subcategory"))
    if not kwargs:
        return jsonify(
            {"ok": False, "error": "Provide category and/or sub_category"}
        ), 400
    try:
        result = set_order_item_categories(order_id, item_id, **kwargs)
        if not result.get("ok"):
            return jsonify(result), 404
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/orders/reports")
def api_orders_reports():
    """Aggregated purchase-order reports for the Order reports tab."""
    try:
        top_sellers = min(int(request.args.get("top_sellers") or 25), 100)
        top_items = min(int(request.args.get("top_items") or 25), 100)
        data = order_reports_db(top_sellers=top_sellers, top_items=top_items)
        return jsonify({"ok": True, **data, "db": db_stats()})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/orders/enrich-sgw")
def api_orders_enrich_sgw():
    """
    Enrich order line items from ShopGoodwill item pages (title/seller/pictures).
    Does not overwrite corrected price/shipping/handling from Excel import.

    Body (optional):
      { "limit": 50, "delay_sec": 2, "source": "old_xlsx_prior_2025_08",
        "missing_image_only": true }
    """
    data = request.get_json(force=True, silent=True) or {}
    try:
        limit = int(data.get("limit") or request.args.get("limit") or 0)
        # Extra item-loop delay optional; global session delay (~1.5s) always applies
        delay = float(data.get("delay_sec") or data.get("delay") or 0)
        source = (data.get("source") or "").strip()
        missing_only = data.get("missing_image_only", True)
        if isinstance(missing_only, str):
            missing_only = missing_only.lower() not in ("0", "false", "no")
        # Cap one request so the HTTP call does not hang for hours
        if not limit or limit <= 0:
            limit = 25
        limit = min(limit, 100)
        delay = max(0.0, min(delay, 30.0))
        result = enrich_order_items_from_sgw(
            missing_image_only=bool(missing_only),
            source=source,
            limit=limit,
            delay_sec=delay,
            download=True,
        )
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/db/items")
def api_db_items():
    q = (request.args.get("q") or "").strip()
    cat = request.args.get("category_id")
    category_id = int(cat) if cat not in (None, "") else None
    limit = min(int(request.args.get("limit") or 100), 300)
    offset = max(int(request.args.get("offset") or 0), 0)
    fav = request.args.get("favorites") in ("1", "true")
    rows, total = list_items_db(
        q=q, category_id=category_id, limit=limit, offset=offset, favorites_only=fav
    )
    return jsonify({"ok": True, "total": total, "items": rows, "limit": limit, "offset": offset})


# Back-compat alias
@app.get("/api/db/orders")
def api_db_orders_alias():
    return api_orders()


def _parse_order_id_import_payload(data: dict) -> list[int]:
    """
    Accept ShopGoodwill ORDER numbers (not item IDs):
      { "order_ids": [62327036, 63868516] }
      { "text": "62327036\\n63868516" }
      { "orders": [..., {"order_id": 123}] }
    """
    ids: list[int] = []

    def _add(v):
        try:
            ids.append(int(str(v).strip().split()[0].strip(",")))
        except (TypeError, ValueError, IndexError):
            pass

    for key in ("order_ids", "orders", "ids"):
        if isinstance(data.get(key), list):
            for it in data[key]:
                if isinstance(it, dict):
                    _add(it.get("order_id") or it.get("orderId") or it.get("id"))
                else:
                    _add(it)

    text = data.get("text") or data.get("raw") or ""
    if text:
        for line in str(text).splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # first token/number on the line is the order id
            first = line.split(",")[0].split()[0]
            _add(first)

    # de-dupe preserve order
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


@app.post("/api/orders/import")
def api_orders_import():
    """
    Import ShopGoodwill order numbers into SQLite.

    Uses the same source as the site order page:
      https://shopgoodwill.com/shopgoodwill/order/{orderId}
    → API Order/ViewOrder?orderId=
    """
    data = request.get_json(force=True, silent=True) or {}
    order_ids = _parse_order_id_import_payload(data)
    if not order_ids:
        return jsonify(
            {
                "error": "No order IDs found. Paste one ShopGoodwill order number per line "
                "(e.g. 62327036)."
            }
        ), 400
    try:
        result = import_orders_by_ids(order_ids)
        result["ok"] = True
        result["db"] = db_stats()
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/sniper-settings")
def api_sniper_settings():
    return jsonify({"ok": True, "sniper": sniper_settings(), "ship_zip": SGW_SHIP_ZIP})


def _startup_sync_favorites() -> None:
    """Pull open favorites from SGW API into SQLite for the Bidding tab.

    Fast path only (no fee/image enrich) so the server starts quickly.
    Opening Bidding (EST) still does a full live pull + enrich.
    """
    print("  Syncing open favorites from ShopGoodwill API…", flush=True)
    try:
        result = sync_open_favorites_to_bidding(
            enrich_fees=False,
            enrich_images=False,
        )
        if result.get("ok"):
            print(f"  Favorites: {result.get('message')}", flush=True)
        else:
            print(f"  Favorites sync skipped: {result.get('error')}", flush=True)
    except Exception as e:
        print(f"  Favorites sync error: {e}", flush=True)


@app.post("/api/bidding/sync-favorites")
def api_bidding_sync_favorites():
    """Manual re-sync of open favorites into Bidding / SQLite."""
    try:
        result = sync_open_favorites_to_bidding(
            enrich_fees=True,
            enrich_images=True,
        )
        result["db"] = db_stats()
        if not result.get("ok"):
            return jsonify(result), 400
        return jsonify(result)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


def main():
    from config import ENV_FILE, auth_configured

    if not ENV_FILE.is_file():
        print("Initial setup has not been run yet.")
        if sys.stdin is not None and sys.stdin.isatty():
            try:
                answer = input("Run setup now? [Y/n]: ").strip().lower()
            except EOFError:
                answer = "n"
            if answer in ("", "y", "yes"):
                import configure

                configure.main()
                print(
                    "\nSetup finished. Start the app again so it picks up the new settings:\n"
                    "  python app.py"
                )
                return
        print("Run:  python configure.py   (then start the app again)")
        print("Continuing with defaults; account features need a ShopGoodwill login.\n")
    elif not auth_configured():
        print("No ShopGoodwill login configured. Run:  python configure.py\n")
    ensure_data_dir()
    ensure_schema()
    img_dir = ensure_images_dir()
    print(f"ShopGoodwill UI → http://{HOST}:{PORT}")
    if HOST in ("0.0.0.0", "::"):
        print(f"  Local: http://127.0.0.1:{PORT}")
    st = client_status()
    print(f"  Auth configured: {st['configured']}")
    print(f"  Times displayed in: {st['display_tz_label']}")
    print(f"  Images: {img_dir}")
    print(f"  Ship ZIP: {SGW_SHIP_ZIP}")
    print(f"  DB: {db_stats().get('db_path')}")
    if st.get("configured"):
        _startup_sync_favorites()
    else:
        print("  Favorites sync skipped (no credentials)", flush=True)
    app.run(host=HOST, port=PORT, debug=False, threaded=True)


if __name__ == "__main__":
    main()
