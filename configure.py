#!/usr/bin/env python3
"""
Initial setup for the ShopGoodwill app.

Asks for the folders, ShopGoodwill login, shipping ZIP and port the app needs,
then writes them to a local, git-ignored ".env" file. Run it again any time to
change settings; current values are offered as defaults.

    python configure.py

Uses only the Python standard library.
"""
from __future__ import annotations

import getpass
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ENV_FILE = APP_DIR / ".env"

# Order matters only for readability of the written file.
KNOWN_KEYS = [
    "SHOPGOODWILL_USERNAME",
    "SHOPGOODWILL_PASSWORD",
    "SHOPGOODWILL_ACCESS_TOKEN",
    "SHOPGOODWILL_ENCRYPTED_USERNAME",
    "SHOPGOODWILL_ENCRYPTED_PASSWORD",
    "SHOPGOODWILL_DATA_DIR",
    "SHOPGOODWILL_IMAGES_DIR",
    "SHOPGOODWILL_DB",
    "SHOPGOODWILL_ZIP",
    "SHOPGOODWILL_LOCAL_SELLERS",
    "SHOPGOODWILL_LOCAL_SELLER_IDS",
    "SHOPGOODWILL_LOCAL_SELLER_NAMES",
    "SHOPGOODWILL_HOST",
    "SHOPGOODWILL_PORT",
    "SHOPGOODWILL_DISPLAY_TZ",
    "SHOPGOODWILL_LEGACY_XLSX",
]


def read_env(path: Path) -> tuple[dict[str, str], list[str]]:
    """Return (values, raw lines) from an existing .env, preserving unknown lines."""
    values: dict[str, str] = {}
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    return values, lines


def quote(value: str) -> str:
    if value == "" or any(c in value for c in ' #"\'\\'):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def write_env(path: Path, new: dict[str, str], old_lines: list[str]) -> None:
    """Write known keys, keeping any extra keys/comments the user added."""
    out: list[str] = ["# ShopGoodwill app settings - written by configure.py.",
                      "# This file is private and git-ignored. Do not share it."]
    written = set()
    for key in KNOWN_KEYS:
        if key in new and new[key] != "":
            out.append(f"{key}={quote(new[key])}")
            written.add(key)
    extras = []
    for raw in old_lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k = line.split("=", 1)[0].strip()
        if k not in KNOWN_KEYS and k not in written:
            extras.append(raw)
            written.add(k)
    if extras:
        out.append("")
        out.append("# Other settings")
        out.extend(extras)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)  # best effort; ignored on some systems
    except OSError:
        pass


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def ask_yes_no(prompt: str, default: bool = False) -> bool:
    d = "Y/n" if default else "y/N"
    answer = ask(f"{prompt} ({d})").lower()
    if not answer or answer in ("y/n",):
        return default
    return answer.startswith("y")


