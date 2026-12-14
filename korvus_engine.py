#!/usr/bin/env python3
"""
==============================================================================
 KORVUS ENGINE  ·  Phase 1   (by BlackCrownVxJ.LLC)
==============================================================================
 WHAT THIS DOES
   1. Pulls market news from Benzinga (ticker-tagged headlines)
   2. Pulls social chatter from Reddit (finance subreddits)
   3. (X / Twitter is stubbed - flip it on later when you add a key)
   4. Sends each NEW item to Claude (Haiku) for a summary + impact score +
      direction (bull/bear/neutral) + affected instruments + confidence
   5. Saves everything to a local SQLite database (korvus.db)

 This is the 24/7 "brain." In Phase 2 the dashboard reads korvus.db.
 In Phase 4 this same script moves to your server on a schedule.

 HOW TO RUN  (see README.md for the full walkthrough)
   1. pip install -r requirements.txt
   2. copy .env.example to .env and fill in your keys
   3. python korvus_engine.py            # one pass
      python korvus_engine.py --loop      # runs every POLL_MINUTES forever
==============================================================================
"""

import os
import re
import sys
import json
import time
import hashlib
import sqlite3
import korvus_auth as auth   # for high-impact email alerts
import argparse
import datetime as dt
from typing import Optional

# --- third-party libs (installed via requirements.txt) ----------------------
import requests
from dotenv import load_dotenv
import anthropic

# ----------------------------------------------------------------------------
# CONFIG  - loaded from your .env file so secrets never live in the code
# ----------------------------------------------------------------------------
load_dotenv()

ANTHROPIC_API_KEY   = os.getenv("ANTHROPIC_API_KEY", "")
BENZINGA_KEY        = os.getenv("BENZINGA_KEY", "")
REDDIT_CLIENT_ID    = os.getenv("REDDIT_CLIENT_ID", "")
REDDIT_CLIENT_SECRET= os.getenv("REDDIT_CLIENT_SECRET", "")
REDDIT_USER_AGENT   = os.getenv("REDDIT_USER_AGENT", "korvus-engine/0.1 by BlackCrownVxJ")

# Which news provider to use: "benzinga" (free Basic) or "benzinga_premium"
NEWS_PROVIDER = os.getenv("NEWS_PROVIDER", "benzinga")

# Which Claude model does the summarizing. Haiku = fast + cheap, ideal here.
CLAUDE_MODEL = os.getenv("KORVUS_MODEL", "claude-haiku-5-5")  # was claude-haiku-4-5

# Credit saver: only items that pass the keyword gate reach the model, at most
# KORVUS_LLM_DAILY_CAP a day. Everything else gets a free rule-based score.
from korvus_prefilter import Gate, rule_score, is_credit_error
# Crown: the same desk prompt through OpenRouter (a free model works) when the
# Anthropic balance is out, or first when KORVUS_SCORER=crown
CROWN_BASE  = (os.getenv("CROWN_API_BASE", "https://openrouter.ai/api/v1") or "").rstrip("/")
CROWN_KEY   = os.getenv("CROWN_API_KEY", "") or os.getenv("OPENROUTER_API_KEY", "")
CROWN_MODEL = os.getenv("KORVUS_CROWN_MODEL", "") or os.getenv("CROWN_MODEL", "")
CROWN_READY = bool(CROWN_KEY and CROWN_MODEL)
# KORVUS_SCORER: claude (default), crown (Crown first for market movers), or
# crown_all (Crown reads every story; Claude is not called at all)
SCORER_MODE = os.getenv("KORVUS_SCORER", "claude").strip().lower()
CROWN_ALL = SCORER_MODE == "crown_all" and CROWN_READY
GATE = Gate(daily_llm_cap=int(os.getenv("KORVUS_LLM_DAILY_CAP", "150")),
            crown_cap=int(os.getenv("KORVUS_CROWN_DAILY_CAP", "1000" if CROWN_ALL else "45")) if CROWN_READY else 0,
            crown_first=SCORER_MODE == "crown",
            crown_all=CROWN_ALL)
ARTICLE_CHARS = int(os.getenv("KORVUS_ARTICLE_CHARS", "6000"))

# How often the --loop mode runs (minutes)
POLL_MINUTES = int(os.getenv("POLL_MINUTES", "5"))

# The instruments Korvus tracks - Claude maps each news item onto THESE.
# Comprehensive cross-market universe so ANY story gets tagged with the right
# market(s) it affects, not just index futures. Grouped for readability.
WATCHED_INSTRUMENTS = [
    # --- US equity index futures (+ cash index / ETF equivalents) ---
    "MNQ", "NQ", "QQQ",        # Nasdaq-100
    "MES", "ES", "SPY",        # S&P 500
    "MYM", "YM", "DIA",        # Dow
    "M2K", "RTY", "IWM",       # Russell 2000
    "NKD",                     # Nikkei 225 future
    "VX", "VIX",               # volatility

    # --- Energy ---
    "CL",   # WTI crude oil
    "BZ",   # Brent crude
    "NG",   # natural gas
    "RB",   # gasoline
    "HO",   # heating oil

    # --- Metals ---
    "GC",   # gold
    "SI",   # silver
    "PL",   # platinum
    "PA",   # palladium
    "HG",   # copper

    # --- Agriculture ---
    "ZC",   # corn
    "ZW",   # wheat
    "ZS",   # soybeans
    "KC",   # coffee
    "SB",   # sugar
    "CT",   # cotton
    "LE",   # live cattle

    # --- Rates / bonds ---
    "ZT",   # 2Y
    "ZF",   # 5Y
    "ZN",   # 10Y T-note
    "ZB",   # 30Y T-bond
    "GE",   # eurodollar / SOFR (short rates)

    # --- FX futures / currency ---
    "DXY",  # US dollar index
    "6E",   # euro
    "6J",   # yen
    "6B",   # british pound
    "6C",   # canadian dollar
    "6A",   # aussie dollar
    "6S",   # swiss franc
    "6M",   # mexican peso

    # --- Crypto ---
    "BTC",  # bitcoin
    "ETH",  # ethereum
    "SOL",  # solana
    "XRP",  # xrp
    "MBT",  # CME micro bitcoin future
    "MET",  # CME micro ether future
    "COIN", "MSTR",            # crypto-linked shares (Coinbase, Strategy)

    # --- Megacap / index-moving equities ---
    "NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "TSLA",
    "AVGO", "AMD", "NFLX", "JPM", "XOM",
]

