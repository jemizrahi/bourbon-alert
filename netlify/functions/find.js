// "Find a bottle" search for the Bourbon Drops app. Separate from the hourly tracker: no alerts, nothing saved.
// GET /.netlify/functions/find?q=pappy&zip=98103&ring=0[&lat=..&lng=..]
// The app calls ring 0, 1, 2... until a store has the bottle in stock (or rings run out).
//   ring 0: stores within 50 miles of the zip; ring 1: 50-100 miles; ring 2+: one region at a time, nearest first.
// The Kroger keys come from Netlify environment variables (set by tracker.py), never from the page.
const KROGER = "https://api.kroger.com/v1";
const DATA_URL = "https://raw.githubusercontent.com/jemizrahi/bourbon-alert/main/data.json";
const SITES = { "FRED MEYER": "https://www.fredmeyer.com", "QFC": "https://www.qfc.com", "KROGER": "https://www.kroger.com",
  "RALPHS": "https://www.ralphs.com", "SMITHS": "https://www.smithsfoodanddrug.com", "FRYS": "https://www.frysfood.com",
  "FOOD 4 LESS": "https://www.food4less.com" };
// Grocery stores can sell spirits in these states (not OR, ID, UT, MT, CO, TX...)
const LIQUOR_STATES = new Set(["WA", "AK", "NV", "AZ", "CA", "KY", "IN", "MI"]);
// Regions to widen into, one per ring after the first two
const REGIONS = [
  ["Seattle area", "98103", 47.67, -122.34], ["Everett area", "98201", 47.98, -122.2], ["Tacoma area", "98405", 47.25, -122.46],
  ["Olympia area", "98501", 47.04, -122.9], ["Bellingham area", "98225", 48.75, -122.48], ["Kitsap", "98310", 47.57, -122.63],
  ["Olympic Peninsula", "98362", 48.12, -123.43], ["Grays Harbor", "98520", 46.98, -123.82], ["Vancouver WA", "98660", 45.64, -122.67],
  ["Wenatchee", "98801", 47.42, -120.31], ["Yakima", "98901", 46.6, -120.5], ["Tri-Cities", "99336", 46.21, -119.14],
  ["Spokane", "99201", 47.66, -117.42], ["Anchorage", "99501", 61.22, -149.89], ["Mat-Su (AK)", "99654", 61.58, -149.44],
  ["Kenai (AK)", "99669", 60.49, -151.06], ["Fairbanks", "99701", 64.84, -147.72], ["Juneau", "99801", 58.3, -134.42],
  ["Las Vegas", "89101", 36.17, -115.14], ["Phoenix", "85004", 33.45, -112.07], ["Tucson", "85701", 32.22, -110.97],
  ["Bakersfield", "93301", 35.37, -119.02], ["Santa Barbara", "93101", 34.42, -119.7], ["Los Angeles", "90012", 34.06, -118.24],
  ["Pasadena", "91101", 34.15, -118.14], ["Orange County", "92801", 33.84, -117.95], ["Inland Empire", "92501", 33.98, -117.37],
  ["San Diego", "92101", 32.72, -117.16], ["Louisville", "40202", 38.25, -85.76], ["Indianapolis", "46204", 39.77, -86.16],
  ["Detroit", "48226", 42.33, -83.05],
];
const ALIASES = [[/\bpappy\b/g, "van winkle"], [/\beh taylor\b|\behtaylor\b|\bcolonel taylor\b|\bcol taylor\b/g, "taylor"],
  [/\bofbb\b|\bbirthday\b/g, "birthday bourbon"], [/\bwlw\b/g, "william larue weller"], [/\bgts\b/g, "george t stagg"],
  [/\bec\b/g, "elijah craig"], [/\bsazerac 18\b|\bsaz 18\b/g, "sazerac 18"], [/\bhh\b/g, "heaven hill"],
  [/\bjd\b/g, "jack daniel"], [/\bdaniels\b/g, "daniel"], [/\bsr\b/g, "special reserve"],
  [/\bfull proof\b/g, "full proof"], [/\bsib\b/g, "single barrel"]];
const FILLER = new Set(("find the a an any some nearest closest near me where is are can i get buy want looking look for of bottle bottles " +
  "year years yr yrs old bourbon whiskey whisky please search store stores with have has in stock or and").split(" "));

