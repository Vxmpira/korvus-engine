"""Karasu desk links: a story gets at most one desk, the strongest match; words
match whole and in any case, contract codes only in capitals; macro only when
no other desk matched; locked teasers and KARASU_LINKS=0 get nothing; the
terminal draws the line in the feed and the detail view. Offline.
Run: python tests/test_karasu_links.py"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_karasu as kk


def desk(**item):
    m = kk.match_desk(item)
    return m[0] if m else None


def test_each_desk():
    assert desk(headline="WTI crude slides after EIA build at Cushing") == "energy"
    assert desk(headline="Container rates jump as Suez detours stretch freight") == "goods"
    assert desk(headline="Feeder cattle hit a record as beef prices climb") == "livestock"
    assert desk(headline="Lockheed wins $2B Navy contract") == "contracts"
    assert desk(headline="FOMC minutes lift Treasury yields") == "macro"
    assert desk(headline="Apple unveils a new iPhone") is None


def test_whole_words_any_case():
    assert desk(headline="OIL rallies") == "energy"
    assert desk(headline="Toil and boiling markets") is None                 # oil inside a word
    assert desk(headline="Report on sporting goods") is None                 # port inside a word
    assert desk(summary="Natural   gas futures fell") == "energy"            # phrases across spaces
    assert desk(headline="Navy contracts pile up") == "contracts"            # plural counts


def test_codes_only_in_capitals():
    assert desk(headline="He said the market was fine") is None
    assert desk(headline="Le Pen speaks in Paris") is None
    assert desk(headline="HE SAYS RATES STAY PUT") is None                   # an all-capitals line is words
    assert desk(headline="Watch /CL into the close") == "energy"
    assert desk(headline="NG pops 4% overnight") == "energy"
    assert desk(headline="Ags quiet", inst=["LE", "MES"]) == "livestock"     # instrument tags count


def test_strongest_wins_and_one_link():
    # one goods word in the summary, two energy words in the headline
    assert desk(headline="OPEC cuts crude output", summary="Shipping lanes stay open") == "energy"
    # a headline word outweighs a body word
    assert desk(headline="Tariffs on steel imports", summary="Oil was flat") == "goods"
    # a tie goes to the earlier desk
    assert desk(summary="Oil and freight both moved") == "energy"
    link = kk.desk_link({"headline": "OPEC meets", "summary": "Pentagon budget and cattle too"})
    assert isinstance(link, dict) and set(link) == {"desk", "url"}


def test_macro_only_when_nothing_else():
    assert desk(headline="CPI hot, the Fed may hike") == "macro"
    assert desk(headline="CPI hot as gasoline jumps") == "energy"
    assert desk(headline="Dollar index climbs", inst=["DXY"]) == "macro"


def test_link_shape_and_switch():
    l = kk.desk_link({"headline": "Tyson cuts pork output"})
    assert l == {"desk": "Livestock", "url": "https://karasu.blackcrownvxj.com/desks/livestock?ref=korvus"}, l
    for slug in ("energy", "goods", "livestock", "contracts", "macro"):
        assert slug in [d[0] for d in kk.DESKS] + [kk.MACRO[0]]
    assert kk.desk_link({"headline": "Brent jumps", "locked": True}) is None
    assert kk.desk_link({"headline": "Nothing here"}) is None
    old = kk.ENABLED
    kk.ENABLED = False
    try:
        assert kk.desk_link({"headline": "Brent jumps"}) is None
    finally:
        kk.ENABLED = old


def test_copy_has_no_em_dash_and_terminal_draws_it():
    with open(os.path.join(ROOT, "korvus_dashboard.html"), encoding="utf-8") as f:
        s = f.read()
    assert s.count("${karasuLine(n)}") == 2                                  # feed card and detail view
    assert "See the physical side on Karasu: " in s
    for name in ("korvus_karasu.py", "korvus_dashboard.html"):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            assert "\u2014" not in f.read(), name


if __name__ == "__main__":
    for n in [k for k in list(globals()) if k.startswith("test_")]:
        globals()[n](); print("ok", n)
