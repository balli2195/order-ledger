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
  When the product page's Includes list says n of one product ("Two 8-oz ... Scrubs"), the split is 1 / n and any older
  share is ignored (`share_of_one`, Dec 22, 2026: B0DH98R2LJ kept 28% from an earlier item and showed 125% ROI, real 28%).
  QVC Easy Pay is installments, not a discount; codes aren't applied.
- Same filters as Sephora: ROI >= 15% (today's Buy Box, else lowest FBA, else 90-day average), live SP-API offers,
  live Listing Restrictions (open only), rank rule, decisions in the last 21 days, match-check gate, Lead Score
  (predicted ROI >= 10%), slow-seller rule (Slow sellers tab).
- Match-check gate: posted only when Nick marked the pair OK, the pair came from his own QVC lead ("Nick lead <date>"),
  or the check passed it (`extra.verified` / `extra.screened`). Unchecked profitable pairs go to Hub doc
  `qvc_jobs/check_queue`.

- Skipped brand pages (`skip_brands` in read_plan.json; Nick, Dec 22, 2026): Cay Skin and Josie Maran open QVC's whole
  beauty list (about 1,000 items, none of the brand's, 20 pages each). They aren't read or built. Prices of other brands'
  items in reads already saved are still used until the read is 2 days old. Take a slug out when its page is right again.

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

## Sold out, gone and returning items (Nick, Dec 9, 2026, option 1)
- A pair whose QVC item is sold out ("SOLD OUT / no longer available" page) or missing from its freshly read brand page
  gets extra.qvc_gone_since. After 14 days the daily run sets it inactive with extra.qvc_retired (never deleted). If the
  item is back on its brand page and not sold out, the pair is switched on again (extra.qvc_back).
- QVC usually gives a returning product a new item number. `qvc_build.py --new-only` (daily) matches items the matcher
  hasn't seen (state: $SEPH_DATA/qvc_cat/seen_items.json) and posts only pairs the Hub doesn't have. Nick's lead pairs
  follow the product: when a lead's item is gone, the current item with the same product words (QVC link slug vs item
  name, without duo / size / set words; Jaccard >= 0.75, clear best) gets the pair, reason "relinked from QVC item ...".

## QVC sets of different pieces: split pricing (Nick, Dec 9, 2026)
Nick, on "Foundation with Brush" (A721753) paired with the Foundation Brush listing (B0CKY5144L): "this is okay because
if the price is low enough i can still make a profit. however if the other product in the set is also on amazon then we
need to include that one too."
- Each piece of a QVC set ("with Brush", "&", 3Pc / 5-Piece regimens) is matched to its own Amazon listing.
- The set is one buy: cost = QVC price + S&H; proceeds = the sum of each matched piece's net (Buy Box minus referral and
  FBA fees). qvc_build.share_sets gives each piece a cost share = its net / the pieces' total net, so every piece's ROI
  equals the set's ROI. ASINs of the same piece (shades, sizes) are alternatives, not added. Piece counts inside the set
  aren't read yet (1 each).
- Only one piece on Amazon: it carries the whole set cost (the other pieces are unsold extras).
- A tool-only listing (brush) is fine for a QVC set that names that tool; it's wrong for the cosmetic alone.
- Suggestions show every piece as https://www.amazon.com/dp/<ASIN> with its Buy Box (one suggestion per piece ASIN,
  same set ROI). Nick's lead pairs keep the qvc_share from his cost.

## Photo check before posting (Nick, Dec 9, 2026)
"It's important that we are very confident that a pair matches so don't be conservative with image checking. The ROI is
useless if we don't even know a pair match."
- A QVC pair is posted only when `extra.photo_check.call == "same"` (or Nick set match_ok). No exception for high
  confidence, lead pairs or the older title-only screen. Different / unsure / "QVC photo unread" are held and listed.
  Open suggestions whose photo check fails are expired by the daily run.
- Photos: Amazon = every image slot from the SP-API catalog (free, 1000 px). QVC = every scene7 image URL on the product
  page (qvc_reader.js `images`, kept by the Hub upload since this change), downloaded by `qvc_check.py prep` one every 4 s;
  a 403/418/429 stops all QVC downloads for the run.
