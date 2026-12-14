"""
korvus_prefilter.py  (draft, not live)

Two jobs, both plain code, no model calls:

1. GATE. Decide which new items are worth a model call at all. Duplicates,
   social chatter, and headlines with no market words never reach Claude.
2. RULE SCORER. Give every item that skips the model (or every item, when the
   API has no credit) a keyword-based score in the exact shape that
   save_score() in korvus_engine.py already writes. The terminal keeps
   showing scored news even on a day with zero credit.

How it plugs in (see INTEGRATION.md beside this file):
    from korvus_prefilter import Gate, rule_score, is_credit_error
    gate = Gate(daily_llm_cap=int(os.getenv("KORVUS_LLM_DAILY_CAP", "150")))
    ok, why = gate.should_call_model(item)
    result = score_with_claude(client, item) if ok else rule_score(item)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from difflib import SequenceMatcher

# ---------------------------------------------------------------------------
# word lists: edit freely, they are the whole "brain" of the rule scorer
# ---------------------------------------------------------------------------
HIGH_WORDS = [
    "fomc", "fed decision", "rate decision", "rate hike", "rate cut", "powell",
    "cpi", "core pce", "pce", "nonfarm", "payrolls", "jobs report", "gdp",
    "emergency", "default", "downgrade", "war", "invasion", "missile", "sanction",
    "tariff", "shutdown", "circuit breaker", "halted", "bank failure", "bankruptcy",
]
MED_WORDS = [
    "ppi", "retail sales", "ism", "pmi", "jobless claims", "consumer sentiment",
    "housing starts", "durable goods", "treasury auction", "yields", "10-year",
    "earnings", "guidance", "revenue", "beats", "misses", "buyback", "merger",
    "acquisition", "opec", "crude inventories", "eia", "ecb", "boj", "boe",
    "fed speaker", "minutes", "8-k", "sec charges", "probe", "antitrust",
    "join nasdaq", "joins nasdaq", "join s&p", "joins s&p", "added to the s&p", "index rebalance",
]
BULL_WORDS = ["beats", "surge", "soar", "rally", "jump", "rise", "gains", "record high",
              "raises guidance", "upgrade", "cut rates", "rate cut", "cooler", "eases", "stimulus",
              "approval", "deal reached", "ceasefire"]
BEAR_WORDS = ["misses", "plunge", "slump", "tumble", "fall", "drop", "selloff", "sell-off",
              "cuts guidance", "downgrade", "hike", "hotter", "recession", "layoffs", "default",
              "war", "sanction", "tariff", "probe", "bankruptcy", "halted", "shutdown"]

# instrument map: a word in the text -> the Korvus symbols it touches
INSTRUMENT_WORDS = {
    ("nasdaq", "tech", "nvidia", "apple", "microsoft", "amazon", "meta", "alphabet",
     "google", "tesla", "semiconductor", "chips", "ai"): ["MNQ", "NQ"],
    ("s&p", "s&p 500", "spx", "stocks", "wall street", "equities", "fed", "fomc",
     "cpi", "payrolls", "gdp", "pce", "powell", "interest rate"): ["MES", "ES"],
    ("dow", "industrials", "boeing", "caterpillar"): ["MYM", "YM"],
    ("russell", "small cap", "small-cap", "regional bank"): ["M2K", "RTY"],
    ("crude", "oil", "opec", "brent", "wti", "eia"): ["CL"],
    ("gold", "bullion"): ["GC"],
    ("treasury", "yield", "bond", "10-year", "2-year"): ["ZN"],
    ("yen", "boj", "japan"): ["6J"],
    ("dollar", "dxy"): ["DX"],
    ("vix", "volatility"): ["VX"],
    ("bitcoin", "btc", "crypto", "cryptocurrency", "cryptocurrencies", "stablecoin", "stablecoins",
     "coinbase", "binance", "microstrategy", "spot bitcoin etf", "bitcoin etf"): ["BTC"],
    ("ethereum", "ether", "eth", "ether etf"): ["ETH"],
    ("solana",): ["SOL"],
    ("xrp", "ripple"): ["XRP"],
}

# crypto desk: the words that make a story a crypto story, the extra words that
# make one worth a read, and the junk (promos, price-prediction bait) to hide
CRYPTO_WORDS = ["bitcoin", "btc", "ethereum", "ether", "eth", "crypto", "cryptocurrency", "cryptocurrencies",
                "stablecoin", "stablecoins", "solana", "xrp", "ripple", "coinbase", "binance", "blockchain",
                "defi", "altcoin", "altcoins", "memecoin", "microstrategy", "satoshi"]
CRYPTO_MED_WORDS = ["etf", "etfs", "inflows", "outflows", "hack", "hacked", "exploit", "liquidation", "liquidations",
                    "halving", "regulation", "regulators", "lawsuit", "approval", "approves", "approved", "ban",
                    "all-time high", "record high", "treasury", "reserve", "custody", "listing", "delisting",
                    "stablecoin bill", "market structure", "sec", "cftc", "whale", "sell-off", "selloff",
                    "crash", "rally", "surge", "plunge", "tumbles", "soars"]
CRYPTO_JUNK = ["price prediction", "price predictions", "could 100x", "100x", "1000x", "presale", "pre-sale",
               "best crypto to buy", "crypto to buy", "coins to buy", "next big", "sponsored", "airdrop",
               "giveaway", "how to buy", "millionaire"]
CRYPTO_INST = {"BTC", "ETH", "SOL", "XRP", "MBT", "MET"}
CRYPTO_LLM_CAP = int(os.getenv("KORVUS_CRYPTO_LLM_CAP", "30"))   # model reads a day for crypto stories

MARKET_WORDS = set(w for words in INSTRUMENT_WORDS for w in words) | set(HIGH_WORDS) | set(MED_WORDS)


def is_crypto(item: dict) -> bool:
    """A story from a crypto desk, or one whose headline is about crypto."""
    if (item.get("category") or "") == "crypto":
        return True
    return bool(_hits(_norm(item.get("headline") or ""), CRYPTO_WORDS))


def is_crypto_junk(item: dict) -> bool:
    return bool(_hits(_norm(f"{item.get('headline','')} {item.get('raw_text','')}"), CRYPTO_JUNK))

LOW_SIGNAL_SOURCES = {"reddit", "x"}          # social items: rule-scored only, unless they hit a HIGH word
DUP_WINDOW_HOURS = 6                           # same story seen within this window -> skip
DUP_SIMILARITY = 0.82                          # headline similarity that counts as the same story


def _norm(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[^a-z0-9&%$\- ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _hits(text: str, words) -> list:
    """Whole-word matches only, so "war" never fires on "warning"."""
    return [w for w in words if re.search(r"(?<![a-z0-9])" + re.escape(w.strip()) + r"(?![a-z0-9])", text)]


def is_credit_error(err: Exception | str) -> bool:
    """True when the API refused for money, so the caller should stop trying today."""
    m = str(err).lower()
    return "credit balance is too low" in m or "billing" in m or "insufficient" in m


class Gate:
    """Keeps a small memory of recent headlines and today's model calls."""

    def __init__(self, daily_llm_cap: int = 150, state_path: str | None = None,
                 crown_cap: int = 0, crown_first: bool = False, crown_all: bool = False):
        self.daily_llm_cap = daily_llm_cap
        self.crown_all = crown_all          # KORVUS_SCORER=crown_all: Crown reads every story
        self.crown_cap = crown_cap          # free-model reads a day through OpenRouter (0 = off)
        self.crown_first = crown_first      # KORVUS_SCORER=crown: use Crown before Claude
        self.state_path = state_path or os.getenv("KORVUS_GATE_STATE", "korvus_gate_state.json")
        self.state = self._load()
        self.out_of_credit_until = None

    # ---- state on disk so a restart keeps the day's count ----
    def _load(self) -> dict:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"day": "", "calls": 0, "recent": []}

    def _save(self):
        try:
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
        except Exception:
            pass  # the gate never takes the engine down

    def _roll_day(self):
        today = dt.datetime.now(dt.timezone.utc).astimezone(
            dt.timezone(dt.timedelta(hours=-5))).strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state = {"day": today, "calls": 0, "crown_calls": 0, "crypto_calls": 0,
                          "recent": self.state.get("recent", [])}
            self.out_of_credit_until = None

    def mark_out_of_credit(self):
        """Call this when the API says the balance is too low: no more model calls today."""
        self.out_of_credit_until = self.state.get("day")

    def is_duplicate(self, headline: str) -> bool:
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        h = _norm(headline)
        keep = [r for r in self.state.get("recent", []) if now - r[1] < DUP_WINDOW_HOURS * 3600]
        dup = any(SequenceMatcher(None, h, r[0]).ratio() >= DUP_SIMILARITY for r in keep)
        keep.append([h, now])
        self.state["recent"] = keep[-400:]
        return dup

    def should_call_model(self, item: dict) -> tuple[bool, str]:
        """(True, reason) when this item deserves a model read. A reason that
        starts with "crown" means read it with the free OpenRouter model."""
        self._roll_day()
        text = _norm(f"{item.get('headline','')} {item.get('raw_text','')}")
        source = (item.get("source") or "").lower()
        try:
            if self.is_duplicate(item.get("headline", "")):
                return False, "duplicate story"
            high = _hits(text, HIGH_WORDS)
            crypto = is_crypto(item)
            if crypto and is_crypto_junk(item):
                return False, "crypto promo or price-prediction bait"
            if self.crown_all:
                # every story goes to Crown, up to the day's cap; past it, rules.
                # crypto still keeps to its own budget so it can't use up the day's reads
                if crypto and not high and self.state.get("crypto_calls", 0) >= CRYPTO_LLM_CAP:
                    return False, "crypto daily model cap reached"
                crown_used = self.state.get("crown_calls", 0)
                if self.crown_cap > 0 and crown_used < self.crown_cap:
                    self.state["crown_calls"] = crown_used + 1
                    if crypto:
                        self.state["crypto_calls"] = self.state.get("crypto_calls", 0) + 1
                    return True, "crown " + ("high" if high else "all")
                return False, "daily Crown cap reached"
            if source in LOW_SIGNAL_SOURCES and not high:
                return False, "social item without a high-impact word"
            if not _hits(text, MARKET_WORDS):
                return False, "no market words"
            if not high and not _hits(text, MED_WORDS) and not (crypto and _hits(text, CRYPTO_MED_WORDS)):
                return False, "low impact by keywords"
            # crypto has its own small daily budget so it never starves the index desk
            if crypto and not high and self.state.get("crypto_calls", 0) >= CRYPTO_LLM_CAP:
                return False, "crypto daily model cap reached"
            level = "high" if high else "med"
            claude_ok = (self.out_of_credit_until != self.state.get("day")
                         and self.state.get("calls", 0) < self.daily_llm_cap)
            crown_used = self.state.get("crown_calls", 0)
            # keep the last 40% of the free reads for high-impact stories
            crown_ok = self.crown_cap > 0 and (
                crown_used < self.crown_cap * 0.6 or (high and crown_used < self.crown_cap))
            if claude_ok and not (self.crown_first and crown_ok):
                self.state["calls"] = self.state.get("calls", 0) + 1
                if crypto:
                    self.state["crypto_calls"] = self.state.get("crypto_calls", 0) + 1
                return True, level
            if crown_ok:
                self.state["crown_calls"] = crown_used + 1
                if crypto:
                    self.state["crypto_calls"] = self.state.get("crypto_calls", 0) + 1
                return True, f"crown {level}"
            return False, "no credit today" if not claude_ok else "daily model cap reached"
        finally:
            self._save()

    def crown_backup(self, item: dict) -> bool:
        """After a failed Claude read: may this item use a free Crown read instead?"""
        self._roll_day()
        used = self.state.get("crown_calls", 0)
        if self.crown_cap <= 0 or used >= self.crown_cap:
            return False
        self.state["crown_calls"] = used + 1
        self._save()
        return True


