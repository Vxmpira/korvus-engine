"""The headline reaction archive: every scored, directional story that names
MNQ/NQ or MES/ES gets one row per market with the price when it landed and at
5, 15, 30, 60 and 240 minutes; a horizon with no bar is a gap, never a guess;
a story with no tape is kept and counted nowhere; nothing is ever deleted, not
even when the lab drops the bars the rows were measured from. No network.
Run: python tests/test_archive.py
"""
import os, sys, json, sqlite3, tempfile, datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_archive as arc
TMP = tempfile.mkdtemp(prefix="archive_test_")
arc.DB_PATH, arc.NEWS_DB, arc.LAB_DB = (os.path.join(TMP, n) for n in ("archive.db", "news.db", "lab.db"))
UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 1, 10, 0, tzinfo=UTC)          # a Tuesday; the tape starts here
NOW = dt.datetime(2026, 12, 1, 16, 0, tzinfo=UTC)


def at(h, m, s=0):
    return dt.datetime(2026, 12, 1, h, m, s, tzinfo=UTC)


def _bars(c, upto):
    """MNQ climbs a point a minute from 26000; MES slips a quarter point a minute from 7200."""
    t, i = T0, 0
    while t <= upto:
        ts = int(t.timestamp())
        c.execute("INSERT OR REPLACE INTO bars VALUES ('MNQ',?,?)", (ts, 26000 + i))
        c.execute("INSERT OR REPLACE INTO bars VALUES ('MES',?,?)", (ts, 7200 - 0.25 * i))
        t, i = t + dt.timedelta(minutes=1), i + 1


def _setup():
    lab = sqlite3.connect(arc.LAB_DB)
    lab.executescript("CREATE TABLE bars (sym TEXT, ts INTEGER, px REAL, PRIMARY KEY (sym, ts)); CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);")
    _bars(lab, NOW)
    lab.execute("DELETE FROM bars WHERE sym='MNQ' AND ts BETWEEN ? AND ?", (int(at(12, 29).timestamp()), int(at(12, 45).timestamp())))  # a feed outage
    lab.execute("INSERT INTO meta VALUES ('unit_MNQ','55.5')")
    lab.commit(); lab.close()
    news = sqlite3.connect(arc.NEWS_DB)
    news.execute("""CREATE TABLE items (id TEXT PRIMARY KEY, created_at TEXT, headline TEXT, impact TEXT, direction TEXT,
                    instruments TEXT, confidence INTEGER, source TEXT, category TEXT, noise INTEGER DEFAULT 0)""")
    rows = [
        ("A", at(11, 0, 30), "Fed speaker opens the door to a cut", "high", "bull", ["NQ", "MES"], 80, 0),
        ("B", at(15, 50), "Chip export curbs widen", "med", "bear", ["MNQ"], 70, 0),
        ("C", dt.datetime(2026, 11, 29, 12, 0, tzinfo=UTC), "Weekend headline, market shut", "high", "bull", ["MNQ"], 75, 0),
        ("D", at(11, 10), "Low impact chatter", "low", "bull", ["MNQ"], 40, 0),
        ("E", at(11, 20), "Junk the scorer hid", "high", "bull", ["MNQ"], 90, 1),
        ("F", at(11, 30), "No direction", "high", "neut", ["MNQ"], 60, 0),
        ("G", at(11, 40), "Crude oil story", "high", "bull", ["CL"], 85, 0),
        ("H", at(12, 0), "Strong ISM print", "high", "bull", ["MNQ"], 65, 0),
    ]
    for i, t, hl, imp, d, inst, conf, noise in rows:
        news.execute("INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?)", (i, t.isoformat(), hl, imp, d, json.dumps(inst), conf, "wire", "general", noise))
    news.commit(); news.close()


def _row(story, sym):
    c = arc.db()
    r = c.execute("SELECT * FROM reactions WHERE story_id=? AND sym=?", (story, sym)).fetchone()
    c.close()
    return dict(r) if r else None


