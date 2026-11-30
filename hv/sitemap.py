"""Product URLs from a site's own sitemaps - discovery without a search engine (Serper) and without a browser.

A shop lists its product pages in sitemap XML for search engines; robots.txt names them ("Sitemap: ..."). One
sitemap file holds up to 50,000 URLs, so a site's whole catalogue costs a handful of requests instead of a search
page per 20-60 products.

  find_sitemaps(get, home)   -> sitemap URLs named by robots.txt, else /sitemap.xml, /sitemap_index.xml
  parse(xml)                 -> ('index' | 'urlset', [(loc, lastmod)])
  product_sitemaps(entries)  -> the child sitemaps of an index that list products (by name), if any
  is_product_url(url)        -> does this URL look like a product page (heuristics, multilingual)
"""
from __future__ import annotations

import gzip
import html
import re
from urllib.parse import urljoin, urlparse

LOC_BLOCK = re.compile(r"<(sitemap|url)\b[^>]*>(.*?)</\1\s*>", re.S | re.I)
LOC = re.compile(r"<loc\b[^>]*>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc\s*>", re.S | re.I)
LASTMOD = re.compile(r"<lastmod\b[^>]*>\s*(.*?)\s*</lastmod\s*>", re.S | re.I)
ROBOTS_SITEMAP = re.compile(r"^\s*sitemap\s*:\s*(\S+)", re.I | re.M)

# Child sitemaps that list products ("sitemap_products_1.xml", "sitemap-pdp-de.xml", "artikel-1.xml.gz") ...
# Short words only at a word start: "sitemap" itself contains "item" (s-item-ap), 30 Nov 2026.
PRODUCT_SITEMAP = re.compile(r"product|produkt|produit|prodott|producto|(?<![a-z])(?:pdp|artikel|articles?|items?|"
                             r"goods|offers?|listings?)(?![a-z])|catalog(?!ue?-?categ)", re.I)
# ... and those that never do.
OTHER_SITEMAP = re.compile(r"categor|kategor|blog|post|page(?!s?-?prod)|cms|content|static|store|shop-?finder|"
                           r"brand|marke|merk|collection|image|video|news|journal|help|faq|tag|search|landing|"
                           r"editorial|magazine|lookbook|outfit|filter|facet|seo|hreflang|stores|location", re.I)

# A product page's URL, across the shops and marketplaces in Stock's register.
PRODUCT_PATH = re.compile(
    r"/products?/[^/]+|/p/[^/]+|/dp/|/pd/|/pdp/|/items?/[^/]*\d|/artikel/|/produkt|/produit|/prodotto|/producto|"
    r"/prd/\d|/listings?/\d|/listing/|/v/[^/]+/[^/]+/[am]\d+|/s-anzeige/|"
    r"[-_/]p[-_]?\d{4,}|[-_/]\d{6,}(?:\.s?html?)?/?$|-[a-z]{2}\d{6,}|"
    r"\d\.s?html?/?$|[-_/][A-Z0-9]{2,}\d{3,}[A-Z0-9-]*(?:\.s?html?)?/?$",
    re.I)
NOT_PRODUCT_PATH = re.compile(
    r"/(?:c|cat|category|categories|kategorie|categorie|collections?|brands?|marken|merken|designers?|"
    r"blog|magazine|journal|news|pages?|help|faq|service|klantenservice|kundenservice|account|login|cart|"
    r"checkout|wishlist|search|stores?|filialen|winkels|sitemap|lookbook|campaign|gift-?cards?|careers?|"
    r"about|legal|privacy|terms|imprint|impressum|datenschutz|privacyverklaring|agb|algemene-voorwaarden|cgv|"
    r"contact|kontakt|support|events?|newsletter|karriere|jobs|press|presse|shipping|versand|verzending|returns?|"
    r"retour(?:en)?|widerruf|garantie|warranty|size-?guide|maattabel|groessentabelle|store-?locator|"
    r"haendlersuche|filialservices?|barrierefreiheit|accessibility|tax-free[\w-]*|cookies?|faq[\w-]*)(?:/|$)",
    re.I)
ASSET = re.compile(r"\.(?:jpe?g|png|webp|gif|svg|pdf|css|js|xml|gz|txt)(?:\?|$)", re.I)


def find_sitemaps(robots_text: str | None, home: str) -> list[str]:
    """Sitemaps robots.txt names, else the two usual places."""
    found = [html.unescape(m.strip()) for m in ROBOTS_SITEMAP.findall(robots_text or "")]
    if found:
        return list(dict.fromkeys(found))
    base = f"{urlparse(home).scheme}://{urlparse(home).netloc}"
    return [base + "/sitemap.xml", base + "/sitemap_index.xml"]


