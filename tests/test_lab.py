"""The futures lab under the quantitative rules: the scalping and swing eras are
retired on the record, the quant bench still only takes swing-sized trades (at
most two a day each, never after 3:30 PM ET, never across the 5 PM maintenance
hour), every trade is sized by risk, new rule sets are replayed on stored tape
before they get a seat, and the replay prices a trade exactly like the live
tick does. No network.  Run: python tests/test_lab.py
"""
import os, sys, json, math, random, tempfile, builtins, datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_lab as lab
lab.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="lab_test_"), "lab.db")
UTC = dt.timezone.utc
NEWS = []


def _quiet(fn):
    p = builtins.print
    builtins.print = lambda *a, **k: None
    try:
        return fn()
    finally:
        builtins.print = p


def _old_bench():
    """A database as the earlier eras left it: a first-generation scalper and a
    swing strategy, each with a trade open."""
    lab.db_init()
    c = lab.db()
    t = dt.datetime(2026, 11, 13, 15, 0, tzinfo=UTC).isoformat()
    c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                 VALUES ('MNQ-001','MNQ',1,NULL,'breakout',?, 'retired', ?, 'first', '{}', 'v1-scalp')""",
              (json.dumps({"target": 0.8, "stop": 0.5, "hold": 15, "session": "all", "lookback": 15}), t))
    c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,exit_utc,exit_px,reason,pnl,status,note)
                 VALUES ('MNQ-001','MNQ','long',?,28290,28300,28280,?,?,28295,'rules changed',8.6,'closed','old')""", (t, t, t))
    swing = {"target": 2.0, "stop": 1.0, "hold": 180, "session": "all", "protect": 1, "lookback": 120, "buffer": 0.2}
    c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                 VALUES ('MNQ-002','MNQ',1,NULL,'breakout',?, 'champion', ?, 'swing', '{}', 'v2-swing')""", (json.dumps(swing), t))
    c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,status,note,init_stop_px,mfe,mae)
                 VALUES ('MNQ-002','MNQ','long',?,28290,28390,28240,?, 'open','swing',28240,0,0)""", (t, t))
    c.execute("INSERT INTO meta (k,v) VALUES ('seq_MNQ','2')")
    c.execute("INSERT INTO meta (k,v) VALUES ('rules_MNQ','v2-swing')")
    c.commit(); c.close()


def test_dials_are_swing_sized():
    assert min(lab.GRID["hold"]) >= 90 and min(lab.GRID["lookback"]) >= 60
    assert {"momentum", "rel_value", "pullback", "breakout", "open_range", "news_follow", "news_fade"} == set(lab.FAMILY_DIALS)
    rng = random.Random(1)
    seen = set()
    for _ in range(400):
        fam, p = lab.random_params(rng)
        seen.add(fam)
        assert p["target"] >= p["stop"], (fam, p)
        assert p["regime"] in ("any", "calm", "fast")
        assert not (fam == "open_range" and p["session"] == "all")
        d = lab.describe(fam, p)
        assert "hour" in d and "flat before 5 PM" in d and "Sized to risk" in d
        q, _ = lab.mutate(rng, fam, p)
        assert q["target"] >= q["stop"] and not (fam == "open_range" and q["session"] == "all")
    assert seen == set(lab.FAMILY_DIALS)


def test_sessions():
    et = lambda d, h, m=0: dt.datetime(2026, 11, d, h, m, tzinfo=lab.ET)      # Nov 2026: 16th is a Monday
    assert lab.can_enter(et(16, 10)) and lab.can_enter(et(16, 15, 29)) and not lab.can_enter(et(16, 15, 30))
    assert not lab.can_enter(et(16, 17, 30)) and lab.can_enter(et(16, 18, 0))
    assert lab.must_flat(et(16, 16, 55)) and not lab.must_flat(et(16, 16, 54))
    assert lab.trading_day(et(15, 19)) == lab.trading_day(et(16, 10)) == "2026-11-16"
    assert lab.session_start(et(16, 1), "asia") == et(15, 18) and lab.session_start(et(16, 11), "ny") == et(16, 9, 30)


