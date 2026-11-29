"""Daily FBA stock read for the whole account (Nick, Nov 29, 2026).

Reads Amazon's FBA inventory summaries (SP-API, Marketplace granularity, with details) page by page, then posts every
SKU to the Hub in one call: POST /api/engine/fba-stock with complete=true, so the Hub overwrites fba_stock and adds
today's fba_stock_daily rows. The Hub zeroes SKUs that a complete read didn't list.

Read only: nothing is changed at Amazon. The post happens only after the last page, so a failed read leaves the
previous figures in place (the Hub check and the summary line say so).

Env (set on the Render cron job, never written into files):
  SPAPI_CLIENT_ID, SPAPI_CLIENT_SECRET, SPAPI_REFRESH_TOKEN   SP-API login (same as the Lead Score server)
  ENGINE_KEY                                                  Hub engine key (X-Engine-Key)
  HUB_URL                                                     optional; default https://order-ledger-3mt6.onrender.com

Run:  python3 jobs/fba_stock/fba_stock.py            (reads and posts)
      python3 jobs/fba_stock/fba_stock.py --dry-run  (reads, prints the totals, posts nothing)
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

LWA_URL = "https://api.amazon.com/auth/o2/token"
SP_URL = "https://sellingpartnerapi-na.amazon.com"
MARKETPLACE = "ATVPDKIKX0DER"      # amazon.com
DEFAULT_HUB = "https://order-ledger-3mt6.onrender.com"
CENTRAL = ZoneInfo("America/Chicago")
PAGE_PAUSE = 0.6                   # the inventory summaries call allows 2 a second; stay under it
MAX_RETRIES = 6


def parse_summaries(pages: list[dict]) -> tuple[list[dict], dict]:
    """SP-API inventory summary pages -> (rows for the Hub, totals). Pure: no network, no database."""
    rows: list[dict] = []
    seen: set[str] = set()
    for page in pages:
        for x in page.get("payload", {}).get("inventorySummaries", []):
            sku = x.get("sellerSku")
            asin = x.get("asin")
            if not sku or not asin:
                continue
            if sku in seen:          # the same SKU on a later page would double count
                continue
            seen.add(sku)
            d = x.get("inventoryDetails") or {}
            res = d.get("reservedQuantity") or {}
            rows.append({
                "sku": sku,
                "asin": asin,
                "fnsku": x.get("fnSku"),
                "fulfillable": int(d.get("fulfillableQuantity") or 0),
                "reserved": int(res.get("pendingTransshipmentQuantity") or 0) + int(res.get("fcProcessingQuantity") or 0),
                "inbound_working": int(d.get("inboundWorkingQuantity") or 0),
                "inbound_shipped": int(d.get("inboundShippedQuantity") or 0),
                "inbound_receiving": int(d.get("inboundReceivingQuantity") or 0),
            })
    totals = {
        "skus": len(rows),
        "asins": len({r["asin"] for r in rows}),
        "fulfillable": sum(r["fulfillable"] for r in rows),
        "reserved": sum(r["reserved"] for r in rows),
        "inbound": sum(r["inbound_working"] + r["inbound_shipped"] + r["inbound_receiving"] for r in rows),
    }
    return rows, totals


def access_token(client: httpx.Client, env: dict) -> str:
    r = client.post(LWA_URL, data={
        "grant_type": "refresh_token",
        "refresh_token": env["SPAPI_REFRESH_TOKEN"],
        "client_id": env["SPAPI_CLIENT_ID"],
        "client_secret": env["SPAPI_CLIENT_SECRET"],
    }, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"SP-API login failed: HTTP {r.status_code}")
    return r.json()["access_token"]


def read_pages(client: httpx.Client, token: str) -> list[dict]:
    """Every page of the account's FBA inventory summaries. Raises if a page can't be read."""
    pages: list[dict] = []
    next_token = None
    while True:
        params = {"granularityType": "Marketplace", "granularityId": MARKETPLACE,
                  "marketplaceIds": MARKETPLACE, "details": "true"}
        if next_token:
            params["nextToken"] = next_token
        for attempt in range(MAX_RETRIES):
            r = client.get(f"{SP_URL}/fba/inventory/v1/summaries", params=params,
                           headers={"x-amz-access-token": token}, timeout=120)
            if r.status_code == 429:
                time.sleep(min(60, 2 ** attempt * 2))
                continue
            break
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or "payload" not in body:
            raise RuntimeError(f"Inventory page failed: HTTP {r.status_code} after {attempt + 1} tries")
        pages.append(body)
        next_token = body.get("pagination", {}).get("nextToken")
        if not next_token:
            return pages
        time.sleep(PAGE_PAUSE)


def post_snapshot(client: httpx.Client, hub: str, engine_key: str, rows: list[dict]) -> dict:
    now = datetime.now(timezone.utc)
    body = {
        "day": now.astimezone(CENTRAL).date().isoformat(),
        "read_at": now.isoformat(),
        "complete": True,
        "rows": rows,
    }
    r = client.post(f"{hub.rstrip('/')}/api/engine/fba-stock", json=body,
                    headers={"X-Engine-Key": engine_key}, timeout=300)
    if r.status_code != 200:
        raise RuntimeError(f"Hub refused the post: HTTP {r.status_code} {r.text[:200]}")
    return r.json()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="read from Amazon and print the totals; post nothing")
    args = ap.parse_args(argv)

    env = {k: os.environ.get(k, "") for k in ("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN",
                                              "ENGINE_KEY", "HUB_URL")}
    missing = [k for k in ("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
               if not env[k]] + ([] if args.dry_run or env["ENGINE_KEY"] else ["ENGINE_KEY"])
    if missing:
        print(f"FBA stock: missing environment variables: {', '.join(missing)}", file=sys.stderr)
        return 1

    with httpx.Client() as client:
        try:
            token = access_token(client, env)
            pages = read_pages(client, token)
        except (RuntimeError, httpx.HTTPError) as e:
            # Nothing was posted, so the Hub keeps the previous read.
            print(f"FBA stock: FAILED, Hub not changed: {e}", file=sys.stderr)
            return 2
        rows, totals = parse_summaries(pages)
        print(f"FBA stock read: {totals['skus']} SKUs, {totals['asins']} ASINs, "
              f"{totals['fulfillable']} available, {totals['reserved']} reserved, {totals['inbound']} inbound")
        if args.dry_run:
            return 0
        try:
            res = post_snapshot(client, env["HUB_URL"] or DEFAULT_HUB, env["ENGINE_KEY"], rows)
        except (RuntimeError, httpx.HTTPError) as e:
            print(f"FBA stock: read OK but the Hub post failed: {e}", file=sys.stderr)
            return 2
        print(f"FBA stock posted to the Hub: {res.get('rows')} rows for {res.get('day')}, {res.get('zeroed')} SKUs zeroed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
