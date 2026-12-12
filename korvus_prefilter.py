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
}
MARKET_WORDS = set(w for words in INSTRUMENT_WORDS for w in words) | set(HIGH_WORDS) | set(MED_WORDS)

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

    def __init__(self, daily_llm_cap: int = 150, state_path: str | None = None):
        self.daily_llm_cap = daily_llm_cap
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
            self.state = {"day": today, "calls": 0, "recent": self.state.get("recent", [])}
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
        """(True, reason) when this item deserves a Claude call."""
        self._roll_day()
        text = _norm(f"{item.get('headline','')} {item.get('raw_text','')}")
        source = (item.get("source") or "").lower()
        try:
            if self.out_of_credit_until == self.state.get("day"):
                return False, "no credit today"
            if self.is_duplicate(item.get("headline", "")):
                return False, "duplicate story"
            high = _hits(text, HIGH_WORDS)
            if source in LOW_SIGNAL_SOURCES and not high:
                return False, "social item without a high-impact word"
            if not _hits(text, MARKET_WORDS):
                return False, "no market words"
            if self.state["calls"] >= self.daily_llm_cap:
                return False, "daily model cap reached"
            # under the cap, med and high items go to the model, the rest are rule scored
            if not high and not _hits(text, MED_WORDS):
                return False, "low impact by keywords"
            self.state["calls"] += 1
            return True, "high" if high else "med"
        finally:
            self._save()


# words that undo a scare word just before it: "avoided a shutdown", "averts default"
NEGATORS = ["avoid", "avoids", "avoided", "avert", "averts", "averted", "end", "ends", "ended",
            "ending", "lift", "lifts", "lifted", "delay", "delays", "delayed", "pause", "pauses",
            "paused", "suspend", "suspends", "suspended", "no", "without", "eases", "eased", "rules out"]

# member-facing context lines, by what the story is about (first match wins)
CONTEXT = [
    (["shutdown", "default", "debt ceiling", "budget", "spending bill", "stopgap"],
     "Washington funding fights move index futures through risk appetite: a deal tends to calm markets, a lapse adds volatility."),
    (["fomc", "fed decision", "rate decision", "rate hike", "rate cut", "powell", "fed speaker", "minutes", "fed"],
     "Fed headlines move rate expectations, which drive ES and NQ. Treasury yields and the dollar usually confirm the move."),
    (["cpi", "core pce", "pce", "ppi", "nonfarm", "payrolls", "jobs report", "gdp", "retail sales", "ism", "pmi",
      "jobless claims", "consumer sentiment", "housing starts", "durable goods"],
     "Economic data moves futures on the gap between the actual number and the forecast, mostly right around the release."),
    (["tariff", "sanction", "war", "invasion", "missile", "ceasefire"],
     "Trade and geopolitical headlines move futures through risk sentiment. Oil and gold often react first."),
    (["opec", "crude", "oil", "eia", "brent", "wti"],
     "Oil moves feed inflation expectations and energy stocks, and reach index futures through both."),
    (["earnings", "guidance", "revenue", "beats", "misses", "buyback", "merger", "acquisition"],
     "Company news reaches index futures mostly through the megacap names that weigh most in the Nasdaq and S&P."),
    (["yields", "10-year", "treasury auction", "treasury", "bond"],
     "Rising yields tend to weigh on growth stocks and the Nasdaq; falling yields tend to help them."),
]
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
    impact = "high" if high else "med" if (med or calmed) else "low"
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
    noise = impact == "low" and not instruments
    confidence = 35 if impact == "high" else 25 if impact == "med" else 10

    context = ""
    for words, line in CONTEXT:
        if _hits(text, words):
            context = line
            break
    lead = _first_sentence(raw) if raw and _norm(raw)[:60] != _norm(headline)[:60] else ""
    summary = lead or headline[:220]
    roots = []
    for sym in instruments:
        r = sym[1:] if sym in ("MES", "MNQ", "MYM", "M2K") else sym
        if r not in roots:
            roots.append(r)
    sides = " and ".join(roots[:2]) if roots else "index futures"
    impact_desc = " ".join(x for x in [
        context,
        f"Korvus quick read: {impact} impact, {DIR_WORDS[direction]} for {sides}.",
    ] if x)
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
        "watch": "",
        "scorer": "rules",
    }


def rescore_rule_rows(db_path: str) -> int:
    """Rewrite items an older rule scorer already saved, so the site shows the
    new wording. Only touches rows whose analysis starts with 'Rule read'."""
    import json, sqlite3
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, headline, raw_text FROM items WHERE impact_desc LIKE 'Rule read (no model)%'").fetchall()
    for r in rows:
        res = rule_score(dict(r))
        conn.execute(
            "UPDATE items SET summary=?, impact_desc=?, impact=?, direction=?, instruments=?, confidence=?, noise=? WHERE id=?",
            (res["summary"], res["impact_desc"], res["impact"], res["direction"], json.dumps(res["instruments"]),
             res["confidence"], 1 if res["noise"] else 0, r["id"]),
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