def test_files_and_measures():
    _setup()
    out = arc.tick(NOW)
    assert out["filed"] == 5, out                                   # A on both markets, B, C (no tape), H
    a = _row("A", "MNQ")
    assert a["ref_px"] == 26060 and a["px5"] == 26065 and a["px15"] == 26075 and a["px30"] == 26090, a
    assert a["px60"] == 26120 and a["px240"] == 26300 and a["status"] == "done" and a["gaps"] == ""
    assert a["mfe60"] == 60 and a["mae60"] == 0                     # ran 60 points the story's way, never against it
    m = _row("A", "MES")                                            # same story, the other market went against it
    assert m["ref_px"] == 7185 and m["px5"] == 7183.75 and m["mfe60"] == 0 and m["mae60"] == -15
    assert all(_row(x, "MNQ") is None for x in "DEFG")              # low impact, noise, no direction, another market
    assert a["unit"] is None                                        # the lab's hour move is only current for a fresh story


def test_open_story_fills_as_time_passes():
    b = _row("B", "MNQ")
    assert b["status"] == "open" and b["ref_px"] == 26350 and b["px5"] == 26355 and b["px15"] is None and b["unit"] == 55.5
    lab = sqlite3.connect(arc.LAB_DB)
    _bars(lab, at(16, 10)); lab.commit(); lab.close()
    arc.tick(at(16, 10))
    assert _row("B", "MNQ")["px15"] == 26365 and _row("B", "MNQ")["px30"] is None


def test_gaps_are_recorded_not_estimated():
    h = _row("H", "MNQ")
    assert h["px30"] is None and h["gaps"] == "30" and h["status"] == "done", h      # the 12:30 bar fell in the outage
    assert h["px5"] == 26125 and h["px60"] == 26180
    c = _row("C", "MNQ")
    assert c["status"] == "no_tape" and c["ref_px"] is None


def test_statistics():
    st = arc.stats(sym="MNQ", impact="high", direction="bull")
    assert st["n"] == 2                                             # A and H; the no tape story is counted nowhere
    assert st["horizons"]["5"] == {"n": 2, "followed_pct": 100.0, "median_pts": 5.0, "avg_pts": 5.0}
    assert st["horizons"]["30"]["n"] == 1                           # H has a gap there
    assert arc.stats(sym="MES", impact="high", direction="bull")["horizons"]["60"]["followed_pct"] == 0.0
    bear = arc.stats(sym="MNQ", direction="bear")["horizons"]["5"]  # a bear story while price rose: it did not follow
    assert bear["followed_pct"] == 0.0 and bear["avg_pts"] == -5.0
    sim = arc.similar("A", "MNQ")
    assert sim["n"] == 1 and sim["impact"] == "high" and arc.similar("nope", "MNQ") is None
    s = arc.summary()
    assert s["rows"] == 5 and s["no_tape"] == 1 and s["open"] == 1 and len(s["recent"]) == 5
    assert chr(0x2014) not in json.dumps(s) and chr(0x2013) not in json.dumps(s)


def test_idempotent_and_permanent():
    before = [_row(x, y) for x, y in (("A", "MNQ"), ("A", "MES"), ("H", "MNQ"))]
    assert arc.tick(at(16, 11))["filed"] == 0                       # nothing is filed twice
    lab = sqlite3.connect(arc.LAB_DB)
    lab.execute("DELETE FROM bars"); lab.commit(); lab.close()      # the lab drops its old bars
    arc.tick(at(16, 12))
    assert before == [_row(x, y) for x, y in (("A", "MNQ"), ("A", "MES"), ("H", "MNQ"))]
    assert arc.summary()["rows"] == 5


def test_quiet_without_a_lab():
    os.remove(arc.LAB_DB)
    assert arc.tick(at(16, 13)) == {"enabled": True, "filed": 0, "filled": 0, "closed": 0}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL ARCHIVE TESTS PASSED")