- The routine's Claude opens every photo, reads the labels (size, mini/travel, shade, set contents; a different SPF is checked: same line in another version = same, a sibling product = different) and
  answers same / different / unsure. `qvc_check.py apply` writes extra.photo_check {call, why, at, images}; the candidate
  note starts with "Photo check: same (date): why".
- Product pages of queued pairs without photos go first in reader/qvc_todo.

## Sephora matching principles apply to QVC (Lead DB, Dec 9, 2026)
jobs/sephora/MATCHING_PRINCIPLES.md and verify_prompt.md (Nov 20, 2026) are the rules for every store. On the QVC gate:
- One differing line word (Detailer, Microfine, Tinted, Pearl, Lite, Max ...) sends the pair to the check (medium,
  extra.check_why); two words, or one plus another product type, or one plus a size difference, block.
- Size within 3.5% passes; outside it the check decides (reformulation, one-size product), except when QVC sells the
  Amazon size as its own item (sold_sizes) or the item is a duo / Amazon pack (unit share needs the same unit size).
  Mini / travel / trial on one side still blocks unless both sizes agree.
- An Amazon set of QVC singles is a bundle (extra.bundle, priced one of each, S&H each); a piece QVC doesn't sell = no lead.
- Versions match (new / improved / reformulated / packaging words ignored). SPF stays out of the gate, but the check
  confirms a different SPF is the same line in another version (same name, format, size), not a sibling product
  (Nick, Dec 9: "sometimes a new variation of a product has a different spf and there is only the older one on amazon";
  Vacation Classic Face Lotion SPF 45 is not Classic Lotion SPF 30); sibling = different, can't tell = unsure.
  Refill vs jar blocks.
- The check reads the SP-API listing data, all photos, the live page when `amazon_page.read` is true (Claude in Chrome refuses
  amazon.com since Dec 11, 2026, so never open it there; a case the other evidence can't settle is "unsure") and searches the web when signals
  conflict; it records principle, evidence and sources. "different" may name correct_asin: Hub doc
  qvc_jobs/replacements, added by the next qvc_build.py run with its own check.

## QVC shades and shade photos (Dec 9, 2026)
- The reader takes shades only from swatch labels with a stock word ("Rich  In Stock", "Natural  Sold Out"), outside
  header/nav/footer: shades, shade_stock {shade: status}, shade_images {code: shade} (a734795_848.102 = Natural).
  Reads before this change hold QVC's site menu in `shades`; the daily run and the check ignore any read without
  shade_stock.
- A pair whose own shade is on QVC's waitlist, sold out or coming soon is held ("shade not in stock at QVC", Dec 11, 2026);
  the shade is the photo check's qvc_shade, else the longest shade name in the Amazon title. Its open suggestion expires,
  and pairs at 15%+ stay on the reader's list so a restock is seen. An unread status never holds a pair.
- An item is sold out only when no shade is in stock (one sold-out shade used to mark the whole item sold out).
- Check cases carry qvc_image_shades (photo file -> shade) and qvc_shade_for_listing; the checker answers qvc_shade,
  and the posted lead's note starts with "Buy QVC shade: ...".
- No contact sheets (Pillow isn't installed for the routine's python): the checker opens each photo.
- Tested on a mock page only (DOMParser in a browser tab, two layouts); not yet on a live QVC page.

## Two browsers read QVC (Nick, Dec 9, 2026: "Can we do some one each")
- chrome_old_mac (old MacBook Chrome, "Lead search" profile) and builtin_this_mac (the Claude app's built-in browser on
  the new MacBook, signed out of QVC) each read part of the list. The machines have different public IPs, so each has
  its own QVC limit. Both run qvc_reader.js and upload to the Hub with the same scoped token.
- `qvc_split.py` splits the day: product pages (queue order) then brands go to whichever browser has fewer pages so far.
  Pages queued only for their Includes list: at most `contents_pages_per_day` (20) a day, oldest queued first
  (qvc_todo.contents_since); photo-unread pages and open suggestions' pages are never capped.
  `--only <browser>` when the other is unavailable.
- jobs/qvc/read_plan.json holds each browser's pace (gap_s) and page cap and which brands are read (`all_open`, or
  `built_plus_unbuilt` with `unbuilt_per_day`). Nick's plans: 1 = built_plus_unbuilt, 20 a day, 60 s; 2 = the same
  at 15 s; 3 = all_open at 60 s. Until he picks: all_open, 15 s, 150 pages per browser.
