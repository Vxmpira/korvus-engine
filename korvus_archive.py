#!/usr/bin/env python3
"""
==============================================================================
 KORVUS ARCHIVE  ·  what MNQ and MES did after every scored story
                                                          (BlackCrownVxJ LLC)
==============================================================================
 Every scored market story (high or medium impact, bull or bear) that names
 MNQ/NQ or MES/ES gets one row per market: the price when the story landed,
 the price 5, 15, 30, 60 and 240 minutes later, and the furthest price ran
 for and against the story's direction inside the first hour.

 WHY IT HAS ITS OWN DATABASE
   The futures lab keeps about two weeks of one minute bars and then drops
   them. A reaction that is not measured while the bars are on file can never
   be measured again, so this archive cannot be rebuilt backwards. Nothing in
   it is ever deleted.

 WHAT IT TOUCHES
   Reads stories from korvus.db and bars from korvus_lab.db, both read-only.
   Writes only korvus_archive.db. It places no trades and calls no network.

 HONESTY RULES
   - The reference time is created_at: when Korvus ingested the story, which
     is the first moment a reader could have seen it. Not the publish time.
   - A horizon with no bar within three minutes of its mark (market closed,
     feed down) is recorded as a gap. It is never estimated.
   - A story that lands with no tape at all (weekend, maintenance hour) is
     kept on file as "no_tape" and counted in no statistic.
   - "Followed" means price was on the story's side of the reference price at
     that horizon. It says nothing about whether a trade would have paid.

 CLI
   python korvus_archive.py            one pass, then print the summary
==============================================================================
"""
import os
import json
import sqlite3
import statistics
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "korvus_archive.db")
NEWS_DB = os.path.join(HERE, "korvus.db")
LAB_DB = os.path.join(HERE, "korvus_lab.db")


def _num(key, default):
    try:
        v = (os.getenv(key, "") or "").split(" #")[0].strip()
        return float(v) if v else float(default)
    except ValueError:
        return float(default)


