"""Sizes from a product page without a browser (1 Dec 2026).

A shop's JSON-LD usually names the product, its price, photos and description, but rarely its sizes: those sit in
the ProductGroup's variants, in one offer per size, in the size <select>, or in the page's own state JSON. This
module reads each of those and keeps only values that look like a garment / shoe size, so a stray "size": "16"
(font) or "size": "large" (image) is not taken for one.

  from_jsonld(products, main) -> ["S", "M", "L"]      ProductGroup.hasVariant / offers / additionalProperty
  from_html(page)             -> ["38", "39", "40"]   <select> named size, data-size=..., "sizeLabel": ... in scripts
  looks_like_size(v)          -> bool
  shopify_size(options, variants) -> ("S, M, L", how)
"""
from __future__ import annotations

import html as _html
import re

_UNIT = r"(?:\s?(?:EU|UK|US|IT|FR|DE|JP|CN|cm|mm|in|inch))?"
SIZE_VALUE = re.compile(
    r"^(?:"
    r"(?:\d?X{0,3}S|S|M|L|X{1,4}L|\dXL|XXS|XS)(?:\s?[/-]\s?(?:\d?X{0,3}S|S|M|L|X{1,4}L|\dXL))?(?:\s?(?:petite|tall|long|short|regular|plus))?"
    r"|(?:one\s?size|onesize|os|o/s|einheitsgr(?:ö|oe)(?:ss|ß)e|one size fits all|taille unique|talla [uú]nica|taglia unica|"
    r"unica|eén maat|één maat|een maat|onesize fits all|o\.s\.?|t\.?u\.?|uni)"
    r"|(?:EU|UK|US|IT|FR|DE|JP|W|L|Gr\.?|Size)?\s?\d{1,3}(?:[.,]5|\s?1/2|\s?½|\s?⅓|\s?⅔)?" + _UNIT +
    r"|W\s?\d{2}\s?[/x ]?\s?L\s?\d{2}|\d{2}\s?[/x]\s?\d{2}"                  # jeans 32/34, W32 L34
    r"|\d{2,3}\s?[A-K]{1,3}"                                              # bras 75B, 80DD
    r"|\d{1,2}\s?[-–/]\s?\d{1,2}\s?(?:Y|yrs?|years?|jaar|J|ans|a[nñ]os|M|mths?|months?|maanden)?"  # kids 2-3Y
    r"|\d{1,2}\s?(?:Y|yrs?|years?|jaar|J|ans|M|mths?|months?|maanden)"
    r"|\d{2,3}\s?[-–/]\s?\d{2,3}\s?(?:cm)?"                               # kids 98/104
    r")$", re.I)
NOT_SIZE = re.compile(r"^(?:0|00|000)$|^\d{4,}$|^(?:small|medium|large|default|default title|title)$", re.I)

# The variant dimension that is the size, in the languages of Stock's shops.
SIZE_NAME = re.compile(r"size|maat|gr(?:ö|oe)(?:ss|ß)e|gr\.|taille|pointure|talla|taglia|tamanho|storlek|"
                       r"st(?:ø|o)rrelse|koko|rozmiar|velikost|m(?:é|e)ret|velikost|beden|numara|lengte|length|"
                       r"waist|bundweite|inseam|cup", re.I)
VALUE_KEYS = ("size", "sizeLabel", "size_label", "sizeName", "size_name", "displaySize", "sizeValue", "size_title",
              "sizeTitle", "labelSize", "localizedSize", "sizeText", "size_text", "sizeDisplay", "formattedSize")
SCRIPT_SIZE = re.compile(r'"(?:' + "|".join(VALUE_KEYS) + r')"\s*:\s*"([^"\\]{1,24})"')
SELECT_RE = re.compile(r"<select\b([^>]*)>(.*?)</select\s*>", re.S | re.I)
OPTION_RE = re.compile(r"<option\b([^>]*)>(.*?)</option\s*>", re.S | re.I)
DATA_SIZE = re.compile(r"""data-(?:size|size-label|size-name|size-value|attr-size|option-size|product-size|"""
                       r"""variant-size|selected-size)\s*=\s*["']([^"']{1,24})["']""", re.I)