- A 418 stops only the browser that got it; the run status names the browser.
- Live page check (built-in browser, Dec 9, 9:40 PM, A734795, 2 fetches, nothing uploaded): S&H $3.50; swatches are
  <button data-testid="color-selector-849" data-link-name="Rich">; only Rich is offered (Natural's photo _848 is still
  on the page); the description is in [data-testid="long-description-accordion-content"]. The reader uses those first.
- Not yet checked: whether a scheduled run can open the built-in browser without someone at the Mac. If it can't, the
  routine records it and reads everything in Chrome.

## The Includes list decides what's in a QVC item (Nick, Dec 9, 2026)
"the product information for what is in the products or sets is typically on the product page description."
- The reader saves the description's "Includes:" block as `includes` (one line per piece, to the next heading, prose,
  "Show More" or "Certified ..."), and as `contents` when present. A734795: ["Two 4-oz Tinted Defense Day Creams SPF 40"].
- qvc_build.units_from_includes: piece count ("Two", "2", "(2)") and whether the pieces differ (other product, or the
  same product in other sizes). Accessories with no size (spoolie, bag, sharpener) are free extras, not pieces.
  It replaces the name-based units when the page is read.
- Sizes and mini vs full come from the Includes list first (qvc_size_text; QM.gate's contents), then the name and page.
  This covers gate, the size post-pass, requalify and qvc_daily size_why. share_sets prices a set whose pieces the
  Includes list names even if the name doesn't.
- recheck_contents (each qvc_build run): pairs held or blocked only for contents reasons (set contents unread, QVC set
  of different pieces, Amazon listing is a set, mini/travel/trial, multi-unit size, QVC size unread) are gated again
  from the Includes list. A pair that now passes comes back at medium (the photo check decides). Nick's leads and
  checked pairs are left alone.
- Queue: those pairs' product pages read before the Includes parser go right after the photo-unread pages
  (counts.contents_unread_pages). Dec 9: 60 such pairs on 77 items with 269 active "QVC size unread" holds counted
  separately (those queue only when worth 15%+).

## Nick's block review (Dec 10, 2026): block only a real other product
Nick checked 22 blocked pairs: 10 blocks right, 12 wrong. The gate now (qvc_build.decide, used by the build and by
regate_blocked) blocks only a real other product (type, area, refill, a set with a piece QVC doesn't sell, a QVC mini
on a full-size listing, a listing whose QVC size another paired listing has). These go to the photo check instead:
- a free gift in the Amazon title ("With Mini Mascara Gift": QM.no_gift); a bag / pouch / case is a free extra, not a
  piece (QM.no_extra, units_of);
- a word on one side only (Sheer, Ultra Fine, Rose-tinted, Hydrating): photos plus a search for both versions on the
  brand site (MATCHING_PRINCIPLES.md 3);
- a title size, alone or with a word, multi-unit items too: the photo label beats the title (Glycolic Cleanser title
  32 oz, label 12 fl oz; Westmore title 7 fl oz, label 3.4 fl oz);
- a QVC set: the listing is one piece of it (split pricing, share_sets);
- '&' / 'and' between product words is one product described (WEN "Shampoo & Conditioner Cowash"); only '+' joins pieces;
- collab / special editions (x LoveShackFancy): never blocked, the lead says "Special edition: Nick decides";
- low confidence: the check decides, not inactive.
- better_pairs: a bigger QVC item can fill a smaller listing (size_note), but when a listing with the QVC size (or a
  full-size listing, for an Amazon travel size) is paired to the same item, the smaller one is blocked
  (HydroShield 1.7 oz vs B07DD178TB 3.4 oz; Benetint travel size).
Regate on Dec 10: 170 blocked pairs decided again, 150 back on (55 low confidence, 24 size, 16 set + word,
10 '&' sets, 41 one-side words, 3 Amazon mini, 2 collab), 20 still blocked with a new reason. Nick's 20 verdicts
are in match_gold/QVC (374 pairs: 339 correct, 35 wrong).
