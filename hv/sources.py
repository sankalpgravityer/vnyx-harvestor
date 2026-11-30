"""Stock's source register -> the websites the fleet harvests (30 Nov 2026).

Stock keeps one Source per website (stock-vnyx-api, table "Source"; ~150 rows). This module reads that list
and turns each row into a site to harvest:

  * from the Stock API (GET /sources with the harvester's API key) when Stock lets the key read it,
    else from the snapshot in sources/stock-sources.json (same shape; refresh it with `harvester.py sources --save`);
  * `site:<host>` rows -> https://<host>; the named marketplaces (vinted, zalando_nl, ...) -> their home page (HOMES);
  * not harvested: internal sources (VNYX, BOAS, CSV uploads, partner feeds), old `listing:` aliases of a site
    that has its own row, and - unless `include_disabled` - rows Stock has switched off (Source.enabled = false).

Every harvested product is sent to Stock under that row's own key, so it lands in the existing source
("site:miinto.nl", "vinted"), never in a new one.
"""
from __future__ import annotations

import json
import logging
import os
import re

import requests

log = logging.getLogger("harvester")

SNAPSHOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sources", "stock-sources.json")
# Stock's own auto scrapers (stock-vnyx-api src/services/auto-scrape, live since 26 Nov 2026) - the fleet leaves
# their sites alone so no site is scraped twice (two writers = duplicate products in the same source).
AUTO_SNAPSHOT = os.path.join(os.path.dirname(SNAPSHOT), "stock-auto-scrapers.json")

# Stock keys that are a website but not keyed by its host.
HOMES = {
    "vinted": "https://www.vinted.nl",
    "zalando_nl": "https://www.zalando.nl",
    "marktplaats": "https://www.marktplaats.nl",
    "kleinanzeigen": "https://www.kleinanzeigen.de",
    "ebay": "https://www.ebay.nl",
    "poshmark": "https://poshmark.com",
    "2dehands": "https://www.2dehands.be",
    "klekt": "https://www.klekt.com",
    "wallapop": "https://es.wallapop.com",
    "subito": "https://www.subito.it",
    "depop": "https://www.depop.com",
    "pangaia": "https://pangaia.com",
    "etsy": "https://www.etsy.com",
    "grailed": "https://www.grailed.com",
    "vestiaire": "https://www.vestiairecollective.com",
    "sellpy": "https://www.sellpy.nl",
    "decathlon_gb": "https://www.decathlon.co.uk",
    "stockx": "https://stockx.com",
    "mercari": "https://www.mercari.com",
    "therealreal": "https://www.therealreal.com",
    "thredup": "https://www.thredup.com",
    "tise": "https://tise.com",
}

# Rows that are not a website to crawl.
NOT_WEB_KINDS = {"internal", "brand_feed_partner"}
NOT_WEB_KEYS = {"vnyx", "local:vnyx-source", "boas_shopify", "brand_feed", "upload:product-upload"}
# Second-hand marketplaces: their price is an asking price (stock_push.RESALE_SITES decides the evidence type).
MARKETPLACE_KINDS = {"marketplace"}


def _lc(v) -> str:
    return str(v or "").strip().lower()


def load(cfg: dict, prefer_api: bool = True) -> tuple[list[dict], str]:
    """-> (Stock's source rows, where they came from: 'api' | 'snapshot')."""
    s = cfg.get("stock") or {}
    url = (s.get("url") or "https://api-stock.vnyx.ai").rstrip("/")
    key = (s.get("api_key") or "").strip()
    if prefer_api and key:
        try:
            r = requests.get(f"{url}/sources", headers={"x-api-key": key, "accept": "application/json"}, timeout=60)
            if r.status_code < 400:
                items = ((r.json() or {}).get("data") or {}).get("items") or []
                if items:
                    return items, "api"
            log.info("sources: Stock answered GET /sources with HTTP %s for the API key - using the snapshot",
                     r.status_code)
        except Exception as e:  # noqa: BLE001
            log.info("sources: Stock API not reachable (%s) - using the snapshot", e)
    path = (cfg.get("fleet") or {}).get("sources_file") or SNAPSHOT
    with open(path, encoding="utf-8") as f:
        return (json.load(f) or {}).get("items") or [], "snapshot"


