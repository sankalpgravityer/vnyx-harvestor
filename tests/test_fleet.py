"""Fleet: Stock sources -> sites, sitemap discovery, the day's target split, push under the Stock source's key."""
from __future__ import annotations

import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hv import fleet as F  # noqa: E402
from hv import sitemap as sm  # noqa: E402
from hv import sources as S  # noqa: E402
from hv import stock_push as SP  # noqa: E402
from hv.db import DB, today  # noqa: E402


# --- Stock sources -> sites -------------------------------------------------
def test_stock_rows_become_sites_and_internal_or_switched_off_rows_do_not():
    items = [
        {"key": "site:miinto.nl", "name": "Miinto NL", "kind": "retailer_feed", "accessMethod": "crawl",
         "enabled": True, "gates": {"collection": "not_reviewed"}},
        {"key": "site:de.afew-store.com", "name": "De afew store", "kind": "retailer_feed", "accessMethod": "crawl",
         "enabled": True},
        {"key": "vinted", "name": "Vinted", "kind": "marketplace", "accessMethod": "crawl", "enabled": True},
        {"key": "vnyx", "name": "VNYX", "kind": "internal", "accessMethod": "export", "enabled": True},
        {"key": "listing:zalando-pre-owned", "name": "x", "kind": "marketplace", "accessMethod": "crawl",
         "enabled": True},
        {"key": "site:nike.com", "name": "Nike", "kind": "brand_feed", "accessMethod": "crawl", "enabled": False},
    ]
    sites, skipped = S.sites(items)
    assert [(s["key"], s["home"], s["domain"]) for s in sites] == [
        ("site:miinto.nl", "https://www.miinto.nl", "miinto.nl"),
        ("site:de.afew-store.com", "https://de.afew-store.com", "de.afew-store.com"),
        ("vinted", "https://www.vinted.nl", "vinted.nl")]
    assert sites[2]["marketplace"] and not sites[0]["marketplace"]
    assert {s["key"]: w for s, w in skipped} == {
        "vnyx": "internal source", "listing:zalando-pre-owned": "alias of a site's own source",
        "site:nike.com": "switched off in Stock (Source.enabled = false)"}
    assert [s["key"] for s in S.sites(items, include_disabled=True)[0]][-1] == "site:nike.com"
    assert [s["key"] for s in S.sites(items, only=["vinted.nl"])[0]] == ["vinted"]


def test_the_snapshot_has_every_stock_source():
    items, origin = S.load({"stock": {}}, prefer_api=False)
    assert origin == "snapshot" and len(items) >= 100
    sites, _ = S.sites(items)
    assert len(sites) >= 80 and all(s["home"].startswith("https://") for s in sites)


