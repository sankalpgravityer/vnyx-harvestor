#!/usr/bin/env python3
"""Serper finds Shopify stores; each store's free /products.json gives its whole catalogue (1 Dec 2026).

Runs on its own, beside the harvester fleet and Stock's auto scrapers - it changes neither:
  * its own folder (data-serper/: SQLite, push lock, log), its own Shopify pace;
  * stores the fleet already harvests (data/harvester.db, read-only) are skipped;
  * products go to Stock through the same POST /products/bulk as the fleet, tagged harvester + harvester-serper.

Credits: each Serper call's own "credits" figure is written to a ledger; the run stops at --credits (this run)
or --cap (all runs together, default 100,000 - the user's limit, 1 Dec 2026), whichever comes first. The account balance is NOT used for
the cap: other services spend from it too.

  serper_harvest.py run --credits 1000 --no-push        # pilot: find + harvest, nothing sent to Stock
  serper_harvest.py run --credits 50000                 # find stores, harvest, push to Stock
  serper_harvest.py run --credits 1000 --discover-only  # Serper + DNS only: find stores, read none
  serper_harvest.py harvest                             # no Serper: read the stores already found
  serper_harvest.py push                                # send what is stored
  serper_harvest.py report                              # credits, stores, products, products per credit
"""
from __future__ import annotations

import argparse
import itertools
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import socket
from concurrent.futures import ThreadPoolExecutor

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import harvester  # noqa: E402  (config + /etc/harvester.env loader)
from hv import stock_push  # noqa: E402
from hv.adapters import Shopify  # noqa: E402
from hv.db import DB  # noqa: E402
from hv.fleet import missing_fields, one_size_default  # noqa: E402
from hv import product_scraper as ps  # noqa: E402

log = logging.getLogger("serper")
SERPER = "https://google.serper.dev/search"
JOB = "harvester-serper"                 # the job name is also a Stock tag: tags harvester, <site>, harvester-serper
REQUIRE = ["title", "price", "size", "images", "description"]

# --- what to search ---------------------------------------------------------------------------------------------
TERMS = """
women's dresses|maxi dress|linen dress|summer dress|evening dress|women's tops|blouses|women's shirts|
women's jeans|wide leg trousers|women's trousers|skirts|women's knitwear|cardigans|women's jackets|women's coats|
trench coat|blazers women|jumpsuits|women's activewear|leggings|sports bra|yoga wear|loungewear|pyjamas|
lingerie|swimwear|bikinis|one piece swimsuit|men's shirts|oxford shirt|men's t-shirts|graphic tees|polo shirts|
men's knitwear|men's sweaters|hoodies|sweatshirts|men's jackets|bomber jacket|denim jacket|men's coats|
puffer jacket|parka|rain jacket|men's trousers|chinos|cargo pants|men's jeans|selvedge denim|shorts|
men's swim shorts|suits|tailoring|streetwear|skatewear|workwear|vintage clothing|kids clothing|baby clothes|
girls dresses|boys clothing|teen fashion|plus size clothing|maternity clothing|modest fashion|sustainable fashion|
organic cotton clothing|merino wool clothing|cashmere sweaters|outdoor clothing|hiking clothing|ski wear|
running apparel|cycling clothing|golf apparel|tennis apparel|gym wear|sneakers|running shoes|trail running shoes|
leather boots|chelsea boots|hiking boots|women's heels|sandals|loafers|ballet flats|slippers|kids shoes|
handbags|leather bags|tote bags|backpacks|crossbody bags|wallets|belts|hats|caps|beanies|scarves|gloves|socks|
sunglasses|jewelry|earrings|necklaces|watches|hair accessories|underwear|men's underwear|bras|tights
""".replace("\n", "").split("|")
TERMS = [t.strip() for t in TERMS if t.strip()]
# Google footprints of a Shopify store's pages, best first. 1,000-credit pilot (1 Dec 2026), new sites per credit:
# "powered by shopify" 6.6, site:myshopify.com 4.7, inurl:/collections/ 2.4, inurl:/products/ 2.0
FOOTPRINTS = ['"powered by shopify"', 'site:myshopify.com', 'inurl:/collections/', 'inurl:/products/']
COUNTRIES = ["us", "gb", "de", "nl", "fr", "it", "es", "au", "ca", "dk", "se", "ie", "be", "at", "ch", "nz"]