def test_sizing_and_scores():
    m = lab.MARKETS["MES"]
    p = {"target": 2.0, "stop": 1.0}
    fill, tgt, stp, qty, risk = lab.plan_entry("long", 6900.0, p, 10.0, m)          # $50 a contract at the stop
    assert (fill, tgt, stp) == (6900.25, 6920.25, 6890.25) and qty == 3 and risk == 150.0
    assert lab.plan_entry("short", 6900.0, p, 2.0, m)[3] == lab.MAX_QTY             # tight stop: capped
    f2 = lab.plan_entry("long", 28300.0, p, 120.0, lab.MARKETS["MNQ"])
    assert f2[3] == 1 and f2[4] == 240.0                                           # wide stop: one contract, real risk on file
    t = {"side": "long", "entry_px": fill, "qty": qty}
    assert lab.exit_fill(t, 6910.25, m) == (6910.0, round(9.75 * 5 * 3 - 1.4 * 3, 2))
    mk = lambda r: {"pnl": r * 100.0, "risk_usd": 100.0, "entry_utc": "2026-11-16T15:00:00+00:00", "exit_utc": "2026-11-16T17:00:00+00:00"}
    s = lab.stats([mk(r) for r in (1.0, -1.0, 2.0, 1.0, -0.5, 1.5)])
    rs = [1.0, -1.0, 2.0, 1.0, -0.5, 1.5]
    mean = sum(rs) / 6
    sd = math.sqrt(sum((x - mean) ** 2 for x in rs) / 5)
    assert s["exp_r"] == round(mean, 3) and abs(s["t_stat"] - mean / (sd / math.sqrt(6))) < 0.01 and s["total_r"] == 4.0
    assert lab.stats([mk(1.0)])["t_stat"] is None and lab.stats([])["exp_r"] is None
    old = {"pnl": 30.0, "sym": "MNQ", "entry_px": 28300.0, "init_stop_px": 28285.0, "entry_utc": "x", "exit_utc": "x"}
    assert lab._risk(old) == 30.0                                                  # a one-contract trade from before sizing
    assert 2.5 < lab.luck_bar(30) < 2.7 and lab.luck_bar(1) == 0.0


def test_tape_numbers():
    rng = random.Random(3)
    bars, peer, a, b = [], {}, 28000.0, 6800.0
    for k in range(700):
        g = rng.gauss(0, 1)
        a += 4 * (0.9 * g + 0.4 * rng.gauss(0, 1))
        b += 0.97 * (0.9 * g + 0.4 * rng.gauss(0, 1))
        bars.append((1_795_000_000 + 60 * k, round(a * 4) / 4))
        peer[bars[-1][0]] = round(b * 4) / 4
    tp = lab.Tape(bars, 0.25, peer)
    i = len(tp) - 1
    assert 20 < tp.unit(i) < 50 and tp.unit(10) is None and tp.regime(i) in ("calm", "normal", "fast")
    z = tp.gap_z(i, 240)
    assert z is not None and abs(z) < 6
    bars2 = bars[:-1] + [(bars[-1][0], bars[-1][1] + 60.0)]                         # this market jumps, its sister does not
    z2 = lab.Tape(bars2, 0.25, peer).gap_z(i, 240)
    assert z2 > z + 2 and lab.signal("rel_value", {"lookback": 240, "rv_z": 2.0}, {}, lab.Tape(bars2, 0.25, peer), i, 30.0, [], None)[0] == "short"
    assert lab.Tape(bars, 0.25).gap_z(i, 240) is None                               # no sister tape, no signal
    up = bars[:-1] + [(bars[-1][0], bars[-61][1] + 100.0)]
    assert lab.signal("momentum", {"lookback": 60, "mz": 2.0}, {}, lab.Tape(up, 0.25), i, 30.0, [], None)[0] == "long"
    flat = [(t, 100.0) for t, _ in bars]
    assert not lab.Tape(flat, 0.25).live(i) and lab.Tape(bars, 0.25).live(i)


