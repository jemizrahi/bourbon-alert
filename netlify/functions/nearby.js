// One-time "what's near me" search for the Bourbon Drops app.
// GET /.netlify/functions/nearby?zip=99201&miles=40
// Checks every Kroger-family store within the radius for the bottles on the watch list.
// The Kroger keys come from Netlify environment variables (set by tracker.py), never from the page.
const KROGER = "https://api.kroger.com/v1";
const DATA_URL = "https://raw.githubusercontent.com/jemizrahi/bourbon-alert/main/data.json";
const SITES = { "FRED MEYER": "https://www.fredmeyer.com", "FRED": "https://www.fredmeyer.com", "QFC": "https://www.qfc.com",
  "KROGER": "https://www.kroger.com", "RALPHS": "https://www.ralphs.com", "SMITHS": "https://www.smithsfoodanddrug.com",
  "KING SOOPERS": "https://www.kingsoopers.com", "FRYS": "https://www.frysfood.com", "DILLONS": "https://www.dillons.com",
  "HARRIS TEETER": "https://www.harristeeter.com", "MARIANOS": "https://www.marianos.com", "PICK N SAVE": "https://www.picknsave.com",
  "CITY MARKET": "https://www.citymarket.com", "FOOD 4 LESS": "https://www.food4less.com", "FOODSCO": "https://www.foodsco.net",
  "BAKERS": "https://www.bakersplus.com", "GERBES": "https://www.gerbes.com", "JAYC": "https://www.jaycfoods.com",
  "METRO MARKET": "https://www.metromarket.net", "PAY LESS": "https://www.pay-less.com" };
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
  const zip = String(q.zip || "").trim();
  if (!/^\d{5}$/.test(zip)) return json(400, { error: "Enter a 5-digit zip code." });
  const miles = Math.min(Math.max(parseInt(q.miles, 10) || 40, 5), 100);
  if (!process.env.KROGER_CLIENT_ID) return json(500, { error: "Search isn't set up yet." });
  try {
    const [tok, data] = await Promise.all([token(), fetch(DATA_URL).then(r => r.json())]);
    const ids = data.product_ids || {};
    const idList = Object.keys(ids);
    if (!idList.length) return json(500, { error: "No bottle list yet. Try again after the next hourly check." });
    const get = async (path, params) => {
      const r = await fetch(`${KROGER}${path}?${new URLSearchParams(params)}`, { headers: { Authorization: `Bearer ${tok}`, Accept: "application/json" } });
      if (!r.ok) throw new Error(`Kroger ${path} ${r.status}`);
      return r.json();
    };
    const locs = (await get("/locations", { "filter.zipCode.near": zip, "filter.radiusInMiles": miles, "filter.limit": 200 })).data || [];
    const stores = locs.filter(l => !/fuel|pharmacy/i.test(l.chain || "")).slice(0, 30);   // Kroger lists them nearest first
    const chunks = [];
    for (const s of stores) for (let i = 0; i < idList.length; i += 50) chunks.push([s, idList.slice(i, i + 50)]);
    const errors = [];
    const res = await pool(chunks, 10, async ([s, chunk]) => {
      try {
        const d = await get("/products", { "filter.productId": chunk.join(","), "filter.locationId": s.locationId, "filter.limit": 50 });
        return [s, d.data || []];
      } catch (e) { errors.push(e.message); return [s, []]; }
    });
    const results = [];
    for (const [s, prods] of res) {
      const a = s.address || {}, chain = String(s.chain || "").toUpperCase();
      const site = SITES[chain] || SITES[chain.replace(/[^A-Z ]/g, "")] || "https://www.kroger.com";
      for (const p of prods) {
        const item = (p.items || [{}])[0] || {};
        const level = (item.inventory || {}).stockLevel;
        if (level !== "HIGH" && level !== "LOW") continue;
        const ful = item.fulfillment || {};
        results.push({
          bottle: ids[p.productId] || p.description, price: (item.price || {}).promo || (item.price || {}).regular || null,
          orderable: !!(ful.curbside || ful.delivery), level,
          store: `${s.name || chain} (${a.addressLine1 || ""}, ${a.city || ""})`, chain: s.name ? s.name.split(" - ")[0] : chain,
          city: a.city || "", state: a.state || "", phone: s.phone || "",
          url: p.productPageURI ? site + String(p.productPageURI).split("?")[0] : site,
          rank: stores.indexOf(s),
        });
      }
    }
    results.sort((x, y) => (y.orderable - x.orderable) || (x.rank - y.rank) || x.bottle.localeCompare(y.bottle));
    return json(200, { zip, miles, stores_checked: stores.length,
      store_names: stores.map(s => `${s.name} (${(s.address || {}).city || ""})`), results, partial: errors.length > 0 });
  } catch (e) {
    return json(502, { error: "Couldn't reach Kroger right now. Try again in a minute.", detail: String(e.message || e) });
  }
};
