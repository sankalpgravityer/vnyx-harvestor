import threading

import serper_harvest as S


def test_shopify_by_dns(monkeypatch):
    table = {"shop.example": ("shop.example", [], ["23.227.38.65"]),
             "www.big.example": ("shops.myshopify.com", ["www.big.example"], ["1.2.3.4"]),
             "other.example": ("other.example", [], ["151.101.1.1"])}

    def fake(h):
        if h in table:
            return table[h]
        raise OSError("nx")
    monkeypatch.setattr(S.socket, "gethostbyname_ex", fake)
    assert S.shopify_by_dns("https://shop.example")[0]
    assert S.shopify_by_dns("https://big.example")[0]                 # via www. and the myshopify CNAME
    assert not S.shopify_by_dns("https://other.example")[0]
    assert S.shopify_by_dns("https://nowhere.example") == (False, "no DNS")


def test_looks_fashion():
    assert S.looks_fashion([{"title": "Linen Dress"}, {"title": "Wool Coat"}, {"product_type": "Sneakers"}])[0]
    assert not S.looks_fashion([{"title": "Oak Table"}, {"title": "Lamp"}, {"title": "Coffee beans"}])[0]


def test_credit_cap_stops_discovery(tmp_path, monkeypatch):
    db = S.open_db(str(tmp_path))
    calls = []

    def fake_search(key, q, gl, page, num):
        calls.append(q)
        return [f"https://store{len(calls)}.example/products/x"], 1
    monkeypatch.setattr(S, "serper_search", fake_search)
    budget = S.Budget(db, run_credits=10, cap=7)                          # the lower of the two wins
    S.discover(db, "k", budget, set(), 10, 10_000, threading.Event(), pages=2)
    assert S.credits_used(db) <= 7 and len(calls) <= 7
    again = S.Budget(db, run_credits=1000, cap=7)                          # a later run cannot pass the cap
    S.discover(db, "k", again, set(), 10, 10_000, threading.Event(), pages=2)
    assert S.credits_used(db) <= 7


def test_skips_marketplaces_and_fleet_domains(tmp_path, monkeypatch):
    db = S.open_db(str(tmp_path))
    monkeypatch.setattr(S, "serper_search", lambda *a: (["https://www.amazon.com/x", "https://www.kith.com/a",
                                                         "https://new-store.example/products/y"], 1))
    S.discover(db, "k", S.Budget(db, 1, 10), {"kith.com"}, 10, 10, threading.Event(), pages=1)
    assert [r[0] for r in db.x("SELECT domain FROM stores")] == ["new-store.example"]


def test_job_tag():
    assert S.JOB == "harvester-serper"


def test_prune_keeps_only_urls_of_pushed(tmp_path):
    from hv import stock_push
    db = S.open_db(str(tmp_path))
    for u in ("https://a.example/products/1", "https://a.example/products/2"):
        db.save_product({"url": u, "title": "T", "images": []}, S.JOB, "shopify")
    stock_push.ensure_table(db)
    p1 = dict(db.x("SELECT * FROM products WHERE url=?", ("https://a.example/products/1",)).fetchone())
    stock_push.record(db, p1["url"], "a", p1["scraped_at"], "created")
    assert S.prune_pushed(db) == 1
    assert db.x("SELECT COUNT(*) FROM products").fetchone()[0] == 1          # product 2 still waits for Stock
    assert db.known("https://a.example/products/1")                         # never saved twice


def test_waiting_counts_only_unanswered_and_pause_returns(tmp_path):
    from hv import stock_push
    db = S.open_db(str(tmp_path))
    for u in ("https://a.example/products/1", "https://a.example/products/2", "https://a.example/products/3"):
        db.save_product({"url": u, "title": "T", "images": []}, S.JOB, "shopify")
    stock_push.ensure_table(db)
    p1 = dict(db.x("SELECT * FROM products WHERE url=?", ("https://a.example/products/1",)).fetchone())
    stock_push.record(db, p1["url"], "a", p1["scraped_at"], "created")
    assert S.waiting_for_stock(db) == 2                                     # answered-but-unpruned not counted
    stop = threading.Event()
    S.wait_for_stock(db, 3, stop)                                           # under the limit -> no pause
    stop.set()
    S.wait_for_stock(db, 2, stop)                                           # at the limit, stop set -> returns