def test_two_weeks_of_quant():
    _old_bench()
    rng = random.Random(11)
    px = {"MNQ": 28300.0, "MES": 6900.0}
    news, n = NEWS, 0
    t = dt.datetime(2026, 11, 15, 23, 0, tzinfo=UTC)                          # Sunday 6 PM ET
    end = t + dt.timedelta(days=9)
    def run():
        nonlocal t, n
        while t < end:
            g = rng.gauss(0, 1)                                               # the two indexes share most of every move
            for s in px:
                drift = 0.0
                for it in news[-3:]:
                    age = (t - dt.datetime.fromisoformat(it["created_at"])).total_seconds() / 60
                    if 0 <= age < 40:
                        drift += (1 if it["direction"] == "bull" else -1) * (0.9 if s == "MNQ" else 0.25)
                step = (0.85 * g + 0.53 * rng.gauss(0, 1)) * (4.0 if s == "MNQ" else 1.0)
                px[s] = round((px[s] + drift + step) * 4) / 4
            if rng.random() < 0.004:
                news.append({"id": f"n{n}", "created_at": t.isoformat(), "headline": "Fed speaker surprises on rates",
                             "impact": rng.choice(["high", "med"]), "direction": rng.choice(["bull", "bear"]),
                             "instruments": json.dumps(["MNQ", "MES"]), "confidence": rng.choice([55, 65, 75, 85])})
                n += 1
            q = {"MNQ": {"price": px["MNQ"], "asof": t.timestamp()}, "MES": {"price": px["MES"], "asof": t.timestamp()},
                 "_meta": {"provider": "databento"}}
            lab.tick(t, lambda syms: q, lambda since: [x for x in news if dt.datetime.fromisoformat(x["created_at"]) >= since])
            t += dt.timedelta(minutes=1)
    _quiet(run)

    c = lab.db()
    old = dict(c.execute("SELECT * FROM strategies WHERE id='MNQ-001'").fetchone())
    assert old["status"] == "retired" and old["era"] == lab.OLD_ERA
    sw = dict(c.execute("SELECT * FROM strategies WHERE id='MNQ-002'").fetchone())
    assert sw["status"] == "retired" and "quantitative" in sw["retired_why"] and sw["era"] == lab.SWING_ERA and sw["promoted_utc"] is None
    ot = dict(c.execute("SELECT * FROM trades WHERE strat='MNQ-002'").fetchone())
    assert ot["status"] == "closed" and ot["reason"] == "rules changed"
    new = [dict(r) for r in c.execute("SELECT * FROM strategies WHERE era=?", (lab.RULES,))]
    gen1 = [s for s in new if s["sym"] == "MNQ" and s["gen"] == 1]
    assert len(gen1) >= lab.POPULATION and all(s["id"] not in ("MNQ-001", "MNQ-002") for s in new)
    heir = [s for s in new if "carries the rules of MNQ-002" in s["why"]]
    assert len(heir) == 1 and heir[0]["family"] == "breakout" and json.loads(heir[0]["params"])["regime"] == "any"
    assert {s["family"] for s in new if s["sym"] == "MES" and s["gen"] == 1 and "First generation" in s["why"]} == set(lab.FAMILY_DIALS)
    tested = [s for s in new if s["backtest"]]
    assert tested and all(json.loads(s["backtest"])["days"] >= 0.6 and "replayed on" in s["why"] for s in tested)
    trades = [dict(r) for r in c.execute("SELECT t.* FROM trades t JOIN strategies s ON s.id=t.strat WHERE s.era=? AND t.status='closed'", (lab.RULES,))]
    assert len(trades) > 60, len(trades)
    per_day, holds = {}, []
    for tr in trades:
        e, x = lab._parse_utc(tr["entry_utc"]).astimezone(lab.ET), lab._parse_utc(tr["exit_utc"]).astimezone(lab.ET)
        assert lab.can_enter(e), ("entered outside the swing window", tr)
        assert lab.trading_day(e) == lab.trading_day(x), ("held across the maintenance hour", tr)
        assert not ((17, 0) <= (x.hour, x.minute) < (18, 0)), tr
        k = (tr["strat"], lab.trading_day(e))
        per_day[k] = per_day.get(k, 0) + 1
        if tr["reason"] != "strategy retired":
            holds.append((x - e).total_seconds() / 60)
        way = 1 if tr["side"] == "long" else -1
        assert (tr["target_px"] - tr["entry_px"]) * way >= (tr["entry_px"] - tr["init_stop_px"]) * way > 0, tr
        per = abs(tr["entry_px"] - tr["init_stop_px"]) * lab.MARKETS[tr["sym"]]["mult"]
        assert 1 <= tr["qty"] <= lab.MAX_QTY and abs(tr["risk_usd"] - per * tr["qty"]) < 0.02, tr
        assert tr["qty"] == 1 or tr["risk_usd"] <= lab.RISK_USD + 0.01, ("sized past the risk budget", tr)
        assert tr["qty"] == lab.MAX_QTY or per * (tr["qty"] + 1) > lab.RISK_USD, ("left risk budget unused", tr)
        if tr["reason"] == "gap closed":
            assert (x - e).total_seconds() >= lab.GAP_EXIT_MIN * 60, tr
    assert max(per_day.values()) <= lab.MAX_TRADES_DAY, max(per_day.values())
    assert any(tr["qty"] > 1 for tr in trades) and any(tr["qty"] == 1 for tr in trades)
    holds.sort()
    assert holds[len(holds) // 2] >= 45, ("median hold is scalp-sized", holds[len(holds) // 2])
    assert any(tr["reason"] == "stop at entry" for tr in trades), "the protect dial never fired"
    assert {tr["reason"] for tr in trades} >= {"target", "stop", "gap closed"}, {tr["reason"] for tr in trades}

    b = lab.book()
    m = next(x for x in b["markets"] if x["sym"] == "MNQ")
    assert b["rules"] == lab.RULES and m["previous"]["strategies"] == 2 and m["previous"]["trades"] == 2
    assert m["previous"]["era"] == "v1-scalp, v2-swing" and "Quantitative" in b["style"]["label"] and b["style"]["risk_usd"] == lab.RISK_USD
    assert m["all"]["trades"] > 0 and m["all"]["avg_hold_min"] and m["equity"] and m["hour_move"] and m["all"]["exp_r"] is not None
    assert m["regime"] in ("calm", "normal", "fast") and m["luck_bar"] > 2
    assert m["created"] >= lab.POPULATION and m["retired"] >= 1                # the daily review turned the bench over
    assert all(s["rules"] for s in m["strategies"]) and b["trades"][0]["family"] and b["trades"][0]["qty"] >= 1
    assert any(t["r"] is not None for t in b["trades"])
    assert "swing era" in next(s for s in m["strategies"] if s["id"] == "MNQ-002")["rules"]
    log = lab.book(log_limit=100000)["log"]
    assert any(l["kind"] == "rules" and "quantitative" in l["text"] for l in log)
    assert any(l["kind"] == "created" and "Bred from" in l["text"] and "replayed on" in l["text"] for l in log)
    fams = {s["family"] for mk in b["markets"] for s in mk["strategies"] if s["era"] == lab.RULES and s["trades"]}
    assert len(fams) >= 6 and {"momentum", "rel_value"} <= fams, fams
    c.close()
    print(f"   {len(trades)} quant trades, median hold {holds[len(holds) // 2]:.0f} min, families trading: {sorted(fams)}")


def test_replay_matches_live():
    """The tape test must price a strategy exactly as the live tick did. Replay
    every first-generation strategy from the minute it was created and compare
    with the trades it really took."""
    c = lab.db()
    checked = n_trades = 0
    for sym in lab.MARKETS:
        bars = {s: [(r["ts"], r["px"]) for r in c.execute("SELECT ts,px FROM bars WHERE sym=? ORDER BY ts", (s,))] for s in lab.MARKETS}
        tape = lab.Tape(bars[sym], lab.MARKETS[sym]["tick"], dict(bars[lab.PEER[sym]]))
        for s in [dict(r) for r in c.execute("SELECT * FROM strategies WHERE sym=? AND era=? AND gen=1 AND why LIKE 'First generation%'", (sym, lab.RULES))]:
            real = [dict(r) for r in c.execute("SELECT * FROM trades WHERE strat=? AND status='closed' ORDER BY entry_utc", (s["id"],))]
            sim = lab.simulate(sym, s["family"], json.loads(s["params"]), tape, NEWS, lab._parse_utc(s["created_utc"]).timestamp())
            assert len(sim) >= len(real), (s["id"], len(sim), len(real))
            for a, b in zip(real, sim):
                assert (a["entry_utc"], a["side"], a["entry_px"], a["target_px"], a["qty"], a["risk_usd"]) == \
                       (b["entry_utc"], b["side"], b["entry_px"], b["target_px"], b["qty"], b["risk_usd"]), (s["id"], a, b)
                if a["reason"] != "strategy retired":
                    assert (a["exit_utc"], a["reason"], a["pnl"], a["mfe"], a["mae"]) == (b["exit_utc"], b["reason"], b["pnl"], b["mfe"], b["mae"]), (s["id"], a, b)
            checked += 1
            n_trades += len(real)
    c.close()
    assert checked >= 2 * lab.POPULATION and n_trades > 40
    print(f"   {n_trades} live trades from {checked} strategies reproduced exactly by the replay")


def test_champion_needs_statistics():
    """A steady winner earns the crown and then confirmation; a lucky streak with one big win does not."""
    c = lab.db()
    now = dt.datetime(2026, 12, 7, 22, 30, tzinfo=UTC)
    def put(sid, rs, start):
        c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                     VALUES (?,?,1,NULL,'momentum',?, 'active', ?, 'test', '{}', ?)""",
                  (sid, "MES", json.dumps({"target": 2.0, "stop": 1.0, "hold": 120, "session": "all", "protect": 0, "regime": "any",
                                           "lookback": 60 if sid == "MES-901" else 120, "mz": 1.5}), start.isoformat(), lab.RULES))
        for k, r in enumerate(rs):
            e = start + dt.timedelta(hours=3 * k + 1)
            c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,exit_utc,exit_px,reason,pnl,status,note,init_stop_px,qty,risk_usd)
                         VALUES (?,?,'long',?,6900,6920,6890,?,?,6900,'target',?, 'closed','t',6890,3,150)""",
                      (sid, "MES", e.isoformat(), e.isoformat(), (e + dt.timedelta(hours=2)).isoformat(), r * 150.0))
    steady = [1.5, -1, 2, 1.2, -1, 2, 1.5, -0.5, 2, -1, 1.8, 2, -1, 1.5, 2, -1, 2, 1.2, 1.5, -1, 2, 1.6]
    streak = [-1] * 18 + [-0.9, -0.8, 28.0]                                    # positive on average only because of one trade
    put("MES-901", steady, now - dt.timedelta(days=6))
    put("MES-902", streak, now - dt.timedelta(days=6))
    c.commit()
    _quiet(lambda: lab.review(c, "MES", now))
    c.commit()
    st = {r["id"]: r["status"] for r in c.execute("SELECT id,status FROM strategies WHERE id IN ('MES-901','MES-902')")}
    s2 = lab.stats(lab._closed(c, "MES-902"))
    assert s2["exp_r"] > 0 and s2["t_stat"] < lab.CROWN_T
    assert st == {"MES-901": "champion", "MES-902": "active"}, st
    assert any("lead, not proof" in r["text"] for r in c.execute("SELECT text FROM log WHERE kind='champion'"))
    b = next(x for x in lab.book()["markets"] if x["sym"] == "MES")
    assert b["champion"] == "MES-901" and not b["champion_confirmed"]
    crowned = lab._parse_utc(c.execute("SELECT promoted_utc FROM strategies WHERE id='MES-901'").fetchone()[0])
    for k, r in enumerate(steady):                                             # it keeps working after the crown
        e = crowned + dt.timedelta(hours=3 * k + 1)
        c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,exit_utc,exit_px,reason,pnl,status,note,init_stop_px,qty,risk_usd)
                     VALUES ('MES-901','MES','long',?,6900,6920,6890,?,?,6900,'target',?, 'closed','t',6890,3,150)""",
                  (e.isoformat(), e.isoformat(), (e + dt.timedelta(hours=2)).isoformat(), r * 150.0))
    c.commit()
    _quiet(lambda: lab.review(c, "MES", now + dt.timedelta(days=4)))
    c.commit()
    assert any("CONFIRMED" in r["text"] for r in c.execute("SELECT text FROM log WHERE kind='champion'"))
    c.close()
    b = next(x for x in lab.book()["markets"] if x["sym"] == "MES")
    assert b["champion_confirmed"] and next(s for s in b["strategies"] if s["id"] == "MES-901")["confirmed"]


def test_vault_notes():
    """The lab's whole record lands in the vault as notes the owner can read."""
    import korvus_intel as intel
    intel.DB_PATH = os.path.join(os.path.dirname(lab.DB_PATH), "intel.db")
    intel.db_init()
    import korvus_vault as vault
    files = _quiet(lambda: vault.render(dt.datetime(2026, 12, 12, 17, 0, tzinfo=UTC)))
    for k in ("Lab/Strategies.md", "Lab/Log.md", "data/lab.json", "Lab/Trades/2026-11.md"):
        assert k in files, k
    md = files["Lab/Strategies.md"]
    assert "Quantitative: intraday swings, sized by risk" in md and "### MNQ-" in md
    assert "Earlier eras (v1-scalp, v2-swing): 2 strategies, 2 trades" in md and "| Avg R | t-score |" in md
    assert "**Tape test:**" in md and "CONFIRMED" in md
    assert "| Entry (ET) | Market | Strategy |" in files["Lab/Trades/2026-11.md"] and "| Qty |" in files["Lab/Trades/2026-11.md"]
    j = json.loads(files["data/lab.json"])
    assert j["rules"] == lab.RULES and len(j["trades"]) > 60 and "last_tick" not in j
    assert files == _quiet(lambda: vault.render(dt.datetime(2026, 12, 12, 17, 5, tzinfo=UTC)))     # idle sync: nothing to commit
    assert chr(0x2014) not in "".join(files.values()) and chr(0x2013) not in "".join(files.values())


