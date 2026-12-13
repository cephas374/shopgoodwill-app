[... earlier output omitted: 3650 lines, 124008 characters dropped from the start ...]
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
