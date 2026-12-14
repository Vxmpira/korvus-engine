"""
==============================================================================
 KORVUS CRYPTO COMPASS  (the crypto setups board, Operator feature)
==============================================================================
 WHAT IT IS
   The Compass, for crypto. A crawler that keeps a research file on the 100
   largest coins (stablecoins, wrapped and staked copies left out) and ranks
   them with one transparent setup score, so someone who does not trade crypto
   can open one page and see which coins are worth a closer look right now,
   and exactly why.

   It is research and setups, never a buy call. Every number shows where it
   came from, the score shows its own math, and the board keeps its own
   report card: every day it saves the ranking, and later it checks what the
   coins actually did. That measured record is shown on the page, good or bad.

 DATA (all free, no new paid keys)
   Market        CoinGecko public API: price, market cap, 24h volume, 7/30/200-
                 day and 1-year change, 7-day sparkline. One call per refresh.
                 CG_DEMO_KEY (free CoinGecko demo key) raises the rate limit.
   History       CoinGecko daily closes for the last year, once a day per coin,
                 paced. Gives the 20/50/200-day averages, 90-day return,
                 realized volatility and the 1-year range.
   Derivatives   Hyperliquid public info API: perpetual funding rate and open
                 interest for every coin that has a perp there. One call.
   Mood          alternative.me Crypto Fear & Greed Index. One call.
   Korvus news   Korvus-scored headlines that name the coin (display only).

 SCORE (fixed weights, published on the page)
   Trend 25, Momentum 20, Strength vs BTC 15, Liquidity 15, Risk 10,
   Positioning 15. Market regime overlay: while Bitcoin is under its 200-day
   average the board is in risk-off mode and only Top rated coins keep a
   Strong setup read.

 RUNS
   Inside the Compass service (korvus-compass.service starts it as a thread),
   or on its own:  python korvus_crypto.py --loop
   Own DB (korvus_crypto.db). CRYPTO_ENABLED=0 switches it off.

 CLI
   python korvus_crypto.py --once          one full pass (market, history, score)
   python korvus_crypto.py --top 20        print the current board
   python korvus_crypto.py --record        print the measured track record
   python korvus_crypto.py --loop          what the service runs
==============================================================================
"""

import os
import re
import json
import math
import time
import sqlite3
import argparse
import threading
import statistics
import datetime as dt
from typing import Optional

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass


HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "korvus_crypto.db")
KORVUS_DB = os.path.join(HERE, "korvus.db")


def _env(key: str, default: str = "") -> str:
    v = os.getenv(key, default)
    v = (v or "").split(" #")[0].strip().strip('"').strip("'").strip()
    return v or default


def _num(key: str, default: float) -> float:
    try:
        return float(_env(key, str(default)))
    except ValueError:
        return default


ENABLED        = _env("CRYPTO_ENABLED", "1").lower() not in ("0", "false", "no", "off")
CG_KEY         = _env("CG_DEMO_KEY")
CG_BASE        = "https://api.coingecko.com/api/v3"
HL_URL         = "https://api.hyperliquid.xyz/info"
FNG_URL        = "https://api.alternative.me/fng/?limit=31"
UNIVERSE_N     = int(max(20, min(250, _num("CRYPTO_UNIVERSE", 100))))
MARKET_SECONDS = max(120, int(_num("CRYPTO_MARKET_SECONDS", 600)))
# CoinGecko's keyless public API allows a handful of calls a minute, the free
# demo key about 30. History is once a day per coin, so a slow pace is fine.
HIST_GAP       = max(1.0, _num("CRYPTO_HIST_GAP", 2.5 if CG_KEY else 7.0))
HIST_MAX_AGE_H = 20
UA = {"User-Agent": "Korvus Crypto Compass (BlackCrownVxJ LLC)", "Accept": "application/json"}

WEIGHTS = {"trend": 25, "momentum": 20, "strength": 15, "liquidity": 15, "risk": 10, "positioning": 15}
PART_LABELS = {"trend": "Trend", "momentum": "Momentum", "strength": "Strength vs Bitcoin",
               "liquidity": "Liquidity", "risk": "Risk (calmer is higher)", "positioning": "Derivatives positioning"}
READ_LABELS = {"bull": "Strong setup", "neut": "Neutral", "bear": "Weak setup"}
TIER_ORDER = ["Weak", "Mixed", "Solid", "Strong", "Top rated"]
HORIZONS = (7, 30)

DISCLAIMER = ("Korvus Crypto Compass is research, not investment advice. Scores summarize public market data "
              "(prices, volume, volatility, derivatives funding) with a fixed, published formula. They describe "
              "the setup today. They are not predictions or recommendations to buy or sell. Crypto is highly "
              "volatile and you can lose all of what you put in. Past results, including the track record shown "
              "here, do not guarantee future results. Do your own research. Market data from CoinGecko, "
              "Hyperliquid and alternative.me.")

# Coins that are not setups: dollars, gold, and wrapped or staked copies of
# another coin. The CoinGecko stablecoin category is pulled too; this list is
# the floor if that call fails.
STABLE_SYMBOLS = {
    "usdt", "usdc", "dai", "fdusd", "tusd", "usdd", "busd", "usdp", "gusd", "lusd", "frax", "pyusd", "usde",
    "usds", "susde", "susds", "usd0", "usdy", "rlusd", "usdb", "usdx", "eurc", "eurs", "eure", "usdtb", "usd1",
    "bfusd", "usdf", "usdg", "usda", "gho", "crvusd", "dola", "mim", "usdj", "ustc", "fxusd", "ousd", "usdl",
    "paxg", "xaut", "kau", "kag",
}
WRAPPED_SYMBOLS = {
    "wbtc", "weth", "steth", "wsteth", "weeth", "eeth", "reth", "cbeth", "meth", "ezeth", "rseth", "sweth",
    "cbbtc", "lbtc", "solvbtc", "tbtc", "btcb", "hbtc", "renbtc", "wbnb", "bnsol", "jitosol", "msol", "jupsol",
    "bbsol", "stsol", "wbeth", "oseth", "pufeth", "lseth", "ankreth", "frxeth", "sfrxeth", "wsol", "wtrx",
    "stbtc", "unibtc", "enzobtc", "clbtc", "fbtc", "pumpbtc", "wavax", "savax", "stkaave", "wmatic", "stmatic",
    "sthype", "khype", "lsteth", "wstusr", "rsweth", "steth2", "wusdm", "susdai", "syrupusdc", "syrupusdt",
}
WRAP_WORDS = re.compile(r"\b(wrapped|bridged|staked|liquid staking|restaked|binance-peg|tokenized)\b", re.I)


