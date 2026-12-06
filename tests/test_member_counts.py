"""Member counts for the Board: /api/feed/traffic carries how many accounts
exist, as counts only, behind the same shared key. Offline.
Run: python tests/test_member_counts.py"""
import os, sys, sqlite3, tempfile, json
import datetime as dt
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("KORVUS_TRAFFIC_DB", os.path.join(tempfile.mkdtemp(), "traffic.db"))
import korvus_traffic as traffic

KEY = "m" * 40


def _db(rows):
    path = os.path.join(tempfile.mkdtemp(), "users.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, email TEXT, tier TEXT, "
              "email_verified INTEGER, subscription_status TEXT, created_at TEXT)")
    now = dt.datetime.now(dt.timezone.utc)
    for i, (days_ago, tier, verified, status) in enumerate(rows):
        c.execute("INSERT INTO users (username,email,tier,email_verified,subscription_status,created_at) "
                  "VALUES (?,?,?,?,?,?)",
                  (f"name{i}", f"person{i}@example.com", tier, verified, status,
                   (now - dt.timedelta(days=days_ago)).isoformat()))
    c.commit()
    c.close()
    return path


ROWS = [
    (1, "free", 1, None),         # this week
    (3, "pro", 1, "active"),      # this week, paying
    (9, "free", 0, None),         # the week before
    (20, "pro", 1, None),         # promoted by hand, no subscription
    (40, "free", 1, "canceled"),  # older than the four windows
    (200, "pro", 1, "trialing"),
]


def test_counts():
    m = traffic.member_counts(_db(ROWS))
    assert m["total"] == 6 and m["verified"] == 5, m
    assert m["pro"] == 3 and m["subscribed"] == 1 and m["trialing"] == 1, m
    assert m["new_by_week"] == [2, 1, 1, 0] and m["new_7d"] == 2, m
    assert "error" not in m and m["as_of_utc"], m


def test_counts_only():
    """Nothing that identifies a member may leave the function."""
    text = json.dumps(traffic.member_counts(_db(ROWS)))
    assert "name" not in text and "person" not in text and "@" not in text, text
    assert all(isinstance(v, (int, str, list)) for v in traffic.member_counts(_db(ROWS)).values())


def test_empty_and_missing():
    m = traffic.member_counts(_db([]))
    assert m["total"] == 0 and m["new_by_week"] == [0, 0, 0, 0] and m["subscribed"] == 0, m
    gone = traffic.member_counts(os.path.join(tempfile.mkdtemp(), "nope.db"))
    assert gone["total"] is None and gone["error"], gone      # never raises, never invents a zero


def test_old_schema():
    path = os.path.join(tempfile.mkdtemp(), "old.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
    c.execute("INSERT INTO users (username) VALUES ('a')")
    c.commit(); c.close()
    assert traffic.member_counts(path) == {"total": 1, "as_of_utc": traffic.member_counts(path)["as_of_utc"]}


def test_does_not_write():
    path = _db(ROWS)
    before = os.path.getmtime(path), os.path.getsize(path)
    traffic.member_counts(path)
    assert (os.path.getmtime(path), os.path.getsize(path)) == before


def test_feed_carries_members_behind_the_key():
    import korvus_server as srv
    old = srv.auth.DB_PATH
    srv.auth.DB_PATH = _db(ROWS)
    try:
        cl = srv.app.test_client()
        os.environ["INTEL_STATUS_KEY"] = KEY
        assert cl.get("/api/feed/traffic").status_code == 403
        assert cl.get("/api/feed/traffic", headers={"X-Intel-Key": "wrong"}).status_code == 403
        d = cl.get("/api/feed/traffic", headers={"X-Intel-Key": KEY}).get_json()
        assert d["members"]["total"] == 6 and d["members"]["subscribed"] == 1, d["members"]
        assert "last7" in d and "prior7" in d, list(d)             # the old fields are untouched
    finally:
        srv.auth.DB_PATH = old


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
    print("all passed")
