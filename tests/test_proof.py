"""The public record: only the crowned strategy per market and only what it
has done since the crown; a market with no champion says so and shows no
leader; no strategy's dials leave the building; every answer says simulated.
No network.  Run: python tests/test_proof.py
"""
import os, sys, json, tempfile, builtins, datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_lab as lab
import korvus_proof as proof
lab.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="proof_test_"), "lab.db")
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 7, 22, 30, tzinfo=UTC)


def _quiet(fn):
    p = builtins.print
    builtins.print = lambda *a, **k: None
    try:
        return fn()
    finally:
        builtins.print = p


def _put(c, sid, sym, rs, start, lookback):
    c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                 VALUES (?,?,1,NULL,'momentum',?, 'active', ?, 'test', '{}', ?)""",
              (sid, sym, json.dumps({"target": 2.0, "stop": 1.0, "hold": 120, "session": "all", "protect": 0, "regime": "any",
                                     "lookback": lookback, "mz": 1.5}), start.isoformat(), lab.RULES))
    _trades(c, sid, sym, rs, start)


def _trades(c, sid, sym, rs, start):
    for k, r in enumerate(rs):
        e = start + dt.timedelta(hours=3 * k + 1)
        c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,exit_utc,exit_px,reason,pnl,status,note,init_stop_px,qty,risk_usd)
                     VALUES (?,?,'long',?,6900,6920,6890,?,?,6900,'target',?, 'closed','cleared the 2 hour high',6890,3,150)""",
                  (sid, sym, e.isoformat(), e.isoformat(), (e + dt.timedelta(hours=2)).isoformat(), r * 150.0))


STEADY = [1.5, -1, 2, 1.2, -1, 2, 1.5, -0.5, 2, -1, 1.8, 2, -1, 1.5, 2, -1, 2, 1.2, 1.5, -1, 2, 1.6]


def test_no_champion_shows_no_leader():
    lab.db_init()
    c = lab.db()
    for sym in ("MNQ", "MES"):
        lab.meta_set(c, f"rules_{sym}", lab.RULES)
    _put(c, "MNQ-900", "MNQ", STEADY[:8], NOW - dt.timedelta(days=6), 60)      # profitable, but not enough trades for a crown
    c.commit(); c.close()
    r = proof.public_record()
    assert r["simulated"] is True and "not advice" in r["note"] and r["started"]
    mnq = next(m for m in r["markets"] if m["sym"] == "MNQ")
    assert mnq["champion"] is None and mnq["record"] is None and mnq["trades"] == []


def test_champion_record_counts_only_after_the_crown():
    c = lab.db()
    _put(c, "MES-901", "MES", STEADY, NOW - dt.timedelta(days=6), 60)
    _put(c, "MES-902", "MES", [-1] * 12, NOW - dt.timedelta(days=6), 120)      # a bench strategy that must not appear
    c.commit()
    _quiet(lambda: lab.review(c, "MES", NOW))
    c.commit()
    crowned = lab._parse_utc(c.execute("SELECT promoted_utc FROM strategies WHERE id='MES-901'").fetchone()[0])
    c.close()
    r = proof.public_record()
    mes = next(m for m in r["markets"] if m["sym"] == "MES")
    assert mes["champion"]["id"] == "MES-901" and mes["champion"]["confirmed"] is False
    assert mes["champion"]["picked_on"]["trades"] == len(STEADY)               # how it was picked, shown apart
    assert mes["record"]["trades"] == 0 and mes["trades"] == []                # nothing since the crown yet
    c = lab.db()
    _trades(c, "MES-901", "MES", [2, -1, 1.5], crowned)
    _trades(c, "MES-902", "MES", [3, 3, 3], crowned)
    c.commit(); c.close()
    r = proof.public_record()
    mes = next(m for m in r["markets"] if m["sym"] == "MES")
    assert mes["record"]["trades"] == 3 and mes["record"]["wins"] == 2 and mes["record"]["pnl"] == 375.0
    assert len(mes["trades"]) == 3 and mes["trades"][0]["exit_utc"] > mes["trades"][-1]["exit_utc"]       # newest first
    assert {t["r"] for t in mes["trades"]} == {2.0, -1.0, 1.5} and mes["trades"][0]["why"] == "cleared the 2 hour high"
    assert mes["strategies_tried"] >= 2 and mes["luck_t"] > 0         # the review fills the bench, and all of it counts as tried
    assert len(proof.public_record(trade_limit=2)["markets"][-1]["trades"]) <= 2


def test_each_market_says_when_the_lab_last_had_a_price():
    """The lab runs every minute with or without a price, so asof_utc cannot
    show a stalled feed. The newest stored bar can, and so can the last minute
    the price moved, for a feed that stops but keeps handing over its last price."""
    r = proof.public_record()
    assert all(m["last_price_utc"] is None and m["last_change_utc"] is None for m in r["markets"])   # no bar on file: says so, never a guess
    c = lab.db()
    old = NOW - dt.timedelta(hours=20, seconds=12)
    lab.save_bar(c, "MES", old - dt.timedelta(minutes=1), 7299.0)
    lab.save_bar(c, "MES", old, 7300.0)                                        # MES: nothing stored for 20 hours
    lab.save_bar(c, "MNQ", old - dt.timedelta(minutes=1), 27000.0)
    lab.save_bar(c, "MNQ", old, 27010.0)                                       # MNQ: the price last moved 20 hours ago...
    for k in range(30, 0, -1):
        lab.save_bar(c, "MNQ", NOW - dt.timedelta(minutes=k), 27010.0)         # ...and the same price has landed every minute since
    c.commit(); c.close()
    r = proof.public_record()
    got = {m["sym"]: (m["last_price_utc"], m["last_change_utc"]) for m in r["markets"]}
    minute = lambda t: t.replace(second=0, microsecond=0).isoformat()
    assert got["MES"] == (minute(old), minute(old))
    assert got["MNQ"] == (minute(NOW - dt.timedelta(minutes=1)), minute(old))  # fresh bars, stale price: both are told
    c = lab.db()
    c.execute("DELETE FROM bars WHERE sym='MES'")
    lab.save_bar(c, "MES", NOW, 7300.0)                                        # one bar only: a price, and no move to date
    c.commit(); c.close()
    mes = next(m for m in proof.public_record()["markets"] if m["sym"] == "MES")
    assert mes["last_price_utc"] == minute(NOW) and mes["last_change_utc"] is None
    saved, lab.DB_PATH = lab.DB_PATH, lab.DB_PATH + ".missing"                 # no lab database: nothing to say, no error
    try:
        assert proof._last_price(lab) == {}
    finally:
        lab.DB_PATH = saved


def test_nothing_private_leaves():
    blob = json.dumps(proof.public_record())
    for word in ("params", "lookback", "MES-902", "MNQ-900", '"rules": "Go', "backtest", "retired_why", "27010", "7300.0"):
        assert word not in blob, word
    assert chr(0x2014) not in blob and chr(0x2013) not in blob


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL PROOF TESTS PASSED")
