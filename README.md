# ShopGoodwill UI

Web UI (Flask + SPA) for browsing favorites and managing bids, styled like the AliExpress app.

## Bidding (EST) page

- Lists **open favorites** from your ShopGoodwill account  
- Converts auction end times from **Pacific → Eastern (ET / EST·EDT)**  
- Live countdown (client clock)  
- **Set max bid** → writes `{"max_bid": N}` on the favorite note (for `bid_sniper.py`)  
- **Dry-run bid** → checks bid path without placing  
- Quick schedule by item ID  

Other tabs: **Search**, **Closed favorites**, **Settings**.

## Setup

```bat
cd Shopgoodwill
copy .env.example .env
:: edit .env with username/password
start.bat
```

Or use existing `shopgoodwill-scripts-main\config.json` `auth_info`.

Open **http://127.0.0.1:5056**

## Sniper daemon

The UI schedules max bids on favorites. To actually snipe near end:

```bat
cd shopgoodwill-scripts-main
py -3.12 bid_sniper.py
```

## Images

- Listing galleries use ShopGoodwill `thumbnailUrlString` / `imageUrlString` (ngx-gallery sources).
- Opening a photo **downloads** full + thumb files under `F:\ShopGoodwill\SGW - Pictures\<item_id>\`.
- Served at `/api/media/items/<item_id>/...` and shown in the lightbox.
- Lightbox: **scroll / pinch / + −** to zoom, **drag** to pan, double-click toggles zoom.

## Port

Default **5056** (AliExpress app uses 5055). Override with `SHOPGOODWILL_PORT` in `.env`.

## Notes

- Credentials are **never** stored in this repo. Put them in a local `.env` (see `.env.example`) or in a local, git-ignored `shopgoodwill-scripts-main/config.json` (copy from `config.example.json`).
- Set `SHOPGOODWILL_ZIP` in `.env` to your ZIP code for shipping estimates.
- `shopgoodwill-scripts-main/` is the upstream [shopgoodwill-scripts](https://github.com/scottmconway/shopgoodwill-scripts) client (GPL, see its LICENSE).
- Local data (`data/`, photos, SQLite) is git-ignored.