# hosts that are never one store's own shop
NOT_STORES = re.compile(
    r"(?:^|\.)(?:amazon|ebay|etsy|zalando|asos|farfetch|ssense|mytheresa|net-a-porter|matchesfashion|nordstrom|"
    r"macys|target|walmart|google|youtube|facebook|instagram|pinterest|tiktok|twitter|x|reddit|wikipedia|"
    r"linkedin|medium|quora|trustpilot|apple|microsoft|shopify|shop\.app|vinted|depop|poshmark|grailed|"
    r"vestiairecollective|thredup|ebay|aliexpress|alibaba|temu|shein|wish|zara|hm|uniqlo|nike|adidas|"
    r"yelp|tripadvisor|vogue|elle|gq|harpersbazaar|cosmopolitan|buzzfeed|nytimes|theguardian|bbc|cnn|forbes|"
    r"businessinsider|wikihow|lyst|shopstyle|modesens|klarna|idealo|pricerunner|kelkoo)\.", re.I)
FASHION = re.compile(
    r"dress|skirt|top|tee|t-shirt|shirt|blouse|jean|denim|trouser|pant|short|legging|jogger|hood|sweat|knit|"
    r"cardigan|sweater|jumper|jacket|coat|parka|blazer|suit|vest|gilet|bra|brief|boxer|lingerie|underwear|swim|"
    r"bikini|sock|tight|shoe|sneaker|trainer|boot|sandal|heel|loafer|slipper|clog|bag|backpack|tote|wallet|purse|"
    r"belt|hat|cap|beanie|scarf|glove|sunglass|jewel|earring|necklace|ring|bracelet|watch|apparel|clothing|"
    r"kleid|hose|jacke|schuh|robe|chaussure|vestido|zapat|abito|scarpe|jurk|broek|schoen", re.I)


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --- local state --------------------------------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS serper_calls (q TEXT, gl TEXT, page INTEGER, num INTEGER, credits INTEGER,
    results INTEGER, new_domains INTEGER, at TEXT, PRIMARY KEY (q, gl, page));
CREATE TABLE IF NOT EXISTS stores (domain TEXT PRIMARY KEY, home TEXT, status TEXT, note TEXT, query TEXT,
    currency TEXT, next_page INTEGER DEFAULT 1, pages INTEGER DEFAULT 0, seen INTEGER DEFAULT 0,
    complete INTEGER DEFAULT 0, saved INTEGER DEFAULT 0, found_at TEXT, checked_at TEXT, done_at TEXT);