# words that undo a scare word just before it: "avoided a shutdown", "averts default"
NEGATORS = ["avoid", "avoids", "avoided", "avert", "averts", "averted", "end", "ends", "ended",
            "ending", "lift", "lifts", "lifted", "delay", "delays", "delayed", "pause", "pauses",
            "paused", "suspend", "suspends", "suspended", "no", "without", "eases", "eased", "rules out"]

# member-facing desk notes by story type (first match wins):
# (words, what it is, how it reaches futures, base rate, what to watch)
CONTEXT = [
    (["shutdown", "default", "debt ceiling", "budget", "spending bill", "stopgap"],
     "This is a US fiscal policy story, broad macro rather than a single company.",
     "It reaches ES and NQ through risk appetite and, if a lapse drags on, through delayed economic data and Treasury yields.",
     "Funding deadlines usually move index futures only briefly; past shutdowns did little lasting damage to the S&P 500, and a deal tends to remove a small risk discount.",
     "Watch the funding deadline date, Treasury yields and the VIX for confirmation."),
    (["fomc", "fed decision", "rate decision", "rate hike", "rate cut", "powell", "fed speaker", "minutes", "fed"],
     "This is a Federal Reserve story, the top tier of macro drivers for index futures.",
     "It works through rate expectations: lower expected rates tend to lift long-duration tech and the Nasdaq most, higher expected rates do the reverse.",
     "Fed decisions and Powell remarks are among the most reliable movers of ES and NQ, with the biggest moves around the statement and press conference.",
     "Watch the 2-year Treasury yield, fed funds futures pricing and the dollar index to confirm the read."),
    (["cpi", "core pce", "pce", "ppi", "nonfarm", "payrolls", "jobs report", "gdp", "retail sales", "ism", "pmi",
      "jobless claims", "consumer sentiment", "housing starts", "durable goods"],
     "This is a US economic data story.",
     "Data moves futures through the gap between the actual number and the forecast, which shifts rate expectations within minutes of the release.",
     "CPI and payrolls are the data releases most likely to move ES and NQ sharply; second-tier data usually moves them far less.",
     "Watch the actual versus consensus figure, the 2-year yield and whether the first move holds past the first 15 minutes."),
    (["tariff", "sanction", "war", "invasion", "missile", "ceasefire"],
     "This is a trade or geopolitical story.",
     "It reaches index futures through risk sentiment and through oil, the dollar and supply-chain costs.",
     "Broad tariffs and military escalation have produced some of the sharpest index futures selloffs; narrow or expected measures often fade quickly.",
     "Watch crude oil, gold and the VIX, which often react before equity futures."),
    (["opec", "crude", "oil", "eia", "brent", "wti"],
     "This is an energy market story.",
     "Oil reaches index futures through inflation expectations, energy stock weight and consumer spending.",
     "Routine inventory and OPEC headlines rarely move ES and NQ much unless crude itself moves several percent.",
     "Watch the size of the crude move and whether energy stocks lead or lag."),
    (["earnings", "guidance", "revenue", "beats", "misses", "buyback", "merger", "acquisition"],
     "This is a company-level story.",
     "It reaches index futures mainly through index weight: only the largest names, like the megacap tech stocks, move the Nasdaq and S&P on their own.",
     "Single-company news outside the largest names is usually low impact for broad index futures.",
     "Watch the stock's move after hours or premarket and whether peers move with it."),
    (["yields", "10-year", "treasury auction", "treasury", "bond"],
     "This is a rates market story.",
     "Treasury yields set the discount rate for stocks: rising yields tend to weigh on growth stocks and the Nasdaq, falling yields tend to help them.",
     "Fast moves in the 10-year yield are a common driver of NQ underperforming or outperforming ES.",
     "Watch the 10-year and 2-year yields and the auction results if one is due."),
]
CRYPTO_NOTE = (
    "This is a crypto market story.",
    "Crypto reaches index futures mostly through risk appetite: Bitcoin often trades like a high-beta Nasdaq stock, "
    "and big crypto moves show up first in crypto-linked shares like Coinbase and Strategy.",
    "Most crypto headlines move Bitcoin and Ether without moving ES or NQ; spot ETF decisions, large exchange "
    "failures and US crypto laws are the kind that can spill over.",
    "Watch Bitcoin's price and spot ETF flows, and whether NQ moves with it or ignores it.")
