# ShopGoodwill App

A self-hosted web app for browsing, tracking, and managing [ShopGoodwill](https://shopgoodwill.com) auctions. It wraps the open-source [shopgoodwill-scripts](https://github.com/scottmconway/shopgoodwill-scripts) Python client with a Flask backend and a single-page web UI, and keeps your data in a local **SQLite** database.

## Overview

The app runs on your own computer and opens in your browser. It signs in to your ShopGoodwill account, caches listings and photos locally, converts auction end times to your time zone, and helps you plan maximum bids that the companion `bid_sniper.py` script can place near the end of an auction.

**SQLite is the preferred default database.** It is stored locally in the data folder (`./data/shopgoodwill.sqlite` by default) and needs no external database server or setup.

## Features

- **Bidding page** with open favorites, auction end times converted from Pacific to your display time zone, and a live countdown.
- **Max-bid planning**: save a maximum bid on a favorite so `bid_sniper.py` can bid near the end; dry-run mode checks the bid path without placing a bid.
- **Search and saved queries**: run searches, save queries, and run a checklist of saved queries on a schedule (morning runner).
- **Orders and purchases**: import and review purchase orders and order line items, including from a legacy spreadsheet.
- **Photos**: listing galleries are downloaded to a local images folder and shown in a zoomable lightbox; optional image-based search of purchased items.
- **Local cache** in SQLite with refresh tools for prices, end times, sellers, shipping estimates, and pictures.
- **Local stores**: configure any number of nearby ShopGoodwill sellers as local pickup stores. Local stores get $0 shipping, pickup-only items are kept only for them, and the UI offers "Only local stores" / "Not local stores" filters plus a per-store toggle when more than one is configured. With no local stores configured, these controls are hidden and no pickup-only items are hidden.
- **Rate limiting** of requests to ShopGoodwill to be polite to the site.
- **Guided initial setup** (`configure.py`) that asks for folders, login, ZIP code, and port.

## Prerequisites

- Python 3.10 or newer (3.12 recommended)
- A ShopGoodwill account
- Windows, macOS, or Linux

Python packages are listed in `requirements.txt` (Flask, Requests, python-dotenv, and others). The optional image search uses `sentence-transformers`, NumPy, and OpenCV.

## Quick Start

```bash
# 1. Clone
git clone https://github.com/cephas374/shopgoodwill-app.git
cd shopgoodwill-app

# 2. Install dependencies (a virtual environment is recommended)
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 3. Initial setup (creates .env and the data folders)
python configure.py

# 4. Start the app
python app.py
```

Then open **http://127.0.0.1:5056** (or the port you chose).

On Windows you can also double-click `start.bat`, which installs dependencies, runs setup on the first launch, and starts the app.

If the app is started before setup has been run, it prints a reminder to run `python configure.py` (and offers to run it when started from a terminal).

## Initial Setup

`python configure.py` asks for:

| Prompt | Default |
| --- | --- |
| Data folder (SQLite database, caches, logs) | `./data` |
| Downloaded photos folder | `./data/images` |
| Database | SQLite in the data folder (optionally choose another SQLite file) |
| ShopGoodwill username and password (password is hidden while typing) | none |
| ZIP code for shipping estimates | none |
| Display time zone | `America/New_York` |
| Web UI port | `5056` |
| Allow other devices on your network | no (localhost only) |
| Local store seller IDs, comma-separated, optionally with names (e.g. 123:Downtown Store,456) | none |
| Optional: legacy orders spreadsheet (`.xlsx`) | skipped |

Folders are created automatically. Run `configure.py` again at any time to change settings; current values are offered as defaults.

## Configuration Reference

All settings live in `.env` in the app folder. Relative paths are relative to the app folder.

| Variable | Default | Description |
| --- | --- | --- |
| `SHOPGOODWILL_USERNAME` | empty | ShopGoodwill username |
| `SHOPGOODWILL_PASSWORD` | empty | ShopGoodwill password |
| `SHOPGOODWILL_ACCESS_TOKEN` | empty | Optional alternative to username/password |
| `SHOPGOODWILL_ENCRYPTED_USERNAME` / `SHOPGOODWILL_ENCRYPTED_PASSWORD` | empty | Optional alternative login values |
| `SHOPGOODWILL_DATA_DIR` | `./data` | Data folder: SQLite database, caches, logs |
| `SHOPGOODWILL_IMAGES_DIR` | `<data folder>/images` | Downloaded item photos |
| `SHOPGOODWILL_DB` | `<data folder>/shopgoodwill.sqlite` | SQLite database file |
| `SHOPGOODWILL_HOST` | `0.0.0.0` if unset; setup writes `127.0.0.1` | Bind address (`127.0.0.1` = this computer only) |
| `SHOPGOODWILL_PORT` | `5056` | Web UI port |
| `SHOPGOODWILL_ZIP` | empty | ZIP code for shipping estimates when a listing has none |
| `SHOPGOODWILL_LOCAL_SELLERS` | `empty` | Local stores / local pickup sellers: comma-separated seller IDs, optionally with a display name after a colon (e.g. 123:Downtown Store,456). They get $0 shipping and only their pickup-only items are shown |
| `SHOPGOODWILL_LOCAL_SELLER_IDS` | `empty` | Optional: comma-separated local seller IDs, merged with the above |
| `SHOPGOODWILL_LOCAL_SELLER_NAMES` | `empty` | Optional: seller-name fragments separated by a vertical bar, treated as local stores |
| `SHOPGOODWILL_DISPLAY_TZ` | `America/New_York` | Time zone for auction end times |
| `SHOPGOODWILL_LEGACY_XLSX` | `<data folder>/legacy_orders.xlsx` | Legacy orders spreadsheet for `import_old_xlsx.py` |
| `SHOPGOODWILL_REQUEST_DELAY_SEC` | `0.25` | Delay between requests to ShopGoodwill |
| `SHOPGOODWILL_ITEM_CONCURRENCY` | `10` | Items processed concurrently (max 10) |
| `SHOPGOODWILL_ITEM_STAGGER_SEC` | `0.15` | Stagger between item jobs |

Alternatively, credentials can be placed in `shopgoodwill-scripts-main/config.json` (copy from `config.example.json`). Values in `.env` take priority.

## Project Structure

```text
shopgoodwill-app/
├── app.py                      Flask routes and web server
├── configure.py                Interactive initial setup (writes .env)
├── config.py                   Settings, paths, and credential loading
├── db.py                       SQLite schema and storage
├── sgw_service.py              ShopGoodwill service layer used by the UI
├── images.py, image_search.py  Photo download/serving and image search
├── rate_limit.py               Request throttling
├── morning_saved_queries.py    Scheduled run of checked saved queries
├── refresh_cached_items.py     Refresh cached items
├── import_old_xlsx.py          Import orders from a legacy spreadsheet
├── delete_unwon_items.py       Remove cached items you did not win
├── _*.py                       Optional diagnostic/maintenance scripts
├── *.bat                       Windows launchers
├── static/index.html           Web UI
├── requirements.txt
├── .env.example                Documented settings template
└── shopgoodwill-scripts-main/  Upstream ShopGoodwill client library
```

Runtime data (`.env`, `data/`, photos, the SQLite file) is git-ignored.

## Usage Tips

- **Sniper daemon**: the UI schedules max bids on favorites; to actually bid near the end, run `python bid_sniper.py` inside `shopgoodwill-scripts-main/`.
- **Morning run**: tick queries in the Saved queries tab, then run `morning_saved_queries.bat` or `python morning_saved_queries.py`. On Windows it can be scheduled with Task Scheduler.
- **Refresh cache**: `refresh_cached_items.bat` offers a menu for refreshing cached items.
- **LAN access**: choose to allow other devices during setup, and on Windows run `open_firewall_5056.bat` once as Administrator if needed. The UI has no login of its own, so only expose it on a trusted network.
- **Photos** are stored under the images folder, one subfolder per item ID, and served by the app.

## Security and Privacy

- Credentials stay **local** in the git-ignored `.env` file (or `shopgoodwill-scripts-main/config.json`). `configure.py` writes `.env` with owner-only permissions where supported.
- Never commit `.env`, `config.json`, the `data/` folder, or downloaded photos.
- This project is not affiliated with or endorsed by ShopGoodwill. Use it in line with ShopGoodwill's terms, and review any bid before it is placed.

## Credits / Acknowledgments

- **[scottmconway/shopgoodwill-scripts](https://github.com/scottmconway/shopgoodwill-scripts)** by Scott Conway: the upstream Python ShopGoodwill client library, bundled in `shopgoodwill-scripts-main/`. This app wraps it for login, favorites, searches, and bid sniping. It is distributed under its own license; see `shopgoodwill-scripts-main/LICENSE`.
- [Flask](https://flask.palletsprojects.com/), [Requests](https://requests.readthedocs.io/), [python-dotenv](https://github.com/theskumar/python-dotenv), and the other packages in `requirements.txt`.
- [SQLite](https://www.sqlite.org/), the default local database.
