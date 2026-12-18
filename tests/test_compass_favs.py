"""Compass Favs: starred stocks watched for downsides, with email alerts.
Checks the alert rules (drop, high-water, trend, read), re-arming and the
cooldown, the one-email-per-member digest, who can be emailed, the settings
validation, and (when Flask is installed) the Operator gate on the routes.
No network, no email.  Run: python tests/test_compass_favs.py
"""
import os, sys, tempfile, datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="favs_")
os.environ["ADMIN_USERNAMES"] = "boss"
import korvus_favs as favs
favs.DB_PATH = os.path.join(TMP, "users.db")

T0 = dt.datetime(2026, 12, 18, 21, 0, tzinfo=dt.timezone.utc)
UP = {"trend": "Uptrend", "trend_tone": "bull", "read": "bull", "score": 76, "tier": "Top rated"}


def fresh(sym="PLTR", price=100.0, stock=UP, uid=1):
    favs.remove_fav(uid, sym)
    ok, _, f = favs.add_fav(uid, sym, price, stock=stock)
    assert ok
    return f


def run(f, stock, price, when):
    alerts, fields = favs.evaluate(f, stock, price, when)
    f = dict(f, **fields)
    return f, [a["kind"] for a in alerts]


def test_drop_fires_once_then_rearms():
    f = fresh()
    f, k = run(f, UP, 95, T0)
    assert k == []
    f, k = run(f, UP, 89.9, T0 + dt.timedelta(days=1))           # 10% default line is $90
    assert k == ["drop"], k
    f, k = run(f, UP, 87, T0 + dt.timedelta(days=5))             # still under: no repeat
    assert k == []
    f, k = run(f, UP, 93, T0 + dt.timedelta(days=6))             # back 3% above the line: re-armed
    assert k == []
    f, k = run(f, UP, 89, T0 + dt.timedelta(days=7))
    assert k == ["drop"], k


def test_cooldown_blocks_a_quick_repeat():
    f = fresh()
    f, k = run(f, UP, 89, T0)
    assert k == ["drop"]
    f, k = run(f, UP, 95, T0 + dt.timedelta(hours=2))
    f, k = run(f, UP, 89, T0 + dt.timedelta(hours=4))            # re-armed but inside 72h
    assert k == [], k


def test_trailing_from_the_high():
    f = fresh(price=100)
    f, _ = run(f, UP, 140, T0)                                    # winner: new high 140
    assert f["peak_price"] == 140
    f, k = run(f, UP, 120, T0 + dt.timedelta(days=1))             # 14% off: under the 15% line? no
    assert k == []
    f, k = run(f, UP, 118, T0 + dt.timedelta(days=2))             # 15.7% off the high
    assert k == ["trail"], k                                      # still above the buy price: no drop alert


def test_trend_flip_and_early_warning():
    f = fresh()
    pull = dict(UP, trend="Pullback in uptrend", trend_tone="neut")
    down = dict(UP, trend="Downtrend", trend_tone="bear", read="neut")
    f, k = run(f, pull, 99, T0)
    assert k == ["trend_warn"], k
    f, k = run(f, down, 98, T0 + dt.timedelta(days=1))
    assert k == ["trend_down"], k
    f, k = run(f, down, 98, T0 + dt.timedelta(days=2))            # no change, no email
    assert k == []
    # Strong uptrend <-> Uptrend is not a downside
    f = fresh()
    f, k = run(f, dict(UP, trend="Strong uptrend"), 101, T0)
    assert k == []


def test_switches_turn_kinds_off():
    f = fresh()
    favs.update_settings(1, "PLTR", {"warn_alert": False, "drop_pct": "off", "trail_pct": 0})
    f = favs.get_fav(1, "PLTR")
    f, k = run(f, dict(UP, trend="Losing steam", trend_tone="neut"), 80, T0)
    assert k == [], k


def test_read_turns_bearish():
    f = fresh()
    f, k = run(f, dict(UP, read="bear"), 100, T0)
    assert k == ["read"], k


def test_first_look_without_seed_stays_quiet():
    favs.remove_fav(1, "NEW")
    ok, _, f = favs.add_fav(1, "NEW", None)                       # starred before any price
    f, k = run(f, dict(UP, trend_tone="bear"), 50, T0)
    assert k == [] and f["ref_price"] == 50


