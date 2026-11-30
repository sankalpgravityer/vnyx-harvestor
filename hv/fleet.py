"""Fleet: every website in Stock's source register, harvested all day toward one daily target (30 Nov 2026).

The `run` command harvests a hand-written list of jobs through on-site search in Chrome (~2,400 products/day).
The fleet reaches ~100k/day by reading each site the cheapest way it allows - no Serper, no search engine:

  strategy   discovery                                   product pages
  --------   -----------------------------------------   ----------------------------------------------
  shopify    /products.json, 250 complete products/req.   none needed
  sitemap    the site's own sitemap XML (robots.txt)      HTTP + schema.org JSON-LD (Chrome TLS fingerprint);
                                                          the stealth browser only for sites that challenge HTTP
  search     on-site search in the stealth browser        same as sitemap
  ebay_api   official eBay Browse API (keys)              none needed

`probe` decides each site's strategy and tier once (stored in table `sites`, redone after fleet.reprobe_days).
`fleet` then runs one light thread per site. Each thread:
  * takes its share of the day's target (Allocator: weights by strategy, capped per site; a site that is
    blocked, out of URLs or behind gives its share to the others);
  * spreads its share over the rest of the day (never faster than the site's politeness pace);
  * keeps the Guard's rules: robots.txt, per-site pace and daily cap, 6/24/72h cooldown on the first bot check;
  * uses Chrome only while holding one of fleet.browser_slots (RAM: ~500 MB per Chrome).
A pusher thread sends new products to Stock every few minutes, each under its Stock source's own key; a pruner
drops stored product data a few days after it reached Stock (URL kept in `seen`, not re-read for refresh_days).
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from . import category_scraper as cs
from . import grow as G
from . import product_scraper as ps
from . import sitemap as sm
from . import sources as S
from . import stock_push
from .adapters import Generic, HttpChallenge, Shopify
from .db import DB, now, today
from .guard import DomainBlocked
from .net import looks_blocked

log = logging.getLogger("harvester")

DEFAULTS = {
    "target_per_day": 100_000,
    "per_site_max": 6000,            # products/day one site may give (HTTP / Shopify)
    "per_site_max_browser": 800,     # ... when its pages need Chrome
    "browser_slots": 2,              # Chromes open at once across all sites
    "browser_batch": 40,             # pages one site reads before it hands its Chrome slot on
    "http_pace": {"min_delay": 3, "max_delay": 8, "long_pause_every": 0},
    "browser_pace": {"min_delay": 10, "max_delay": 25, "long_pause_every": 15},
    "spread": True,                  # spread a site's share over the rest of the day instead of a burst
    "queue_ahead": 3000,             # product URLs queued ahead per site (sitemaps hold up to 50k)
    "refresh_days": 30,              # a harvested URL is read again (prices refreshed) after this many days
    "keep_days": 3,                  # product data kept locally after it reached Stock
    "reprobe_days": 7,
    "push_every_seconds": 180,
    "include_disabled": False,
    "weights": {"shopify": 6, "sitemap": 3, "search": 1.5, "ebay_api": 2},
    # Only complete products count and go to Stock (1 Dec 2026): these fields must all be there.
    # title = name, price = amount AND currency, size = sizes on offer ("One Size" for a product with no size
    # dimension), images = at least one photo, description = at least 20 characters.
    "require": ["title", "price", "size", "images", "description"],
    "min_complete_rate": 0.15,       # a site whose pages are complete less often than this is set aside ...
    "complete_sample": 60,           # ... once this many of its pages were read (re-tried at the next probe)
    "refresh_days_shopify": 7,       # a Shopify store's catalogue is read again weekly (prices, sizes in stock)
    "grow": True,                    # look for more Shopify stores (seed list + brands sold) once a day
    "grow_per_day": 300,             # candidate domains checked per day (one request each)
    # on-site search terms for sites without a product sitemap - every category, not only clothing (1 Dec 2026)
    "search_terms": ["jacket", "jeans", "sweater", "dress", "shirt", "coat", "sneakers", "trousers", "skirt",
                     "hoodie", "t-shirt", "boots", "bag", "blazer", "shorts", "knitwear", "cardigan", "parka",
                     "handbag", "backpack", "wallet", "belt", "scarf", "hat", "cap", "sunglasses", "watch",
                     "jewellery", "necklace", "bracelet", "earrings", "ring", "sandals", "heels", "loafers",
                     "swimwear", "lingerie", "pyjamas", "socks", "gloves", "tracksuit", "leggings", "sportswear",
                     "kids clothing", "baby clothing", "perfume", "beauty", "home decor", "lamp", "furniture",
                     "headphones", "phone", "laptop", "camera", "toys", "books", "bicycle", "outdoor gear",
                     "tent", "ski", "golf", "vintage", "art", "kitchen"],
    "skip": [],
    "only": [],
    # True: leave the sites Stock's own auto scrapers run to them. Off (1 Dec 2026, user's call): the fleet is
    # independent of Stock's auto scrapers and harvests every site.
    "skip_stock_auto_scrapers": False,
    "shopify_gap_seconds": 20,       # one /products.json request per N s across ALL Shopify stores (250 products each)
    "sites": {},                     # per-domain overrides: {domain: {per_day, proxy, politeness, strategy, tier}}
}


def fleet_cfg(cfg: dict) -> dict:
    f = dict(DEFAULTS)
    f.update(cfg.get("fleet") or {})
    for k in ("http_pace", "browser_pace", "weights"):
        f[k] = {**DEFAULTS[k], **((cfg.get("fleet") or {}).get(k) or {})}
    return f


def job_of(site: dict) -> str:
    return f"fleet:{site['key']}"


def site_override(f: dict, domain: str) -> dict:
    for dom, conf in (f.get("sites") or {}).items():
        d = dom.lower().removeprefix("www.")
        if domain == d or domain.endswith("." + d):
            return conf or {}
    return {}


def apply_site_settings(cfg: dict, sites: list[dict], rows: dict) -> None:
    """Each fleet site's pace, daily request cap and proxy into the config the Guard / Http / Browser read.
    Must run before the worker contexts are made."""
    f = fleet_cfg(cfg)
    pol = cfg.setdefault("site_politeness", {})
    prox = cfg.setdefault("site_proxies", {})
    for s in sites:
        r = rows.get(s["domain"]) or {}
        ov = site_override(f, s["domain"])
        browser = (ov.get("tier") or r.get("tier")) == "browser"
        cap = int(ov.get("per_day") or (f["per_site_max_browser"] if browser else f["per_site_max"]))
        p = dict(f["browser_pace"] if browser else f["http_pace"])
        # requests: one per product page + discovery (sitemaps, search pages) + misses
        p["max_requests_per_domain_per_day"] = int(cap * 1.5) + 200
        p.update(ov.get("politeness") or {})
        pol[s["domain"]] = {**p, **(pol.get(s["domain"]) or {})}
        if ov.get("proxy"):
            prox[s["domain"]] = ov["proxy"]


# ---------------------------------------------------------------------------
# Site rows (table `sites`)
# ---------------------------------------------------------------------------
def load_rows(db) -> dict:
    return {r["domain"]: dict(r) for r in db.x("SELECT * FROM sites")}


def save_row(db, domain: str, **kw) -> None:
    db.x("INSERT OR IGNORE INTO sites(domain) VALUES (?)", (domain,))
    if kw:
        sets = ", ".join(f"{k}=?" for k in kw)
        db.x(f"UPDATE sites SET {sets} WHERE domain=?", (*[_j(v) for v in kw.values()], domain))


def _j(v):
    return json.dumps(v) if isinstance(v, (list, dict)) else v


def needs_probe(row: dict | None, f: dict) -> bool:
    if not row or not row.get("probed_at") or not row.get("strategy"):
        return True
    try:
        age = datetime.now() - datetime.fromisoformat(row["probed_at"][:19])
    except ValueError:
        return True
    return age > timedelta(days=float(f["reprobe_days"]))


# ---------------------------------------------------------------------------
# A site's adapter: Generic with Chrome only inside a browser slot
# ---------------------------------------------------------------------------
class BrowserBusy(Exception):
    """Every Chrome slot is taken - try this page later."""


class Lease:
    """One of fleet.browser_slots, held for up to `batch` pages, then handed on (Chrome closed)."""

    def __init__(self, sem: threading.Semaphore | None, browser, batch: int):
        self.sem, self.browser, self.batch = sem, browser, batch
        self.held, self.used = False, 0

    def ensure(self, wait: float = 0.5):
        if self.held:
            return
        if self.sem is None or not self.sem.acquire(timeout=wait):
            raise BrowserBusy()
        self.held, self.used = True, 0

    def used_one(self):
        self.used += 1
        if self.used >= self.batch:
            self.release()

    def release(self):
        if self.held:
            self.browser.close()
            self.sem.release()
            self.held = False


class FleetGeneric(Generic):
    def __init__(self, ctx, job, lease: Lease):
        super().__init__(ctx, job)
        self.lease = lease
        self.mode = "auto"                      # HTTP challenge -> HttpChallenge, not a strike

    def _browser_product(self, url):
        self.lease.ensure()
        try:
            return super()._browser_product(url)
        finally:
            self.lease.used_one()

    def discover(self, need):
        self.lease.ensure(wait=5)
        try:
            return super().discover(need)
        finally:
            self.lease.used_one()


def missing_fields(rec: dict | None, require=("title", "price", "size", "images", "description")) -> list[str]:
    """The required fields a record lacks ([] = complete)."""
    if not rec:
        return list(require)
    out = []
    for k in require:
        v = rec.get(k)
        if k == "price":
            ok = _price_ok(v) and bool(rec.get("currency"))
        elif k == "images":
            ok = any(isinstance(u, str) and u.startswith(("http://", "https://")) for u in (v or []))
        elif k == "description":
            ok = isinstance(v, str) and len(v.strip()) >= 20
        else:
            ok = v not in (None, "", [], {}) and str(v).strip() != ""
        if not ok:
            out.append(k)
    return out


# Products that are bought by size (clothing, shoes, rings ...), in the languages of the harvested shops. Such a
# product without sizes on its page is NOT made "One Size": its sizes were just not readable (1 Dec 2026).
SIZED = re.compile(
    r"\b(?:jeans?|trousers?|pants?|chinos?|shorts|leggings?|joggers?|skirts?|dress(?:es)?|jumpsuits?|shirts?|"
    r"t-?shirts?|tees?|tops?|blouses?|polos?|sweaters?|sweatshirts?|hoodies?|jumpers?|cardigans?|knit\w*|"
    r"jackets?|coats?|parkas?|blazers?|suits?|vests?|gilets?|bras?|briefs|boxers?|lingerie|swim\w*|bikinis?|"
    r"pyjamas?|socks|gloves|shoes?|sneakers?|trainers?|boots?|sandals?|heels|loafers?|slippers?|rings?|"
    r"broek|jurk|rok|trui|vest|jas|overhemd|schoenen|laarzen|hose|kleid|rock|pullover|jacke|mantel|hemd|"
    r"schuhe|stiefel|pantalon|robe|jupe|veste|chemise|chaussures|bottes|pantal[oó]n|vestido|falda|chaqueta|"
    r"camisa|zapatos|botas|pantaloni|vestito|gonna|giacca|scarpe|stivali|byxor|kl[äa]nning|jacka|skor)\b", re.I)


def one_size_default(rec: dict | None) -> None:
    """A product with no size on its page and nothing about it that is sold by size (a bag, a cap, a lamp,
    a print) -> size "One Size" (user's call 1 Dec 2026). Clothing / shoes keep needing their real sizes."""
    if not rec or rec.get("size") not in (None, "", [], {}):
        return
    hay = " ".join(str(rec.get(k) or "") for k in ("title", "category")) + " " + \
        " ".join(map(str, rec.get("breadcrumbs") or []))
    if SIZED.search(hay):
        return
    rec["size"] = "One Size"
    attrs = rec.get("attributes") if isinstance(rec.get("attributes"), dict) else {}
    attrs["size_from"] = "one-size-default"
    rec["attributes"] = attrs


def _price_ok(v) -> bool:
    try:
        return float(v) > 0
    except (TypeError, ValueError):
        return False


class Completeness:
    """Per site: pages read, complete ones, which field was missing - saved to `sites` every 20 pages."""

    def __init__(self, w, dom: str, row: dict, f: dict):
        self.w, self.dom, self.f = w, dom, f
        self.checked = int(row.get("checked") or 0)
        self.complete = int(row.get("complete") or 0)
        self.missing = json.loads(row.get("missing") or "{}") if isinstance(row.get("missing"), str) else {}
        self._n = 0

    def add(self, miss: list[str]) -> None:
        self.checked += 1
        if not miss:
            self.complete += 1
        for k in miss:
            self.missing[k] = self.missing.get(k, 0) + 1
        self._n += 1
        if self._n >= 20:
            self.save()

    def save(self) -> None:
        self._n = 0
        save_row(self.w.db, self.dom, checked=self.checked, complete=self.complete, missing=self.missing)

    def rate(self) -> float:
        return self.complete / self.checked if self.checked else 1.0

    def poor(self) -> bool:
        return self.checked >= int(self.f["complete_sample"]) and self.rate() < float(self.f["min_complete_rate"])

    def worst(self) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(self.missing.items(), key=lambda kv: -kv[1])[:3])

    def set_aside(self, alloc) -> None:
        self.save()
        note = (f"set aside: {self.complete}/{self.checked} pages complete; missing {self.worst()}")[:500]
        save_row(self.w.db, self.dom, incomplete_at=datetime.now().isoformat(timespec="seconds"), note=note)
        alloc.mark(self.dom, "incomplete")
        log.info("[%s] %s - its share goes to the other sites (re-tried at the next probe)", self.dom, note)