"""


def open_db(dir_: str) -> DB:
    os.makedirs(dir_, exist_ok=True)
    db = DB(os.path.join(dir_, "serper.db"))
    db.c.executescript(SCHEMA)
    return db


def credits_used(db) -> int:
    return int(db.x("SELECT COALESCE(SUM(credits), 0) FROM serper_calls").fetchone()[0])


def fleet_known(path: str) -> tuple[set[str], callable]:
    """Domains the fleet harvests + a URL check against its products/seen (read-only; empty if no fleet DB)."""
    if not os.path.exists(path):
        return set(), lambda url: False
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False, timeout=30)
    doms = set()
    for sql in ("SELECT domain FROM sites", "SELECT domain FROM found_sites WHERE status='shopify'"):
        try:
            doms |= {norm(r[0]) for r in c.execute(sql) if r[0]}
        except sqlite3.Error:
            pass
    lock = threading.Lock()

    def known(url: str) -> bool:
        with lock:
            try:
                return bool(c.execute("SELECT 1 FROM products WHERE url=? UNION ALL SELECT 1 FROM seen WHERE url=? "
                                      "LIMIT 1", (url, url)).fetchone())
            except sqlite3.Error:
                return False
    return doms, known


def norm(host: str) -> str:
    h = (host or "").lower().strip()
    if "//" in h:
        h = urlparse(h).netloc
    return re.sub(r"^(?:www\d?|m)\.", "", h.split(":")[0]).strip("./")


# --- Serper -------------------------------------------------------------------------------------------------------
def queries():
    """Every (query, country), most productive first: each term with each footprint, then the next country."""
    for gl in COUNTRIES:
        for fp, term in itertools.product(FOOTPRINTS, TERMS):
            yield f"{term} {fp}", gl


class Budget:
    def __init__(self, db, run_credits: int, cap: int):
        self.db, self.cap = db, cap
        self.start = credits_used(db)
        self.limit = min(cap, self.start + run_credits)

    def left(self) -> int:
        return self.limit - credits_used(self.db)


def serper_search(key: str, q: str, gl: str, page: int, num: int) -> tuple[list[str], int]:
    r = requests.post(SERPER, json={"q": q, "gl": gl, "num": num, "page": page}, timeout=60,
                      headers={"X-API-KEY": key, "Content-Type": "application/json"})
    if r.status_code == 429:
        raise RuntimeError("rate limited")
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    js = r.json()
    links = [o.get("link") for o in js.get("organic") or [] if o.get("link")]
    for o in js.get("organic") or []:
        links += [s.get("link") for s in o.get("sitelinks") or [] if s.get("link")]
    return links, int(js.get("credits") or 1)


def discover(db, key: str, budget: Budget, skip: set[str], num: int, want_stores: int, stop, pages: int = 2) -> int:
    """Search until `want_stores` new candidate domains are queued or the budget is spent. -> domains added.
    Google gives ~10 results per call whatever `num` asks for (1 credit), so deeper results come from `page`."""
    added = 0
    done = {(r[0], r[1], r[2]) for r in db.x("SELECT q, gl, page FROM serper_calls")}
    for (q, gl), page in ((qg, pg) for qg in queries() for pg in range(1, pages + 1)):
        if stop.is_set() or added >= want_stores:
            break
        if (q, gl, page) in done:
            continue
        if budget.left() < 1:
            log.info("serper: credit limit reached (%d used in all runs, cap %d)", credits_used(db), budget.cap)
            break
        try:
            links, cost = serper_search(key, q, gl, page, num)
        except Exception as e:  # noqa: BLE001
            log.warning("serper: %s [%s] %s", q, gl, e)
            errors = getattr(discover, "errors", 0) + 1
            discover.errors = errors
            if errors >= 5:
                log.error("serper: 5 searches failed in a row - stopping discovery")
                stop.set()
                break
            time.sleep(5)
            continue
        discover.errors = 0
        new = 0
        for u in links:
            d = norm(urlparse(u).netloc)
            if not d or "." not in d or NOT_STORES.search("." + d) or d in skip:
                continue
            cur = db.x("INSERT OR IGNORE INTO stores(domain, home, status, query, found_at) VALUES (?,?,?,?,?)",
                       (d, f"https://{urlparse(u).netloc.lower()}", "new", f"{q} [{gl}]", utcnow()))
            if cur.rowcount:
                new += 1
        db.x("INSERT OR REPLACE INTO serper_calls VALUES (?,?,?,?,?,?,?,?)",
             (q, gl, page, num, cost, len(links), new, utcnow()))
        added += new
    return added


# --- Shopify ------------------------------------------------------------------------------------------------------
class Pace:
    """One request per `gap` s to Shopify from this script; doubles after a 403/429 (shared IP with the fleet)."""

    def __init__(self, gap: float):
        self.gap, self.base, self.last, self.streak = gap, gap, 0.0, 0

    def wait(self, stop):
        left = self.last + self.gap - time.time()
        if left > 0:
            stop.wait(left)
        self.last = time.time()

    def refused(self, stop):
        """One site said 403/429. Many sites refuse bots (Cloudflare), so that alone says nothing about Shopify;
        only 8 refusals in a row mean this IP is being refused -> pause 10 min and slow down."""
        self.streak += 1
        if self.streak >= 8:
            self.streak = 0
            self.gap = min(60.0, self.gap * 2)
            log.warning("shopify: 8 refusals (403/429) in a row - pausing 10 min, gap now %.0f s", self.gap)
            stop.wait(600)

    def limited(self, stop):
        """429 local_rate_limited: Shopify's limit for this IP across all its stores -> slow down, pause 5 min."""
        self.gap = min(60.0, self.gap * 1.5)
        log.warning("shopify: 429 rate limited - pausing 5 min, gap now %.1f s", self.gap)
        stop.wait(300)

    def ok(self):
        self.streak = 0
        self.gap = max(self.base, self.gap * 0.99)