# --- sitemaps ---------------------------------------------------------------
INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://www.shop.nl/sitemap-categories.xml</loc></sitemap>
  <sitemap><loc>https://www.shop.nl/sitemap-products-1.xml.gz</loc><lastmod>2026-11-29</lastmod></sitemap>
  <sitemap><loc><![CDATA[https://www.shop.nl/sitemap-products-2.xml.gz]]></loc></sitemap>
  <sitemap><loc>https://www.shop.nl/sitemap-blog.xml</loc></sitemap>
</sitemapindex>"""

URLSET = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://www.shop.nl/</loc></url>
<url><loc>https://www.shop.nl/heren/jassen/</loc></url>
<url><loc>https://www.shop.nl/nike-air-max-90-wit-p-1234567.html</loc><lastmod>2026-11-01</lastmod></url>
<url><loc>https://www.shop.nl/products/linen-shirt-blue</loc></url>
<url><loc>https://www.shop.nl/category/dames</loc></url>
<url><loc>https://www.shop.nl/p/AB1234-001</loc></url>
<url><loc>https://other.com/products/x</loc></url>
</urlset>"""


def test_robots_names_the_sitemaps_else_the_usual_places():
    robots = "User-agent: *\nDisallow: /cart\nSitemap: https://www.shop.nl/sitemap_index.xml\nsitemap: https://www.shop.nl/s2.xml\n"
    assert sm.find_sitemaps(robots, "https://www.shop.nl") == ["https://www.shop.nl/sitemap_index.xml",
                                                               "https://www.shop.nl/s2.xml"]
    assert sm.find_sitemaps("", "https://www.shop.nl/") == ["https://www.shop.nl/sitemap.xml",
                                                            "https://www.shop.nl/sitemap_index.xml"]


def test_an_index_names_its_product_sitemaps_and_gzip_is_read():
    kind, entries = sm.parse(sm.decode(gzip.compress(INDEX.encode())))
    assert kind == "index" and len(entries) == 4 and entries[1][1] == "2026-11-29"
    assert sm.product_sitemaps(entries) == ["https://www.shop.nl/sitemap-products-1.xml.gz",
                                            "https://www.shop.nl/sitemap-products-2.xml.gz"]


def test_product_urls_are_told_from_category_and_content_pages():
    kind, entries = sm.parse(URLSET)
    urls = [u for u, _ in entries]
    assert kind == "urlset"
    assert [u for u in urls if sm.is_product_url(u, "https://www.shop.nl")] == [
        "https://www.shop.nl/nike-air-max-90-wit-p-1234567.html", "https://www.shop.nl/products/linen-shirt-blue",
        "https://www.shop.nl/p/AB1234-001"]
    # a sitemap named for products: anything not clearly a category/content page counts
    assert sm.is_product_url("https://www.shop.nl/linen-shirt-blue", "https://www.shop.nl", from_product_sitemap=True)
    assert not sm.is_product_url("https://www.shop.nl/category/dames", "https://www.shop.nl", True)
    for u in ("https://www.vinted.nl/items/5043909102-track-pants", "https://www.marktplaats.nl/v/kleding/jassen/m2134567890-jas",
              "https://www.kleinanzeigen.de/s-anzeige/jacke/2934/123", "https://www.zalando.nl/nike-sneakers-ni112o0ka-a11.html"):
        assert sm.is_product_url(u), u


# --- the day's target --------------------------------------------------------
def _db(tmp_path):
    return DB(str(tmp_path / "h.db"))


def _sites(n):
    return [{"key": f"site:s{i}.nl", "name": f"S{i}", "home": f"https://www.s{i}.nl", "domain": f"s{i}.nl"}
            for i in range(n)]


def test_the_target_is_shared_by_weight_and_a_capped_site_gives_its_excess_to_the_others(tmp_path):
    db = _db(tmp_path)
    sites = _sites(3)
    F.save_row(db, "s0.nl", key="site:s0.nl", strategy="shopify", tier="http")       # weight 4
    F.save_row(db, "s1.nl", key="site:s1.nl", strategy="sitemap", tier="http")       # weight 3
    F.save_row(db, "s2.nl", key="site:s2.nl", strategy="sitemap", tier="browser")    # weight 1.5, cap 800
    cfg = {"fleet": {"target_per_day": 10_000, "per_site_max": 6000, "per_site_max_browser": 800,
                     "weights": {"shopify": 4}}}
    a = F.Allocator(cfg, lambda: DB(str(tmp_path / "h.db")), sites)
    q = {s["domain"]: a.quota(s["domain"]) for s in sites}
    assert q["s2.nl"] == 800                                  # browser site at its cap
    assert sum(q.values()) == 10_000
    assert abs(q["s0.nl"] / q["s1.nl"] - 4 / 3) < 0.01        # the rest by weight
    a.mark("s0.nl", "blocked")                                # a blocked site gives its share away
    q2 = {s["domain"]: a.quota(s["domain"]) for s in sites}
    assert q2["s0.nl"] == 0 and q2["s1.nl"] == 6000 and q2["s2.nl"] == 800


def test_products_done_today_count_toward_the_share(tmp_path):
    db = _db(tmp_path)
    sites = _sites(2)
    for s in sites:
        F.save_row(db, s["domain"], key=s["key"], strategy="sitemap", tier="http")
    for i in range(30):
        db.save_product({"url": f"https://www.s0.nl/p/{i}", "title": "x"}, "fleet:site:s0.nl", "http")
    a = F.Allocator({"fleet": {"target_per_day": 100}}, lambda: DB(str(tmp_path / "h.db")), sites)
    assert a.quota("s0.nl") == 30 + 35 and a.quota("s1.nl") == 35


# --- sitemap reading resumes where it stopped --------------------------------
class FakeHttp:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get_bytes(self, url):
        self.calls.append(url)
        return (200, self.pages[url].encode()) if url in self.pages else (404, b"")


class FakeGuard:
    def before(self, url, sleep=True):
        pass


class W:
    def __init__(self, db, http):
        self.db, self.http, self.guard, self.cfg = db, http, FakeGuard(), {}


def test_sitemap_refill_queues_new_product_urls_and_resumes(tmp_path):
    db = _db(tmp_path)
    urls = "".join(f"<url><loc>https://www.s0.nl/p/item-{i}</loc></url>" for i in range(300))
    http = FakeHttp({"https://www.s0.nl/sitemap-index.xml":
                     '<sitemapindex><sitemap><loc>https://www.s0.nl/sitemap-products-1.xml</loc></sitemap></sitemapindex>',
                     "https://www.s0.nl/sitemap-products-1.xml": f"<urlset>{urls}</urlset>"})
    site = _sites(1)[0]
    row = {"sitemaps": json.dumps(["https://www.s0.nl/sitemap-index.xml"])}
    w = W(db, http)
    db.save_product({"url": "https://www.s0.nl/p/item-0", "title": "x"}, "fleet:site:s0.nl", "http")   # known
    n1 = F.refill_from_sitemaps(w, site, row, 100)
    assert 100 <= n1 < 300 and db.pending_count("fleet:site:s0.nl") == n1
    n2 = F.refill_from_sitemaps(w, site, row, 1000)
    assert n1 + n2 == 299                                     # all but the known one, none twice
    assert F.refill_from_sitemaps(w, site, row, 100) == 0     # read through for today


def test_a_site_without_sitemaps_never_loops(tmp_path):
    assert F.refill_from_sitemaps(W(_db(tmp_path), FakeHttp({})), _sites(1)[0], {"sitemaps": "[]"}, 100) == 0


# --- push: the Stock source's own key -----------------------------------------
def test_a_fleet_product_goes_to_its_stock_source_and_marketplaces_are_asking_prices(tmp_path):
    db = _db(tmp_path)
    rec = {"url": "https://www.miinto.nl/p/acne-jas-123456", "site": "miinto", "id": "123456", "title": "Acne jas",
           "brand": "Acne Studios", "price": 300, "currency": "EUR", "images": ["https://img/1.jpg"],
           "stock_source": {"key": "site:miinto.nl", "name": "Miinto NL"}}
    db.save_product(rec, "fleet:site:miinto.nl", "http")
    db.save_product({**rec, "url": "https://www.vinted.nl/items/1-x", "site": "vinted", "id": "1",
                     "stock_source": {"key": "vinted", "name": "Vinted"}, "stock_resale": True},
                    "fleet:vinted", "http")
    calls = []

    def poster(scfg, site, rows, dry_run, source=None):
        calls.append((site, source, rows))
        return {"ok": True, "data": {"results": [{"index": i, "status": "created"} for i in range(len(rows))]}}

    r = SP.push(db, {"stock": {"api_key": "k", "create_missing_brands": True, "exact_source_keys": True}},
                poster=poster, brand_loader=lambda s: None)
    assert r["created"] == 2
    got = {c[1]["key"]: c for c in calls}
    assert got["site:miinto.nl"][0] == "miinto" and got["site:miinto.nl"][1]["name"] == "Miinto NL"
    assert got["site:miinto.nl"][2][0]["prices"][0]["evidenceType"] == "RETAIL_CURRENT"
    assert got["vinted"][2][0]["prices"][0]["evidenceType"] == "RESALE_ASKING"
    assert SP.stock_cfg({"stock": {"create_missing_brands": True}})["create_missing_brands"] is True
    # default (1 Dec 2026): the site's usual harvester source, which the deployed Stock accepts
    calls.clear()
    db.x("DELETE FROM stock_push")
    SP.push(db, {"stock": {"api_key": "k"}}, poster=poster, brand_loader=lambda s: None)
    assert sorted(c[0] for c in calls) == ["miinto", "vinted"] and all(c[1] is None for c in calls)


def test_prune_keeps_only_the_url_of_products_already_in_stock(tmp_path):
    db = _db(tmp_path)
    db.save_product({"url": "https://www.s0.nl/p/1", "title": "x"}, "fleet:site:s0.nl", "http")
    db.x("UPDATE products SET day='2026-01-01'")
    SP.ensure_table(db)
    row = db.x("SELECT scraped_at FROM products").fetchone()[0]
    SP.record(db, "https://www.s0.nl/p/1", "s0", row, "created")
    assert F.prune(db, keep_days=3, refresh_days=10_000) == 1
    assert db.x("SELECT COUNT(*) FROM products").fetchone()[0] == 0
    assert db.known("https://www.s0.nl/p/1")
    assert db.enqueue_many(["https://www.s0.nl/p/1", "https://www.s0.nl/p/2"], "fleet:site:s0.nl", "s0") == 1
    assert today()


def test_fleet_rows_are_keyed_by_url_like_stocks_auto_scrapers():
    rec = {"url": "https://www.miinto.nl/p/acne-jas-123456#x", "site": "miinto", "id": "123456", "title": "Acne jas",
           "brand": "Acne Studios", "stock_source": {"key": "site:miinto.nl", "name": "Miinto NL"}}
    assert SP.to_row(rec)[0]["externalId"] == "https://www.miinto.nl/p/acne-jas-123456"
    rec.pop("stock_source")
    assert SP.to_row(rec)[0]["externalId"] == "miinto:123456"          # `run` jobs keep their old key


def test_sites_stocks_auto_scrapers_run_are_left_to_them():
    doms, origin = S.auto_scraper_domains({"stock": {}})
    assert origin == "snapshot" and "miinto.nl" in doms
    items, _ = S.load({"stock": {}}, prefer_api=False)
    sites, skipped = S.sites(items, skip=sorted(doms))
    assert "miinto.nl" not in {s["domain"] for s in sites}
    assert any(s.get("key") == "site:miinto.nl" and "auto scraper" in why for s, why in skipped)


def test_a_catalogue_repeated_per_locale_is_read_in_one_locale():
    maps = [f"https://www.ortovox.com/{l}/sitemap/x-sitemap-www-ortovox-com-{l}-1.xml.gz"
            for l in ("at-de", "be-de", "de-de", "it-de", "lu-de")]
    assert sm.one_locale(maps, ["DE"]) == [maps[2]]
    assert sm.one_locale(maps[:2] + ["https://x.com/en-gb/s.xml"], []) == ["https://x.com/en-gb/s.xml"]
    assert sm.one_locale(["https://x.com/sitemap-1.xml", "https://x.com/sitemap-2.xml"]) == [
        "https://x.com/sitemap-1.xml", "https://x.com/sitemap-2.xml"]


def test_legal_and_service_pages_are_never_products_even_in_a_product_sitemap():
    for u in ("https://www.sport-conrad.com/datenschutz/", "https://www.sport-conrad.com/agb/",
              "https://www.ortovox.com/de-de/kontakt/", "https://www.sport-conrad.com/tax-free-information/",
              "https://www.ortovox.com/de-de/support/haendlersuche/"):
        assert not sm.is_product_url(u, None, from_product_sitemap=True), u
    assert not sm.is_named_product_sitemap(
        "https://www.sport-conrad.com/sitemap/salesChannel-98432def/9843-sitemap-www-sport-conrad-com-1.xml.gz")
    assert sm.is_named_product_sitemap("https://www.shop.nl/sitemap-products-1.xml.gz")


def test_shopify_stores_share_one_pace():
    import threading
    import time
    g = F.PlatformGate()
    t0 = time.time()
    g.wait("shopify", 0.3)
    g.wait("shopify", 0.3)
    g.wait("other", 0.3)
    assert 0.25 <= time.time() - t0 < 0.6
    assert threading.Event


def test_text_sitemaps_one_url_per_line():
    kind, entries = sm.parse("https://en.aboutyou.nl/sitemap/nlen/sitemap-product-1.txt\n"
                             "https://en.aboutyou.nl/sitemap/nlen/sitemap-product-2.txt\n")
    assert kind == "index" and len(entries) == 2
    kind, entries = sm.parse("https://en.aboutyou.nl/p/nike/air-max-123456\nhttps://en.aboutyou.nl/p/x/y-234567\n")
    assert kind == "urlset" and entries[0][0].endswith("123456")


def test_many_empty_sitemap_files_are_read_through_in_turns(tmp_path):
    db = _db(tmp_path)
    kids = "".join(f"<sitemap><loc>https://www.s0.nl/sitemap-products-{i}.xml</loc></sitemap>" for i in range(10))
    pages = {"https://www.s0.nl/sitemap-index.xml": f"<sitemapindex>{kids}</sitemapindex>"}
    pages.update({f"https://www.s0.nl/sitemap-products-{i}.xml": "<urlset></urlset>" for i in range(9)})
    pages["https://www.s0.nl/sitemap-products-9.xml"] = "<urlset><url><loc>https://www.s0.nl/p/a-1</loc></url></urlset>"
    w, site = W(db, FakeHttp(pages)), _sites(1)[0]
    row = {"sitemaps": json.dumps(["https://www.s0.nl/sitemap-index.xml"])}
    assert F.refill_from_sitemaps(w, site, row, 10) == 0           # six reads, all empty ...
    assert db.x("SELECT 1 FROM sitemap_files WHERE domain='s0.nl' AND done=0").fetchone()   # ... files left
    assert F.refill_from_sitemaps(w, site, row, 10) == 1


def test_a_sitemap_on_another_subdomain_of_the_site_counts():
    assert sm.is_product_url("https://en.aboutyou.nl/p/0039-italy/dress-jakarta-9428645", "https://www.aboutyou.nl", True)
    assert not sm.is_product_url("https://notaboutyou.nl/p/x-9428645", "https://www.aboutyou.nl", True)