def ask_secret(prompt: str, has_current: bool) -> str | None:
    """Return new secret, '' to clear is not allowed; None means keep current."""
    hint = " (leave blank to keep current)" if has_current else ""
    while True:
        try:
            value = getpass.getpass(f"{prompt}{hint}: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if value:
            return value
        if has_current:
            return None
        print("  A value is required.")


def resolve(value: str) -> Path:
    p = Path(value).expanduser()
    return (p if p.is_absolute() else APP_DIR / p)


def ask_dir(prompt: str, default: str) -> str:
    while True:
        value = ask(prompt, default)
        path = resolve(value)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_test"
            probe.write_text("", encoding="utf-8")
            probe.unlink()
            return value
        except OSError as e:
            print(f"  Cannot use {path}: {e}")


def ask_port(default: str) -> str:
    while True:
        value = ask("Web UI port", default)
        if value.isdigit() and 1 <= int(value) <= 65535:
            return value
        print("  Enter a port number between 1 and 65535.")


def main() -> int:
    print("=" * 60)
    print("  ShopGoodwill app - initial setup")
    print("=" * 60)
    print("Answers are saved to .env in this folder (private, never committed).\n")

    current, old_lines = read_env(ENV_FILE)
    new = dict(current)
    if current:
        print("Existing settings found; press Enter to keep each current value.\n")

    # --- Folders -----------------------------------------------------------
    print("1) Folders")
    data_dir = ask_dir("Data folder (database, caches, logs)",
                       current.get("SHOPGOODWILL_DATA_DIR", "./data"))
    default_images = current.get("SHOPGOODWILL_IMAGES_DIR") or (
        "./data/images" if data_dir == "./data" else str(resolve(data_dir) / "images")
    )
    images_dir = ask_dir("Downloaded photos folder", default_images)
    new["SHOPGOODWILL_DATA_DIR"] = data_dir
    new["SHOPGOODWILL_IMAGES_DIR"] = images_dir

    # Database: SQLite is the default and needs no server.
    db_default = current.get("SHOPGOODWILL_DB", "")
    print(f"\n   Database: SQLite (default), stored at "
          f"{db_default or str(resolve(data_dir) / 'shopgoodwill.sqlite')}")
    if ask_yes_no("   Use a different SQLite file location?", False):
        new["SHOPGOODWILL_DB"] = ask("   SQLite database file", db_default or "./data/shopgoodwill.sqlite")
    elif db_default:
        new["SHOPGOODWILL_DB"] = db_default
    print()

    # --- Credentials -------------------------------------------------------
    print("2) ShopGoodwill account")
    legacy = APP_DIR / "shopgoodwill-scripts-main" / "config.json"
    has_user = bool(current.get("SHOPGOODWILL_USERNAME"))
    if legacy.is_file() and not has_user:
        print("   (A shopgoodwill-scripts-main/config.json exists; credentials there are")
        print("    used only if none are saved here.)")
    username = ask("ShopGoodwill username" + (" (Enter keeps current)" if has_user else ""),
                   current.get("SHOPGOODWILL_USERNAME", ""))
    if username:
        new["SHOPGOODWILL_USERNAME"] = username
        pw = ask_secret("ShopGoodwill password", bool(current.get("SHOPGOODWILL_PASSWORD")) and username == current.get("SHOPGOODWILL_USERNAME"))
        if pw:
            new["SHOPGOODWILL_PASSWORD"] = pw
    else:
        print("   Skipped. The app will start, but account features need a login.")
    print()

    # --- Shipping / display ------------------------------------------------
    print("3) Shipping and display")
    new["SHOPGOODWILL_ZIP"] = ask("Your ZIP code for shipping estimates",
                                  current.get("SHOPGOODWILL_ZIP", ""))
    print("   Local stores: sellers near you where you can pick up. They get $0 shipping,")
    print("   and only their pickup-only items are shown. Add several, separated by commas.")
    print("   Use the ShopGoodwill seller ID, optionally with a name: 123:Downtown Store,456")
    cur_local = current.get("SHOPGOODWILL_LOCAL_SELLERS") or current.get("SHOPGOODWILL_LOCAL_SELLER_IDS", "")
    local = ask("   Local store seller IDs (blank for none, - to clear)", cur_local)
    if local == "-":
        local = ""
    if local:
        new["SHOPGOODWILL_LOCAL_SELLERS"] = local
        new.pop("SHOPGOODWILL_LOCAL_SELLER_IDS", None)
    else:
        new.pop("SHOPGOODWILL_LOCAL_SELLERS", None)
        new.pop("SHOPGOODWILL_LOCAL_SELLER_IDS", None)
    new["SHOPGOODWILL_DISPLAY_TZ"] = ask("Display time zone",
                                         current.get("SHOPGOODWILL_DISPLAY_TZ", "America/New_York"))
    print()

    # --- Server ------------------------------------------------------------
    print("4) Web server")
    new["SHOPGOODWILL_PORT"] = ask_port(current.get("SHOPGOODWILL_PORT", "5056"))
    lan = ask_yes_no("Allow other devices on your network to open the UI?",
                     current.get("SHOPGOODWILL_HOST", "127.0.0.1") == "0.0.0.0")
    new["SHOPGOODWILL_HOST"] = "0.0.0.0" if lan else "127.0.0.1"
    print()

    # --- Optional imports --------------------------------------------------
    print("5) Optional extras (press Enter to skip)")
    if ask_yes_no("Import older orders from a legacy spreadsheet (.xlsx)?",
                  bool(current.get("SHOPGOODWILL_LEGACY_XLSX"))):
        new["SHOPGOODWILL_LEGACY_XLSX"] = ask("Path to the .xlsx file",
                                              current.get("SHOPGOODWILL_LEGACY_XLSX", ""))
    print()

    write_env(ENV_FILE, new, old_lines)
    print(f"Saved {ENV_FILE}")
    print("\nStart the app with:  python app.py   (Windows: start.bat)")
    print(f"Then open:           http://127.0.0.1:{new['SHOPGOODWILL_PORT']}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nSetup cancelled; nothing was saved.")
        sys.exit(1)
