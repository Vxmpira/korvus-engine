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


def rule_score(item: dict) -> dict:
    """A keyword score in the same shape score_with_claude() returns."""
    headline = (item.get("headline") or "").strip()
    text = _norm(f"{headline} {item.get('raw_text','')}")
    high, med = _hits(text, HIGH_WORDS), _hits(text, MED_WORDS)
    bull, bear = len(_hits(text, BULL_WORDS)), len(_hits(text, BEAR_WORDS))
    impact = "high" if high else "med" if med else "low"
    direction = "bull" if bull > bear else "bear" if bear > bull else "neut"
    instruments = []
    for words, syms in INSTRUMENT_WORDS.items():
        if _hits(text, words):
            for s in syms:
                if s not in instruments:
                    instruments.append(s)
    noise = impact == "low" and not instruments
    confidence = 35 if impact == "high" else 25 if impact == "med" else 10
    why = (", ".join((high or med)[:3]) or "no scheduled-event words").strip()
    summary = headline[:220]
    return {
        "summary": summary,
        "article_summary": "",
        "impact_desc": f"Rule read (no model): matched {why}.",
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


if __name__ == "__main__":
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