# ----------------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------------
def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(d: Optional[dt.datetime] = None) -> str:
    return (d or utcnow()).replace(microsecond=0).isoformat()


def parse_iso(s: str) -> Optional[dt.datetime]:
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def age_hours(s: str) -> float:
    d = parse_iso(s)
    return 1e9 if not d else (utcnow() - d).total_seconds() / 3600.0


def fnum(x) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(v) or math.isinf(v)) else v


def scale(x, lo, hi) -> Optional[float]:
    """Linear 0..1 between lo and hi (hi may be below lo for 'lower is better')."""
    x = fnum(x)
    if x is None or hi == lo:
        return None
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _avg(vals):
    v = [x for x in vals if x is not None]
    return (sum(v) / len(v)) if v else None


def _wavg(pairs):
    p = [(w, v) for w, v in pairs if v is not None]
    ws = sum(w for w, _ in p)
    return (sum(w * v for w, v in p) / ws) if ws else None


def pct(x, digits=0, signed=True) -> str:
    x = fnum(x)
    if x is None:
        return "n/a"
    return f"{x * 100:+.{digits}f}%" if signed else f"{x * 100:.{digits}f}%"


def money(x) -> str:
    x = fnum(x)
    if x is None:
        return "n/a"
    a, sign = abs(x), ("-" if x < 0 else "")
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"{sign}${a / div:.1f}{suf}"
    return f"{sign}${a:,.2f}"


def _chg(pct_value) -> Optional[float]:
    """CoinGecko gives percent (12.3); the board stores fractions (0.123)."""
    v = fnum(pct_value)
    return None if v is None else v / 100.0


# ----------------------------------------------------------------------------
# DATABASE
# ----------------------------------------------------------------------------
JSON_COLS = ("spark", "hist", "parts", "oi_ring")

