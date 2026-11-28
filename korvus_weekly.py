#!/usr/bin/env python3
"""
==============================================================================
 KORVUS WEEKLY  ·  the week on MNQ and MES, by email
                                                          (BlackCrownVxJ LLC)
==============================================================================
 One email a week to the members the owner has put on the list: where the two
 markets finished, the stories that moved them, how the reads held up, what
 the champion record did, and one lesson. Every line is built from data that
 is already on file (the reaction archive, the lab's public record, the lab's
 bars). No model call, no network beyond the send itself.

 WHO GETS IT
   The owner decides, member by member, in the admin console. A member is
   sent the email only when ALL of these hold:
     - the owner switched them ON            (users.weekly_email = 1)
     - their email is verified               (users.email_verified = 1)
     - they have not unsubscribed themselves (users.weekly_unsub IS NULL)
   Everyone starts OFF. A member who unsubscribes is locked off: the owner's
   switch cannot put them back, only the member can.

 WHEN IT GOES
   Never on its own unless the owner turns the automatic send on in the admin
   console (it starts off). With it on, the issue goes once, on Sunday at
   4 PM ET by default (WEEKLY_EMAIL_DOW, WEEKLY_EMAIL_HOUR_ET). The owner can
   also send the week's issue by hand. Either way a member gets one issue per
   week at most; the send log makes a second run a no-op.

 THE RULES IT FOLLOWS
   - every email carries a working unsubscribe link, and the one-click
     List-Unsubscribe headers mail providers read
   - a real send to the list is refused until WEEKLY_EMAIL_ADDRESS (the
     company's mailing address, printed in the footer) is set in .env
   - the record is labelled simulated, and nothing in it is advice

 .env
   WEEKLY_EMAIL_ADDRESS   the company's postal mailing address (required to send)
   WEEKLY_EMAIL_DOW       0 Monday .. 6 Sunday, default 6
   WEEKLY_EMAIL_HOUR_ET   default 16
   EMAIL_PROVIDER         off | ses   (shared with the account emails)

 CLI
   python korvus_weekly.py            print this week's issue as text
==============================================================================
"""
import os
import html as _html
import time
import secrets
import sqlite3
import threading
import datetime as dt
from zoneinfo import ZoneInfo

import korvus_auth as auth

HERE = os.path.dirname(os.path.abspath(__file__))
ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
MARKETS = (("MNQ", "Nasdaq-100"), ("MES", "S&P 500"))
_lock = threading.Lock()


def _env(key, default=""):
    return (os.getenv(key, default) or default).split(" #")[0].strip()


def _int(key, default):
    try:
        return int(_env(key, str(default)))
    except ValueError:
        return default


def postal_address():
    return _env("WEEKLY_EMAIL_ADDRESS")