ENABLED = (os.getenv("ARCHIVE_ENABLED", "1") or "1").strip().lower() not in ("0", "false", "no", "off")
BACKFILL_DAYS = _num("ARCHIVE_BACKFILL_DAYS", 16)      # first run reaches back as far as the lab's bars do
RESCAN_HOURS = _num("ARCHIVE_RESCAN_HOURS", 6)         # a story is scored a little after it is ingested, so recent hours are re-read
HORIZONS = (5, 15, 30, 60, 240)                        # minutes after the story
REF_BACK_S = 180                                       # the reference bar may be up to this old when the story lands
HORIZON_FWD_S = 180                                    # a horizon bar may be up to this late
GIVE_UP_S = 900                                        # after this long with no bar, a horizon is a gap
MARKETS = {"MNQ": ("MNQ", "NQ"), "MES": ("MES", "ES")}


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def db_init():
    conn = db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS reactions (
            story_id TEXT, sym TEXT, created_utc TEXT, ref_ts INTEGER,
            headline TEXT, source TEXT, category TEXT, impact TEXT, direction TEXT, confidence INTEGER,
            unit REAL,                 -- the market's typical one hour move when the story landed, when known
            ref_px REAL,               -- last price on file when the story landed
            px5 REAL, px15 REAL, px30 REAL, px60 REAL, px240 REAL,
            mfe60 REAL, mae60 REAL,    -- furthest for and against the story's direction in the first hour, in points
            gaps TEXT DEFAULT '',      -- horizons with no bar, comma separated
            status TEXT,               -- open | done | no_tape
            PRIMARY KEY (story_id, sym));
        CREATE INDEX IF NOT EXISTS reactions_open ON reactions (status);
        CREATE INDEX IF NOT EXISTS reactions_kind ON reactions (sym, impact, direction);
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
    """)
    conn.commit()
    conn.close()


def _meta_get(conn, k, default=""):
    r = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def _meta_set(conn, k, v):
    conn.execute("INSERT INTO meta (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def _parse_utc(s):
    t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def _stories(since_utc):
    """Scored, directional, market-moving stories since a time. Read-only."""
    if not os.path.exists(NEWS_DB):
        return []
    c = _ro(NEWS_DB)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(items)")}
        pick = ["id", "created_at", "headline", "impact", "direction", "instruments", "confidence"]
        pick += [x for x in ("source", "category") if x in cols]
        where = "created_at >= ? AND impact IN ('high','med') AND direction IN ('bull','bear')"
        if "noise" in cols:
            where += " AND COALESCE(noise,0)=0"
        return [dict(r) for r in c.execute(f"SELECT {', '.join(pick)} FROM items WHERE {where} ORDER BY created_at",
                                           (since_utc.isoformat(),))]
    finally:
        c.close()


def _markets_of(story):
    try:
        inst = {str(x).upper() for x in json.loads(story.get("instruments") or "[]")}
    except Exception:
        inst = set()
    return [sym for sym, names in MARKETS.items() if inst & set(names)]


def _bar_at_or_before(lab, sym, ts, back):
    r = lab.execute("SELECT ts,px FROM bars WHERE sym=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1", (sym, ts, ts - back)).fetchone()
    return (r["ts"], r["px"]) if r else None


def _bar_at_or_after(lab, sym, ts, fwd):
    r = lab.execute("SELECT ts,px FROM bars WHERE sym=? AND ts>=? AND ts<=? ORDER BY ts LIMIT 1", (sym, ts, ts + fwd)).fetchone()
    return (r["ts"], r["px"]) if r else None


def tick(now_utc=None):
    """One pass: file new stories with their reference price, then fill every
    horizon that has come due. Safe to call every minute."""
    out = {"enabled": ENABLED, "filed": 0, "filled": 0, "closed": 0}
    if not ENABLED or not os.path.exists(LAB_DB):
        return out
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    now_ts = int(now_utc.timestamp())
    db_init()
    conn = db()
    lab = _ro(LAB_DB)
    try:
        first = not _meta_get(conn, "backfilled")
        since = now_utc - (dt.timedelta(days=BACKFILL_DAYS) if first else dt.timedelta(hours=RESCAN_HOURS))
        unit_now = {}
        for sym in MARKETS:
            try:
                r = lab.execute("SELECT v FROM meta WHERE k=?", (f"unit_{sym}",)).fetchone()
                unit_now[sym] = float(r["v"]) if r and r["v"] not in (None, "") else None
            except Exception:
                unit_now[sym] = None
        for s in _stories(since):
            try:
                t0 = _parse_utc(s["created_at"])
            except Exception:
                continue
            ts0 = int(t0.timestamp())
            age = now_ts - ts0
            if age < 0:
                continue
            for sym in _markets_of(s):
                if conn.execute("SELECT 1 FROM reactions WHERE story_id=? AND sym=?", (s["id"], sym)).fetchone():
                    continue
                ref = _bar_at_or_before(lab, sym, ts0, REF_BACK_S)
                if not ref and age < REF_BACK_S:
                    continue                             # this minute's bar may not be on file yet: look again next pass
                conn.execute(
                    """INSERT OR IGNORE INTO reactions (story_id,sym,created_utc,ref_ts,headline,source,category,impact,direction,confidence,
                                              unit,ref_px,status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (s["id"], sym, t0.isoformat(), ts0, (s.get("headline") or "")[:300], s.get("source"), s.get("category"),
                     s["impact"], s["direction"], s.get("confidence"),
                     unit_now.get(sym) if age <= 600 else None,     # the lab's hour move is only current for a fresh story
                     ref[1] if ref else None, "open" if ref else "no_tape"))
                out["filed"] += 1
        if first:
            _meta_set(conn, "backfilled", now_utc.isoformat())

        for row in [dict(r) for r in conn.execute("SELECT * FROM reactions WHERE status='open'")]:
            gaps = {g for g in (row["gaps"] or "").split(",") if g}
            sets, way = {}, (1 if row["direction"] == "bull" else -1)
            for h in HORIZONS:
                col = f"px{h}"
                mark = row["ref_ts"] + h * 60
                if row[col] is not None or str(h) in gaps or now_ts < mark:
                    continue
                bar = _bar_at_or_after(lab, row["sym"], mark - mark % 60, HORIZON_FWD_S + 59)
                if bar:
                    sets[col] = bar[1]
                    out["filled"] += 1
                elif now_ts > mark + GIVE_UP_S:
                    gaps.add(str(h))
            if row["mfe60"] is None and now_ts >= row["ref_ts"] + 3600 + 60:
                runs = [(r["px"] - row["ref_px"]) * way for r in lab.execute(
                    "SELECT px FROM bars WHERE sym=? AND ts>? AND ts<=?", (row["sym"], row["ref_ts"], row["ref_ts"] + 3600))]
                if len(runs) >= 30:                      # at least half the hour on tape, or it is not a measurement
                    sets["mfe60"], sets["mae60"] = round(max(0.0, max(runs)), 2), round(min(0.0, min(runs)), 2)
            done = all((row[f"px{h}"] is not None) or (f"px{h}" in sets) or (str(h) in gaps) for h in HORIZONS)
            sets["gaps"] = ",".join(sorted(gaps, key=int))
            if done:
                sets["status"] = "done"
                out["closed"] += 1
            conn.execute(f"UPDATE reactions SET {', '.join(k + '=?' for k in sets)} WHERE story_id=? AND sym=?",
                         (*sets.values(), row["story_id"], row["sym"]))
        _meta_set(conn, "last_tick", now_utc.isoformat())
        conn.commit()
    finally:
        lab.close()
        conn.close()
    return out