def usable_record(rec: dict | None) -> bool:
    """Enough to be a product in Stock: a title and a price or a photo (brand is resolved at push)."""
    return bool(rec and rec.get("title") and (rec.get("price") not in (None, "") or rec.get("images")))


# ---------------------------------------------------------------------------
# Probe: how to read a site
# ---------------------------------------------------------------------------
def _get(w, url, as_bytes=False, sleep=True):
    """A polite request through the Guard (pace, daily cap, cooldown). Robots.txt is checked by the caller."""
    w.guard.before(url, sleep=sleep)
    return w.http.get_bytes(url) if as_bytes else w.http.get(url)


def probe_site(w, site: dict, f: dict, use_browser: bool = False, sem=None) -> dict:
    """-> {strategy, tier, sitemaps, note}. Costs ~5-30 requests to the site."""
    home, dom, key = site["home"], site["domain"], site["key"]
    out = {"strategy": "none", "tier": "http", "sitemaps": [], "note": ""}
    ov = site_override(f, dom)
    if key == "ebay":
        e = w.cfg.get("ebay") or {}
        ok = bool(e.get("client_id") and e.get("client_secret"))
        return {**out, "strategy": "ebay_api" if ok else "none",
                "note": "official eBay API" if ok else "eBay needs ebay.client_id/client_secret (developer.ebay.com)"}
    notes = []
    try:
        st, txt = _get(w, home)
        home_block = looks_blocked(st, txt)
    except DomainBlocked as e:
        return {**out, "note": f"cooling down: {e}"}
    except Exception as e:  # noqa: BLE001
        st, txt, home_block = 0, "", f"home page error: {str(e)[:80]}"
    notes.append(f"home HTTP {st}" + (f" ({home_block})" if home_block else ""))

    if not home_block and Shopify.detect(w, home):
        return {**out, "strategy": "shopify", "note": "Shopify /products.json"}

    # sitemaps
    try:
        rst, robots = w.http.get(f"{urlparse(home).scheme}://{urlparse(home).netloc}/robots.txt")
        robots = robots if rst == 200 else ""
    except Exception:  # noqa: BLE001
        robots = ""
    todo = sm.find_sitemaps(robots, home)
    product_maps, sample, fetched, seen = [], [], 0, set()
    while todo and fetched < 25 and (not product_maps or len(sample) < 3):
        u = todo.pop(0)
        if u in seen:
            continue
        seen.add(u)
        try:
            sst, body = _get(w, u, as_bytes=True)
            fetched += 1
        except DomainBlocked as e:
            notes.append(f"sitemap: {e}")
            break
        except Exception:  # noqa: BLE001
            continue
        if sst != 200:
            continue
        kind, entries = sm.parse(sm.decode(body))
        if kind == "index":
            named = sm.product_sitemaps(entries)
            if named:
                product_maps.extend(x for x in named if x not in product_maps)
                todo = named[:3] + todo                       # read one to sample product URLs
            else:
                todo.extend(sm.other_sitemaps(entries)[:8])
        elif kind == "urlset":
            urls = [x for x, _ in entries]
            named = u in product_maps
            prods = [x for x in urls if sm.is_product_url(x, home, named)]
            if named or (urls and len(prods) / len(urls) >= 0.3):
                if u not in product_maps:
                    product_maps.append(u)
                sample.extend(random.sample(prods, min(3, len(prods))))
    product_maps = sm.one_locale(product_maps, site.get("markets"))
    out["sitemaps"] = product_maps
    notes.append(f"{len(product_maps)} product sitemap(s)" if product_maps else "no product sitemap")

    # product pages: HTTP first
    g = FleetGeneric(w, {"name": job_of(site), "site": home, "category": ""}, Lease(sem, w.browser, 1))
    http_ok = http_challenged = 0
    for u in sample[:3]:
        try:
            rec = g._http_product(u)
            if usable_record(rec):
                http_ok += 1
        except HttpChallenge:
            http_challenged += 1
            break
        except (DomainBlocked, PermissionError) as e:
            notes.append(str(e)[:80])
            break
        except Exception:  # noqa: BLE001
            pass
    tier = "http"
    if sample and not http_ok:
        tier = "browser"
        if use_browser:
            try:
                rec = g._browser_product(sample[0])
                notes.append("browser reads product pages" if usable_record(rec) else "browser: no product data")
                if not usable_record(rec):
                    tier = "none"
            except BrowserBusy:
                notes.append("browser not tested (no free slot)")
            except Exception as e:  # noqa: BLE001
                notes.append(f"browser: {str(e)[:60]}")
                tier = "none"
            finally:
                g.lease.release()
        notes.append("HTTP challenged" if http_challenged else "no JSON-LD product over HTTP")
    elif sample:
        notes.append(f"HTTP+JSON-LD ok ({http_ok}/{min(3, len(sample))})")

    has_search = bool(cs.find_config(urlparse(home).netloc)) or site.get("marketplace")
    if product_maps and tier != "none":
        out.update(strategy="sitemap", tier=tier)
    elif has_search:
        out.update(strategy="search", tier="http" if http_ok else "browser")
        notes.append("on-site search")
    out["strategy"] = ov.get("strategy") or out["strategy"]
    out["tier"] = ov.get("tier") or out["tier"]
    out["note"] = "; ".join(notes)[:500]
    return out