# Salesforce Commerce Cloud swatches: <a data-type="size" data-display-value="38"> (Veja, Salomon ...)
SFCC_SIZE = re.compile(r"""<[^>]*\bdata-(?:type|attr|attribute|attr-id)\s*=\s*["']size["'][^>]*>""", re.I)
DISPLAY_VALUE = re.compile(r"""data-(?:display-value|attr-value|value-display|label)\s*=\s*["']([^"']{1,24})["']""", re.I)
# a whole list in one value: "sizeLabels": "S, M, L" (Shopware tracking, GA4 item_size_labels)
LIST_KEYS = re.compile(r'"(?:sizeLabels|size_labels|item_size_labels|availableSizes|available_sizes|sizeList|'
                       r'size_list|allSizes|sizesAvailable)"\s*:\s*"([^"\\]{1,300})"', re.I)
# the size picker after its label: <legend>Größe:</legend> ... <span>36</span><span>38</span> (bonprix)
SIZE_HEADING = re.compile(r">\s*(?:size|sizes|maat|gr(?:ö|oe)(?:ss|ß)e|taille|talla|taglia|storlek|st(?:ø|o)rrelse|"
                          r"choose (?:your )?size|select (?:a )?size|kies (?:je )?maat|gr(?:ö|oe)(?:ss|ß)e w(?:ä|ae)hlen)"
                          r"\s*:?\s*<", re.I)
SIZE_BOX = re.compile(r"""<(?:ul|div|fieldset)\b[^>]*(?:class|id|data-[\w-]+|aria-label)\s*=\s*["'][^"']*\bsizes?\b[^"']*["'][^>]*>(.*?)</(?:ul|div|fieldset)>""",
                      re.S | re.I)
LABEL_TEXT = re.compile(r"<(?:button|label|li|a|span)\b[^>]*>\s*([^<>]{1,16}?)\s*</(?:button|label|li|a|span)>", re.I)


def clean(v) -> str:
    s = _html.unescape(re.sub(r"<[^>]+>", " ", str(v or "")))
    s = re.sub(r"\s+", " ", s).strip(" -–:|,")
    s = re.sub(r"\s*[-–(]\s*(?:sold out|uitverkocht|ausverkauft|épuisé|agotado|esaurito|out of stock|"
               r"not available|niet beschikbaar|nicht verfügbar|only \d+ left|nog \d+|noch \d+).*$", "", s, flags=re.I)
    s = s.strip(" -–:|,")
    return re.sub(r"\s*\($", "", s) if s.count("(") > s.count(")") else s


def looks_like_size(v) -> bool:
    s = clean(v)
    head = re.sub(r"\s*\([^()]{1,16}\)$", "", s)            # "XL (46-48)", "M (38-40)" (Mercari)
    return bool(head) and len(s) <= 24 and not NOT_SIZE.match(head) and bool(SIZE_VALUE.match(head))


def _keep(values, min_count: int = 1) -> list[str]:
    out = []
    for v in values:
        s = clean(v)
        if looks_like_size(s) and s not in out:
            out.append(s)
    return out if len(out) >= min_count else []


def _as_list(v):
    return v if isinstance(v, list) else [v] if v is not None else []


def _prop_size(node: dict):
    """Product.size, or an additionalProperty / variesBy named size."""
    if not isinstance(node, dict):
        return None
    s = node.get("size")
    if isinstance(s, dict):
        s = s.get("name") or s.get("value")
    if s:
        return s
    for p in _as_list(node.get("additionalProperty")):
        if isinstance(p, dict) and SIZE_NAME.search(str(p.get("name") or p.get("propertyID") or "")):
            return p.get("value")
    return None