class PlainHttp:
    """Plain HTTP with an honest User-Agent. From the Mac, Shopify answered curl_cffi's Chrome imitation with 403
    on stores that gave plain requests a 200 (1 Dec 2026)."""

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": "Mozilla/5.0 (compatible; vnyx-harvester/1.0)",
                               "Accept": "application/json,text/html;q=0.9"})

    def get(self, url):
        r = self.s.get(url, timeout=30)
        return r.status_code, r.text


def get_json(http, url: str):
    st, txt = http.get(url)
    if st != 200 or not txt.lstrip().startswith("{"):
        return st, None
    try:
        return st, json.loads(txt)
    except ValueError:
        return st, None


SHOPIFY_NET = "23.227.38."        # every Shopify storefront resolves here (or CNAMEs to shops.myshopify.com)


def shopify_by_dns(home: str) -> tuple[bool, str]:
    """Is the site on Shopify? A DNS lookup answers without sending Shopify a single request: Shopify limits
    requests per IP across ALL its stores (429 local_rate_limited), and that budget is shared with the fleet."""
    host = urlparse(home).netloc
    for h in dict.fromkeys([host, host.removeprefix("www."), "www." + host.removeprefix("www.")]):
        try:
            name, aliases, ips = socket.gethostbyname_ex(h)
        except OSError:
            continue
        if any(ip.startswith(SHOPIFY_NET) for ip in ips) or "myshopify.com" in " ".join([name, *aliases]):
            return True, h
        return False, ",".join(ips[:2])
    return False, "no DNS"


def check_stores(db, rows: list) -> int:
    """DNS check for a batch of candidates, 32 at a time. -> Shopify stores found."""
    def one(s):
        ok, note = shopify_by_dns(s["home"])
        return s["domain"], ok, note
    found = 0
    with ThreadPoolExecutor(32) as ex:
        for dom, ok, note in ex.map(one, [dict(r) for r in rows]):
            found += ok
            db.x("UPDATE stores SET status=?, note=?, checked_at=? WHERE domain=?",
                 ("shopify" if ok else "not_shopify", f"DNS {note}", utcnow(), dom))
    return found


def looks_fashion(prods: list) -> tuple[bool, str]:
    n = sum(1 for p in prods if FASHION.search(" ".join(
        [str(p.get("product_type") or ""), str(p.get("title") or ""),
         " ".join(o.get("name", "") for o in p.get("options") or [] if isinstance(o, dict))])))
    return n >= max(3, len(prods) * 0.3), f"{n}/{len(prods)} fashion"


