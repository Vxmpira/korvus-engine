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


def test_nothing_private_leaves():
    blob = json.dumps(proof.public_record())
    for word in ("params", "lookback", "MES-902", "MNQ-900", '"rules": "Go', "backtest", "retired_why"):
        assert word not in blob, word
    assert chr(0x2014) not in blob and chr(0x2013) not in blob


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL PROOF TESTS PASSED")