def test_idle_on_the_proxy_feed():
    r = _quiet(lambda: lab.tick(dt.datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
                                lambda s: {"MNQ": {"price": 1}, "_meta": {"provider": "finnhub"}}, lambda s: []))
    assert r["feed_ok"] is False and r["entries"] == 0


def _feed_db():
    """A fresh lab database with the quant rules in place and one MNQ long open,
    target and stop far away, time limit at 11:00 AM ET on Thursday Dec 17th."""
    lab.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="lab_feed_"), "lab.db")
    lab.db_init()
    c = lab.db()
    t0 = dt.datetime(2026, 12, 17, 15, 0, tzinfo=UTC)                         # 10 AM ET, Thursday
    p = {"target": 2.0, "stop": 1.0, "hold": 120, "session": "all", "protect": 0, "regime": "any", "lookback": 120, "buffer": 0.2}
    c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                 VALUES ('MNQ-101','MNQ',1,NULL,'breakout',?, 'active', ?, 'test', '{}', ?)""", (json.dumps(p), t0.isoformat(), lab.RULES))
    c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,status,note,init_stop_px,mfe,mae,qty,risk_usd)
                 VALUES ('MNQ-101','MNQ','long',?,28000,29000,27000,?, 'open','test',27000,0,0,1,150)""",
              (t0.isoformat(), (t0 + dt.timedelta(hours=1)).isoformat()))
    for sym in lab.MARKETS:
        c.execute("INSERT INTO meta (k,v) VALUES (?,?)", (f"rules_{sym}", lab.RULES))
    c.commit(); c.close()
    return t0


