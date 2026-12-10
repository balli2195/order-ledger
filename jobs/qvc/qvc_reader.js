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
    // description: the page's text between "Description" and "Print this Page", else the description block itself
    // live page, Dec 9, 2026: the description sits in [data-testid="long-description-accordion-content"]
    let desc = txt(d.querySelector('[data-testid="long-description-accordion-content"]'))
      || txt(d.querySelector('[data-testid="product-description"]')).replace(/^Description\s*/, '')
      || (body.match(/Description\s+(.*?)\s+Print this Page/) || [])[1] || '';
    if (!desc) {
      try {
        const blocks = [...d.querySelectorAll('[id*="escription"], [class*="escription"], [id*="ProductDetail"], [class*="productDetail"]')]
          .map(txt).filter((t) => t && t.length > 40 && !/^(Watch Live|Items On Air)/.test(t));
        desc = blocks.sort((x, y) => y.length - x.length)[0] || '';
        desc = desc.replace(/^Description\s*/, '').replace(/\s*Print this Page.*$/, '');
      } catch (e) { desc = ''; }
    }
    // what's in the item (Nick, Dec 9, 2026: "the product information for what is in the products or sets is typically
    // on the product page description"): the description's "Includes:" block, one line per piece
    let includes = [];
    try {
      const box = d.querySelector('[data-testid="long-description-accordion-content"]') || d.querySelector('[data-testid="product-description"]');
      const raw = box ? box.innerHTML : '';
      const lined = raw.replace(/<br\s*\/?>/gi, '\n').replace(/<\/?(p|li|div|h\d|ul|ol|section)\b[^>]*>/gi, '\n')
        .replace(/<[^>]+>/g, '').replace(/&amp;/g, '&').replace(/&nbsp;/g, ' ').replace(/&#39;|&rsquo;/g, "'").replace(/&quot;/g, '"');
      const m = lined.match(/Includes?\s*:?\s*\n([\s\S]*)/i);
      if (m) {
        for (const line of m[1].split('\n').map((x) => x.replace(/^[\s•\-*]+/, '').trim())) {
          if (!line) continue;   // tags leave blank lines; the list ends at a heading or prose
          if (/^(Show More|Show Less|Certified|Print this Page|Directions|How to Use|Key Ingredients|Ingredients|From |Made in|Origin)/i.test(line)) break;
          if (/:$/.test(line) || (line.length > 100 && /\.\s/.test(line))) break;
          if (line.length <= 200) includes.push(line);
          if (includes.length >= 30) break;
        }
      }
    } catch (e) { includes = []; }
    const contents = [...d.querySelectorAll('li')].map(txt)
      .filter((t) => t.length < 160 && /\b(\d+(\.\d+)?\s*-?\s*(fl\.?\s*)?(oz|ml|g|pc|piece|count|ct)\b|\boz\b)/i.test(t)).slice(0, 20);
    // shades sold on this item (Lead DB, Dec 9, 2026). QVC's swatches carry a label "<shade>  In Stock" / "Sold Out"
    // / "Waitlist" (seen on A734795: "Rich  In Stock"); only labels with a stock word count, so the site menu ("Watch
    // Live", "Cart, 0 items") never does. shade_stock = {shade: status}. Empty = not read, never "no shades".
    const STOCK = /^(.{1,50}?)\s*[,:-]?\s+(In Stock|Out of Stock|Sold Out|Waitlist|Low Stock|Limited Quantity|Only \d+ Left|Coming Soon)\b/i;
    const shade_stock = {};
    const swatchEls = [];
    try {
      for (const e of d.querySelectorAll('[aria-label], [title], [data-colorname], [data-color-name]')) {
        if (e.closest('header, nav, footer, [role="navigation"], [role="banner"]')) continue;
        const lab = (e.getAttribute('aria-label') || e.getAttribute('title') || '').replace(/\s+/g, ' ').trim();
        const m = lab.match(STOCK);
        const named = (e.getAttribute('data-colorname') || e.getAttribute('data-color-name') || '').trim();
        const name = (m ? m[1] : named).trim();
        if (!name || name.length > 50 || /^(select|choose|color|size)\b/i.test(name)) continue;
        if (!(name in shade_stock) || m) shade_stock[name] = m ? m[2] : (shade_stock[name] || null);
        swatchEls.push([name, e]);
      }
    } catch (e) { /* not read */ }
    // live page, Dec 9, 2026: <button data-testid="color-selector-849" data-link-name="Rich"> (849 = the shade photo code)
    const shade_images = {};
    try {
      for (const e of d.querySelectorAll('[data-testid^="color-selector-"]')) {
        const code = (e.getAttribute('data-testid').match(/color-selector-(\d{2,5})/) || [])[1];
        const name = (e.getAttribute('data-link-name') || '').trim();
        if (!name || name.length > 50) continue;
        if (!(name in shade_stock)) {
          const lab = (e.getAttribute('aria-label') || '').replace(/\s+/g, ' ');
          const m = lab.match(STOCK);
          shade_stock[name] = m ? m[2] : (/sold out|unavailable/i.test(lab + ' ' + e.className) ? 'Sold Out' : null);
        }
        if (code) shade_images[code] = name;
      }
    } catch (e) { /* best effort */ }
    const shades = Object.keys(shade_stock).slice(0, 80);
    // shade photos: QVC names a shade's image <item>_<code>.10x (A734795: _849 Rich). Codes not set from the
    // color-selector buttons: the swatch that holds the image, else the shade name nearest that code. {code: shade}
    try {
      for (const [name, e] of swatchEls) {
        const m = e.outerHTML.slice(0, 3000).match(/_(\d{2,5})\.1\d\d/);   // the swatch's own image only
        if (m && !(m[1] in shade_images)) shade_images[m[1]] = name;
      }
      if (item && shades.length) {
        const html = d.documentElement.innerHTML;
        const re = new RegExp(item.toLowerCase() + '_(\\d{2,5})\\.1\\d\\d', 'gi');
        let m;
        while ((m = re.exec(html))) {
          if (m[1] in shade_images) continue;
          const win = html.slice(Math.max(0, m.index - 600), m.index + 600);
          let best = null;
          // distance from the start of the image URL; a shade already tied to another photo counts as farther
          const urlStart = Math.max(html.lastIndexOf('http', m.index), m.index - 300);
          const at = urlStart - Math.max(0, m.index - 600);
          const used = new Set(Object.values(shade_images));
          for (const n of shades) {
            for (let k = win.indexOf(n); k >= 0; k = win.indexOf(n, k + 1)) {   // nearest occurrence of each name
              const dist = Math.abs(k - at) + (used.has(n) ? 1000 : 0);
              if (!best || dist < best[1]) best = [n, dist];
            }
          }
          if (best) shade_images[m[1]] = best[0];
        }
      }
    } catch (e) { /* best effort */ }
    // product photos for the photo check (Nick, Dec 9, 2026): every QVC image URL on the page (scene7 CDN), item's own first
    let images = [];
    try {
      const html = d.documentElement.innerHTML;
      const found = html.match(/https?:\/\/qvc\.scene7\.com\/is\/image\/QVC\/[A-Za-z0-9_\/.\-]+/g) || [];
      const own = item ? found.filter((u) => u.toLowerCase().includes('/' + item.toLowerCase())) : [];
      images = [...new Set((own.length ? own : found).map((u) => u.replace(/^http:/, 'https:').replace(/\.(jpg|png)$/i, '')))].slice(0, 12);
    } catch (e) { images = []; }
    // sold out = the whole item: a shade's "Sold Out" swatch doesn't make the item sold out while another shade is in stock
    const anyIn = Object.values(shade_stock).some((v) => /in stock|low stock|limited|left/i.test(v || ''));
    return { sh: sh ? Number(sh[1]) : null, free_sh: free && !sh, contents: includes.length ? includes : contents, includes,
      desc: desc.slice(0, 3000), shades, shade_stock,
      shade_images, images,
      oos: !anyIn && /\b(Sold Out|Currently unavailable|Waitlist|no longer available)\b/i.test(body), blocked: !/S&H|Add to Cart|Speed Buy/i.test(body) };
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