def from_jsonld(products: list[dict], main: dict | None) -> list[str]:
    """Sizes of `main` from schema.org: its own size, its ProductGroup variants, one offer per size."""
    if not main:
        return []
    found = []
    own = _prop_size(main)
    found += [x.strip() for x in re.split(r"[,;|]", own)] if isinstance(own, str) else _as_list(own)
    variants = [v for v in _as_list(main.get("hasVariant")) if isinstance(v, dict)]
    gid = main.get("productGroupID") or main.get("@id")
    for p in products or []:
        if p is main or not isinstance(p, dict):
            continue
        if gid and (p.get("inProductGroupWithID") == gid or (isinstance(p.get("isVariantOf"), dict)
                                                             and (p["isVariantOf"].get("@id") == gid
                                                                  or p["isVariantOf"].get("productGroupID") == gid))):
            variants.append(p)
    for v in variants:
        found.append(_prop_size(v))
    for o in _as_list(main.get("offers")):
        if not isinstance(o, dict):
            continue
        for oo in _as_list(o.get("offers")) or [o]:
            if not isinstance(oo, dict):
                continue
            item = oo.get("itemOffered") if isinstance(oo.get("itemOffered"), dict) else {}
            found.append(_prop_size(oo) or _prop_size(item) or oo.get("name") or item.get("name"))
    return _keep([f for f in found if f])


def from_html(page: str) -> list[str]:
    """Sizes from the page itself: a size <select>, size buttons, or the shop's state JSON."""
    if not page:
        return []
    for attrs, body in SELECT_RE.findall(page):
        if SIZE_NAME.search(attrs):
            got = _keep(t for _a, t in OPTION_RE.findall(body))
            if got:
                return got
    got = _keep(DATA_SIZE.findall(page))
    if got:
        return got
    got = _keep(v for tag in SFCC_SIZE.findall(page) for v in DISPLAY_VALUE.findall(tag))
    if got:
        return got
    for lst in LIST_KEYS.findall(page):
        got = _keep(re.split(r"\s*[,;|]\s*", lst))
        if got:
            return got
    for body in SIZE_BOX.findall(page[:2_000_000]):
        got = _keep(LABEL_TEXT.findall(body), min_count=2)
        if got:
            return got
    for m in SIZE_HEADING.finditer(page[:3_000_000]):
        got = _keep(LABEL_TEXT.findall(page[m.end():m.end() + 6000]), min_count=2)
        if got:
            return got
    # one listing's size behind a GraphQL cache reference (Mercari: "itemSize":{"__ref":"ItemSize:12"})
    m = re.search(r'"(?:itemSize|size)"\s*:\s*\{\s*"__ref"\s*:\s*"([^"]+)"', page)
    if m:
        d = re.search(r'"' + re.escape(m.group(1)) + r'"\s*:\s*\{[^{}]*?"name"\s*:\s*"([^"\\]{1,24})"', page)
        got = _keep([d.group(1)]) if d else []
        if got:
            return got
    # the shop's state JSON ("sizeLabel": "M"): recommendations carry sizes too, so only when several agree
    vals = SCRIPT_SIZE.findall(page)
    return _keep(vals, min_count=2) if len(set(vals)) <= 40 else []


def shopify_size(options: list[dict] | dict, variants: list[dict]) -> tuple[str | None, str]:
    """Shopify product -> (sizes, how): 'option' (an option named Size), 'values' (an option whose values are
    sizes), 'one-size' (the product has no size dimension at all: one variant, or only colours), or (None, '')."""
    opts = options if isinstance(options, dict) else {o.get("name"): o.get("values") for o in options or []
                                                    if isinstance(o, dict)}
    for name, vals in opts.items():
        if SIZE_NAME.search(str(name or "")) and vals:
            return ", ".join(map(str, vals)), "option"
    for name, vals in opts.items():
        if vals and len(_keep(vals)) == len([v for v in vals if str(v).strip()]) and not re.search(
                r"colou?r|kleur|farbe|couleur|colore|style|material|pack|qty|quantity", str(name or ""), re.I):
            if not (len(vals) == 1 and str(vals[0]).lower() == "default title"):
                return ", ".join(map(str, vals)), "values"
    names = [str(n or "").lower() for n in opts]
    if len(variants or []) <= 1 or all(re.search(r"colou?r|kleur|farbe|couleur|colore|title", n) for n in names):
        return "One Size", "one-size"
    return None, ""