# ----------------------------------------------------------------------------
# storage: three columns on users, a send log, one settings row
# ----------------------------------------------------------------------------
def ensure_schema():
    conn = auth.get_db()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
        for col, ddl in (("weekly_email", "INTEGER DEFAULT 0"),   # the owner's switch
                         ("weekly_unsub", "TEXT"),                 # when the member unsubscribed; locks the switch off
                         ("weekly_token", "TEXT")):                # the member's private unsubscribe key
            if col not in cols:
                conn.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS weekly_sends (
                week TEXT, username TEXT, ts TEXT, ok INTEGER, PRIMARY KEY (week, username));
            CREATE TABLE IF NOT EXISTS weekly_meta (k TEXT PRIMARY KEY, v TEXT);
        """)
        conn.commit()
    finally:
        conn.close()


def meta_get(k, default=""):
    conn = auth.get_db()
    try:
        r = conn.execute("SELECT v FROM weekly_meta WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default
    except sqlite3.OperationalError:
        return default
    finally:
        conn.close()


def meta_set(k, v):
    ensure_schema()
    conn = auth.get_db()
    try:
        conn.execute("INSERT INTO weekly_meta (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
        conn.commit()
    finally:
        conn.close()


def auto_on():
    return meta_get("auto", "0") == "1"


def members():
    """Every current account with where it stands on the list, newest first."""
    ensure_schema()
    conn = auth.get_db()
    try:
        rows = conn.execute(
            """SELECT username, email, tier, email_verified, created_at, COALESCE(weekly_email,0) weekly_email, weekly_unsub
               FROM users ORDER BY created_at DESC LIMIT 5000""").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["email_verified"] = bool(d["email_verified"])
        d["weekly_email"] = bool(d["weekly_email"])
        d["state"] = ("unsubscribed" if d["weekly_unsub"] else "unverified" if not d["email_verified"]
                      else "on" if d["weekly_email"] else "off")
        out.append(d)
    return out


def set_listed(username, on, actor="owner"):
    """The owner's switch for one member. Returns (ok, message)."""
    ensure_schema()
    conn = auth.get_db()
    try:
        r = conn.execute("SELECT username, weekly_unsub, email_verified FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            return False, f"no user '{username}'"
        if on and r["weekly_unsub"]:
            return False, f"{username} unsubscribed and can only be put back by resubscribing themselves"
        if on and not r["email_verified"]:
            return False, f"{username} has not verified their email"
        conn.execute("UPDATE users SET weekly_email=? WHERE username=?", (1 if on else 0, username))
        conn.commit()
    finally:
        conn.close()
    auth.log_member_event(username, "weekly", f"{'added to' if on else 'removed from'} the weekly email list by {actor}")
    return True, "ok"


def set_listed_bulk(on, scope="verified", actor="owner"):
    """Switch many at once. scope: verified (every verified member) or pro.
    Turning on never touches a member who unsubscribed or is unverified."""
    ensure_schema()
    conn = auth.get_db()
    try:
        where = "email_verified=1 AND weekly_unsub IS NULL" if on else "1=1"
        if scope == "pro":
            where += " AND tier='pro'"
        n = conn.execute(f"UPDATE users SET weekly_email=? WHERE {where} AND COALESCE(weekly_email,0)<>?",
                         (1 if on else 0, 1 if on else 0)).rowcount
        conn.commit()
    finally:
        conn.close()
    print(f"  [weekly] {actor} switched {n} member(s) {'on' if on else 'off'} (scope: {scope})")
    return n


def recipients():
    ensure_schema()
    conn = auth.get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT id, username, email, weekly_token FROM users
               WHERE COALESCE(weekly_email,0)=1 AND email_verified=1 AND weekly_unsub IS NULL
                     AND email IS NOT NULL AND email<>'' ORDER BY id""")]
        for r in rows:
            if not r["weekly_token"]:
                r["weekly_token"] = secrets.token_urlsafe(24)
                conn.execute("UPDATE users SET weekly_token=? WHERE id=?", (r["weekly_token"], r["id"]))
        conn.commit()
        return rows
    finally:
        conn.close()


def _token_for(username):
    ensure_schema()
    conn = auth.get_db()
    try:
        r = conn.execute("SELECT id, weekly_token FROM users WHERE username=?", (username,)).fetchone()
        if not r:
            return ""
        if r["weekly_token"]:
            return r["weekly_token"]
        tok = secrets.token_urlsafe(24)
        conn.execute("UPDATE users SET weekly_token=? WHERE id=?", (tok, r["id"]))
        conn.commit()
        return tok
    finally:
        conn.close()


def unsubscribe(token, resubscribe=False):
    """A member's own choice, by the private key in their email. Returns the
    username it applied to, or None for a key that matches nobody."""
    token = (token or "").strip()
    if len(token) < 16:
        return None
    ensure_schema()
    conn = auth.get_db()
    try:
        r = conn.execute("SELECT username FROM users WHERE weekly_token=?", (token,)).fetchone()
        if not r:
            return None
        if resubscribe:
            conn.execute("UPDATE users SET weekly_unsub=NULL, weekly_email=1 WHERE weekly_token=?", (token,))
        else:
            conn.execute("UPDATE users SET weekly_email=0, weekly_unsub=? WHERE weekly_token=?",
                         (dt.datetime.now(UTC).isoformat(), token))
        conn.commit()
        name = r["username"]
    finally:
        conn.close()
    auth.log_member_event(name, "weekly", "resubscribed from the email link" if resubscribe else "unsubscribed from the email link")
    return name


# ----------------------------------------------------------------------------
# the week
# ----------------------------------------------------------------------------
def week_of(now_utc=None):
    """The last finished futures week: Sunday 6 PM ET to Friday 5 PM ET."""
    now_et = (now_utc or dt.datetime.now(UTC)).astimezone(ET)
    close = now_et.replace(hour=17, minute=0, second=0, microsecond=0)
    close -= dt.timedelta(days=(close.weekday() - 4) % 7)
    if close > now_et:
        close -= dt.timedelta(days=7)
    open_ = (close - dt.timedelta(days=5)).replace(hour=18)
    return {"key": close.strftime("%Y-%m-%d"), "start": open_.astimezone(UTC), "end": close.astimezone(UTC),
            "label": f"{_day(open_ + dt.timedelta(days=1))} to {_day(close)}"}


def _day(d):
    n = d.day
    suf = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{d.strftime('%b')} {n}{suf}"


def _pts(x):
    return f"{abs(x):,.2f} points"


def _px(x):
    return f"{x:,.2f}"


def _ro(path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def _finishes(wk):
    """Where each market opened and closed the week, from the lab's bars."""
    import korvus_archive as arc
    out = []
    if not os.path.exists(arc.LAB_DB):
        return out
    c = _ro(arc.LAB_DB)
    try:
        a, b = int(wk["start"].timestamp()), int(wk["end"].timestamp())
        for sym, name in MARKETS:
            first = c.execute("SELECT px FROM bars WHERE sym=? AND ts>=? AND ts<=? ORDER BY ts LIMIT 1", (sym, a, b)).fetchone()
            last = c.execute("SELECT px FROM bars WHERE sym=? AND ts>=? AND ts<=? ORDER BY ts DESC LIMIT 1", (sym, a, b)).fetchone()
            if first and last and first["px"]:
                chg = last["px"] - first["px"]
                out.append({"sym": sym, "name": name, "open": first["px"], "close": last["px"], "chg": round(chg, 2),
                            "pct": round(100.0 * chg / first["px"], 2)})
    except sqlite3.Error:
        pass
    finally:
        c.close()
    return out


def _reactions(wk):
    import korvus_archive as arc
    if not os.path.exists(arc.DB_PATH):
        return []
    c = _ro(arc.DB_PATH)
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM reactions WHERE created_utc>=? AND created_utc<? AND ref_px IS NOT NULL ORDER BY created_utc",
            (wk["start"].isoformat(), wk["end"].isoformat()))]
    except sqlite3.Error:
        return []
    finally:
        c.close()