def probe(ctx, sites: list[dict], use_browser=False, force=False, threads=16) -> list[dict]:
    f = fleet_cfg(ctx.cfg)
    rows = load_rows(ctx.db)
    todo = [s for s in sites if force or needs_probe(rows.get(s["domain"]), f)]
    # a site pausing after a block keeps what it was probed as; probing it now would only see the pause
    cooling = [s for s in todo if (rows.get(s["domain"]) or {}).get("strategy") and ctx.guard.cooldown_left(s["domain"])]
    if cooling:
        log.info("probe: %d site(s) cooling down keep their strategy: %s", len(cooling),
                 ", ".join(s["domain"] for s in cooling))
        todo = [s for s in todo if s not in cooling]
    sem = threading.BoundedSemaphore(max(1, int(f["browser_slots"]))) if use_browser else None
    if use_browser and ctx.browser.mode == "xvfb":
        ctx.browser._ensure_display()
    results = []

    def one(site):
        w = ctx.worker()
        try:
            r = probe_site(w, site, f, use_browser, sem)
        except Exception as e:  # noqa: BLE001
            r = {"strategy": "none", "tier": "http", "sitemaps": [], "note": f"probe error: {str(e)[:120]}"}
        finally:
            w.browser.shutdown()
        save_row(w.db, site["domain"], key=site["key"], name=site["name"], home=site["home"],
                 strategy=r["strategy"], tier=r["tier"], sitemaps=r["sitemaps"], note=r["note"],
                 probed_at=datetime.now().isoformat(timespec="seconds"),
                 checked=0, complete=0, missing={}, incomplete_at=None)
        w.db.update_domain(site["domain"], tier=r["tier"])
        # a new probe starts discovery afresh: sitemap cursors and still-queued URLs came from the old choice
        w.db.x("DELETE FROM sitemap_files WHERE domain=?", (site["domain"],))
        w.db.x("DELETE FROM queue WHERE job=? AND status='pending'", (job_of(site),))
        w.db.c.close()
        log.info("probe %-28s %-8s %-7s %s", site["domain"][:28], r["strategy"], r["tier"], r["note"][:150])
        return {**site, **r}

    if todo:
        log.info("probing %d sites (%d threads)%s", len(todo), threads, " - with browser" if use_browser else "")
        with ThreadPoolExecutor(max_workers=max(1, min(threads, len(todo))), thread_name_prefix="probe") as ex:
            results = list(ex.map(one, todo))
    return results


