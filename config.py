"""Paths and runtime settings for the ShopGoodwill app."""
from __future__ import annotations

import json
import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

_ENV_FILE = APP_DIR / ".env"
try:
    from dotenv import load_dotenv

    if _ENV_FILE.is_file():
        load_dotenv(_ENV_FILE, override=False)
except ImportError:
    if _ENV_FILE.is_file():
        for _line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _k = _k.strip()
            _v = _v.strip().strip('"').strip("'")
            if _k and _k not in os.environ:
                os.environ[_k] = _v

SCRIPTS_DIR = APP_DIR / "shopgoodwill-scripts-main"
def _resolve_dir(value: str, default: Path) -> Path:
    """Resolve a configured folder; relative paths are relative to the app folder."""
    if not value or not value.strip():
        return default.resolve()
    p = Path(value.strip()).expanduser()
    return (p if p.is_absolute() else APP_DIR / p).resolve()


DATA_DIR = _resolve_dir(os.environ.get("SHOPGOODWILL_DATA_DIR", ""), APP_DIR / "data")
STATIC_DIR = APP_DIR / "static"
LEGACY_CONFIG = SCRIPTS_DIR / "config.json"
# Downloaded item photos (ngx-gallery full + thumbs)
IMAGES_DIR = _resolve_dir(
    os.environ.get("SHOPGOODWILL_IMAGES_DIR", ""), DATA_DIR / "images"
)

HOST = os.environ.get("SHOPGOODWILL_HOST", "0.0.0.0")
PORT = int(os.environ.get("SHOPGOODWILL_PORT", "5056"))

# Auth — never hardcode secrets
SGW_USERNAME = os.environ.get("SHOPGOODWILL_USERNAME", "").strip()
SGW_PASSWORD = os.environ.get("SHOPGOODWILL_PASSWORD", "").strip()
SGW_ACCESS_TOKEN = os.environ.get("SHOPGOODWILL_ACCESS_TOKEN", "").strip()
SGW_ENCRYPTED_USERNAME = os.environ.get("SHOPGOODWILL_ENCRYPTED_USERNAME", "").strip()
SGW_ENCRYPTED_PASSWORD = os.environ.get("SHOPGOODWILL_ENCRYPTED_PASSWORD", "").strip()

# Display timezone for the Bidding page (US Eastern)
DISPLAY_TZ = os.environ.get("SHOPGOODWILL_DISPLAY_TZ", "America/New_York")
# SGW store times are Pacific (handled in shopgoodwill.py)
SGW_TZ = "America/Los_Angeles"

# ZIP code for shipping estimates (set during initial setup)
SGW_SHIP_ZIP = os.environ.get("SHOPGOODWILL_ZIP", "").strip()

# Pause between ShopGoodwill HTTP *request starts* (buyerapi + site + CDN).
# With concurrency, this is start-stagger only (not fully serial). Default 0.25s.
try:
    SGW_REQUEST_DELAY_SEC = float(
        os.environ.get("SHOPGOODWILL_REQUEST_DELAY_SEC", "0.25")
    )
except ValueError:
    SGW_REQUEST_DELAY_SEC = 0.25
SGW_REQUEST_DELAY_SEC = max(0.0, min(SGW_REQUEST_DELAY_SEC, 30.0))

# Item pipeline: process several items concurrently after listing
# (data first, images in background). Default 10 for search/saved queries.
try:
    ITEM_PIPELINE_CONCURRENCY = int(
        os.environ.get("SHOPGOODWILL_ITEM_CONCURRENCY", "10")
    )
except ValueError:
    ITEM_PIPELINE_CONCURRENCY = 10
ITEM_PIPELINE_CONCURRENCY = max(1, min(ITEM_PIPELINE_CONCURRENCY, 10))
try:
    ITEM_PIPELINE_STAGGER_SEC = float(
        os.environ.get("SHOPGOODWILL_ITEM_STAGGER_SEC", "0.15")
    )