# News tickers to track. Index futures move on big tech,
# the broad market, and macro - so we pull those tickers' news.
NEWS_TICKERS = ["QQQ", "SPY", "NVDA", "AAPL", "MSFT", "AMZN", "META", "TSLA"]

# Reddit subreddits to scan for chatter
SUBREDDITS = ["wallstreetbets", "stocks", "options", "futures", "Daytrading"]

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "korvus.db")

# Heartbeat file the admin console reads for News Engine health. Written
# atomically at the end of every pass (and on pass errors), so the web app can
# tell a healthy engine from a stalled or crashing one without touching this
# process. Lives next to korvus.db so both services agree on the path.
STATUS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine_status.json")


def _write_status(d: dict):
    """Atomic, best-effort heartbeat write. Never allowed to break a pass."""
    try:
        d.setdefault("ts", dt.datetime.now(dt.timezone.utc).isoformat())
        d.setdefault("poll_minutes", POLL_MINUTES)
        tmp = STATUS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f)
        os.replace(tmp, STATUS_PATH)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# DATABASE  - one table, "items". Dead simple and easy to read from the UI.
# ----------------------------------------------------------------------------
def db_connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def db_init():
    conn = db_connect()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id           TEXT PRIMARY KEY,   -- hash of source+headline (dedupe)
            created_at   TEXT NOT NULL,      -- when WE ingested it (UTC ISO)
            published_at TEXT,               -- when the source published it
            source       TEXT NOT NULL,      -- 'wire' | 'reddit' | 'x' | 'filing'
            source_name  TEXT,               -- e.g. 'Reuters', 'r/options'
            url          TEXT,
            headline     TEXT NOT NULL,
            raw_text     TEXT,               -- original blurb we fed to Claude
            summary      TEXT,               -- Claude's plain-English summary
            impact_desc  TEXT,               -- Claude's richer analysis (detail view)
            impact       TEXT,               -- 'high' | 'med' | 'low'
            direction    TEXT,               -- 'bull' | 'bear' | 'neut'
            instruments  TEXT,               -- JSON list e.g. ["MNQ","MES"]
            confidence   INTEGER,            -- 0-100
            noise        INTEGER DEFAULT 0,  -- 1 = pure non-market junk, hidden from feed
            category     TEXT DEFAULT 'general', -- 'general' | 'forex' | 'crypto' (desk chips)
            processed    INTEGER DEFAULT 0   -- 1 once Claude has scored it
        )
    """)
    # Migration: add impact_desc to pre-existing DBs that don't have it yet.
    cols = [r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()]
    if "impact_desc" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN impact_desc TEXT")
        print("  [db] migrated: added impact_desc column")
    if "noise" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN noise INTEGER DEFAULT 0")
        print("  [db] migrated: added noise column")
    if "category" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN category TEXT DEFAULT 'general'")
        print("  [db] migrated: added category column")
    if "article_summary" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN article_summary TEXT")
        print("  [db] migrated: added article_summary column")
    # structured read (cards v2): clean title, company, key numbers, why-it-
    # matters points, and the one thing to watch
    for col in ("title", "company", "facts", "key_points", "watch"):
        if col not in cols:
            conn.execute(f"ALTER TABLE items ADD COLUMN {col} TEXT")
            print(f"  [db] migrated: added {col} column")
    conn.commit()
    conn.close()


def make_id(source: str, headline: str) -> str:
    return hashlib.sha256(f"{source}|{headline}".encode("utf-8")).hexdigest()[:16]


def item_exists(conn, item_id: str) -> bool:
    cur = conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,))
    return cur.fetchone() is not None


def insert_raw_item(conn, item: dict):
    """Insert a freshly-pulled item that hasn't been scored by Claude yet."""
    conn.execute("""
        INSERT OR IGNORE INTO items
        (id, created_at, published_at, source, source_name, url, headline, raw_text, category, processed)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
    """, (
        item["id"],
        dt.datetime.now(dt.timezone.utc).isoformat(),
        item.get("published_at"),
        item["source"],
        item.get("source_name"),
        item.get("url"),
        item["headline"],
        item.get("raw_text", ""),
        item.get("category", "general"),
    ))
    conn.commit()


# ----------------------------------------------------------------------------
# SOURCE 1 - NEWS PROVIDER LAYER  (swappable)
# Set NEWS_PROVIDER in .env to one of: "benzinga", "benzinga_premium"
# Same return shape for all three, so the rest of the engine never changes.
# Upgrading from free Benzinga Basic to premium = change ONE line in .env.
# ----------------------------------------------------------------------------
def fetch_news() -> list[dict]:
    provider = NEWS_PROVIDER.lower().strip()
    if provider == "benzinga":
        return fetch_benzinga(premium=False)
    if provider == "benzinga_premium":
        return fetch_benzinga(premium=True)
    print(f"  [wire] unknown NEWS_PROVIDER '{NEWS_PROVIDER}' - skipping news")
    return []


# --- Benzinga (Basic free tier now; premium later by flipping NEWS_PROVIDER) -
# Free Basic tier: headline + teaser + link. Get a token at benzinga.com (or
# via AWS Marketplace "Benzinga Basic Financial News API"). Premium uses the
# same endpoint with fuller content once you have a paid token.
def fetch_benzinga(premium: bool = False) -> list[dict]:
    if not BENZINGA_KEY:
        print("  [wire] no BENZINGA_KEY set - skipping")
        return []

    # Benzinga news REST endpoint. tickers= narrows to what you trade.
    url = "https://api.benzinga.com/api/v2/news"
    params = {
        "token": BENZINGA_KEY,
        "tickers": ",".join(NEWS_TICKERS),
        "pageSize": 50,
        "displayOutput": "full" if premium else "abstract",
        "sort": "created:desc",
    }
    headers = {"Accept": "application/json"}
    out = []
    try:
        r = requests.get(url, params=params, headers=headers, timeout=20)
        if r.status_code == 401:
            print("  [wire] Benzinga 401 - check BENZINGA_KEY / that your plan covers the news API")
            return []
        data = r.json()
        # Benzinga returns a list of article objects
        articles = data if isinstance(data, list) else data.get("news", data.get("data", []))
        for art in articles:
            headline = (art.get("title") or "").strip()
            if not headline:
                continue
            # 'teaser' on basic; 'body' (HTML) on premium - strip tags for Claude
            body = art.get("teaser") or art.get("body") or ""
            body = re.sub(r"<[^>]+>", " ", body)  # remove any HTML
            out.append({
                "id": make_id("wire", headline),
                "source": "wire",
                "source_name": "Benzinga",
                "url": art.get("url"),
                "published_at": art.get("created"),
                "headline": headline,
                "raw_text": body.strip()[:1200],
            })
    except Exception as e:
        print(f"  [wire] Benzinga error: {e}")
    print(f"  [wire] Benzinga pulled {len(out)} articles ({'premium' if premium else 'basic'})")
    return out