def _signed(r, h):
    px = r.get(f"px{h}")
    return None if px is None else (px - r["ref_px"]) * (1 if r["direction"] == "bull" else -1)


def _lesson_trade(t):
    """What one closed trade's own numbers teach. Mirrors the trade recap posts."""
    win = (t.get("pnl") or 0) > 0
    why = (t.get("reason") or "").lower()
    if why == "target":
        return "The read held and price reached the target. The plan was set before the trade and the trade was left alone to reach it."
    if why == "stop at entry":
        return "It ran one stop distance in favor, the stop was moved to the entry, and the turn closed it there. Protecting the trade cost only the commission."
    if why == "stop":
        return "Price did not follow the setup and the stop took it out. The stop kept the loss to what was planned, which is the whole job of a stop."
    if why == "gap closed":
        return ("The gap to the sister index closed, which was the whole trade, so it was closed without waiting for the target."
                if win else "The gap to the sister index closed without this market moving the trade's way, so the reason for the trade was gone.")
    return ("Neither the target nor the stop was reached and time ran out with a gain. The move was real but slow."
            if win else "Neither the target nor the stop was reached and time ran out under water. The setup did not move price enough to matter.")


def build(now_utc=None):
    """This week's issue as plain data. Everything the email says comes from here."""
    wk = week_of(now_utc)
    rows = _reactions(wk)
    d = {"week": wk["key"], "label": wk["label"], "finishes": _finishes(wk), "movers": [], "reads": [], "record": [],
         "lesson": None}

    # the stories that moved price most in the hour after they landed, one line per story
    seen, ranked = set(), sorted((r for r in rows if r["impact"] == "high" and _signed(r, 60) is not None),
                                 key=lambda r: -abs(_signed(r, 60)) / max(r["ref_px"], 1))
    for r in ranked:
        if r["story_id"] in seen:
            continue
        seen.add(r["story_id"])
        mv = _signed(r, 60)
        raw = r["px60"] - r["ref_px"]
        d["movers"].append({"when": _day(auth_parse(r["created_utc"]).astimezone(ET)), "headline": r["headline"], "sym": r["sym"],
                            "read": "bullish" if r["direction"] == "bull" else "bearish", "followed": mv > 0,
                            "text": f"An hour later {r['sym']} was {_pts(raw)} {'higher' if raw > 0 else 'lower'}."})
        if len(d["movers"]) == 4:
            break

    # how often price sat on the story's side half an hour later
    for sym, _name in MARKETS:
        mine = [m for m in (_signed(r, 30) for r in rows if r["sym"] == sym) if m is not None]
        d["reads"].append({"sym": sym, "n": len(mine), "followed": sum(1 for m in mine if m > 0)})
    try:
        import korvus_archive as arc
        alltime = arc.stats()
        d["alltime"] = {"n": alltime["horizons"].get("30", {}).get("n", 0),
                        "pct": alltime["horizons"].get("30", {}).get("followed_pct")}
    except Exception:
        d["alltime"] = {"n": 0, "pct": None}

    # the champion record
    week_trades = []
    try:
        import korvus_proof
        rec = korvus_proof.public_record(trade_limit=200)
    except Exception:
        rec = {"markets": []}
    for m in rec.get("markets", []):
        row = {"sym": m["sym"], "champion": None, "tried": m.get("strategies_tried")}
        if m.get("champion"):
            mine = [t for t in m["trades"] if wk["start"].isoformat() <= t["exit_utc"] < wk["end"].isoformat()]
            week_trades += [{**t, "sym": m["sym"]} for t in mine]
            rs = [t["r"] for t in mine if t.get("r") is not None]
            row.update({"champion": m["champion"]["id"], "family": m["champion"].get("family"),
                        "confirmed": m["champion"].get("confirmed"),
                        "crowned": _day(auth_parse(m["champion"]["crowned_utc"]).astimezone(ET)),
                        "week_trades": len(mine), "week_wins": sum(1 for t in mine if (t.get("pnl") or 0) > 0),
                        "week_r": round(sum(rs), 2) if rs else None,
                        "since_trades": (m.get("record") or {}).get("trades"), "since_r": (m.get("record") or {}).get("exp_r")})
        d["record"].append(row)

    # one lesson: the champion trade that mattered most, else the story price refused to follow
    if week_trades:
        t = max(week_trades, key=lambda t: abs(t.get("r") or 0))
        d["lesson"] = {"title": f"{t['sym']} {t['side']}, {_day(auth_parse(t['exit_utc']).astimezone(ET))}"
                                + (f", {t['r']:+.2f}R" if t.get("r") is not None else ""),
                       "text": _lesson_trade(t)}
    else:
        against = [r for r in rows if r["impact"] == "high" and (_signed(r, 60) or 0) < 0]
        if against:
            r = min(against, key=lambda r: _signed(r, 60) / max(r["ref_px"], 1))
            raw = r["px60"] - r["ref_px"]
            d["lesson"] = {"title": f"{_day(auth_parse(r['created_utc']).astimezone(ET))}: {r['headline']}",
                           "text": (f"The read was {'bullish' if r['direction'] == 'bull' else 'bearish'}, and an hour later {r['sym']} was "
                                    f"{_pts(raw)} {'higher' if raw > 0 else 'lower'}. A scored headline is a reason to look at the chart. "
                                    "It is not a reason to enter.")}
    d["empty"] = not (d["finishes"] or d["movers"] or any(x["n"] for x in d["reads"]) or any(x["champion"] for x in d["record"]))
    return d


