from curl_cffi import CurlHttpVersion

from hv.net import Http


class FakeResp:
    status_code, text, content = 200, "ok", b"ok"


class FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kw):
        self.calls.append(kw.get("http_version"))
        if kw.get("http_version") != CurlHttpVersion.V1_1:
            raise RuntimeError("Failed to perform, curl: (16) Error in the HTTP2 framing layer.")
        return FakeResp()


def test_http2_error_retries_over_http11_and_remembers():
    h = Http({})
    h.h1_domains = set()
    s = FakeSession()
    h.sessions["shop.example"] = s
    assert h.get("https://shop.example/a") == (200, "ok")
    assert h.get_bytes("https://shop.example/b") == (200, b"ok")
    assert s.calls == [None, CurlHttpVersion.V1_1, CurlHttpVersion.V1_1]      # 2nd request goes straight to 1.1


def test_other_errors_are_raised():
    h = Http({})
    h.h1_domains = set()

    class Boom:
        def get(self, url, **kw):
            raise RuntimeError("curl: (28) Operation timed out")
    h.sessions["x.example"] = Boom()
    try:
        h.get("https://x.example/")
    except RuntimeError as e:
        assert "(28)" in str(e)
    else:
        raise AssertionError("expected the timeout to be raised")