def _q(t, mnq, mes, age_sec=0.0, asof=True):
    one = lambda px: dict({"price": px}, **({"asof": t.timestamp() - age_sec} if asof else {}))
    return {"MNQ": one(mnq), "MES": one(mes), "_meta": {"provider": "databento"}}


def test_stale_price_pauses_the_market():
    """A reconnect replays the day through the feed, so for a minute the quote
    can carry a price from hours ago. The lab must not save it as this minute's
    bar or manage a trade against it (Dec 18th, 11:08 AM ET: 7 stops on a 3 AM
    price)."""
    keep = lab.DB_PATH
    try:
        t0 = _feed_db()
        ticks = []
        for k in range(5):                                                    # fresh: bars go on file
            ticks.append(_quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=k), lambda s: _q(t0 + dt.timedelta(minutes=k), 28000.0, 7000.0), lambda s: [])))
        for k in range(5, 10):                                                # replayed 3 AM price, 7 hours old, far through the stop
            ticks.append(_quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=k), lambda s: _q(t0 + dt.timedelta(minutes=k), 26500.0, 6800.0, age_sec=7 * 3600), lambda s: [])))
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=10), lambda s: _q(t0 + dt.timedelta(minutes=10), 28010.0, 7001.0), lambda s: []))
        assert all(x["stale"] == [] for x in ticks[:5]) and all(x["stale"] == ["MES", "MNQ"] for x in ticks[5:]), ticks
        assert r["stale"] == [] and r["exits"] == 0
        c = lab.db()
        px = [b["px"] for b in c.execute("SELECT px FROM bars WHERE sym='MNQ' ORDER BY ts")]
        assert px == [28000.0] * 5 + [28010.0], px                            # no stale bar on file
        tr = dict(c.execute("SELECT * FROM trades WHERE strat='MNQ-101'").fetchone())
        assert tr["status"] == "open" and tr["mae"] == 0, tr                  # never worked against the stale price
        log = [dict(x) for x in c.execute("SELECT sym,kind,text FROM log WHERE sym='MNQ' AND kind='feed' ORDER BY id")]
        assert len(log) == 2 and "paused" in log[0]["text"] and "7.0 hours old" in log[0]["text"], log
        assert "fresh price again after 5 min" in log[1]["text"], log
        last = json.loads(lab.meta_get(c, "last_tick"))
        assert last["stale"] == {} and lab.meta_get(c, "stale_MNQ") == ""
        c.close()
    finally:
        lab.DB_PATH = keep