def auth_parse(s):
    t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


# ----------------------------------------------------------------------------
# rendering: plain text and the branded shell the account emails already use
# ----------------------------------------------------------------------------
def _sections(d):
    """(heading, [lines]) pairs, shared by the text and HTML versions."""
    out = []
    if d["finishes"]:
        out.append(("Where they finished", [
            f"{f['sym']} closed the week at {_px(f['close'])}, {'up' if f['chg'] >= 0 else 'down'} {_pts(f['chg'])} ({abs(f['pct']):.2f}%)."
            for f in d["finishes"]]))
    if d["movers"]:
        out.append(("What moved them", [
            f"{m['when']}: {m['headline'].rstrip('. ')}. Read: {m['read']}. {m['text']} "
            + ("Price followed the read." if m["followed"] else "Price went against the read.") for m in d["movers"]]))
    reads = []
    for x in d["reads"]:
        if x["n"] >= 5:
            reads.append(f"{x['sym']}: {x['n']} scored stories. Half an hour later price was on the story's side in {x['followed']} of them "
                         f"({round(100.0 * x['followed'] / x['n'])}%).")
        elif x["n"]:
            reads.append(f"{x['sym']}: {x['n']} scored {'story' if x['n'] == 1 else 'stories'} this week, too few to judge.")
    if reads and d.get("alltime", {}).get("n", 0) >= 20 and d["alltime"]["pct"] is not None:
        reads.append(f"Since the archive began: {d['alltime']['n']} measured reactions, {d['alltime']['pct']:.0f}% on the story's side at half an hour.")
    if reads:
        out.append(("How the reads held up", reads))
    rec = []
    for x in d["record"]:
        if not x["champion"]:
            rec.append(f"{x['sym']}: no strategy holds the crown yet, so there is no record to show. "
                       + (f"The lab has tested {x['tried']} rule sets on this market, and one is crowned only after it clears the statistical bar."
                          if x.get("tried") else "One is crowned only after it clears the lab's statistical bar."))
            continue
        line = f"{x['sym']}: {x['champion']} ({x['family']}), crowned {x['crowned']}{', confirmed' if x.get('confirmed') else ''}. "
        line += (f"This week: {x['week_trades']} {'trade' if x['week_trades'] == 1 else 'trades'}, {x['week_wins']} "
                 f"{'winner' if x['week_wins'] == 1 else 'winners'}" + (f", {x['week_r']:+.2f}R." if x["week_r"] is not None else ".")
                 if x["week_trades"] else "No trades this week.")
        if x.get("since_trades"):
            line += f" Since the crown: {x['since_trades']} trades" + (f", {x['since_r']:+.2f}R a trade." if x.get("since_r") is not None else ".")
        rec.append(line)
    if rec:
        if any(x["champion"] for x in d["record"]):
            rec.append("Simulated trades on live prices. Losses are shown with the wins.")
        out.append(("The record", rec))
    if d["lesson"]:
        out.append(("One lesson", [d["lesson"]["title"], d["lesson"]["text"]]))
    if not out:
        out.append(("A quiet week", ["Nothing was measured this week: no scored stories with tape behind them and no champion trades."]))
    return out


