"""The weekly email: everyone starts off the list; the owner switches members
on one by one or in bulk; an unverified member cannot be listed; a member who
unsubscribes is locked off until they put themselves back; the issue is built
only from data on file; a member gets one issue a week at most; a real send
is refused until the mailing address is set; and nothing goes on its own
unless the automatic send was turned on. No network.
Run: python tests/test_weekly.py
"""
import os, sys, json, sqlite3, tempfile, builtins, datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="weekly_test_")
os.environ.pop("WEEKLY_EMAIL_ADDRESS", None)
import korvus_auth as auth
import korvus_lab as lab
import korvus_archive as arc
import korvus_weekly as weekly
auth.DB_PATH = os.path.join(TMP, "korvus.db")
lab.DB_PATH = arc.LAB_DB = os.path.join(TMP, "lab.db")
arc.DB_PATH = os.path.join(TMP, "archive.db")
arc.NEWS_DB = os.path.join(TMP, "news.db")
UTC = dt.timezone.utc
SAT = dt.datetime(2026, 12, 5, 15, 0, tzinfo=UTC)        # the Saturday after the week of Nov 30th to Dec 4th
SUN_4PM = dt.datetime(2026, 12, 6, 21, 5, tzinfo=UTC)    # Sunday 4:05 PM ET


def _quiet(fn):
    p = builtins.print
    builtins.print = lambda *a, **k: None
    try:
        return fn()
    finally:
        builtins.print = p


def _user(name, verified=1, tier="free"):
    c = auth.get_db()
    c.execute("INSERT INTO users (username,email,password_hash,tier,email_verified,created_at) VALUES (?,?,?,?,?,?)",
              (name, f"{name}@example.com", "x", tier, verified, dt.datetime.now(UTC).isoformat()))
    c.commit(); c.close()


def _state(name):
    return next(m["state"] for m in weekly.members() if m["username"] == name)


def _token(name):
    c = auth.get_db()
    t = c.execute("SELECT weekly_token FROM users WHERE username=?", (name,)).fetchone()[0]
    c.close()
    return t


def test_everyone_starts_off_and_the_owner_switches():
    auth.init_auth_db()
    for n, v, t in (("alice", 1, "pro"), ("bob", 1, "free"), ("carol", 0, "free"), ("dave", 1, "free")):
        _user(n, v, t)
    assert {m["username"]: m["state"] for m in weekly.members()} == {"alice": "off", "bob": "off", "carol": "unverified", "dave": "off"}
    assert weekly.recipients() == []
    assert weekly.set_listed("alice", True, "owner") == (True, "ok") and _state("alice") == "on"
    ok, why = weekly.set_listed("carol", True)
    assert not ok and "verified" in why                              # an unverified address is never mailed
    assert weekly.set_listed("nobody", True)[0] is False
    assert _quiet(lambda: weekly.set_listed_bulk(True, "pro")) == 0  # alice is the only Pro and is already on
    assert _quiet(lambda: weekly.set_listed_bulk(True, "verified")) == 2
    assert [r["username"] for r in weekly.recipients()] == ["alice", "bob", "dave"]
    assert weekly.set_listed("dave", False)[0] and _state("dave") == "off"
    c = auth.get_db()
    assert c.execute("SELECT COUNT(*) FROM member_events WHERE kind='weekly'").fetchone()[0] == 2      # the single switches are on the timeline
    c.close()


def test_unsubscribe_locks_the_switch():
    assert weekly.unsubscribe("short") is None and weekly.unsubscribe("x" * 40) is None
    tok = _token("bob")
    assert weekly.unsubscribe(tok) == "bob" and _state("bob") == "unsubscribed"
    ok, why = weekly.set_listed("bob", True)
    assert not ok and "unsubscribed" in why                          # the owner cannot put them back
    _quiet(lambda: weekly.set_listed_bulk(True, "verified"))
    assert _state("bob") == "unsubscribed" and _state("dave") == "on"
    assert "bob" not in [r["username"] for r in weekly.recipients()]
    assert weekly.unsubscribe(tok, resubscribe=True) == "bob" and _state("bob") == "on"       # only the member can
    assert weekly.unsubscribe(tok) == "bob"                          # and they leave again for the rest of the tests


def test_the_week():
    wk = weekly.week_of(SAT)
    assert wk["key"] == "2026-12-04" and wk["label"] == "Nov 30th to Dec 4th"
    assert wk["start"] == dt.datetime(2026, 11, 29, 23, 0, tzinfo=UTC) and wk["end"] == dt.datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    assert weekly.week_of(dt.datetime(2026, 12, 4, 20, 0, tzinfo=UTC))["key"] == "2026-11-27"   # Friday before the close: last week
    assert [weekly._day(dt.date(2026, 11, d)) for d in (1, 2, 3, 4, 11, 12, 13, 21, 22, 23)] == [
        "Nov 1st", "Nov 2nd", "Nov 3rd", "Nov 4th", "Nov 11th", "Nov 12th", "Nov 13th", "Nov 21st", "Nov 22nd", "Nov 23rd"]


