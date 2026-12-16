"""First-touch source for signups: a tag on the landing address wins, and a
landing with no tag is credited to the site that sent the visitor, so a signup
from search or from Crown is not booked as direct. Offline.
Run: python tests/test_first_touch.py"""
import os, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("KORVUS_TRAFFIC_DB", os.path.join(tempfile.mkdtemp(), "traffic.db"))
import korvus_traffic as traffic

BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def test_tag_wins_over_referrer():
    t = traffic.first_touch({"utm_source": "crown", "utm_medium": "site", "utm_campaign": "house"},
                            "https://www.google.com/")
    assert t == {"source": "crown", "medium": "site", "campaign": "house"}, t


def test_tag_is_cut_to_length():
    t = traffic.first_touch({"utm_source": "s" * 90, "utm_medium": "m" * 90, "utm_campaign": "c" * 90}, "")
    assert (len(t["source"]), len(t["medium"]), len(t["campaign"])) == (32, 32, 48), t


def test_untagged_landing_takes_the_referrer_bucket():
    for ref, want in (
        ("https://www.google.com/search?q=mnq", "google"),
        ("https://blackcrown-intelligence.com/", "crown"),
        ("https://blackcrownvxj.com/korvus.html", "brand_site"),
        ("https://t.co/abc", "x"),
        ("https://www.tradingview.com/script/x/", "tradingview"),
        ("https://some.blog.example/post", "other"),
    ):
        t = traffic.first_touch({}, ref)
        assert t == {"source": want, "medium": "referrer", "campaign": ""}, (ref, t)


def test_direct_and_internal_store_nothing():
    assert traffic.first_touch({}, "") is None
    assert traffic.first_touch({}, None) is None
    assert traffic.first_touch({}, "not a url") is None
    assert traffic.first_touch({}, "https://korvus.industries/p/smt-divergence") is None
    assert traffic.first_touch({"utm_source": "   "}, "") is None


def test_only_the_bucket_name_is_kept():
    # the address the visitor came from never reaches the session, only its bucket
    t = traffic.first_touch({}, "https://www.google.com/search?q=someone+private&user=42")
    assert "private" not in repr(t) and "42" not in repr(t), t


def _session_utm(cl):
    with cl.session_transaction() as s:
        return s.get("utm")


def test_the_session_keeps_the_first_touch():
    import korvus_server as srv
    srv.app.config["TESTING"] = True
    # search visitor on a guide page, then an internal click, then a tagged link:
    # the first touch stays
    with srv.app.test_client() as cl:
        cl.get("/p/smt-divergence", headers={"User-Agent": BROWSER, "Referer": "https://www.google.com/"})
        assert _session_utm(cl) == {"source": "google", "medium": "referrer", "campaign": ""}, _session_utm(cl)
        cl.get("/signup", headers={"User-Agent": BROWSER, "Referer": "https://korvus.industries/p/smt-divergence"})
        cl.get("/?utm_source=x&utm_medium=social", headers={"User-Agent": BROWSER})
        assert _session_utm(cl)["source"] == "google", _session_utm(cl)
    # a tagged landing is stored as before, whatever the referrer says
    with srv.app.test_client() as cl:
        cl.get("/?utm_source=crown&utm_medium=site&utm_campaign=house",
               headers={"User-Agent": BROWSER, "Referer": "https://www.google.com/"})
        assert _session_utm(cl) == {"source": "crown", "medium": "site", "campaign": "house"}, _session_utm(cl)
    # a direct visit stores nothing, and a later referred landing still counts
    with srv.app.test_client() as cl:
        cl.get("/", headers={"User-Agent": BROWSER})
        assert _session_utm(cl) is None, _session_utm(cl)
        cl.get("/", headers={"User-Agent": BROWSER, "Referer": "https://blackcrown-intelligence.com/"})
        assert _session_utm(cl)["source"] == "crown", _session_utm(cl)
    # a crawler with a referrer gets no session value
    with srv.app.test_client() as cl:
        cl.get("/", headers={"User-Agent": "Googlebot/2.1", "Referer": "https://www.google.com/"})
        assert _session_utm(cl) is None, _session_utm(cl)
    # a form post from another site does not set a source
    with srv.app.test_client() as cl:
        cl.post("/api/k/ev", headers={"User-Agent": BROWSER, "Referer": "https://www.google.com/"})
        assert _session_utm(cl) is None, _session_utm(cl)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all passed")