def test_undated_or_missing_price_is_stale():
    keep = lab.DB_PATH
    try:
        t0 = _feed_db()
        r = _quiet(lambda: lab.tick(t0, lambda s: _q(t0, 28000.0, 7000.0, asof=False), lambda s: []))
        assert r["stale"] == ["MES", "MNQ"] and r["feed_ok"] is True
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=1), lambda s: {"_meta": {"provider": "databento"}}, lambda s: []))
        assert r["stale"] == ["MES", "MNQ"]
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=2), lambda s: _q(t0 + dt.timedelta(minutes=2), 28000.0, 7000.0, age_sec=110), lambda s: []))
        assert r["stale"] == []                                               # a 1 minute bar a couple of minutes old is fine
        c = lab.db()
        assert c.execute("SELECT COUNT(*) n FROM bars").fetchone()["n"] == 2
        c.close()
    finally:
        lab.DB_PATH = keep


def test_paused_trade_still_closes_on_time():
    """With the market paused (a dead feed, a lapsed data plan, the ETF proxy),
    a trade that reaches its time limit is closed at the last fresh price on
    file rather than left open for days and filled at whatever price the feed
    shows when it comes back."""
    keep = lab.DB_PATH
    try:
        t0 = _feed_db()
        for k in range(3):
            _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=k), lambda s: _q(t0 + dt.timedelta(minutes=k), 28040.0, 7000.0), lambda s: []))
        before = t0 + dt.timedelta(minutes=59)
        r = _quiet(lambda: lab.tick(before, lambda s: {"MNQ": {"price": 1}, "_meta": {"provider": "finnhub"}}, lambda s: []))
        assert r["feed_ok"] is False and r["exits"] == 0
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(hours=1), lambda s: {"_meta": {"provider": "databento"}}, lambda s: []))
        assert r["exits"] == 1 and r["entries"] == 0
        c = lab.db()
        tr = dict(c.execute("SELECT * FROM trades WHERE strat='MNQ-101'").fetchone())
        assert tr["status"] == "closed" and tr["reason"] == "feed paused: closed at last fresh price", tr
        assert tr["exit_px"] == 28040.0 - 0.25 and abs(tr["pnl"] - ((28039.75 - 28000) * 2 - lab.COMMISSION_RT)) < 1e-6, tr
        log = [x["text"] for x in c.execute("SELECT text FROM log WHERE kind='exit'")]
        assert len(log) == 1 and "the last fresh price (10:02 AM ET)" in log[0], log
        c.close()
    finally:
        lab.DB_PATH = keep