def harvest_store(http, pace, db, s: dict, stop, max_pages: int, fleet_has, any_products: bool = False) -> int:
    """Read the store's /products.json from where the last run stopped. -> complete products saved.
    The first page also decides whether the store sells fashion (one request does both)."""
    home, dom = s["home"].rstrip("/"), s["domain"]
    cur = s.get("currency")
    saved, page = 0, int(s.get("next_page") or 1)
    for _ in range(max_pages):
        if stop.is_set():
            break
        pace.wait(stop)
        try:
            st, js = get_json(http, f"{home}/products.json?limit=250&page={page}")
        except Exception as e:  # noqa: BLE001
            log.info("[%s] page %d: %s", dom, page, str(e)[:80])
            break
        if st == 429:
            pace.limited(stop)                                   # Shopify's per-IP limit: this store stays queued
            break
        if st == 403:
            db.x("UPDATE stores SET status='refused', note=? WHERE domain=?", (f"HTTP 403 on page {page}", dom))
            pace.refused(stop)
            break
        pace.ok()
        prods = (js or {}).get("products") or []
        if page == 1 and int(s.get("pages") or 0) == 0:
            if js is None:
                db.x("UPDATE stores SET status='no_feed', note=? WHERE domain=?", (f"HTTP {st}", dom))
                break
            fashion, note = looks_fashion(prods)
            if prods and not (fashion or any_products):
                db.x("UPDATE stores SET status='not_fashion', note=? WHERE domain=?", (note, dom))
                break
        if not prods:
            db.x("UPDATE stores SET status='done', next_page=1, done_at=? WHERE domain=?", (utcnow(), dom))
            break
        if cur is None:                                          # the shop's currency, read once from its home page
            pace.wait(stop)
            try:
                _st, txt = http.get(home + "/")
                m = (re.search(r'Shopify\.currency\s*=\s*\{"active":"([A-Z]{3})"', txt)
                     or re.search(r'"currency(?:Code)?":"([A-Z]{3})"', txt))
                cur = m.group(1) if m else ""
            except Exception:  # noqa: BLE001
                cur = ""
            db.x("UPDATE stores SET currency=? WHERE domain=?", (cur, dom))
        seen = complete = 0
        for p in prods:
            url = f"{home}/products/{p.get('handle')}"
            seen += 1
            if fleet_has(url) or db.known(url):
                continue
            rec = Shopify._record(None, p, url, cur or None)
            one_size_default(rec)
            if missing_fields(rec, REQUIRE):
                continue
            complete += 1
            rec["images"] = ps.dedupe_images([u for u in rec.get("images") or [] if isinstance(u, str)
                                              and u.startswith(("http://", "https://"))])
            rec["stock_source"] = {"key": f"serper:{dom}", "name": dom}
            db.save_product(rec, JOB, "shopify")
            saved += 1
        page += 1
        db.x("UPDATE stores SET next_page=?, pages=pages+1, seen=seen+?, complete=complete+?, saved=saved+? "
             "WHERE domain=?", (page, seen, complete, complete, dom))
    return saved


# --- push ---------------------------------------------------------------------------------------------------------
def push_once(db, cfg) -> dict | None:
    scfg = stock_push.stock_cfg(cfg)
    if not scfg["api_key"]:
        log.warning("push: STOCK_API_KEY not set - products stay in %s", cfg["storage"]["dir"])
        return None
    r = stock_push.push(db, cfg)
    if r["products"] and not r["errors"][:1] == ["another push is running in this harvester folder - nothing sent"]:
        prune_pushed(db)
    if r["products"] or r["errors"]:
        log.info("stock push: %d products - created %d, updated %d, refused %d, not sendable %d%s",
                 r["products"], r["created"], r["updated"], r["failed"], r["skipped"],
                 f" - {'; '.join(r['errors'])[:200]}" if r["errors"] else "")
    return r


def prune_pushed(db) -> int:
    """Products Stock has answered for (created, updated or refused) -> only their URL is kept, in `seen`, so a
    product is never saved twice. Without this the local file grows ~4 KB per product (1.3M products ~ 5-6 GB);
    with it, it holds only what is waiting for Stock. SQLite reuses the freed space."""
    stock_push.ensure_table(db)
    urls = [r[0] for r in db.x("SELECT p.url FROM products p JOIN stock_push s ON s.url = p.url "
                               "WHERE s.scraped_at >= p.scraped_at")]
    for i in range(0, len(urls), 500):
        part = urls[i:i + 500]
        marks = ",".join("?" * len(part))
        with db.lock:
            db.c.execute(f"INSERT OR IGNORE INTO seen(url, day, job) SELECT url, day, job FROM products "
                         f"WHERE url IN ({marks})", part)
            db.c.execute(f"DELETE FROM products WHERE url IN ({marks})", part)
            db.c.commit()
    return len(urls)


def waiting_for_stock(db) -> int:
    """Products Stock has not answered for yet (a push in progress answers them batch by batch)."""
    stock_push.ensure_table(db)
    return db.x("SELECT COUNT(*) FROM products p WHERE NOT EXISTS (SELECT 1 FROM stock_push s "
                "WHERE s.url = p.url AND s.scraped_at >= p.scraped_at)").fetchone()[0]


