import fcntl
import os

from hv import stock_push
from hv.adapters import shop_brand


def test_code_vendor_becomes_store_name():
    u = "https://www.edikted.com/products/s29416_gray-melange"
    assert shop_brand("S29416_GRAY-MELANGE", "s29416_gray-melange", u) == "Edikted"
    assert shop_brand("ACC0386_BURGUNDY", "acc0386_burgundy", u) == "Edikted"
    assert shop_brand("", "x", "https://kith.com/products/x") == "Kith"
    for real in ("Nike", "A-COLD-WALL*", "1'618", "2-Bizzy", "98 Coast", "Aimé Leon Dore", "K2"):
        assert shop_brand(real, "some-handle", u) == real


def test_second_push_sends_nothing_while_one_runs(tmp_path):
    cfg = {"storage": {"dir": str(tmp_path)}, "stock": {"api_key": "k"}}
    with open(os.path.join(tmp_path, "stock-push.lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = stock_push.push(None, cfg, poster=lambda *a, **k: 1 / 0)
    assert r["sent"] == 0 and "another push is running" in r["errors"][0]


class _Resp:
    def __init__(self, code):
        self.status_code, self.text = code, ""

    def json(self):
        return {"message": "x"}


def _session(outcomes):
    calls = []

    class S:
        def post(self, *a, **k):
            calls.append(1)
            o = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
            if isinstance(o, Exception):
                raise o
            return _Resp(o)
    return S(), calls


def test_read_timeout_and_gateway_errors_are_not_resent(monkeypatch):
    import requests
    monkeypatch.setattr(stock_push.time, "sleep", lambda s: None)
    scfg = {"url": "https://s", "api_key": "k"}
    for o in (requests.ReadTimeout("Read timed out"), 504, 502):
        s, calls = _session([o, 200])
        r = stock_push.post_bulk(scfg, "site", [{}], False, session=s)
        assert not r["ok"] and len(calls) == 1


def test_connect_errors_and_503_are_retried(monkeypatch):
    import requests
    monkeypatch.setattr(stock_push.time, "sleep", lambda s: None)
    scfg = {"url": "https://s", "api_key": "k"}
    for o in (requests.ConnectTimeout("connect"), 503):
        s, calls = _session([o, 200])
        r = stock_push.post_bulk(scfg, "site", [{}], False, session=s)
        assert r["ok"] and len(calls) == 2


def test_parallel_push_sends_each_row_once(tmp_path):
    import threading as th
    db = __import__("serper_harvest").open_db(str(tmp_path))
    for n in range(7):
        db.save_product({"url": f"https://a.example/products/{n}", "title": f"Tee {n}", "brand": "Acme",
                         "price": 10, "currency": "EUR", "sizes": ["M"], "images": ["https://a.example/i.jpg"],
                         "description": "d"}, "harvester-serper", "shopify")
    sent, lk = [], th.Lock()

    def poster(scfg, site, rows, dry_run, **kw):
        with lk:
            sent.extend(r.get("externalId") or r.get("sourceUrl") or r.get("url") or id(r) for r in rows)
        return {"ok": True, "data": {"results": [{"index": i, "status": "created"} for i in range(len(rows))]}}

    cfg = {"storage": {"dir": str(tmp_path)}, "stock": {"api_key": "k", "batch": 2, "parallel": 3}, "jobs": []}
    r = stock_push.push(db, cfg, poster=poster, brand_loader=lambda s: None)
    assert r["sent"] == r["created"] == len(sent) == 7 == len(set(map(str, sent)))
    assert stock_push.push(db, cfg, poster=poster, brand_loader=lambda s: None)["sent"] == 0   # nothing twice
