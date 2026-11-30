"""Complete products only (1 Dec 2026): sizes over HTTP, Shopify sizes, the completeness rule, store guesses."""
from hv import grow as G
from hv import sizes as sz
from hv.fleet import missing_fields


def test_looks_like_size():
    for v in ["S", "XL", "XXL", "3XL", "38", "42.5", "EU 43", "W32 L34", "32/34", "75B", "2-3Y", "98/104",
              "One Size", "Einheitsgröße", "M - Sold out", "UK 8"]:
        assert sz.looks_like_size(v), v
    for v in ["large", "Default Title", "2499", "Black", "Add to cart", "0", ""]:
        assert not sz.looks_like_size(v), v


def test_from_jsonld_product_group():
    main = {"@type": "ProductGroup", "name": "Coat", "productGroupID": "G1",
            "hasVariant": [{"@type": "Product", "size": "S"}, {"@type": "Product", "size": "M"},
                           {"@type": "Product", "size": {"name": "L"}}]}
    assert sz.from_jsonld([main], main) == ["S", "M", "L"]


def test_from_jsonld_offers_and_property():
    main = {"@type": "Product", "name": "Sneaker", "offers": [
        {"@type": "Offer", "price": 100, "itemOffered": {"additionalProperty": [{"name": "Size", "value": "42"}]}},
        {"@type": "Offer", "price": 100, "name": "43"}]}
    assert sz.from_jsonld([main], main) == ["42", "43"]


def test_from_html_select_and_buttons():
    page = '<select name="size" id="s"><option>Choose</option><option value="1">S</option><option>M (sold out)</option></select>'
    assert sz.from_html(page) == ["S", "M"]
    page = '<ul class="product-sizes"><li><button>38</button></li><li><button>39</button></li></ul>'
    assert sz.from_html(page) == ["38", "39"]
    page = '<script>{"sizeLabel":"XS"},{"sizeLabel":"S"},{"sizeLabel":"M"}</script>'
    assert sz.from_html(page) == ["XS", "S", "M"]
    assert sz.from_html('<script>{"size":"16"}</script>') == []          # one stray value is not a size list


def test_shopify_size():
    assert sz.shopify_size({"Size": ["S", "M"]}, [{}, {}]) == ("S, M", "option")
    assert sz.shopify_size({"Taglia": ["40", "42"]}, [{}, {}]) == ("40, 42", "option")
    assert sz.shopify_size({"Title": ["S", "M", "L"]}, [{}, {}, {}]) == ("S, M, L", "values")
    assert sz.shopify_size({"Title": ["Default Title"]}, [{}]) == ("One Size", "one-size")
    assert sz.shopify_size({"Color": ["Black", "Olive"]}, [{}, {}]) == ("One Size", "one-size")
    assert sz.shopify_size({"Material": ["Wool", "Cotton"]}, [{}, {}])[0] is None


def test_missing_fields():
    rec = {"title": "Coat", "price": 120, "currency": "EUR", "size": "S, M", "images": ["https://x/1.jpg"],
           "description": "A warm wool coat with a long cut."}
    assert missing_fields(rec) == []
    assert missing_fields({**rec, "size": None}) == ["size"]
    assert missing_fields({**rec, "currency": None}) == ["price"]
    assert missing_fields({**rec, "description": "Coat"}) == ["description"]
    assert missing_fields({**rec, "images": []}) == ["images"]


def test_vendor_slugs():
    assert G.slugs("Norse Projects") == ["norseprojects", "norse-projects"]
    assert G.slugs("A.P.C.") == ["apc", "a-p-c"]
    assert G.slugs("Unknown") == []
    assert G.slugs("Gift Card") == []


def test_from_html_platform_patterns():
    assert sz.from_html('<input data-product-size="S"><input data-product-size="M">') == ["S", "M"]
    assert sz.from_html('<a href="#" data-type="size" data-display-value="O.S" data-value="001-C">') == ["O.S"]
    assert sz.from_html('<script>x={"sizeLabels":"L, M, S, XL"}</script>') == ["L", "M", "S", "XL"]
    page = ('<legend>Größe:</legend><span></span></div><div data-testid="selection-group">'
            '<span class="b">36</span><span class="b">38</span><span class="b">40</span></div>')
    assert sz.from_html(page) == ["36", "38", "40"]


def test_from_html_graphql_size_ref():
    page = '{"item":{"itemSize":{"__ref":"ItemSize:12"}},"ItemSize:12":{"__typename":"ItemSize","id":12,"name":"L"}}'
    assert sz.from_html(page) == ["L"]
    assert sz.looks_like_size("XL (46-48)")


def test_one_size_default_only_for_unsized_products():
    from hv.fleet import one_size_default
    bag = {"title": "Leather tote bag", "size": None}
    one_size_default(bag)
    assert bag["size"] == "One Size" and bag["attributes"]["size_from"] == "one-size-default"
    lamp = {"title": "Vintage desk lamp", "category": "Wonen"}
    one_size_default(lamp)
    assert lamp["size"] == "One Size"
    jeans = {"title": "Ada slim jeans", "size": None}
    one_size_default(jeans)
    assert jeans["size"] is None                       # sold by size: its sizes are still required
    boots = {"title": "Chelsea Stiefel", "size": ""}
    one_size_default(boots)
    assert boots["size"] == ""
    sized = {"title": "Cap", "size": "S/M, L/XL"}
    one_size_default(sized)
    assert sized["size"] == "S/M, L/XL"
