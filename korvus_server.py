#!/usr/bin/env python3
"""
==============================================================================
 KORVUS SERVER  ·  Phase 2   (by BlackCrownVxJ.LLC)
==============================================================================
 The bridge between the engine and the dashboard.

   korvus_engine.py  ──writes──►  korvus.db  ──reads──►  THIS SERVER  ──►  dashboard
                                                         (localhost)

 A browser can't open a database file directly, so this tiny server reads
 korvus.db and serves the data as JSON at http://localhost:8000/api/news .
 It also serves the dashboard page itself, so you just open one URL.

 HOW TO RUN
   1. Make sure the engine has run at least once (so korvus.db exists)
   2. pip install -r requirements.txt      (adds flask)
   3. python korvus_server.py
   4. Open the link it prints:  http://localhost:8000
==============================================================================
"""
import os
import re
import json
import time
import sqlite3
import datetime as dt
from urllib.parse import quote as _urlquote
from flask import Flask, jsonify, send_from_directory, request, redirect, session
from flask_login import (LoginManager, UserMixin, login_user, logout_user,
                         login_required, current_user)
import korvus_auth as auth
import korvus_billing as billing
import korvus_notify as notify
import korvus_traffic as traffic
import korvus_karasu as karasu

# Owner/admin gate - comma-separated usernames in .env (e.g. ADMIN_USERNAMES=vxj).
# Empty by default, which means nobody is an admin until you set it.
ADMIN_USERNAMES = {u.strip() for u in os.getenv("ADMIN_USERNAMES", "").split(",") if u.strip()}

# Tradovate live-feed gate - ONLY this single username ever receives the real
# CME quotes from your own Tradovate entitlement. Set TRADOVATE_OWNER=Vxmpira.N
# in .env. Empty by default, which means the live feed is served to nobody.
# This is what keeps the real-time data personal-use: it never reaches a member.
TRADOVATE_OWNER = os.getenv("TRADOVATE_OWNER", "").strip()
TRADOVATE_ROOTS = ["MNQ", "MES"]
_tv_started = False

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "korvus.db")

app = Flask(__name__)
# SECRET_KEY signs the session cookie. Set a real one in .env for production.
app.secret_key = os.getenv("SECRET_KEY", "dev-only-change-me")

# make sure the users table exists on boot
auth.init_auth_db()

login_manager = LoginManager(app)
login_manager.login_view = "login_page"

# Owner v2 console lives in a blueprint. Registering it here wires:
#   /admin               -> admin.html  (hardened v2 console)
#   /api/admin/stats     -> hardened, self-sufficient stats
# It gates itself server-side (korvus_admin.is_admin / admin_required).
from korvus_admin import korvus_admin
app.register_blueprint(korvus_admin)


class KorvusUser(UserMixin):
    """Thin wrapper so Flask-Login can track the logged-in member."""
    def __init__(self, row):
        self.id = str(row["id"])
        self.username = row["username"]
        self.email = row["email"]
        self.tier = row["tier"]
        self.email_verified = bool(row["email_verified"])
        keys = row.keys()
        self.subscription_status = row["subscription_status"] if "subscription_status" in keys else None
        self.current_period_end = row["current_period_end"] if "current_period_end" in keys else None
        self.stripe_customer_id = row["stripe_customer_id"] if "stripe_customer_id" in keys else None


@login_manager.user_loader
def load_user(user_id):
    row = auth.get_user_by_id(user_id)
    return KorvusUser(row) if row else None


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def to_et(iso_utc: str) -> str:
    """Turn a stored UTC timestamp into a 12-hour ET time like '9:41 AM'."""
    if not iso_utc:
        return ""
    try:
        # stored as timezone-aware UTC ISO; fall back gracefully
        d = dt.datetime.fromisoformat(iso_utc)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        # ET is UTC-5 (EST) / UTC-4 (EDT). Use a fixed -4 if zoneinfo absent.
        try:
            from zoneinfo import ZoneInfo
            et = d.astimezone(ZoneInfo("America/New_York"))
        except Exception:
            et = d.astimezone(dt.timezone(dt.timedelta(hours=-4)))
        return et.strftime("%-I:%M %p") if os.name != "nt" else et.strftime("%#I:%M %p")
    except Exception:
        return ""


def _parse_utc(iso: str):
    try:
        d = dt.datetime.fromisoformat(iso)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def to_et_sec(iso_utc: str) -> str:
    """Like to_et but to the second ('4:21:19 PM'), for filing receipts."""
    d = _parse_utc(iso_utc or "")
    if not d:
        return ""
    try:
        from zoneinfo import ZoneInfo
        et = d.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        et = d.astimezone(dt.timezone(dt.timedelta(hours=-4)))
    return et.strftime("%-I:%M:%S %p") if os.name != "nt" else et.strftime("%#I:%M:%S %p")


def _jlist(v):
    try:
        x = json.loads(v or "[]")
        return x if isinstance(x, list) else []
    except (TypeError, ValueError):
        return []


def _structured(r) -> dict:
    """Cards v2 fields; empty on rows scored before they existed."""
    k = r.keys()
    return {
        "title": (r["title"] if "title" in k else "") or "",
        "company": (r["company"] if "company" in k else "") or "",
        "facts": _jlist(r["facts"] if "facts" in k else None),
        "key_points": _jlist(r["key_points"] if "key_points" in k else None),
        "watch": (r["watch"] if "watch" in k else "") or "",
    }


FORM_LABELS = {"8-K": "Current report", "8-K/A": "Amended current report",
               "6-K": "Foreign issuer report", "6-K/A": "Amended foreign issuer report"}


def _filing_card(r, is_pro: bool, delay_min: int, now_utc):
    """One SEC filing row -> feed card. Free tier gets a locked teaser
    (ticker + impact only) until delay_min has passed."""
    created = _parse_utc(r["created_at"])
    sn = r["source_name"] or "SEC filing"                 # "SEC 6-K · TSM"
    form = sn.replace("SEC", "").split("·")[0].strip() or "8-K"
    ticker = sn.split("·")[-1].strip() if "·" in sn else ""
    base = {
        "time": to_et(r["created_at"]),
        "source": "filing",
        "source_name": sn,
        "form": form,
        "form_label": FORM_LABELS.get(form, "SEC filing"),
        "ticker": ticker,
        "impact": r["impact"] or "low",
        "url": r["url"] or "",
        "category": "general",
        "filed": to_et(r["published_at"] or r["created_at"]),
    }
    unlock_at = (created + dt.timedelta(minutes=delay_min)) if created else None
    if not is_pro and unlock_at and now_utc < unlock_at:
        tk = (r["source_name"] or "").split("·")[-1].strip() or "a watched name"
        base.update({
            "locked": True,
            "headline": f"New SEC filing from {tk}, read straight from EDGAR",
            "summary": (f"Operator members have the full Korvus breakdown of this filing right now. "
                        f"It unlocks on the free tier at {to_et(unlock_at.isoformat())} ET."),
            "article_summary": "", "impact_desc": "", "raw": "",
            "dir": "neut", "inst": [], "conf": 0, "url": "",
            "title": "", "company": "", "facts": [], "key_points": [], "watch": "",
        })
        return base
    st = _structured(r)
    base.update(st)
    base.update({
        "headline": st["title"] or r["headline"],
        "summary": r["summary"] or "",
        "article_summary": r["article_summary"] or "",
        "impact_desc": r["impact_desc"] or "",
        "raw": r["raw_text"] or "",
        "dir": r["direction"] or "neut",
        "inst": json.loads(r["instruments"] or "[]"),
        "conf": r["confidence"] or 0,
    })
    return base


@app.route("/api/news")
def api_news():
    """Return the latest scored items as the dashboard's news format."""
    if not current_user.is_authenticated:
        return jsonify({"error": "login required", "items": []}), 401
    if not os.path.exists(DB_PATH):
        return jsonify({"error": "korvus.db not found - run the engine first", "items": []})
    conn = db()
    # hide items Claude flagged as pure non-market noise. Guard for older DBs
    # that may not have the column yet.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
    noise_clause = "AND COALESCE(noise,0)=0" if "noise" in cols else ""
    # ?region=asia|london narrows to that session's desks BEFORE the limit, so
    # the chip shows a full page of them instead of the few in the latest 60.
    region, region_clause, region_args = (request.args.get("region") or "").lower(), "", []
    if region in ("asia", "london"):
        try:
            from korvus_engine import FEED_REGION
            names = [n for n, r in FEED_REGION.items() if r == region]
        except Exception:
            names = []
        if names:
            region_clause = f"AND source_name IN ({','.join('?' * len(names))})"
            region_args = names
    if region == "crypto":                           # the Crypto chip: crypto desks plus any story tagged with a coin
        tags = sorted(_CRYPTO_INST)
        region_clause = ("AND (COALESCE(category,'')='crypto' OR "
                         + " OR ".join("instruments LIKE ?" for _ in tags) + ")")
        region_args = [f'%"{t}"%' for t in tags]
    if request.args.get("only") == "filing":       # the SEC chip: filings only, however busy the wires are
        region_clause, region_args = "AND source='filing'", []
    rows = conn.execute(
        f"SELECT * FROM items WHERE processed=1 {noise_clause} {region_clause} ORDER BY created_at DESC LIMIT 60",
        region_args,
    ).fetchall()
    try:
        import korvus_reaction
        reactions = korvus_reaction.for_items(conn, [r["id"] for r in rows])
    except Exception:
        reactions = {}
    conn.close()

    # Primary-source SEC filings are an Operator feature: free / logged-out
    # sessions see a locked teaser until the same free delay the quotes use
    # has passed, then the full card. Owner preview-as-free is respected.
    is_owner = current_user.username in ADMIN_USERNAMES
    is_pro = (current_user.tier == "pro" or is_owner) and not _free_preview()
    try:
        from korvus_quotes import FREE_DELAY_MIN
    except Exception:
        FREE_DELAY_MIN = 15
    now_utc = dt.datetime.now(dt.timezone.utc)

    items = []
    for r in rows:
        if r["source"] == "filing":
            card = _filing_card(r, is_pro, FREE_DELAY_MIN, now_utc)
            if card:
                card["karasu"] = karasu.desk_link(card)     # None on a locked teaser
                items.append(card)
            continue
        items.append({
            "time": to_et(r["created_at"]),
            "source": r["source"],          # 'wire' | 'reddit' | 'x' | 'filing'
            "source_name": r["source_name"] if "source_name" in r.keys() else "",
            "headline": r["headline"],
            "summary": r["summary"] or "",
            "article_summary": (r["article_summary"] if "article_summary" in r.keys() else "") or "",
            "impact_desc": (r["impact_desc"] if "impact_desc" in r.keys() else "") or "",
            "raw": r["raw_text"] or "",      # original blurb, for the detail view
            "impact": r["impact"] or "low",
            "dir": r["direction"] or "neut",
            "inst": json.loads(r["instruments"] or "[]"),
            "conf": r["confidence"] or 0,
            "url": r["url"] or "",
            "category": (r["category"] if "category" in r.keys() else "general") or "general",
            "region": _feed_region(r["source_name"]),      # 'asia' | 'london' | '' (US desk)
            "crypto": _is_crypto_row(r),                   # the Crypto chip and badge
            "reaction": reactions.get(r["id"]),            # measured ES/NQ move, or None
            **_structured(r),
        })
        items[-1]["karasu"] = karasu.desk_link(items[-1])  # Karasu desk line, or None (KARASU_LINKS=0 turns it off)
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/health")
def api_health():
    """Quick status so the dashboard can show engine liveness."""
    exists = os.path.exists(DB_PATH)
    total = scored = 0
    last = ""
    if exists:
        conn = db()
        total = conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"]
        scored = conn.execute("SELECT COUNT(*) c FROM items WHERE processed=1").fetchone()["c"]
        row = conn.execute("SELECT created_at FROM items ORDER BY created_at DESC LIMIT 1").fetchone()
        last = to_et(row["created_at"]) if row else ""
        conn.close()
    return jsonify({"db": exists, "total": total, "scored": scored, "last_update": last})