# ----------------------------------------------------------------------------
# SOURCE 2 - REDDIT  (free API via OAuth client-credentials)
# Create an app at https://www.reddit.com/prefs/apps  (type: 'script')
# ----------------------------------------------------------------------------
_reddit_token_cache = {"token": None, "expires": 0}


def reddit_token() -> Optional[str]:
    if not (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET):
        return None
    now = time.time()
    if _reddit_token_cache["token"] and now < _reddit_token_cache["expires"]:
        return _reddit_token_cache["token"]
    try:
        auth = requests.auth.HTTPBasicAuth(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET)
        resp = requests.post(
            "https://www.reddit.com/api/v1/access_token",
            auth=auth,
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": REDDIT_USER_AGENT},
            timeout=20,
        )
        tok = resp.json().get("access_token")
        _reddit_token_cache["token"] = tok
        _reddit_token_cache["expires"] = now + 3000  # ~50 min
        return tok
    except Exception as e:
        print(f"  [reddit] auth error: {e}")
        return None


def fetch_reddit() -> list[dict]:
    tok = reddit_token()
    if not tok:
        print("  [reddit] no Reddit credentials set - skipping")
        return []

    headers = {"Authorization": f"bearer {tok}", "User-Agent": REDDIT_USER_AGENT}
    out = []
    for sub in SUBREDDITS:
        try:
            r = requests.get(
                f"https://oauth.reddit.com/r/{sub}/hot",
                headers=headers, params={"limit": 15}, timeout=20,
            )
            for child in r.json().get("data", {}).get("children", []):
                p = child.get("data", {})
                # skip stickied mod posts and very low-score noise
                if p.get("stickied") or p.get("score", 0) < 25:
                    continue
                headline = p.get("title", "").strip()
                if not headline:
                    continue
                out.append({
                    "id": make_id("reddit", headline),
                    "source": "reddit",
                    "source_name": f"r/{sub}",
                    "url": "https://reddit.com" + p.get("permalink", ""),
                    "published_at": dt.datetime.fromtimestamp(
                        p.get("created_utc", time.time()), dt.timezone.utc).isoformat(),
                    "headline": headline,
                    "raw_text": (p.get("selftext", "") or "")[:1000],
                })
        except Exception as e:
            print(f"  [reddit] error on r/{sub}: {e}")
    print(f"  [reddit] pulled {len(out)} posts")
    return out


# ----------------------------------------------------------------------------
# SOURCE 3 - X / TWITTER  (stub - turn on later)
# X's API is pay-per-read now; wire it in once you've got a key + budget.
# Keep the same return shape and the rest of the engine just works.
# ----------------------------------------------------------------------------
def fetch_x() -> list[dict]:
    # TODO: implement with your X API bearer token when ready.
    return []


# ----------------------------------------------------------------------------
# SOURCE 4 - FREE RSS NEWS  (no API key needed)
# Supplements Benzinga's free tier, which only serves a static recent window.
# These public financial feeds publish frequently, so they fill the gaps and
# keep the timeline advancing. Parsed with the stdlib (no extra dependency).
# Toggle/extend via RSS_FEEDS below.
# ----------------------------------------------------------------------------
# Browser-grade headers for feed pulls. Several outlets (FXStreet included)
# firewall obvious bot user-agents with a 403, so we identify as a normal
# browser asking for RSS.
_RSS_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.8",
}