def test_feed_stamps_each_price_with_its_bar_time():
    """The feed client is where the replay happens, so it is where each price
    gets its time: the time of the bar it came from, replayed or live."""
    import types
    import korvus_databento as kd
    kd._SETTLE_CACHE = os.path.join(tempfile.mkdtemp(prefix="lab_kd_"), "settle.json")
    c = kd.DatabentoMD("test-key")
    live_t = dt.datetime(2026, 12, 18, 16, 7, tzinfo=UTC).timestamp()          # 11:07 AM ET
    night_t = dt.datetime(2026, 12, 18, 8, 8, tzinfo=UTC).timestamp()          # 3:08 AM ET
    bar = lambda iid, px, ts: types.SimpleNamespace(instrument_id=iid, open=int(px * 1e9), high=int(px * 1e9),
                                                    low=int(px * 1e9), close=int(px * 1e9), ts_event=int(ts * 1e9))
    c._handle(types.SimpleNamespace(stype_in_symbol="MNQ.c.0", stype_out_symbol="MNQH7", instrument_id=7))
    c._handle(bar(7, 27886.25, live_t))
    q = c.get(["MNQ"])["MNQ"]
    assert q["price"] == 27886.25 and q["asof"] == live_t and q["contract"] == "MNQH7", q
    c._handle(bar(7, 27503.50, night_t))                                       # a reconnect replays the night
    q = c.get(["MNQ"])["MNQ"]
    assert q["price"] == 27503.50 and q["asof"] == night_t, q
    keep = lab.DB_PATH
    try:
        t0 = _feed_db()
        now = dt.datetime.fromtimestamp(live_t + 60, UTC)
        r = _quiet(lambda: lab.tick(now, lambda s: {"MNQ": q, "_meta": {"provider": "databento"}}, lambda s: []))
        assert "MNQ" in r["stale"] and r["exits"] == 0
    finally:
        lab.DB_PATH = keep


def test_contract_roll_is_not_a_fill():
    """Dec 15th, 7:31 PM ET: the feed moved from the December to the March S&P
    contract, about 66 points higher, and the lab booked the step as four fills.
    Now the roll closes open trades at the old contract's last price and the
    stored bars are shifted so no look-back sees the step."""
    keep = lab.DB_PATH
    try:
        t0 = _feed_db()
        c = lab.db()
        p = {"target": 2.0, "stop": 1.0, "hold": 120, "session": "all", "protect": 0, "regime": "any", "lookback": 120, "buffer": 0.2}
        c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                     VALUES ('MES-101','MES',1,NULL,'breakout',?, 'active', ?, 'test', '{}', ?)""", (json.dumps(p), t0.isoformat(), lab.RULES))
        c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,status,note,init_stop_px,mfe,mae,qty,risk_usd)
                     VALUES ('MES-101','MES','short',?,6873.5,6840,6905,?, 'open','test',6905,0,0,1,150)""",
                  (t0.isoformat(), (t0 + dt.timedelta(hours=1)).isoformat()))
        c.commit(); c.close()
        def q(k, mes, contract):
            t = t0 + dt.timedelta(minutes=k)
            return {"MNQ": {"price": 28000.0, "asof": t.timestamp(), "contract": "MNQZ6"},
                    "MES": {"price": mes, "asof": t.timestamp(), "contract": contract}, "_meta": {"provider": "databento"}}
        for k in range(3):
            r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=k), lambda s: q(k, 6873.0, "MESZ6"), lambda s: []))
            assert r["exits"] == 0
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=3), lambda s: q(3, 6939.25, "MESH7"), lambda s: []))
        assert r["exits"] == 1, r
        c = lab.db()
        tr = dict(c.execute("SELECT * FROM trades WHERE strat='MES-101'").fetchone())
        assert tr["status"] == "closed" and tr["reason"] == "contract roll" and tr["exit_px"] == 6873.25, tr   # not stopped at 6939
        assert dict(c.execute("SELECT status FROM trades WHERE strat='MNQ-101'").fetchone())["status"] == "open"   # MNQ did not roll
        px = [b["px"] for b in c.execute("SELECT px FROM bars WHERE sym='MES' ORDER BY ts")]
        assert px == [6939.25] * 4, px                                       # no step left on the tape
        assert lab.meta_get(c, "contract_MES") == "MESH7" and lab.meta_get(c, "contract_MNQ") == "MNQZ6"
        log = [x["text"] for x in c.execute("SELECT text FROM log WHERE kind='roll'")]
        assert len(log) == 1 and "from MESZ6 to MESH7" in log[0] and "+66.25" in log[0] and "1 open trade closed" in log[0], log
        c.close()
        r = _quiet(lambda: lab.tick(t0 + dt.timedelta(minutes=4), lambda s: q(4, 6874.0, "MESZ6"), lambda s: []))
        assert r["stale"] == ["MES"], r                                       # a late bar from the old contract is not a price
        c = lab.db()
        assert c.execute("SELECT COUNT(*) n FROM bars WHERE sym='MES'").fetchone()["n"] == 4
        assert "older contract than MESH7" in c.execute("SELECT text FROM log WHERE kind='feed' AND sym='MES'").fetchone()["text"]
        c.close()
    finally:
        lab.DB_PATH = keep


