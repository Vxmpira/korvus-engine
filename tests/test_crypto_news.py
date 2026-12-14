"""Crypto news: crypto stories now reach a read (inside their own small daily
budget), rule reads stop hiding them as noise, promo junk is still hidden,
and index-desk stories behave exactly as before. No network.
Run: python tests/test_crypto_news.py"""
import os, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="cnews_")
import korvus_prefilter as pf


def gate(cap=150):
    return pf.Gate(daily_llm_cap=cap, state_path=os.path.join(TMP, f"g{cap}.json"))


def wire(h, raw="", cat="general"):
    return {"source": "wire", "headline": h, "raw_text": raw, "category": cat}


def test_detection():
    assert pf.is_crypto(wire("Bitcoin slides below $80,000 as ETF outflows build"))
    assert pf.is_crypto(wire("Markets wrap", cat="crypto"))
    assert not pf.is_crypto(wire("Nvidia sells more AI tokens per second than ever"))
    assert pf.is_crypto_junk(wire("XRP price prediction: could 100x by 2027"))
    assert not pf.is_crypto_junk(wire("Bitcoin ETF inflows hit a record"))


def test_gate_lets_crypto_through():
    g = gate()
    ok, why = g.should_call_model(wire("Bitcoin ETF outflows hit $900M as BTC slides", cat="crypto"))
    assert ok and why == "med", why
    ok, why = g.should_call_model(wire("Coinbase hacked, $400M drained from hot wallets", cat="crypto"))
    assert ok, why
    ok, why = g.should_call_model(wire("Solana price prediction: this coin could 100x", cat="crypto"))
    assert not ok and "promo" in why
    ok, why = g.should_call_model(wire("A quiet weekend for the Ethereum community", cat="crypto"))
    assert not ok and why == "low impact by keywords"
    assert g.state["crypto_calls"] == 2


def test_crypto_budget_spares_the_index_desk():
    g = gate()
    g._roll_day()
    g.state["crypto_calls"] = pf.CRYPTO_LLM_CAP
    ok, why = g.should_call_model(wire("Ether ETF inflows jump after approval", cat="crypto"))
    assert not ok and why == "crypto daily model cap reached"
    ok, why = g.should_call_model(wire("Bitcoin plunges as US bans stablecoin yield, war fears", cat="crypto"))
    assert ok, why                                           # a high-impact word still gets a read
    ok, why = g.should_call_model(wire("Powell signals a rate cut at the next FOMC meeting"))
    assert ok and why == "high"                              # index stories untouched


def test_rule_read():
    r = pf.rule_score(wire("Bitcoin ETF outflows hit $900M as BTC slides", cat="crypto"))
    assert not r["noise"] and r["impact"] == "med" and r["instruments"][0] == "BTC"
    assert r["impact_desc"].startswith("This is a crypto market story.") and "NQ" in r["watch"]
    e = pf.rule_score(wire("Ethereum developers set date for next upgrade", cat="crypto"))
    assert not e["noise"] and e["instruments"] == ["ETH"] and e["impact"] == "low"
    j = pf.rule_score(wire("Best crypto to buy now: 3 coins that could 100x", cat="crypto"))
    assert j["noise"]
    # an index-desk story keeps its old read
    f = pf.rule_score(wire("Powell signals a rate cut at the next FOMC meeting"))
    assert f["impact"] == "high" and f["instruments"] == ["NQ", "MES", "ES"] and "Federal Reserve" in f["impact_desc"]
    assert pf.rule_score(wire("Local bakery opens second shop"))["noise"]


def test_crown_all_mode():
    """KORVUS_SCORER=crown_all: junk is still dropped and crypto keeps its own budget."""
    g = pf.Gate(daily_llm_cap=150, state_path=os.path.join(TMP, "crown_all.json"), crown_cap=100, crown_all=True)
    ok, why = g.should_call_model(wire("Solana price prediction: this coin could 100x", cat="crypto"))
    assert not ok and "promo" in why
    ok, why = g.should_call_model(wire("A quiet weekend for the Ethereum community", cat="crypto"))
    assert ok and why == "crown all"
    assert g.state["crypto_calls"] == 1
    g.state["crypto_calls"] = pf.CRYPTO_LLM_CAP
    ok, why = g.should_call_model(wire("Ether ETF inflows jump after approval", cat="crypto"))
    assert not ok and why == "crypto daily model cap reached"
    ok, why = g.should_call_model(wire("Local bakery opens second shop"))
    assert ok and why == "crown all"                         # crown_all still reads every other story


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("ok ", name)
    print("ALL CRYPTO NEWS TESTS PASSED")