def _tape_and_news():
    lab.db_init()
    c = lab.db()
    for sym in ("MNQ", "MES"):
        lab.meta_set(c, f"rules_{sym}", lab.RULES)
    t, i = dt.datetime(2026, 12, 1, 14, 0, tzinfo=UTC), 0             # Tuesday: MNQ climbs, MES slips
    while i <= 360:
        ts = int((t + dt.timedelta(minutes=i)).timestamp())
        c.execute("INSERT OR REPLACE INTO bars VALUES ('MNQ',?,?)", (ts, 26000 + i))
        c.execute("INSERT OR REPLACE INTO bars VALUES ('MES',?,?)", (ts, 7200 - 0.25 * i))
        i += 1
    c.commit(); c.close()
    n = sqlite3.connect(arc.NEWS_DB)
    n.execute("""CREATE TABLE items (id TEXT PRIMARY KEY, created_at TEXT, headline TEXT, impact TEXT, direction TEXT,
                 instruments TEXT, confidence INTEGER, source TEXT, category TEXT, noise INTEGER DEFAULT 0)""")
    for i, (h, m, hl, d, inst) in enumerate(((14, 30, "Fed speaker opens the door to a cut.", "bull", ["MNQ"]),
                                             (15, 0, "Bank earnings beat across the board", "bull", ["MES"]),
                                             (15, 30, "Chip export curbs widen", "bear", ["MNQ"]))):
        n.execute("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,0)",
                  (f"S{i}", dt.datetime(2026, 12, 1, h, m, tzinfo=UTC).isoformat(), hl, "high", d, json.dumps(inst), 80, "wire", "general"))
    n.commit(); n.close()
    arc.tick(SAT)


def test_issue_is_built_from_data_on_file():
    _tape_and_news()
    d = weekly.build(SAT)
    assert d["week"] == "2026-12-04" and not d["empty"]
    assert {f["sym"]: f["chg"] for f in d["finishes"]} == {"MNQ": 360.0, "MES": -90.0}
    assert len(d["movers"]) == 3 and len({m["headline"] for m in d["movers"]}) == 3      # one line per story
    assert [m["followed"] for m in d["movers"]].count(True) == 1      # only the bull story on the rising market followed
    assert d["reads"] == [{"sym": "MNQ", "n": 2, "followed": 1}, {"sym": "MES", "n": 1, "followed": 0}]
    assert all(x["champion"] is None for x in d["record"])            # no crown yet, and it says so
    assert "not a reason to enter" in d["lesson"]["text"] and "Chip export" in d["lesson"]["title"]
    subject, text, html = weekly.render(d, "https://korvus.industries/unsubscribe?t=abc")
    assert subject == "The week on MNQ and MES · Nov 30th to Dec 4th"
    assert "MNQ closed the week at 26,360.00, up 360.00 points (1.38%)." in text
    assert "Fed speaker opens the door to a cut. Read: bullish. An hour later MNQ was 60.00 points higher. Price followed the read." in text
    assert "too few to judge" in text and "no strategy holds the crown yet" in text
    assert "Unsubscribe: https://korvus.industries/unsubscribe?t=abc" in text and "unsubscribe?t=abc" in html
    assert "Research, not advice" in text and "promotional email" in html
    for blob in (subject, text, html):
        assert chr(0x2014) not in blob and chr(0x2013) not in blob
    os.environ["WEEKLY_EMAIL_ADDRESS"] = "1 Main St, Springfield, VA 22150"
    assert "BlackCrownVxJ.LLC, 1 Main St, Springfield, VA 22150" in weekly.render(d, "u")[1]
    del os.environ["WEEKLY_EMAIL_ADDRESS"]


def test_champion_week_and_lesson():
    c = lab.db()
    crowned = dt.datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
    c.execute("""INSERT INTO strategies (id,sym,gen,parent,family,params,status,created_utc,promoted_utc,why,state,era)
                 VALUES ('MNQ-901','MNQ',1,NULL,'momentum',?, 'champion', ?, ?, 'test', '{}', ?)""",
              (json.dumps({"target": 2.0, "stop": 1.0, "hold": 120, "session": "all", "protect": 0, "regime": "any", "lookback": 60, "mz": 1.5}),
               (crowned - dt.timedelta(days=6)).isoformat(), crowned.isoformat(), lab.RULES))
    for k, (r, why) in enumerate(((2.0, "target"), (-1.0, "stop"), (0.5, "time limit"))):
        e = crowned + dt.timedelta(hours=18 + 3 * k)
        c.execute("""INSERT INTO trades (strat,sym,side,entry_utc,entry_px,target_px,stop_px,deadline_utc,exit_utc,exit_px,reason,pnl,status,note,init_stop_px,qty,risk_usd)
                     VALUES ('MNQ-901','MNQ','long',?,26000,26100,25950,?,?,26050,?,?, 'closed','t',25950,3,150)""",
                  (e.isoformat(), e.isoformat(), (e + dt.timedelta(hours=2)).isoformat(), why, r * 150.0))
    c.commit(); c.close()
    d = weekly.build(SAT)
    mnq = next(x for x in d["record"] if x["sym"] == "MNQ")
    assert mnq["champion"] == "MNQ-901" and mnq["week_trades"] == 3 and mnq["week_wins"] == 2 and mnq["week_r"] == 1.5
    assert d["lesson"]["title"].startswith("MNQ long, Dec 1st, +2.00R") and "reached the target" in d["lesson"]["text"]
    text = weekly.render(d, "u")[1]
    assert "MNQ: MNQ-901 (" in text and "This week: 3 trades, 2 winners, +1.50R." in text and "Since the crown: 3 trades" in text
    assert "Simulated trades on live prices. Losses are shown with the wins." in text