def render(d, unsub_url):
    """(subject, text, html) for one member."""
    subject = f"The week on MNQ and MES · {d['label']}"
    addr = postal_address()
    foot = ["Research, not advice. Korvus does not tell anyone what to buy or sell.",
            "You are getting this promotional email because you have a Korvus account.",
            f"Unsubscribe: {unsub_url}",
            "BlackCrownVxJ.LLC" + (f", {addr}" if addr else "")]
    secs = _sections(d)
    text = f"THE WEEK ON MNQ AND MES\n{d['label']}\n\n"
    for head, lines in secs:
        text += head.upper() + "\n" + "\n".join(f"- {ln}" for ln in lines) + "\n\n"
    text += f"Open the terminal: {auth.SITE_URL}\n\n" + "\n".join(foot)

    e = _html.escape
    body = ""
    for head, lines in secs:
        body += (f'<h2 style="margin:26px 0 10px;font-size:12px;letter-spacing:2px;text-transform:uppercase;color:#ff5ba8;'
                 f'font-weight:bold;">{e(head)}</h2>')
        body += "".join(f'<p style="margin:0 0 12px;font-size:15px;line-height:1.6;color:#aab0c0;">{e(ln)}</p>' for ln in lines)
    site = auth.SITE_URL
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<meta name="color-scheme" content="dark"/>
<meta name="supported-color-schemes" content="dark"/>
<title>{e(subject)}</title>
</head>
<body style="margin:0;padding:0;background-color:#000000;">
  <div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">What moved MNQ and MES this week, how the reads held up, and one lesson.&nbsp;&zwnj;&nbsp;&zwnj;&nbsp;&zwnj;</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#000000" style="background-color:#000000;">
    <tr><td align="center" style="padding:36px 16px;">
      <table role="presentation" width="560" cellpadding="0" cellspacing="0" border="0" style="width:560px;max-width:100%;">
        <tr><td align="center" style="padding:0 0 22px;">
          <span style="font-family:Arial,Helvetica,sans-serif;font-size:22px;font-weight:bold;letter-spacing:4px;color:#f6f8ff;">KORVUS</span>
          <div style="height:3px;width:46px;background-color:#ff2d8f;margin:10px auto 0;"></div>
        </td></tr>
        <tr><td bgcolor="#0c0d11" style="background-color:#0c0d11;border:1px solid #23252e;border-radius:14px;padding:34px 32px;font-family:Arial,Helvetica,sans-serif;">
          <h1 style="margin:0 0 4px;font-size:21px;line-height:1.3;color:#f6f8ff;font-weight:bold;">The week on MNQ and MES</h1>
          <p style="margin:0;font-size:13px;line-height:1.6;color:#646b7d;">{e(d['label'])}</p>
          {body}
          <table role="presentation" cellpadding="0" cellspacing="0" border="0" align="center" style="margin:28px auto 6px;">
            <tr><td bgcolor="#ff2d8f" style="background-color:#ff2d8f;border-radius:9px;">
              <a href="{e(site)}" style="display:inline-block;padding:14px 34px;font-family:Arial,Helvetica,sans-serif;font-size:15px;font-weight:bold;color:#0a0d12;text-decoration:none;">Open the terminal</a>
            </td></tr>
          </table>
        </td></tr>
        <tr><td align="center" style="padding:22px 10px 0;font-family:Arial,Helvetica,sans-serif;">
          <p style="margin:0 0 4px;font-size:11.5px;line-height:1.6;color:#646b7d;">{e(foot[0])}</p>
          <p style="margin:0 0 4px;font-size:11.5px;line-height:1.6;color:#646b7d;">{e(foot[1])} <a href="{e(unsub_url)}" style="color:#9aa0b0;text-decoration:underline;">Unsubscribe</a></p>
          <p style="margin:0;font-size:11.5px;line-height:1.6;color:#646b7d;">{e(foot[3])} &middot; <a href="{e(site)}" style="color:#9aa0b0;text-decoration:underline;">korvus.industries</a></p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""
    return subject, text, html