def test_contract_codes_sort_by_expiry():
    r = lab.contract_rank
    assert r("MESH7") > r("MESZ6") and r("MNQH27") == r("MNQH7") and r("6EU6") < r("6EZ6")
    assert r("") is None and r("MES") is None and r("MES.c.0") is None


def test_review_waits_for_prices():
    """Dec 28th: with no price since Dec 20th, the daily review retired three
    strategies as "never fired" and seated new ones, and the public count of
    strategies tried went up. A review with no price on file changes nothing,
    and the days without prices do not count against anyone once they return."""
    keep = lab.DB_PATH
    try:
        lab.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="lab_review_"), "lab.db")
        lab.db_init()
        c = lab.db()
        made = dt.datetime(2026, 12, 14, 15, 0, tzinfo=UTC).isoformat()
        p = {"target": 2.0, "stop": 1.0, "hold": 120, "session": "ny", "protect": 0, "regime": "any", "lookback": 120, "buffer": 0.2}
        for sym in lab.MARKETS:
            c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,why,state,era)
                         VALUES (?,?,1,NULL,'breakout',?, 'active', ?, 'test', '{}', ?)""", (f"{sym}-201", sym, json.dumps(p), made, lab.RULES))
            c.execute("INSERT INTO meta (k,v) VALUES (?,?)", (f"rules_{sym}", lab.RULES))
        c.commit(); c.close()
        q = lambda t: (lambda syms: {"MNQ": {"price": 28000.0, "asof": t.timestamp()}, "MES": {"price": 7000.0, "asof": t.timestamp()},
                                     "_meta": {"provider": "databento"}})
        def priced(day):                                                      # one quiet hour of prices
            t0 = dt.datetime(2026, 12, day, 15, 0, tzinfo=UTC)
            for k in range(60):
                t = t0 + dt.timedelta(minutes=k)
                _quiet(lambda: lab.tick(t, q(t), lambda s: []))
        bench = lambda c: {r["id"]: r["status"] for r in c.execute("SELECT id,status FROM strategies")}
        priced(17)
        r = _quiet(lambda: lab.tick(dt.datetime(2026, 12, 21, 22, 0, tzinfo=UTC), lambda s: {}, lambda s: []))   # Mon 5 PM ET, no price since Thu
        c = lab.db()
        assert bench(c) == {"MNQ-201": "active", "MES-201": "active"}, bench(c)
        log = [x["text"] for x in c.execute("SELECT text FROM log WHERE kind='review' ORDER BY id")]
        assert len(log) == 2 and all("Daily review skipped" in x and "Dec 17, 10:59 AM ET" in x for x in log), log
        c.close()
        _quiet(lambda: lab.tick(dt.datetime(2026, 12, 21, 22, 30, tzinfo=UTC), lambda s: {}, lambda s: []))      # once a day
        c = lab.db()
        assert c.execute("SELECT COUNT(*) n FROM log WHERE kind='review'").fetchone()["n"] == 2
        c.close()
        priced(22)                                                            # prices are back on Tuesday
        _quiet(lambda: lab.tick(dt.datetime(2026, 12, 22, 22, 0, tzinfo=UTC), lambda s: {}, lambda s: []))
        c = lab.db()
        st = bench(c)
        assert st["MNQ-201"] == "active" and st["MES-201"] == "active", st    # 8 days old, but none of them could trade until today
        assert lab.meta_get(c, "review_resumed_MNQ") and not lab.meta_get(c, "review_skipped_MNQ")
        assert "Daily review done" in c.execute("SELECT text FROM log WHERE kind='review' AND sym='MNQ' ORDER BY id DESC").fetchone()["text"]
        c.close()
        priced(28)                                                            # a normal week later the idle rule still works
        _quiet(lambda: lab.tick(dt.datetime(2026, 12, 28, 22, 0, tzinfo=UTC), lambda s: {}, lambda s: []))
        c = lab.db()
        st = bench(c)
        assert st["MNQ-201"] == "retired" and "no trade in 6 days" in c.execute(
            "SELECT retired_why w FROM strategies WHERE id='MNQ-201'").fetchone()["w"], st
        c.close()
    finally:
        lab.DB_PATH = keep


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL LAB TESTS PASSED")