const norm = s => String(s || "").toLowerCase().replace(/['’`.]/g, "").replace(/[-_/&,]/g, " ").replace(/\s+/g, " ").trim();
function tokens(q) {
  let t = " " + norm(q) + " ";
  for (const [re, rep] of ALIASES) t = t.replace(re, rep);
  return t.split(" ").filter(w => w && !FILLER.has(w));
}
const fits = (name, toks) => { const n = " " + norm(name).replace(/btac:?/g, "btac ") + " "; return toks.every(w => n.includes(w)); };
const SPIRIT = /bourbon|whiskey|whisky|rye|scotch|tequila|cognac|rum|vodka|gin\b/i;
function miles(a, b, c, d) {
  const r = x => x * Math.PI / 180, h = Math.sin(r(c - a) / 2) ** 2 + Math.cos(r(a)) * Math.cos(r(c)) * Math.sin(r(d - b) / 2) ** 2;
  return 3958.8 * 2 * Math.asin(Math.sqrt(h));
}
const json = (status, body) => ({ statusCode: status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" }, body: JSON.stringify(body) });

async function token() {
  const basic = Buffer.from(`${process.env.KROGER_CLIENT_ID}:${process.env.KROGER_CLIENT_SECRET}`).toString("base64");
  const r = await fetch(`${KROGER}/connect/oauth2/token`, { method: "POST",
    headers: { Authorization: `Basic ${basic}`, "Content-Type": "application/x-www-form-urlencoded" },
    body: "grant_type=client_credentials&scope=product.compact" });
  if (!r.ok) throw new Error(`Kroger sign-in failed (${r.status})`);
  return (await r.json()).access_token;
}
async function pool(items, n, fn) {
  const out = []; let i = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => {
    while (i < items.length) { const k = i++; out[k] = await fn(items[k]); }
  }));
  return out;
}

exports.handler = async (event) => {
  const q = event.queryStringParameters || {};
  const text = String(q.q || "").slice(0, 80), zip = String(q.zip || "").trim(), ring = Math.max(0, parseInt(q.ring, 10) || 0);
  if (!/^\d{5}$/.test(zip)) return json(400, { error: "Enter a 5-digit zip code." });
  const toks = tokens(text);
  if (!toks.length) return json(400, { error: "Type a bottle, like Pappy, Weller 12 or Blanton's Gold." });
  if (!process.env.KROGER_CLIENT_ID) return json(500, { error: "Search isn't set up yet." });
  try {
    const [tok, data] = await Promise.all([token(), fetch(DATA_URL).then(r => r.json())]);
    const get = async (path, params) => {
      const r = await fetch(`${KROGER}${path}?${new URLSearchParams(params)}`, { headers: { Authorization: `Bearer ${tok}`, Accept: "application/json" } });
      if (!r.ok) throw new Error(`Kroger ${path} ${r.status}`);
      return r.json();
    };
    // 1. Which product codes? Bottles the tracker knows first; otherwise Kroger's catalog.
    const ids = {};
    for (const [pid, name] of Object.entries(data.product_ids || {})) if (fits(name, toks)) ids[pid] = name;
    let fromCatalog = false;
    if (!Object.keys(ids).length) {
      fromCatalog = true;
      const terms = [...new Set([text, toks.join(" "), toks.join(" ") + " bourbon", toks.join(" ") + " whiskey"])];
      // Kroger's name search is patchy: ask its national catalog and a few real stores near the zip
      const near = ((await get("/locations", { "filter.zipCode.near": zip, "filter.radiusInMiles": 50, "filter.limit": 10 }).catch(() => ({}))).data || [])
        .filter(l => LIQUOR_STATES.has((l.address || {}).state)).slice(0, 4).map(l => l.locationId);
      const jobs = [];
      for (const t of terms) for (const sid of [null, ...near]) jobs.push([t, sid]);
      const found = await pool(jobs, 10, ([t, sid]) => get("/products", { "filter.term": t, "filter.limit": 50, ...(sid ? { "filter.locationId": sid } : {}) })
        .then(d => d.data || []).catch(() => []));
      const wantsLiqueur = /cream|liqueur/i.test(text);
      for (const p of found.flat()) if (fits(p.description, toks) && SPIRIT.test(p.description) && (wantsLiqueur || !/cream|liqueur/i.test(p.description))) ids[p.productId] = p.description;
    }
    const idList = Object.keys(ids).slice(0, 100);
    const names = [...new Set(Object.values(ids))];
    if (!idList.length) return json(200, { done: true, ring, names, results: [], stores_checked: 0,
      message: `Kroger's online catalog doesn't list "${text}". Try a shorter name (just the brand). Raffle-only bottles, like Birthday Bourbon, often never show up online at all.` });

    // 2. Which stores for this ring?
    let lat = parseFloat(q.lat), lng = parseFloat(q.lng), label, stores;
    const shape = l => ({ l, d: null, st: (l.address || {}).state });
    if (ring <= 1) {
      const locs = ((await get("/locations", { "filter.zipCode.near": zip, "filter.radiusInMiles": ring ? 100 : 50, "filter.limit": 200 })).data || [])
        .filter(l => !/fuel|pharmacy/i.test(l.chain || "") && LIQUOR_STATES.has((l.address || {}).state));
      if (isNaN(lat) && locs.length) { const g = locs[0].geolocation || {}; lat = g.latitude; lng = g.longitude; }
      stores = locs.map(shape);
      if (!isNaN(lat)) for (const s of stores) { const g = s.l.geolocation || {}; s.d = miles(lat, lng, g.latitude, g.longitude); }
      if (ring === 1) stores = stores.filter(s => s.d == null || s.d > 50);
      stores = stores.slice(0, 80);
      label = ring ? "50–100 miles away" : `within 50 miles of ${zip}`;
    }
    const regions = isNaN(lat) ? REGIONS.slice() : REGIONS.map(r => [...r, miles(lat, lng, r[2], r[3])]).filter(r => r[4] > 75).sort((a, b) => a[4] - b[4]);
    const totalRings = 2 + regions.length;
    if (ring >= 2) {
      const reg = regions[ring - 2];
      if (!reg) return json(200, { done: true, ring, names, results: [], stores_checked: 0, total_rings: totalRings });
      label = `${reg[0]} (${Math.round(reg[4] || 0)} mi)`;
      const earlier = regions.slice(0, ring - 2);
      stores = ((await get("/locations", { "filter.zipCode.near": reg[1], "filter.radiusInMiles": 50, "filter.limit": 200 })).data || [])
        .filter(l => !/fuel|pharmacy/i.test(l.chain || "") && LIQUOR_STATES.has((l.address || {}).state)).map(shape)
        .filter(s => {
          const g = s.l.geolocation || {}; if (g.latitude == null) return true;
          s.d = isNaN(lat) ? null : miles(lat, lng, g.latitude, g.longitude);
          if (s.d != null && s.d <= 100) return false;   // already checked in rings 0-1
          const own = miles(reg[2], reg[3], g.latitude, g.longitude);
          return !earlier.some(e => miles(e[2], e[3], g.latitude, g.longitude) < own);   // belongs to an earlier region
        }).slice(0, 80);
    }

    // 3. Check those codes at those stores
    const chunks = [];
    for (const s of stores) for (let i = 0; i < idList.length; i += 50) chunks.push([s, idList.slice(i, i + 50)]);
    let errors = 0;
    const res = await pool(chunks, 10, async ([s, chunk]) => {
      try { return [s, (await get("/products", { "filter.productId": chunk.join(","), "filter.locationId": s.l.locationId, "filter.limit": 50 })).data || []]; }
      catch (e) { errors++; return [s, []]; }
    });
    const results = [];
    for (const [s, prods] of res) {
      const a = s.l.address || {}, chain = String(s.l.chain || "").toUpperCase();
      const site = SITES[chain] || SITES[chain.replace(/[^A-Z0-9 ]/g, "")] || "https://www.kroger.com";
      for (const p of prods) {
        const item = (p.items || [{}])[0] || {};
        const level = (item.inventory || {}).stockLevel || "NONE";
        if (level !== "HIGH" && level !== "LOW") continue;   // only bottles Kroger says are on the shelf
        results.push({ bottle: ids[p.productId] || p.description, level, in_stock: level === "HIGH" || level === "LOW",
          price: (item.price || {}).promo || (item.price || {}).regular || null,
          store: `${s.l.name || chain} (${a.addressLine1 || ""}, ${a.city || ""})`, chain: s.l.name ? s.l.name.split(" - ")[0] : chain,
          state: a.state || "", phone: s.l.phone || "", miles: s.d == null ? null : Math.round(s.d * 10) / 10,
          url: p.productPageURI ? site + String(p.productPageURI).split("?")[0] : site });
      }
    }
    results.sort((x, y) => (y.in_stock - x.in_stock) || ((x.miles ?? 1e9) - (y.miles ?? 1e9)));
    return json(200, { ring, label, total_rings: totalRings, lat, lng, names, from_catalog: fromCatalog,
      stores_checked: stores.length, results, partial: errors > 0, done: ring + 1 >= totalRings });
  } catch (e) {
    return json(502, { error: "Couldn't reach Kroger right now. Try again in a minute.", detail: String(e.message || e) });
  }
};
