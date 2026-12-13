"""
korvus_reaction.py - the measured reaction tracker.

After Korvus posts a high or medium impact story, this logs what ES and NQ
actually did 30 and 60 minutes later, and keeps a running record of how often
the direction read (bullish / bearish) matched the move.

How it gets prices: the web server (korvus_server.py) already holds the live
CME 1-minute tape for MES and MNQ in memory (Databento). The engine asks it
for that tape over localhost at /api/feed/mtape, so this costs no API credits
and opens no second market-data stream. MES and MNQ are the micro contracts,
so their percent moves are the same as ES and NQ.

The clock starts when the story landed on the Korvus feed (created_at), which
is when a member could have acted on it. Rules for a fair score:
  - A read only counts when it said bullish or bearish. Neutral reads show
    their move but are not scored.
  - The judged move is NQ when the read named only Nasdaq instruments, ES when
    it named only S&P instruments, and the average of the two otherwise.
  - Moves smaller than FLAT_PCT either way count as "flat" and sit outside the
    hit rate, since a read cannot be right or wrong about a market that did
    not move.
  - Stories that land while futures are closed (weekend, the 5 to 6 PM ET
    break) are marked closed and skipped.
  - Several stories in the same hour share the same move. The record says so;
    it measures the reads, not each story's own cause.

The shared key for /api/feed/mtape lives in korvus_tape.key next to the code.
Either side creates it on first use, readable only by the ubuntu user, so
nothing needs adding to .env.
"""
import datetime as dt
import json
import os
import secrets
import sqlite3
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
KEY_PATH = os.path.join(HERE, "korvus_tape.key")
TAPE_URL = os.getenv("KORVUS_TAPE_URL", "http://127.0.0.1:8000/api/feed/mtape")
TRACK_IMPACTS = ("high", "med")
WINDOWS = (30, 60)            # minutes after the story
FLAT_PCT = float(os.getenv("KORVUS_FLAT_PCT", "0.05"))   # under this, the move is flat
MATCH_SEC = 180               # a tape point must sit within 3 minutes of the time we want
LOOKBACK_H = 24               # the server keeps about 26 hours of minute tape

NQ_FAMILY = {"NQ", "MNQ", "QQQ", "NDX"}
ES_FAMILY = {"ES", "MES", "SPY", "SPX"}


# ---------------------------------------------------------------- shared key
def tape_key() -> str:
    """The localhost key both processes share. Created once, mode 600."""
    try:
        with open(KEY_PATH) as fh:
            k = fh.read().strip()
        if k:
            return k
    except FileNotFoundError:
        pass
    except Exception:
        return ""
    k = secrets.token_hex(24)
    try:
        fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(k)
        return k
    except FileExistsError:          # the other process won the race
        with open(KEY_PATH) as fh:
            return fh.read().strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- storage