def unsub_url(token):
    return f"{auth.SITE_URL}/unsubscribe?t={token}"


def preview(username, now_utc=None):
    d = build(now_utc)
    return render(d, unsub_url(_token_for(username) or "preview"))


# ----------------------------------------------------------------------------
# sending
# ----------------------------------------------------------------------------
def _deliver(to_email, subject, text, html, unsub):
    """One email through SES, with the unsubscribe headers mail providers read.
    With EMAIL_PROVIDER off it prints instead of sending, like the account emails."""
    if auth.EMAIL_PROVIDER != "ses":
        print(f"  [weekly:stub] EMAIL_PROVIDER off, would email {to_email}: {subject}")
        return True
    try:
        import boto3
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = auth.EMAIL_FROM if "<" in auth.EMAIL_FROM else f"Korvus <{auth.EMAIL_FROM}>"
        msg["To"] = to_email
        msg["List-Unsubscribe"] = f"<{unsub}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        msg.attach(MIMEText(text, "plain", "utf-8"))
        msg.attach(MIMEText(html, "html", "utf-8"))
        boto3.client("ses", region_name=auth.AWS_REGION).send_raw_email(
            Source=msg["From"], Destinations=[to_email], RawMessage={"Data": msg.as_string()})
        return True
    except Exception as e:
        print(f"  [weekly:ses] send to {to_email} failed: {e}")
        return False


def send_test(username, now_utc=None):
    """This week's issue to one member, the owner asking. Not logged as the
    week's send, so the real issue still goes to them later."""
    u = auth.get_user_by_username(username)
    if not u or not u.get("email"):
        return False, "that account has no email"
    subject, text, html = preview(username, now_utc)
    ok = _deliver(u["email"], "[test] " + subject, text, html, unsub_url(_token_for(username)))
    return ok, (u["email"] if ok else "the send failed, see the server log")