DIR_WORDS = {"bull": "leans bullish", "bear": "leans bearish", "neut": "has no clear direction yet"}
MACRO_DEFAULT = ["ES", "NQ"]  # broad macro headlines touch both index futures


def _negated(text: str, word: str) -> bool:
    for neg in NEGATORS:
        if re.search(rf"\b{re.escape(neg)}\b(?:\s+\w+){{0,3}}?\s+{re.escape(word)}\b", text):
            return True
    return False


def _first_sentence(t: str, limit: int = 220) -> str:
    t = re.sub(r"\s+", " ", (t or "")).strip()
    if not t:
        return ""
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    out = (m.group(1) if m else t)
    return out if len(out) <= limit else out[: limit - 1].rsplit(" ", 1)[0] + "."


def rule_score(item: dict) -> dict:
    """A keyword score in the same shape score_with_claude() returns."""
    headline = (item.get("headline") or "").strip()
    raw = (item.get("raw_text") or "").strip()
    text = _norm(f"{headline} {raw}")
    high = [w for w in _hits(text, HIGH_WORDS) if not _negated(text, w)]
    med = _hits(text, MED_WORDS)
    calmed = [w for w in _hits(text, HIGH_WORDS) if _negated(text, w)]
    bear_hits = _hits(text, BEAR_WORDS)
    bear = len([w for w in bear_hits if not _negated(text, w)])
    bull = len(_hits(text, BULL_WORDS)) + len([w for w in bear_hits if _negated(text, w)])
    # a scare that was avoided is still news, but not a high-impact one
    crypto = is_crypto(item)
    crypto_med = crypto and bool(_hits(text, CRYPTO_MED_WORDS))
    impact = "high" if high else "med" if (med or calmed or crypto_med) else "low"
    direction = "bull" if bull > bear else "bear" if bear > bull else "neut"
    instruments = []
    for words, syms in INSTRUMENT_WORDS.items():
        if _hits(text, words):
            for s in syms:
                if s not in instruments:
                    instruments.append(s)
    if high or calmed:  # broad macro news touches both index futures
        for sym in reversed(MACRO_DEFAULT):
            if sym not in instruments:
                instruments.insert(0, sym)
    noise = (impact == "low" and not instruments) or (crypto and is_crypto_junk(item))
    confidence = 35 if impact == "high" else 25 if impact == "med" else 10

    note = None
    if crypto and not high:
        note = list(CRYPTO_NOTE)
    for words, *parts in ([] if note else CONTEXT):
        if _hits(text, words):
            note = parts
            break
    lead = _first_sentence(raw) if raw and _norm(raw)[:60] != _norm(headline)[:60] else ""
    summary = lead or headline[:220]
    roots = []
    for sym in instruments:
        r = sym[1:] if sym in ("MES", "MNQ", "MYM", "M2K") else sym
        if r not in roots:
            roots.append(r)
    sides = " and ".join(roots[:2]) if roots else "index futures"
    read = f"Korvus read: {impact} impact, {DIR_WORDS[direction]} for {sides}."
    if note:
        what, how, base, watch = note
        impact_desc = " ".join([what, how, base, read, watch])
    else:
        watch = ""
        impact_desc = f"{read} No clear macro channel to index futures was found in this story."
    return {
        "summary": summary,
        "article_summary": "",
        "impact_desc": impact_desc,
        "impact": impact,
        "direction": direction,
        "instruments": instruments[:3],
        "confidence": confidence,
        "noise": noise,
        "title": headline[:120],
        "company": "",
        "facts": [],
        "key_points": [],
        "watch": watch,
        "scorer": "rules",
    }