COLS = {
    "id": "TEXT PRIMARY KEY", "symbol": "TEXT", "name": "TEXT", "image": "TEXT", "active": "INTEGER DEFAULT 1",
    "mcap_rank": "INTEGER", "price": "REAL", "mcap": "REAL", "vol24": "REAL",
    "chg24": "REAL", "chg7": "REAL", "chg30": "REAL", "chg200": "REAL", "chg1y": "REAL",
    "ath": "REAL", "ath_chg": "REAL", "circ": "REAL", "max_supply": "REAL", "spark": "TEXT", "market_utc": "TEXT",
    "hist": "TEXT", "hist_utc": "TEXT", "ma20": "REAL", "ma50": "REAL", "ma200": "REAL", "ma50_slope": "REAL",
    "hi1y": "REAL", "lo1y": "REAL", "pos1y": "REAL", "dd1y": "REAL", "ret90": "REAL", "vol30": "REAL",
    "hist_days": "INTEGER",
    "perp": "TEXT", "funding": "REAL", "oi_usd": "REAL", "oi_chg24": "REAL", "oi_ring": "TEXT", "deriv_utc": "TEXT",
    "score": "REAL", "tier": "TEXT", "read": "TEXT", "coverage": "REAL", "parts": "TEXT", "score_utc": "TEXT",
}


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def db_init():
    conn = db()
    conn.execute("CREATE TABLE IF NOT EXISTS coins (" + ", ".join(f"{k} {v}" for k, v in COLS.items()) + ")")
    have = {r[1] for r in conn.execute("PRAGMA table_info(coins)").fetchall()}
    for k, v in COLS.items():
        if k not in have:
            conn.execute(f"ALTER TABLE coins ADD COLUMN {k} {v.replace('PRIMARY KEY', '')}")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS snaps (
            day TEXT NOT NULL, id TEXT NOT NULL, symbol TEXT, rank INTEGER, score REAL,
            tier TEXT, read TEXT, price REAL, PRIMARY KEY (day, id)
        );
        CREATE INDEX IF NOT EXISTS snaps_id ON snaps(id, day);
    """)
    conn.commit()
    conn.close()


def meta_get(k: str, default: str = "") -> str:
    try:
        c = db()
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        c.close()
        return r["v"] if r else default
    except Exception:
        return default


def meta_set(k: str, v):
    c = db()
    c.execute("INSERT INTO meta(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
              (k, v if isinstance(v, str) else json.dumps(v)))
    c.commit()
    c.close()


def status_set(job: str, **kw):
    try:
        cur = json.loads(meta_get(f"status:{job}", "{}") or "{}")
    except ValueError:
        cur = {}
    cur.update(kw)
    meta_set(f"status:{job}", cur)


def row_to_dict(r) -> dict:
    d = dict(r)
    for k in JSON_COLS:
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except (TypeError, ValueError):
                d[k] = None
    return d


def save_fields(cid: str, fields: dict, conn=None):
    own = conn is None
    conn = conn or db()
    f = {k: (json.dumps(v) if k in JSON_COLS and v is not None and not isinstance(v, str) else v)
         for k, v in fields.items() if k in COLS and k != "id"}
    if f:
        conn.execute("INSERT INTO coins(id) VALUES(?) ON CONFLICT(id) DO NOTHING", (cid,))
        conn.execute("UPDATE coins SET " + ", ".join(f"{k}=?" for k in f) + " WHERE id=?", (*f.values(), cid))
    if own:
        conn.commit()
        conn.close()


def load_all(conn=None, active_only=True) -> list:
    own = conn is None
    conn = conn or db()
    q = "SELECT * FROM coins" + (" WHERE active=1" if active_only else "")
    out = [row_to_dict(r) for r in conn.execute(q).fetchall()]
    if own:
        conn.close()
    return out


# ----------------------------------------------------------------------------
# PROVIDERS
# ----------------------------------------------------------------------------
class RateLimited(Exception):
    pass


def _cg_get(path: str, params: dict, timeout=25):
    h = dict(UA)
    if CG_KEY:
        h["x-cg-demo-api-key"] = CG_KEY
    r = requests.get(f"{CG_BASE}{path}", params=params, headers=h, timeout=timeout)
    if r.status_code == 429:
        raise RateLimited("CoinGecko rate limit")
    r.raise_for_status()
    return r.json()


def is_excluded(row: dict, stable_ids: set) -> bool:
    cid, sym = (row.get("id") or "").lower(), (row.get("symbol") or "").lower()
    name = row.get("name") or ""
    if cid in stable_ids or sym in STABLE_SYMBOLS or sym in WRAPPED_SYMBOLS:
        return True
    if WRAP_WORDS.search(name):
        return True
    p, c30 = fnum(row.get("current_price")), _chg(row.get("price_change_percentage_30d_in_currency"))
    if p is not None and 0.97 <= p <= 1.03 and (c30 is None or abs(c30) < 0.03):
        return True                                            # walks and talks like a dollar
    return False


def fetch_stable_ids() -> set:
    try:
        rows = _cg_get("/coins/markets", {"vs_currency": "usd", "category": "stablecoins",
                                          "order": "market_cap_desc", "per_page": 250, "page": 1})
        return {r["id"] for r in rows if r.get("id")}
    except Exception:
        return set()


def fetch_markets(n: int = UNIVERSE_N) -> list:
    """Top coins by market cap, enough raw rows to fill n after exclusions."""
    out = []
    for page in (1, 2):
        rows = _cg_get("/coins/markets", {
            "vs_currency": "usd", "order": "market_cap_desc", "per_page": 250, "page": page,
            "sparkline": "true", "price_change_percentage": "24h,7d,30d,200d,1y"})
        out.extend(rows or [])
        if len(out) >= n * 1.6 or len(rows or []) < 250:
            break
        time.sleep(HIST_GAP)
    return out


def parse_market_row(r: dict) -> dict:
    spark = ((r.get("sparkline_in_7d") or {}).get("price") or [])
    if len(spark) > 56:                                      # 168 hourly points -> every 3rd hour
        spark = spark[::3]
    return {
        "symbol": (r.get("symbol") or "").upper(), "name": r.get("name") or "", "image": r.get("image") or "",
        "mcap_rank": r.get("market_cap_rank"), "price": fnum(r.get("current_price")),
        "mcap": fnum(r.get("market_cap")), "vol24": fnum(r.get("total_volume")),
        "chg24": _chg(r.get("price_change_percentage_24h_in_currency", r.get("price_change_percentage_24h"))),
        "chg7": _chg(r.get("price_change_percentage_7d_in_currency")),
        "chg30": _chg(r.get("price_change_percentage_30d_in_currency")),
        "chg200": _chg(r.get("price_change_percentage_200d_in_currency")),
        "chg1y": _chg(r.get("price_change_percentage_1y_in_currency")),
        "ath": fnum(r.get("ath")), "ath_chg": _chg(r.get("ath_change_percentage")),
        "circ": fnum(r.get("circulating_supply")), "max_supply": fnum(r.get("max_supply")),
        "spark": [round(float(x), 8) for x in spark if fnum(x) is not None],
    }


def fetch_history(cid: str, days: int = 365) -> list:
    """Daily [date, close, volume] for the last year (CoinGecko keyless max)."""
    j = _cg_get(f"/coins/{cid}/market_chart", {"vs_currency": "usd", "days": days, "interval": "daily"})
    return parse_history(j)


def parse_history(j: dict) -> list:
    vols = {}
    for t, v in (j.get("total_volumes") or []):
        vols[dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date().isoformat()] = fnum(v)
    byday = {}
    for t, p in (j.get("prices") or []):
        p = fnum(p)
        if p is None or p <= 0:
            continue
        d = dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date().isoformat()
        byday[d] = p                                          # last print of the day wins
    return [[d, byday[d], vols.get(d)] for d in sorted(byday)]


def _sma(vals, n, end=None):
    end = len(vals) if end is None else end
    if end < n:
        return None
    w = vals[end - n:end]
    return sum(w) / n


def history_stats(hist: list, price_now: Optional[float] = None) -> dict:
    closes = [h[1] for h in hist if fnum(h[1])]
    if price_now and hist and hist[-1][0] < utcnow().date().isoformat():
        closes = closes + [price_now]                         # today's print, if the history stops at yesterday
    n = len(closes)
    out = {"hist_days": n}
    if n < 21:
        return out
    p = closes[-1]
    out["ma20"] = _sma(closes, 20)
    out["ma50"] = _sma(closes, 50)
    out["ma200"] = _sma(closes, 200)
    if n >= 60:
        a, b = _sma(closes, 50), _sma(closes, 50, n - 10)
        out["ma50_slope"] = (a / b - 1) if (a and b) else None
    yr = closes[-365:]
    hi, lo = max(yr), min(yr)
    out["hi1y"], out["lo1y"] = hi, lo
    out["pos1y"] = (p - lo) / (hi - lo) if hi > lo else None
    out["dd1y"] = p / hi - 1 if hi else None
    if n > 90:
        out["ret90"] = p / closes[-91] - 1
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, n - 30), n) if closes[i - 1] > 0]
    if len(rets) >= 20:
        out["vol30"] = statistics.pstdev(rets) * math.sqrt(365)
    return out


def fetch_hyperliquid() -> dict:
    """{TICKER: {funding (hourly), oi_usd, mark}} for every Hyperliquid perp."""
    r = requests.post(HL_URL, json={"type": "metaAndAssetCtxs"}, headers=UA, timeout=20)
    r.raise_for_status()
    return parse_hyperliquid(r.json())


def parse_hyperliquid(j) -> dict:
    out = {}
    try:
        uni, ctxs = j[0]["universe"], j[1]
    except (KeyError, IndexError, TypeError):
        return out
    for meta, ctx in zip(uni, ctxs):
        if meta.get("isDelisted"):
            continue
        name = meta.get("name") or ""
        mark = fnum(ctx.get("markPx")) or fnum(ctx.get("oraclePx"))
        oi = fnum(ctx.get("openInterest"))
        out[name.upper()] = {"name": name, "funding": fnum(ctx.get("funding")),
                             "oi_usd": (oi * mark) if (oi is not None and mark) else None, "mark": mark}
    return out


def hl_lookup(hl: dict, symbol: str) -> Optional[dict]:
    s = (symbol or "").upper()
    if s in hl:
        return hl[s]
    if ("K" + s) in hl:                                       # kPEPE, kBONK: 1,000-unit contracts
        return hl["K" + s]
    return None


def fetch_fng() -> list:
    r = requests.get(FNG_URL, headers=UA, timeout=15)
    r.raise_for_status()
    return parse_fng(r.json())


def parse_fng(j: dict) -> list:
    out = []
    for d in (j.get("data") or []):
        v = fnum(d.get("value"))
        if v is None:
            continue
        try:
            day = dt.datetime.fromtimestamp(int(d.get("timestamp")), dt.timezone.utc).date().isoformat()
        except (TypeError, ValueError):
            day = ""
        out.append({"v": int(v), "label": d.get("value_classification") or "", "day": day})
    return out


# ----------------------------------------------------------------------------
# THE CRYPTO SCORE (transparent, every part explained)
# ----------------------------------------------------------------------------
def score_coin(c: dict, btc: Optional[dict], regime: dict) -> dict:
    """Returns {score, tier, read, coverage, parts:[...]}."""
    parts = {}
    p = fnum(c.get("price"))
    is_btc = (c.get("id") == "bitcoin")

    # Trend
    bits, notes = [], []
    ma20, ma50, ma200 = c.get("ma20"), c.get("ma50"), c.get("ma200")
    if p and ma200:
        bits.append((0.30, 1.0 if p > ma200 else 0.0))
        notes.append("Price is above its 200-day average" if p > ma200 else "Price is below its 200-day average")
        if ma50:
            bits.append((0.20, 1.0 if ma50 > ma200 else 0.0))
            notes.append("50-day average is above the 200-day" if ma50 > ma200 else "50-day average is below the 200-day")
    if p and ma50:
        bits.append((0.15, 1.0 if p > ma50 else 0.0))
        if not ma200:
            notes.append("Price is above its 50-day average" if p > ma50 else "Price is below its 50-day average")
    if p and ma20:
        bits.append((0.10, 1.0 if p > ma20 else 0.0))
    if c.get("ma50_slope") is not None:
        bits.append((0.10, 1.0 if c["ma50_slope"] > 0 else 0.0))
    if c.get("pos1y") is not None:
        bits.append((0.15, c["pos1y"]))
        notes.append(f"Sits {round(c['pos1y'] * 100)}% of the way up its 1-year range")
    if not bits and c.get("chg200") is not None:              # no history yet: CoinGecko's 200-day change
        bits.append((1.0, scale(c["chg200"], -0.5, 1.0)))
        notes.append(f"{pct(c['chg200'])} over 200 days (daily history still loading)")
    v = _wavg(bits)
    if v is not None:
        parts["trend"] = (v, notes)

    # Momentum
    m, m_notes = [], []
    c7, c30, r90 = c.get("chg7"), c.get("chg30"), c.get("ret90")
    if c30 is not None:
        m.append((0.5, scale(c30, -0.30, 0.50)))
        m_notes.append(f"{pct(c30)} over 30 days")
    if c7 is not None:
        m.append((0.3, scale(c7, -0.15, 0.25)))
        m_notes.append(f"{pct(c7)} over 7 days")
    if r90 is not None:
        m.append((0.2, scale(r90, -0.40, 0.80)))
        m_notes.append(f"{pct(r90)} over 90 days")
    v = _wavg(m)
    if v is not None:
        stretched = (c7 is not None and c7 > 0.40) or (c30 is not None and c30 > 1.0)
        if stretched:
            v *= 0.6
            m_notes.append("Stretched: a move this fast is often given back, so chasing it is risky")
        parts["momentum"] = (v, m_notes)

    # Strength vs Bitcoin (the benchmark itself is not scored here)
    if not is_btc and btc:
        s, s_notes = [], []
        if c30 is not None and btc.get("chg30") is not None:
            rel = (1 + c30) / (1 + btc["chg30"]) - 1
            s.append((0.6, scale(rel, -0.25, 0.25)))
            s_notes.append(f"{'Beat' if rel >= 0 else 'Lagged'} Bitcoin by {pct(abs(rel), 0, signed=False)} over 30 days")
        if r90 is not None and btc.get("ret90") is not None:
            rel = (1 + r90) / (1 + btc["ret90"]) - 1
            s.append((0.4, scale(rel, -0.40, 0.40)))
            s_notes.append(f"{'Beat' if rel >= 0 else 'Lagged'} Bitcoin by {pct(abs(rel), 0, signed=False)} over 90 days")
        v = _wavg(s)
        if v is not None:
            parts["strength"] = (v, s_notes)

    # Liquidity
    l, l_notes = [], []
    vol, mcap = fnum(c.get("vol24")), fnum(c.get("mcap"))
    if vol and vol > 0:
        l.append((0.45, scale(math.log10(vol), 7.0, 9.5)))      # $10M .. $3B a day
        l_notes.append(f"{money(vol)} traded in 24 hours")
    if mcap and mcap > 0:
        l.append((0.35, scale(math.log10(mcap), 8.7, 11.0)))    # $500M .. $100B
        l_notes.append(f"Market cap {money(mcap)}")
    if vol and mcap:
        turn = vol / mcap
        tv = scale(turn, 0.01, 0.08)
        if turn > 0.6:
            tv = 0.3
            l_notes.append(f"Daily volume is {pct(turn, 0, signed=False)} of market cap: unusually hot, watch for a pump")
        l.append((0.20, tv))
    v = _wavg(l)
    if v is not None:
        parts["liquidity"] = (v, l_notes)

    # Risk (higher = calmer)
    r, r_notes = [], []
    if c.get("vol30") is not None:
        r.append((0.6, scale(c["vol30"], 1.5, 0.4)))
        r_notes.append(f"Moves about {pct(c['vol30'] / math.sqrt(365), 1, signed=False)} on a typical day "
                       f"({pct(c['vol30'], 0, signed=False)} a year)")
    dd = c.get("dd1y")
    if dd is None and c.get("ath_chg") is not None:
        dd = c["ath_chg"]
    if dd is not None:
        r.append((0.4, scale(dd, -0.80, -0.05)))
        r_notes.append(f"{pct(abs(dd), 0, signed=False)} below its 1-year high" if c.get("dd1y") is not None
                       else f"{pct(abs(dd), 0, signed=False)} below its all-time high")
    v = _wavg(r)
    if v is not None:
        parts["risk"] = (v, r_notes)

    # Derivatives positioning (Hyperliquid perps)
    f = c.get("funding")
    if c.get("perp") and f is not None:
        fa = f * 24 * 365
        above50 = bool(p and ma50 and p > ma50)
        if fa <= -0.10:
            fv = 1.0 if above50 else 0.55
            fn = (f"Funding is negative ({pct(fa, 0)} a year): shorts are paying"
                  + (", fuel for a squeeze while the trend is up" if above50 else ", the crowd is betting on lower prices"))
        elif fa <= 0.15:
            fv = 0.8
            fn = f"Funding is calm ({pct(fa, 0)} a year): no crowd on either side"
        elif fa <= 0.50:
            fv = 0.8 - (fa - 0.15) / 0.35 * 0.5
            fn = f"Funding is warm ({pct(fa, 0)} a year): longs are paying up"
        else:
            fv = 0.1
            fn = f"Funding is hot ({pct(fa, 0)} a year): crowded longs, a flush is a real risk"
        pos, pos_notes = [(0.6, fv)], [fn]
        oc, c24 = c.get("oi_chg24"), c.get("chg24")
        if oc is not None and c24 is not None and abs(oc) >= 0.02:
            if oc > 0 and c24 >= 0:
                ov, on = 0.8, "Open interest rising with price: new money backing the move"
            elif oc > 0:
                ov, on = 0.35, "Open interest rising while price falls: shorts are pressing"
            elif c24 >= 0:
                ov, on = 0.6, "Open interest falling while price rises: shorts covering"
            else:
                ov, on = 0.3, "Open interest and price both falling: longs leaving"
            pos.append((0.4, ov))
            pos_notes.append(f"{on} ({pct(oc, 0)} in 24h)")
        parts["positioning"] = (_wavg(pos), pos_notes)

    present = {k: v for k, v in parts.items() if v[0] is not None}
    wsum = sum(WEIGHTS[k] for k in present)
    coverage = wsum / 100.0
    score = (sum(WEIGHTS[k] * v[0] for k, v in present.items()) / wsum * 100.0) if wsum else None
    out_parts = [{"key": k, "label": PART_LABELS[k], "weight": WEIGHTS[k],
                  "value": (round(present[k][0] * 100) if k in present else None),
                  "notes": (present[k][1] if k in present else
                            (["Bitcoin is the benchmark"] if (k == "strength" and is_btc) else
                             ["No perpetual futures market tracked for this coin"] if k == "positioning" else
                             ["No data yet"]))} for k in WEIGHTS]
    if score is None or coverage < 0.50:
        tier, read = "Building", "neut"
    else:
        tier = ("Top rated" if score >= 75 else "Strong" if score >= 62 else "Solid" if score >= 50
                else "Mixed" if score >= 38 else "Weak")
        below200 = bool(p and ma200 and p < ma200)
        if score >= 62 and not below200:
            read = "bull"
        elif score < 38 or (below200 and score < 50):
            read = "bear"
        else:
            read = "neut"
        if read == "bull" and regime.get("risk_off") and score < 75:
            read = "neut"                                       # Bitcoin under its 200-day: only the best keep it
    return {"score": (round(score, 1) if score is not None else None), "tier": tier, "read": read,
            "coverage": round(coverage, 2), "parts": out_parts}


def market_regime(btc: Optional[dict], fng: list) -> dict:
    out = {"risk_off": False, "label": "Unknown", "notes": []}
    if btc and btc.get("price") and btc.get("ma200"):
        above = btc["price"] > btc["ma200"]
        out["risk_off"] = not above
        out["btc_vs_200"] = btc["price"] / btc["ma200"] - 1
        out["label"] = "Risk-on" if above else "Risk-off"
        out["notes"].append(("Bitcoin is above its 200-day average, the backdrop supports long setups." if above else
                             "Bitcoin is below its 200-day average. Most coins follow it down, so only Top rated "
                             "coins keep a Strong setup read until that changes."))
    if fng:
        now = fng[0]
        out["fng"] = now["v"]
        out["fng_label"] = now["label"]
        out["fng_week"] = fng[7]["v"] if len(fng) > 7 else None
        if now["v"] >= 80:
            out["notes"].append(f"Fear & Greed at {now['v']} (extreme greed): crowds are usually late, size down.")
        elif now["v"] <= 20:
            out["notes"].append(f"Fear & Greed at {now['v']} (extreme fear): good setups are often found here, "
                                "but wait for the trend to confirm.")
    return out


def rescore(conn=None) -> int:
    own = conn is None
    conn = conn or db()
    coins = load_all(conn)
    btc = next((c for c in coins if c["id"] == "bitcoin"), None)
    try:
        fng = json.loads(meta_get("fng", "[]") or "[]")
    except ValueError:
        fng = []
    regime = market_regime(btc, fng)
    n = 0
    for c in coins:
        s = score_coin(c, btc, regime)
        save_fields(c["id"], {"score": s["score"], "tier": s["tier"], "read": s["read"],
                              "coverage": s["coverage"], "parts": s["parts"], "score_utc": iso()}, conn)
        n += 1
    conn.commit()
    if own:
        conn.close()
    meta_set("regime", regime)
    return n


# ----------------------------------------------------------------------------
# JOBS
# ----------------------------------------------------------------------------
def job_market(verbose: bool = True) -> int:
    if age_hours(meta_get("stable_ids_utc")) > 24 * 7:
        ids = fetch_stable_ids()
        if ids:
            meta_set("stable_ids", sorted(ids))
            meta_set("stable_ids_utc", iso())
    try:
        stable = set(json.loads(meta_get("stable_ids", "[]") or "[]"))
    except ValueError:
        stable = set()
    rows = fetch_markets()
    keep, seen_sym = [], set()
    for r in rows:
        if not r.get("id") or is_excluded(r, stable):
            continue
        keep.append(r)
        if len(keep) >= UNIVERSE_N:
            break
    if len(keep) < 10:
        raise RuntimeError(f"CoinGecko returned only {len(keep)} usable coins")
    try:
        hl = fetch_hyperliquid()
        hl_ok = True
    except Exception as e:
        hl, hl_ok = {}, False
        status_set("derivs", error=f"{e.__class__.__name__}: {str(e)[:120]}", at=iso())
    conn = db()
    ids = []
    now = iso()
    for r in keep:
        cid = r["id"]
        ids.append(cid)
        f = parse_market_row(r)
        f.update(active=1, market_utc=now)
        sym = f["symbol"]
        if hl_ok:
            # one perp per ticker: the biggest coin with that ticker gets it
            h = hl_lookup(hl, sym) if sym not in seen_sym else None
            seen_sym.add(sym)
            if h:
                old = conn.execute("SELECT oi_ring FROM coins WHERE id=?", (cid,)).fetchone()
                try:
                    ring = json.loads(old["oi_ring"]) if (old and old["oi_ring"]) else []
                except ValueError:
                    ring = []
                ring = [x for x in ring if age_hours(x[0]) < 30] + ([[now, h["oi_usd"]]] if h["oi_usd"] else [])
                ring = ring[-80:]
                past = [x for x in ring if 22 <= age_hours(x[0]) <= 30]
                oi_chg = (h["oi_usd"] / past[0][1] - 1) if (past and past[0][1] and h["oi_usd"]) else None
                f.update(perp=h["name"], funding=h["funding"], oi_usd=h["oi_usd"], oi_chg24=oi_chg,
                         oi_ring=ring, deriv_utc=now)
            else:
                f.update(perp=None, funding=None, oi_usd=None, oi_chg24=None)
        save_fields(cid, f, conn)
    if ids:
        conn.execute(f"UPDATE coins SET active=0 WHERE id NOT IN ({','.join('?' * len(ids))})", ids)
    conn.commit()
    conn.close()
    if hl_ok:
        status_set("derivs", at=now, error=None, perps=sum(1 for r in keep if hl_lookup(hl, (r.get("symbol") or ""))))
    try:
        fng = fetch_fng()
        if fng:
            meta_set("fng", fng)
            status_set("mood", at=now, error=None, value=fng[0]["v"])
    except Exception as e:
        status_set("mood", error=f"{e.__class__.__name__}: {str(e)[:120]}", at=now)
    status_set("market", at=now, error=None, coins=len(ids))
    if verbose:
        print(f"  [crypto] market: {len(ids)} coins, {'perps ok' if hl_ok else 'perps failed'}")
    return len(ids)


def job_history(limit: Optional[int] = None, verbose: bool = True, stop: Optional[threading.Event] = None) -> int:
    """Refresh daily history for coins whose copy is older than HIST_MAX_AGE_H, biggest first."""
    conn = db()
    rows = conn.execute("SELECT id, price, hist_utc FROM coins WHERE active=1 ORDER BY mcap_rank").fetchall()
    conn.close()
    todo = [r for r in rows if age_hours(r["hist_utc"] or "") > HIST_MAX_AGE_H]
    if limit:
        todo = todo[:limit]
    done = 0
    for r in todo:
        if stop is not None and stop.is_set():
            break
        try:
            hist = fetch_history(r["id"])
        except RateLimited:
            status_set("history", at=iso(), error="CoinGecko rate limit, resuming next pass", done=done)
            if verbose:
                print("  [crypto] history: rate limited, will resume next pass")
            break
        except Exception as e:
            status_set("history", at=iso(), error=f"{r['id']}: {e.__class__.__name__}")
            time.sleep(HIST_GAP)
            continue
        if hist:
            st = history_stats(hist, r["price"])
            save_fields(r["id"], dict(st, hist=[[h[0], round(h[1], 8)] for h in hist[-365:]], hist_utc=iso()))
            done += 1
        time.sleep(HIST_GAP)
    status_set("history", at=iso(), error=None, done=done, waiting=max(0, len(todo) - done))
    if verbose:
        print(f"  [crypto] history: {done} of {len(todo)} coins refreshed")
    return done


def take_snapshot(force: bool = False) -> int:
    """Once a UTC day, save today's ranking so it can be checked later."""
    day = utcnow().date().isoformat()
    if not force and meta_get("snap_day") == day:
        return 0
    coins = [c for c in load_all() if c.get("score") is not None and c.get("tier") != "Building" and c.get("price")]
    if len(coins) < 10 or age_hours(max((c.get("market_utc") or "") for c in coins)) > 2:
        return 0
    coins.sort(key=lambda c: -c["score"])
    conn = db()
    for i, c in enumerate(coins, 1):
        conn.execute("INSERT OR REPLACE INTO snaps(day, id, symbol, rank, score, tier, read, price) VALUES(?,?,?,?,?,?,?,?)",
                     (day, c["id"], c["symbol"], i, c["score"], c["tier"], c["read"], c["price"]))
    conn.commit()
    conn.close()
    meta_set("snap_day", day)
    return len(coins)