# ----------------------------------------------------------------------------
# reading the archive
# ----------------------------------------------------------------------------
def _score(rows, horizon):
    """What a set of reactions did at one horizon, measured in the story's direction."""
    moves = []
    for r in rows:
        px = r[f"px{horizon}"]
        if px is None or r["ref_px"] is None:
            continue
        moves.append((px - r["ref_px"]) * (1 if r["direction"] == "bull" else -1))
    n = len(moves)
    if not n:
        return {"n": 0, "followed_pct": None, "median_pts": None, "avg_pts": None}
    return {"n": n, "followed_pct": round(100.0 * sum(1 for m in moves if m > 0) / n, 1),
            "median_pts": round(statistics.median(moves), 2), "avg_pts": round(sum(moves) / n, 2)}


def stats(sym=None, impact=None, direction=None, category=None, min_conf=None, exclude_story=None):
    """How stories of one kind have gone, at every horizon. Any filter left as
    None is not applied."""
    if not os.path.exists(DB_PATH):
        return {"n": 0, "horizons": {}}
    conn = db()
    try:
        where, args = ["status IN ('open','done')", "ref_px IS NOT NULL"], []
        for col, val in (("sym", sym), ("impact", impact), ("direction", direction), ("category", category)):
            if val:
                where.append(f"{col}=?")
                args.append(val)
        if min_conf is not None:
            where.append("COALESCE(confidence,0)>=?")
            args.append(min_conf)
        if exclude_story:
            where.append("story_id<>?")
            args.append(exclude_story)
        rows = [dict(r) for r in conn.execute(f"SELECT * FROM reactions WHERE {' AND '.join(where)}", args)]
        return {"n": len(rows), "horizons": {str(h): _score(rows, h) for h in HORIZONS}}
    finally:
        conn.close()


def similar(story_id, sym):
    """For one filed story: how earlier stories with the same impact and
    direction moved the same market. None when the story is not on file."""
    if not os.path.exists(DB_PATH):
        return None
    conn = db()
    try:
        r = conn.execute("SELECT * FROM reactions WHERE story_id=? AND sym=?", (story_id, sym)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    return {"story_id": story_id, "sym": sym, "impact": r["impact"], "direction": r["direction"],
            **stats(sym=sym, impact=r["impact"], direction=r["direction"], exclude_story=story_id)}


def summary(recent=25):
    """The whole archive at a glance, for the admin and the vault."""
    if not os.path.exists(DB_PATH):
        return {"enabled": ENABLED, "started": False, "rows": 0, "kinds": [], "recent": []}
    db_init()
    conn = db()
    try:
        tot = conn.execute("""SELECT COUNT(*) n, SUM(status='open') open, SUM(status='no_tape') no_tape,
                                     MIN(created_utc) first, MAX(created_utc) last FROM reactions""").fetchone()
        kinds = []
        for sym in MARKETS:
            for impact in ("high", "med"):
                for direction in ("bull", "bear"):
                    st = stats(sym=sym, impact=impact, direction=direction)
                    if st["n"]:
                        kinds.append({"sym": sym, "impact": impact, "direction": direction, **st})
        rec = [dict(r) for r in conn.execute(
            """SELECT story_id,sym,created_utc,headline,impact,direction,confidence,ref_px,px5,px15,px30,px60,px240,
                      mfe60,mae60,gaps,status FROM reactions ORDER BY created_utc DESC LIMIT ?""", (recent,))]
        return {"enabled": ENABLED, "started": True, "rows": tot["n"] or 0, "open": tot["open"] or 0,
                "no_tape": tot["no_tape"] or 0, "first_utc": tot["first"], "last_utc": tot["last"],
                "last_tick": _meta_get(conn, "last_tick"), "horizons_min": list(HORIZONS), "kinds": kinds, "recent": rec}
    finally:
        conn.close()


if __name__ == "__main__":
    print(json.dumps(tick(), indent=1))
    print(json.dumps(summary(recent=5), indent=1)[:4000])