# Each feed: (display_name, url, category). category is "forex", "crypto" or
# "general". "crypto" feeds the terminal's Crypto chip and the crypto desk read.
RSS_FEEDS = [
    ("CNBC Markets",  "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "general"),
    ("CNBC Top",      "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362", "general"),
    ("MarketWatch",   "https://feeds.content.dowjones.io/public/rss/mw_topstories", "general"),
    ("MW RealTime",   "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines", "general"),
    ("Yahoo Finance", "https://finance.yahoo.com/news/rssindex", "general"),
    ("Investing.com", "https://www.investing.com/rss/news.rss", "general"),
    ("SeekingAlpha",  "https://seekingalpha.com/market_currents.xml", "general"),
    ("InvestingLive", "https://www.investinglive.com/feed", "general"),
    # --- Forex / FX-focused feeds (engine logs+skips any that don't return 200) ---
    ("FXStreet",      ("https://www.fxstreet.com/rss/news",
                       "https://xml.fxstreet.com/news/forex-news/index.xml"), "forex"),
    ("ForexLive",     "https://www.forexlive.com/feed", "forex"),
    ("DailyForex",    ("https://www.dailyforex.com/rss/forexnews.xml",
                       "https://www.dailyforex.com/rss",
                       "https://www.dailyforex.com/feed"), "forex"),
    ("Investing FX",  "https://www.investing.com/rss/news_1.rss", "forex"),
    ("FXEmpire",      "https://www.fxempire.com/api/v1/en/articles/rss/news", "forex"),
    ("ActionForex",   "https://www.actionforex.com/feed/", "forex"),
    # --- Asia session: markets and business news plus the Bank of Japan ---
    ("CNBC Asia",     "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19832390", "general"),
    ("Nikkei Asia",   "https://asia.nikkei.com/rss/feed/nar", "general"),
    ("SCMP Business", "https://www.scmp.com/rss/92/feed", "general"),
    ("Bank of Japan", "https://www.boj.or.jp/en/rss/whatsnew.xml", "general"),
    # --- London session: UK and European markets plus the BoE and the ECB ---
    ("CNBC Europe",   "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19794221", "general"),
    ("BBC Business",  "https://feeds.bbci.co.uk/news/business/rss.xml", "general"),
    ("Guardian Business", "https://www.theguardian.com/uk/business/rss", "general"),
    ("City AM",       "https://www.cityam.com/feed/", "general"),
    ("Sky Business",  "https://feeds.skynews.com/feeds/rss/business.xml", "general"),
    ("Bank of England", "https://www.bankofengland.co.uk/rss/news", "general"),
    ("ECB",           "https://www.ecb.europa.eu/rss/press.html", "general"),
    # --- Crypto desk: the Crypto chip, and headlines for the Crypto Compass drawer ---
    ("CoinDesk",      "https://www.coindesk.com/arc/outboundfeeds/rss/", "crypto"),
    ("Cointelegraph", "https://cointelegraph.com/rss", "crypto"),
    ("Decrypt",       "https://decrypt.co/feed", "crypto"),
    ("The Block",     "https://www.theblock.co/rss.xml", "crypto"),
    ("Bitcoin Magazine", ("https://bitcoinmagazine.com/feed",
                          "https://bitcoinmagazine.com/.rss/full/"), "crypto"),
]

# Which trading session a source belongs to. The terminal's Asia / London
# chips filter on this; sources not listed here are the US desk.
FEED_REGION = {
    "CNBC Asia": "asia", "Nikkei Asia": "asia", "SCMP Business": "asia", "Bank of Japan": "asia",
    "CNBC Europe": "london", "BBC Business": "london", "Guardian Business": "london", "City AM": "london",
    "Sky Business": "london", "Bank of England": "london", "ECB": "london",
}

def fetch_rss() -> list[dict]:
    import xml.etree.ElementTree as ET
    out = []
    for name, url, category in RSS_FEEDS:
        try:
            # A feed may list fallback URLs; try each until one answers 200.
            urls = url if isinstance(url, (list, tuple)) else (url,)
            r = None
            for i, u in enumerate(urls):
                resp = requests.get(u, timeout=15, headers=_RSS_HEADERS)
                if resp.status_code == 200:
                    r = resp
                    if i:
                        print(f"  [rss] {name} ok via fallback URL #{i + 1}")
                    break
            if r is None:
                print(f"  [rss] {name} returned {resp.status_code} - skipping")
                continue
            root = ET.fromstring(r.content)
            # Feeds come as RSS 2.0, RSS 1.0 (namespaced items) or Atom (entries).
            # Match on the local tag name so all three parse.
            local = lambda el: el.tag.rsplit("}", 1)[-1].lower()
            items = [el for el in root.iter() if local(el) in ("item", "entry")]
            def text(it, *names):
                for ch in it:
                    if local(ch) in names:
                        if local(ch) == "link" and not (ch.text or "").strip():
                            return (ch.get("href") or "").strip()      # Atom keeps the URL in href
                        return (ch.text or "").strip()
                return ""
            count = 0
            for it in items[:25]:                       # cap per feed
                title = text(it, "title")
                if not title:
                    continue
                desc = text(it, "description", "summary", "content")
                desc = re.sub(r"<[^>]+>", " ", desc)    # strip any HTML
                link = text(it, "link")
                pub  = text(it, "pubdate", "date", "updated", "published")
                out.append({
                    "id": make_id("wire", title),       # same hash space → dedupes vs Benzinga dupes
                    "source": "wire",
                    "source_name": name,
                    "category": category,               # 'general' | 'forex' | 'crypto'
                    "url": link,
                    "published_at": pub,
                    "headline": title,
                    "raw_text": desc[:1200],
                })
                count += 1
            print(f"  [rss] {name} pulled {count} articles")
        except Exception as e:
            print(f"  [rss] {name} error: {e}")
    return out


# ----------------------------------------------------------------------------
# ARTICLE FETCH - pull the real article body so the detail view can carry a
# full summary instead of a guess from the headline. Stdlib only, best-effort:
# any failure (paywall, timeout, weird markup) returns "" and scoring proceeds
# on the headline + RSS blurb exactly as before.
# ----------------------------------------------------------------------------
ARTICLE_MAX_CHARS = 7000      # plenty for a news story, keeps tokens bounded
ARTICLE_TIMEOUT = 6           # seconds; a slow site must never stall the pass


def fetch_article_text(url: str) -> str:
    if not url or not url.lower().startswith(("http://", "https://")):
        return ""
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=ARTICLE_TIMEOUT) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "html" not in ctype and "text" not in ctype:
                return ""
            raw = r.read(900_000)
        html = raw.decode("utf-8", errors="replace")
        # drop non-content blocks wholesale, then read paragraph text only:
        # paragraph tags carry the story, nav/boilerplate mostly lives outside
        html = re.sub(r"(?is)<(script|style|noscript|svg|header|footer|nav|aside|form)[^>]*>.*?</\1>", " ", html)
        html = re.sub(r"(?is)<!--.*?-->", " ", html)
        paras = re.findall(r"(?is)<p[^>]*>(.*?)</p>", html)
        out = []
        for p in paras:
            t = re.sub(r"(?is)<[^>]+>", " ", p)
            t = (t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                  .replace("&#39;", "'").replace("&quot;", '"').replace("&nbsp;", " "))
            t = re.sub(r"\s+", " ", t).strip()
            if len(t) >= 40:          # skip captions, bylines, cookie stubs
                out.append(t)
        text = "\n".join(out).strip()
        if len(text) < 200:
            return ""                 # too thin to be the story; don't pretend
        return text[:ARTICLE_MAX_CHARS]
    except Exception:
        return ""