@app.route("/api/feed/floor")
def api_feed_floor():
    """Server-to-server feed for BlackCrown Intelligence Room 05 (The Floor).

    Auth is a shared key (FLOOR_FEED_KEY in .env), not a login session, so the
    Crown box can pull this on a cron without a browser cookie. Returns the
    freshest scored items in a compact shape that Crown caches on disk and
    injects into every Floor prompt as live market context.
    """
    import hmac
    want = os.getenv("FLOOR_FEED_KEY", "")
    got = request.headers.get("X-Floor-Key", "") or request.args.get("key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    if not os.path.exists(DB_PATH):
        return jsonify({"error": "korvus.db not found", "items": []}), 503

    conn = db()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
    noise_clause = "AND COALESCE(noise,0)=0" if "noise" in cols else ""
    rows = conn.execute(
        f"""SELECT * FROM items WHERE processed=1 {noise_clause}
            ORDER BY CASE COALESCE(impact,'low')
                       WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END,
                     created_at DESC
            LIMIT 30"""
    ).fetchall()
    conn.close()

    items = []
    for r in rows:
        items.append({
            "t":        to_et(r["created_at"]),
            "impact":   r["impact"] or "low",
            "dir":      r["direction"] or "neut",
            "conf":     r["confidence"] or 0,
            "inst":     json.loads(r["instruments"] or "[]"),
            "headline": r["headline"] or "",
            "summary":  (r["summary"] or "")[:280],
        })
    return jsonify({"items": items, "count": len(items)})


@app.route("/api/feed/quote")
def api_feed_quote():
    """Server-to-server last price for one stock symbol, for the admin's trade
    recap posts (the CMP line). Same X-Intel-Key as intel-status."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    sym = re.sub(r"[^A-Z.\-]", "", (request.args.get("symbol") or "").upper())[:10]
    if not sym:
        return jsonify({"error": "symbol required"}), 400
    try:
        import korvus_intel
        q = korvus_intel.quote(sym)
    except Exception:
        q = None
    if not q:
        return jsonify({"symbol": sym, "price": None})
    return jsonify({"symbol": sym, "price": q.get("price"), "ts": q.get("ts"), "chg_pct": q.get("chg_pct")})


@app.route("/api/feed/mtape")
def api_feed_mtape():
    """Localhost feed for the engine's reaction tracker (korvus_reaction.py):
    the 1-minute MES and MNQ close tape since ?since= (epoch seconds). Auth is
    the shared key in korvus_tape.key next to the code, sent as X-Tape-Key.
    Read from the in-memory Databento tape, so a call costs nothing upstream."""
    import hmac
    import korvus_reaction as kr
    want = kr.tape_key()
    got = request.headers.get("X-Tape-Key", "")
    if not want or not hmac.compare_digest(want.encode(), got.encode()):
        return jsonify({"error": "forbidden"}), 403
    try:
        since = float(request.args.get("since") or 0)
    except ValueError:
        since = 0.0
    since = max(since, time.time() - 26 * 3600)
    try:
        from korvus_quotes import native_minute_series
        tape = native_minute_series(["MES", "MNQ"], since)
    except Exception:
        tape = {}
    resp = jsonify({"tape": tape, "server_ts": round(time.time(), 1)})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/reactions/record")
def api_reactions_record():
    """Running hit rate of Korvus direction reads against the measured ES/NQ
    move 30 and 60 minutes later (see korvus_reaction.py)."""
    if not current_user.is_authenticated:
        return jsonify({"error": "login required"}), 401
    if not os.path.exists(DB_PATH):
        return jsonify({"windows": {}})
    import korvus_reaction as kr
    try:
        days = max(1, min(90, int(request.args.get("days") or 30)))
    except ValueError:
        days = 30
    conn = db()
    out = kr.record(conn, days)
    conn.close()
    return jsonify(out)


@app.route("/api/feed/tape")
def api_feed_tape():
    """Server-to-server futures tape for Karasu, BlackCrown's market terminal.

    Shared key (KARASU_FEED_KEY in .env here, KORVUS_KEY on the Karasu box),
    sent as X-Karasu-Key. Returns the live CME board and the delayed board side
    by side so Karasu can make the same split /api/quotes makes here: live for
    paying accounts, delayed for everyone else. Futures roots only, read from
    the in-memory Databento snapshot, so a call makes no upstream request and
    spends none of the Finnhub allowance. Besides the board's roots it carries
    the extra roots streamed for Karasu (DATABENTO_EXTRA_ROOTS), and each live
    quote has "ts", the time that contract last traded. A root with no trade
    yet this session carries its last settlement with "closed": true."""
    import hmac
    want = os.getenv("KARASU_FEED_KEY", "")
    got = request.headers.get("X-Karasu-Key", "")
    if not want or not hmac.compare_digest(want.encode(), got.encode()):
        return jsonify({"error": "forbidden"}), 403
    try:
        import korvus_quotes as kq
    except Exception as e:
        return jsonify({"error": f"quotes module not available: {e.__class__.__name__}"}), 503
    meta = {"provider": kq.QUOTES_PROVIDER, "delay_min": kq.FREE_DELAY_MIN, "server_ts": round(time.time(), 1)}
    live, delayed = {}, {}
    if kq.QUOTES_PROVIDER == "databento":
        roots = sorted(kq.DATABENTO_FUT)
        live = kq.get_quotes(roots, force_delayed=False)
        m = live.pop("_meta", {}) or {}
        delayed = kq.get_quotes(roots, force_delayed=True)
        delayed.pop("_meta", None)
        # The extra roots Karasu asked for (natural gas, Brent, cattle, hogs) and
        # each contract's own last-traded time. Best-effort: the board above is
        # already in hand, so nothing here can fail the response.
        try:
            import korvus_databento as kd
            client = kd.get_client(kq.DATABENTO_API_KEY)
            extra = list(kd.DATABENTO_EXTRA_ROOTS)
            if extra:
                live.update(client.get(extra))
                delayed.update(client.get_delayed(extra, kq.FREE_DELAY_MIN * 60))
            for r, t in client.last_ts(list(live.keys())).items():
                if isinstance(live.get(r), dict):
                    live[r]["ts"] = round(float(t), 1)
            # A contract that has not traded yet this session (cattle and hogs
            # overnight) has no quote. Hand Karasu its last settlement instead,
            # marked closed on both boards, so the gap reads as a closed market
            # with its last price and never as a live one.
            carry = getattr(client, "prior", None)
            for r, p in (carry(sorted(set(roots) | set(extra))) if carry else {}).items():
                q = {"price": p["price"], "closed": True, "basis": p.get("basis"), "session": p.get("session")}
                for board in (live, delayed):
                    if not (isinstance(board.get(r), dict) and board[r].get("price")):
                        board[r] = dict(q)
        except Exception as e:
            meta["extra_error"] = e.__class__.__name__
        age = kq._databento_feed_age()
        meta.update({"futures_session": m.get("futures_session"), "holiday": m.get("holiday"),
                     "bar_age_s": None if age is None else round(age, 1)})
    else:
        meta["note"] = "The futures tape needs QUOTES_PROVIDER=databento."
    resp = jsonify({"live": live, "delayed": delayed, "meta": meta})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/feed/intel-status")
def api_feed_intel_status():
    """Server-to-server live status of Korvus Intel for the BlackCrown admin's
    Paper Bot tab. Shared key (INTEL_STATUS_KEY in .env on both boxes), sent as
    X-Intel-Key. Read-only: serves intel_status.json (written every few
    seconds by korvus-intel) plus a few counts from korvus_intel.db."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    out = {"running": False}
    sp = os.path.join(HERE, "intel_status.json")
    try:
        with open(sp) as f:
            st = json.load(f)
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(st["updated_utc"])).total_seconds()
        out = {"running": age < 90, "heartbeat_age_s": round(age, 1), **st}
    except Exception as e:
        out["error"] = f"no status yet: {e.__class__.__name__}"
    ip = os.path.join(HERE, "korvus_intel.db")
    if os.path.exists(ip):
        try:
            c = sqlite3.connect(f"file:{ip}?mode=ro", uri=True, timeout=5)
            out["counts"] = {
                "universe": c.execute("SELECT COUNT(*) FROM universe").fetchone()[0],
                "filings_total": c.execute("SELECT COUNT(*) FROM filings").fetchone()[0],
                "open_trades": c.execute("SELECT COUNT(*) FROM trades WHERE status='open'").fetchone()[0],
                "closed_trades": c.execute("SELECT COUNT(*) FROM trades WHERE status='closed'").fetchone()[0],
            }
            c.close()
        except Exception as e:
            out["counts_error"] = str(e)[:200]
    out["server_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return jsonify(out)


@app.route("/api/feed/lab")
def api_feed_lab():
    """Server-to-server view of the futures strategy lab for the BlackCrown
    admin's Paper Bot tab. Same shared key as intel-status. Read-only."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    try:
        import korvus_lab
        out = korvus_lab.book()
    except Exception as e:
        out = {"enabled": False, "started": False, "error": str(e)[:200], "markets": [], "log": [], "trades": []}
    out["server_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return jsonify(out)


@app.route("/api/feed/archive")
def api_feed_archive():
    """Server-to-server view of the headline reaction archive (what MNQ and
    MES did after each scored story) for the BlackCrown admin. Same shared key
    as intel-status. Read-only. ?story=<id>&sym=MNQ adds how earlier stories
    of the same kind moved that market."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    try:
        import korvus_archive
        out = korvus_archive.summary()
        story = (request.args.get("story") or "")[:80]
        sym = re.sub(r"[^A-Z]", "", (request.args.get("sym") or "").upper())[:5]
        if story and sym:
            out["similar"] = korvus_archive.similar(story, sym)
    except Exception as e:
        out = {"enabled": False, "started": False, "error": str(e)[:200], "rows": 0, "kinds": [], "recent": []}
    out["server_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return jsonify(out)


_proof_cache = {"at": 0.0, "data": None}


@app.route("/api/public/record")
def api_public_record():
    """PUBLIC, no key: the futures lab's champion record for MNQ and MES, for
    the Proof page. Only the crowned strategy per market and only what it has
    done since the crown; simulated, and it says so. Cached for a minute so a
    busy page costs one read of the book. Readable from any origin: it is the
    same record that is posted in the open, and it holds nothing private."""
    now = time.time()
    if not _proof_cache["data"] or now - _proof_cache["at"] > 60:
        try:
            import korvus_proof
            _proof_cache["data"] = korvus_proof.public_record()
        except Exception:
            _proof_cache["data"] = {"simulated": True, "started": False, "markets": [],
                                    "error": "the record is not available right now"}
        _proof_cache["at"] = now
    resp = jsonify(_proof_cache["data"])
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@app.route("/api/feed/brief")
def api_feed_brief():
    """Server-to-server source for the BlackCrown Pre-market Brief video.
    Same shared key as intel-status (X-Intel-Key). Read-only. Returns the
    scored stories since ?hours= ago (default 14, max 72), ranked by impact,
    the index futures board, and today's economic calendar."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    out = {"items": [], "board": {}, "calendar": []}
    try:
        hours = max(1, min(72, int(request.args.get("hours", "14"))))
    except Exception:
        hours = 14
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
    try:
        if os.path.exists(DB_PATH):
            conn = db()
            cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
            noise_clause = "AND COALESCE(noise,0)=0" if "noise" in cols else ""
            rows = conn.execute(
                f"""SELECT * FROM items WHERE processed=1 {noise_clause} AND created_at >= ?
                    ORDER BY CASE COALESCE(impact,'low')
                               WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END,
                             COALESCE(confidence,0) DESC, created_at DESC
                    LIMIT 25""",
                (cutoff,),
            ).fetchall()
            conn.close()
            for r in rows:
                k = r.keys()
                out["items"].append({
                    "t": to_et(r["created_at"]),
                    "utc": r["created_at"],
                    "source": r["source"],
                    "source_name": r["source_name"] if "source_name" in k else "",
                    "region": _feed_region(r["source_name"] if "source_name" in k else ""),
                    "impact": r["impact"] or "low",
                    "dir": r["direction"] or "neut",
                    "conf": r["confidence"] or 0,
                    "inst": json.loads(r["instruments"] or "[]"),
                    "headline": r["headline"] or "",
                    "summary": (r["summary"] or "")[:320],
                    "impact_desc": ((r["impact_desc"] if "impact_desc" in k else "") or "")[:240],
                })
    except Exception as e:
        out["items_error"] = str(e)[:200]
    try:
        from korvus_quotes import get_quotes
        q = get_quotes(["MES", "MNQ", "MYM", "CL", "GC", "ZN"])
        out["board_meta"] = q.pop("_meta", {})
        out["board"] = q
    except Exception as e:
        out["board_error"] = str(e)[:200]
    try:
        from korvus_calendar import get_calendar
        from zoneinfo import ZoneInfo
        today = dt.datetime.now(ZoneInfo("America/New_York")).date()
        cal = get_calendar()
        cal = cal.get("events", []) if isinstance(cal, dict) else (cal or [])
        for e in cal:
            try:
                d = dt.datetime.fromisoformat(str(e.get("date", "")).replace("Z", "+00:00"))
                d_et = d.astimezone(ZoneInfo("America/New_York"))
            except Exception:
                continue
            if d_et.date() != today or str(e.get("country", "")).upper() != "USD":
                continue
            if str(e.get("impact", "")).lower() not in ("high", "medium", "med"):
                continue
            out["calendar"].append({
                "time": d_et.strftime("%-I:%M %p"),
                "title": (e.get("title") or "")[:80],
                "impact": e.get("impact"),
                "forecast": e.get("forecast"),
                "previous": e.get("previous"),
            })
    except Exception as e:
        out["calendar_error"] = str(e)[:200]
    out["server_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return jsonify(out)


_CRYPTO_INST = {"BTC", "ETH", "SOL", "XRP", "MBT", "MET"}


def _is_crypto_row(r) -> bool:
    """A crypto-desk story, or one the read tagged with a coin."""
    if ("category" in r.keys() and r["category"] == "crypto"):
        return True
    try:
        return bool(_CRYPTO_INST & set(json.loads(r["instruments"] or "[]")))
    except (TypeError, ValueError):
        return False


def _feed_region(source_name) -> str:
    try:
        from korvus_engine import FEED_REGION
        return FEED_REGION.get(source_name or "", "")
    except Exception:
        return ""


@app.route("/api/feed/compass-status")
def api_feed_compass_status():
    """Server-to-server live status of the second crawler (Korvus Compass) and
    its analyst agent, for the BlackCrown admin. Same shared key as intel-status."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    try:
        import korvus_compass as compass
        out = compass.admin_status()
    except Exception as e:
        out = {"running": False, "error": f"{e.__class__.__name__}: {str(e)[:160]}"}
    out["server_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
    return jsonify(out)


@app.route("/api/ff-calendar")
def api_ff_calendar():
    """This-week economic calendar for the Forex / Gov News page.
    The provider module (korvus_calendar.py) fetches Forex Factory / FMP
    server-side and caches it, so the browser never trips the feed's CORS
    block or rate limit. Degrades gracefully - a missing module or failed
    fetch just returns an empty list and the page shows its sample week."""
    try:
        from korvus_calendar import get_calendar
    except Exception as e:
        return jsonify({"error": f"calendar module not available: {e}", "events": []})
    try:
        events = get_calendar()
        return jsonify(events)          # page reads a bare array (or {events:[...]})
    except Exception as e:
        return jsonify({"error": str(e), "events": []})


ADMIN_BEACON = os.environ.get("ADMIN_BEACON", "https://admin.blackcrownvxj.com/api/track")


@app.before_request
def _capture_utm():
    """First-touch attribution: the utm params from the visitor's first landing
    ride the session all the way to signup, so every signup maps to a source.
    A landing with no tag is credited to the site that sent it (the Referer
    header, bucketed to a name like google or crown), never to a person."""
    try:
        if "utm" not in session:
            if request.args.get("utm_source"):
                ref = ""
            elif request.method == "GET" and not traffic.is_bot(request.headers.get("User-Agent", "")):
                ref = request.headers.get("Referer", "")
            else:
                return
            touch = traffic.first_touch(request.args, ref)
            if touch:
                session["utm"] = touch
    except Exception:
        pass


_PUBLIC_PAGES = {"/": "home", "/lodestone": "lodestone", "/signup": "signup",
                 "/login": "login", "/legal": "legal"}


@app.before_request
def _count_traffic():
    """Server-side page counts for the admin Board: human views and crawler
    hits per public page, the human visitor's source, and signup submits.
    Counts only; nothing about the visitor is stored."""
    try:
        path = request.path or "/"
        ua = request.headers.get("User-Agent", "")
        bot = traffic.is_bot(ua)
        if request.method == "POST" and path == "/signup":
            traffic.record("step", "signup_submit_bot" if bot else "signup_submit")
            return
        if request.method != "GET":
            return
        key = _PUBLIC_PAGES.get(path)
        if not key and path.startswith("/p/"):
            # only pages that exist are counted: a mistyped or dead address is
            # not a page view, and counting it made dead pages look visited
            nm = path[3:64]
            if not (re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", nm) and os.path.isfile(os.path.join(HERE, "pages", nm + ".html"))):
                return
            key = "p/" + nm
        if not key:
            return
        if key == "home" and current_user.is_authenticated:
            return  # members get the terminal at /, not the landing page
        traffic.record("view_b" if bot else "view_h", key)
        if not bot:
            src = (request.args.get("utm_source") or "").lower()[:24] or \
                traffic.referrer_bucket(request.headers.get("Referer", ""))
            if src:
                traffic.record("src", src)
    except Exception:
        pass


@app.route("/api/k/ev", methods=["POST"])
def k_event():
    """Button clicks from the public pages (elements carrying data-k), sent with
    navigator.sendBeacon, plus one "seen_<page>" per page load from a real
    browser. Crawlers and floods are dropped; always 204."""
    try:
        key = (request.get_data(as_text=True) or "").strip()[:40]
        if re.fullmatch(r"[a-z0-9_]{2,40}", key) and not traffic.is_bot(request.headers.get("User-Agent", "")) \
                and _rate_ok("kev:" + _client_ip(), 120, 3600):
            # "seen_<page>" is the page's own script reporting that a real
            # browser rendered it: the people count, which no plain fetcher
            # (crawler, monitor, link checker) can add to
            if key.startswith("seen_"):
                traffic.record("view_js", key[5:])
            else:
                traffic.record("click", key)
    except Exception:
        pass
    return ("", 204)


@app.route("/api/feed/traffic")
def api_feed_traffic():
    """Server-to-server counts for the BlackCrown admin Board (same X-Intel-Key
    as intel-status): human vs crawler views per page, data-k button clicks,
    the signup funnel steps, and human visitor sources, last 7 vs prior 7 days.
    Also "members": how many accounts exist, as counts only."""
    import hmac
    want = os.getenv("INTEL_STATUS_KEY", "")
    got = request.headers.get("X-Intel-Key", "")
    if not want or not hmac.compare_digest(want, got):
        return jsonify({"error": "forbidden"}), 403
    try:
        days = int(request.args.get("days", 14))
    except Exception:
        days = 14
    out = traffic.summary(days)
    # registered accounts as counts only, so the Board can show the user total
    out["members"] = traffic.member_counts(auth.DB_PATH)
    return jsonify(out)


def _fire_signup_beacon():
    """Best effort, off the request thread: tell the admin box a signup landed
    and which source sent it. Never slows or breaks the signup itself."""
    try:
        utm = session.get("utm") or {}
        src = re.sub(r"[^a-z0-9_-]", "", (utm.get("source") or "direct").lower())[:32] or "direct"
    except Exception:
        src = "direct"

    def _send(k):
        try:
            import urllib.request
            urllib.request.urlopen(ADMIN_BEACON + "?e=signup&k=" + k, timeout=4)
        except Exception:
            pass

    try:
        import threading
        threading.Thread(target=_send, args=(src,), daemon=True).start()
    except Exception:
        pass


def _save_note(pd, pdy):
    """Annual savings vs monthly, computed so it can never drift from Stripe."""
    try:
        m = float(str(pd).replace("$", ""))
        y = float(str(pdy).replace("$", ""))
        s = m * 12 - y
        if s > 0:
            return "save $%.2f vs monthly" % s
    except Exception:
        pass
    return ""


def _public_page(fname):
    """Serve a public marketing page with the live Stripe display price injected
    server-side. The page markup carries comment tokens instead of hardcoded
    dollar amounts, so the price shown always mirrors STRIPE_PRICE_DISPLAY in
    .env and can never drift out of date again. If no display price is
    configured, every token degrades to honest copy with no number."""
    with open(os.path.join(HERE, fname), encoding="utf-8") as f:
        html = f.read()
    pd  = billing.price_display()          # e.g. "$5.99"  (or "")
    pdy = billing.price_display_yearly()   # e.g. "$49.99" (or "")
    tokens = {
        "<!--K_BADGE_PRICE-->": ("Free tier · Pro " + pd + "/mo") if pd else "Free tier · Pro membership",
        "<!--K_PRICE_MO_OPT-->": (pd + "/mo, ") if pd else "",
        "<!--K_PRICE_BIG-->":   (pd + "<span>/mo</span>") if pd else "Pro",
        "<!--K_PRICE_CTA-->":   (", " + pd + "/mo") if pd else "",
        "<!--K_PRICE_YEAR-->":  ("or " + pdy + "/yr billed annually") if pdy else "",
        "<!--K_PRICE_INLINE-->": pd if pd else "the Pro price",
        "<!--K_PRICE_YR_BIG-->": (pdy + "<span>/yr</span>") if pdy else ((pd + "<span>/mo</span>") if pd else "Pro"),
        "<!--K_PRICE_MO_NOTE-->": ("or " + pd + "/mo billed monthly") if pd else "",
        "<!--K_SAVE_NOTE-->": _save_note(pd, pdy),
        "<!--K_PRICE_CTA_YR-->": (", " + pdy + "/yr") if pdy else ((", " + pd + "/mo") if pd else ""),
    }
    for k, v in tokens.items():
        html = html.replace(k, v)
    return html


@app.route("/")
def home():
    # logged-out visitors see the public landing page; members see the terminal
    if current_user.is_authenticated:
        return send_from_directory(HERE, "korvus_dashboard.html")
    return _public_page("korvus_landing.html")


@app.route("/lodestone")
def lodestone_page():
    # public product page for the LodeStone TradingView indicator (Pro perk)
    return _public_page("korvus_lodestone.html")


@app.route("/lodestone-chart.png")
def lodestone_chart():
    # real NQ chart capture with LodeStone applied (marketing asset)
    return send_from_directory(HERE, "lodestone_chart.png")


_ARTICLE_LOOK = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,300;9..144,400;9..144,500'
    '&family=Hanken+Grotesk:wght@400;500;600;700&display=swap" rel="stylesheet">'
    '<link rel="stylesheet" href="/korvus-article.css?v=1">\n'
)


# Guide pages carried no counter of their own: the Board could see hits on
# /p/ pages but not whether a real browser rendered one, or whether a reader
# pressed a signup link. This is the same beacon the home page sends, added
# when the page is served so no guide file changes: one "seen_p_<name>" per
# render and one "guide_signup" per click on a signup link. Counts only.
_GUIDE_COUNTER = (
    '<script>(function(){try{if(!navigator.sendBeacon||navigator.webdriver)return;'
    'navigator.sendBeacon("/api/k/ev","%s");'
    'document.addEventListener("click",function(e){'
    'var a=e.target&&e.target.closest?e.target.closest("a[href]"):null;'
    'if(a&&/^(https:\\/\\/korvus\\.industries)?\\/signup([?#]|$)/.test(a.getAttribute("href")||""))'
    '{try{navigator.sendBeacon("/api/k/ev","guide_signup")}catch(_){}}},true);'
    '}catch(_){}})();</script>\n'
)


def _guide_seen_key(name):
    """The event key a guide page reports when a real browser renders it.
    /api/k/ev takes lowercase letters, digits and underscores, 40 at most."""
    return ("seen_p_" + name.replace("-", "_"))[:40]


@app.route("/korvus-article.css")
def korvus_article_css():
    # the shared look for the public article pages under /p/
    r = send_from_directory(HERE, "korvus_article.css", mimetype="text/css")
    r.headers["Cache-Control"] = "public, max-age=300"
    return r


@app.route("/korvus-theme.css")
def korvus_theme_css():
    # the shared look (type, colour, surfaces) every page loads after its own styles
    r = send_from_directory(HERE, "korvus_theme.css", mimetype="text/css")
    r.headers["Cache-Control"] = "public, max-age=300"
    return r


@app.route("/favicon.ico")
def favicon_ico():
    return send_from_directory(HERE, "favicon.ico")


@app.route("/favicon.png")
def favicon_png():
    return send_from_directory(HERE, "favicon.png")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(HERE, "apple-touch-icon.png")


@app.route("/og-image.png")
def og_image():
    return send_from_directory(HERE, "og-image.png")


@app.route("/robots.txt")
def robots_txt():
    return send_from_directory(HERE, "robots.txt")


@app.route("/sitemap.xml")
def sitemap_xml():
    return send_from_directory(HERE, "sitemap.xml")


INDEXNOW_KEY = "bc1f4e2a7d5946c8a3b0e6d1f8279c4b"


@app.route("/" + INDEXNOW_KEY + ".txt")
def indexnow_key():
    # IndexNow ownership key: lets the company push new pages to Bing/Yandex
    return INDEXNOW_KEY, 200, {"Content-Type": "text/plain"}


@app.route("/p/<name>")
def public_marketing_page(name):
    # Open marketing pages created by the BlackCrown agents. Any .html file in
    # the pages/ folder serves at /p/<name> with no code change and no restart.
    # Names are strictly sanitized; nothing outside pages/ is reachable.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", name or ""):
        return ("not found", 404)
    fp = os.path.join(HERE, "pages", name + ".html")
    if not os.path.isfile(fp):
        # a link that differs only by its hyphens (ict-killzones for
        # ict-kill-zones) is sent on to the real page instead of a dead end
        flat = name.replace("-", "")
        try:
            hits = [f[:-5] for f in os.listdir(os.path.join(HERE, "pages"))
                    if f.endswith(".html") and f[:-5].replace("-", "") == flat]
        except OSError:
            hits = []
        if len(hits) == 1:
            return redirect("/p/" + hits[0], code=301)
        return ("not found", 404)
    with open(fp, encoding="utf-8") as f:
        html = f.read()
    # every article picks up the shared Korvus look; the page's own CSS still loads first
    if "/korvus-article.css" not in html and "</head>" in html:
        html = html.replace("</head>", _ARTICLE_LOOK + "</head>", 1)
    # and reports a real browser render and signup link clicks, as counts only
    if "</body>" in html:
        head, _, tail = html.rpartition("</body>")
        html = head + (_GUIDE_COUNTER % _guide_seen_key(name)) + "</body>" + tail
    return html


@app.route("/terminal")
@login_required
def terminal():
    # explicit terminal route (always gated)
    return send_from_directory(HERE, "korvus_dashboard.html")


@app.route("/forex")
@login_required
def forex():
    # Forex / Gov News economic calendar - a sibling of the terminal (gated)
    return send_from_directory(HERE, "korvus_forex_calendar.html")


# ----------------------------------------------------------------------------
# AUTH ROUTES
# ----------------------------------------------------------------------------
def _render(page, message_html=""):
    """Load a static auth page and inject a message into the <!--MESSAGE--> slot."""
    with open(os.path.join(HERE, page), encoding="utf-8") as f:
        html = f.read()
    return html.replace("<!--MESSAGE-->", message_html)


# ----------------------------------------------------------------------------
# SIGNUP / RESEND ABUSE GUARDS
# A tiny in-memory rate limiter (this deployment runs a single gunicorn
# worker, so process memory is the shared state). Keys are pruned on use.
# ----------------------------------------------------------------------------
_rl_hits = {}

def _rate_ok(key, limit, window_sec):
    """True if `key` has fewer than `limit` hits inside `window_sec`.
    Records the hit when allowed."""
    now = time.time()
    hits = [t for t in _rl_hits.get(key, []) if now - t < window_sec]
    if len(hits) >= limit:
        _rl_hits[key] = hits
        return False
    hits.append(now)
    _rl_hits[key] = hits
    # opportunistic prune so the dict never grows without bound
    if len(_rl_hits) > 5000:
        for k in [k for k, v in _rl_hits.items() if not v or now - v[-1] > 86400]:
            _rl_hits.pop(k, None)
    return True


def _client_ip():
    """Real client IP behind nginx (first X-Forwarded-For entry), else remote_addr."""
    xf = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return xf or (request.remote_addr or "unknown")


# Admins never get locked out by the email-verification gate, even if their
# own account predates verification enforcement.
def _admin_login_exempt(username):
    uname = (username or "").strip()
    if uname in ADMIN_USERNAMES:
        return True
    try:
        from korvus_admin import ADMIN_USERS as _hardcoded_admins
        return uname.lower() in _hardcoded_admins
    except Exception:
        return False


def _signup_bot_check():
    """Server-side bot screens for the signup form. Returns None when the
    submission looks human, else an error string to show (or '' to silently
    swallow a trap hit). Screens:
      1. trap field - a visually hidden field no person ever types in
      2. time gate  - a JS-stamped field; the form must be open >= 3 seconds
      3. rate limit - max 5 signups per IP per hour

    The trap alone is not proof of a bot: browsers and password managers
    sometimes fill a hidden text field with the visitor's own username or
    email. So a filled trap only swallows the submit when the rest of it looks
    scripted too. A person caught by autofill goes on to the normal checks
    (and still has to verify the email before logging in). Every trap hit is
    counted by cause so the admin can tell bots from people.
    """
    # the page stamps form_ts (ms since epoch) via JS on load.
    # Missing stamp = no JS (scripted client). Instant submit = bot.
    ts_raw = (request.form.get("form_ts") or "").strip()
    try:
        age_sec = (time.time() * 1000 - float(ts_raw)) / 1000.0
    except Exception:
        age_sec = None
    timed_ok = age_sec is not None and 3 <= age_sec <= 21600

    # 1) trap field
    hp = (request.form.get("hp_field") or "").strip()
    if hp:
        own = {(request.form.get(k) or "").strip().lower() for k in ("username", "email")}
        own.discard("")
        autofilled = hp.lower() in own or hp == (request.form.get("password") or "")
        if age_sec is None:
            cause = "hp_no_script"      # no JS ran: a scripted client
        elif not timed_ok:
            cause = "hp_instant"        # filled and sent in under 3 seconds
        elif not autofilled:
            cause = "hp_junk"           # human pace, but the trap holds text that is not theirs
        else:
            cause = "hp_autofill"       # human pace, trap holds their own username or email
        try:
            traffic.record("step", cause)
        except Exception:
            pass
        print(f"  [signup] trap filled from {_client_ip()} ({cause}, age={age_sec})")
        if cause != "hp_autofill":
            return ""
    # 2) time gate
    if not timed_ok:
        print(f"  [signup] time-gate failed from {_client_ip()} (age={age_sec})")
        return "Something went wrong submitting the form. Please try again."
    # 3) per-IP rate limit
    if not _rate_ok("signup:" + _client_ip(), 5, 3600):
        print(f"  [signup] rate limit hit from {_client_ip()}")
        return "Too many signups from this network. Please try again later."
    return None


@app.route("/signup", methods=["GET", "POST"])
def signup_page():
    if current_user.is_authenticated:
        return redirect("/")
    if request.method == "POST":
        bot_err = _signup_bot_check()
        if bot_err == "":
            # honeypot hit: feign success so the bot moves on; no account exists
            traffic.record("step", "signup_honeypot")
            return _render("korvus_signup.html",
                '<div class="msg ok">Account created. Check your email to verify.</div>')
        if bot_err:
            traffic.record("step", "signup_blocked")
            return _render("korvus_signup.html", f'<div class="msg err">{bot_err}</div>')
        ok, msg, token = auth.create_user(
            request.form.get("username"),
            request.form.get("email"),
            request.form.get("password"),
        )
        if ok:
            traffic.record("step", "signup_created")
            _fire_signup_beacon()
            auth.send_verification_email(request.form.get("email"), token)
            return _render("korvus_signup.html",
                f'<div class="msg ok">{msg} We sent a verification link to your email. '
                f'Click it, then <a href="/login" style="color:#9fe9bd;text-decoration:underline">log in</a>.</div>')
        traffic.record("step", "signup_rejected")
        return _render("korvus_signup.html", f'<div class="msg err">{msg}</div>')
    return _render("korvus_signup.html")


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if current_user.is_authenticated:
        return redirect("/")
    if request.method == "POST":
        row = auth.verify_password(request.form.get("username"), request.form.get("password"))
        if row:
            # Email verification gate: credentials are right, but the mailbox
            # hasn't been confirmed yet. Blocks throwaway/bot accounts from
            # ever reaching the terminal. Admins are exempt (never locked out).
            if not row.get("email_verified") and not _admin_login_exempt(row.get("username")):
                traffic.record("step", "login_unverified")
                u_link = _urlquote(row.get("username") or "")
                return _render("korvus_login.html",
                    '<div class="msg err">Please verify your email before logging in. '
                    'We sent a link to the address you signed up with. '
                    f'<a href="/resend-verification?u={u_link}" '
                    'style="color:#ffb3af;text-decoration:underline">Resend the link</a></div>')
            login_user(KorvusUser(row), remember=True)
            traffic.record("step", "login_ok")
            return redirect("/")
        traffic.record("step", "login_failed")
        return _render("korvus_login.html",
            '<div class="msg err">Incorrect username or password.</div>')
    return _render("korvus_login.html")


@app.route("/logout")
def logout():
    logout_user()
    return redirect("/")


@app.route("/resend-verification")
def resend_verification_public():
    """Public resend path for members blocked at login by the verification
    gate. Looks up the account by username, reissues the token, and emails it.
    Rate limited per IP and per account; the response is generic either way so
    account existence is never leaked."""
    uname = (request.args.get("u") or "").strip()
    generic = ('<div class="msg ok">If that account needs verifying, a fresh '
               'link is on its way to its email address.</div>')
    if not uname:
        return _render("korvus_login.html", generic)
    if not _rate_ok("resend-ip:" + _client_ip(), 5, 3600) or \
       not _rate_ok("resend-user:" + uname.lower(), 1, 300):
        return _render("korvus_login.html",
            '<div class="msg err">Please wait a few minutes before requesting '
            'another verification email.</div>')
    try:
        user = auth.get_user_by_username(uname)
        if user and not user.get("email_verified"):
            token, email = auth.resend_verification(user.get("email"))
            if token:
                auth.send_verification_email(email, token)
                print(f"  [verify] resend for {uname} from {_client_ip()}")
    except Exception as e:
        print(f"  [verify] resend failed for {uname}: {e}")
    return _render("korvus_login.html", generic)


@app.route("/verify")
def verify():
    ok = auth.confirm_email(request.args.get("token"))
    if ok:
        traffic.record("step", "email_verified")
    note = ("Your email is verified - thank you." if ok
            else "That verification link is invalid or already used.")
    cls = "ok" if ok else "err"
    return _render("korvus_login.html", f'<div class="msg {cls}">{note}</div>')


@app.route("/unsubscribe", methods=["GET", "POST"])
def unsubscribe():
    """The link in every weekly email. A GET only asks, because mail scanners
    open links on their own and must not be able to unsubscribe anyone. A POST
    does it: the button on that page, or a mail provider's one-click header.
    &undo=1 puts the member back the same way."""
    tok = (request.args.get("t") or "")[:120]
    undo = request.args.get("undo") == "1"
    safe = re.sub(r"[^A-Za-z0-9_\-]", "", tok)
    if request.method == "POST":
        try:
            import korvus_weekly
            who = korvus_weekly.unsubscribe(safe, resubscribe=undo)
        except Exception:
            who = None
        if not who:
            return _render("korvus_login.html", '<div class="msg err">That link is invalid or has expired.</div>'), 400
        if undo:
            return _render("korvus_login.html", '<div class="msg ok">You are back on the weekly email.</div>')
        return _render("korvus_login.html",
                       '<div class="msg ok">You are off the weekly email. Nothing else about your account changed. '
                       f'<a href="/unsubscribe?t={safe}&undo=1" style="color:inherit;">Put me back</a></div>')
    if len(safe) < 16:
        return _render("korvus_login.html", '<div class="msg err">That link is invalid or has expired.</div>'), 400
    ask, yes = (("Put you back on the weekly email?", "Yes, put me back") if undo
                else ("Stop the weekly email from Korvus?", "Yes, unsubscribe"))
    return _render("korvus_login.html",
                   f'<div class="msg ok">{ask}<form method="post" action="/unsubscribe?t={safe}{"&undo=1" if undo else ""}" '
                   f'style="margin:12px 0 0;"><button class="btn" type="submit">{yes}</button></form></div>')


@app.route("/forgot")
def forgot_page():
    return send_from_directory(HERE, "korvus_forgot.html")


@app.route("/reset")
def reset_page():
    return send_from_directory(HERE, "korvus_reset.html")


@app.route("/api/forgot", methods=["POST"])
def api_forgot():
    data = request.get_json(silent=True) or {}
    token, email = auth.create_reset_token(data.get("email"))
    if token:
        auth.send_reset_email(email, token)
    # generic response either way - never reveal whether an account exists
    return jsonify({"ok": True,
                    "message": "If an account exists for that email, a reset link is on its way."})


@app.route("/api/reset", methods=["POST"])
def api_reset():
    data = request.get_json(silent=True) or {}
    ok, msg = auth.reset_password(data.get("token"), data.get("new"))
    return (jsonify({"ok": ok, "message": msg}), 200 if ok else 400)


def _free_preview() -> bool:
    """True while the owner's admin 'free-tier preview' switch is on for this
    browser session. Every tier decision below treats the session as free, so
    the owner sees exactly what free members see. Server-side only."""
    try:
        return bool(session.get("korvus_free_preview"))
    except Exception:
        return False


@app.route("/api/me")
def api_me():
    """Lets the dashboard / account page know who's logged in, their tier,
    profile fields, and billing state."""
    if current_user.is_authenticated:
        _online[current_user.id] = dt.datetime.now(dt.timezone.utc)
        u = auth.get_user_by_id(current_user.id) or {}
        # Whether the configured feed serves REAL CME futures (Databento). In
        # native mode EVERY tier prices the real contracts: Pro reads the live
        # tape, free reads the same tape time-shifted 15 minutes server-side.
        _native_fut = False
        try:
            from korvus_quotes import native_futures
            _native_fut = bool(native_futures())
        except Exception:
            _native_fut = False
        return jsonify({"auth": True,
                        "username": u.get("username"),
                        "email": u.get("email"),
                        "tier": ("free" if _free_preview() else u.get("tier")),
                        "verified": bool(u.get("email_verified")),
                        "subscription_status": u.get("subscription_status"),
                        "current_period_end": u.get("current_period_end"),
                        "alert_opt_in": int(u.get("alert_opt_in") if u.get("alert_opt_in") is not None else 1),
                        "tv_username": u.get("tv_username") or "",
                        "is_owner": bool(TRADOVATE_OWNER and u.get("username") == TRADOVATE_OWNER),
                        "native_futures": _native_fut,
                        "realtime": bool(_native_fut and (not _free_preview()) and (
                            (u.get("tier") == "pro")
                            or (u.get("username") in ADMIN_USERNAMES))),
                        "preview_free": _free_preview(),
                        "compass": _is_operator(),
                        "crypto": _crypto_open(),
                        "billing_enabled": billing.billing_enabled(),
                        "price_display": billing.price_display(),
                        "yearly_enabled": billing.yearly_enabled(),
                        "price_display_yearly": billing.price_display_yearly()})
    return jsonify({"auth": False,
                    "billing_enabled": billing.billing_enabled(),
                    "price_display": billing.price_display(),
                    "yearly_enabled": billing.yearly_enabled(),
                    "price_display_yearly": billing.price_display_yearly()})


# ----------------------------------------------------------------------------
# BILLING (Stripe subscriptions) - see korvus_billing.py
# ----------------------------------------------------------------------------
@app.route("/upgrade")
@login_required
def upgrade_page():
    return send_from_directory(HERE, "korvus_upgrade.html")


@app.route("/api/billing/checkout", methods=["POST"])
@login_required
def billing_checkout():
    data = request.get_json(silent=True) or {}
    interval = "year" if data.get("interval") == "year" else "month"
    user = auth.get_user_by_id(current_user.id)
    url, err = billing.create_checkout_url(user, interval=interval)
    return (jsonify({"url": url}) if url else (jsonify({"error": err}), 400))


# ----------------------------------------------------------------------------
# ACCOUNT / PROFILE
# ----------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# KORVUS COMPASS: the long-term investing board (Operator feature).
# Free members see the button on the terminal, locked, pointing at /upgrade.
# The page and every /api/compass/* route enforce the tier here, server-side.
# ---------------------------------------------------------------------------
def _is_operator() -> bool:
    if not current_user.is_authenticated:
        return False
    is_owner = current_user.username in ADMIN_USERNAMES
    return (current_user.tier == "pro" or is_owner) and not _free_preview()


_compass_cache = {"at": 0.0, "data": None}


@app.route("/compass")
@login_required
def compass_page():
    if not _is_operator():
        return redirect("/upgrade?from=compass")
    return send_from_directory(HERE, "korvus_compass.html")


def _compass_gate():
    if not current_user.is_authenticated:
        return jsonify({"error": "login_required"}), 401
    if not _is_operator():
        return jsonify({"error": "operator_required", "upgrade": "/upgrade?from=compass"}), 403
    return None


@app.route("/api/compass/list")
def api_compass_list():
    blocked = _compass_gate()
    if blocked:
        return blocked
    import time as _t
    import korvus_compass as compass
    if not _compass_cache["data"] or _t.time() - _compass_cache["at"] > 60:
        _compass_cache["data"] = compass.api_list()
        _compass_cache["at"] = _t.time()
    return jsonify(_compass_cache["data"])


@app.route("/api/compass/stock/<symbol>")
def api_compass_stock(symbol):
    blocked = _compass_gate()
    if blocked:
        return blocked
    import korvus_compass as compass
    d = compass.api_stock(symbol)
    if not d:
        return jsonify({"error": "not_found"}), 404
    return jsonify(d)


@app.route("/api/compass/events")
def api_compass_events():
    blocked = _compass_gate()
    if blocked:
        return blocked
    import korvus_compass as compass
    try:
        limit = max(1, min(200, int(request.args.get("limit", 80))))
    except ValueError:
        limit = 80
    return jsonify({"events": compass.api_events(limit, request.args.get("symbol", ""))})


# ---------------------------------------------------------------------------
# COMPASS FAVS: starred stocks watched for downsides, with email alerts
# (korvus_favs.py). Same Operator gate as the rest of the Compass. The Compass
# crawler runs the checks; these routes only read and change the member's list.
# ---------------------------------------------------------------------------
_fav_test_at = {}


def _favs_payload():
    import korvus_favs as favs
    import korvus_compass as compass
    rows = favs.list_favs(current_user.id)
    snaps = compass.fav_snapshots([f["symbol"] for f in rows])
    out = []
    for f in rows:
        sn = snaps.get(f["symbol"]) or {}
        d = favs.public(f, sn.get("judge_price"))
        d.update(n=sn.get("name"), p=sn.get("judge_price"), tr=sn.get("trend"), tt=sn.get("trend_tone"),
                 rd=sn.get("read"), sc=sn.get("score"))
        out.append(d)
    u = auth.get_user_by_id(current_user.id) or {}
    return {"favs": out, "max": favs.MAX_FAVS, "defaults": favs.DEFAULTS,
            "email_ready": bool(u.get("email") and int(u.get("email_verified") or 0)),
            "labels": favs.KIND_LABEL, "note": favs.FOOTNOTE}


def _json_body():
    if not request.is_json:
        return None
    return request.get_json(silent=True) or {}


@app.route("/api/compass/favs", methods=["GET", "POST"])
def api_compass_favs():
    """GET: the member's starred stocks. POST {symbol, on}: star or unstar one."""
    blocked = _compass_gate()
    if blocked:
        return blocked
    import korvus_favs as favs
    import korvus_compass as compass
    if request.method == "GET":
        return jsonify(_favs_payload())
    data = _json_body()
    if data is None:
        return jsonify({"ok": False, "message": "Send JSON."}), 400
    sym = favs.norm_symbol(data.get("symbol") or "")
    if not data.get("on", True):
        favs.remove_fav(current_user.id, sym)
        return jsonify(dict(_favs_payload(), ok=True, message="Removed from your Favs."))
    snap = compass.fav_snapshots([sym]).get(sym)
    if not snap or snap.get("kind") == "etf":
        return jsonify({"ok": False, "message": "Only stocks on the Compass board can be starred."}), 404
    ok, msg, _ = favs.add_fav(current_user.id, sym, snap.get("judge_price"), stock=snap)
    return jsonify(dict(_favs_payload(), ok=ok, message=msg)), (200 if ok else 400)


@app.route("/api/compass/favs/<symbol>", methods=["POST"])
def api_compass_fav_settings(symbol):
    """Change one fav's alert lines: drop_pct, trail_pct, trend_alert,
    warn_alert, read_alert, email_on, ref_price, invested."""
    blocked = _compass_gate()
    if blocked:
        return blocked
    import korvus_favs as favs
    data = _json_body()
    if data is None:
        return jsonify({"ok": False, "message": "Send JSON."}), 400
    ok, msg, _ = favs.update_settings(current_user.id, symbol, data)
    return jsonify(dict(_favs_payload(), ok=ok, message=msg)), (200 if ok else 400)


@app.route("/api/compass/favs/<symbol>/test", methods=["POST"])
def api_compass_fav_test(symbol):
    """Send the member a sample alert at their own address. Once per 10 minutes."""
    blocked = _compass_gate()
    if blocked:
        return blocked
    import time as _t
    import korvus_favs as favs
    import korvus_compass as compass
    if _json_body() is None:
        return jsonify({"ok": False, "message": "Send JSON."}), 400
    fav = favs.get_fav(current_user.id, symbol)
    if not fav:
        return jsonify({"ok": False, "message": "Star the stock first."}), 404
    last = _fav_test_at.get(current_user.id, 0)
    if _t.time() - last < 600:
        return jsonify({"ok": False, "message": "A test was just sent. Try again in a few minutes."}), 429
    u = auth.get_user_by_id(current_user.id) or {}
    if not favs.can_email(u):
        return jsonify({"ok": False, "message": "Verify your email on the Account page first."}), 400
    _fav_test_at[current_user.id] = _t.time()
    snap = compass.fav_snapshots([fav["symbol"]]).get(fav["symbol"]) or {}
    sent = favs.send_test(u, fav, snap.get("judge_price"), auth.SITE_URL)
    return jsonify({"ok": bool(sent), "message": ("Test sent to your account email." if sent
                                                   else "The test email could not be sent.")})


# ---------------------------------------------------------------------------
# KORVUS CRYPTO COMPASS: the crypto setups board (Operator feature, same gate
# as the Compass). CRYPTO_FREE=1 opens it to every signed-in member.
# ---------------------------------------------------------------------------
_crypto_cache = {"at": 0.0, "data": None}


def _crypto_open() -> bool:
    if os.getenv("CRYPTO_FREE", "0").strip().lower() in ("1", "true", "yes", "on"):
        return bool(current_user.is_authenticated)
    return _is_operator()


@app.route("/crypto")
@login_required
def crypto_page():
    if not _crypto_open():
        return redirect("/upgrade?from=crypto")
    return send_from_directory(HERE, "korvus_crypto.html")


def _crypto_gate():
    if not current_user.is_authenticated:
        return jsonify({"error": "login_required"}), 401
    if not _crypto_open():
        return jsonify({"error": "operator_required", "upgrade": "/upgrade?from=crypto"}), 403
    return None


@app.route("/api/crypto/list")
def api_crypto_list():
    blocked = _crypto_gate()
    if blocked:
        return blocked
    import time as _t
    import korvus_crypto as crypto
    if not _crypto_cache["data"] or _t.time() - _crypto_cache["at"] > 60:
        _crypto_cache["data"] = crypto.api_list()
        _crypto_cache["at"] = _t.time()
    return jsonify(_crypto_cache["data"])


@app.route("/api/crypto/coin/<cid>")
def api_crypto_coin(cid):
    blocked = _crypto_gate()
    if blocked:
        return blocked
    import korvus_crypto as crypto
    d = crypto.api_coin(cid)
    if not d:
        return jsonify({"error": "not_found"}), 404
    return jsonify(d)


@app.route("/api/crypto/record")
def api_crypto_record():
    blocked = _crypto_gate()
    if blocked:
        return blocked
    import korvus_crypto as crypto
    return jsonify(crypto.api_record())


@app.route("/account")
@login_required
def account_page():
    return send_from_directory(HERE, "korvus_account.html")


@app.route("/api/account/username", methods=["POST"])
@login_required
def account_username():
    data = request.get_json(silent=True) or {}
    ok, msg = auth.update_username(current_user.id, data.get("username"))
    return (jsonify({"ok": ok, "message": msg}), 200 if ok else 400)


@app.route("/api/account/tv-username", methods=["POST"])
@login_required
def account_tv_username():
    """Save the member's exact TradingView username for LodeStone access grants.
    When a PRO member sets, changes, or clears it, ping Discord so the owner
    can grant or revoke on TradingView. Free-tier saves stay silent; their
    grant notification fires from the billing webhook when they upgrade."""
    data = request.get_json(silent=True) or {}
    before = auth.get_user_by_id(current_user.id) or {}
    old_tv = (before.get("tv_username") or "").strip()
    ok, msg = auth.set_tv_username(current_user.id, data.get("tv_username"))
    if ok and before.get("tier") == "pro":
        after = auth.get_user_by_id(current_user.id) or {}
        new_tv = (after.get("tv_username") or "").strip()
        if new_tv != old_tv and (new_tv or old_tv):
            notify.tv_username_changed(before.get("username"), old_tv, new_tv)
    return (jsonify({"ok": ok, "message": msg}), 200 if ok else 400)


@app.route("/api/account/password", methods=["POST"])
@login_required
def account_password():
    data = request.get_json(silent=True) or {}
    ok, msg = auth.change_password(current_user.id, data.get("current"), data.get("new"))
    return (jsonify({"ok": ok, "message": msg}), 200 if ok else 400)


@app.route("/api/account/email", methods=["POST"])
@login_required
def account_email():
    data = request.get_json(silent=True) or {}
    ok, msg, token, new_email = auth.change_email(current_user.id, data.get("email"))
    if ok:
        auth.send_verification_email(new_email, token)
    return (jsonify({"ok": ok, "message": msg}), 200 if ok else 400)


@app.route("/api/account/resend-verification", methods=["POST"])
@login_required
def account_resend():
    u = auth.get_user_by_id(current_user.id) or {}
    token, email = auth.resend_verification(u.get("email"))
    if token:
        auth.send_verification_email(email, token)
    return jsonify({"ok": True, "message": "If your email needs verifying, a new link is on its way."})


@app.route("/api/account/alerts", methods=["POST"])
@login_required
def account_alerts():
    """Toggle high-impact email alerts for the current user."""
    data = request.get_json(silent=True) or {}
    auth.set_alert_opt_in(current_user.id, bool(data.get("on")))
    return jsonify({"ok": True,
                    "message": "Alerts on." if data.get("on") else "Alerts off."})


@app.route("/api/account/delete-check")
@login_required
def account_delete_check():
    """Pre-flight for the Delete account card: is deletion allowed right now?
    Same live Stripe check the delete itself runs, so the UI never promises
    something the server will refuse."""
    u = auth.get_user_by_id(current_user.id) or {}
    if u.get("username") in ADMIN_USERNAMES:
        return jsonify({"allowed": False, "reason": "Owner accounts can't be deleted from this page."})
    blocked, reason, ends = billing.deletion_block(u)
    return jsonify({"allowed": not blocked, "reason": reason, "ends_at": ends})


@app.route("/api/account/delete", methods=["POST"])
@login_required
def account_delete():
    """Permanently delete the signed-in account. Order matters:
    password -> owner guard -> LIVE Stripe gate (fails closed) -> detach cards
    -> delete row + per-user files -> confirmation email -> sign out."""
    data = request.get_json(silent=True) or {}
    ip = _client_ip()
    if not _rate_ok(f"acctdel:{current_user.id}:{ip}", 5, 3600):
        return jsonify({"ok": False, "message": "Too many attempts. Try again in an hour."}), 429
    if (data.get("confirm") or "").strip().upper() != "DELETE":
        return jsonify({"ok": False, "message": "Type DELETE to confirm."}), 400
    if not auth.check_password(current_user.id, data.get("password")):
        return jsonify({"ok": False, "message": "Password is incorrect."}), 400

    u = auth.get_user_by_id(current_user.id) or {}
    if u.get("username") in ADMIN_USERNAMES:
        return jsonify({"ok": False, "message": "Owner accounts can't be deleted from this page."}), 403
    blocked, reason, ends = billing.deletion_block(u)
    if blocked:
        return jsonify({"ok": False, "message": reason, "ends_at": ends}), 409

    billing.remove_payment_methods(u)
    gone = auth.delete_user(current_user.id)
    if not gone:
        return jsonify({"ok": False, "message": "Account not found."}), 404
    try:
        import korvus_favs
        korvus_favs.delete_user_favs(gone["id"])
    except Exception as e:
        print(f"  [account] compass favs cleanup failed: {e}")
    try:
        wl = os.path.join(HERE, f"watchlist_{gone['id']}.json")
        if os.path.exists(wl):
            os.remove(wl)
    except Exception as e:
        print(f"  [account] watchlist cleanup failed: {e}")
    _online.pop(str(gone["id"]), None)
    try:
        auth.send_account_deleted_email(gone.get("email"), gone.get("username"))
    except Exception as e:
        print(f"  [account] deletion email failed: {e}")
    try:
        notify.member_deleted(gone.get("username"), (gone.get("tv_username") or "").strip(),
                              gone.get("tier") == "pro")
    except Exception:
        pass
    logout_user()
    session.clear()
    return jsonify({"ok": True, "message": "Your account has been deleted."})


@app.route("/api/billing/portal", methods=["POST"])
@login_required
def billing_portal():
    user = auth.get_user_by_id(current_user.id)
    url, err = billing.create_portal_url(user)
    return (jsonify({"url": url}) if url else (jsonify({"error": err}), 400))


@app.route("/api/billing/webhook", methods=["POST"])
def billing_webhook():
    # raw body + signature header are required for verification
    status, msg = billing.handle_webhook(request.get_data(),
                                          request.headers.get("Stripe-Signature", ""))
    return (msg, status)


# in-memory "currently online" tracker: user_id -> last-seen UTC.
# Counts sessions seen in the last 5 minutes. Resets on server restart
# (fine - it's a live gauge, not a stored stat).
_online = {}

@app.route("/api/online")
def api_online():
    """Real count of members active in the last 5 minutes."""
    now = dt.datetime.now(dt.timezone.utc)
    if current_user.is_authenticated:
        _online[current_user.id] = now
    cutoff = now - dt.timedelta(minutes=5)
    active = [uid for uid, seen in list(_online.items()) if seen >= cutoff]
    # tidy stale entries
    for uid in list(_online.keys()):
        if _online[uid] < cutoff:
            del _online[uid]
    return jsonify({"online": len(active)})


# ----------------------------------------------------------------------------
# OWNER / ADMIN DASHBOARD  (gated by ADMIN_USERNAMES in .env)
# ----------------------------------------------------------------------------
def _is_admin():
    return current_user.is_authenticated and current_user.username in ADMIN_USERNAMES


def _is_tradovate_owner():
    """True only for the single owner account named in TRADOVATE_OWNER.
    Used to gate the live CME feed so it never reaches a paying member -
    the real-time data stays the owner's own personal-use entitlement."""
    return (current_user.is_authenticated and TRADOVATE_OWNER
            and current_user.username == TRADOVATE_OWNER)


@app.route("/legal")
def legal():
    # serves the Terms of Service / Privacy / Risk Disclosure page
    return send_from_directory(HERE, "korvus_legal.html")


# ----------------------------------------------------------------------------
# PHASE 3 - live quotes for the panels
# ----------------------------------------------------------------------------
from flask import request

WATCHLIST_PATH = os.path.join(HERE, "watchlist.json")


@app.route("/api/tradovate")
@login_required
def api_tradovate():
    """OWNER-ONLY live CME quotes (MNQ/MES) from the owner's own Tradovate feed.

    Hard-gated to TRADOVATE_OWNER: any other account gets 403, so the
    real-time exchange data is NEVER served to a member. That gate is what
    keeps this personal-use rather than redistribution. The background socket
    starts lazily on the first owner request and only if TRADOVATE_* creds are
    set in .env (and the account holds a CME data entitlement)."""
    if not _is_tradovate_owner():
        return jsonify({"error": "forbidden"}), 403
    try:
        import korvus_tradovate as tv
    except Exception as e:
        return jsonify({"configured": False, "quotes": {}, "note": f"module unavailable: {e}"})

    configured = bool(tv.TRADOVATE_USERNAME and tv.TRADOVATE_PASSWORD and tv.TRADOVATE_SECRET)
    if not configured:
        return jsonify({"configured": False, "quotes": {},
                        "note": "set TRADOVATE_* in .env (and hold a CME data subscription)"})

    global _tv_started
    client = tv.get_client()
    if not _tv_started:
        try:
            client.start(TRADOVATE_ROOTS)   # idempotent; spins up one bg socket
            _tv_started = True
        except Exception as e:
            return jsonify({"configured": True, "quotes": {}, "note": f"start error: {e}"})

    return jsonify({"configured": True,
                    "env": tv.TRADOVATE_ENV,
                    "quotes": client.get(TRADOVATE_ROOTS)})


@app.route("/api/quotes")
def api_quotes():
    """
    Live prices for a comma-separated ?symbols= list.
    TIER ENFORCEMENT (server-side, not bypassable):
      - pro users get the configured live provider (e.g. databento)
      - free / logged-out users are forced onto the delayed feed
    """
    try:
        from korvus_quotes import get_quotes
    except Exception as e:
        return jsonify({"error": f"quotes module not available: {e}", "quotes": {}})
    symbols = (request.args.get("symbols") or "").split(",")
    symbols = [s.strip().upper() for s in symbols if s.strip()]
    if not symbols:
        return jsonify({"quotes": {}, "_meta": {}})

    is_owner = (current_user.is_authenticated
                and current_user.username in ADMIN_USERNAMES)
    is_pro = (current_user.is_authenticated
              and (current_user.tier == "pro" or is_owner)
              and not _free_preview())
    # free/logged-out -> force delayed feed regardless of the configured provider
    data = get_quotes(symbols, force_delayed=not is_pro)
    meta = data.pop("_meta", {})
    meta["tier"] = "pro" if is_pro else "free"
    meta["delayed"] = not is_pro
    try:
        from korvus_quotes import FREE_DELAY_MIN
        meta["delay_min"] = 0 if is_pro else FREE_DELAY_MIN
    except Exception:
        pass
    return jsonify({"quotes": data, "meta": meta})


@app.route("/api/intraday")
def api_intraday():
    """
    Real intraday % series (price vs prev close) for the index tape charts.
    The dedicated intraday-bar provider was retired, so this returns an empty
    series per symbol and the client keeps its live-accumulated line. The route
    is preserved so the tape and any callers keep working.
    """
    try:
        from korvus_quotes import get_intraday
    except Exception as e:
        return jsonify({"error": f"intraday module not available: {e}", "_meta": {}})
    symbols = (request.args.get("symbols") or "").split(",")
    symbols = [s.strip().upper() for s in symbols if s.strip()]
    if not symbols:
        return jsonify({"_meta": {}})

    is_pro = (current_user.is_authenticated and current_user.tier == "pro"
              and not _free_preview())
    data = get_intraday(symbols, force_delayed=not is_pro)
    meta = data.pop("_meta", {}) or {}
    meta["tier"] = "pro" if is_pro else "free"
    data["_meta"] = meta
    return jsonify(data)


# Index proxies for the SMT panel: NQ->QQQ, ES->SPY, YM->DIA
def _smt_session_windows(now_utc):
    """Korvus session map in ET (matches the terminal's Session Map row):
    Asia 18:00-24:00, London 00:00-08:00, New York 08:00-17:00; 17:00-18:00 is
    the CME maintenance hour (no session). Returns (cur_name, cur_start_ts,
    prior_name, prior_start_ts, prior_end_ts) as epoch seconds, or None during
    the maintenance hour. The PRIOR session is the swing anchor, ICT-style:
    New York trades against the London range, London against Asia, and Asia
    against the prior New York session."""
    from zoneinfo import ZoneInfo
    et = now_utc.astimezone(ZoneInfo("America/New_York"))
    day = et.replace(hour=0, minute=0, second=0, microsecond=0)

    def H(hours, days=0):
        return (day + dt.timedelta(days=days, hours=hours)).timestamp()

    h = et.hour + et.minute / 60.0
    if h < 8:
        return ("London", H(0), "Asia", H(18, -1), H(0))
    if h < 17:
        return ("New York", H(8), "London", H(0), H(8))
    if h < 18:
        return None
    return ("Asia", H(18), "New York", H(8), H(17))


_SMT_LEGS = [("NQ", "QQQ"), ("ES", "SPY"), ("YM", "DIA")]

@app.route("/api/smt")
def api_smt():
    """
    REAL intraday divergence between the three index proxies, computed from
    live data (no faked verdict). For each index we measure where price sits
    in TODAY's range: rangePos = (price - low) / (high - low), 0..1.
      ~1.0  -> trading at/near session highs   (confirming strength, 'HH')
      ~0.0  -> trading at/near session lows     (weakness, 'LL')
    Divergence = the indices disagree (one near highs while another lags).
    Honest labels only; if data is missing we say so rather than guess.
    """
    try:
        from korvus_quotes import get_quotes
    except Exception as e:
        return jsonify({"error": str(e), "legs": [], "verdict": None})

    is_owner = (current_user.is_authenticated
                and current_user.username in ADMIN_USERNAMES)
    is_pro = (current_user.is_authenticated
              and (current_user.tier == "pro" or is_owner)
              and not _free_preview())
    # Pro / owner on the live CME feed reads the REAL contracts (MNQ/MES/MYM),
    # which trade nearly 24h, so divergence is valid overnight too. Free / proxy
    # mode keeps the ETF proxies (QQQ/SPY/DIA), which only trade US regular hours.
    use_native = False
    try:
        from korvus_quotes import native_futures
        use_native = bool(native_futures()) and is_pro
    except Exception:
        use_native = False
    legs_map = ([("NQ", "MNQ"), ("ES", "MES"), ("YM", "MYM")]
                if use_native else _SMT_LEGS)
    proxies = [p for _, p in legs_map]
    data = get_quotes(proxies, force_delayed=not is_pro)
    meta = data.pop("_meta", {}) or {}
    market_open = bool(meta.get("market_open"))
    provider    = meta.get("provider", "")
    delayed     = provider == "finnhub"

    legs = []
    for sym, proxy in legs_map:
        q = data.get(proxy) or {}
        price = q.get("price") or 0
        hi = q.get("high") or 0
        lo = q.get("low") or 0
        chg = q.get("chg_pct") or 0
        rng = hi - lo
        if price and rng > 0:
            pos = max(0.0, min(1.0, (price - lo) / rng))   # 0..1 in today's range
            # honest swing tag from range position
            if pos >= 0.80:   tag = "HH"   # holding session highs
            elif pos >= 0.55: tag = "MID+"
            elif pos >= 0.45: tag = "MID"
            elif pos >= 0.20: tag = "MID-"
            else:             tag = "LL"    # near session lows
            has_data = True
        else:
            pos, tag, has_data = None, "-", False
        legs.append({"sym": sym, "proxy": proxy, "chg": round(chg, 2),
                     "pos": (round(pos, 2) if pos is not None else None),
                     "swing": tag, "has_data": has_data})

    # ---- freshness: are we reading live RTH prices, a delayed feed, or a frozen
    # last-session close? The verdict is computed the same way, but we label its
    # provenance honestly instead of presenting a stale read as if it were live.
    if use_native:
        # CME futures trade ~24h, so the live feed itself is the source of truth,
        # not equity regular hours. Pro/owner reads it live; the free tier never
        # reaches this branch (it is forced onto the delayed proxy feed above).
        freshness = "live"
        fresh_note = ""
    elif not market_open:
        freshness = "last_close"
        fresh_note = (" Markets are closed, so this reflects the last regular-session "
                      "close: the QQQ / SPY / DIA proxies do not trade overnight. Live "
                      "divergence resumes at the 9:30 AM ET open.")
    elif delayed:
        freshness = "delayed"
        fresh_note = (" Reading a 15-minute-delayed feed, so the position trails live "
                      "price by a few minutes.")
    else:
        freshness = "live"
        fresh_note = ""

    # ---- TRUE SMT (native feed): swing-sweep engine on the licensed CME tape.
    # ICT SMT divergence lives at swing POINTS, not in the daily % sign: bearish
    # when one index takes out the recent swing high while a correlated index
    # fails to take its own; bullish when one sweeps the swing low while the
    # others hold theirs. Deterministic read of the last hour of tape:
    #   reference window = 60..20 minutes ago  -> its high/low ARE the swings
    #   recent window    = last 20 minutes     -> did price take them out?
    # A 1-basis-point epsilon guards against float ties. If the tape is too
    # thin on either side of the split (fresh restart), we fall back to the
    # range/direction read below rather than guess.
    smt = None
    if use_native:
        _now_utc = dt.datetime.now(dt.timezone.utc)
        _now = _now_utc.timestamp()
        rows, anchor = [], None

        # -- anchor 1: SESSION RANGE off the 1-minute tape (preferred). The
        #    reference swings are the prior session's high/low of closes; the
        #    sweep test is everything the current session has done so far.
        try:
            from korvus_quotes import native_minute_series
            _sw = _smt_session_windows(_now_utc)
        except Exception:
            _sw = None
        if _sw:
            cur_name, cur_s, pri_name, pri_s, pri_e = _sw
            try:
                mtapes = native_minute_series([p for _, p in legs_map],
                                              since_ts=pri_s - 120)
            except Exception:
                mtapes = {}
            _need = max(30, int(((pri_e - pri_s) / 60) * 0.5))
            for _sym, _root in legs_map:
                pts = mtapes.get(_root) or []
                ref = [p for t, p in pts if pri_s <= t < pri_e]
                rec = [p for t, p in pts if t >= cur_s]
                if len(ref) >= _need and len(rec) >= 3:
                    r_hi, r_lo = max(ref), min(ref)
                    eps = r_hi * 0.0001
                    rows.append({"sym": _sym,
                                 "hh": max(rec) > r_hi + eps,
                                 "ll": min(rec) < r_lo - eps,
                                 "swing_hi": r_hi, "swing_lo": r_lo})
            if len(rows) >= 2:
                anchor = {"name": pri_name,
                          "hi_word": f"the {pri_name} high",
                          "lo_word": f"the {pri_name} low",
                          "range_word": f"the {pri_name} session range",
                          "scope": f"the current {cur_name} session"}

        # -- anchor 2: ROLLING HOUR off the fine tape (fallback for thin
        #    session coverage: fresh restart, maintenance hour, weekend).
        #    Reference = 60..20 minutes ago, sweep test = last 20 minutes.
        if anchor is None:
            rows = []
            try:
                from korvus_quotes import native_series
                tapes = native_series([p for _, p in legs_map], seconds=3600)
            except Exception:
                tapes = {}
            _split = _now - 20 * 60
            for _sym, _root in legs_map:
                pts = tapes.get(_root) or []
                ref = [p for t, p in pts if t < _split]
                rec = [p for t, p in pts if t >= _split]
                if len(ref) >= 8 and len(rec) >= 4:
                    r_hi, r_lo = max(ref), min(ref)
                    eps = r_hi * 0.0001
                    rows.append({"sym": _sym,
                                 "hh": max(rec) > r_hi + eps,
                                 "ll": min(rec) < r_lo - eps,
                                 "swing_hi": r_hi, "swing_lo": r_lo})
            if len(rows) >= 2:
                anchor = {"name": "prior hour",
                          "hi_word": "the prior-hour swing high",
                          "lo_word": "the prior-hour swing low",
                          "range_word": "the prior-hour range",
                          "scope": "the last 20 minutes"}

        # -- shared decision table: deterministic, verifiable against the chart
        if anchor and len(rows) >= 2:
            def _px(v):
                return f"{v:,.2f}"
            took_hi = [r for r in rows if r["hh"]]
            held_hi = [r for r in rows if not r["hh"]]
            took_lo = [r for r in rows if r["ll"]]
            held_lo = [r for r in rows if not r["ll"]]
            if took_hi and held_hi and took_lo and held_lo:
                smt = {"state": "warn", "title": "Mixed SMT: sweeps on both sides",
                       "note": (f"Within {anchor['scope']} the complexes have taken "
                                f"swings on BOTH sides of {anchor['range_word']} "
                                "without agreement. Two-way liquidity hunting, chop "
                                "conditions. A reading, not a trade signal.")}
            elif took_hi and held_hi:
                a_s = " / ".join(r["sym"] for r in took_hi)
                b_s = " / ".join(r["sym"] for r in held_hi)
                smt = {"state": "warn",
                       "title": f"Bearish SMT: {a_s} took {anchor['hi_word']}, {b_s} did not confirm",
                       "note": (f"{a_s} traded above its {anchor['hi_word']} "
                                f"({_px(took_hi[0]['swing_hi'])}) during {anchor['scope']} "
                                f"while {b_s} held below its own "
                                f"({_px(held_hi[0]['swing_hi'])}). Buy-side liquidity was "
                                "swept without agreement across the complexes, the classic "
                                "bearish smart-money divergence. A reading, not a trade "
                                "signal.")}
            elif took_lo and held_lo:
                a_s = " / ".join(r["sym"] for r in took_lo)
                b_s = " / ".join(r["sym"] for r in held_lo)
                smt = {"state": "warn",
                       "title": f"Bullish SMT: {a_s} swept {anchor['lo_word']}, {b_s} held",
                       "note": (f"{a_s} traded below its {anchor['lo_word']} "
                                f"({_px(took_lo[0]['swing_lo'])}) during {anchor['scope']} "
                                f"while {b_s} held above its own "
                                f"({_px(held_lo[0]['swing_lo'])}). Sell-side liquidity was "
                                "swept without agreement, the classic bullish smart-money "
                                "divergence. A reading, not a trade signal.")}
            elif len(took_hi) == len(rows):
                smt = {"state": "ok",
                       "title": f"Confirming: {anchor['hi_word']} taken together",
                       "note": (f"Each complex has taken out {anchor['hi_word']} in "
                                "agreement. Aligned expansion, no divergence.")}
            elif len(took_lo) == len(rows):
                smt = {"state": "ok",
                       "title": f"Confirming: {anchor['lo_word']} taken together",
                       "note": (f"Each complex has taken out {anchor['lo_word']} in "
                                "agreement. Aligned weakness, no divergence.")}
            else:
                lv = ", ".join(f"{r['sym']} {_px(r['swing_hi'])} / {_px(r['swing_lo'])}"
                               for r in rows)
                smt = {"state": "ok",
                       "title": f"In range: {anchor['range_word']} holding",
                       "note": (f"No complex has taken out {anchor['hi_word']} or "
                                f"{anchor['lo_word']} during {anchor['scope']}, so there "
                                f"is no SMT divergence to flag. Watching: {lv}.")}
            if smt is not None:
                smt["anchor"] = anchor["name"]

    # ---- verdict, computed honestly from the leg positions + direction ----
    valid = [l for l in legs if l["has_data"]]
    if len(valid) < 2:
        if use_native:
            _note = ("Index-range data is not available right now. The live CME futures "
                     "feed is momentarily quiet; divergence resumes as soon as MNQ, MES "
                     "and MYM print again.")
        else:
            _note = ("Index-range data is not available right now. The QQQ / SPY / DIA "
                     "proxies only trade during regular US hours (9:30 AM to 4:00 PM ET); "
                     "divergence resumes when they reopen.")
        verdict = {"state": "ok", "title": "Awaiting data", "note": _note}
    elif smt is not None:
        # The swing engine read the tape successfully: its verdict IS the SMT
        # read. The range/direction logic below stays as the fallback for the
        # proxy feed and for a too-thin tape right after a restart.
        verdict = smt
    else:
        positions = [l["pos"] for l in valid]
        spread = max(positions) - min(positions)   # how far apart the indices sit in their ranges
        avg = sum(positions) / len(positions)
        leader  = max(valid, key=lambda l: l["pos"])
        laggard = min(valid, key=lambda l: l["pos"])
        # directional divergence: do the complexes disagree on the day's DIRECTION?
        # (one green while another is red). This is the cleanest, highest-confidence
        # non-confirmation and is caught even when range positions look similar.
        ups   = [l for l in valid if l["chg"] >  0.03]
        downs = [l for l in valid if l["chg"] < -0.03]
        directional = bool(ups) and bool(downs)

        if directional:
            up_s = " / ".join(l["sym"] for l in ups)
            dn_s = " / ".join(l["sym"] for l in downs)
            verdict = {"state": "warn",
                "title": f"Divergence: {up_s} up, {dn_s} down",
                "note": (f"The index complexes disagree on direction, {up_s} green while "
                         f"{dn_s} red. A clear non-confirmation: one is not following the "
                         f"others. Favor caution until they realign.")}
        elif spread >= 0.45:
            # genuine non-confirmation: one index strong, another clearly lagging
            verdict = {"state": "warn",
                "title": f"Divergence: {leader['sym']} leading, {laggard['sym']} lagging",
                "note": (f"{leader['sym']} is holding near its session highs while "
                         f"{laggard['sym']} lags in its range, so the indices are NOT confirming "
                         f"each other. Classic non-confirmation; favor caution until they realign.")}
        elif avg >= 0.70:
            verdict = {"state": "ok", "title": "Confirming: aligned strength",
                       "note": "All three indices are holding near session highs and confirming "
                               "each other. No divergence, trend in agreement."}
        elif avg <= 0.30:
            verdict = {"state": "ok", "title": "Confirming: aligned weakness",
                       "note": "All three indices are near session lows together and confirming "
                               "each other to the downside. No divergence."}
        else:
            verdict = {"state": "ok", "title": "In line: no divergence",
                       "note": "The indices are moving together in mid-range. No meaningful "
                               "non-confirmation to flag right now."}

        # Frozen overnight data: keep the read accurate but frame it as the prior
        # session and drop the live alarm state so a stale divergence cannot look live.
        if freshness == "last_close":
            verdict["title"] = "Last session: " + verdict["title"]
            verdict["state"] = "ok"

    verdict["note"] = (verdict.get("note", "") + fresh_note).strip()
    verdict["freshness"]   = freshness
    verdict["delayed"]     = delayed
    verdict["market_open"] = market_open

    return jsonify({"legs": legs, "verdict": verdict,
                    "freshness": freshness, "delayed": delayed,
                    "market_open": market_open, "native": use_native})


@app.route("/api/watchlist", methods=["GET", "POST"])
@login_required
def api_watchlist():
    """
    Per-user personal watchlist. TIER ENFORCEMENT:
      - saving a personal watchlist (POST) is PRO-only
      - free users always get the default board (custom=False)
    Stored per user as watchlist_<userid>.json so members don't share lists.
    """
    user_path = os.path.join(HERE, f"watchlist_{current_user.id}.json")
    is_pro = current_user.tier == "pro"

    if request.method == "POST":
        if not is_pro:
            return jsonify({"ok": False, "error": "Personal watchlists are a Pro feature.",
                            "upgrade": True}), 403
        try:
            payload = request.get_json(force=True)
            with open(user_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            return jsonify({"ok": True, "saved": True})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 400

    # GET - free users always get the default board
    if is_pro and os.path.exists(user_path):
        try:
            with open(user_path, encoding="utf-8") as f:
                wl = json.load(f)
            if wl and wl.get("groups"):
                return jsonify({"custom": True, "watchlist": wl})
        except Exception:
            pass
    return jsonify({"custom": False, "watchlist": None})


# ----------------------------------------------------------------------------
# Catch-all: unknown paths go to the front page instead of a bare 404.
# (Real API 404s above still return their own JSON; this only catches
#  unmatched page-style routes.)
# ----------------------------------------------------------------------------
@app.errorhandler(404)
def not_found(e):
    # API calls should still get JSON 404s; everything else → home
    if request.path.startswith("/api/"):
        return jsonify({"error": "not found"}), 404
    return redirect("/")


# ----------------------------------------------------------------------------
# Background warmer
# ----------------------------------------------------------------------------
# Keeps the full quote universe (futures + every Funds Watch / SMT / macro
# equity) and the economic calendar hot, so opening the terminal shows populated
# panels immediately instead of waiting on a cold fetch, and they refresh on a
# steady cadence. One daemon thread per worker process; starts on the first
# request (so it also works under Gunicorn's post-fork model) and on direct run.
import threading as _threading
import time as _time

_warmer_started = False
_warmer_lock = _threading.Lock()

def _warm_loop():
    last_cal = 0.0
    last_lab = 0.0
    while True:
        try:
            from korvus_quotes import warm_quotes
            warm_quotes()               # also idempotently starts the CME feed
        except Exception as e:
            print(f"  [warm] quotes: {e}")
        now = _time.time()
        if now - last_cal > 180:        # economic calendar every 3 minutes
            try:
                from korvus_calendar import get_calendar
                get_calendar()
                last_cal = now
            except Exception as e:
                print(f"  [warm] calendar: {e}")
        if now - last_lab >= 55:        # the futures lab, once a minute, paper only
            last_lab = now
            try:
                import korvus_lab
                korvus_lab.tick()
            except Exception as e:
                print(f"  [warm] lab: {e}")
            try:                    # what MNQ and MES did after each scored story; reads only, own database
                import korvus_archive
                korvus_archive.tick()
            except Exception as e:
                print(f"  [warm] archive: {e}")
            try:                    # the weekly email: sends nothing unless the owner turned the automatic send on
                import korvus_weekly
                korvus_weekly.tick()
            except Exception as e:
                print(f"  [warm] weekly: {e}")
        _time.sleep(30)                 # quote-universe refresh cadence

def _start_warmer():
    global _warmer_started
    with _warmer_lock:
        if _warmer_started:
            return
        _warmer_started = True
    _threading.Thread(target=_warm_loop, name="korvus-warmer", daemon=True).start()
    print("  [warm] background warmer started")

@app.before_request
def _ensure_warmer():
    if not _warmer_started:             # starts once per worker, on first request
        _start_warmer()


if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("  KORVUS server - open this in your browser:")
    print("      http://localhost:8000")
    print("=" * 60 + "\n")
    if not os.path.exists(DB_PATH):
        print("  ⚠  korvus.db not found yet. Run `python korvus_engine.py` first,")
        print("     then refresh the page. The dashboard will show live data once")
        print("     the engine has scored some items.\n")
    _start_warmer()
    app.run(host="127.0.0.1", port=8000, debug=False)