# ---------------------------------------------------------------------------
# The day's target split across the sites
# ---------------------------------------------------------------------------
class Allocator:
    """Water-filling: the remaining target is shared by weight among the sites still able to give; a site at
    its cap gives its excess to the others. Refreshed from the DB every `every` seconds."""

    def __init__(self, cfg: dict, db_factory, sites: list[dict], every: float = 120):
        self.f = fleet_cfg(cfg)
        self.db_factory, self.sites, self.every = db_factory, sites, every
        self.lock = threading.Lock()
        self.q: dict[str, int] = {}
        self.state: dict[str, str] = {}            # domain -> active | exhausted | blocked | off
        self.day = None
        self.at = 0.0
        self.done: dict[str, int] = {}

    def weight(self, s: dict, row: dict) -> float:
        ov = site_override(self.f, s["domain"])
        if "weight" in ov:
            return float(ov["weight"])
        w = float(self.f["weights"].get(row.get("strategy") or "none", 0))
        return w / 2 if row.get("tier") == "browser" else w

    def cap(self, s: dict, row: dict) -> int:
        ov = site_override(self.f, s["domain"])
        if ov.get("per_day"):
            return int(ov["per_day"])
        return int(self.f["per_site_max_browser"] if row.get("tier") == "browser" else self.f["per_site_max"])

    def mark(self, domain: str, state: str):
        with self.lock:
            self.state[domain] = state
            self.at = 0                               # recompute at the next call

    def quota(self, domain: str) -> int:
        with self.lock:
            if self.day != today():
                self.day, self.state, self.at = today(), {}, 0
            if time.time() - self.at > self.every:
                self._compute()
            return self.q.get(domain, 0)

    def _compute(self):
        db = self.db_factory()
        try:
            rows = load_rows(db)
            done = {r[0]: r[1] for r in db.x("SELECT job, COUNT(*) FROM products WHERE day=? AND job LIKE 'fleet:%' "
                                             "GROUP BY job", (today(),))}
            target = int(self.f["target_per_day"])
            info = []
            for s in self.sites:
                row = rows.get(s["domain"]) or {}
                d = int(done.get(job_of(s), 0))
                st = "incomplete" if row.get("incomplete_at") else self.state.get(s["domain"], "active")
                w = self.weight(s, row) if st == "active" else 0
                info.append([s, d, w, self.cap(s, row)])
            q = {s["domain"]: d for s, d, _w, _c in info}
            remaining = max(0, target - sum(d for _s, d, _w, _c in info))
            open_ = [i for i in info if i[2] > 0 and i[1] < i[3]]
            while remaining > 0 and open_:
                W = sum(i[2] for i in open_)
                spill, nxt = 0.0, []
                for s, d, w, c in open_:
                    share = remaining * w / W
                    room = c - q[s["domain"]]
                    take = min(share, room)
                    q[s["domain"]] += take
                    spill += share - take
                    if q[s["domain"]] < c - 0.5:
                        nxt.append([s, d, w, c])
                if spill < 1 or len(nxt) == len(open_):
                    break
                remaining, open_ = spill, nxt
            self.q = {k: int(round(v)) for k, v in q.items()}
            self.done = {s["domain"]: d for s, d, _w, _c in info}
            for s in self.sites:
                save_row(db, s["domain"], quota=self.q.get(s["domain"], 0), quota_day=today(),
                         state=self.state.get(s["domain"], "active"), state_day=today())
            self.at = time.time()
        finally:
            db.c.close()

    def total(self) -> tuple[int, int]:
        return sum(self.q.values()), sum(self.done.values())