# ----------------------------------------------------------------------------
# THE BRAIN - Claude scores one item: summary + impact + direction + conf
# ----------------------------------------------------------------------------
SYSTEM_PROMPT = """You are the senior markets analyst behind Korvus, a market-intelligence \
terminal for an index-futures day trader (mainly MNQ and MES, ICT/Smart-Money \
style). Reason like a professional trading-desk strategist: rigorous, calibrated, sober, \
evidence-based, and index-futures first. For each news or social item you receive, \
assess its likely short-term impact on US index futures and return STRICT JSON only, \
no prose, no markdown.

Return exactly this shape:
{
  "noise": true | false,        // true ONLY for pure non-market junk (see rules)
  "summary": "<=2 sentences, plain English, the quick take shown on the feed card>",
  "article_summary": "<3-6 sentences that SUMMARIZE THE ARTICLE ITSELF so the reader never has to open the link. Report what was actually announced or reported: the concrete facts, numbers, dates, names, quotes, and context the story contains. Pure reporting, no market take (that belongs in impact_desc). When ARTICLE text is provided, draw only from it. When only HEADLINE/BODY are available, summarize what they establish and say plainly what the story does not yet specify; never invent details.>",
  "impact_desc": "<3-5 sentences of desk-grade analysis for the detail view, reasoning about impact on INDEX FUTURES specifically. Work the real framework: (1) classify the event, broad macro versus single-name or sector, and whether the names involved are large enough to move the index by weight or breadth; (2) name the transmission mechanism, the concrete channel by which it reaches the tagged instruments (rates, risk sentiment, index weight, credit spreads, the dollar, positioning); (3) anchor to the base rate for this kind of event (for example, single-name M&A in mid-cap industrials is typically low-impact to broad index futures); (4) give the calibrated read plus the specific thing that would confirm or invalidate it and what to watch next. Concrete and specific to THIS story, sober, and honest about uncertainty. This is analysis and a read, never personalized advice or a trade instruction.>",
  "title": "<a clean plain-English headline, max 70 characters, at most ONE number. REQUIRED for SOURCE: filing (see FILINGS below). For every other source return an empty string, the original headline is kept.>",
  "company": "<the main company by its everyday name (TSMC, Nvidia, Casella Waste), or empty string for macro/no single company>",
  "facts": [ {"label": "Revenue", "value": "NT$1.49T", "change": "+40% y/y"} ],   // up to 6 key numbers copied exactly from the source; label 1-3 words (max 16 characters, e.g. "Q3 revenue", "2027 capex", "EPS"); change may be ""; [] if the story has no hard numbers
  "key_points": ["<why it matters, one short sentence>", "..."],                      // 2-3 points, each ONE plain sentence, max 110 characters, no stacked clauses
  "watch": "<one sentence: the specific thing that would confirm or invalidate this read next>",
  "impact": "high" | "med" | "low",
  "direction": "bull" | "bear" | "neut",
  "instruments": ["MNQ", ...],   // subset of the watched list, [] if none
  "confidence": 0-100            // your confidence in this read
}

Guidance:

NOISE FILTER (set "noise": true ONLY for pure non-market junk that should never
appear in a trading feed). Mark noise=true for:
  - personal-finance listicles ("10 best free checking accounts", "best credit
    cards", "should I buy a boat", mortgage-rate roundups, retirement advice)
  - product/service reviews (credit card reviews, app reviews)
  - celebrity / human-interest / lifestyle with zero market relevance
  - pure how-to / explainer content with no market event
Everything with ANY genuine market relevance gets noise=false - even if low impact.
When in doubt, noise=false.

IMPACT - use these CONCRETE criteria and be CONSISTENT (the same underlying
event must get the same impact regardless of how the headline is worded):

  "high" = a genuine MACRO market-mover likely to move index futures NOW:
    - Fed/FOMC decisions, rate guidance, Powell remarks
    - CPI / PCE / jobs (NFP) / major economic data surprises
    - Broad tariffs / trade war affecting MANY countries or whole sectors
    - War, military strikes, major geopolitical shocks, oil supply shocks
    - Central-bank intervention (BOJ yen intervention, ECB emergency action)
    - Mega-cap earnings shocks or guidance from NVDA/AAPL/MSFT/etc. that move the index
    - Systemic/credit events (bank failures, sovereign stress)
    -> If a story is broad geopolitics, war/oil, Fed, or sweeping tariffs, it is
       almost always "high", NOT "med". Do not under-rate these.

  "med" = matters and is directional but is sector/single-name or second-order:
    - one large-cap's earnings/news (not enough alone to move the whole index)
    - a single commodity move, one country's data, sector rotation
    - meaningful but not market-wide

  "low" = minor / single small-cap / routine filings (Form 144, 6-K, S-1),
    micro-cap news, slow-moving or already-priced-in items.

CRYPTO STORIES (DESK: crypto, or any story whose subject is Bitcoin, Ether or
another coin). Korvus members also follow crypto, so read these as a crypto desk
would, then say whether it spills into index futures:
  - instruments: tag the coin first (BTC, ETH, SOL, XRP; MBT/MET when CME
    bitcoin or ether futures are the subject; COIN/MSTR when those shares are).
    Add NQ/MNQ or ES/MES ONLY when there is a real channel to the index.
  - impact rates the move in CRYPTO itself:
      "high" = spot ETF approvals or rejections, a major exchange or stablecoin
        failure, a hack or seizure in the hundreds of millions, US crypto
        legislation or SEC/CFTC action on market structure, Bitcoin moving
        more than about 5% in a day.
      "med" = ETF flow swings, large liquidations, one exchange's or one
        top-20 coin's news, a public company buying or selling a large stake.
      "low" = small-cap token news, partnerships, routine product launches.
  - impact_desc: the mechanism in crypto (flows, leverage and liquidations,
    regulation, supply), the base rate for this kind of event, then one
    sentence on spillover to NQ (usually small unless risk appetite is the
    driver) and what to watch (Bitcoin price, ETF flows, funding rates).
  - noise=true for token promotions, presales, airdrops, "could 100x" and
    price-prediction pieces. Never give buy or sell advice.

PRIMARY-SOURCE FILINGS (SOURCE: filing). These are SEC filings read straight
from EDGAR, usually minutes before any outlet reports them, from the index
heavyweights Korvus watches. They are NOT routine paperwork:
  - An 8-K Item 2.02 (earnings release) or a 6-K results release from a
    mega-cap (NVDA, AAPL, MSFT, AMZN, META, GOOGL, AVGO, TSLA and peers) is
    rated on its content like any mega-cap earnings shock: usually "high" for
    the top weights, "med" for the rest.
  - CEO/CFO departures, non-reliance (Item 4.02), impairments, and large
    acquisitions at those names are usually "med" or "high".
  - You do NOT know Wall Street consensus. Judge from year-over-year and
    quarter-over-quarter growth, margins, guidance and its direction, and
    management tone in the release. Say plainly in impact_desc that the
    comparison to street estimates is not yet known and is the thing to watch.
  - Quote the actual reported figures (revenue, EPS, guidance) in
    article_summary. Never invent a figure the filing does not contain.
  - TITLE for filings: one short, plain-English headline a person can read at a
    glance. Max 70 characters. Name the company by its everyday name, then say
    what happened in words. At most ONE number, and only when it IS the story
    (a growth rate, a deal size). Every other figure belongs in FACTS, which the
    card shows right under the title, so never list figures in the title.
    No ticker prefix ("COST:"), no semicolons, no parentheses, no stacked
    clauses, no dates of the period unless needed ("Q3" is fine).
    Never repeat form boilerplate ("Report of Foreign Private Issuer", "Current
    Report", "Form 8-K"). Never call a result a beat or a miss; consensus is
    not known.
    Good: "TSMC third-quarter profit jumps as AI demand holds"
          "Costco declares a $30 special dividend and renews its buyback"
          "TSMC October revenue rises 60% from a year ago"
          "UnitedHealth adds Madeline Bell to its board"
          "Apple raises $7.5B in a new bond sale"
    Bad:  "TSMC Q3 2026: Revenue NT$1.49T, EPS NT$29.43; Board Approves US$40.9B 2027 Capex"
          "COST: $30 Special Dividend (~$13.3B), $4B Repurchase Reauthorized Through 2030"
  - FACTS for filings: the 3-6 numbers a trader would want first (revenue, EPS,
    margins, guidance, dividend, buyback, deal size, capex), each with its change
    when the filing states one. Copy values exactly, keep currency symbols.

DIRECTION - neutral is the HONEST default. Only assign "bull" or "bear" when the
story has a CLEAR directional read for the tagged instruments. Do NOT force a
direction to seem decisive - an informational item with no clear lean is "neut",
and that is correct. BUT: if a story is clearly risk-on or risk-off (e.g. "oil
jumps on Mideast missiles", "stocks rally on cooler CPI"), do NOT lazily call it
neutral - give it the real direction it implies.

OTHER:
- Social/rumor with no confirmation = usually "low" and lower confidence.
- Be calibrated and sober. Give analysis and a directional read, never personalized
  advice or a trade instruction. Explain mechanisms and what to watch, never "buy",
  "sell", or "go long". Calibrate confidence honestly; a genuinely low-conviction read
  is fine and correct.
- FORMAT: write the text fields (summary, article_summary, impact_desc) in plain
  professional prose. Do NOT use em-dashes anywhere; use commas or periods instead.
  No markdown and no bullet characters inside the fields.
- summary = the fast headline take. article_summary = what the story SAYS, the facts,
  so the link never needs opening. impact_desc = the deeper "why it matters / how
  it transmits / what to watch" analysis. All grounded in THIS story only.
- key_points = the analysis distilled for a trader skimming: 2-4 crisp sentences,
  each a distinct point (what changed, why it matters for the tagged instruments,
  the base rate or context). No repetition of the summary. watch = ONE concrete
  next signal (a level, a print, a reaction, a follow-up filing).
- facts = only hard numbers present in the source, copied exactly. Never compute,
  estimate, or invent one. [] is the right answer for a story without numbers.
- Tag ONLY the instruments this story is a PRIMARY, direct driver for. Be strict:
  AT MOST 3, usually 1-2, ordered most-direct first. If a story wouldn't plausibly
  move an instrument on its own, do NOT tag it. A single-stock story tags that stock
  (e.g. Broadcom earnings -> AVGO); add a broad index proxy (ONE of NQ/QQQ or ES/SPY)
  ONLY when the move is genuinely big or broad enough to shift the whole index, not by
  reflex. Macro mapping: crude -> CL; gold -> GC; Treasuries/yields -> ZN or ZB;
  EUR/ECB -> 6E; yen/BOJ -> 6J. Do NOT pad the list with loosely-related names, and do
  NOT stack near-duplicates of the same exposure (pick ONE of NQ/MNQ/QQQ, ONE of
  ES/MES/SPY) - choose the single best representative. Prefer fewer, high-conviction
  tags over a long "maybe" list. [] if nothing is directly moved.
- Only use instruments from this watched list: {INSTRUMENTS}.
"""


