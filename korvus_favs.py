#!/usr/bin/env python3
"""
==============================================================================
 KORVUS COMPASS FAVS  (starred stocks + downside email alerts, Operator feature)
==============================================================================
 WHAT IT IS
   A member stars a stock on the Compass. From then on the Compass crawler
   watches it for downsides and emails the member when one shows up:

     drop        price falls a set % below their reference price (the price
                 when they starred it, or the price they say they bought at)
     trail       price falls a set % below the highest price since starring
                 (catches a winner giving back its gains)
     trend_down  the long-term trend turns into a downtrend
     trend_warn  early warning: the trend leaves an uptrend (pullback, losing
                 steam) before it is a downtrend
     read        the Compass read turns bearish

   Every alert fires once when the line is crossed, then re-arms only after
   the stock recovers, and each kind has a cooldown (COMPASS_FAV_COOLDOWN_H,
   72 hours by default), so one bad week does not flood an inbox. Alerts that
   land in the same check go out as one email.

   The emails are research, not advice: they say what changed and never say
   to buy or sell.

 STORAGE
   Table compass_favs in korvus.db (the accounts database), one row per
   member per stock. The web server writes it (star, settings); the Compass
   crawler reads it and records alert state.

 RUNS
   korvus_compass.run_forever() calls job_fav_alerts() every few minutes.
   Prices are daily closes unless COMPASS_LIVE=1, then live quotes during the
   session. EMAIL_PROVIDER=off logs the email to the console instead.

 CLI
   python korvus_favs.py --check        run one alert check now
==============================================================================
"""
import os
import json
import sqlite3
import datetime as dt
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "korvus.db")


def _envf(key: str, default: float) -> float:
    try:
        return float((os.getenv(key) or "").split(" #")[0].strip() or default)
    except ValueError:
        return default


MAX_FAVS = int(_envf("COMPASS_FAV_MAX", 25))
COOLDOWN_H = max(1.0, _envf("COMPASS_FAV_COOLDOWN_H", 72))
REARM = 0.03                    # a crossed drop line re-arms once price is 3% back above it

DEFAULTS = {"drop_pct": 10.0, "trail_pct": 15.0, "trend_alert": 1, "warn_alert": 1,
            "read_alert": 1, "email_on": 1}
DROP_CHOICES = (0, 5, 7.5, 10, 15, 20, 25, 30, 40, 50)      # 0 = off

KIND_LABEL = {"drop": "Drop from your price", "trail": "Drop from the high",
              "trend_down": "Trend turned down", "trend_warn": "Left its uptrend",
              "read": "Read turned bearish"}

FOOTNOTE = ("Korvus Compass alerts are research, not investment advice. They describe what changed "
            "in public data and are not recommendations to buy or sell. Do your own research.")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: Optional[dt.datetime] = None) -> str:
    return (d or utcnow()).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(s: str) -> Optional[dt.datetime]:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def norm_symbol(s: str) -> str:
    return "".join(ch for ch in (s or "").upper().strip() if ch.isalnum() or ch in ".-")[:12]