def init(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reactions (
            item_id  TEXT PRIMARY KEY,
            t0       REAL,          -- epoch seconds, when the story hit the feed
            impact   TEXT,
            dir      TEXT,
            judge    TEXT,          -- 'ES' | 'NQ' | 'both'
            es0 REAL, nq0 REAL,
            es30 REAL, nq30 REAL,
            es60 REAL, nq60 REAL,
            status   TEXT,          -- 'pending' | 'done' | 'closed'
            updated  REAL
        )
    """)
    conn.commit()


def _epoch(iso):
    try:
        d = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def judge_for(instruments) -> str:
    s = {str(x).upper() for x in (instruments or [])}
    nq, es = bool(s & NQ_FAMILY), bool(s & ES_FAMILY)
    if nq and not es:
        return "NQ"
    if es and not nq:
        return "ES"
    return "both"


# ---------------------------------------------------------------- prices
def fetch_tape(since_ts: float) -> dict:
    """{'MES': [(ts, px), ...], 'MNQ': [...]} from the server, or {}."""
    key = tape_key()
    if not key:
        return {}
    req = urllib.request.Request(f"{TAPE_URL}?since={int(since_ts)}",
                                 headers={"X-Tape-Key": key})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"  [reaction] tape unavailable: {e.__class__.__name__}")
        return {}
    tape = data.get("tape") or {}
    return {k: [(float(t), float(p)) for t, p in v] for k, v in tape.items() if v}


def price_at(series, ts: float, after_only: bool = False):
    """Close nearest to ts within MATCH_SEC. For the start price we take the
    last close at or before the story (after_only=False); for +30/+60 we take
    the first close at or after the target (after_only=True)."""
    best = None
    for t, p in series:
        if after_only:
            if t >= ts:
                return p if t - ts <= MATCH_SEC else None
        else:
            if t <= ts:
                best = (t, p)
            else:
                break
    if best and ts - best[0] <= MATCH_SEC:
        return best[1]
    return None


# ---------------------------------------------------------------- the pass
def track(conn) -> int:
    """Register new stories and fill any +30/+60 prices now due. Returns rows
    changed. Safe to call every engine pass; makes one localhost request."""
    init(conn)
    now = time.time()
    since = now - LOOKBACK_H * 3600
    rows = conn.execute(
        f"""SELECT id, created_at, impact, direction, instruments FROM items
            WHERE processed=1 AND COALESCE(noise,0)=0
              AND impact IN ({','.join('?' * len(TRACK_IMPACTS))})
              AND id NOT IN (SELECT item_id FROM reactions)
            ORDER BY created_at DESC LIMIT 400""", TRACK_IMPACTS).fetchall()
    for r in rows:
        t0 = _epoch(r["created_at"])
        if t0 is None or t0 < since:
            continue
        try:
            inst = json.loads(r["instruments"] or "[]")
        except Exception:
            inst = []
        conn.execute("""INSERT OR IGNORE INTO reactions
                        (item_id, t0, impact, dir, judge, status, updated)
                        VALUES (?,?,?,?,?, 'pending', ?)""",
                     (r["id"], t0, r["impact"], r["direction"] or "neut",
                      judge_for(inst), now))
    pending = conn.execute(
        "SELECT * FROM reactions WHERE status='pending' ORDER BY t0").fetchall()
    if not pending:
        conn.commit()
        return 0
    tape = fetch_tape(max(since, min(p["t0"] for p in pending) - 600))
    es, nq = tape.get("MES") or [], tape.get("MNQ") or []
    if not es and not nq:
        conn.commit()
        return 0
    tape_start = min(sr[0][0] for sr in (es, nq) if sr)
    changed = 0
    for p in pending:
        upd = {}
        if p["es0"] is None and p["nq0"] is None:
            e0, n0 = price_at(es, p["t0"]), price_at(nq, p["t0"])
            if e0 is None and n0 is None:
                # Nothing on the tape at the time of the story. If the tape
                # reaches back past it, futures were closed then. If the tape
                # starts later (the server restarted), wait, and give up only
                # once the story is older than the tape can ever hold.
                if tape_start <= p["t0"] - 600 and now - p["t0"] > 3900:
                    upd["status"] = "closed"
                elif now - p["t0"] > LOOKBACK_H * 3600:
                    upd["status"] = "closed"
            else:
                upd.update(es0=e0, nq0=n0)
        base_ok = (p["es0"] is not None or p["nq0"] is not None
                   or upd.get("es0") is not None or upd.get("nq0") is not None)
        if base_ok:
            for w in WINDOWS:
                target = p["t0"] + w * 60
                if now < target or p[f"es{w}"] is not None or p[f"nq{w}"] is not None:
                    continue
                e, n = price_at(es, target, True), price_at(nq, target, True)
                if e is not None or n is not None:
                    upd[f"es{w}"], upd[f"nq{w}"] = e, n
                elif now - target > 600:
                    upd[f"es{w}"] = upd[f"nq{w}"] = -1.0   # market shut mid-window
            have60 = p["es60"] is not None or p["nq60"] is not None or "es60" in upd
            if have60:
                upd["status"] = "done"
        if upd:
            upd["updated"] = now
            cols = ", ".join(f"{k}=?" for k in upd)
            conn.execute(f"UPDATE reactions SET {cols} WHERE item_id=?",
                         (*upd.values(), p["item_id"]))
            changed += 1
    conn.commit()
    if changed:
        print(f"  [reaction] updated {changed} story reaction(s)")
    return changed


# ---------------------------------------------------------------- read side
def _pct(a, b):
    if a in (None, -1.0) or b in (None, -1.0) or not a:
        return None
    return round((b - a) / a * 100.0, 3)


def summarize_row(r) -> dict:
    """The per-story numbers the card shows."""
    out = {"status": r["status"], "dir": r["dir"], "judge": r["judge"]}
    for w in WINDOWS:
        out[f"es{w}"] = _pct(r["es0"], r[f"es{w}"])
        out[f"nq{w}"] = _pct(r["nq0"], r[f"nq{w}"])
        if r["es0"] and r[f"es{w}"] not in (None, -1.0):
            out[f"es{w}_pts"] = round(r[f"es{w}"] - r["es0"], 2)
        if r["nq0"] and r[f"nq{w}"] not in (None, -1.0):
            out[f"nq{w}_pts"] = round(r[f"nq{w}"] - r["nq0"], 2)
        out[f"call{w}"] = call(r["dir"], r["judge"], out[f"es{w}"], out[f"nq{w}"])
    return out


def judged_move(judge, es_pct, nq_pct):
    if judge == "ES":
        return es_pct
    if judge == "NQ":
        return nq_pct
    vals = [v for v in (es_pct, nq_pct) if v is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def call(direction, judge, es_pct, nq_pct):
    """'hit' | 'miss' | 'flat' | 'unscored' (neutral read) | None (no data)."""
    m = judged_move(judge, es_pct, nq_pct)
    if m is None:
        return None
    if direction not in ("bull", "bear"):
        return "unscored"
    if abs(m) < FLAT_PCT:
        return "flat"
    return "hit" if (m > 0) == (direction == "bull") else "miss"


def for_items(conn, ids) -> dict:
    """{item_id: summary} for the ids given. Empty if the table is missing."""
    ids = [i for i in ids if i]
    if not ids:
        return {}
    try:
        rows = conn.execute(
            f"SELECT * FROM reactions WHERE item_id IN ({','.join('?' * len(ids))})",
            ids).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r["item_id"]: summarize_row(r) for r in rows}


def record(conn, days: int = 30) -> dict:
    """Running hit rate, by window and by impact, over the last `days`."""
    try:
        rows = conn.execute("SELECT * FROM reactions WHERE status='done' AND t0>=?",
                            (time.time() - days * 86400,)).fetchall()
    except sqlite3.OperationalError:
        return {"days": days, "windows": {}}
    out = {"days": days, "flat_pct": FLAT_PCT, "windows": {}}
    for w in WINDOWS:
        per = {}
        for imp in ("high", "med", "all"):
            hit = miss = flat = 0
            moves = []
            for r in rows:
                if imp != "all" and r["impact"] != imp:
                    continue
                s = summarize_row(r)
                c = s[f"call{w}"]
                m = judged_move(r["judge"], s[f"es{w}"], s[f"nq{w}"])
                if m is not None:
                    moves.append(abs(m))
                hit += c == "hit"
                miss += c == "miss"
                flat += c == "flat"
            scored = hit + miss
            per[imp] = {"hit": hit, "miss": miss, "flat": flat, "scored": scored,
                        "hit_rate": round(hit / scored * 100, 1) if scored else None,
                        "avg_abs_move": round(sum(moves) / len(moves), 3) if moves else None,
                        "stories": len(moves)}
        out["windows"][str(w)] = per
    return out


if __name__ == "__main__":
    import sys
    db = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "korvus.db")
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    track(c)
    print(json.dumps(record(c), indent=2))
