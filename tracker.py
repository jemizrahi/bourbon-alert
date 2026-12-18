import re
#!/usr/bin/env python3
"""
Bourbon Drop Alert
Checks Fred Meyer and QFC stores (via Kroger's official API) in King, Pierce and
Snohomish (plus Thurston and Skagit) counties for allocated bourbons, and sends a phone push (ntfy) the
moment one shows as in stock. Safeway support is experimental and off by default.

Uses only the Python standard library, so it runs on GitHub Actions as-is.

Environment variables:
  KROGER_CLIENT_ID, KROGER_CLIENT_SECRET   from developer.kroger.com
  NTFY_TOPIC                               your private ntfy topic name
Flags:
  --dry-run      check and print, don't send pushes or save state
  --test-alert   send one test push to your phone and exit
  --list-stores  print the stores being watched and exit
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

KROGER_BASE = "https://api.kroger.com/v1"
IN_STOCK_LEVELS = {"HIGH", "LOW"}
BANNER_SITES = {"QFC": "https://www.qfc.com", "FRED": "https://www.fredmeyer.com"}
SWEEP_RUNS = 6             # search every store for new arrivals once per this many runs
RELOCATE_HOURS = 24 * 7    # refresh the store list once a week
REALERT_HOURS = 12         # if a bottle stays orderable, remind at most this often
NEW_LISTING_HOURS = 24     # a newly listed bottle stays on the web app's "in stock now" this long
MAX_ALERTS = 5             # at most this many alerts per run (one per bottle)
DAILY_CALL_LIMIT = 10000   # Kroger Products API allowance per day (counted from midnight UTC)
CALL_BUDGET = 9000         # leave headroom: skip name searches once a day's calls pass this
LOOKUP_CALL_CAP = 2500
LIQUOR_STATES = {"WA", "AK", "CA", "NV", "AZ"}   # Kroger stores in OR/ID/UT/MT can't sell spirits
CODE_STALE_DAYS = 60       # a product code not seen anywhere this long gets re-checked


def now():
    return time.time()


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- HTTP helpers
def http(method, url, headers=None, data=None, retries=3):
    for attempt in range(retries):
        req = urllib.request.Request(url, method=method, headers=headers or {}, data=data)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8") or "{}"
                return json.loads(body) if body.strip().startswith(("{", "[")) else body
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt * 3)
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(2 ** attempt * 3)
                continue
            raise


# ---------------------------------------------------------------- Kroger API
class Kroger:
    def __init__(self, client_id, client_secret):
        self.client_id, self.client_secret = client_id, client_secret
        self.token, self.token_exp, self.calls = None, 0, 0

    def _auth(self):
        if self.token and now() < self.token_exp - 60:
            return self.token
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        r = http("POST", f"{KROGER_BASE}/connect/oauth2/token",
                 headers={"Authorization": f"Basic {basic}",
                          "Content-Type": "application/x-www-form-urlencoded"},
                 data=b"grant_type=client_credentials&scope=product.compact")
        self.token, self.token_exp = r["access_token"], now() + int(r.get("expires_in", 1800))
        return self.token

    def get(self, path, params):
        self.calls += 1
        url = f"{KROGER_BASE}{path}?{urllib.parse.urlencode(params)}"
        return http("GET", url, headers={"Authorization": f"Bearer {self._auth()}",
                                         "Accept": "application/json"})

    def find_stores(self, cfg):
        chains = [c.upper() for c in cfg["chains"]]
        counties = [c.upper() for c in cfg["counties"]]
        stores = {}
        for z in cfg["search_zips"]:
            res = self.get("/locations", {"filter.zipCode.near": z,
                                          "filter.radiusInMiles": cfg["radius_miles"],
                                          "filter.limit": 200})
            for loc in res.get("data", []):
                chain = (loc.get("chain") or "").upper()
                addr = loc.get("address", {})
                county = (addr.get("county") or "").upper().replace(" COUNTY", "")
                if not any(chain.startswith(c) for c in chains):
                    continue
                if addr.get("state") != "WA":
                    continue
                if county and county not in counties:
                    continue
                geo = loc.get("geolocation") or {}
                stores[loc["locationId"]] = {
                    "id": loc["locationId"],
                    "phone": loc.get("phone", ""),
                    "lat": geo.get("latitude"), "lng": geo.get("longitude"),
                    "chain": "QFC" if chain.startswith("QFC") else "FRED",
                    "name": loc.get("name", chain.title()),
                    "address": f'{addr.get("addressLine1", "")}, {addr.get("city", "")}',
                    "county": county.title() or "?",
                }
        return stores

    def discover_products(self, bottles, sample_store_ids, terms=None):
        """Search bottle names to learn the store product IDs (UPCs). Results are matched against
        every bottle, but only the given terms are searched (default: all of them)."""
        from concurrent.futures import ThreadPoolExecutor
        products = {}
        terms = sorted(set(terms) if terms is not None else {b["search"] for b in bottles})
        if not terms or not sample_store_ids:
            return products
        jobs = [(sid, term) for sid in sample_store_ids for term in terms]

        def search(job):
            sid, term = job
            try:
                params = {"filter.term": term, "filter.limit": 50}
                if sid:   # sid None = Kroger's whole national catalog
                    params["filter.locationId"] = sid
                return job, self.get("/products", params).get("data", [])
            except urllib.error.HTTPError as e:
                log(f"  search '{term}' failed: {e.code}")
                return job, []

        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(search, jobs))
        seen_terms = set()
        for (sid, term), data in results:
            if term not in seen_terms:   # log what the store's catalog returns, once per term
                seen_terms.add(term)
                sample = "; ".join(p.get("description", "")[:60] for p in data[:4])
                log(f"  '{term}': {len(data)} results. e.g. {sample or '(none)'}")
            for p in data:
                bottle = match_bottle(p.get("description", ""), bottles)
                if bottle:
                    products[p["productId"]] = {"bottle": bottle["name"],
                                                "description": p.get("description", ""),
                                                "uri": p.get("productPageURI", "")}
        for pid, p in products.items():
            log(f"  matched {p['bottle']}: {p['description']}")
        return products

    def check_store(self, store_id, product_ids):
        """Return {productId: (stockLevel, price, description, uri)} for one store."""
        out = {}
        ids = list(product_ids)
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            res = self.get("/products", {"filter.productId": ",".join(chunk),
                                         "filter.locationId": store_id,
                                         "filter.limit": 50})
            for p in res.get("data", []):
                item = (p.get("items") or [{}])[0]
                level = (item.get("inventory") or {}).get("stockLevel")
                price = (item.get("price") or {}).get("promo") or (item.get("price") or {}).get("regular")
                ful = item.get("fulfillment") or {}
                orderable = bool(ful.get("curbside") or ful.get("delivery")) if ful else None   # None = Kroger sent no pickup/delivery info
                out[p["productId"]] = (level, price, p.get("description", ""), p.get("productPageURI", ""), orderable)
        return out


def one_time_lookup(kr, stores, cfg, state, term):
    """One-time search for any bottle at every watched store, nearest first. Changes nothing.
    Kroger's name search misses a lot, so: find the bottle's product codes first (a code typed in,
    codes the tracker already knows, Kroger's national catalog), then check those codes everywhere."""
    words = [w for w in term.lower().replace("-", " ").split() if w not in ("year", "yr", "old", "years")]
    fits = lambda d: all(w in d.lower().replace("-", " ") for w in words)
    ids = {}
    digits = re.sub(r"\D", "", term)
    if len(digits) >= 11 and len(digits) == len(term.replace(" ", "")):   # a UPC or Kroger code typed in
        ids[(digits[:-1] if len(digits) == 12 else digits).zfill(13)] = "typed-in code"
    else:
        for pid, name in cfg["kroger"].get("known_codes", {}).items():
            if fits(name): ids[pid] = name
        for pid, pr in state.get("products", {}).items():
            if fits(pr.get("description", "") or pr.get("bottle", "")): ids[pid] = pr.get("description") or pr["bottle"]
        sample = [None] + list(state.get("lookup_stores") or [])[:6] + list(stores)[:6]
        for t in {term, term + " bourbon"}:
            for sid in sample:
                params = {"filter.term": t, "filter.limit": 50}
                if sid: params["filter.locationId"] = sid
                try:
                    for pr in kr.get("/products", params).get("data", []):
                        if fits(pr.get("description", "")) and any(w in pr["description"].lower() for w in SPIRIT_WORDS):
                            ids[pr["productId"]] = pr["description"]
                except Exception:
                    pass
    log(f"LOOKUP '{term}': {len(ids)} product code(s)")
    for pid, desc in ids.items():
        log(f"  product {pid}: {desc}")
    if not ids:
        log("  Couldn't find a Kroger product code for that. Try a shorter name, or the UPC from a price tag.")
        return
    def check(storemap):
        from concurrent.futures import ThreadPoolExecutor
        def one(item):
            sid, st = item
            try:
                return st, kr.check_store(sid, list(ids)[:50])
            except Exception as e:
                log(f"  {st['name']}: check failed ({e})"); return st, {}
        out = []
        with ThreadPoolExecutor(8) as pool:
            for st, res in pool.map(one, storemap.items()):
                for pid, (level, price, desc, uri, orderable) in res.items():
                    out.append((miles_from_home(st, cfg) or 9999, st, desc or ids[pid], level, price))
        return out

    def show(rows):
        for mi, st, desc, level, price in sorted(rows, key=lambda r: r[0]):
            lv = {"HIGH": "in stock", "LOW": "low stock", "TEMPORARILY_OUT_OF_STOCK": "out of stock"}.get(level, "listed, no stock info")
            log(f"  {mi:6.1f} mi | {st['name']} ({st['address']}, {st.get('state','WA')}) {st.get('phone','')} | {desc} | {lv} | ${price}")

    in_stock = lambda rows: [r for r in rows if r[3] in ("HIGH", "LOW")]
    rows = check(stores)
    log(f"Ring 0, your {len(stores)} watched stores: listed at {len(rows)}, in stock at {len(in_stock(rows))}")
    show(rows)
    seen = set(stores)
    # Widen ring by ring through Kroger stores that sell liquor, until one has it in stock.
    for label, zips in cfg["kroger"].get("hunt_rings", []):
        if in_stock(rows):
            break
        if kr.calls > min(LOOKUP_CALL_CAP, DAILY_CALL_LIMIT - 1000 - calls_today(load_json(STATE_PATH, {}))):
            log(f"Stopping: used {kr.calls} Kroger calls on this search."); break
        ring = {}
        for z in zips:
            try:
                res = kr.get("/locations", {"filter.zipCode.near": z, "filter.radiusInMiles": 50, "filter.limit": 200})
            except Exception as e:
                log(f"  stores near {z} failed ({e})"); continue
            for loc in res.get("data", []):
                addr, geo = loc.get("address", {}), loc.get("geolocation") or {}
                if loc["locationId"] in seen or addr.get("state") not in LIQUOR_STATES or "FUEL" in (loc.get("chain") or "").upper():
                    continue
                seen.add(loc["locationId"])
                ring[loc["locationId"]] = {"id": loc["locationId"], "name": loc.get("name", loc.get("chain", "")),
                                           "address": f'{addr.get("addressLine1", "")}, {addr.get("city", "")}',
                                           "state": addr.get("state"), "phone": loc.get("phone", ""),
                                           "lat": geo.get("latitude"), "lng": geo.get("longitude")}
        new_rows = check(ring)
        rows += new_rows
        log(f"Ring '{label}': {len(ring)} more stores, listed at {len(new_rows)}, in stock at {len(in_stock(new_rows))}")
        show(new_rows)
    best = sorted(in_stock(rows), key=lambda r: r[0])
    log(f"RESULT: {'nearest in stock: ' + best[0][1]['name'] + ', ' + best[0][1]['address'] + f' ({best[0][0]:.0f} mi)' if best else 'not in stock at any store searched'} | {kr.calls} Kroger calls")
    st_ = load_json(STATE_PATH, {}); add_calls(st_, kr.calls); save_json(STATE_PATH, st_)
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        top = best[:5] or sorted(rows, key=lambda r: r[0])[:5]
        lines = [f"{r[0]:.0f} mi: {r[1]['name']}, {r[1]['address']} ({ {'HIGH':'in stock','LOW':'low stock'}.get(r[3], 'listed, stock unknown') }, ${r[4]}) {r[1].get('phone','')}" for r in top]
        body = "\n".join(lines) if top else f"Not listed at any of the {len(seen)} Kroger stores searched (WA, AK, NV, AZ, CA)."
        try:
            push(topic, f"Search: {term}", body)
        except Exception as e:
            log(f"  push failed: {e}")

SPIRIT_WORDS = ("bourbon", "whiskey", "whisky", "rye")   # so "Stagg Chili" never counts


def miles_from_home(store, cfg):
    """Straight-line miles from the home ZIP in config to a store (None if unknown)."""
    import math
    home = cfg.get("home") or {}
    if store.get("lat") is None or home.get("lat") is None:
        return None
    la1, lo1, la2, lo2 = map(math.radians, (home["lat"], home["lng"], store["lat"], store["lng"]))
    a = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return round(3958.8 * 2 * math.asin(math.sqrt(a)), 1)


def match_bottle(description, bottles):
    norm = lambda s: s.lower().replace(".", "").replace("-", " ")   # "C.Y.P.B." -> "cypb", "Bottled-in-Bond" -> "bottled in bond"
    d = norm(description)
    if not any(w in d for w in SPIRIT_WORDS):
        return None
    for b in bottles:
        if all(norm(m) in d for m in b["match"]) and not any(norm(x) in d for x in b.get("exclude", [])):
            return b
    return None


# ---------------------------------------------------------------- Safeway / Albertsons / Haggen (experimental)
ALBERTSONS_SITES = {"safeway": "https://www.safeway.com", "albertsons": "https://www.albertsons.com",
                    "haggen": "https://www.haggen.com"}


def check_albertsons_family(cfg, bottles, state):
    """Best-effort. These sites' search isn't a public API; it may block or change at any time.
    Checks a rotating slice of stores each run (stores_per_run) so a run stays short."""
    results = []
    terms = cfg.get("terms") or sorted({b["search"] for b in bottles})
    stores = [s for s in cfg["stores"] if s.get("id")]
    if not stores:
        return results
    per_run = max(1, int(cfg.get("stores_per_run", 12)))
    start = state.get("ab_offset", 0) % len(stores)
    batch = (stores + stores)[start:start + min(per_run, len(stores))]
    state["ab_offset"] = (start + len(batch)) % len(stores)
    state["ab_checked"] = [s["id"] for s in batch]
    log(f"  {len(batch)} of {len(stores)} stores this run, {len(terms)} searches each")
    failures = 0
    for store in batch:
        site = ALBERTSONS_SITES.get(store["banner"].lower(), ALBERTSONS_SITES["safeway"])
        label = store.get("label") or f'{store["banner"].title()} #{store["id"]}'
        for term in terms:
            params = {"request-id": str(int(now() * 1000)), "url": site, "pageurl": site,
                      "pagename": "search", "rows": 60, "start": 0, "search-type": "keyword",
                      "storeid": store["id"], "q": term, "channel": "instore",
                      "banner": store["banner"].lower()}
            url = f"{site}/abs/pub/xapi/pgmsearch/v1/search/products?" + urllib.parse.urlencode(params)
            try:
                res = http("GET", url, headers={"Ocp-Apim-Subscription-Key": cfg["subscription_key"],
                                                "User-Agent": "Mozilla/5.0", "Accept": "application/json"},
                           retries=1)
            except Exception as e:
                log(f"  {label} '{term}': blocked or failed ({e})")
                failures += 1
                if failures >= 3:
                    log("  Safeway/Albertsons/Haggen look blocked; stopping for this run.")
                    return results
                break
            docs = (((res or {}).get("primaryProducts") or {}).get("response") or {}).get("docs", [])
            for d in docs:
                bottle = match_bottle(d.get("name", ""), bottles)
                if bottle and str(d.get("inventoryAvailable", "0")) == "1":
                    results.append({"key": f'AB:{d.get("pid")}@{store["id"]}', "bottle": bottle["name"],
                                    "description": d.get("name", ""), "price": d.get("price"),
                                    "store": label, "chain": store["banner"].title(),
                                    "url": f'{site}/shop/product-details.{d.get("pid")}.html'})
            time.sleep(1)
    return results


# ---------------------------------------------------------------- alerts
def push(topic, title, message, url=None, dry=False, rare=False, golden=False):
    tag = "GOLDEN GOOSE! " if golden else "OMG! " if rare else ""
    if dry or not topic:
        log(f"  [push] {tag}{title} | {message} | {url or ''}")
        return
    # Golden Goose (the hardest to find) and OMG (rare) bottles go out at urgent priority, so they stand out
    headers = {"Title": tag + title.encode("ascii", "ignore").decode(),
               "Tags": "trophy,rotating_light,tumbler_glass" if golden else "rotating_light,tumbler_glass" if rare else "tumbler_glass",
               "Priority": "urgent" if (rare or golden) else "high"}
    if url:
        headers["Click"] = url
    http("POST", f"https://ntfy.sh/{topic}", headers=headers, data=message.encode("utf-8"))


def send_texts(text, dry=False):
    """Text every number in ALERT_PHONES (comma-separated, e.g. +12065551234,+12065559876).
    Uses Textbelt if TEXTBELT_KEY is set, otherwise Twilio if its three secrets are set."""
    phones = [p.strip() for p in os.environ.get("ALERT_PHONES", "").split(",") if p.strip()]
    if not phones:
        return
    tb = os.environ.get("TEXTBELT_KEY", "").strip()
    sid, tok, frm = (os.environ.get(k, "").strip() for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM"))
    for phone in phones:
        if dry:
            log(f"  [text to {phone[-4:]}] {text}")
            continue
        try:
            if tb:
                r = http("POST", "https://textbelt.com/text",
                         data=urllib.parse.urlencode({"phone": phone, "message": text, "key": tb}).encode())
                if not r.get("success"):
                    log(f"  text to ...{phone[-4:]} failed: {r.get('error')}")
            elif sid and tok and frm:
                basic = base64.b64encode(f"{sid}:{tok}".encode()).decode()
                http("POST", f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                     headers={"Authorization": f"Basic {basic}",
                              "Content-Type": "application/x-www-form-urlencoded"},
                     data=urllib.parse.urlencode({"To": phone, "From": frm, "Body": text}).encode(),
                     retries=1)
            else:
                log("  ALERT_PHONES is set but no texting service is configured (see README).")
                return
        except Exception as e:
            log(f"  text to ...{phone[-4:]} failed: {e}")


# ---------------------------------------------------------------- web app
def make_icon(path, size):
    """Draw the home-screen icon (a whiskey glass) as a PNG using only the standard library."""
    import struct, zlib
    bg, disc, glass, amber = (26, 18, 11), (37, 26, 16), (246, 234, 216), (232, 163, 61)
    k = 512 / size

    def in_trap(x, y, top, bot, tl, tr, bl, br):
        if y < top or y > bot:
            return False
        t = (y - top) / (bot - top)
        return tl + (bl - tl) * t <= x <= tr + (br - tr) * t

    rows = []
    for py in range(size):
        row = bytearray([0])
        for px in range(size):
            x, y = (px + .5) * k, (py + .5) * k
            c = bg
            if (x - 256) ** 2 + (y - 256) ** 2 <= 196 ** 2:
                c = disc
            if in_trap(x, y, 142, 404, 142, 370, 176, 336):        # glass outline
                c = glass
                if in_trap(x, y, 158, 388, 160, 352, 190, 322):    # inside of glass
                    c = amber if y >= 262 else disc
            row += bytes(c)
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", raw) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def pacific_today():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()


def tally_trivia(state, cfg):
    """Add up daily trivia answers (and shot-paid marks) posted to the ntfy trivia channel."""
    topic = (cfg.get("trivia") or {}).get("topic")
    if not topic:
        return
    tv = state.setdefault("trivia", {"players": {}, "counted": {}, "since": 0})
    if "months" not in tv:
        # monthly scores started in December 2026, when every answer so far was given
        tv["months"] = {"2026-12": {k: {"name": p["name"], "t": p["tramways"], "played": p["played"]}
                                    for k, p in tv.get("players", {}).items()}}
    tv.setdefault("paid", {})
    since = max(int(tv.get("since", 0)), int(now()) - 12 * 3600)   # ntfy keeps messages ~12 hours
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{topic}/json?poll=1&since={since}")
        with urllib.request.urlopen(req, timeout=30) as r:
            lines = r.read().decode("utf-8").splitlines()
    except Exception as e:
        log(f"  trivia tally failed: {e}")
        return
    added = 0
    for line in lines:
        try:
            ev = json.loads(line)
            if ev.get("event") != "message":
                continue
            msg = json.loads(ev.get("message", "{}"))
            tv["since"] = max(tv.get("since", 0), int(ev.get("time", 0)))
            if msg.get("type") in ("paid", "unpaid"):
                month = str(msg.get("month", ""))[:7]
                debtor = " ".join(str(msg.get("debtor", "")).split())[:24].lower()
                if len(month) == 7 and debtor:
                    tv["paid"][f"{month}|{debtor}"] = msg["type"] == "paid"
                continue
            if msg.get("type") == "bar":
                # "Our Bar": who has a bottle open at home (checked when bought, unchecked when finished)
                who = str(msg.get("who", "")).lower()
                bottle = str(msg.get("bottle", ""))[:80]
                if who in ("joe", "james") and bottle:
                    tv.setdefault("bar", {}).setdefault(who, {})[bottle] = bool(msg.get("has"))
                continue
            name = " ".join(str(msg.get("name", "")).split())[:24]
            day = str(msg.get("day", ""))[:10]
            if not name or len(day) != 10:
                continue
            key = f"{name.lower()}|{day}"
            if key in tv["counted"]:
                continue   # one answer per player per day
            correct = bool(msg.get("correct"))
            tv["counted"][key] = correct
            pl = tv["players"].setdefault(name.lower(), {"name": name, "tramways": 0, "played": 0})
            pl["name"] = name
            pl["played"] += 1
            pl["tramways"] += 1 if correct else 0
            mo = tv["months"].setdefault(day[:7], {}).setdefault(name.lower(), {"name": name, "t": 0, "played": 0})
            mo["name"] = name
            mo["played"] += 1
            mo["t"] += 1 if correct else 0
            added += 1
        except Exception:
            continue
    # keep only recent per-day keys (older days can no longer arrive)
    keep = (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()
    tv["counted"] = {k: v for k, v in tv["counted"].items() if k.split("|")[1] >= keep}
    if added:
        log(f"  trivia: counted {added} new answer(s)")


def trivia_debts(tv):
    """After each month ends, its Aerial Tramway leader is owed a shot by everyone else who played. Ties: no shots."""
    current = pacific_today()[:7]
    debts = []
    for month, scores in sorted((tv.get("months") or {}).items()):
        if month >= current or len(scores) < 2:
            continue
        top = max(p["t"] for p in scores.values())
        leaders = [k for k, p in scores.items() if p["t"] == top]
        if top == 0 or len(leaders) != 1:
            continue
        for k, p in scores.items():
            if k != leaders[0]:
                debts.append({"month": month, "winner": scores[leaders[0]]["name"], "debtor": p["name"],
                              "paid": bool((tv.get("paid") or {}).get(f"{month}|{k}"))})
    return debts


def build_site(state, cfg, bottles):
    """Copy web/ to site/, draw the icons, and write data.json for the phone web app."""
    import shutil
    src, out = os.path.join(HERE, "web"), os.path.join(HERE, "site")
    shutil.rmtree(out, ignore_errors=True)
    shutil.copytree(src, out)
    stores = state.get("stores", {}).values()
    data = {
        "title": cfg.get("web_app", {}).get("title", "Bourbon Drop Alert"),
        "last_run": state.get("last_run"),
        "in_stock": state.get("last_hits", []),
        "history": state.get("history", []),
        "bottles": [b["name"] for b in bottles],
        "counties": [c.title() for c in cfg.get("kroger", {}).get("counties", [])],
        "home": (cfg.get("home") or {}).get("label", ""),
        "maybes": state.get("maybes", []),
        "gone": sorted(state.get("gone", {}).values(), key=lambda g: g["gone_at"], reverse=True),
        "pulse": hunting_pulse(state, cfg),
        "rare": cfg.get("rare", []),
        "golden": cfg.get("golden", []),
        # every product code being watched, for the one-time "Nearby" search in the app
        "product_ids": {**{pid: p.get("bottle", "") for pid, p in state.get("products", {}).items() if p.get("bottle")},
                        **cfg.get("kroger", {}).get("known_codes", {})},
        "trivia": {"topic": (cfg.get("trivia") or {}).get("topic", ""),
                   "start": (cfg.get("trivia") or {}).get("start", "2026-12-03"),
                   "players": sorted((state.get("trivia") or {}).get("players", {}).values(),
                                     key=lambda p: (-p["tramways"], p["name"].lower())),
                   "counted": sorted((state.get("trivia") or {}).get("counted", {}).keys()),
                   "months": (state.get("trivia") or {}).get("months", {}),
                   "debts": trivia_debts(state.get("trivia") or {}),
                   "bar": {w: sorted(b for b, has in bs.items() if has)
                           for w, bs in ((state.get("trivia") or {}).get("bar") or {}).items()}},
        "stores": {"fred_meyer": sum(s["chain"] == "FRED" for s in stores),
                   "qfc": sum(s["chain"] == "QFC" for s in stores),
                   "albertsons_family": len([s for s in cfg.get("albertsons_family", {}).get("stores", []) if s.get("id")])
                   if cfg.get("albertsons_family", {}).get("enabled") else 0},
    }
    save_json(os.path.join(out, "data.json"), data)
    save_json(os.path.join(HERE, "data.json"), data)   # the app reads this copy from GitHub, so data updates need no Netlify deploy


# ---------------------------------------------------------------- state
def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)


# ---------------------------------------------------------------- hunting weather
def hunting_pulse(state, cfg):
    """How good were the last 24 hours for drops, compared with every earlier day we have?
    Score = new listings, weighted: everyday bottle 1, OMG 3, Golden Goose 6."""
    golden, rare = set(cfg.get("golden", [])), set(cfg.get("rare", []))
    weight = lambda b: 6 if b in golden else 3 if b in rare else 1
    nowt = datetime.now(timezone.utc)
    pac = lambda t: (t - timedelta(hours=8)).date()
    hist = [(datetime.fromisoformat(h["first_seen"]), h["bottle"]) for h in state.get("history", []) if h.get("first_seen")]
    if not hist:
        return None
    recent = [b for t, b in hist if nowt - t < timedelta(hours=24)]
    score = sum(weight(b) for b in recent)
    start, today = min(pac(t) for t, _ in hist), pac(nowt)
    per_day = {}
    for t, b in hist:
        per_day[pac(t)] = per_day.get(pac(t), 0) + weight(b)
    past = [per_day.get(start + timedelta(days=i), 0) for i in range((today - start).days)]   # zero days count too
    beat = sum(1 for x in past if score > x)
    srt = sorted(past)
    median = srt[len(srt) // 2] if srt else 0
    p75 = srt[min(len(srt) - 1, (3 * len(srt)) // 4)] if srt else 0
    if score > 0 and score >= max(p75, 1):
        label, emoji = "Good", "🔥"
    elif score > 0 and score >= median:
        label, emoji = "Medium", "🌤️"
    else:
        label, emoji = "Slow", "🧊"
    gone_24 = sum(1 for g in state.get("gone", {}).values()
                  if nowt - datetime.fromisoformat(g["gone_at"]) < timedelta(hours=24))
    return {"label": label, "emoji": emoji, "score": score, "new": len(recent),
            "rare": sum(1 for b in recent if b in rare), "golden": sum(1 for b in recent if b in golden),
            "gone": gone_24, "days": len(past), "beat": beat}


# ---------------------------------------------------------------- search schedule
# Bottles with a working product code are checked at every store, every run, for about one API
# call per store. Name searches only exist to LEARN codes, so they are scheduled by need:
#   - working code (and not a yearly release): one local name search a day, plus a weekly
#     out-of-state search to catch label/code changes
#   - in its release season: every run
#   - Golden Goose / OMG out of season: every other run
#   - everything else out of season: every third run
def bottle_plan(b, cfg, local, code_ok):
    tier = ("golden" if b["name"] in cfg.get("golden", []) else
            "rare" if b["name"] in cfg.get("rare", []) else "regular")
    in_season = local.month in b.get("season", [])
    stable = code_ok and not b.get("yearly")
    import zlib
    weekday_slot = zlib.crc32(b["name"].encode()) % 7
    if stable:
        local_due = local.hour == 12                    # the hourly code check covers every store; this
                                                        # once-a-day search catches an odd local variant code
        lookup_due = local.weekday() == weekday_slot    # weekly re-learn, in case the code changes
        why = "has code"
    elif in_season:
        local_due, lookup_due, why = True, True, "in season"
    elif tier in ("golden", "rare"):
        local_due, lookup_due, why = local.hour % 2 == 1, True, "rare, every other run"
    else:
        local_due, lookup_due, why = local.hour % 3 == 2, True, "every third run"
    return {"tier": tier, "local": local_due, "lookup": lookup_due, "why": why}


def calls_today(state):
    day = datetime.now(timezone.utc).date().isoformat()
    c = state.get("api_calls") or {}
    return c.get("n", 0) if c.get("date") == day else 0


def add_calls(state, n):
    day = datetime.now(timezone.utc).date().isoformat()
    c = state.get("api_calls") or {}
    state["api_calls"] = {"date": day, "n": (c.get("n", 0) if c.get("date") == day else 0) + n}


# ---------------------------------------------------------------- main
def main():
    args = set(sys.argv[1:])
    dry = "--dry-run" in args
    cfg = load_json(CONFIG_PATH, None)
    state = load_json(STATE_PATH, {})
    topic = os.environ.get("NTFY_TOPIC", "").strip()

    if "--test-alert" in args:
        if topic:
            try:
                push(topic, "Bourbon Drop Alert is working",
                     "Test notification. You'll get one like this when a bottle shows up in stock.")
            except Exception as e:
                log(f"  push failed: {e}")
        send_texts("Bourbon Drop Alert test: you're signed up for in-stock texts.")
        log("Test alerts sent (push if NTFY_TOPIC is set, texts if ALERT_PHONES is set).")
        return

    cid, secret = os.environ.get("KROGER_CLIENT_ID"), os.environ.get("KROGER_CLIENT_SECRET")
    if not (cid and secret):
        sys.exit("Missing KROGER_CLIENT_ID / KROGER_CLIENT_SECRET.")
    kr = Kroger(cid, secret)
    bottles = cfg["bottles"]

    # 1. Stores (refreshed weekly)
    area = json.dumps(cfg["kroger"], sort_keys=True) + "|v2"   # re-find stores right away if the area changes
    if ("--list-stores" in args or now() - state.get("stores_at", 0) > RELOCATE_HOURS * 3600
            or not state.get("stores") or state.get("stores_area") != area):
        state["stores_area"] = area
        log("Finding Fred Meyer / QFC stores...")
        state["stores"] = kr.find_stores(cfg["kroger"])
        state["stores_at"] = now()
    stores = state["stores"]
    log(f"Watching {len(stores)} stores.")
    term = os.environ.get("LOOKUP_TERM", "").strip()
    if "--lookup" in args:
        return one_time_lookup(kr, stores, cfg, state, term) if term else log("No search term given.")
    if "--list-stores" in args:
        for s in sorted(stores.values(), key=lambda s: (s["county"], s["address"])):
            print(f'  {s["county"]:10} {s["chain"]:5} {s["name"]:30} {s["address"]}')
        if not dry:
            save_json(STATE_PATH, state)
        return

    # 2. Product IDs: learn codes by name, on a schedule (see bottle_plan)
    try:
        from zoneinfo import ZoneInfo
        local = datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:
        local = datetime.now(timezone.utc) - timedelta(hours=8)
    known = cfg["kroger"].get("known_codes", {})
    stale = set(state.get("stale_codes", []))
    codes_by_bottle = {}
    for pid, name in known.items():
        codes_by_bottle.setdefault(name, set()).add(pid)
    for pid, p in state.get("products", {}).items():
        codes_by_bottle.setdefault(p.get("bottle"), set()).add(pid)
    plans = {b["name"]: bottle_plan(b, cfg, local, bool(codes_by_bottle.get(b["name"], set()) - stale))
             for b in bottles}
    used = calls_today(state)
    # Allocated bottles only appear in a store's online catalog once that store gets them, so
    # each run searches a rotating slice of stores; every store is swept every SWEEP_RUNS runs.
    ids = sorted(stores)
    per_run = -(-len(ids) // SWEEP_RUNS) if ids else 0
    pos = state.get("sweep_pos", 0) % max(len(ids), 1)
    sweep = (ids + ids)[pos:pos + per_run]
    state["sweep_pos"] = pos + per_run
    local_terms = sorted({b["search"] for b in bottles if plans[b["name"]]["local"]})
    if used + len(local_terms) * len(sweep) > CALL_BUDGET:
        log(f"Skipping name searches this run: {used} Kroger calls used today (budget {CALL_BUDGET}).")
        local_terms = []
    # stores beyond common_alert_miles only matter for the rare stuff (nobody drives to
    # Burlington for a Blanton's), so they only get the Golden Goose / OMG searches
    far_miles = cfg.get("common_alert_miles", 50)
    far = {sid for sid in sweep if (miles_from_home(stores[sid], cfg) or 0) > far_miles}
    rare_terms = sorted({b["search"] for b in bottles if plans[b["name"]]["local"]
                         and plans[b["name"]]["tier"] in ("golden", "rare")})
    log(f"Name-searching {len(local_terms)} of {len({b['search'] for b in bottles})} terms "
        f"at {len(sweep)} stores (calls used today so far: {used}).")
    found = kr.discover_products(bottles, [sid for sid in sweep if sid not in far], local_terms)
    if far and local_terms:
        found.update(kr.discover_products(bottles, sorted(far), [t for t in rare_terms if t in local_terms]))
    # Product IDs (UPCs) are the same at every store, so once a bottle is learned from a Kroger
    # store anywhere in the country, it gets checked at every local store, every run.
    # (Kroger's store-less national search leaves out alcohol, so we use real stores elsewhere.)
    # once a day, with the first check of the morning (stores update listings overnight)
    seen = state.setdefault("code_seen", {})
    if local.hour >= 5 and state.get("codes_date") != local.date().isoformat():
        state["codes_date"] = local.date().isoformat()
        if not state.get("lookup_stores") or now() - state.get("lookup_at", 0) > RELOCATE_HOURS * 3600:
            lookup = []
            for z in cfg["kroger"].get("lookup_zips", []):
                try:
                    res = kr.get("/locations", {"filter.zipCode.near": z, "filter.limit": 2})
                    lookup += [loc["locationId"] for loc in res.get("data", [])]
                except urllib.error.HTTPError as e:
                    log(f"  store lookup near {z} failed: {e.code}")
            state["lookup_stores"], state["lookup_at"] = lookup, now()
        lookup_terms = sorted({b["search"] for b in bottles if plans[b["name"]]["lookup"]})
        if used + kr.calls + len(lookup_terms) * len(state["lookup_stores"]) > CALL_BUDGET:
            log("Skipping today's code learning: near the daily Kroger limit.")
        else:
            log(f"Learning product codes for {len(lookup_terms)} terms at "
                f"{len(state['lookup_stores'])} Kroger stores in other states...")
            found.update(kr.discover_products(bottles, state["lookup_stores"], lookup_terms))
        state["codes_at"] = now()
        for pid in found:               # just learned by name = alive
            seen[pid] = now()
        # code health check: any code not seen at any store for CODE_STALE_DAYS gets looked up
        # directly at the out-of-state stores. Still nowhere = probably retired or replaced, so
        # that bottle goes back on the name-search schedule until a new code turns up.
        all_codes = set(known) | set(state.get("products", {})) | set(found)
        due = sorted(pid for pid in all_codes
                     if now() - seen.get(pid, 0) > CODE_STALE_DAYS * 86400
                     and now() - state.get("code_checked", {}).get(pid, 0) > CODE_STALE_DAYS * 86400)
        if due and used + kr.calls + len(state["lookup_stores"]) * (-(-len(due) // 50)) < CALL_BUDGET:
            log(f"Checking {len(due)} product code(s) not seen in {CODE_STALE_DAYS} days...")
            alive = set()
            for sid in state["lookup_stores"]:
                try:
                    alive |= set(kr.check_store(sid, due))
                except urllib.error.HTTPError as e:
                    log(f"  code check at {sid} failed: {e.code}")
            checked = state.setdefault("code_checked", {})
            for pid in due:
                checked[pid] = now()
                if pid in alive:
                    seen[pid] = now()
            newly_stale = [pid for pid in due if pid not in alive]
            stale = (stale - alive) | set(newly_stale)
            state["stale_codes"] = sorted(stale)
            label = lambda p: (known.get(p) or state.get("products", {}).get(p, {}).get("bottle")
                               or found.get(p, {}).get("bottle") or p)
            names = lambda pids: ", ".join(sorted({label(p) for p in pids}))
            log(f"  {len(due) - len(newly_stale)} confirmed. Not found anywhere: {len(newly_stale)}"
                + (f" ({names(newly_stale)}); name searches stay on for these" if newly_stale else ""))
    for pid in found:
        seen[pid] = now()
        if pid in stale:
            stale.discard(pid)
            state["stale_codes"] = sorted(stale)
    sched = {}
    for n, pl in plans.items():
        sched.setdefault(pl["why"], []).append(n)
    log("Search schedule: " + "; ".join(f"{k}: {len(v)}" for k, v in sorted(sched.items())))
    new = [pid for pid in found if pid not in state.get("products", {})]
    if new:
        log(f"  {len(new)} new listing(s) added to the hourly check.")
    state.setdefault("products", {}).update(found)
    # re-check saved listings against the current bottle list (drops old mismatches)
    products = {pid: p for pid, p in state.get("products", {}).items()
                if match_bottle(p.get("description", ""), bottles)}
    for pid, p in products.items():
        p["bottle"] = match_bottle(p["description"], bottles)["name"]
    state["products"] = products
    # product codes you looked up yourself (config "known_codes") are always checked too
    for pid, name in known.items():
        products.setdefault(pid, {"bottle": name, "description": name, "uri": ""})["bottle"] = name
    names = ", ".join(sorted({p["bottle"] for p in products.values()}))
    log(f"Tracking {len(products)} product listings: {names or 'none yet'}")

    # 3. Check every store
    hits = []
    not_orderable = no_ful_info = newly_listed = 0
    level_counts = {}
    if products:
        from concurrent.futures import ThreadPoolExecutor

        def check(s):
            try:
                return s, kr.check_store(s["id"], products.keys())
            except urllib.error.HTTPError as e:
                log(f"  {s['name']}: error {e.code}")
                return s, {}

        with ThreadPoolExecutor(8) as pool:
            checked = list(pool.map(check, stores.values()))
        cs = state.setdefault("code_seen", {})
        for _, res in checked:          # a code Kroger returns at any store is alive
            for pid in res:
                cs[pid] = now()
        stamp_now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        prev_listed = state.get("listed")          # None on the very first run = set the baseline quietly
        # memory of every listing seen in the last 3 days, so a listing that blinks out for a run or two
        # (a Kroger hiccup) isn't treated as brand new when it comes back
        BASE = "2000-01-01T00:00:00+00:00"
        mem = state.get("listing_mem")
        if mem is None:
            # first run with memory: today's mass re-listing (Dec 9) was a hiccup, so treat what's listed now as baseline
            mem = {k: [BASE, stamp_now] for k in (prev_listed or {})}
            if prev_listed is not None:
                import collections
                mass = [s for s, n in collections.Counter(prev_listed.values()).items() if n > 50]
                state["history"] = [h for h in state.get("history", []) if h.get("first_seen") not in mass]
                prev_listed = {k: BASE for k in prev_listed}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat(timespec="seconds")
        # a product code checked for the first time (a bottle just added to the list) only sets a
        # baseline: whatever it finds already on shelves is not "new", so adding bottles never
        # causes a burst of alerts
        observed = state.setdefault("observed", {})
        first_time = set(products) - set(state.get("checked_codes", []))
        if first_time and state.get("checked_codes") is not None:
            log(f"  {len(first_time)} product code(s) checked for the first time: their listings set a quiet baseline.")
        state["checked_codes"] = sorted(set(state.get("checked_codes") or []) | set(products))
        listed = {}
        maybes = []
        now_levels = {}
        info = {}          # display details of every listing showing right now
        for s, res in checked:
            for pid, (level, price, desc, uri, orderable) in res.items():
                level_counts[level or "NONE"] = level_counts.get(level or "NONE", 0) + 1
                if orderable is None:
                    no_ful_info += 1
                now_levels[f"{pid}@{s['id']}"] = level or "NONE"
                if level not in IN_STOCK_LEVELS:
                    continue
                key = f"{pid}@{s['id']}"
                if pid in first_time and key not in (prev_listed or {}):
                    (prev_listed if prev_listed is not None else {})[key] = BASE   # baseline, not new
                # baseline listings get an old date so they never count as "new"
                remembered = key in mem and mem[key][1] >= cutoff
                first = (prev_listed or {}).get(key) or (mem[key][0] if remembered else (stamp_now if prev_listed is not None else BASE))
                listed[key] = first
                mem[key] = [first, stamp_now]
                # when this listing was first seen: [time, before]. before=True means it was already
                # listed the first time we looked (so "listed before <time>")
                if key not in observed:
                    observed[key] = [first, False] if first != BASE else [stamp_now, True]
                seen_at, seen_before = observed[key]
                info[key] = {"bottle": products[pid]["bottle"], "price": price, "phone": s.get("phone", ""),
                             "miles": miles_from_home(s, cfg), "store": f'{s["name"]} ({s["address"]})',
                             "chain": "QFC" if s["chain"] == "QFC" else "Fred Meyer",
                             "url": BANNER_SITES[s["chain"]] + uri.split("?")[0] if uri else BANNER_SITES[s["chain"]]}
                is_new = prev_listed is not None and key not in prev_listed and not remembered
                recent = prev_listed is not None and (
                    datetime.now(timezone.utc) - datetime.fromisoformat(first)).total_seconds() < NEW_LISTING_HOURS * 3600
                if not orderable:
                    not_orderable += 1
                if orderable or recent:
                    site = BANNER_SITES[s["chain"]]
                    hits.append({"key": key, "bottle": products[pid]["bottle"],
                                 "description": desc, "price": price, "level": level,
                                 "kind": "orderable" if orderable else "new",
                                 "phone": s.get("phone", ""), "miles": miles_from_home(s, cfg),
                                 "store": f'{s["name"]} ({s["address"]})',
                                 "chain": "QFC" if s["chain"] == "QFC" else "Fred Meyer",
                                 "seen": seen_at, "seen_before": seen_before,
                                 "url": site + uri.split("?")[0] if uri else site})
                else:
                    # listed as in stock but not orderable online: a "maybe" worth a phone call
                    maybes.append({"bottle": products[pid]["bottle"], "price": price,
                                   "phone": s.get("phone", ""), "miles": miles_from_home(s, cfg),
                                   "store": f'{s["name"]} ({s["address"]})',
                                   "chain": "QFC" if s["chain"] == "QFC" else "Fred Meyer",
                                   "url": BANNER_SITES[s["chain"]] + uri.split("?")[0] if uri else BANNER_SITES[s["chain"]],
                                   "since": first, "seen": seen_at, "seen_before": seen_before})
                if is_new:
                    newly_listed += 1
        # Recently gone: listings that were showing last run and aren't now. Kroger rarely delists a
        # bottle; it flips the stock level, so "gone" usually means it sold out (or the listing was
        # pulled). A ghost listing never changes; a real bottle appears and then disappears.
        gone = state.setdefault("gone", {})
        prev_info = state.get("listing_info", {})
        vanished = [k for k in (prev_listed or {}) if k not in listed and k in prev_info]
        level_words = {"TEMPORARILY_OUT_OF_STOCK": "out of stock", "NONE": "no stock shown"}
        if len(vanished) > 50:
            log(f"  {len(vanished)} listings vanished at once: treating it as a Kroger hiccup, not sell-outs.")
        else:
            for k in vanished:
                first = observed.get(k) or [None, False]
                gone[k] = dict(prev_info[k], seen=first[0], seen_before=first[1],
                               last_seen=mem.get(k, [None, None])[1] if k in mem else None,
                               gone_at=stamp_now, now=level_words.get(now_levels.get(k), "no longer listed"))
            if vanished:
                log(f"  {len(vanished)} listing(s) disappeared since last run (see Recently gone).")
        for k in list(gone):
            if k in listed:
                del gone[k]                      # it came back
        two_weeks = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat(timespec="seconds")
        state["gone"] = {k: v for k, v in gone.items() if v["gone_at"] >= two_weeks}
        state["listing_info"] = info
        # a listing that disappears (or goes out of stock) is forgotten, so its return counts as new
        state["listed"] = listed
        state["listing_mem"] = {k: v for k, v in mem.items() if v[1] >= cutoff}
        state["observed"] = {k: v for k, v in observed.items() if k in state["listing_mem"]}
        maybes.sort(key=lambda m: (m["miles"] is None, m["miles"] or 0))
        state["maybes"] = maybes
        if prev_listed is None:
            log(f"  Baseline set: {len(listed)} current store listings will not alert.")

    hits.sort(key=lambda h: (h.get("miles") is None, h.get("miles") or 0))

    # 4. Safeway / Albertsons / Haggen (experimental)
    if cfg.get("albertsons_family", {}).get("enabled"):
        log("Checking Safeway / Albertsons / Haggen (experimental)...")
        hits += check_albertsons_family(cfg["albertsons_family"], bottles, state)
        # stores not checked this run keep their last finds, so they don't flip to sold out
        checked = set(state.get("ab_checked", []))
        have = {h["key"] for h in hits}
        for f in state.get("history", []):
            k = f.get("key", "")
            if f.get("open") and k.startswith("AB:") and k.rsplit("@", 1)[-1] not in checked and k not in have:
                hits.append({x: f.get(x) for x in ("key", "bottle", "store", "chain", "price", "url")})

    # 5. Alert on new finds (push + texts) and keep a history for the web app
    seen = state.get("alerted", {})
    current = {h["key"] for h in hits}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    history = state.get("history", [])
    open_finds = {f["key"]: f for f in history if f.get("open")}
    new_by_bottle = {}
    rare, golden = set(cfg.get("rare", [])), set(cfg.get("golden", []))
    far_miles = cfg.get("common_alert_miles", 50)
    quiet = 0
    for h in hits:
        if now() - seen.get(h["key"], 0) > REALERT_HOURS * 3600:
            seen[h["key"]] = now()
            store = stores.get(h["key"].rsplit("@", 1)[-1]) or {}
            if (h["bottle"] not in rare and h["bottle"] not in golden
                    and (miles_from_home(store, cfg) or 0) > far_miles):
                quiet += 1          # common bottle far from home: in the app, but no push
                continue
            new_by_bottle.setdefault(h["bottle"], []).append(h)
    if quiet:
        log(f"  {quiet} find(s) of common bottles more than {far_miles} miles away: app only, no push.")
    # one alert per bottle (listing up to 3 stores), at most MAX_ALERTS per run
    favs = set(cfg.get("favorites", []))   # shared favorites: first in line after Golden Goose, with a star
    for i, (bottle, group) in enumerate(sorted(new_by_bottle.items(), key=lambda kv: (kv[0] not in golden, kv[0] not in favs, kv[0] not in rare, kv[0]))):
        if i >= MAX_ALERTS:
            log(f"  {len(new_by_bottle) - MAX_ALERTS} more bottle(s) found; see the web app.")
            break
        first = group[0]
        price = f' ${first["price"]:.2f}' if isinstance(first.get("price"), (int, float)) else ""
        lines = [f'{g["store"]}{" (LOW)" if g.get("level") == "LOW" else ""}' for g in group[:3]]
        more = f"\n+{len(group) - 3} more stores" if len(group) > 3 else ""
        orderable_now = any(g.get("kind") == "orderable" for g in group)
        title = f"{bottle} orderable now!{price}" if orderable_now else f"{bottle} newly listed{price}"
        if bottle in favs:
            title = "⭐ " + title
        note = "" if orderable_now else "\nNot orderable online - call the store."
        try:
            push(topic, title, "\n".join(lines) + more + note, first["url"], dry, rare=bottle in rare, golden=bottle in golden)
        except Exception as e:
            log(f"  push failed: {e}")
        send_texts(f"{bottle} in stock{price}: {lines[0]}" +
                   (f" (+{len(group) - 1} more)" if len(group) > 1 else "") + f' {first["url"]}', dry)
    for h in hits:
        if h["key"] in open_finds:
            open_finds[h["key"]]["last_seen"] = stamp
        else:
            history.append({"key": h["key"], "bottle": h["bottle"], "store": h["store"],
                            "chain": h.get("chain", ""), "price": h.get("price"), "url": h["url"],
                            "phone": h.get("phone", ""), "miles": h.get("miles"), "kind": h.get("kind", ""),
                            "first_seen": stamp, "last_seen": stamp, "open": True})
    for f in history:  # mark sold-out finds as closed
        if f.get("open") and f["key"] not in current:
            f["open"] = False
    keep_days = cfg.get("web_app", {}).get("history_days", 30)
    cutoff = datetime.now(timezone.utc).timestamp() - keep_days * 86400
    state["history"] = [f for f in history
                        if datetime.fromisoformat(f["last_seen"]).timestamp() > cutoff][-200:]
    # forget items that sold out, so the next restock alerts right away
    state["alerted"] = {k: v for k, v in seen.items() if k in current}
    tally_trivia(state, cfg)
    state["last_run"] = stamp
    state["last_hits"] = hits

    log(f"Done. {newly_listed} newly listed, {sum(h.get('kind') == 'orderable' for h in hits)} orderable. "
        f"Stock levels: {level_counts}. Listed but not orderable: {not_orderable}. "
        f"No pickup/delivery info on {no_ful_info}. Kroger API calls this run: {kr.calls}.")
    add_calls(state, kr.calls)
    log(f"Kroger calls today (UTC day): {calls_today(state)} of {DAILY_CALL_LIMIT}.")
    if not dry:
        build_site(state, cfg, bottles)
        try:
            publish_site(state)
        except Exception as e:
            log(f"  web app publish failed: {e}")
        save_json(STATE_PATH, state)


def publish_site(state):
    """Upload site/ to Netlify. Creates the site the first time and remembers its ID."""
    import io, zipfile, secrets, hashlib
    token = os.environ.get("NETLIFY_AUTH_TOKEN", "").strip()
    if not token:
        return
    # only redeploy when the page itself changes (each Netlify deploy costs credits); data comes from GitHub
    import hashlib
    hsh = hashlib.sha256()
    for root, _, files in sorted(list(os.walk(os.path.join(HERE, "web"))) + list(os.walk(os.path.join(HERE, "netlify")))):
        for f in sorted(files):
            hsh.update(f.encode())
            with open(os.path.join(root, f), "rb") as fh:
                hsh.update(fh.read())
    hsh.update(b"env-v2")   # bump to force a redeploy (e.g. after the search keys change)
    web_hash = hsh.hexdigest()
    if state.get("web_hash") == web_hash and state.get("netlify_site_id"):
        return
    auth = {"Authorization": f"Bearer {token}"}
    site_id = os.environ.get("NETLIFY_SITE_ID", "").strip() or state.get("netlify_site_id")
    if not site_id:
        name = "bourbon-drops-" + secrets.token_hex(3)
        site = http("POST", "https://api.netlify.com/api/v1/sites",
                    headers={**auth, "Content-Type": "application/json"},
                    data=json.dumps({"name": name}).encode())
        site_id = site["id"]
        state["netlify_site_id"] = site_id
        state["netlify_url"] = site.get("ssl_url") or site.get("url")
        log(f"  Created your web app: {state['netlify_url']}")
    api = "https://api.netlify.com/api/v1"
    # the Nearby search function needs the Kroger keys; hand them to Netlify (functions only) from this run's secrets
    try:
        site = http("GET", f"{api}/sites/{site_id}", headers=auth)
        acct = site.get("account_id") or site.get("account_slug")
        for key in ("KROGER_CLIENT_ID", "KROGER_CLIENT_SECRET"):
            val = os.environ.get(key, "")
            if not (acct and val):
                continue
            try:
                http("DELETE", f"{api}/accounts/{acct}/env/{key}?site_id={site_id}", headers=auth)
            except urllib.error.HTTPError:
                pass
            http("POST", f"{api}/accounts/{acct}/env?site_id={site_id}", headers={**auth, "Content-Type": "application/json"},
                 data=json.dumps([{"key": key, "values": [{"value": val, "context": "all"}]}]).encode())
    except urllib.error.HTTPError as e:
        log(f"  couldn't set search keys on Netlify: {e.code} {e.read()[:200]!r}")
    # file-digest deploy: the page files plus the zipped "nearby" function
    out = os.path.join(HERE, "site")
    files = {}
    for root, _, names in os.walk(out):
        for f in names:
            full = os.path.join(root, f)
            with open(full, "rb") as fh:
                files["/" + os.path.relpath(full, out).replace(os.sep, "/")] = (hashlib.sha1(fh.read()).hexdigest(), full)
    functions = {}
    fdir = os.path.join(HERE, "netlify", "functions")
    for f in sorted(os.listdir(fdir)) if os.path.isdir(fdir) else []:
        if f.endswith(".js"):
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
                info = zipfile.ZipInfo(f, date_time=(2020, 1, 1, 0, 0, 0))   # fixed date so the zip only changes with the code
                with open(os.path.join(fdir, f), "rb") as fh:
                    z.writestr(info, fh.read())
            zb = zbuf.getvalue()
            functions[f[:-3]] = (hashlib.sha256(zb).hexdigest(), zb)
    try:
        dep = http("POST", f"{api}/sites/{site_id}/deploys", headers={**auth, "Content-Type": "application/json"},
                   data=json.dumps({"files": {p: h for p, (h, _) in files.items()},
                                    "functions": {n: h for n, (h, _) in functions.items()}}).encode())
        need = set(dep.get("required") or [])
        for p, (h, full) in files.items():
            if h in need:
                with open(full, "rb") as fh:
                    http("PUT", f"{api}/deploys/{dep['id']}/files{urllib.parse.quote(p)}",
                         headers={**auth, "Content-Type": "application/octet-stream"}, data=fh.read())
                need.discard(h)
        need_fn = set(dep.get("required_functions") or [])
        for n, (h, zb) in functions.items():
            if h in need_fn:
                http("PUT", f"{api}/deploys/{dep['id']}/functions/{n}?runtime=js",
                     headers={**auth, "Content-Type": "application/octet-stream"}, data=zb)
        log(f"  deployed {len(files)} files and {len(functions)} function(s)")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Netlify deploy failed: {e.code} {e.read()[:300]!r}")
    state["web_hash"] = web_hash
    log(f"  Web app updated: {state.get('netlify_url') or site_id}")


if __name__ == "__main__":
    main()