def rescore_rule_rows(db_path: str) -> int:
    """Rewrite items an older rule scorer already saved, so the site shows the
    new wording. Only touches rows whose analysis starts with 'Rule read'."""
    import json, sqlite3
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, headline, raw_text FROM items WHERE impact_desc LIKE 'Rule read (no model)%' "
                        "OR impact_desc LIKE '%Korvus quick read:%'").fetchall()
    for r in rows:
        res = rule_score(dict(r))
        conn.execute(
            "UPDATE items SET summary=?, impact_desc=?, impact=?, direction=?, instruments=?, confidence=?, noise=?, watch=? WHERE id=?",
            (res["summary"], res["impact_desc"], res["impact"], res["direction"], json.dumps(res["instruments"]),
             res["confidence"], 1 if res["noise"] else 0, res["watch"], r["id"]),
        )
    conn.commit()
    return len(rows)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "--fix-old":
        print(f"rewrote {rescore_rule_rows(sys.argv[2])} rule-scored items")
        raise SystemExit
    # quick self test: python3 korvus_prefilter.py
    g = Gate(daily_llm_cap=2, state_path="/tmp/korvus_gate_test.json")
    samples = [
        {"source": "wire", "headline": "Powell signals rate cut at next FOMC meeting", "raw_text": ""},
        {"source": "wire", "headline": "Powell signals a rate cut at the next FOMC meeting", "raw_text": ""},
        {"source": "reddit", "headline": "My NQ trade today lol", "raw_text": ""},
        {"source": "wire", "headline": "Nvidia beats earnings, raises guidance", "raw_text": ""},
        {"source": "wire", "headline": "Local bakery opens second shop", "raw_text": ""},
    ]
    for s in samples:
        ok, why = g.should_call_model(s)
        r = rule_score(s)
        print(f"{'MODEL' if ok else 'rules':5} | {why:38} | {r['impact']:4} {r['direction']:4} {r['instruments']} | {s['headline']}")