# ---------------------------------------------------------------------------
# Discovery per strategy
# ---------------------------------------------------------------------------
def refill_from_sitemaps(w, site: dict, row: dict, need: int) -> int:
    """Queue up to `need` new product URLs from the site's product sitemaps, resuming where the last read
    stopped. -> URLs queued. 0 = the sitemaps are read through for this cycle."""
    dom, home, job = site["domain"], site["home"], job_of(site)
    maps = json.loads(row.get("sitemaps") or "[]")
    db = w.db
    for u in maps:
        db.x("INSERT OR IGNORE INTO sitemap_files(domain, url, named, cycle_day) VALUES (?,?,?,?)",
             (dom, u, int(sm.is_named_product_sitemap(u)), today()))
    added, reads = 0, 0
    while added < need and reads < 6:
        f = db.x("SELECT * FROM sitemap_files WHERE domain=? AND done=0 ORDER BY rowid LIMIT 1", (dom,)).fetchone()
        if not f:
            if not db.x("SELECT 1 FROM sitemap_files WHERE domain=? LIMIT 1", (dom,)).fetchone():
                break
            # read through: start the next cycle only on a later day (new products appear in the meantime)
            last = db.x("SELECT MAX(cycle_day) FROM sitemap_files WHERE domain=?", (dom,)).fetchone()[0]
            if last and last >= today():
                break
            db.x("UPDATE sitemap_files SET done=0, pos=0, cycle_day=? WHERE domain=?", (today(), dom))
            continue
        f = dict(f)
        reads += 1
        try:
            st, body = _get(w, f["url"], as_bytes=True)
        except DomainBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("[%s] sitemap %s: %s", dom, f["url"][-60:], str(e)[:80])
            db.x("UPDATE sitemap_files SET done=1, read_at=? WHERE domain=? AND url=?", (now(), dom, f["url"]))
            continue
        if st != 200:
            db.x("UPDATE sitemap_files SET done=1, read_at=? WHERE domain=? AND url=?", (now(), dom, f["url"]))
            continue
        kind, entries = sm.parse(sm.decode(body))
        if kind == "index":
            kids = sm.one_locale(sm.product_sitemaps(entries) or sm.other_sitemaps(entries), site.get("markets"))
            named = 1 if sm.product_sitemaps(entries) else 0
            db.c.executemany("INSERT OR IGNORE INTO sitemap_files(domain, url, named, cycle_day) VALUES (?,?,?,?)",
                             [(dom, k, named, today()) for k in kids])
            db.c.commit()
            db.x("UPDATE sitemap_files SET done=1, total=?, read_at=? WHERE domain=? AND url=?",
                 (len(kids), now(), dom, f["url"]))
            continue
        urls = [x for x, _ in entries]
        pos = int(f["pos"] or 0)
        batch, i = [], pos
        while i < len(urls) and len(batch) < max(need - added, 0) * 2 + 50:
            if sm.is_product_url(urls[i], home, bool(f["named"])):
                batch.append(urls[i].split("#")[0])
            i += 1
        added += db.enqueue_many(batch, job, site["key"])
        db.x("UPDATE sitemap_files SET pos=?, total=?, done=?, read_at=? WHERE domain=? AND url=?",
             (i, len(urls), 1 if i >= len(urls) else 0, now(), dom, f["url"]))
    return added


def refill_from_search(w, gen: FleetGeneric, site: dict, row: dict, f: dict, need: int) -> int:
    terms = f["search_terms"]
    i = int(row.get("cursor") or 0) % len(terms)
    gen.job["category"] = terms[i]
    save_row(w.db, site["domain"], cursor=str(i + 1))
    row["cursor"] = str(i + 1)
    before = w.db.pending_count(job_of(site))
    gen.discover(min(need, 60))
    return w.db.pending_count(job_of(site)) - before


class PlatformGate:
    """One pace for every store on a shared platform. Shopify's edge sees all its stores as one host: 17 stores
    read at once from one IP were all refused (HTTP 403) on their second page (30 Nov 2026)."""

    def __init__(self):
        self.lock, self.last = threading.Lock(), {}

    def wait(self, platform: str, gap: float, stop: threading.Event | None = None):
        while True:
            with self.lock:
                left = self.last.get(platform, 0) + gap - time.time()
                if left <= 0:
                    self.last[platform] = time.time()
                    return
            if stop is not None and stop.wait(min(left, 5)):
                return
            if stop is None:
                time.sleep(min(left, 5))


PLATFORMS = PlatformGate()


def shopify_step(w, site: dict, row: dict, room: int, gap: float = 20, stop=None,
                 comp: "Completeness | None" = None, require=None) -> tuple[int, bool]:
    """One /products.json page -> new complete products saved. -> (saved, catalogue read through)."""
    sh = Shopify(w, {"name": job_of(site), "site": site["home"], "category": ""})
    stopped = lambda: stop is not None and stop.is_set()               # noqa: E731
    # the gate returns at once when the run stops: without this check every store's thread sent its page in the
    # same second (30 Nov 2026 server run: ~130 stores, ~30k products in the 2 minutes after --hours was reached)
    PLATFORMS.wait("shopify", gap, stop)
    if stopped():
        return 0, False
    if "_cur" not in row:
        try:
            st, txt = sh.http(sh.site + "/")
            m = (re.search(r'Shopify\.currency\s*=\s*\{"active":"([A-Z]{3})"', txt)
                 or re.search(r'"currency(?:Code)?":"([A-Z]{3})"', txt))
            row["_cur"] = m.group(1) if m else None
        except (DomainBlocked, PermissionError):
            raise
        except Exception:  # noqa: BLE001
            row["_cur"] = None
        PLATFORMS.wait("shopify", gap, stop)                     # the page request is a second one
        if stopped():
            return 0, False
    page = int(row.get("cursor") or 1)
    st, txt = sh.http(f"{sh.site}/products.json?limit=250&page={page}", expect_json=True)
    prods = (json.loads(txt) or {}).get("products", []) if st == 200 else []
    if not prods:
        save_row(w.db, site["domain"], cursor="1")
        row["cursor"] = "1"
        return 0, True
    saved = 0
    for p in prods:
        if saved >= room:
            break
        url = f"{sh.site}/products/{p['handle']}"
        if w.db.known(url):
            continue
        rec = sh._record(p, url, row["_cur"])
        miss = missing_fields(rec, require) if require else []
        if comp is not None:
            comp.add(miss)
        if miss:
            continue
        save_fleet_product(w, site, rec, "shopify")
        saved += 1
    save_row(w.db, site["domain"], cursor=str(page + 1))
    row["cursor"] = str(page + 1)
    return saved, False


def ebay_step(w, site: dict, row: dict, f: dict, room: int) -> int:
    from .adapters import EbayApi
    terms = f["search_terms"]
    i = int(row.get("cursor") or 0) % len(terms)
    save_row(w.db, site["domain"], cursor=str(i + 1))
    row["cursor"] = str(i + 1)
    ad = EbayApi(w, {"name": job_of(site), "site": site["home"], "category": terms[i]})
    n = 0
    for rec in ad.discover(min(room, 50)):
        save_fleet_product(w, site, rec, "ebay_api")
        n += 1
    return n