def test_settings_validation_and_reference():
    fresh()
    ok, _, _ = favs.update_settings(1, "PLTR", {"drop_pct": 120})
    assert not ok
    ok, _, f = favs.update_settings(1, "PLTR", {"ref_price": "80", "invested": "20"})
    assert ok and f["ref_price"] == 80 and f["ref_source"] == "member" and f["invested"] == 20
    assert "about $25.00" in favs.value_line(f, 100)
    ok, _, f = favs.update_settings(1, "PLTR", {"ref_price": ""})  # blank: back to the starred price
    assert f["ref_price"] == 100 and f["ref_source"] == "starred"
    pub = favs.public(f, 95)
    assert pub["drop_at"] == 90 and pub["chg"] == -0.05


def test_limit():
    for i in range(favs.MAX_FAVS + 2):
        favs.add_fav(7, f"S{i}", 10)
    assert len(favs.list_favs(7)) == favs.MAX_FAVS
    favs.delete_user_favs(7)
    assert favs.list_favs(7) == []


def test_check_all_one_email_per_member_and_gate():
    for u in (1, 2, 3):
        for f in favs.list_favs(u):
            favs.remove_fav(u, f["symbol"])
    for u in (1, 2, 3):
        favs.add_fav(u, "AAA", 100, stock=UP)
        favs.add_fav(u, "BBB", 100, stock=UP)
    favs.update_settings(3, "AAA", {"email_on": False})
    favs.update_settings(3, "BBB", {"email_on": False})
    users = {1: {"id": 1, "username": "ann", "email": "a@x.io", "email_verified": 1, "tier": "pro"},
             2: {"id": 2, "username": "joe", "email": "j@x.io", "email_verified": 1, "tier": "free"},
             3: {"id": 3, "username": "sue", "email": "s@x.io", "email_verified": 1, "tier": "pro"}}
    sent = []
    down = dict(UP, trend="Downtrend", trend_tone="bear")
    out = favs.check_all(load_stock=lambda s: down, price_of=lambda s: 85.0, get_user=users.get,
                         send=lambda u, subj, text, html: sent.append((u["email"], subj, text)) or True,
                         site_url="https://korvus.industries", now=T0)
    assert [e for e, _, _ in sent] == ["a@x.io"], sent             # free member skipped, muted member silent
    subj, text = sent[0][1], sent[0][2]
    assert "AAA" in subj and "BBB" in subj, subj
    assert "research, not investment advice" in text and "sell" not in text.replace("buy or sell", "")
    assert "/compass#AAA" in text
    assert out["emails"] == 1 and out["skipped"] == 1
    sent.clear()                                                   # same data again: nothing new
    favs.check_all(load_stock=lambda s: down, price_of=lambda s: 85.0, get_user=users.get,
                   send=lambda *a: sent.append(a) or True, site_url="", now=T0 + dt.timedelta(minutes=5))
    assert sent == []


def test_can_email():
    assert favs.can_email({"email": "a@x", "email_verified": 1, "tier": "pro"})
    assert favs.can_email({"email": "a@x", "email_verified": 1, "tier": "free", "username": "boss"})
    assert not favs.can_email({"email": "a@x", "email_verified": 0, "tier": "pro"})
    assert not favs.can_email({"email": "a@x", "email_verified": 1, "tier": "free", "username": "joe"})
    assert not favs.can_email(None)


def test_routes_are_operator_only():
    try:
        import flask  # noqa: F401
    except ImportError:
        print("  (skipped route test: Flask not installed here)")
        return
    import korvus_auth as auth
    auth.DB_PATH = os.path.join(TMP, "users.db")
    import korvus_server as srv
    import korvus_compass as compass
    compass.DB_PATH = os.path.join(TMP, "compass.db")
    srv.app.config["TESTING"] = True

    class U:
        is_authenticated = True
        def __init__(self, name, tier): self.username, self.tier, self.id = name, tier, 1

    def as_user(user):
        srv.app.login_manager._request_callback = None
        srv.app.login_manager._user_callback = lambda uid: user
        c = srv.app.test_client()
        if user:
            with c.session_transaction() as s:
                s["_user_id"] = "1"; s["_fresh"] = True
        return c

    assert as_user(None).get("/api/compass/favs").status_code == 401
    free = as_user(U("joe", "free"))
    assert free.get("/api/compass/favs").status_code == 403
    assert free.post("/api/compass/favs", json={"symbol": "AAPL"}).status_code == 403
    assert free.post("/api/compass/favs/AAPL", json={"drop_pct": 5}).status_code == 403
    pro = as_user(U("ann", "pro"))
    r = pro.get("/api/compass/favs")
    assert r.status_code == 200 and "favs" in r.get_json()
    assert pro.post("/api/compass/favs", data="symbol=AAPL").status_code == 400      # JSON only
    assert pro.post("/api/compass/favs", json={"symbol": "NOPE"}).status_code == 404  # not on the board


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print("ok ", fn.__name__)
    print(f"{len(fns)} passed")