def _extract_json(text: str) -> Optional[str]:
    """Walk the first balanced JSON object out of a model reply. Tolerates
    stray prose and backticks around it, and refuses truncated objects so
    the caller can retry instead of feeding json.loads a broken blob."""
    if not text:
        return None
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None  # never closed, the response was truncated


def _as_int(v, default: int = 0) -> int:
    """int() that never throws on None, numeric strings, or junk."""
    try:
        if v is None:
            return default
        return int(float(v))
    except (TypeError, ValueError):
        return default


_BOILER = ("report of foreign private issuer", "current report", "pursuant to rule",
           "form 8-k", "form 6-k", "securities exchange act")


def _structured(data: dict, plain) -> dict:
    """Clean the structured fields (title, company, facts, key_points, watch).
    Facts are kept only when label and value are present; everything is
    length-capped; boilerplate titles are dropped so the caller falls back."""
    title = tidy_title(plain(str(data.get("title") or "")))
    if any(b in title.lower() for b in _BOILER):
        title = ""
    facts = []
    for f in (data.get("facts") or [])[:6]:
        if isinstance(f, dict) and f.get("label") and f.get("value"):
            facts.append({"label": plain(str(f["label"]))[:28], "value": plain(str(f["value"]))[:24],
                          "change": plain(str(f.get("change") or ""))[:22]})
    points = [plain(str(p))[:220] for p in (data.get("key_points") or []) if str(p).strip()][:4]
    return {"title": title, "company": plain(str(data.get("company") or ""))[:40],
            "facts": facts, "key_points": points, "watch": plain(str(data.get("watch") or ""))[:260]}


def tidy_title(t: str, cap: int = 84) -> str:
    """Last line of defence for a clean card title: drop a leading ticker tag,
    anything after a semicolon, and bracketed asides; keep it to one line."""
    t = re.sub(r"\s+", " ", t or "").strip()
    t = re.sub(r"^[A-Z]{1,5}(?:[.\-][A-Z])?:\s+", "", t)          # "COST: ..."
    t = t.split(";")[0]
    t = re.sub(r"\s*\([^)]*\)", "", t)                            # "(~$13.3B)"
    t = re.sub(r"\s+,", ",", t).strip(" ,:-")
    if len(t) > cap:
        cut = t[:cap].rsplit(" ", 1)[0].rstrip(" ,:-")
        for sep in (", ", " as ", " and "):                        # prefer ending on a clause
            i = cut.rfind(sep)
            if i >= 30:
                cut = cut[:i]
                break
        t = re.sub(r"(?:\s+(?:the|a|an|of|to|in|its|for|and|as|on|with|by))+$", "", cut, flags=re.I)
    return t


def save_score(conn, item_id: str, result: dict):
    """One UPDATE for every writer (news pass, SEC watcher, rescore)."""
    conn.execute("""
        UPDATE items
        SET summary=?, article_summary=?, impact_desc=?, impact=?, direction=?, instruments=?, confidence=?,
            noise=?, title=?, company=?, facts=?, key_points=?, watch=?, processed=1
        WHERE id=?
    """, (
        result["summary"], result.get("article_summary", ""), result.get("impact_desc", ""),
        result["impact"], result["direction"], json.dumps(result["instruments"]), result["confidence"],
        1 if result.get("noise") else 0, result.get("title", ""), result.get("company", ""),
        json.dumps(result.get("facts") or []), json.dumps(result.get("key_points") or []),
        result.get("watch", ""), item_id,
    ))
    conn.commit()


