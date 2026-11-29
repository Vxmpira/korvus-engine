"""Karasu futures tape: /api/feed/tape answers only with the shared key and
returns the live and delayed CME boards side by side. Offline.
Run: python tests/test_feed_tape.py"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_quotes as kq
import korvus_server as srv

KEY = "t" * 40
LIVE = {"MES": {"price": 6890.25, "chg_pct": 0.42, "high": 6901.5, "low": 6850.0, "open": 6861.0, "prev_close": 6861.5},
        "CL": {"price": 61.2, "chg_pct": -1.1, "high": 62.4, "low": 60.9, "open": 61.9, "prev_close": 61.9}}
DELAYED = {"MES": dict(LIVE["MES"], price=6885.0, delayed_asof=1795874400.0)}


def _fake_quotes(calls):
    def get_quotes(symbols, force_delayed=False):
        calls.append((tuple(symbols), force_delayed))
        out = {s: dict(v) for s, v in (DELAYED if force_delayed else LIVE).items() if s in symbols}
        out["_meta"] = {"provider": "x", "market_open": True, "futures_session": "rth", "holiday": None}
        return out
    return get_quotes


def test_key_is_required():
    cl = srv.app.test_client()
    os.environ.pop("KARASU_FEED_KEY", None)
    assert cl.get("/api/feed/tape").status_code == 403                      # off until the key is set
    assert cl.get("/api/feed/tape", headers={"X-Karasu-Key": ""}).status_code == 403
    os.environ["KARASU_FEED_KEY"] = KEY
    assert cl.get("/api/feed/tape").status_code == 403
    assert cl.get("/api/feed/tape", headers={"X-Karasu-Key": "wrong"}).status_code == 403
    assert cl.get("/api/feed/tape?key=" + KEY).status_code == 403           # header only, never the URL


def test_live_and_delayed_boards():
    os.environ["KARASU_FEED_KEY"] = KEY
    calls = []
    old = (kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age)
    kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age = "databento", _fake_quotes(calls), lambda: 0.84
    try:
        r = srv.app.test_client().get("/api/feed/tape", headers={"X-Karasu-Key": KEY})
        d = r.get_json()
        assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store", r.headers
        assert d["live"]["MES"]["price"] == 6890.25 and d["live"]["CL"]["chg_pct"] == -1.1, d["live"]
        assert d["delayed"] == {"MES": DELAYED["MES"]}, d["delayed"]
        assert "_meta" not in d["live"] and "_meta" not in d["delayed"]
        m = d["meta"]
        assert m["provider"] == "databento" and m["delay_min"] == kq.FREE_DELAY_MIN and m["delay_min"] >= 10, m
        assert m["futures_session"] == "rth" and m["bar_age_s"] == 0.8 and m["server_ts"] > 0, m
        roots = tuple(sorted(kq.DATABENTO_FUT))
        assert calls == [(roots, False), (roots, True)], calls              # futures roots only: no stock quotes
    finally:
        kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age = old


def test_other_provider_serves_nothing():
    os.environ["KARASU_FEED_KEY"] = KEY
    calls = []
    old = (kq.QUOTES_PROVIDER, kq.get_quotes)
    kq.QUOTES_PROVIDER, kq.get_quotes = "finnhub", _fake_quotes(calls)
    try:
        d = srv.app.test_client().get("/api/feed/tape", headers={"X-Karasu-Key": KEY}).get_json()
        assert d["live"] == {} and d["delayed"] == {} and "databento" in d["meta"]["note"], d
        assert calls == [], calls                                           # never spends the stock quote allowance
    finally:
        kq.QUOTES_PROVIDER, kq.get_quotes = old


class _FakeClient:
    """Stands in for the Databento client: the extra roots and each contract's last-traded time."""
    def __init__(self, broken=False):
        self.broken = broken

    def get(self, roots):
        if self.broken:
            raise RuntimeError("extra session down")
        return {r: v for r, v in {"NG": {"price": 4.523, "chg_pct": 1.2, "high": 4.6, "low": 4.4, "open": 4.45, "prev_close": 4.47}}.items() if r in roots}

    def get_delayed(self, roots, delay_sec):
        assert delay_sec == kq.FREE_DELAY_MIN * 60, delay_sec
        return {r: v for r, v in {"LE": {"price": 228.45, "chg_pct": 0.3, "delayed_asof": 1795874400.0}}.items() if r in roots}

    def last_ts(self, roots):
        return {r: t for r, t in {"MES": 1795875304.44, "NG": 1795875300.0}.items() if r in roots}


def test_extra_roots_and_last_traded_times():
    import korvus_databento as kd
    os.environ["KARASU_FEED_KEY"] = KEY
    old = (kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age, kd.get_client, kd.DATABENTO_EXTRA_ROOTS)
    kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age = "databento", _fake_quotes([]), lambda: 0.84
    kd.DATABENTO_EXTRA_ROOTS = ["NG", "BZ", "LE", "GF", "HE"]
    try:
        kd.get_client = lambda key="": _FakeClient()
        d = srv.app.test_client().get("/api/feed/tape", headers={"X-Karasu-Key": KEY}).get_json()
        assert d["live"]["NG"]["price"] == 4.523 and d["live"]["NG"]["ts"] == 1795875300.0, d["live"]
        assert d["live"]["MES"]["ts"] == 1795875304.4 and "ts" not in d["live"]["CL"], d["live"]     # only contracts with a bar get a time
        assert d["delayed"]["LE"]["price"] == 228.45 and d["delayed"]["MES"]["price"] == 6885.0, d["delayed"]
        assert "extra_error" not in d["meta"]
        # the extra session being down never costs the board
        kd.get_client = lambda key="": _FakeClient(broken=True)
        r = srv.app.test_client().get("/api/feed/tape", headers={"X-Karasu-Key": KEY})
        d = r.get_json()
        assert r.status_code == 200 and d["live"]["MES"]["price"] == 6890.25 and "NG" not in d["live"], d
        assert d["meta"]["extra_error"] == "RuntimeError" and d["meta"]["futures_session"] == "rth", d["meta"]
        # switched off: the board alone, still with its times
        kd.DATABENTO_EXTRA_ROOTS = []
        kd.get_client = lambda key="": _FakeClient()
        d = srv.app.test_client().get("/api/feed/tape", headers={"X-Karasu-Key": KEY}).get_json()
        assert sorted(d["live"]) == ["CL", "MES"] and d["live"]["MES"]["ts"] == 1795875304.4, d["live"]
    finally:
        kq.QUOTES_PROVIDER, kq.get_quotes, kq._databento_feed_age, kd.get_client, kd.DATABENTO_EXTRA_ROOTS = old


if __name__ == "__main__":
    for n in ("test_key_is_required", "test_live_and_delayed_boards", "test_other_provider_serves_nothing",
              "test_extra_roots_and_last_traded_times"):
        globals()[n](); print("ok", n)