# ----------------------------------------------------------------------------
# TRACK RECORD (the honest part: what the ranking actually did afterwards)
# ----------------------------------------------------------------------------
def _group_stats(rets: list, btc_rets: list) -> dict:
    if not rets:
        return {"n": 0}
    beat = sum(1 for r, b in zip(rets, btc_rets) if b is not None and r > b)
    nb = sum(1 for b in btc_rets if b is not None)
    return {"n": len(rets), "avg": round(sum(rets) / len(rets), 4), "median": round(statistics.median(rets), 4),
            "up": round(sum(1 for r in rets if r > 0) / len(rets), 3),
            "beat_btc": (round(beat / nb, 3) if nb else None)}


def track_record(conn=None) -> dict:
    """For each saved day D and each horizon h, compare prices on D and D+h."""
    own = conn is None
    conn = conn or db()
    rows = conn.execute("SELECT day, id, rank, score, read, price FROM snaps").fetchall()
    if own:
        conn.close()
    by_day = {}
    for r in rows:
        by_day.setdefault(r["day"], {})[r["id"]] = dict(r)
    days = sorted(by_day)
    out = {"since": days[0] if days else None, "days_saved": len(days), "horizons": []}
    for h in HORIZONS:
        groups = {"strong": ([], []), "top10": ([], []), "weak": ([], []), "all": ([], [])}
        btc_series, windows = [], 0
        for d in days:
            end = (dt.date.fromisoformat(d) + dt.timedelta(days=h)).isoformat()
            if end not in by_day:
                continue
            a, b = by_day[d], by_day[end]
            btc_r = (b["bitcoin"]["price"] / a["bitcoin"]["price"] - 1) if ("bitcoin" in a and "bitcoin" in b) else None
            windows += 1
            if btc_r is not None:
                btc_series.append(btc_r)
            for cid, s in a.items():
                if cid not in b or not s["price"]:
                    continue
                ret = b[cid]["price"] / s["price"] - 1
                keys = ["all"]
                if s["read"] == "bull":
                    keys.append("strong")
                if s["read"] == "bear":
                    keys.append("weak")
                if s["rank"] and s["rank"] <= 10:
                    keys.append("top10")
                for k in keys:
                    groups[k][0].append(ret)
                    groups[k][1].append(btc_r)
        out["horizons"].append({
            "days": h, "windows": windows,
            "btc": ({"n": len(btc_series), "avg": round(sum(btc_series) / len(btc_series), 4),
                     "median": round(statistics.median(btc_series), 4)} if btc_series else {"n": 0}),
            "strong": _group_stats(*groups["strong"]), "top10": _group_stats(*groups["top10"]),
            "weak": _group_stats(*groups["weak"]), "all": _group_stats(*groups["all"]),
        })
    out["note"] = ("Every day at the first pass after midnight UTC the board saves its ranking. After 7 and 30 days "
                   "it compares those saved prices with the prices on the later saved day. Windows overlap (a new "
                   "one starts each day), so early numbers move a lot. Trading fees and slippage are not included.")
    return out