def save_fleet_product(w, site: dict, rec: dict, src: str) -> None:
    """Image URLs only (never downloaded), deduplicated; tagged with the Stock source it belongs to."""
    rec["images"] = ps.dedupe_images([u for u in (rec.get("images") or [])
                                      if isinstance(u, str) and u.startswith(("http://", "https://"))])
    rec.pop("image_files", None)
    rec["stock_source"] = {"key": site["key"], "name": site["name"]}
    if site.get("marketplace"):
        rec["stock_resale"] = True
    w.db.save_product(rec, job_of(site), src)


def to_browser(w, f: dict, dom: str) -> None:
    """This site's product pages need Chrome from now on: its tier and its slower pace."""
    save_row(w.db, dom, tier="browser")
    w.db.update_domain(dom, tier="browser")
    pace = {**f["browser_pace"], **(w.guard.site.get(dom) or {})}
    pace.update({k: v for k, v in f["browser_pace"].items()})
    w.guard.site[dom] = pace


# ---------------------------------------------------------------------------
# One site's thread
# ---------------------------------------------------------------------------
class Pace:
    """Spread a site's remaining share over the rest of the day (never faster than the Guard allows)."""

    def __init__(self, spread: bool):
        self.spread, self.last = spread, 0.0

    def wait(self, remaining: int, stop: threading.Event):
        if not self.spread or remaining <= 0:
            return
        end = datetime.combine(date.today() + timedelta(days=1), datetime.min.time())
        left = (end - datetime.now()).total_seconds()
        # finish ~an hour before midnight so a slow site still makes its share
        interval = max(0.0, (left - 3600) / remaining)
        gap = interval - (time.time() - self.last)
        if gap > 0:
            stop.wait(min(gap, 600))
        self.last = time.time()


