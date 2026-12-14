"""Korvus Crypto Compass: parsers, exclusions, the score, the risk-off cap,
the daily snapshot and report card, the read API and the Operator gate.
No network: every provider response here is a fixture in the documented shape.
Run: python tests/test_crypto.py
"""
import datetime as dt, json, os, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="crypto_")
os.environ["ADMIN_USERNAMES"] = "boss"
import korvus_crypto as cr
cr.DB_PATH = os.path.join(TMP, "crypto.db")
cr.KORVUS_DB = os.path.join(TMP, "none.db")


def ms(day):
    return int(dt.datetime.combine(day, dt.time(12), dt.timezone.utc).timestamp() * 1000)


def mrow(cid, sym, name, price, c30=0.1, **kw):
    r = {"id": cid, "symbol": sym, "name": name, "current_price": price, "market_cap": 5e10, "total_volume": 2e9,
         "market_cap_rank": 5, "price_change_percentage_24h_in_currency": 1.5,
         "price_change_percentage_7d_in_currency": 4.0, "price_change_percentage_30d_in_currency": c30 * 100,
         "price_change_percentage_200d_in_currency": 20.0, "price_change_percentage_1y_in_currency": 50.0,
         "ath": price * 1.5, "ath_change_percentage": -33.0, "circulating_supply": 1e9, "max_supply": None,
         "sparkline_in_7d": {"price": [price * (1 + i / 1000) for i in range(168)]}}
    r.update(kw)
    return r


def test_parsers():
    p = cr.parse_market_row(mrow("solana", "sol", "Solana", 150.0))
    assert p["symbol"] == "SOL" and p["price"] == 150.0 and abs(p["chg30"] - 0.10) < 1e-9 and abs(p["chg24"] - 0.015) < 1e-9
    assert len(p["spark"]) == 56                                    # 168 hourly points thinned to every 3rd
    today = dt.date.today()
    j = {"prices": [[ms(today - dt.timedelta(days=2 - i)), 100 + i] for i in range(3)] + [[ms(today) + 1000, 103]],
         "total_volumes": [[ms(today), 5e8]]}
    h = cr.parse_history(j)
    assert [x[1] for x in h] == [100, 101, 103] and h[-1][2] == 5e8   # last print of the day wins
    hl = cr.parse_hyperliquid([{"universe": [{"name": "BTC"}, {"name": "kPEPE"}, {"name": "OLD", "isDelisted": True}]},
                               [{"funding": "0.0000125", "openInterest": "1000", "markPx": "90000"},
                                {"funding": "-0.00002", "openInterest": "5", "markPx": "0.01"},
                                {"funding": "0", "openInterest": "1", "markPx": "1"}]])
    assert hl["BTC"]["oi_usd"] == 9e7 and "OLD" not in hl
    assert cr.hl_lookup(hl, "pepe")["name"] == "kPEPE" and cr.hl_lookup(hl, "DOGE") is None
    f = cr.parse_fng({"data": [{"value": "72", "value_classification": "Greed", "timestamp": "1765584000"}]})
    assert f[0]["v"] == 72 and f[0]["label"] == "Greed" and f[0]["day"]
    assert cr.parse_hyperliquid({"bad": 1}) == {}


def test_exclusions():
    assert cr.is_excluded(mrow("tether", "usdt", "Tether", 1.0, c30=0.0), set())
    assert cr.is_excluded(mrow("x", "abc", "Some Dollar", 0.999, c30=0.001), set())     # walks like a dollar
    assert cr.is_excluded(mrow("wrapped-bitcoin", "wbtc", "Wrapped Bitcoin", 90000), set())
    assert cr.is_excluded(mrow("lido", "steth", "Lido Staked Ether", 3000), set())
    assert cr.is_excluded(mrow("newstable", "nst", "New", 1.0, c30=0.0), {"newstable"})
    assert not cr.is_excluded(mrow("bitcoin", "btc", "Bitcoin", 90000), set())
    assert not cr.is_excluded(mrow("algo", "algo", "Algorand", 1.01, c30=0.25), set())    # near $1 but it moves