def auto_scraper_domains(cfg: dict) -> tuple[set[str], str]:
    """Domains Stock's auto scrapers have switched on -> (domains, 'api' | 'snapshot')."""
    from .guard import domain_of
    s = cfg.get("stock") or {}
    url = (s.get("url") or "https://api-stock.vnyx.ai").rstrip("/")
    key = (s.get("api_key") or "").strip()
    items, origin = None, "snapshot"
    if key:
        try:
            r = requests.get(f"{url}/auto-scrapers", headers={"x-api-key": key, "accept": "application/json"},
                             timeout=60)
            if r.status_code < 400:
                items, origin = ((r.json() or {}).get("data") or {}).get("items") or [], "api"
            else:
                log.info("sources: Stock answered GET /auto-scrapers with HTTP %s - using the snapshot", r.status_code)
        except Exception as e:  # noqa: BLE001
            log.info("sources: auto scrapers not readable (%s) - using the snapshot", e)
    if items is None:
        try:
            with open(AUTO_SNAPSHOT, encoding="utf-8") as f:
                items = (json.load(f) or {}).get("items") or []
        except OSError:
            items = []
    doms = set()
    for i in items:
        if i.get("enabled") is False:
            continue
        d = i.get("domain") or (domain_of(i["homeUrl"]) if i.get("homeUrl") else "")
        if d:
            doms.add(d.lower().removeprefix("www."))
    return doms, origin


def save_snapshot(items: list[dict], path: str = SNAPSHOT) -> str:
    from datetime import datetime, timezone
    os.makedirs(os.path.dirname(path), exist_ok=True)
    keep = ("key", "name", "operator", "kind", "accessMethod", "markets", "enabled", "gates")
    rows = sorted(({k: i.get(k) for k in keep} for i in items), key=lambda r: r["key"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"snapshotAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "items": rows},
                  f, ensure_ascii=False, indent=2)
    return path


def home_of(key: str) -> str | None:
    """The site's home page for a Stock source key, or None when the key is not a website."""
    k = _lc(key)
    if k in HOMES:
        return HOMES[k]
    m = re.fullmatch(r"site:([a-z0-9.-]+\.[a-z]{2,})", k)
    if m:
        host = m.group(1)
        # Stock strips "www." from its keys; most shops answer on www. (redirects are followed either way).
        return "https://" + (host if host.count(".") >= 2 else "www." + host)
    return None


def why_skipped(src: dict, include_disabled: bool = False) -> str | None:
    key = _lc(src.get("key"))
    if key in NOT_WEB_KEYS or _lc(src.get("kind")) in NOT_WEB_KINDS:
        return "internal source"
    if key.startswith(("listing:", "upload:")):
        return "alias of a site's own source"
    if _lc(src.get("accessMethod")) in ("export", "manual", "feed") and key not in HOMES:
        return f"access method {src.get('accessMethod')}"
    if not home_of(key):
        return "not a website"
    if not src.get("enabled") and not include_disabled:
        return "switched off in Stock (Source.enabled = false)"
    return None


def sites(items: list[dict], include_disabled: bool = False, only: list[str] | None = None,
          skip: list[str] | None = None) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Stock rows -> (sites to harvest, [(row, why not)]).
    A site: {key, name, home, domain, kind, marketplace, enabled, gate}."""
    from .guard import domain_of
    only_l = {_lc(x) for x in only or []}
    skip_l = {_lc(x) for x in skip or []}
    out, skipped = [], []
    for s in items:
        key = _lc(s.get("key"))
        home = home_of(key)
        dom = domain_of(home) if home else ""
        if only_l and key not in only_l and dom not in only_l:
            continue
        why = "skipped (fleet.skip or a Stock auto scraper)" if (key in skip_l or dom in skip_l) else why_skipped(s, include_disabled)
        if why:
            skipped.append((s, why))
            continue
        gate = s.get("gates", {}).get("collection") if isinstance(s.get("gates"), dict) else s.get("collectionGate")
        out.append({"key": s.get("key"), "name": s.get("name") or key, "home": home, "domain": dom,
                    "kind": _lc(s.get("kind")), "marketplace": _lc(s.get("kind")) in MARKETPLACE_KINDS,
                    "markets": [str(m) for m in s.get("markets") or []],
                    "enabled": bool(s.get("enabled")), "gate": _lc(gate) or "not_reviewed"})
    return out, skipped