def send_issue(now_utc=None, deliver=None, pace=0.12):
    """This week's issue to everyone on the list who has not had it yet.
    Returns counts. Refuses a real send until the mailing address is set."""
    deliver = deliver or _deliver
    if auth.EMAIL_PROVIDER == "ses" and not postal_address():
        return {"ok": False, "error": "WEEKLY_EMAIL_ADDRESS is not set in .env. The company's mailing address has to be in the footer before the list can be emailed.", "sent": 0}
    with _lock:
        d = build(now_utc)
        if d["empty"]:
            return {"ok": False, "error": "nothing was measured this week, so there is no issue to send", "sent": 0, "week": d["week"]}
        sent = failed = skipped = 0
        for r in recipients():
            conn = auth.get_db()
            try:
                took = conn.execute("INSERT OR IGNORE INTO weekly_sends (week,username,ts,ok) VALUES (?,?,?,0)",
                                    (d["week"], r["username"], dt.datetime.now(UTC).isoformat())).rowcount
                conn.commit()
            finally:
                conn.close()
            if not took:
                skipped += 1                              # already had this week's issue
                continue
            url = unsub_url(r["weekly_token"])
            ok = deliver(r["email"], *render(d, url), url)
            conn = auth.get_db()
            try:
                if ok:
                    conn.execute("UPDATE weekly_sends SET ok=1 WHERE week=? AND username=?", (d["week"], r["username"]))
                else:                                     # a failed send is forgotten, so the next run tries it again
                    conn.execute("DELETE FROM weekly_sends WHERE week=? AND username=?", (d["week"], r["username"]))
                conn.commit()
            finally:
                conn.close()
            sent, failed = sent + (1 if ok else 0), failed + (0 if ok else 1)
            if pace:
                time.sleep(pace)
        meta_set("last_issue", f"{d['week']}|{dt.datetime.now(UTC).isoformat()}|{sent}")
        print(f"  [weekly] issue {d['week']}: {sent} sent, {failed} failed, {skipped} already had it")
        return {"ok": True, "week": d["week"], "sent": sent, "failed": failed, "skipped": skipped,
                "stub": auth.EMAIL_PROVIDER != "ses"}


def tick(now_utc=None):
    """Called once a minute by the server. Sends nothing unless the owner has
    turned the automatic send on, and then only inside the send window."""
    if not auto_on():
        return None
    now_et = (now_utc or dt.datetime.now(UTC)).astimezone(ET)
    if now_et.weekday() != _int("WEEKLY_EMAIL_DOW", 6) or now_et.hour < _int("WEEKLY_EMAIL_HOUR_ET", 16):
        return None
    wk = week_of(now_utc)
    if meta_get("auto_done") == wk["key"]:
        return None
    res = send_issue(now_utc)                             # the send log already stops anyone getting an issue twice
    if res.get("ok"):
        meta_set("auto_done", wk["key"])
        meta_set("auto_error", "")
    elif meta_get("auto_error") != res.get("error", ""):
        meta_set("auto_error", res.get("error", ""))      # shown in the admin console; retried next minute
    return res


def status():
    ensure_schema()
    ms = members()
    last = (meta_get("last_issue") or "").split("|")
    wk = week_of()
    return {"auto": auto_on(), "provider": auth.EMAIL_PROVIDER, "address_set": bool(postal_address()),
            "week": wk["key"], "week_label": wk["label"],
            "send_day": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][_int("WEEKLY_EMAIL_DOW", 6) % 7],
            "send_hour_et": _int("WEEKLY_EMAIL_HOUR_ET", 16),
            "last_issue": {"week": last[0], "at": last[1], "sent": int(last[2])} if len(last) == 3 else None,
            "auto_error": meta_get("auto_error") or None,
            "counts": {s: sum(1 for m in ms if m["state"] == s) for s in ("on", "off", "unsubscribed", "unverified")},
            "members": ms}


if __name__ == "__main__":
    print(render(build(), unsub_url("preview"))[1])