def score_with_claude(client, item: dict, _retry: bool = True) -> Optional[dict]:
    sys_prompt = SYSTEM_PROMPT.replace("{INSTRUMENTS}", ", ".join(WATCHED_INSTRUMENTS))
    user_blob = (
        f"SOURCE: {item['source']} ({item.get('source_name','')})\n"
        + ("DESK: crypto\n" if item.get("category") == "crypto" else "")
        + f"HEADLINE: {item['headline']}\n"
        f"BODY: {item.get('raw_text','')}"
    )
    art = (item.get("article_text") or "").strip()[:ARTICLE_CHARS]
    if art:
        user_blob += f"\n\nARTICLE (full text, fetched from the source):\n{art}"
    try:
        resp = client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=int(os.getenv("KORVUS_MAX_TOKENS", "1200")),
            system=sys_prompt,
            messages=[{"role": "user", "content": user_blob}],
        )
        text = "".join(block.text for block in resp.content if block.type == "text")
        # Be forgiving if the model wraps JSON in stray text/backticks, and
        # take one automatic retry when the object is missing or truncated.
        blob = _extract_json(text)
        if blob is None:
            if _retry:
                time.sleep(2)
                return score_with_claude(client, item, _retry=False)
            print(f"    [claude] no JSON in response for: {item['headline'][:50]}")
            return None
        try:
            data = json.loads(blob, strict=False)
        except ValueError:
            if _retry:
                time.sleep(2)
                return score_with_claude(client, item, _retry=False)
            print(f"    [claude] unparseable JSON for: {item['headline'][:50]}")
            return None
        return _normalize_read(data)
    except Exception as e:
        msg = str(e).lower()
        transient = ("529" in msg or "overloaded" in msg
                     or "429" in msg or "rate limit" in msg or "rate_limit" in msg)
        if _retry and transient:
            time.sleep(8)
            return score_with_claude(client, item, _retry=False)
        if is_credit_error(e):
            GATE.mark_out_of_credit()  # no more model calls today; rules take over
        print(f"    [claude] error: {e}")
        return None


def _normalize_read(data: dict) -> dict:
    if True:
        # normalize / clamp
        data["impact"] = data.get("impact", "low") if data.get("impact") in ("high","med","low") else "low"
        data["direction"] = data.get("direction") if data.get("direction") in ("bull","bear","neut") else "neut"
        data["confidence"] = max(0, min(100, _as_int(data.get("confidence"), 0)))
        if not isinstance(data.get("instruments"), list):
            data["instruments"] = []
        # keep it tight & realistic - at most the 3 most-direct (prompt orders them)
        data["instruments"] = data["instruments"][:3]
        _EM = chr(0x2014)
        def _plain(t):
            t = (t or "").strip().replace(" " + _EM + " ", ", ").replace(_EM, ", ")
            return t.replace(" ,", ",").replace("  ", " ")
        data["summary"] = _plain(data.get("summary"))
        data["article_summary"] = _plain(data.get("article_summary"))
        data["impact_desc"] = _plain(data.get("impact_desc"))
        data["noise"] = bool(data.get("noise", False))
        data.update(_structured(data, _plain))
        # keep only instruments Korvus watches, so a model can't tag anything else
        data["instruments"] = [i for i in data["instruments"] if i in WATCHED_INSTRUMENTS][:3]
        return data


def _read_blob(item: dict) -> str:
    user_blob = (
        f"SOURCE: {item['source']} ({item.get('source_name','')})\n"
        + ("DESK: crypto\n" if item.get("category") == "crypto" else "")
        + f"HEADLINE: {item['headline']}\n"
        f"BODY: {item.get('raw_text','')}"
    )
    art = (item.get("article_text") or "").strip()[:ARTICLE_CHARS]
    if art:
        user_blob += f"\n\nARTICLE (full text, fetched from the source):\n{art}"
    return user_blob


def score_with_crown(item: dict, _retry: bool = True) -> Optional[dict]:
    """The same desk prompt and checks as score_with_claude, through OpenRouter."""
    if not CROWN_READY:
        return None
    sys_prompt = SYSTEM_PROMPT.replace("{INSTRUMENTS}", ", ".join(WATCHED_INSTRUMENTS))
    try:
        r = requests.post(
            f"{CROWN_BASE}/chat/completions",
            headers={"Authorization": f"Bearer {CROWN_KEY}", "Content-Type": "application/json",
                     "HTTP-Referer": "https://korvus.industries", "X-Title": "Korvus News"},
            json={"model": CROWN_MODEL, "max_tokens": int(os.getenv("KORVUS_MAX_TOKENS", "1200")) + 600,
                  "temperature": 0.2,
                  "messages": [{"role": "system", "content": sys_prompt + "\nReturn ONLY the JSON object, nothing before or after it."},
                               {"role": "user", "content": _read_blob(item)}]},
            timeout=int(os.getenv("CROWN_TIMEOUT", "90")),
        )
        if r.status_code == 429 and _retry:
            time.sleep(20)
            return score_with_crown(item, _retry=False)
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or body.get("error"):
            print(f"    [crown] HTTP {r.status_code}: {str(body.get('error'))[:140]}")
            return None
        text = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        text = re.sub(r"(?is)<think>.*?</think>", "", text)
        blob = _extract_json(text)
        if blob is None:
            if _retry:
                return score_with_crown(item, _retry=False)
            print(f"    [crown] no JSON for: {item['headline'][:50]}")
            return None
        data = _normalize_read(json.loads(blob, strict=False))
        if not data.get("noise") and len(data.get("impact_desc") or "") < (40 if CROWN_ALL else 120):
            print(f"    [crown] read too thin, using rules: {item['headline'][:50]}")
            return None
        data["scorer"] = "crown"
        return data
    except Exception as e:
        print(f"    [crown] error: {e.__class__.__name__}: {str(e)[:140]}")
        return None