def site_loop(ctx, site: dict, alloc: Allocator, sem, stop: threading.Event) -> int:
    f = fleet_cfg(ctx.cfg)
    w = ctx.worker()
    dom, job = site["domain"], job_of(site)
    lease = Lease(sem, w.browser, int(f["browser_batch"]))
    gen = FleetGeneric(w, {"name": job, "site": site["home"], "category": ""}, lease)
    pace = Pace(bool(f["spread"]))
    saved_total, misses, oks, errors = 0, 0, 0, 0
    comp = Completeness(w, dom, load_rows(w.db).get(dom) or {}, f)
    require = list(f["require"] or [])
    try:
        while not stop.is_set():
            if require and comp.poor():
                comp.set_aside(alloc)
                return saved_total
            q = None
            row = load_rows(w.db).get(dom) or {}
            strategy, tier = row.get("strategy") or "none", row.get("tier") or "http"
            if strategy == "none":
                alloc.mark(dom, "off")
                return saved_total
            quota, done = alloc.quota(dom), w.db.count_today(job)
            if done >= quota:
                lease.release()
                stop.wait(300)
                continue
            left = w.guard.cooldown_left(dom)
            if left or not w.guard.usable(dom):
                alloc.mark(dom, "blocked")
                lease.release()
                stop.wait(min(max(left, 900), 3600))
                if not w.guard.cooldown_left(dom):
                    alloc.mark(dom, "active")
                continue
            try:
                if strategy == "shopify":
                    pace.wait(-(-(quota - done) // 250), stop)          # spread the pages, not the products
                    if stop.is_set():
                        break
                    n, through = shopify_step(w, site, row, quota - done, float(f["shopify_gap_seconds"]), stop,
                                              comp, require)
                    saved_total += n
                    if through and n == 0 and w.db.count_today(job) == done:
                        alloc.mark(dom, "exhausted")
                        stop.wait(3600)
                        alloc.mark(dom, "active")
                    continue
                if strategy == "ebay_api":
                    saved_total += ebay_step(w, site, row, f, quota - done)
                    continue
                # sitemap / search: keep the queue filled, read one product page
                need = min(int(f["queue_ahead"]), quota - done)
                if w.db.pending_count(job) < max(20, need // 10):
                    got = (refill_from_sitemaps(w, site, row, need) if strategy == "sitemap"
                           else refill_from_search(w, gen, site, row, f, need))
                    files_left = strategy == "sitemap" and w.db.x(
                        "SELECT 1 FROM sitemap_files WHERE domain=? AND done=0 LIMIT 1", (dom,)).fetchone()
                    if not got and not files_left and not w.db.pending_count(job):
                        alloc.mark(dom, "exhausted")
                        log.info("[%s] no new product URLs for now (%s) - %d today", dom, strategy, done)
                        lease.release()
                        stop.wait(3600)
                        alloc.mark(dom, "active")
                        continue
                q = w.db.pending(job, 1)
                if not q:
                    continue
                q = q[0]
                pace.wait(quota - done, stop)
                if stop.is_set():
                    break
                if not w.guard.allowed(q["url"]):
                    w.db.x("UPDATE queue SET status='skipped', updated_at=? WHERE url=?", (now(), q["url"]))
                    continue
                rec, src = None, tier
                if tier == "http":
                    try:
                        rec = gen._http_product(q["url"])
                    except HttpChallenge as e:
                        log.info("[%s] HTTP is challenged (%s) -> product pages through the browser", dom, e)
                        to_browser(w, f, dom)
                        alloc.mark(dom, "active")
                        continue
                else:
                    try:
                        rec = gen._browser_product(q["url"])
                    except BrowserBusy:
                        stop.wait(30)
                        continue
                errors = 0
                if usable_record(rec):
                    one_size_default(rec)
                miss = missing_fields(rec, require) if (require and usable_record(rec)) else []
                if usable_record(rec):
                    comp.add(miss)
                if usable_record(rec) and miss:
                    # a product page, but not complete (no size, no price ...): not counted, not sent
                    oks += 1
                    w.db.x("UPDATE queue SET status='skipped', attempts=attempts+1, updated_at=? WHERE url=?",
                           (now(), q["url"]))
                elif usable_record(rec):
                    rec["url"] = q["url"]
                    save_fleet_product(w, site, rec, src)
                    saved_total += 1
                    oks += 1
                    if saved_total % 100 == 0:
                        log.info("[%s] %d today (share %d) via %s/%s", dom, done + 1, quota, strategy, tier)
                else:
                    misses += 1
                    w.db.x("UPDATE queue SET status='skipped', attempts=attempts+1, updated_at=? WHERE url=?",
                           (now(), q["url"]))
                    # HTTP keeps finding no product data -> these pages need the browser
                    if tier == "http" and misses >= 20 and misses > 3 * oks:
                        log.info("[%s] %d of %d pages had no product data over HTTP -> browser", dom, misses,
                                 misses + oks)
                        save_row(w.db, dom, http_ok=oks, http_miss=misses)
                        to_browser(w, f, dom)
                        misses = oks = 0
            except DomainBlocked as e:
                log.warning("[%s] %s", dom, e)
                alloc.mark(dom, "blocked")
                lease.release()
            except PermissionError as e:
                log.info("[%s] %s", dom, e)
                if strategy == "search":
                    stop.wait(60)
            except BrowserBusy:
                stop.wait(30)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] %s: %s", dom, type(e).__name__, str(e)[:160])
                if q:
                    w.db.mark(q["url"], "pending")
                errors += 1                      # back off: 5 s, 10 s ... up to 30 min (a broken Chrome, a dead site)
                stop.wait(min(1800, 5 * 2 ** min(errors - 1, 9)))
    finally:
        try:
            comp.save()
        except Exception:  # noqa: BLE001
            pass
        lease.release()
        w.browser.shutdown()
        w.db.c.close()
    return saved_total


# ---------------------------------------------------------------------------
# Background: push to Stock, prune
# ---------------------------------------------------------------------------
class BrandCache:
    def __init__(self, ttl=3600):
        self.ttl, self.at, self.v = ttl, 0.0, None

    def __call__(self, scfg):
        if self.v is None or time.time() - self.at > self.ttl:
            self.v, self.at = stock_push.load_brands(scfg), time.time()
        return self.v


def pusher(ctx, stop: threading.Event, every: float):
    scfg = stock_push.stock_cfg(ctx.cfg)
    if not scfg["api_key"] or not scfg["auto_push"]:
        log.warning("fleet: %s - products stay local (harvester.py push sends them later)",
                    "STOCK_API_KEY not set" if not scfg["api_key"] else "stock.auto_push is off")
        return
    w = ctx.worker()
    brands = BrandCache()
    try:
        while not stop.wait(every):
            try:
                r = stock_push.push(w.db, ctx.cfg, brand_loader=brands)
                if r["products"]:
                    log.info("stock push: %d products - created %d, updated %d, refused %d, not sendable %d%s",
                             r["products"], r["created"], r["updated"], r["failed"], r["skipped"],
                             f" - errors: {'; '.join(r['errors'])[:300]}" if r["errors"] else "")
            except Exception as e:  # noqa: BLE001
                log.warning("stock push failed: %s", e)
    finally:
        w.db.c.close()


def prune(db, keep_days: int, refresh_days: int, refresh_days_shopify: int | None = None) -> int:
    """Product data that reached Stock (or was refused) more than keep_days ago -> only its URL in `seen`."""
    stock_push.ensure_table(db)
    cut = (date.today() - timedelta(days=keep_days)).isoformat()
    urls = [r[0] for r in db.x(
        "SELECT p.url FROM products p JOIN stock_push s ON s.url = p.url "
        "WHERE p.job LIKE 'fleet:%' AND p.day < ? AND s.scraped_at >= p.scraped_at", (cut,))]
    for i in range(0, len(urls), 500):
        part = urls[i:i + 500]
        marks = ",".join("?" * len(part))
        with db.lock:
            db.c.execute(f"INSERT OR IGNORE INTO seen(url, day, job) SELECT url, day, job FROM products "
                         f"WHERE url IN ({marks})", part)
            db.c.execute(f"DELETE FROM products WHERE url IN ({marks})", part)
            db.c.execute(f"DELETE FROM stock_push WHERE url IN ({marks})", part)
            db.c.execute(f"DELETE FROM queue WHERE url IN ({marks})", part)
            db.c.commit()
    old = (date.today() - timedelta(days=refresh_days)).isoformat()
    db.x("DELETE FROM seen WHERE day < ?", (old,))
    if refresh_days_shopify:
        # a Shopify catalogue costs 1 request per 250 products: read again sooner, for fresh prices and sizes
        sold = (date.today() - timedelta(days=refresh_days_shopify)).isoformat()
        jobs = [f"fleet:{r['key']}" for r in db.x("SELECT key FROM sites WHERE strategy='shopify'")]
        for i in range(0, len(jobs), 400):
            part = jobs[i:i + 400]
            db.x(f"DELETE FROM seen WHERE day < ? AND job IN ({','.join('?' * len(part))})", (sold, *part))
    db.x("DELETE FROM queue WHERE status='skipped' AND updated_at < ?", (old,))
    return len(urls)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------
def resolve_sites(ctx, include_disabled=None, only=None) -> list[dict]:
    f = fleet_cfg(ctx.cfg)
    items, origin = S.load(ctx.cfg)
    inc = f["include_disabled"] if include_disabled is None else include_disabled
    skip = list(f["skip"])
    if f["skip_stock_auto_scrapers"]:
        auto, where = S.auto_scraper_domains(ctx.cfg)
        skip += sorted(auto)
        log.info("Stock auto scrapers (%s) run %d sites - the fleet leaves them alone", where, len(auto))
    sites, skipped = S.sites(items, inc, only or f["only"], skip)
    log.info("Stock sources (%s): %d rows -> %d sites to harvest, %d not (%s)", origin, len(items), len(sites),
             len(skipped), ", ".join(f"{k} {v}" for k, v in _count(w for _s, w in skipped).items()))
    found = found_stores(ctx, sites, only or f["only"], skip)
    if found:
        log.info("found stores: %d Shopify store(s) beyond Stock's register", len(found))
    return sites + found


def register_domains(sites: list[dict]) -> set[str]:
    return {s["domain"] for s in sites if not s.get("found")}


def found_stores(ctx, sites: list[dict], only=None, skip=None) -> list[dict]:
    """Shopify stores `grow` found (table found_sites), minus Stock's own sites and fleet.skip."""
    reg = register_domains(sites)
    only_l = {str(x).lower().removeprefix("www.") for x in only or []}
    skip_l = {str(x).lower().removeprefix("www.") for x in skip or []}
    out = []
    for s in G.found_sites(ctx.db, reg):
        if (only_l and s["domain"] not in only_l and s["key"] not in only_l) or s["domain"] in skip_l:
            continue
        out.append(s)
    return out


def _count(it) -> dict:
    out: dict = {}
    for x in it:
        out[x] = out.get(x, 0) + 1
    return out


def run(ctx, hours: float | None = None, only=None, include_disabled=None, use_browser_probe=False) -> int:
    f = fleet_cfg(ctx.cfg)
    sites = resolve_sites(ctx, include_disabled, only)
    apply_site_settings(ctx.cfg, sites, load_rows(ctx.db))
    probe(ctx, sites, use_browser=use_browser_probe)
    rows = load_rows(ctx.db)
    apply_site_settings(ctx.cfg, sites, rows)         # again: the probe decided each site's tier
    live = [s for s in sites if (rows.get(s["domain"]) or {}).get("strategy") not in (None, "none")
            and not (rows.get(s["domain"]) or {}).get("incomplete_at")]
    aside = [s["domain"] for s in sites if (rows.get(s["domain"]) or {}).get("incomplete_at")]
    if aside:
        log.info("fleet: %d site(s) set aside for incomplete products until their next probe: %s", len(aside),
                 ", ".join(aside[:20]) + (" ..." if len(aside) > 20 else ""))
    by = _count(f"{rows[s['domain']]['strategy']}/{rows[s['domain']]['tier']}" for s in live)
    log.info("fleet: %d of %d sites harvestable %s - target %d/day, %d Chrome slot(s)", len(live), len(sites),
             json.dumps(by), int(f["target_per_day"]), int(f["browser_slots"]))
    if not live:
        return 0
    if ctx.browser.mode == "xvfb" and any(rows[s["domain"]]["tier"] == "browser" for s in live):
        ctx.browser._ensure_display()

    stop = threading.Event()
    dbp = os.path.join(ctx.cfg["storage"]["dir"], "harvester.db")
    alloc = Allocator(ctx.cfg, lambda: DB(dbp), live)
    sem = threading.BoundedSemaphore(max(1, int(f["browser_slots"])))
    threads = [threading.Thread(target=_guarded, args=(site_loop, ctx, s, alloc, sem, stop),
                                name=s["domain"][:10], daemon=True) for s in live]
    bg = [threading.Thread(target=pusher, args=(ctx, stop, float(f["push_every_seconds"])), name="push", daemon=True)]
    if f["grow"] and not (only or f["only"]):
        bg.append(threading.Thread(target=_guarded_grow, args=(ctx, sites, alloc, sem, stop, threads, f),
                                   name="grow", daemon=True))
    for t in threads + bg:
        t.start()
        time.sleep(0.2)                                  # stagger the first requests
    t0, last_prune = time.time(), 0.0
    try:
        while any(t.is_alive() for t in threads):
            if hours and time.time() - t0 > hours * 3600:
                log.info("fleet: --hours %g reached - stopping", hours)
                break
            if time.time() - last_prune > 6 * 3600:
                n = prune(ctx.db, int(f["keep_days"]), int(f["refresh_days"]), int(f["refresh_days_shopify"] or 0))
                if n:
                    log.info("fleet: pruned %d stored products already in Stock (URLs kept in `seen`)", n)
                last_prune = time.time()
            stop.wait(300)
            q, d = alloc.total()
            st = _count(alloc.state.get(s["domain"], "active") for s in live)
            rate = d / max(1e-6, (time.time() - t0) / 3600)
            log.info("fleet: today %d / %d planned (target %d) - %.0f/h this session - sites %s", d, q,
                     int(f["target_per_day"]), rate, json.dumps(st))
    except KeyboardInterrupt:
        log.info("fleet: interrupted - stopping")
    finally:
        stop.set()
        for t in threads + bg:
            t.join(timeout=90)
        ctx.browser.shutdown()
    try:
        scfg = stock_push.stock_cfg(ctx.cfg)
        r = stock_push.push(ctx.db, ctx.cfg) if scfg["api_key"] and scfg["auto_push"] else None
        if r:
            log.info("stock push (final): %d products, created %d, updated %d, refused %d", r["products"],
                     r["created"], r["updated"], r["failed"])
    except Exception as e:  # noqa: BLE001
        log.warning("final stock push failed: %s", e)
    return 0


def grower(ctx, sites: list[dict], alloc: Allocator, sem, stop: threading.Event, threads: list, f: dict):
    """Once a day: check new candidate stores; each Shopify store found is probed and harvested at once."""
    reg = register_domains(sites)
    while not stop.is_set():
        r = G.grow(ctx, reg, int(f["grow_per_day"]), max(2.0, float(f["shopify_gap_seconds"]) / 4), stop,
                   gate=PLATFORMS)
        if r["found"] and not stop.is_set():
            new = [s for s in found_stores(ctx, sites, None, f["skip"]) if s["domain"] in set(r["found"])]
            probe(ctx, new)
            rows = load_rows(ctx.db)
            new = [s for s in new if (rows.get(s["domain"]) or {}).get("strategy") not in (None, "none")]
            apply_site_settings(ctx.cfg, new, rows)
            with alloc.lock:
                alloc.sites.extend(new)
                alloc.at = 0
            for s in new:
                t = threading.Thread(target=_guarded, args=(site_loop, ctx, s, alloc, sem, stop),
                                     name=s["domain"][:10], daemon=True)
                threads.append(t)
                t.start()
            log.info("grow: %d new store(s) harvesting now (checked %d candidates)", len(new), r["checked"])
        stop.wait(24 * 3600)


def _guarded_grow(*a):
    try:
        grower(*a)
    except Exception as e:  # noqa: BLE001
        log.error("grow stopped: %s", e)


def _guarded(fn, ctx, site, *a):
    try:
        n = fn(ctx, site, *a)
        log.info("[%s] thread ended (%d products this session)", site["domain"], n)
    except Exception as e:  # noqa: BLE001
        log.error("[%s] thread stopped: %s", site["domain"], e)


def status_rows(db) -> list[dict]:
    rows = load_rows(db)
    done = {r[0]: r[1] for r in db.x("SELECT job, COUNT(*) FROM products WHERE day=? AND job LIKE 'fleet:%' "
                                     "GROUP BY job", (today(),))}
    pend = {r[0]: r[1] for r in db.x("SELECT job, COUNT(*) FROM queue WHERE status='pending' AND job LIKE 'fleet:%' "
                                     "GROUP BY job")}
    out = []
    for d, r in sorted(rows.items()):
        j = f"fleet:{r.get('key')}"
        out.append({**r, "today": done.get(j, 0), "queued": pend.get(j, 0)})
    return out