# ----------------------------------------------------------------------------
# KORVUS NEWS (display only)
# ----------------------------------------------------------------------------
TAGGED = {"BTC", "ETH", "SOL", "XRP"}                     # coins the news read can tag directly
AMBIGUOUS = {"ONE", "NEAR", "LINK", "DOT", "GAS", "HOT", "SUN", "ICP", "OM", "S", "IP", "TRUMP", "JUP", "PUMP"}


def korvus_news(c: dict, hours: int = 72, limit: int = 8) -> list:
    if not os.path.exists(KORVUS_DB):
        return []
    name, sym = (c.get("name") or "").strip(), (c.get("symbol") or "").upper()
    pats = []
    if len(name) >= 4:
        pats.append(re.escape(name))
    if len(sym) >= 3 and sym not in AMBIGUOUS:
        pats.append(r"\$?" + re.escape(sym))
    elif sym:
        pats.append(r"\$" + re.escape(sym))
    if not pats:
        return []
    rx = re.compile(r"(?<![A-Za-z0-9])(" + "|".join(pats) + r")(?![A-Za-z0-9])", re.I if len(name) >= 4 else 0)
    since = iso(utcnow() - dt.timedelta(hours=hours))
    out = []
    try:
        con = sqlite3.connect(f"file:{KORVUS_DB}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        like = f"%{name}%" if len(name) >= 4 else f"%{sym}%"
        tag = f'%"{sym}"%' if sym in TAGGED else "-"          # "-" matches no instruments list
        rows = con.execute("""SELECT created_at, source_name, url, headline, title, summary, direction, impact, instruments
                              FROM items WHERE processed=1 AND COALESCE(noise,0)=0 AND created_at>=?
                              AND (headline LIKE ? OR title LIKE ? OR instruments LIKE ?)
                              ORDER BY created_at DESC LIMIT 60""", (since, like, like, tag)).fetchall()
        con.close()
    except Exception:
        return []
    for r in rows:
        text = f"{r['headline'] or ''} {r['title'] or ''}"
        tagged = sym in TAGGED and f'"{sym}"' in (r["instruments"] or "")
        if not (rx.search(text) or tagged):
            continue
        out.append({"at": r["created_at"], "src": r["source_name"] or "Korvus", "title": r["title"] or r["headline"],
                    "summary": r["summary"] or "", "dir": r["direction"] or "neut", "impact": r["impact"] or "low",
                    "url": r["url"] or ""})
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------
# SERVICE
# ----------------------------------------------------------------------------
def tick(verbose: bool = True, stop: Optional[threading.Event] = None):
    job_market(verbose)
    rescore()
    take_snapshot()
    job_history(verbose=verbose, stop=stop)
    rescore()
    take_snapshot()


def start(stop: threading.Event) -> Optional[threading.Thread]:
    """Run the crawler as a background thread of another service (the Compass)."""
    if not ENABLED:
        print("  [crypto] off (CRYPTO_ENABLED=0)")
        return None
    db_init()

    def run():
        print(f"  [crypto] crawler started: top {UNIVERSE_N} coins, market every {MARKET_SECONDS}s, "
              f"CoinGecko {'demo key' if CG_KEY else 'keyless'}")
        while not stop.is_set():
            try:
                meta_set("heartbeat", iso())
                tick(verbose=True, stop=stop)
            except Exception as e:
                print(f"  [crypto] tick error: {e}")
                try:
                    status_set("system", error=f"{e.__class__.__name__}: {str(e)[:160]}", at=iso())
                except Exception:
                    pass
            stop.wait(MARKET_SECONDS)
    t = threading.Thread(target=run, name="crypto", daemon=True)
    t.start()
    return t


# ----------------------------------------------------------------------------
# READ API (the web server calls these; read-only, never touches a provider)
# ----------------------------------------------------------------------------
def _ro():
    if not os.path.exists(DB_PATH):
        return None
    c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _meta_ro(c, k, default=None):
    r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    if not r:
        return default
    try:
        return json.loads(r["v"])
    except ValueError:
        return r["v"]


def api_list() -> dict:
    c = _ro()
    base = {"coins": [], "weights": WEIGHTS, "labels": PART_LABELS, "reads": READ_LABELS, "disclaimer": DISCLAIMER}
    if not c:
        return dict(base, building=True, status={}, regime={}, record=None)
    rows = [row_to_dict(r) for r in c.execute("SELECT * FROM coins WHERE active=1").fetchall()]
    status = {}
    for r in c.execute("SELECT k, v FROM meta WHERE k LIKE 'status:%'"):
        try:
            status[r["k"][7:]] = json.loads(r["v"])
        except ValueError:
            pass
    regime = _meta_ro(c, "regime", {}) or {}
    fng = _meta_ro(c, "fng", []) or []
    rec = track_record(c)
    c.close()
    out = []
    for s in rows:
        out.append({
            "id": s["id"], "s": s["symbol"], "n": s["name"], "img": s.get("image") or "", "mr": s.get("mcap_rank"),
            "p": s["price"], "d1": s["chg24"], "d7": s["chg7"], "d30": s["chg30"], "r90": s.get("ret90"),
            "r1y": s.get("chg1y"), "mc": s["mcap"], "v24": s["vol24"], "vo": s.get("vol30"), "dd": s.get("dd1y"),
            "fa": (s["funding"] * 24 * 365) if s.get("funding") is not None else None, "perp": bool(s.get("perp")),
            "oi": s.get("oi_usd"), "sp_": s.get("spark") or [],
            "sc": s["score"], "ti": s["tier"], "rd": s["read"], "cov": s["coverage"],
            "pt": {p["key"]: p["value"] for p in (s.get("parts") or [])},
            "pd": s.get("market_utc"),
        })
    asof = max((x["pd"] or "" for x in out), default="")
    return dict(base, coins=out, status=status, regime=regime, fng=fng[:31], record=rec, asof=asof,
                building=not any(x["sc"] is not None for x in out))


def api_coin(cid: str) -> Optional[dict]:
    cid = re.sub(r"[^a-z0-9\-]", "", (cid or "").lower())
    c = _ro()
    if not c or not cid:
        return None
    r = c.execute("SELECT * FROM coins WHERE id=?", (cid,)).fetchone()
    if not r:
        c.close()
        return None
    s = row_to_dict(r)
    snaps = [dict(x) for x in c.execute("SELECT day, rank, score, read, price FROM snaps WHERE id=? ORDER BY day DESC LIMIT 60",
                                        (cid,)).fetchall()]
    regime = _meta_ro(c, "regime", {}) or {}
    c.close()
    s.pop("oi_ring", None)
    s["funding_annual"] = (s["funding"] * 24 * 365) if s.get("funding") is not None else None
    s["news"] = korvus_news(s)
    s["history_scores"] = snaps
    s["regime"] = regime
    s["link"] = f"https://www.coingecko.com/en/coins/{cid}"
    s["read_label"] = READ_LABELS.get(s.get("read") or "neut")
    s["disclaimer"] = DISCLAIMER
    s["weights"] = WEIGHTS
    return s


def api_record() -> dict:
    c = _ro()
    if not c:
        return {"since": None, "days_saved": 0, "horizons": []}
    out = track_record(c)
    c.close()
    return out


def admin_status() -> dict:
    c = _ro()
    if not c:
        return {"enabled": ENABLED, "built": False}
    n = c.execute("SELECT COUNT(*) n, SUM(score IS NOT NULL) s, SUM(hist_utc IS NOT NULL) h, SUM(perp IS NOT NULL) p "
                  "FROM coins WHERE active=1").fetchone()
    hb = _meta_ro(c, "heartbeat", "")
    c.close()
    return {"enabled": ENABLED, "built": True, "heartbeat": hb, "alive": age_hours(hb or "") < 0.5,
            "coins": n["n"], "scored": n["s"] or 0, "with_history": n["h"] or 0, "with_perp": n["p"] or 0}


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def print_board(n: int = 20):
    coins = [x for x in load_all() if x.get("score") is not None]
    coins.sort(key=lambda x: -x["score"])
    for i, x in enumerate(coins[:n], 1):
        print(f"{i:>3}. {x['symbol']:<8} {x['score']:>5.1f}  {x['tier']:<10} {READ_LABELS.get(x['read'], ''):<13} "
              f"30d {pct(x.get('chg30')):>6}  funding {pct((x.get('funding') or 0) * 8760) if x.get('perp') else 'n/a':>6}")


def main():
    ap = argparse.ArgumentParser(description="Korvus Crypto Compass crawler")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--limit", type=int, help="history for at most N coins on --once")
    ap.add_argument("--top", type=int, nargs="?", const=20)
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--loop", action="store_true")
    a = ap.parse_args()
    db_init()
    if a.once:
        job_market()
        rescore()
        job_history(limit=a.limit)
        rescore()
        print(f"  [crypto] snapshot: {take_snapshot()} coins saved")
        print_board(20)
    elif a.top:
        print_board(a.top)
    elif a.record:
        print(json.dumps(api_record(), indent=2))
    elif a.loop:
        stop = threading.Event()
        start(stop)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            stop.set()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