def wait_for_stock(db, limit: int, stop, every=60) -> None:
    """Reading is ~10x faster than Stock saves (1 Dec 2026: ~80k read vs ~8k created an hour), and every waiting
    product is ~4 KB on a 20 GB disk -> stop reading stores while `limit` products wait; the pusher drains them."""
    if limit <= 0 or waiting_for_stock(db) < limit:
        return
    log.info("%d+ products waiting for Stock - reading paused until Stock catches up", limit)
    while not stop.is_set() and waiting_for_stock(db) >= limit:
        stop.wait(every)
    if not stop.is_set():
        log.info("reading resumed (%d waiting for Stock)", waiting_for_stock(db))


def pusher(dir_, cfg, stop, every=180):
    db = open_db(dir_)
    while not stop.wait(every):
        try:
            push_once(db, cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("push failed: %s", e)


# --- commands -----------------------------------------------------------------------------------------------------
def load_cfg(a) -> dict:
    cfg = harvester.load_config(a.config)                    # also loads /etc/harvester.env (SERPER_API_KEY too)
    cfg = {**cfg, "storage": {**cfg.get("storage", {}), "dir": os.path.abspath(a.dir)}}
    if getattr(a, "push_parallel", 0):                     # this script only; the fleet keeps its own setting
        cfg["stock"] = {**(cfg.get("stock") or {}), "parallel": a.push_parallel}
    return cfg


def cmd_run(a, harvest_only=False):
    cfg = load_cfg(a)
    db = open_db(a.dir)
    key = os.environ.get("SERPER_API_KEY", "").strip()
    if not harvest_only and not key:
        sys.exit("SERPER_API_KEY is not set (add it to /etc/harvester.env)")
    fleet_doms, fleet_has = fleet_known(a.fleet_db)
    http = PlainHttp()
    pace = Pace(a.gap)
    stop = threading.Event()
    budget = Budget(db, a.credits, a.cap)
    if not harvest_only:
        log.info("serper: %d credits used before this run; this run may use %d (cap %d in all runs)",
                 budget.start, budget.left(), a.cap)
    bg = None
    if not a.no_push:
        bg = threading.Thread(target=pusher, args=(a.dir, cfg, stop), daemon=True)
        bg.start()
    t0 = time.time()
    try:
        while not stop.is_set():
            if a.hours and time.time() - t0 > a.hours * 3600:
                log.info("--hours reached")
                break
            new = db.x("SELECT * FROM stores WHERE status='new' ORDER BY found_at LIMIT 500").fetchall()
            if not new and not harvest_only and budget.left() >= 1:
                n = discover(db, key, budget, fleet_doms, a.num, 200, stop, a.pages)
                log.info("serper: %d new candidate domain(s); %d credits used in all runs", n, credits_used(db))
                new = db.x("SELECT * FROM stores WHERE status='new' ORDER BY found_at LIMIT 500").fetchall()
            if new:
                f = check_stores(db, new)
                log.info("dns: %d of %d candidate(s) are Shopify stores", f, len(new))
            todo = [] if a.discover_only else \
                db.x("SELECT * FROM stores WHERE status='shopify' ORDER BY checked_at LIMIT 20").fetchall()
            for s in todo:
                if not a.no_push:
                    wait_for_stock(db, a.max_waiting, stop)
                if stop.is_set():
                    break
                n = harvest_store(http, pace, db, dict(s), stop, a.max_pages, fleet_has, a.any_products)
                if n:
                    log.info("[%s] +%d complete products", s["domain"], n)
                db.x("UPDATE stores SET checked_at=? WHERE domain=?", (utcnow(), s["domain"]))
            if not new and not todo:
                if harvest_only or budget.left() < 1:
                    log.info("nothing left to find or read in this run")
                    break
    except KeyboardInterrupt:
        log.info("interrupted")
    finally:
        stop.set()
        if bg:
            bg.join(timeout=5)
    if not a.no_push:
        push_once(db, cfg)
    report(db)


def report(db):
    used = credits_used(db)
    calls = db.x("SELECT COUNT(*), COALESCE(SUM(results),0), COALESCE(SUM(new_domains),0) FROM serper_calls").fetchone()
    st = {r[0]: r[1] for r in db.x("SELECT status, COUNT(*) FROM stores GROUP BY status")}
    agg = db.x("SELECT COALESCE(SUM(seen),0), COALESCE(SUM(complete),0), COUNT(*) FROM stores "
               "WHERE pages>0").fetchone()
    done = db.x("SELECT COUNT(*), COALESCE(SUM(saved),0) FROM stores WHERE status='done'").fetchone()
    waiting = db.x("SELECT COUNT(*) FROM products").fetchone()[0]
    saved = waiting + db.x("SELECT COUNT(*) FROM seen WHERE job=?", (JOB,)).fetchone()[0]
    pushed = {r[0]: r[1] for r in db.x("SELECT status, COUNT(*) FROM stock_push GROUP BY status")} \
        if db.x("SELECT 1 FROM sqlite_master WHERE name='stock_push'").fetchone() else {}
    stores = st.get("shopify", 0) + st.get("done", 0)
    print("\n=== serper harvest ===")
    print(f"credits used (all runs)    {used:,}   ({calls[0]:,} searches, {calls[1]:,} links, {calls[2]:,} new domains)")
    print(f"domains by status          {json.dumps(st)}")
    print(f"fashion Shopify stores     {stores:,}   ({stores / max(1, used):.2f} per credit)")
    print(f"products read / complete   {agg[0]:,} / {agg[1]:,}   ({100 * agg[1] / max(1, agg[0]):.0f}% complete)")
    if done[0]:
        print(f"stores read to the end     {done[0]:,}   avg {done[1] / done[0]:,.0f} complete products each")
    print(f"complete products saved    {saved:,}   ({saved / max(1, used):.1f} per credit so far; "
          f"{waiting:,} waiting for Stock)")
    if pushed:
        print(f"sent to Stock              {json.dumps(pushed)}")
    print()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "harvest", "push", "report"])
    ap.add_argument("--config", default=os.path.join(ROOT, "config.yaml"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data-serper"), help="this script's own data folder")
    ap.add_argument("--fleet-db", default=os.path.join(ROOT, "data", "harvester.db"),
                    help="the fleet's database, read-only: its stores and products are skipped")
    ap.add_argument("--credits", type=int, default=1000, help="Serper credits this run may use")
    ap.add_argument("--cap", type=int, default=100_000, help="Serper credits all runs together may use (user's limit)")
    ap.add_argument("--num", type=int, default=10, help="results per search (10 = 1 credit)")
    ap.add_argument("--pages", type=int, default=2, help="result pages per search (1 credit each)")
    ap.add_argument("--gap", type=float, default=6.0, help="seconds between two Shopify requests from this script (Shopify limits per IP)")
    ap.add_argument("--max-pages", type=int, default=8, help="pages of 250 per store per visit")
    ap.add_argument("--push-parallel", type=int, default=2,
                    help="Stock calls in flight together (1-4); each product is still sent once")
    ap.add_argument("--max-waiting", type=int, default=50_000,
                    help="pause reading while this many products wait for Stock (~4 KB each on disk; 0 = no limit)")
    ap.add_argument("--hours", type=float, default=0, help="stop after this many hours (0 = when done)")
    ap.add_argument("--no-push", action="store_true", help="keep products local (pilot)")
    ap.add_argument("--discover-only", action="store_true",
                    help="Serper + DNS only, no request to any store (e.g. where Shopify rate-limits this IP); "
                         "harvest later with the `harvest` command, also on another machine with this --dir")
    ap.add_argument("--any-products", action="store_true", help="also stores that do not sell fashion")
    a = ap.parse_args()
    os.makedirs(a.dir, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(a.dir, "serper.log"))])
    if a.cmd == "run":
        cmd_run(a)
    elif a.cmd == "harvest":
        cmd_run(a, harvest_only=True)
    elif a.cmd == "push":
        push_once(open_db(a.dir), load_cfg(a))
        report(open_db(a.dir))
    else:
        report(open_db(a.dir))


if __name__ == "__main__":
    main()
