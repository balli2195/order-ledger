# QVC Lead DB runbook (Dec 9, 2026)

QVC beauty products matched to Amazon ASINs, priced daily, posted to the Lead DB (store QVC) for Nick to review.
Same Lead DB tables as Sephora (`sephora_catalog`, `sephora_candidates`, store column); product ids look like `qvc:A754080`.
The Sephora jobs read store Sephora only (engine routes default `store=Sephora`), so the two never mix.
Pick the store at the top of the Lead DB page (the select shows once there are two stores).

## Rules
- Beauty only (Nick, Dec 9, 2026). Brands: `jobs/qvc/brands.json`, built by `brand_catalog.py` from QVC's beauty sitemaps;
  only brands with status `open` are built. Auto-approved brands count as open; brands that need invoices or documents
  are skipped (Nick: "only interested in auto approved brands", "not ones that require invoices").
- QVC answers scripts with HTTP 418 (Akamai). Never work around it. QVC pages are read only in Chrome on the old MacBook,
  signed-out "Lead search" profile (deviceId fe93b29a-4cf7-498f-ab74-23b11ad69fe4), with `qvc_reader.js`:
  one page every 15 s, at most 150 pages a run. On Dec 9 one page every 6 s got 418 after 38 pages. After a 418 stop,
  wait an hour or more.
- Cost per Amazon unit = (QVC price + S&H) x share x Amazon pack. share = 1 / units for a duo / trio / twinpack of one
  product; a set of different pieces needs `extra.qvc_share` (Nick's lead cost share, or set by hand) or it isn't priced.
  QVC Easy Pay is installments, not a discount; codes aren't applied.
- Same filters as Sephora: ROI >= 15% (today's Buy Box, else lowest FBA, else 90-day average), live SP-API offers,
  live Listing Restrictions (open only), rank rule, decisions in the last 21 days, match-check gate, Lead Score
  (predicted ROI >= 10%), slow-seller rule (Slow sellers tab).
- Match-check gate: posted only when Nick marked the pair OK, the pair came from his own QVC lead ("Nick lead <date>"),
  or the check passed it (`extra.verified` / `extra.screened`). Unchecked profitable pairs go to Hub doc
  `qvc_jobs/check_queue`.

## Steps
1. Engine key: `ENGINE_KEY=$(security find-generic-password -s hub-engine-key -w)` (plus keepa-api-key and the
   amazon-spapi-* keys for the Python jobs). Never print them.
2. Reader token: `POST /api/engine/upload-token {"purpose":"qvc_pages","hours":3}`.
3. In the old MacBook Chrome, open https://www.qvc.com/ in a new tab, run `qvc_reader.js` with the token in place of
   `__TOKEN__`, then `qvcRead({brands, products})`. The lists come from Hub doc `reader/qvc_todo`
   (`brands`: slugs, url from brands.json; `products`: [{item, url}]). Poll `JSON.stringify(window.qv)` until
   `finished`. Reads land in `store_pages` (store QVC): `GET /api/engine/qvc-pages?ids=brand:<slug>,A754080`.
4. New brands, or a weekly rebuild: `python3 -I jobs/qvc/qvc_build.py [--brands a,b] [--max-tokens 3000] [--dry-run]`.
   This reuses a Sephora Keepa pull of the same brand when it's under 30 days old; otherwise it costs about 3 tokens per
   ASIN. Brands the budget doesn't cover say "Keepa budget used up; next run".
5. Daily: `python3 -I jobs/qvc/qvc_daily.py [--dry-run] [--max-tokens 1500] [--no-score]`. It writes
   `$SEPH_DATA/qvc/out/<date>/daily_summary.md`, candidates.json, check_queue.json and product_todo.json. It also saves
   tomorrow's reader list (product pages: unread S&H on pairs that reach 15% before S&H, plus every posted or open
   suggestion).
6. Tests: `.venv/bin/python` runner over `tests/test_*.py` (`tests/test_qvc_units.py` covers duos and sets).

## Status Dec 9, 2026
- 47 open brands; 36 brand pages read (the last 11 stopped by a 418); 8 brands built: 633 pairs in the Hub
  (Westmore, Serious Skincare, Dr. Denese, Benefit, Josie Maran, Algenist, WEN, Lawless). The other open brands wait for
  Keepa budget.
- No product page read yet, so every pair is held for S&H. 24 product pages are queued (pairs at 15%+ before S&H).
