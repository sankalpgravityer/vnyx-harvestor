"""More Shopify stores for the fleet, found without a search engine (1 Dec 2026).

A Shopify store's /products.json gives every product complete: name, price, every size, all photos and the
description, 250 products per request. That makes Shopify stores the fleet's main source for 100k complete
products a day. Stock's register has 17 of them; this module finds more:

  * the seed list sources/seed-shops.txt (one domain per line; fashion / footwear / outdoor brands and shops);
  * the brands that the stores already harvested sell (Shopify's `vendor`): many brands run their own Shopify
    store at <brand>.com / .co.uk / .de / .nl ... - each guess costs one request and is kept only when that
    domain really answers /products.json with products.

Checked domains are stored in table `found_sites` (status shopify | not_shopify | error) and never checked twice
(an `error` again after 30 days). Stores found are harvested like Stock's own sites; their products go to Stock
under the store's own source.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from datetime import datetime, timedelta

from .db import now

log = logging.getLogger("harvester")

SEEDS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sources", "seed-shops.txt")
GUESS_TLDS = ["com", "co.uk", "de", "nl", "eu", "dk", "se", "fr", "it"]
# vendors that are not a brand with its own store
NOT_BRANDS = re.compile(r"^(?:unknown|default|vendor|none|n/?a|other|misc|various|gift ?cards?|shopify|"
                        r"test|sample|store|shop|my store|\d+)$", re.I)


def slugs(vendor: str) -> list[str]:
    """'Norse Projects' -> ['norseprojects', 'norse-projects']; 'A.P.C.' -> ['apc']."""
    v = unicodedata.normalize("NFKD", vendor or "").encode("ascii", "ignore").decode().lower().strip()
    v = re.sub(r"&", " and ", v)
    if not v or NOT_BRANDS.match(v) or len(v.split()) > 4 or len(v) > 40:
        return []
    joined = re.sub(r"[^a-z0-9]+", "", v)
    hyph = re.sub(r"[^a-z0-9]+", "-", v).strip("-")
    out = [x for x in dict.fromkeys([joined, hyph]) if 3 <= len(x) <= 40]
    return out


def seed_domains(path: str = SEEDS) -> list[str]:
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln.split("#", 1)[0].strip().lower() for ln in f]
    except OSError:
        return []
    return list(dict.fromkeys(d.removeprefix("https://").removeprefix("http://").removeprefix("www.").strip("/")
                              for d in lines if d))


def vendor_domains(db, tlds=None) -> list[str]:
    """Domain guesses for the brands harvested Shopify stores sell (most products first)."""
    rows = db.x("SELECT brand, COUNT(*) n FROM products WHERE source='shopify' AND brand IS NOT NULL "
                "GROUP BY lower(brand) ORDER BY n DESC").fetchall()
    out = []
    for r in rows:
        for sl in slugs(r[0]):
            out += [f"{sl}.{t}" for t in (tlds or GUESS_TLDS)]
    return list(dict.fromkeys(out))


def known(db) -> dict[str, dict]:
    return {r["domain"]: dict(r) for r in db.x("SELECT * FROM found_sites")}


def candidates(db, register_domains: set[str], tlds=None) -> list[tuple[str, str]]:
    """-> [(domain, origin)] not checked yet (or an error more than 30 days ago), seeds first."""
    k = known(db)
    old = (datetime.now() - timedelta(days=30)).isoformat()
    out = []
    for origin, doms in (("seed", seed_domains()), ("vendor", vendor_domains(db, tlds))):
        for d in doms:
            row = k.get(d)
            if d in register_domains or (row and not (row["status"] == "error" and (row["checked_at"] or "") < old)):
                continue
            out.append((d, origin))
    return list({d: (d, o) for d, o in reversed(out)}.values())[::-1]


def check(w, domain: str, gate=None, gap: float = 5.0, stop=None) -> dict:
    """One request: does https://<domain> answer /products.json with products?"""
    home = f"https://{domain}" if domain.count(".") >= 2 else f"https://www.{domain}"
    url = home + "/products.json?limit=1"
    if gate:
        gate.wait("shopify", gap, stop)
    try:
        if not w.guard.allowed(url):
            return {"status": "not_shopify", "home": home, "note": "robots.txt disallows /products.json"}
        st, txt = w.http.get(url)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "home": home, "note": f"{type(e).__name__}: {str(e)[:80]}"}
    if st == 200 and txt.lstrip().startswith("{"):
        try:
            prods = (json.loads(txt) or {}).get("products")
        except ValueError:
            prods = None
        if isinstance(prods, list) and prods:
            return {"status": "shopify", "home": home, "note": "Shopify /products.json"}
        if isinstance(prods, list):
            return {"status": "not_shopify", "home": home, "note": "Shopify, but no products listed"}
    return {"status": "not_shopify" if st and st < 500 else "error", "home": home, "note": f"HTTP {st}"}


def grow(ctx, register_domains: set[str], limit: int = 300, gap: float = 5.0, stop: threading.Event | None = None,
         gate=None, tlds=None) -> dict:
    """Check up to `limit` new candidate domains. -> {"checked": n, "found": [domains]}."""
    w = ctx.worker()
    found, n = [], 0
    try:
        todo = candidates(w.db, register_domains, tlds)[:limit]
        if todo:
            log.info("grow: checking %d candidate store(s) for a Shopify product feed", len(todo))
        for dom, origin in todo:
            if stop is not None and stop.is_set():
                break
            r = check(w, dom, gate, gap, stop)
            n += 1
            w.db.x("INSERT OR REPLACE INTO found_sites(domain, home, origin, status, note, checked_at) "
                   "VALUES (?,?,?,?,?,?)", (dom, r["home"], origin, r["status"], r["note"], now()))
            if r["status"] == "shopify":
                found.append(dom)
                log.info("grow: %s is a Shopify store (%s) - added to the fleet", dom, origin)
    finally:
        w.db.c.close()
    return {"checked": n, "found": found}


def found_sites(db, register_domains: set[str]) -> list[dict]:
    """Stores found, as fleet sites (the same shape sources.sites() gives)."""
    out = []
    for r in db.x("SELECT * FROM found_sites WHERE status='shopify' ORDER BY domain"):
        d = r["domain"]
        if d in register_domains:
            continue
        out.append({"key": f"site:{d}", "name": d, "home": r["home"], "domain": d, "kind": "shop",
                    "marketplace": False, "markets": [], "enabled": True, "gate": "not_reviewed", "found": True})
    return out
