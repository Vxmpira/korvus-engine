"""Guide pages under /p/ report a real browser render and signup link clicks,
as counts only: the server adds one small script when it serves the page, the
script posts to /api/k/ev, and the counts land in the traffic feed. Offline.
Run: python tests/test_guide_counter.py"""
import os, re, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("KORVUS_TRAFFIC_DB", os.path.join(tempfile.mkdtemp(), "traffic.db"))
import korvus_traffic as traffic
import korvus_server as srv

BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
PAGES = sorted(f[:-5] for f in os.listdir(os.path.join(ROOT, "pages")) if f.endswith(".html"))
KEY_OK = re.compile(r"[a-z0-9_]{2,40}")  # what /api/k/ev accepts


def test_every_guide_has_a_key_the_event_route_accepts():
    keys = [srv._guide_seen_key(n) for n in PAGES]
    for n, k in zip(PAGES, keys):
        assert k.startswith("seen_p_") and KEY_OK.fullmatch(k), (n, k)
    assert len(set(keys)) == len(keys), "two guides share one key"
    assert KEY_OK.fullmatch(srv._guide_seen_key("a" * 61)), "a long name must still fit"


def test_each_guide_is_served_with_one_counter_before_the_body_closes():
    srv.app.config["TESTING"] = True
    c = srv.app.test_client()
    assert PAGES, "no guide pages found"
    for n in PAGES:
        r = c.get("/p/" + n)
        assert r.status_code == 200, n
        body = r.get_data(as_text=True)
        key = srv._guide_seen_key(n)
        assert body.count('sendBeacon("/api/k/ev","%s")' % key) == 1, n
        assert body.count('"guide_signup"') == 1, n
        assert body.index('"guide_signup"') < body.rindex("</body>"), n
        assert body.rstrip().endswith("</html>"), n
        # the file on disk is not changed, only what is served
        with open(os.path.join(ROOT, "pages", n + ".html"), encoding="utf-8") as f:
            assert "guide_signup" not in f.read(), n
    assert c.get("/p/no-such-page").status_code == 404


def test_the_signup_pattern_matches_the_links_the_guides_use():
    # the pattern the served script tests a clicked link against, read out of it
    m = re.search(r"if\(a&&/(.+?)/\.test\(", srv._GUIDE_COUNTER)
    assert m, "pattern not found in the script"
    pat = re.compile(m.group(1).replace(r"\/", "/"))
    for href in ("/signup", "https://korvus.industries/signup", "/signup?utm_source=guide",
                 "https://korvus.industries/signup?utm_source=seo&utm_campaign=prior_day_levels", "/signup#top"):
        assert pat.search(href), href
    for href in ("/", "/login", "/p/observer", "/signup-help", "https://example.com/signup",
                 "https://korvus.industries/", "/lodestone", "#pricing"):
        assert not pat.search(href), href
    # every signup link in the guides on disk is one the pattern counts
    seen = 0
    for n in PAGES:
        with open(os.path.join(ROOT, "pages", n + ".html"), encoding="utf-8") as f:
            for href in re.findall(r'href="([^"]*signup[^"]*)"', f.read()):
                assert pat.search(href.replace("&amp;", "&")), (n, href)
                seen += 1
    assert seen > 0


def test_the_events_land_in_the_feed_as_counts():
    srv.app.config["TESTING"] = True
    c = srv.app.test_client()
    key = srv._guide_seen_key(PAGES[0])
    before = traffic.summary(1).get("last7", {})
    b_js = before.get("view_js", {}).get(key[5:], 0)
    b_ck = before.get("click", {}).get("guide_signup", 0)
    assert c.post("/api/k/ev", data=key, headers={"User-Agent": BROWSER}).status_code == 204
    assert c.post("/api/k/ev", data="guide_signup", headers={"User-Agent": BROWSER}).status_code == 204
    # a crawler posting the same thing adds nothing
    assert c.post("/api/k/ev", data=key, headers={"User-Agent": "Googlebot/2.1"}).status_code == 204
    after = traffic.summary(1).get("last7", {})
    assert after.get("view_js", {}).get(key[5:], 0) == b_js + 1, after
    assert after.get("click", {}).get("guide_signup", 0) == b_ck + 1, after


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all passed")