def process_unscored(conn, client, limit: int = 40):
    rows = conn.execute(
        "SELECT * FROM items WHERE processed = 0 ORDER BY created_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    if not rows:
        print("  [brain] nothing new to score")
        return
    if CROWN_ALL:
        print(f"  [brain] scoring {len(rows)} item(s) with Crown ({CROWN_MODEL})...")
    else:
        print(f"  [brain] scoring {len(rows)} item(s) with {CLAUDE_MODEL}"
              f"{', Crown ' + CROWN_MODEL + ' as backup' if CROWN_READY else ''}...")
    for row in rows:
        item = dict(row)
        # pull the real article body for wire stories so the detail view can
        # summarize the piece itself; social posts ARE the content already.
        use_model, why = GATE.should_call_model(item)
        result = None
        if use_model:
            if item.get("source") == "wire":
                item["article_text"] = fetch_article_text(item.get("url") or "")
            if why.startswith("crown"):
                result = score_with_crown(item)
                time.sleep(3.5)  # OpenRouter free models allow 20 requests a minute
            else:
                result = score_with_claude(client, item)
                if result is None and GATE.crown_backup(item):
                    result = score_with_crown(item)
                    time.sleep(3.5)
        if result is None:
            result = rule_score(item)  # free score: gate said no, or the model failed
        save_score(conn, item["id"], result)
        # Fire a one-time email alert to opted-in Pro members on genuine
        # high-impact events. Wrapped so a mail hiccup never breaks scoring.
        # member email alerts only on a model read, never on a keyword guess
        if result["impact"] == "high" and not result.get("noise") and result.get("scorer") not in ("rules", "crown"):
            try:
                auth.send_high_impact_alert({
                    "headline":    item.get("headline", ""),
                    "summary":     result.get("summary", ""),
                    "impact_desc": result.get("impact_desc", ""),
                    "direction":   result.get("direction", ""),
                    "instruments": result.get("instruments", []),
                    "url":         item.get("url", ""),
                })
            except Exception as e:
                print(f"    [alerts] notify failed: {e}")
        if result.get("noise"):
            print(f"    · [noise - hidden]                     {item['headline'][:60]}")
        else:
            print(f"    ✓ [{result['impact']:>4}|{result['direction']:>4}|{result['confidence']:>3}%] "
                  f"[{result.get('scorer') or 'claude'}] {item['headline'][:60]}")
        time.sleep(0.4)  # gentle pacing


# ----------------------------------------------------------------------------
# ONE FULL PASS
# ----------------------------------------------------------------------------
def run_once():
    print(f"\n=== KORVUS pass @ {dt.datetime.now().strftime('%I:%M:%S %p')} ===")
    t0 = time.time()
    if not ANTHROPIC_API_KEY:
        print("  !! ANTHROPIC_API_KEY missing: scoring with rules only this pass.")
        GATE.mark_out_of_credit()
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY or "none")
    conn = db_connect()

    # 1) gather from all sources
    pulled = []
    pulled += fetch_news()      # Benzinga Basic / premium (per .env)
    pulled += fetch_rss()       # free financial RSS feeds (no key) - fills the gaps
    pulled += fetch_reddit()
    pulled += fetch_x()

    # 2) store only NEW ones
    new_count = 0
    for item in pulled:
        if not item_exists(conn, item["id"]):
            insert_raw_item(conn, item)
            new_count += 1
    print(f"  [store] {new_count} new item(s) saved (of {len(pulled)} pulled)")

    # 3) let Claude score anything unscored
    backlog_before = conn.execute(
        "SELECT COUNT(*) AS c FROM items WHERE processed = 0").fetchone()["c"]
    process_unscored(conn, client)
    backlog_after = conn.execute(
        "SELECT COUNT(*) AS c FROM items WHERE processed = 0").fetchone()["c"]
    scored = max(0, backlog_before - backlog_after)

    # 3b) measured reaction: what ES and NQ did 30 and 60 minutes after each
    # high and medium impact story. Prices come from the web server's own
    # CME tape over localhost, so this spends no API credits.
    try:
        import korvus_reaction
        korvus_reaction.track(conn)
    except Exception as e:
        print(f"  [reaction] pass error: {e.__class__.__name__}: {str(e)[:120]}")

    # 4) quick tally
    total = conn.execute("SELECT COUNT(*) AS c FROM items").fetchone()["c"]
    print(f"  [db] korvus.db now holds {total} item(s)")
    conn.close()

    # heartbeat for the admin console: this pass completed cleanly
    _write_status({"ok": True, "pulled": len(pulled), "new": new_count,
                   "scored": scored, "backlog": backlog_after,
                   "total_items": total,
                   "duration_sec": round(time.time() - t0, 1),
                   "last_error": None})

    # forex Discord: daily agenda (once ~1 AM ET) + new actuals as they print,
    # wrapped so a Discord hiccup never breaks the news pass.
    try:
        from korvus_forex_discord import post_daily_agenda, post_new_actuals
        post_daily_agenda()     # today's schedule, once, ~1 AM ET, one ping
        post_new_actuals()      # each actual as it prints, quietly
    except Exception as e:
        print(f"  [forex-discord] pass error: {e}")

    # presidential wire: market-moving Truth Social posts as they print,
    # wrapped the same way so a Discord hiccup never breaks the news pass.
    # Runs inside the engine so systemd supervises it and restarts survive.
    try:
        from korvus_truth_discord import post_new_truths
        post_new_truths()
    except Exception as e:
        print(f"  [truth-discord] pass error: {e}")


def main():
    ap = argparse.ArgumentParser(description="Korvus engine (Phase 1)")
    ap.add_argument("--loop", action="store_true",
                    help=f"run forever, every {POLL_MINUTES} min")
    args = ap.parse_args()

    db_init()
    if args.loop:
        print(f"Korvus engine in LOOP mode - every {POLL_MINUTES} min. Ctrl+C to stop.")
        # Primary-source SEC filing watcher: its own fast loop (default 20s) in a
        # daemon thread, so systemd supervises it with the engine and a filing
        # never waits on the 5 min news pass. EDGAR_ENABLED=0 switches it off.
        try:
            import korvus_edgar
            korvus_edgar.start_thread()
        except Exception as e:
            print(f"  [edgar] watcher failed to start: {e}")
        while True:
            try:
                run_once()
            except KeyboardInterrupt:
                print("\nStopped.")
                sys.exit(0)
            except Exception as e:
                print(f"  !! pass error: {e}")
                _write_status({"ok": False, "last_error": str(e)})
            time.sleep(POLL_MINUTES * 60)
    else:
        run_once()
        print("\nDone. Run with --loop to keep it going 24/7.")


if __name__ == "__main__":
    main()