# ----------------------------------------------------------------------------
# DATABASE
# ----------------------------------------------------------------------------
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS compass_favs (
            user_id     INTEGER NOT NULL,
            symbol      TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            ref_price   REAL,
            ref_source  TEXT DEFAULT 'starred',
            invested    REAL,
            peak_price  REAL,
            drop_pct    REAL DEFAULT 10,
            trail_pct   REAL DEFAULT 15,
            trend_alert INTEGER DEFAULT 1,
            warn_alert  INTEGER DEFAULT 1,
            read_alert  INTEGER DEFAULT 1,
            email_on    INTEGER DEFAULT 1,
            state       TEXT,
            last_alerts TEXT,
            PRIMARY KEY (user_id, symbol)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_compass_favs_sym ON compass_favs(symbol)")
    conn.commit()
    conn.close()


def _row(r) -> dict:
    d = dict(r)
    for k in ("state", "last_alerts"):
        try:
            d[k] = json.loads(d[k]) if d.get(k) else {}
        except ValueError:
            d[k] = {}
    return d


def list_favs(user_id) -> list:
    init_db()
    conn = db()
    rows = conn.execute("SELECT * FROM compass_favs WHERE user_id=? ORDER BY created_utc", (user_id,)).fetchall()
    conn.close()
    return [_row(r) for r in rows]


def get_fav(user_id, symbol) -> Optional[dict]:
    init_db()
    conn = db()
    r = conn.execute("SELECT * FROM compass_favs WHERE user_id=? AND symbol=?",
                     (user_id, norm_symbol(symbol))).fetchone()
    conn.close()
    return _row(r) if r else None


def add_fav(user_id, symbol, price=None, stock: Optional[dict] = None) -> tuple:
    """Star a stock. Returns (ok, message, fav). Starring twice is a no-op.
    `stock` (the Compass row) seeds the trend and read the alerts compare to."""
    symbol = norm_symbol(symbol)
    if not symbol:
        return False, "Pick a stock.", None
    have = get_fav(user_id, symbol)
    if have:
        return True, "Already in your Favs.", have
    conn = db()
    n = conn.execute("SELECT COUNT(*) c FROM compass_favs WHERE user_id=?", (user_id,)).fetchone()["c"]
    if n >= MAX_FAVS:
        conn.close()
        return False, f"You can watch up to {MAX_FAVS} stocks. Remove one to add another.", None
    p = float(price) if price else None
    state = {}
    if stock:
        state = {"seen": 1, "tone": stock.get("trend_tone"), "trend": stock.get("trend"),
                 "read": stock.get("read")}
    if p:
        state["starred_price"] = p
    conn.execute("""INSERT INTO compass_favs(user_id, symbol, created_utc, ref_price, ref_source, peak_price,
                    drop_pct, trail_pct, trend_alert, warn_alert, read_alert, email_on, state, last_alerts)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (user_id, symbol, iso(), p, "starred", p, DEFAULTS["drop_pct"], DEFAULTS["trail_pct"],
                  DEFAULTS["trend_alert"], DEFAULTS["warn_alert"], DEFAULTS["read_alert"],
                  DEFAULTS["email_on"], json.dumps(state), "{}"))
    conn.commit()
    conn.close()
    return True, "Added to your Favs.", get_fav(user_id, symbol)


def remove_fav(user_id, symbol) -> bool:
    init_db()
    conn = db()
    cur = conn.execute("DELETE FROM compass_favs WHERE user_id=? AND symbol=?", (user_id, norm_symbol(symbol)))
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def delete_user_favs(user_id):
    """Account deletion: drop every fav the member had."""
    init_db()
    conn = db()
    conn.execute("DELETE FROM compass_favs WHERE user_id=?", (user_id,))
    conn.commit()
    conn.close()


def _pct_or_none(v, lo=0.0, hi=90.0):
    if v in (None, "", "off"):
        return 0.0
    v = float(v)
    if v < lo or v > hi:
        raise ValueError
    return round(v, 2)


def update_settings(user_id, symbol, data: dict) -> tuple:
    """Change one fav's alert settings. Returns (ok, message, fav)."""
    fav = get_fav(user_id, symbol)
    if not fav:
        return False, "That stock is not in your Favs.", None
    sets, vals = [], []
    try:
        for k in ("drop_pct", "trail_pct"):
            if k in data:
                sets.append(f"{k}=?")
                vals.append(_pct_or_none(data[k]))
        for k in ("trend_alert", "warn_alert", "read_alert", "email_on"):
            if k in data:
                sets.append(f"{k}=?")
                vals.append(1 if data[k] in (True, 1, "1", "true", "on") else 0)
        if "ref_price" in data:
            rp = data["ref_price"]
            if rp in (None, ""):                       # blank: back to the price when starred
                st = fav.get("state") or {}
                rp_val = st.get("starred_price") or fav.get("ref_price")
                src = "starred"
            else:
                rp_val = float(rp)
                if not (0 < rp_val < 10_000_000):
                    raise ValueError
                src = "member"
            sets += ["ref_price=?", "ref_source=?"]
            vals += [rp_val, src]
        if "invested" in data:
            iv = data["invested"]
            iv = None if iv in (None, "") else float(iv)
            if iv is not None and not (0 < iv < 100_000_000):
                raise ValueError
            sets.append("invested=?")
            vals.append(iv)
    except (TypeError, ValueError):
        return False, "Check the numbers: percentages 0 to 90, prices and amounts above zero.", fav
    if not sets:
        return True, "Nothing to change.", fav
    if "ref_price" in data:                            # a new reference re-arms the drop line
        st = dict(fav.get("state") or {})
        st.pop("drop_fired", None)
        sets.append("state=?")
        vals.append(json.dumps(st))
    vals += [user_id, norm_symbol(symbol)]
    conn = db()
    conn.execute(f"UPDATE compass_favs SET {', '.join(sets)} WHERE user_id=? AND symbol=?", vals)
    conn.commit()
    conn.close()
    return True, "Saved.", get_fav(user_id, symbol)


# ----------------------------------------------------------------------------
# THE CHECK (pure: no database, no email, so it is easy to test)
# ----------------------------------------------------------------------------
def _cooled(last_alerts: dict, kind: str, now: dt.datetime) -> bool:
    t = parse_iso((last_alerts or {}).get(kind) or "")
    return t is None or (now - t).total_seconds() >= COOLDOWN_H * 3600


def evaluate(fav: dict, stock: dict, price: Optional[float], now: Optional[dt.datetime] = None) -> tuple:
    """Look at one fav against the stock's latest data.

    `stock` carries trend, trend_tone, read, score, tier (the Compass row).
    `price` is the price to judge by (live if fresh, else the last close).
    Returns (alerts, fields): alerts is a list of dicts {kind, title, detail},
    fields is what to write back to the fav row (state, peak, last_alerts,
    and ref_price when the fav had none yet)."""
    now = now or utcnow()
    st = dict(fav.get("state") or {})
    last = dict(fav.get("last_alerts") or {})
    fields, alerts = {}, []
    sym = fav["symbol"]
    tone, read, trend = stock.get("trend_tone"), stock.get("read"), stock.get("trend")
    ref, peak = fav.get("ref_price"), fav.get("peak_price")

    if price and price > 0:
        if not ref:                                    # starred before the first price landed
            ref = price
            fields["ref_price"] = price
            st["starred_price"] = price
        st.setdefault("starred_price", fav.get("ref_price") or price)
        if not peak or price > peak:
            peak = price
            fields["peak_price"] = price

    first = not st.get("seen")
    if first:                                          # first look: remember where things stand, stay quiet
        st.update(seen=1, tone=tone, read=read, trend=trend)
        fields["state"] = st
        return [], fields

    def fire(kind, title, detail):
        if _cooled(last, kind, now):
            alerts.append({"kind": kind, "title": title, "detail": detail})
            last[kind] = iso(now)

    # 1) drop below the reference price
    dp = float(fav.get("drop_pct") or 0)
    if price and ref and dp > 0:
        line = ref * (1 - dp / 100)
        if price <= line and not st.get("drop_fired"):
            st["drop_fired"] = 1
            chg = price / ref - 1
            fire("drop", f"{sym} is down {abs(chg) * 100:.1f}% from your price",
                 f"Now ${price:,.2f} vs your reference ${ref:,.2f}. Your alert line was a {dp:g}% drop (${line:,.2f}).")
        elif price >= line * (1 + REARM) and st.get("drop_fired"):
            st.pop("drop_fired", None)

    # 2) drop from the highest price since starring
    tp = float(fav.get("trail_pct") or 0)
    if price and peak and tp > 0:
        line = peak * (1 - tp / 100)
        if price <= line and not st.get("trail_fired"):
            st["trail_fired"] = 1
            fire("trail", f"{sym} has given back {abs(price / peak - 1) * 100:.1f}% from its high",
                 f"Now ${price:,.2f}. Highest since you starred it: ${peak:,.2f}. Your alert line was {tp:g}% off the high.")
        elif price >= line * (1 + REARM) and st.get("trail_fired"):
            st.pop("trail_fired", None)

    # 3) and 4) the long-term trend
    old_tone, old_trend = st.get("tone"), st.get("trend")
    if tone and old_tone and tone != old_tone:
        if tone == "bear" and fav.get("trend_alert"):
            fire("trend_down", f"{sym} long-term trend turned down: {old_trend} to {trend}",
                 "Price has fallen below its long-term averages, the Compass's definition of a downtrend.")
        elif old_tone == "bull" and tone == "neut" and fav.get("warn_alert"):
            fire("trend_warn", f"{sym} left its uptrend: {old_trend} to {trend}",
                 "Early warning. The uptrend has weakened but is not a downtrend yet.")
    if tone:
        st["tone"], st["trend"] = tone, trend

    # 5) the Compass read
    old_read = st.get("read")
    if read and old_read and read != old_read and read == "bear" and fav.get("read_alert"):
        fire("read", f"{sym} Compass read turned bearish",
             f"Score {stock.get('score')} ({stock.get('tier') or 'n/a'}), trend {trend or 'n/a'}.")
    if read:
        st["read"] = read

    fields["state"] = st
    if alerts:
        fields["last_alerts"] = last
    return alerts, fields


def save_fields(user_id, symbol, fields: dict, conn=None):
    if not fields:
        return
    own = conn is None
    conn = conn or db()
    sets, vals = [], []
    for k, v in fields.items():
        sets.append(f"{k}=?")
        vals.append(json.dumps(v) if k in ("state", "last_alerts") else v)
    vals += [user_id, symbol]
    conn.execute(f"UPDATE compass_favs SET {', '.join(sets)} WHERE user_id=? AND symbol=?", vals)
    if own:
        conn.commit()
        conn.close()


# ----------------------------------------------------------------------------
# EMAIL
# ----------------------------------------------------------------------------
def _admins() -> set:
    return {u.strip() for u in (os.getenv("ADMIN_USERNAMES") or "").split(",") if u.strip()}


def can_email(user: Optional[dict]) -> bool:
    """Verified email and still on Operator (or an owner account)."""
    if not user or not user.get("email") or not int(user.get("email_verified") or 0):
        return False
    return user.get("tier") == "pro" or user.get("username") in _admins()


def value_line(fav: dict, price: Optional[float]) -> str:
    inv, ref = fav.get("invested"), fav.get("ref_price")
    if not (inv and ref and price):
        return ""
    now = inv * price / ref
    return f"Your ${inv:,.2f} at ${ref:,.2f} would be about ${now:,.2f} now ({(price / ref - 1) * 100:+.1f}%)."


def build_email(username: str, items: list, site_url: str) -> tuple:
    """items = [(fav, price, [alerts])]. Returns (subject, text, html)."""
    syms = [f["symbol"] for f, _, _ in items]
    first = items[0][2][0]["title"]
    n = sum(len(a) for _, _, a in items)
    subject = f"Korvus Compass · {first}" if n == 1 else f"Korvus Compass · {n} downside alerts on {', '.join(syms)}"
    text = [f"Hi {username},", "", "Something changed on a stock you starred in Korvus Compass.", ""]
    html_lines = ["Something changed on a stock you starred in Korvus Compass."]
    for fav, price, alerts in items:
        for a in alerts:
            text += [a["title"], a["detail"]]
            html_lines.append(f"<b style=\"color:#f6f8ff\">{_esc(a['title'])}</b><br>{_esc(a['detail'])}")
        v = value_line(fav, price)
        if v:
            text.append(v)
            html_lines.append(_esc(v))
        text.append("")
    link = f"{site_url}/compass#{syms[0]}"
    text += [f"Open it in Compass: {link}",
             "Change or turn off these alerts from the star on the stock's page in Compass.", "", FOOTNOTE,
             "", "- Korvus · BlackCrownVxJ.LLC"]
    html = None
    try:
        import korvus_auth as auth
        html = auth._email_html(
            preheader=first, heading="A stock you starred changed", intro_lines=html_lines,
            button_label=f"Open {syms[0]} in Compass", button_url=link,
            after_note="Change or turn off these alerts from the star on the stock's page in Compass. " + FOOTNOTE)
    except Exception:
        pass
    return subject, "\n".join(text), html


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def send_email(user: dict, subject: str, text: str, html: Optional[str]) -> bool:
    import korvus_auth as auth
    if auth.EMAIL_PROVIDER == "ses":
        return auth._send_ses(user["email"], subject, text, html)
    print(f"  [favs:stub] EMAIL_PROVIDER off - would email {user['email']}: {subject}")
    return True


# ----------------------------------------------------------------------------
# THE JOB (the Compass crawler calls this)
# ----------------------------------------------------------------------------
def check_all(load_stock, price_of, get_user, send=send_email, site_url: str = "", now=None) -> dict:
    """Run every fav once. load_stock(sym)->dict|None, price_of(stock)->float|None,
    get_user(user_id)->dict|None. Returns counts."""
    init_db()
    now = now or utcnow()
    conn = db()
    rows = [_row(r) for r in conn.execute("SELECT * FROM compass_favs ORDER BY user_id, symbol").fetchall()]
    conn.close()
    stocks, by_user = {}, {}
    out = {"favs": len(rows), "alerts": 0, "emails": 0, "skipped": 0}
    for fav in rows:
        sym = fav["symbol"]
        if sym not in stocks:
            stocks[sym] = load_stock(sym)
        s = stocks[sym]
        if not s:
            continue
        price = price_of(s)
        alerts, fields = evaluate(fav, s, price, now)
        if alerts and not fav.get("email_on"):        # muted: state moves on, nothing is sent
            fields.pop("last_alerts", None)
            alerts = []
        save_fields(fav["user_id"], sym, fields)
        if alerts:
            by_user.setdefault(fav["user_id"], []).append((dict(fav, **{k: v for k, v in fields.items()
                                                                         if k in ("ref_price", "peak_price")}),
                                                           price, alerts))
            out["alerts"] += len(alerts)
    for uid, items in by_user.items():
        user = get_user(uid)
        if not can_email(user):
            out["skipped"] += 1
            continue
        subject, text, html = build_email(user.get("username") or "there", items, site_url)
        try:
            if send(user, subject, text, html):
                out["emails"] += 1
                try:
                    import korvus_auth as auth
                    auth.log_member_event(user.get("username") or "", "compass_alert",
                                          ", ".join(f["symbol"] for f, _, _ in items))
                except Exception:
                    pass
        except Exception as e:
            print(f"  [favs] email to user {uid} failed: {e}")
    return out


def send_test(user: dict, fav: dict, price: Optional[float], site_url: str) -> bool:
    """The 'send me a test' button: one sample alert to the member's own address."""
    if not can_email(user):
        return False
    sample = [{"kind": "test", "title": f"Test alert for {fav['symbol']}",
               "detail": "This is what a Korvus Compass downside alert looks like. Nothing has changed on the stock."}]
    subject, text, html = build_email(user.get("username") or "there", [(fav, price, sample)], site_url)
    return send_email(user, subject, text, html)


def public(fav: dict, price: Optional[float] = None) -> dict:
    """What the page sees for one fav."""
    ref, peak = fav.get("ref_price"), fav.get("peak_price")
    dp, tp = float(fav.get("drop_pct") or 0), float(fav.get("trail_pct") or 0)
    return {
        "s": fav["symbol"], "since": fav.get("created_utc"),
        "ref": ref, "ref_src": fav.get("ref_source") or "starred", "inv": fav.get("invested"),
        "peak": peak, "drop": dp, "trail": tp,
        "drop_at": (round(ref * (1 - dp / 100), 2) if ref and dp else None),
        "trail_at": (round(peak * (1 - tp / 100), 2) if peak and tp else None),
        "trend": int(fav.get("trend_alert") or 0), "warn": int(fav.get("warn_alert") or 0),
        "read": int(fav.get("read_alert") or 0), "email": int(fav.get("email_on") or 0),
        "chg": (round(price / ref - 1, 4) if price and ref else None),
        "value": (round(fav["invested"] * price / ref, 2) if fav.get("invested") and price and ref else None),
        "last": fav.get("last_alerts") or {},
    }


if __name__ == "__main__":
    import sys
    if "--check" in sys.argv:
        import korvus_compass as compass
        print(compass.job_fav_alerts(verbose=True))
    else:
        init_db()
        print("compass_favs table ready")