def test_one_issue_a_week_and_the_address_guard():
    auth.EMAIL_PROVIDER = "ses"
    out = []
    fake = lambda to, subject, text, html, unsub: (out.append((to, unsub)), True)[1]
    r = weekly.send_issue(SAT, deliver=fake, pace=0)
    assert r["ok"] is False and "WEEKLY_EMAIL_ADDRESS" in r["error"] and out == []      # no address, no send
    os.environ["WEEKLY_EMAIL_ADDRESS"] = "1 Main St, Springfield, VA 22150"
    r = _quiet(lambda: weekly.send_issue(SAT, deliver=fake, pace=0))
    assert r["ok"] and r["sent"] == 2 and [o[0] for o in out] == ["alice@example.com", "dave@example.com"]
    assert out[0][1].endswith(_token("alice")) and out[0][1] != out[1][1]              # each member's own unsubscribe link
    r = _quiet(lambda: weekly.send_issue(SAT, deliver=fake, pace=0))
    assert r["sent"] == 0 and r["skipped"] == 2 and len(out) == 2                       # nobody gets the same week twice
    weekly.unsubscribe(_token("bob"), resubscribe=True)
    r = _quiet(lambda: weekly.send_issue(SAT, deliver=lambda *a: False, pace=0))
    assert r["sent"] == 0 and r["failed"] == 1                                          # a failed send is not logged as done
    r = _quiet(lambda: weekly.send_issue(SAT, deliver=fake, pace=0))
    assert r["sent"] == 1 and out[-1][0] == "bob@example.com"                           # so the next run reaches him
    assert weekly.status()["last_issue"]["week"] == "2026-12-04"


def test_nothing_goes_on_its_own():
    sent = []
    real = weekly._deliver
    weekly._deliver = lambda to, *a: (sent.append(to), True)[1]
    try:
        assert weekly.tick(SUN_4PM) is None                                             # automatic send starts off
        weekly.meta_set("auto", "1")
        assert weekly.tick(SAT) is None                                                 # on, but not the send day
        assert weekly.tick(dt.datetime(2026, 12, 6, 19, 0, tzinfo=UTC)) is None        # Sunday, before 4 PM ET
        weekly.set_listed("carol", True)                                                # still refused: unverified
        c = auth.get_db(); c.execute("DELETE FROM weekly_sends WHERE username='alice'"); c.commit(); c.close()
        r = _quiet(lambda: weekly.tick(SUN_4PM))
        assert r["ok"] and sent == ["alice@example.com"]                                # only who had not had it yet
        assert weekly.tick(SUN_4PM + dt.timedelta(minutes=1)) is None and len(sent) == 1
    finally:
        weekly._deliver = real
        weekly.meta_set("auto", "0")


def test_routes():
    try:
        import korvus_server as srv
    except ImportError as e:                                                            # flask extras not installed here
        print("   (routes skipped:", e, ")"); return
    srv._warmer_started = True
    cl = srv.app.test_client()
    tok = _token("alice")
    assert cl.get("/unsubscribe?t=" + tok).status_code == 200 and _state("alice") == "on"      # a GET only asks
    assert cl.get("/unsubscribe?t=bad").status_code == 400
    assert cl.post("/unsubscribe?t=" + "z" * 32).status_code == 400
    r = cl.post("/unsubscribe?t=" + tok, data="List-Unsubscribe=One-Click")
    assert r.status_code == 200 and b"off the weekly email" in r.data and _state("alice") == "unsubscribed"
    assert cl.post(f"/unsubscribe?t={tok}&undo=1").status_code == 200 and _state("alice") == "on"
    for path, method in (("/api/admin/weekly", "get"), ("/api/admin/weekly/preview", "get"), ("/api/admin/weekly/list", "post"),
                         ("/api/admin/weekly/auto", "post"), ("/api/admin/weekly/test", "post"), ("/api/admin/weekly/send", "post")):
        assert getattr(cl, method)(path).status_code == 403, path                       # owner only


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL WEEKLY TESTS PASSED")
