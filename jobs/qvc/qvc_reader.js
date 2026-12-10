// QVC reader (Dec 9, 2026). QVC answers scripts with HTTP 418 (Akamai), so its pages are read inside a qvc.com tab of
// Chrome on the old MacBook ("Lead search" profile, signed out), the same way the Sephora reader works. Reads only.
//
// 1. In the session: POST /api/engine/upload-token {"purpose":"qvc_pages","hours":3} (engine key) -> token.
// 2. Open https://www.qvc.com/ in a new tab, then run this file with javascript_tool after replacing __TOKEN__.
// 3. Start a read (returns at once; it runs in the page and uploads to the Hub every few pages):
//      qvcRead({brands: [{slug, url}, ...], products: [{item, url}, ...]})
//    brands = brand pages (/c/beauty/<slug>/-/<id>/c.html): every product with price, was price, badges, "in carts";
//    products = product pages (/p/<slug>/<item>): S&H, contents with sizes, description, sold out.
// 4. Poll `JSON.stringify(window.qv)` every minute or two until window.qv.finished. window.qv.errors lists failures;
//    if 3 pages in a row fail (blocked), it stops and says so.
// One page every 15 s, at most 150 pages a run (QVC answered 418 after 38 pages at 6 s on Dec 9, 2026). If QVC
// answers 418 three times in a row the read stops; wait an hour or more before the next one.
(() => {
  const HUB = 'https://order-ledger-3mt6.onrender.com';
  const TOKEN = '__TOKEN__';
  let GAP = 15000;   // Dec 9, 2026: one page every 6 s got HTTP 418 after 38 pages; 15 s, and at most `max_pages` a run
  // Waits run on a worker timer: Chrome slows page timers in background tabs to about one a minute (Dec 9, 2026).
  let sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  try {
    const w = new Worker(URL.createObjectURL(new Blob(['onmessage=e=>setTimeout(()=>postMessage(e.data.id),e.data.ms)'], { type: 'text/javascript' })));
    const cb = {};
    w.onmessage = (e) => { const f = cb[e.data]; delete cb[e.data]; if (f) f(); };
    sleep = (ms) => new Promise((r) => { const id = Math.random().toString(36).slice(2); cb[id] = r; w.postMessage({ id, ms }); });
  } catch (e) { /* page timers, slower in the background */ }
  const num = (s) => { const m = String(s || '').replace(/,/g, '').match(/\$?\s*(\d+(?:\.\d{1,2})?)/); return m ? Number(m[1]) : null; };
  const txt = (e) => (e ? e.textContent.replace(/\s+/g, ' ').trim() : '');

  async function get(path) {
    const r = await fetch(path, { credentials: 'include' });
    if (r.status !== 200) throw new Error('HTTP ' + r.status);
    return new DOMParser().parseFromString(await r.text(), 'text/html');
  }

  function parseBrand(d) {
    const items = [...d.querySelectorAll('.galleryItem')].map((g) => {
      const a = g.querySelector('a[href*="/p/"]');
      const social = txt(g.querySelector('.socialBadge'));
      const colors = (txt(g).match(/(\d+) Colors? Available/) || [])[1];
      return {
        item: g.getAttribute('data-item-id'),
        name: g.getAttribute('data-cnstrc-item-name') || txt(g.querySelector('.productDesc')),
        url: a ? a.getAttribute('href').split('?')[0] : null,
        price: num(txt(g.querySelector('.priceSell')) || g.getAttribute('data-cnstrc-item-price')),
        was: num(txt(g.querySelector('.priceOld'))),
        badges: [...g.querySelectorAll('.productBadge, .productPromo')].map(txt).filter(Boolean),
        carts: (social.match(/([\d,]+) in carts/) || [])[1]?.replace(/,/g, '') || null,
        colors: colors || null,
        img: (() => { const i = g.querySelector('img'); const u = i && (i.getAttribute('data-src') || i.getAttribute('src') || ''); return /scene7/.test(u) ? u.split('?')[0] : null; })(),
      };
    }).filter((x) => x.item);
    const m = txt(d.body).match(/\d+\s*-\s*\d+\s*of\s*(\d+)/);
    return { items, total: m ? Number(m[1]) : items.length };
  }

  function parseProduct(d, item) {
    const body = txt(d.body);
    const sh = body.match(/S&H:\s*\$\s*([\d.]+)/);
    const free = /S&H:\s*Free|Free S&H/i.test(body);
    const desc = (body.match(/Description\s+(.*?)\s+Print this Page/) || [])[1] || '';
    const contents = [...d.querySelectorAll('li')].map(txt)
      .filter((t) => t.length < 160 && /\b(\d+(\.\d+)?\s*-?\s*(fl\.?\s*)?(oz|ml|g|pc|piece|count|ct)\b|\boz\b)/i.test(t)).slice(0, 20);
    // shade / color options sold on this item (Lead DB round 4, Dec 9, 2026). Best effort, not yet checked on a live
    // QVC page: swatch / color option labels; an empty list means "not read", never "no shades".
    let shades = [];
    try {
      const els = d.querySelectorAll('[class*="olor"] [aria-label], [class*="watch"] [aria-label], [class*="olor"] option, [class*="watch"] [title], [data-color], [data-colorname]');
      shades = [...new Set([...els].map((e) => (e.getAttribute('data-colorname') || e.getAttribute('data-color') || e.getAttribute('aria-label') || e.getAttribute('title') || txt(e) || '').trim())
        .filter((t) => t && t.length <= 40 && !/select|choose|color$/i.test(t)))].slice(0, 80);
    } catch (e) { shades = []; }
    // product photos for the photo check (Nick, Dec 9, 2026): every QVC image URL on the page (scene7 CDN), item's own first
    let images = [];
    try {
      const html = d.documentElement.innerHTML;
      const found = html.match(/https?:\/\/qvc\.scene7\.com\/is\/image\/QVC\/[A-Za-z0-9_\/.\-]+/g) || [];
      const own = item ? found.filter((u) => u.toLowerCase().includes('/' + item.toLowerCase())) : [];
      images = [...new Set((own.length ? own : found).map((u) => u.replace(/^http:/, 'https:').replace(/\.(jpg|png)$/i, '')))].slice(0, 12);
    } catch (e) { images = []; }
    return { sh: sh ? Number(sh[1]) : null, free_sh: free && !sh, contents, desc: desc.slice(0, 3000), shades, images,
      oos: /\b(Sold Out|Currently unavailable|Waitlist|no longer available)\b/i.test(body), blocked: !/S&H|Add to Cart|Speed Buy/i.test(body) };
  }

  async function upload(payload) {
    const r = await fetch(HUB + '/api/qvc-pages/upload', { method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Upload-Token': TOKEN }, body: JSON.stringify(payload) });
    if (!r.ok) throw new Error('upload HTTP ' + r.status + ' ' + (await r.text()).slice(0, 200));
    return r.json();
  }

  window.qvcRead = ({ brands = [], products = [], gap = 15000, max_pages = 150 } = {}) => {
    GAP = gap;
    const qv = window.qv = { started: new Date().toISOString(), brands_done: 0, brands_total: brands.length, products_done: 0,
      products_total: products.length, pages: 0, uploaded: { brands: 0, products: 0 }, errors: [], finished: false };
    let fails = 0;
    const page = async (path) => {
      if (qv.pages >= max_pages) throw new Error('page limit ' + max_pages + ' reached (rest next run)');
      const d = await get(path); qv.pages++; fails = 0; return d;
    };
    (async () => {
      try {
        let buf = {};
        for (const b of brands) {
          try {
            const base = new URL(b.url, location.origin).pathname;
            const d = await page(base);
            const first = parseBrand(d);
            const all = first.items;
            const pages = Math.ceil(first.total / Math.max(first.items.length, 1));
            for (let p = 2; p <= Math.min(pages, 20); p++) {
              await sleep(GAP);
              all.push(...parseBrand(await page(base + '?currentPage=' + p)).items);
            }
            buf[b.slug] = { items: all, total: first.total };
          } catch (e) {
            qv.errors.push(b.slug + ': ' + (e.message || e)); fails++;
          }
          qv.brands_done++;
          if (Object.keys(buf).length >= 5) { const r = await upload({ brands: buf }); qv.uploaded.brands += r.brands; buf = {}; }
          if (fails >= 3) throw new Error('3 pages in a row failed (blocked?)');
          await sleep(GAP);
        }
        if (Object.keys(buf).length) { const r = await upload({ brands: buf }); qv.uploaded.brands += r.brands; }
        let pbuf = {};
        for (const p of products) {
          try {
            pbuf[p.item] = parseProduct(await page(new URL(p.url, location.origin).pathname), p.item);
          } catch (e) {
            qv.errors.push(p.item + ': ' + (e.message || e)); fails++;
          }
          qv.products_done++;
          if (Object.keys(pbuf).length >= 25) { const r = await upload({ products: pbuf }); qv.uploaded.products += r.products; pbuf = {}; }
          if (fails >= 3) throw new Error('3 pages in a row failed (blocked?)');
          await sleep(GAP);
        }
        if (Object.keys(pbuf).length) { const r = await upload({ products: pbuf }); qv.uploaded.products += r.products; }
      } catch (e) {
        qv.errors.push('STOPPED: ' + (e.message || e)); qv.stopped = true;
      }
      qv.finished = new Date().toISOString();
    })();
    return 'qvcRead started: ' + brands.length + ' brands, ' + products.length + ' products';
  };
  window.qvParse = { parseBrand, parseProduct, get };
  return 'qvcRead ready';
})();