except ValueError:
    ITEM_PIPELINE_STAGGER_SEC = 0.15
ITEM_PIPELINE_STAGGER_SEC = max(0.0, min(ITEM_PIPELINE_STAGGER_SEC, 10.0))

# Local stores / local pickup sellers (configurable, any number).
# SHOPGOODWILL_LOCAL_SELLERS: comma-separated entries, each "sellerId" or
#   "sellerId:Display Name", e.g. "123:Downtown Store,456,789:Northside".
# SHOPGOODWILL_LOCAL_SELLER_IDS: comma-separated seller IDs (merged with the above).
# SHOPGOODWILL_LOCAL_SELLER_NAMES: "|"-separated seller-name fragments (optional).
# Local stores get $0 shipping and are the only sellers whose pickup-only items are kept.
def _parse_local_stores() -> list[dict]:
    stores: list[dict] = []
    seen: set = set()

    def add(sid, name):
        key = (sid, (name or "").lower())
        if key in seen:
            return
        seen.add(key)
        stores.append({"id": sid, "name": (name or "").strip()})

    for part in os.environ.get("SHOPGOODWILL_LOCAL_SELLERS", "").split(","):
        part = part.strip()
        if not part:
            continue
        sid_txt, _, name = part.partition(":")
        sid_txt = sid_txt.strip()
        if sid_txt.isdigit():
            add(int(sid_txt), name)
        else:
            add(None, part)
    for part in os.environ.get("SHOPGOODWILL_LOCAL_SELLER_IDS", "").split(","):
        part = part.strip()
        if part.isdigit():
            add(int(part), "")
    for part in os.environ.get("SHOPGOODWILL_LOCAL_SELLER_NAMES", "").split("|"):
        if part.strip():
            add(None, part)
    return stores


LOCAL_STORES = _parse_local_stores()
LOCAL_SELLER_IDS = {s["id"] for s in LOCAL_STORES if s["id"] is not None}
LOCAL_SELLER_NAMES = [s["name"].lower() for s in LOCAL_STORES if s["name"]]


ENV_FILE = APP_DIR / ".env"


def is_configured() -> bool:
    """True once setup has written a .env file."""
    return ENV_FILE.is_file()


def ensure_data_dir() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR


def ensure_images_dir() -> Path:
    ensure_data_dir()
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    return IMAGES_DIR


def load_legacy_config() -> dict:
    if not LEGACY_CONFIG.is_file():
        return {}
    try:
        return json.loads(LEGACY_CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_legacy_config(cfg: dict) -> None:
    """Write shopgoodwill-scripts-main/config.json (preserves full document)."""
    LEGACY_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg, indent=4, ensure_ascii=False)
    # Keep trailing newline for nicer diffs
    LEGACY_CONFIG.write_text(text + "\n", encoding="utf-8")


def get_saved_queries() -> dict[str, dict]:
    """Return saved_queries map from config.json (name -> query JSON)."""
    cfg = load_legacy_config()
    sq = cfg.get("saved_queries") or {}
    if not isinstance(sq, dict):
        return {}
    out: dict[str, dict] = {}
    for name, q in sq.items():
        if isinstance(name, str) and isinstance(q, dict):
            out[name] = q
    return out


def set_saved_query(name: str, query: dict) -> dict[str, dict]:
    """Add or update one saved query; returns full map."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Query name is required")
    if not isinstance(query, dict) or not query:
        raise ValueError("Query must be a non-empty JSON object")
    cfg = load_legacy_config()
    if not isinstance(cfg.get("saved_queries"), dict):
        cfg["saved_queries"] = {}
    cfg["saved_queries"][name] = query
    save_legacy_config(cfg)
    return get_saved_queries()


def delete_saved_query(name: str) -> dict[str, dict]:
    """Remove a saved query by name; returns remaining map."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Query name is required")
    cfg = load_legacy_config()
    sq = cfg.get("saved_queries")
    if not isinstance(sq, dict) or name not in sq:
        raise KeyError(f"Saved query not found: {name}")
    del sq[name]
    cfg["saved_queries"] = sq
    save_legacy_config(cfg)
    return get_saved_queries()