def decode(body: bytes | str) -> str:
    """Sitemap bytes -> text; .xml.gz bodies are gunzipped (servers often send them without Content-Encoding)."""
    if isinstance(body, str):
        return body
    if body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except OSError:
            return ""
    return body.decode("utf-8", "replace")


def parse(xml: str) -> tuple[str, list[tuple[str, str | None]]]:
    """-> ('index' | 'urlset' | 'none', [(loc, lastmod)])."""
    head = xml[:3000].lower()
    kind = "index" if "<sitemapindex" in head else "urlset" if "<urlset" in head else "none"
    out = []
    for _tag, body in LOC_BLOCK.findall(xml):
        m = LOC.search(body)
        if not m:
            continue
        loc = html.unescape(m.group(1).strip())
        if not loc.startswith(("http://", "https://")):
            continue
        lm = LASTMOD.search(body)
        out.append((loc, lm.group(1).strip() if lm else None))
    if kind == "none" and not out and "<" not in xml[:500]:
        # a text sitemap: one URL per line (About You, Mytheresa)
        out = [(ln.strip(), None) for ln in xml.splitlines() if ln.strip().startswith(("http://", "https://"))]
    if kind == "none" and out:
        kind = ("index" if all(re.search(r"\.(xml|txt)(\.gz)?(\?|$)", u, re.I) for u, _ in out[:20])
                else "urlset")
    return kind, out


LOCALE = re.compile(r"(?:^|[/_.-])([a-z]{2})[-_]([a-z]{2})(?=[/_.-]|$)", re.I)


def one_locale(urls: list[str], markets: list[str] | None = None) -> list[str]:
    """A shop that repeats its catalogue per locale (/at-de/, /be-de/, /de-de/ ...) -> the sitemaps of one locale
    only, else every product reaches Stock once per locale. Prefers the source's market (DE -> de-de, de-at ...),
    then English, then the most common locale. URLs without a locale are kept."""
    if len(urls) < 2:
        return urls
    loc = {}
    for u in urls:
        m = LOCALE.search(urlparse(u).path)
        loc[u] = f"{m.group(1).lower()}-{m.group(2).lower()}" if m else None
    found = {v for v in loc.values() if v}
    if len(found) < 2:
        return urls
    mk = [x.lower() for x in markets or [] if len(x) == 2]
    order = sorted(found, key=lambda l: (  # noqa: E741
        0 if any(l == f"{m}-{m}" for m in mk) else 1 if any(m in l.split("-") for m in mk) else 2,
        0 if l.startswith("en-") else 1,
        -sum(1 for v in loc.values() if v == l), l))
    keep = order[0]
    return [u for u in urls if loc[u] in (None, keep)]


def is_named_product_sitemap(url: str) -> bool:
    return bool(PRODUCT_SITEMAP.search(_tail(url)) and not OTHER_SITEMAP.search(_tail(url)))


def product_sitemaps(entries: list[tuple[str, str | None]]) -> list[str]:
    """The children of a sitemap index that list products, by their file name. [] when none is named so."""
    urls = [u for u, _ in entries]
    named = [u for u in urls if PRODUCT_SITEMAP.search(_tail(u)) and not OTHER_SITEMAP.search(_tail(u))]
    return named


def other_sitemaps(entries: list[tuple[str, str | None]]) -> list[str]:
    """Children not obviously about categories/blog/images - where products may still be when none is named."""
    return [u for u, _ in entries if not OTHER_SITEMAP.search(_tail(u))]


def _tail(u: str) -> str:
    p = urlparse(u)
    return (p.path.rsplit("/", 1)[-1] or p.path) + ("?" + p.query if p.query else "")


def is_product_url(url: str, home: str | None = None, from_product_sitemap: bool = False) -> bool:
    """A product page? `from_product_sitemap`: the sitemap is named for products, so anything that is not
    clearly a category/content page counts."""
    p = urlparse(url)
    if not p.netloc or ASSET.search(p.path):
        return False
    if home and not same_site(p.netloc, urlparse(home).netloc):
        return False
    path = p.path or "/"
    if path in ("", "/") or re.fullmatch(r"/[a-z]{2}(?:[-_][a-z]{2})?/?", path, re.I):
        return False
    if NOT_PRODUCT_PATH.search(path):
        return False
    if from_product_sitemap:
        return True
    return bool(PRODUCT_PATH.search(path))


def same_site(a: str, b: str) -> bool:
    """en.aboutyou.nl and www.aboutyou.nl are one site (About You's sitemap lists en.)."""
    a, b = _host(a), _host(b)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _host(h: str) -> str:
    h = h.lower().split(":")[0]
    return h[4:] if h.startswith("www.") else h


def product_ratio(urls: list[str], home: str | None = None) -> float:
    if not urls:
        return 0.0
    return sum(is_product_url(u, home) for u in urls) / len(urls)


def absolute(base: str, u: str) -> str:
    return urljoin(base, u)
