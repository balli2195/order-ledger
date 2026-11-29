# FBA stock and inbound, whole account (Nick, Nov 29, 2026)

Every day, the Hub reads Amazon's FBA stock for every SKU in the account and stores it, so each suggestion on To review
shows **FBA available** and **Inbound** for its ASIN.

- **Code:** `jobs/fba_stock/fba_stock.py` (read and post). Storage and roll-up: `app/fba_stock.py`. Tables `fba_stock`
  (latest read per SKU) and `fba_stock_daily` (one row per SKU per day, kept).
- **Read:** SP-API `GET /fba/inventory/v1/summaries` (Marketplace, amazon.com, with details), every page. Read only.
- **Post:** one `POST /api/engine/fba-stock` after the last page, with `complete: true`. The Hub overwrites `fba_stock`,
  and zeroes any SKU the complete read didn't list. A failed read posts nothing, so the previous figures stay.
- **Inbound** = working + shipped + receiving. **Available** = fulfillable. **Reserved** = pending transshipment +
  FC processing (same as the Lead Score buy-quantity code).

## Set up on Render (not done yet)

Create a **Cron Job** on Render (the Hub's `render.yaml` is reference only):

- Build: `pip install -r requirements.txt`
- Start: `python3 jobs/fba_stock/fba_stock.py`
- Schedule: `0 6 * * *` (6:00 UTC, about 1 am Central, after the Sephora jobs have finished reading)
- Environment variables (set in Render, never in a file):
  - `SPAPI_CLIENT_ID`, `SPAPI_CLIENT_SECRET`, `SPAPI_REFRESH_TOKEN` (same SP-API login as the Lead Score server)
  - `ENGINE_KEY` (the Hub engine key)
  - `HUB_URL` (optional; default `https://order-ledger-3mt6.onrender.com`)

## Check it

- `GET /api/engine/fba-stock` (engine key) returns the SKU count, ASIN count, last read time and last day stored.
- `GET /api/engine/fba-stock?asin=B0…` returns one ASIN's figures with each SKU.
- Run by hand, read only: `python3 jobs/fba_stock/fba_stock.py --dry-run` (needs the three SP-API variables).

## Tests

`python3 -m unittest tests/test_fba_stock.py` (no network, no database).