# Morning runner checklist: which saved queries to run each morning
MORNING_CHECKLIST_PATH = DATA_DIR / "morning_query_checklist.json"


def get_morning_query_checklist() -> dict:
    """
    { "enabled": ["name1", ...], "days": 7, "updated_at": "..." }
    Used by the UI checkboxes and morning_saved_queries.py.
    """
    ensure_data_dir()
    default = {"enabled": [], "days": 7, "updated_at": None}
    if not MORNING_CHECKLIST_PATH.is_file():
        return dict(default)
    try:
        data = json.loads(MORNING_CHECKLIST_PATH.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)
    if not isinstance(data, dict):
        return dict(default)
    enabled = data.get("enabled") or []
    if not isinstance(enabled, list):
        enabled = []
    names: list[str] = []
    seen: set[str] = set()
    for n in enabled:
        s = str(n or "").strip()
        if s and s not in seen:
            seen.add(s)
            names.append(s)
    try:
        days = int(data.get("days") or 7)
    except (TypeError, ValueError):
        days = 7
    days = max(1, min(days, 90))
    return {
        "enabled": names,
        "days": days,
        "updated_at": data.get("updated_at"),
        "path": str(MORNING_CHECKLIST_PATH),
    }


def set_morning_query_checklist(
    enabled: list[str] | None = None,
    *,
    days: int | None = None,
) -> dict:
    """Update morning checklist; omit a field to leave it unchanged."""
    from datetime import datetime, timezone

    cur = get_morning_query_checklist()
    if enabled is not None:
        names: list[str] = []
        seen: set[str] = set()
        for n in enabled:
            s = str(n or "").strip()
            if s and s not in seen:
                seen.add(s)
                names.append(s)
        cur["enabled"] = names
    if days is not None:
        try:
            d = int(days)
        except (TypeError, ValueError):
            d = 7
        cur["days"] = max(1, min(d, 90))
    cur["updated_at"] = datetime.now(timezone.utc).isoformat()
    ensure_data_dir()
    payload = {
        "enabled": cur["enabled"],
        "days": cur["days"],
        "updated_at": cur["updated_at"],
    }
    MORNING_CHECKLIST_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return get_morning_query_checklist()


def auth_info_from_env_or_config() -> dict | None:
    """
    Build auth_info for Shopgoodwill client.
    Priority: env token → env user/pass → env encrypted → config.json
    """
    if SGW_ACCESS_TOKEN:
        return {"access_token": SGW_ACCESS_TOKEN}
    if SGW_USERNAME and SGW_PASSWORD:
        return {"username": SGW_USERNAME, "password": SGW_PASSWORD}
    if SGW_ENCRYPTED_USERNAME and SGW_ENCRYPTED_PASSWORD:
        return {
            "encrypted_username": SGW_ENCRYPTED_USERNAME,
            "encrypted_password": SGW_ENCRYPTED_PASSWORD,
        }

    cfg = load_legacy_config()
    auth = cfg.get("auth_info") or {}
    if not auth:
        return None
    # command_bid dual-account: use command for UI reads / schedule
    if auth.get("auth_type") == "command_bid":
        return auth.get("command_account") or auth.get("bid_account")
    # Drop empty fields so client logic stays clean
    cleaned = {k: v for k, v in auth.items() if v not in (None, "")}
    if cleaned.get("access_token") or (
        cleaned.get("username") and cleaned.get("password")
    ) or (
        cleaned.get("encrypted_username") and cleaned.get("encrypted_password")
    ):
        return cleaned
    return None


def auth_configured() -> bool:
    return auth_info_from_env_or_config() is not None
