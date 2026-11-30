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
