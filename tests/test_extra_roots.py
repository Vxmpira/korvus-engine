"""Extra futures roots for Karasu (natural gas, Brent, cattle, hogs): they
stream on their own live session, so the board's session and its baseline
queries are exactly what they were, and a failure on the extra session leaves
the board running. Offline, with a stand-in for the databento package.
Run: python tests/test_extra_roots.py"""
import os, sys, time, types, tempfile, threading
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import korvus_databento as kd

TMP = tempfile.mkdtemp(prefix="extra_roots_")
kd._SETTLE_CACHE = os.path.join(TMP, "settle.json")
CORE = ["6E", "CL", "GC", "M2K", "MES", "MNQ", "MYM", "ZN"]
EXTRA = ["NG", "BZ", "LE", "GF", "HE"]


class FakeLive:
    made = []
    fail_extra = False

    def __init__(self, key):
        self.subs, self.cb, self.started = [], None, False
        self._closed = threading.Event()
        FakeLive.made.append(self)

    def subscribe(self, **kw):
        self.subs.append(kw)

    def add_callback(self, cb):
        self.cb = cb

    def roots(self):
        return sorted({s.split(".")[0] for kw in self.subs for s in kw["symbols"]})

    def start(self):
        if FakeLive.fail_extra and "NG" in self.roots():
            raise RuntimeError("gateway refused the extra roots")
        self.started = True

    def block_for_close(self):
        self._closed.wait(timeout=20)

    def stop(self):
        self._closed.set()


def _mapping(iid, cont, raw):
    return types.SimpleNamespace(stype_in_symbol=cont, stype_out_symbol=raw, instrument_id=iid)


def _bar(iid, px, ts):
    v = int(round(px * 1e9))
    return types.SimpleNamespace(instrument_id=iid, open=v, high=v, low=v, close=v, ts_event=int(ts * 1e9))


def _client():
    FakeLive.made = []
    kd.db = types.SimpleNamespace(Live=FakeLive)
    c = kd.DatabentoMD("test-key")
    c.groups = []
    for name in ("_fetch_settlement_stats", "_fetch_prev_settle_intraday", "_fetch_prev_closes_for_contracts"):
        setattr(c, name, (lambda n: lambda contracts: c.groups.append((n, sorted(contracts))))(name))
    return c


def _wait(test, secs=4.0):
    end = time.time() + secs
    while time.time() < end:
        if test():
            return True
        time.sleep(0.05)
    return False


def test_extra_roots_setting():
    assert kd.DATABENTO_EXTRA_ROOTS == EXTRA, kd.DATABENTO_EXTRA_ROOTS          # the default
    old = os.environ.get("DATABENTO_EXTRA_ROOTS")
    try:
        os.environ["DATABENTO_EXTRA_ROOTS"] = ""
        assert kd._extra_roots() == []                                          # the off switch
        os.environ["DATABENTO_EXTRA_ROOTS"] = " ng, zz9 ,MES,toolong,NG,he/x,"
        assert kd._extra_roots() == ["NG", "ZZ9"], kd._extra_roots()            # board roots and junk are dropped
    finally:
        if old is None:
            os.environ.pop("DATABENTO_EXTRA_ROOTS", None)
        else:
            os.environ["DATABENTO_EXTRA_ROOTS"] = old
    assert kd._root_of("HEG7") == "HE" and kd._root_of("NG.c.0") == "NG" and kd._root_of("GFF7") == "GF"
    assert kd._root_of("MNQU6") == "MNQ" and kd._root_of("6EU6") == "6E" and kd._root_of("GCZ6") == "GC"
    assert kd.DATABENTO_ROOTS == ["MNQ", "MES", "MYM", "M2K", "CL", "GC", "ZN", "6E"]   # the board is untouched


def test_two_sessions_and_separate_baselines():
    c = _client()
    c.start(CORE)
    try:
        assert _wait(lambda: len(FakeLive.made) == 2 and all(l.started for l in FakeLive.made)), FakeLive.made
        board = next(l for l in FakeLive.made if "MES" in l.roots())
        extra = next(l for l in FakeLive.made if "NG" in l.roots())
        assert board.roots() == CORE, board.roots()                             # the board subscribes to what it always did
        assert extra.roots() == sorted(EXTRA), extra.roots()
        assert all(kw["stype_in"] == "continuous" and kw["dataset"] == "GLBX.MDP3" for kw in board.subs + extra.subs)
        now = time.time()
        board.cb(_mapping(1, "MES.c.0", "MESZ6")); board.cb(_bar(1, 6890.25, now - 2))
        extra.cb(_mapping(2, "NG.c.0", "NGF7")); extra.cb(_bar(2, 4.512, now - 40)); extra.cb(_bar(2, 4.523, now - 5))
        extra.cb(_mapping(3, "LE.c.0", "LEG7")); extra.cb(_bar(3, 228.45, now - 1200))
        got = c.get(["MES", "NG", "LE", "HE"])
        assert got["MES"]["price"] == 6890.25 and abs(got["NG"]["price"] - 4.523) < 1e-9 and "HE" not in got, got
        assert abs(got["NG"]["low"] - 4.512) < 1e-9 and abs(got["NG"]["high"] - 4.523) < 1e-9, got["NG"]
        ts = c.last_ts(["MES", "NG", "LE", "HE"])
        assert abs(ts["NG"] - (now - 5)) < 0.01 and abs(ts["LE"] - (now - 1200)) < 0.01 and "HE" not in ts, ts
        d = c.get_delayed(["NG", "LE", "MES"], 900)
        assert list(d) == ["LE"] and abs(d["LE"]["price"] - 228.45) < 1e-9 and d["LE"]["delayed_asof"] <= now - 900, d   # only tape old enough
        assert c.status()["roots_live"] == ["LE", "MES", "NG"]
        # each session primes its own baseline: the board's query never carries an extra contract
        assert _wait(lambda: len(c.groups) >= 2, 16), c.groups
        firsts = sorted(g[1] for g in c.groups if g[0] == "_fetch_settlement_stats")
        assert firsts == [["LE", "NG"], ["MES"]], c.groups
    finally:
        c.stop()


def test_board_survives_extra_failure():
    FakeLive.fail_extra = True
    c = _client()
    try:
        c.start(CORE)
        assert _wait(lambda: any(l.started for l in FakeLive.made)), FakeLive.made
        board = next(l for l in FakeLive.made if "MES" in l.roots())
        assert board.started and board.roots() == CORE
        board.cb(_mapping(1, "MNQ.c.0", "MNQZ6")); board.cb(_bar(1, 25110.5, time.time()))
        assert c.get(["MNQ"])["MNQ"]["price"] == 25110.5
        assert c.get(["NG"]) == {} and not any(l.started for l in FakeLive.made if "NG" in l.roots())
    finally:
        FakeLive.fail_extra = False
        c.stop()


def test_off_switch_opens_one_session():
    c = _client()
    c._extra = []
    try:
        c.start(CORE)
        assert _wait(lambda: len(FakeLive.made) == 1 and FakeLive.made[0].started)
        time.sleep(0.3)
        assert len(FakeLive.made) == 1 and FakeLive.made[0].roots() == CORE and c._thread_extra is None
    finally:
        c.stop()


if __name__ == "__main__":
    for n in ("test_extra_roots_setting", "test_two_sessions_and_separate_baselines",
              "test_board_survives_extra_failure", "test_off_switch_opens_one_session"):
        globals()[n](); print("ok", n)