def history(n, start, step):
    today = dt.date.today()
    return [[(today - dt.timedelta(days=n - 1 - i)).isoformat(), start * (1 + step) ** i, 1e9] for i in range(n)]


def test_history_stats():
    st = cr.history_stats(history(365, 100, 0.002))
    assert st["hist_days"] == 365 and st["ma200"] < st["ma50"] < st["ma20"]
    assert st["ma50_slope"] > 0 and abs(st["pos1y"] - 1) < 1e-9 and abs(st["dd1y"]) < 1e-9 and st["ret90"] > 0
    assert st["vol30"] is not None and st["vol30"] < 0.1               # smooth line, near zero swings
    assert cr.history_stats(history(10, 100, 0.01)) == {"hist_days": 10}
    old = [[d, p, v] for d, p, v in history(30, 100, 0.0)]
    old = [[(dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat(), p, v] for d, p, v in old]
    assert cr.history_stats(old, 200)["hist_days"] == 31               # today's price appended once
    assert cr.history_stats(history(30, 100, 0.0), 200)["hist_days"] == 30   # history already has today


def coin(cid="ethereum", price=110.0, up=True, **kw):
    c = {"id": cid, "symbol": cid[:3].upper(), "price": price, "ma20": 100.0, "ma50": 95.0, "ma200": 80.0,
         "ma50_slope": 0.03, "pos1y": 0.85, "chg7": 0.06, "chg30": 0.15, "ret90": 0.30, "chg24": 0.01,
         "vol24": 2e9, "mcap": 4e10, "vol30": 0.6, "dd1y": -0.10, "perp": "ETH", "funding": 0.00001,
         "oi_chg24": 0.05}
    if not up:
        c.update(price=60.0, ma20=70.0, ma50=75.0, ma200=90.0, ma50_slope=-0.05, pos1y=0.1, chg7=-0.12,
                 chg30=-0.25, ret90=-0.40, dd1y=-0.70, vol30=1.4, funding=0.00008, chg24=-0.03)
    c.update(kw)
    return c


BTC = {"id": "bitcoin", "price": 90000, "ma200": 80000, "chg30": 0.05, "ret90": 0.10}


def test_score():
    on = cr.market_regime(BTC, [])
    good = cr.score_coin(coin(), BTC, on)
    assert good["read"] == "bull" and good["score"] >= 62 and good["coverage"] == 1.0, good
    assert [p["key"] for p in good["parts"]] == list(cr.WEIGHTS) and all(p["notes"] for p in good["parts"])
    bad = cr.score_coin(coin("dogecoin", up=False), BTC, on)
    assert bad["read"] == "bear" and bad["score"] < 38 and bad["tier"] == "Weak", bad
    # stretched momentum is marked down
    hot = cr.score_coin(coin(chg7=0.6, chg30=1.4), BTC, on)
    mom = next(p for p in hot["parts"] if p["key"] == "momentum")
    assert mom["value"] <= 60 and any("Stretched" in n for n in mom["notes"])
    # hot funding is a warning
    crowd = cr.score_coin(coin(funding=0.0001), BTC, on)
    pos = next(p for p in crowd["parts"] if p["key"] == "positioning")
    assert pos["value"] < 40 and "crowded" in pos["notes"][0]
    # bitcoin is the benchmark, not scored against itself
    b = cr.score_coin(dict(coin("bitcoin"), id="bitcoin"), BTC, on)
    assert next(p for p in b["parts"] if p["key"] == "strength")["notes"] == ["Bitcoin is the benchmark"]
    # too little data stays Building
    thin = cr.score_coin({"id": "x", "price": 1.0, "vol24": 1e8}, BTC, on)
    assert thin["tier"] == "Building" and thin["read"] == "neut"


def test_risk_off_cap():
    off = cr.market_regime(dict(BTC, price=70000), [{"v": 15, "label": "Extreme Fear", "day": ""}] * 8)
    assert off["risk_off"] and off["fng"] == 15 and len(off["notes"]) == 2
    s = cr.score_coin(coin(pos1y=0.6, chg30=0.08, chg7=0.03, ret90=0.12, funding=0.00003, vol30=0.8, dd1y=-0.25), BTC, off)
    assert 62 <= s["score"] < 75 and cr.score_coin(coin(pos1y=0.6, chg30=0.08, chg7=0.03, ret90=0.12, funding=0.00003,
                                                         vol30=0.8, dd1y=-0.25), BTC, cr.market_regime(BTC, []))["read"] == "bull"
    assert s["score"] < 75 and s["read"] == "neut"                      # good, but not good enough in risk-off
    top = cr.score_coin(coin(pos1y=1.0, chg30=0.4, ret90=0.7, chg7=0.15, vol30=0.4, dd1y=-0.02,
                             funding=-0.00002, vol24=5e9, mcap=1.5e11), BTC, off)
    assert top["score"] >= 75 and top["read"] == "bull", top


def seed(day_prices, read_of=lambda cid: "bull"):
    cr.db_init()
    c = cr.db()
    c.execute("DELETE FROM snaps")
    for day, prices in day_prices.items():
        for i, (cid, p) in enumerate(prices.items(), 1):
            c.execute("INSERT INTO snaps VALUES(?,?,?,?,?,?,?,?)", (day, cid, cid.upper(), i, 70 - i, "Strong", read_of(cid), p))
    c.commit()
    c.close()


def test_track_record():
    d0 = dt.date(2026, 11, 1)
    days = {(d0 + dt.timedelta(days=k)).isoformat(): {"bitcoin": 100.0 * (1.01 ** k), "alpha": 10.0 * (1.03 ** k),
                                                       "beta": 5.0 * (0.98 ** k)} for k in range(8)}
    seed(days, lambda cid: {"alpha": "bull", "beta": "bear", "bitcoin": "neut"}[cid])
    rec = cr.track_record()
    assert rec["days_saved"] == 8 and rec["since"] == "2026-11-01"
    h7 = rec["horizons"][0]
    assert h7["days"] == 7 and h7["windows"] == 1
    assert abs(h7["strong"]["avg"] - (1.03 ** 7 - 1)) < 1e-3 and h7["strong"]["beat_btc"] == 1.0
    assert h7["weak"]["avg"] < 0 and h7["weak"]["beat_btc"] == 0.0 and h7["top10"]["n"] == 3
    assert rec["horizons"][1]["windows"] == 0 and rec["horizons"][1]["strong"] == {"n": 0}


def fill_board():
    cr.db_init()
    c = cr.db()
    c.execute("DELETE FROM coins")
    c.commit()
    now = cr.iso()
    for i in range(12):
        cid = "bitcoin" if i == 0 else f"coin{i}"
        f = coin(cid, up=(i % 3 != 0) or i == 0)
        f.update(symbol=cid[:4].upper(), name=cid.title(), mcap_rank=i + 1, market_utc=now, active=1,
                 hist=[[d, p] for d, p, _ in history(60, 50, 0.003)], spark=[1, 2, 3])
        cr.save_fields(cid, f, c)
    c.commit()
    c.close()
    cr.rescore()


def test_snapshot_and_api():
    fill_board()
    cr.meta_set("snap_day", "")
    n = cr.take_snapshot()
    assert n == 12 and cr.take_snapshot() == 0                         # once a day
    d = cr.api_list()
    assert len(d["coins"]) == 12 and not d["building"] and d["record"]["days_saved"] >= 1
    x = next(c for c in d["coins"] if c["id"] == "coin1")
    assert x["sc"] is not None and x["perp"] and abs(x["fa"] - 0.00001 * 24 * 365) < 1e-9 and x["sp_"] == [1, 2, 3]
    assert "research, not investment advice" in d["disclaimer"]
    one = cr.api_coin("COIN1")
    assert one["id"] == "coin1" and one["history_scores"] and one["link"].endswith("/coin1")
    assert one["news"] == [] and len(one["hist"]) == 60 and "oi_ring" not in one
    assert cr.api_coin("../etc") is None and cr.api_coin("nope") is None
    st = cr.admin_status()
    assert st["coins"] == 12 and st["scored"] == 12


def test_gate():
    import korvus_auth as auth
    auth.DB_PATH = os.path.join(TMP, "users.db")
    import korvus_server as srv
    srv.app.config["TESTING"] = True

    class U:
        is_authenticated = True
        def __init__(self, name, tier): self.username, self.tier, self.id = name, tier, 1

    def as_user(user):
        srv.app.login_manager._request_callback = None
        srv.app.login_manager._user_callback = lambda uid: user
        c = srv.app.test_client()
        if user:
            with c.session_transaction() as s:
                s["_user_id"] = "1"; s["_fresh"] = True
        return c

    fill_board()
    os.environ["CRYPTO_FREE"] = "0"
    out = as_user(None)
    assert out.get("/crypto").status_code in (302, 401)
    assert out.get("/api/crypto/list").status_code == 401
    free = as_user(U("joe", "free"))
    r = free.get("/crypto")
    assert r.status_code == 302 and r.headers["Location"].endswith("/upgrade?from=crypto")
    for path in ("/api/crypto/list", "/api/crypto/coin/bitcoin", "/api/crypto/record"):
        r = free.get(path)
        assert r.status_code == 403 and r.get_json()["error"] == "operator_required", path
    pro = as_user(U("ann", "pro"))
    assert pro.get("/crypto").status_code == 200
    r = pro.get("/api/crypto/list")
    assert r.status_code == 200 and len(r.get_json()["coins"]) == 12
    assert pro.get("/api/crypto/coin/bitcoin").get_json()["id"] == "bitcoin"
    assert pro.get("/api/crypto/coin/nope").status_code == 404
    assert "horizons" in pro.get("/api/crypto/record").get_json()
    assert as_user(U("boss", "free")).get("/crypto").status_code == 200            # owner
    os.environ["CRYPTO_FREE"] = "1"
    assert as_user(U("joe", "free")).get("/crypto").status_code == 200
    assert as_user(None).get("/api/crypto/list").status_code == 401                # still needs a login
    os.environ["CRYPTO_FREE"] = "0"
    dash = open(os.path.join(ROOT, "korvus_dashboard.html"), encoding="utf-8").read()
    assert "cryptoBtn" in dash and "/upgrade?from=crypto" in dash


def test_coin_news():
    import sqlite3
    path = os.path.join(TMP, "korvus.db")
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE items (id TEXT, created_at TEXT, source_name TEXT, url TEXT, headline TEXT, title TEXT,
                   summary TEXT, direction TEXT, impact TEXT, instruments TEXT, noise INTEGER, processed INTEGER)""")
    now = cr.iso()
    rows = [("a", "Bitcoin slides below $80,000", '["BTC"]', 0), ("b", "Crypto market sheds $200B overnight", '["BTC"]', 0),
            ("c", "Nasdaq rallies on chip earnings", '["NQ"]', 0), ("d", "Bitcoin could 100x, says promoter", '["BTC"]', 1),
            ("e", "Ether ETF inflows jump", '["ETH"]', 0)]
    for i, h, inst, noise in rows:
        con.execute("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?,?,1)", (i, now, "CoinDesk", "u", h, "", "", "neut", "low", inst, noise))
    con.commit(); con.close()
    cr.KORVUS_DB = path
    try:
        btc = [n["title"] for n in cr.korvus_news({"name": "Bitcoin", "symbol": "BTC"})]
        assert sorted(btc) == ["Bitcoin slides below $80,000", "Crypto market sheds $200B overnight"], btc   # tag match, no noise
        assert [n["title"] for n in cr.korvus_news({"name": "Ethereum", "symbol": "ETH"})] == ["Ether ETF inflows jump"]
        assert cr.korvus_news({"name": "Dogecoin", "symbol": "DOGE"}) == []
    finally:
        cr.KORVUS_DB = os.path.join(TMP, "none.db")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL CRYPTO TESTS PASSED")
