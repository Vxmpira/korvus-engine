"""
==============================================================================
 KORVUS -> KARASU DESK LINKS   (by BlackCrownVxJ.LLC)
==============================================================================
 When a story is about something Karasu covers on one of its desks (crude,
 freight, cattle, defense awards, macro), the terminal shows one quiet line
 under it pointing at that desk. One link per story, the strongest match.

 Edit DESKS below to change the words. Each word is matched as a whole word,
 case-insensitive, with an optional plural "s". Short contract codes written in
 capitals (CL, NG, LE, HE) are matched only in capitals, so "he" and "le" in
 ordinary text never count, and never inside a headline that is all capitals.

 KARASU_LINKS=0 in .env turns the line off everywhere.
 Run the checks: python tests/test_karasu_links.py
==============================================================================
"""
import os
import re

ENABLED = (os.getenv("KARASU_LINKS", "1") or "1").split(" #")[0].strip().lower() not in ("0", "false", "no", "off")

BASE = "https://karasu.blackcrownvxj.com/desks/"
REF = "?ref=korvus"

# (slug, desk name, words). Order breaks ties: earlier desk wins.
DESKS = [
    ("energy", "Energy", [
        "crude", "oil", "WTI", "Brent", "natural gas", "LNG", "OPEC", "refinery", "refiners",
        "gasoline", "EIA", "Cushing", "CL", "/CL", "NG", "/NG"]),
    ("goods", "Goods", [
        "shipping", "freight", "container", "port", "ports", "railroad", "rail", "tariff", "tariffs",
        "imports", "exports", "Suez", "Panama Canal"]),
    ("livestock", "Livestock", [
        "cattle", "beef", "hogs", "pork", "Tyson", "feedlot", "feeder cattle", "live cattle", "LE", "HE"]),
    ("contracts", "Contracts", [
        "Pentagon", "defense contract", "Navy contract", "Air Force contract", "Lockheed", "Raytheon",
        "RTX", "Northrop", "General Dynamics", "Huntington Ingalls", "HII", "Boeing defense"]),
]

# Macro (index futures and macro) only when no desk above matched.
MACRO = ("macro", "Macro", [
    "Fed", "FOMC", "Treasury yields", "CPI", "jobs report", "payrolls", "dollar index", "DXY"])

# Contract codes that are also everyday words: capitals only.
CODES = {"CL", "/CL", "NG", "/NG", "LE", "HE"}

HEADLINE_FIELDS = ("headline", "title")
TEXT_FIELDS = ("summary", "article_summary", "raw", "impact_desc", "watch", "company")


def _pattern(word):
    body = r"\s+".join(re.escape(p) for p in word.split())
    if word in CODES:
        return word, re.compile(r"(?<![\w/])" + body + r"(?!\w)")
    return word, re.compile(r"(?<!\w)" + body + r"s?(?!\w)", re.IGNORECASE)


def _compile(words):
    """Plurals match on their own, so "ports" next to "port" is not counted twice."""
    low = {w.lower() for w in words if w not in CODES}
    keep = [w for w in words if w in CODES or not (w.lower().endswith("s") and w.lower()[:-1] in low)]
    return [_pattern(w) for w in keep]


_COMPILED = [(slug, name, _compile(words)) for slug, name, words in DESKS]
_MACRO = (MACRO[0], MACRO[1], _compile(MACRO[2]))


def _hits(patterns, headline, text, tags):
    """Score one desk: a word in the headline counts 2, anywhere else 1. Each word once."""
    score = 0
    for word, rx in patterns:
        code = word in CODES
        if code and word in tags:
            score += 1
            continue
        best = 0
        for chunk, weight in ((headline, 2), (text, 1)):
            if not chunk or (code and not re.search(r"[a-z]", chunk)):
                continue                      # an all-capitals line says "HE" as a word, not a contract
            if rx.search(chunk):
                best = max(best, weight)
        score += best
    return score


def _join(item, fields):
    out = []
    for f in fields:
        v = item.get(f)
        if isinstance(v, list):
            out.extend(str(x) for x in v if x)
        elif v:
            out.append(str(v))
    return "\n".join(out)


def match_desk(item):
    """The (slug, name) of the strongest Karasu desk for a story dict, or None."""
    headline = _join(item, HEADLINE_FIELDS)
    text = "\n".join(filter(None, [_join(item, TEXT_FIELDS),
                                   "\n".join(str(p) for p in (item.get("key_points") or []) if p)]))
    tags = {str(t).upper() for t in (item.get("inst") or []) if t}
    best, best_score = None, 0
    for slug, name, patterns in _COMPILED:
        s = _hits(patterns, headline, text, tags)
        if s > best_score:
            best, best_score = (slug, name), s
    if best:
        return best
    if _hits(_MACRO[2], headline, text, tags):
        return _MACRO[0], _MACRO[1]
    return None


def desk_link(item):
    """{'desk': 'Energy', 'url': ...} for the story, or None when off or nothing matches."""
    if not ENABLED or not item or item.get("locked"):
        return None
    m = match_desk(item)
    if not m:
        return None
    slug, name = m
    return {"desk": name, "url": BASE + slug + REF}
