#!/usr/bin/env python3
"""
==============================================================================
 KORVUS · Databento CME Market-Data client   (by BlackCrownVxJ.LLC)
==============================================================================
 REAL CME futures quotes (MNQ/MES/MYM/M2K/CL/GC/ZN/6E) from one licensed feed:
 the CME Globex MDP 3.0 dataset (GLBX.MDP3), which covers CME, CBOT, NYMEX and
 COMEX. This is the source that makes the Futures Board and Session Map show the
 ACTUAL contract (e.g. MNQ ~21,000), not the QQQ ETF proxy (~740).

 STATUS: DORMANT until licensed. This module does nothing unless:
     1) the `databento` pip package is installed, AND
     2) DATABENTO_API_KEY is set in .env, AND
     3) QUOTES_PROVIDER=databento is set in .env (see korvus_quotes.py).
 With no key the client never connects and never pulls a byte of data, so it is
 safe to commit and `git pull` to the server long before the license is active.
 It cannot be live-tested without a real key + a paid CME license, so VERIFY ON
 FIRST ACTIVATION against a known chart (compare MNQ price/%, session high/low).

 LICENSING (read before going live to members):
   Databento's Standard plan covers exchange license fees for display and
   non-display use by NON-PROFESSIONAL users. Re-serving real-time CME quotes to
   PAYING subscribers can trigger CME professional / per-subscriber terms on top
   of the feed cost. The /api/quotes layer already forces FREE / logged-out users
   onto the delayed proxy feed (never Databento), so only your own Pro session
   touches this feed. Confirm the subscriber-redistribution terms with Databento
   before lighting it up for members. Do not assume the $179 plan covers resale.

 DESIGN
   Databento's live feed is a STREAM. We run it on a daemon thread and keep a
   {root: quote} snapshot; korvus_quotes.py reads that snapshot synchronously
   each cycle (non-blocking), exactly like the Tradovate client. We subscribe to
   the 1-minute OHLCV schema with continuous front-month symbology and replay the
   current session on connect, so session open/high/low are correct immediately.

 GUNICORN NOTE
   Each worker that imports this and calls start() opens its OWN live connection.
   For one operator that is wasteful and may bump the entitlement. Run the web
   app with a SINGLE worker for the live feed, or move this to a dedicated feed
   process later. Documented, not silently assumed.

 DEPENDENCY:  pip install databento
==============================================================================
"""
import os
import json
import time
import threading
import datetime as dt
from typing import Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# The package is optional. If it isn't installed (e.g. before the license is
# bought), the module still imports cleanly and the client just never starts,
# so the app keeps running on the existing ETF-proxy provider.
try:
    import databento as db
except Exception:
    db = None


# ----- config (read from environment; set in .env) --------------------------
DATABENTO_API_KEY = os.getenv("DATABENTO_API_KEY", "").strip()
# Continuous-contract roll rule: 'c' = front by calendar (default), 'n' = by
# open interest, 'v' = by volume. Volume/OI front is often the most-traded
# contract; calendar is the simplest. Switch in .env if a chart disagrees.
DATABENTO_ROLL = (os.getenv("DATABENTO_ROLL", "c").lower().strip() or "c")
# Live bar granularity. "ohlcv-1s" updates the board second by second so the
# percentages move with the market; "ohlcv-1m" steps once per minute (cheaper).
# The session REPLAY on connect always uses 1-minute bars either way, so a
# reconnect never re-pulls a day of 1-second history.
DATABENTO_SCHEMA = (os.getenv("DATABENTO_SCHEMA", "ohlcv-1s").lower().strip()
                    or "ohlcv-1s")
if DATABENTO_SCHEMA not in ("ohlcv-1s", "ohlcv-1m"):
    DATABENTO_SCHEMA = "ohlcv-1s"
# How much rolling tape to keep per root for the free-tier time shift. Must be
# trimmed by AGE, not record count: at 1-second bars a count cap would hold only
# minutes of tape and the 15-minute shift would find nothing old enough,
# blanking the free board. Keep 3x the delay window (>= 1 hour).
try:
    _FREE_DELAY_MIN = max(10, int(os.getenv("KORVUS_FREE_DELAY_MIN", "15") or 15))
except Exception:
    _FREE_DELAY_MIN = 15
_TAPE_KEEP_SEC = max(3600, _FREE_DELAY_MIN * 60 * 3)
DATASET = "GLBX.MDP3"

# Futures roots we can stream from GLBX.MDP3. NOTE: VX (VIX futures) trades on
# CBOE's CFE, a DIFFERENT dataset, so it is intentionally absent here and stays
# on its VIXY proxy. Everything below is CME/CBOT/NYMEX/COMEX -> one feed.
DATABENTO_ROOTS = ["MNQ", "MES", "MYM", "M2K", "CL", "GC", "ZN", "6E"]


def _extra_roots():
    """Extra futures roots carried for Karasu (BlackCrown's market terminal):
    natural gas, Brent, live cattle, feeder cattle and lean hogs by default.
    Same dataset and the same four exchanges as the board above. They are served
    only through /api/feed/tape and never appear on Korvus's own panels, and
    they stream on their OWN live session (see _run_extra), so nothing about
    them can disturb the board. Set DATABENTO_EXTRA_ROOTS= (empty) in .env to
    switch them off, or list other roots there, comma separated."""
    raw = os.getenv("DATABENTO_EXTRA_ROOTS")
    if raw is None:
        raw = "NG,BZ,LE,GF,HE"
    out = []
    for r in raw.upper().split(","):
        r = r.strip()
        if r and r.isalnum() and len(r) <= 4 and r not in DATABENTO_ROOTS and r not in out:
            out.append(r)
    return out[:12]


DATABENTO_EXTRA_ROOTS = _extra_roots()

# Databento fixed-point price scale (raw ints are price * 1e9) and the sentinel
# it uses for an undefined price (INT64_MAX). Anything at/above that is "no data".
_PX_SCALE = 1e-9

# Where the daily-% baseline (prior-session settle) is cached to disk so it
# survives a restart AND the weekend gap. The live replay window cannot reach
# back to Friday's settle on a Monday, so without this the board falls back to
# change-from-session-open, a smaller and wrong percentage. Kept next to this
# module (same directory the app already writes korvus.db to).
_SETTLE_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".korvus_settle.json")
_UNDEF = 9223372036854775807


def _cont(root: str) -> str:
    """Front-month continuous symbol for a root, e.g. 'MNQ' -> 'MNQ.c.0'."""
    return f"{root}.{DATABENTO_ROLL}.0"


def _root_of(sym: str) -> str:
    """Map any symbol form back to its root.
        continuous  'MNQ.c.0' -> 'MNQ'
        resolved    'MNQU6'    -> 'MNQ'   ('6EU6' -> '6E')
    The historical daily-bar query resolves the continuous symbol to the actual
    front contract (e.g. 'MNQU6'), so a plain split('.') left the root
    unrecognized and every prior-close row was silently dropped - which is what
    forced the daily % onto the session-open fallback and made the board read a
    wildly wrong change. Match the known root prefix instead so both the live
    continuous symbol and the resolved historical contract map home."""
    head = (sym or "").upper().split(".")[0]
    known = DATABENTO_ROOTS + DATABENTO_EXTRA_ROOTS
    if head in known:
        return head
    for r in sorted(known, key=len, reverse=True):
        if head.startswith(r):
            return r
    return head


def _px(v):
    """Scale a raw Databento fixed-point price to a float, or None if undefined."""
    if v is None:
        return None
    try:
        iv = int(v)
    except Exception:
        return None
    if abs(iv) >= _UNDEF:
        return None
    return iv * _PX_SCALE


def _session_key(ts_utc: dt.datetime) -> str:
    """A label for the CME 'trading day' so we know when to reset O/H/L.
    Globex opens 18:00 ET; anything from 18:00 ET belongs to the NEXT calendar
    day's session. We bucket by that boundary so session high/low reset cleanly
    once per trading day even though the server never restarts."""
    try:
        from zoneinfo import ZoneInfo
        et = ts_utc.astimezone(ZoneInfo("America/New_York"))
    except Exception:
        et = ts_utc.astimezone(dt.timezone(dt.timedelta(hours=-4)))
    d = et.date()
    if et.hour >= 18:
        d = d + dt.timedelta(days=1)
    return d.isoformat()


def _last_completed_session_key(now_utc: dt.datetime) -> str:
    """Session key of the most recent COMPLETED trading day (skips weekends).
    A holiday can make this one day too new; in that case a valid cached settle
    is refetched rather than a stale one being trusted, which is the safe side."""
    d = dt.date.fromisoformat(_session_key(now_utc)) - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def _hist_end_kwargs(h):
    """Clamp historical queries to the dataset's available end. Querying past
    the available range errors on some accounts, which silently strands the
    daily-% baseline on a stale tier."""
    try:
        rng = h.metadata.get_dataset_range(DATASET)
        end = rng.get("end") if isinstance(rng, dict) else getattr(rng, "end", None)
        if end:
            return {"end": str(end)}
    except Exception as e:
        print(f"  [db] dataset-range lookup failed (querying without end): {e}")
    return {}


def _session_open_utc() -> dt.datetime:
    """UTC datetime of the current Globex session open (18:00 ET boundary),
    used as the intraday-replay start so O/H/L are correct the moment we connect.
    Clamped to within the last ~23h (the live replay window)."""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        et = now.astimezone(ZoneInfo("America/New_York"))
        open_et = et.replace(hour=18, minute=0, second=0, microsecond=0)
        if et.hour < 18:
            open_et = open_et - dt.timedelta(days=1)
        start = open_et.astimezone(dt.timezone.utc)
    except Exception:
        start = now - dt.timedelta(hours=18)
    floor = now - dt.timedelta(hours=23)
    return max(start, floor)


class DatabentoMD:
    """Background live client maintaining a latest-quote snapshot per root."""

    def __init__(self, key: str):
        self._key = key
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._live = None
        # the separate live session that carries the extra roots, and its thread
        self._live_extra = None
        self._thread_extra = None
        # root -> {price, chg_pct, high, low, open, prev_close}
        self._quotes = {}
        # instrument_id -> root (filled from SymbolMappingMsg as it streams)
        self._id_to_root = {}
        # instrument_id -> the contract it is, e.g. 'MESH7'. Each bar's price is
        # stamped with the contract it came from, so a consumer that holds
        # positions (the futures lab) can see the quarterly roll.
        self._id_to_contract = {}
        # root -> prior-session settlement (for the daily % change), best-effort
        self._prev_close = {}
        # root -> the front contract the live feed resolved to, e.g. 'MNQ'->'MNQU6'.
        # The daily % baseline must come from this SAME contract month as the live
        # price; a continuous-symbol baseline can land on the just-expired contract
        # and throw the change off by the whole quarterly roll spread.
        self._root_to_contract = {}
        # root -> prior-session settle taken from the LIVE replay (authoritative
        # baseline for the daily %). The historical daily-bar API lags by days on
        # this account, so we read the prior session's settle-time close straight
        # off the licensed live feed instead.
        self._settle = {}
        # root -> session key ('YYYY-MM-DD') each settle belongs to (staleness checks)
        self._settle_sess = {}
        # root -> [(ts_epoch, price, high, low, open), ...] rolling session tape,
        # backfilled by the connect replay; feeds the free-tier delayed view
        self._hist = {}
        # root -> [(ts_epoch, close), ...] coarse 1-MINUTE tape kept ~26h, one
        # point per minute (last close wins within the minute). Tiny in memory
        # and spans whole sessions, which the fine tape cannot: it powers the
        # session-anchored SMT swings (Asia / London / New York ranges).
        self._mtape = {}
        # root -> close of the latest bar at/before 16:00 ET (the 3pm-CT settle)
        # in the session being accumulated; promoted to _settle at the rollover.
        self._sess_settle = {}
        # root -> session label currently accumulated (for O/H/L reset)
        self._sess = {}
        self._roots = list(DATABENTO_ROOTS)
        # extra roots streamed on their own session for Karasu (never the board)
        self._extra = list(DATABENTO_EXTRA_ROOTS)
        # wall-clock (epoch) of the most recent bar we received. Drives the
        # "is the market actually trading right now" freshness check: when bars
        # stop arriving (holiday early-close, weekend, maintenance, halt) this
        # stops advancing, so the dashboard can flip the board to CLOSED.
        self._last_recv = None
        # throttle for the on-disk baseline cache (see _persist_state)
        self._last_persist = 0.0
        # restore the prior-session settle from disk so the daily % is correct
        # immediately on boot, including Monday morning after the weekend.
        self._load_state()

    # ---- persisted daily-% baseline (survives restarts + the weekend) -------
    def _load_state(self):
        """Restore the daily-% baseline (prior settle, the in-progress settle,
        and session labels) from disk so the % is correct the moment the server
        boots, including Monday after the weekend. Ignored if the cache is older
        than 4 days; the live feed overrides it as soon as a session rolls."""
        try:
            with open(_SETTLE_CACHE, "r") as fh:
                blob = json.load(fh)
            if time.time() - float(blob.get("saved", 0)) > 4 * 86400:
                return
            def _clean(d):
                out = {}
                for k, v in (d or {}).items():
                    if (k in self._roots or k in self._extra) and isinstance(v, (int, float)) and v > 0:
                        out[k] = float(v)
                return out
            sess_map = blob.get("settle_sess") or {}
            _now_utc = dt.datetime.now(dt.timezone.utc)
            expected = _last_completed_session_key(_now_utc)
            current  = _session_key(_now_utc)
            # CME disseminates final settlement statistics at/after the 18:00 ET
            # reopen, so a settle that BELONGS to the completed session can carry
            # the NEXT session's stamp (its dissemination timestamp). Accept a
            # stamp of the last completed OR the current session; both refer to
            # the baseline for the session in progress. Only genuinely older
            # stamps are stale. Strict equality here dropped a correct baseline
            # at every boot and re-bought the statistics query to refetch it.
            _valid = (expected, current)
            loaded = _clean(blob.get("settle"))
            for k in list(loaded.keys()):
                stamp = sess_map.get(k)
                if not isinstance(stamp, str):
                    print(f"  [db] cached settle for {k} has no session stamp: refetching baseline")
                    loaded.pop(k)
                elif stamp not in _valid:
                    print(f"  [db] cached settle for {k} is from {stamp}, expected {expected} or {current}: dropping stale baseline")
                    loaded.pop(k)
                else:
                    self._settle_sess[k] = stamp
            self._settle.update(loaded)
            self._sess_settle.update(_clean(blob.get("sess_settle")))
            for k, v in (blob.get("sess") or {}).items():
                if (k in self._roots or k in self._extra) and isinstance(v, str):
                    self._sess[k] = v
            if self._settle:
                print("  [db] restored prior settle from cache: "
                      + ", ".join(f"{k}={v:.2f}" for k, v in self._settle.items()))
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"  [db] settle cache load skipped: {e}")

    def _persist_state(self, force=False):
        """Snapshot the daily-% baseline state to disk (best-effort, throttled).
        Called while holding self._lock, so it must NOT re-acquire the lock."""
        try:
            now = time.time()
            if not force and now - self._last_persist < 45:
                return
            self._last_persist = now
            blob = {"saved": now,
                    "settle": {k: v for k, v in self._settle.items() if v},
                    "settle_sess": {k: v for k, v in self._settle_sess.items() if v},
                    "sess_settle": {k: v for k, v in self._sess_settle.items() if v},
                    "sess": dict(self._sess)}
            tmp = _SETTLE_CACHE + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(blob, fh)
            os.replace(tmp, _SETTLE_CACHE)
        except Exception as e:
            print(f"  [db] settle cache save skipped: {e}")

    # ---- prior-session close (for chg_pct) ---------------------------------
    def _fetch_prev_closes(self):
        """Best-effort: pull the last completed daily close per root from the
        historical API so the daily % matches a chart's 'change vs prior settle'.
        If this fails, chg_pct falls back to change-vs-session-open (still sane,
        just measured from the open instead of the prior settlement)."""
        if db is None or not self._key:
            return
        try:
            now = dt.datetime.now(dt.timezone.utc)
            start = (now - dt.timedelta(days=8)).date().isoformat()
            syms = [_cont(r) for r in self._roots]
            h = db.Historical(self._key)
            data = h.timeseries.get_range(
                dataset=DATASET, schema="ohlcv-1d",
                stype_in="continuous", symbols=syms, start=start,
                **_hist_end_kwargs(h),
            )
            df = data.to_df()           # prices come back as scaled floats
            if df is None or len(df) == 0:
                return
            today_key = _session_key(now)
            # 'symbol' column carries the (resolved) contract when mapped
            sym_col = "symbol" if "symbol" in df.columns else None
            best = {}   # root -> (session_key, close): keep the MOST RECENT completed
            for _, row in df.iterrows():
                cont = str(row[sym_col]) if sym_col else None
                root = _root_of(cont) if cont else None
                if root not in self._roots:
                    continue
                close = row.get("close")
                if close is None:
                    continue
                try:
                    ts_utc = row.name.to_pydatetime().astimezone(dt.timezone.utc)
                    skey = _session_key(ts_utc)
                except Exception:
                    continue
                if skey >= today_key:          # skip the still-forming current session
                    continue
                prev = best.get(root)
                if prev is None or skey > prev[0]:   # latest completed session wins
                    best[root] = (skey, float(close))
            for root, (skey, close) in best.items():
                self._prev_close[root] = close
            if self._prev_close:
                print("  [db] prev closes (vs prior settle): "
                      + ", ".join(f"{k}={v:.2f}" for k, v in self._prev_close.items()))
            else:
                cols = list(df.columns)[:8]
                print(f"  [db] prev-close fetch returned no usable rows "
                      f"(df rows={len(df)}, cols={cols}) - falling back to session open")
        except Exception as e:
            print(f"  [db] prev-close fetch failed (chg vs open instead): {e}")

    def _refresh_prev_for_contracts(self, only=None):
        """Wait for the live feed to resolve the front contracts, then re-pull
        the prior settle for those EXACT contracts. Runs once per connection in a
        daemon thread so it never blocks the stream. `only` limits the work to
        one session's roots: the board's by default, the extra roots when their
        own session asks. Each group is queried on its own, so the extra roots
        can never change or break the board's baseline queries."""
        group = list(only) if only else list(self._roots)
        for _ in range(24):                       # up to ~12s for mappings to land
            time.sleep(0.5)
            with self._lock:
                have = {r: c for r, c in self._root_to_contract.items() if c and r in group}
            if len(have) >= len(group):
                break
        with self._lock:
            contracts = {r: c for r, c in self._root_to_contract.items() if c and r in group}
        if contracts:
            self._fetch_settlement_stats(contracts)          # authoritative official settle
            with self._lock:
                missing = {r: c for r, c in contracts.items() if not self._settle.get(r)}
            if missing:
                self._fetch_prev_settle_intraday(missing)     # 1m-bar close at 16:00 ET
            with self._lock:
                missing = {r: c for r, c in contracts.items()
                           if not (self._settle.get(r) or self._prev_close.get(r))}
            if missing:
                self._fetch_prev_closes_for_contracts(missing)  # lagging daily, last resort

    def _fetch_prev_closes_for_contracts(self, contracts):
        """Pull each root's prior-session close for the SPECIFIC front contract
        the live feed resolved to (e.g. MNQ -> 'MNQU6'), so the daily-% baseline
        is the same contract month as the live price. This is what removes the
        roll-spread error a continuous-symbol baseline leaves right after a
        quarterly roll. Best-effort: on any failure the existing baseline stays."""
        if db is None or not self._key:
            return
        try:
            now = dt.datetime.now(dt.timezone.utc)
            start = (now - dt.timedelta(days=8)).date().isoformat()
            sym_to_root, syms = {}, []
            for root, contract in contracts.items():
                c = (contract or "").upper().strip()
                if c and "." not in c:            # a resolved raw symbol, not 'MNQ.c.0'
                    sym_to_root[c] = root
                    syms.append(c)
            if not syms:
                return
            h = db.Historical(self._key)
            data = h.timeseries.get_range(
                dataset=DATASET, schema="ohlcv-1d",
                stype_in="raw_symbol", symbols=syms, start=start,
                **_hist_end_kwargs(h),
            )
            df = data.to_df()
            if df is None or len(df) == 0:
                return
            today_key = _session_key(now)
            sym_col = "symbol" if "symbol" in df.columns else None
            best = {}                             # root -> (session_key, close)
            for _, row in df.iterrows():
                sym = str(row[sym_col]).upper() if sym_col else None
                root = sym_to_root.get(sym)
                if root is None:
                    continue
                close = row.get("close")
                if close is None:
                    continue
                try:
                    ts_utc = row.name.to_pydatetime().astimezone(dt.timezone.utc)
                    skey = _session_key(ts_utc)
                except Exception:
                    continue
                if skey >= today_key:             # skip the still-forming session
                    continue
                prev = best.get(root)
                if prev is None or skey > prev[0]:
                    best[root] = (skey, float(close))
            if not best:
                return
            with self._lock:
                for root, (skey, close) in best.items():
                    self._prev_close[root] = close
                    q = self._quotes.get(root)    # correct the live quote right away
                    if q and close:
                        q["prev_close"] = close
                        try:
                            q["chg_pct"] = (q["price"] - close) / close * 100.0
                        except Exception:
                            pass
            print("  [db] prev closes (front contract): "
                  + ", ".join(f"{contracts.get(r, r)}={v[1]:.2f}" for r, v in best.items()))
        except Exception as e:
            print(f"  [db] front-contract prev-close fetch failed (keeping prior base): {e}")

    def _apply_settle(self, root, price, skey=None):
        """Set root's daily-% baseline, rejecting a value wildly off the live price
        (a scaling or wrong-contract artifact) so a bad settle never throws the
        percentage off. Returns True if applied. Assumes self._lock is held."""
        try:
            price = float(price)
        except Exception:
            return False
        if price != price or price <= 0:
            return False
        q = self._quotes.get(root)
        if q and q.get("price"):
            try:
                if abs(price - q["price"]) / q["price"] > 0.30:
                    print(f"  [db] {root}: rejected settle {price:.2f} "
                          f"(>30% off live {q['price']:.2f})")
                    return False
            except Exception:
                pass
        self._settle[root] = price
        if skey:
            self._settle_sess[root] = skey
        if q and price:
            q["prev_close"] = price
            try:
                q["chg_pct"] = (q["price"] - price) / price * 100.0
            except Exception:
                pass
        return True

    def _fetch_settlement_stats(self, contracts):
        """Authoritative prior-session settlement from Databento's statistics feed
        (stat_type SETTLEMENT_PRICE). This is the exact number a chart or broker
        measures the daily % from, so it is the most accurate baseline available.
        Best-effort: on any issue the caller falls through to the 1m-bar settle."""
        if db is None or not self._key:
            return
        try:
            now = dt.datetime.now(dt.timezone.utc)
            start = (now - dt.timedelta(days=6)).date().isoformat()
            sym_to_root, syms = {}, []
            for root, contract in contracts.items():
                c = (contract or "").upper().strip()
                if c and "." not in c:
                    sym_to_root[c] = root
                    syms.append(c)
            if not syms:
                return
            h = db.Historical(self._key)
            data = h.timeseries.get_range(
                dataset=DATASET, schema="statistics",
                stype_in="raw_symbol", symbols=syms, start=start,
                **_hist_end_kwargs(h),
            )
            df = data.to_df()
            if df is None or len(df) == 0:
                print("  [db] statistics query returned 0 rows")
                return
            print(f"  [db] statistics query returned {len(df)} rows")
            sym_col = "symbol" if "symbol" in df.columns else None
            SETTLE = 3   # StatType.SETTLEMENT_PRICE
            best = {}    # root -> (ts, price): most recent settlement
            for _, row in df.iterrows():
                try:
                    if int(row.get("stat_type")) != SETTLE:
                        continue
                except Exception:
                    continue
                ua = row.get("update_action")
                if ua is not None:
                    try:
                        if int(ua) != 1:            # 1 = Added; skip deletes
                            continue
                    except Exception:
                        pass
                sym = str(row[sym_col]).upper() if sym_col else None
                root = sym_to_root.get(sym)
                if root is None:
                    continue
                try:
                    price = float(row.get("price"))
                except Exception:
                    continue
                if price != price or price <= 0:
                    continue
                try:
                    ts = row.name.to_pydatetime()
                except Exception:
                    ts = None
                prev = best.get(root)
                if prev is None or (ts is not None and (prev[0] is None or ts > prev[0])):
                    best[root] = (ts, price)
            if not best:
                print("  [db] no settlement-price rows matched (stat_type 3)")
                return
            applied = {}
            with self._lock:
                for root, (ts, price) in best.items():
                    skey = None
                    if ts is not None:
                        tsu = ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc)
                        skey = _session_key(tsu.astimezone(dt.timezone.utc))
                    if self._apply_settle(root, price, skey):
                        applied[root] = price
                if applied:
                    self._persist_state(force=True)
            if applied:
                print("  [db] official settlement (statistics): "
                      + ", ".join(f"{contracts.get(r, r)}={v:.2f}" for r, v in applied.items()))
        except Exception as e:
            print(f"  [db] settlement-stats fetch failed (using bar settle): {e}")

    def _fetch_prev_settle_intraday(self, contracts):
        """Reliable prior-session settle for the daily-% baseline, read from
        intraday ohlcv-1m history. The daily-bar API lags days on this account,
        which is what strands the % on the session-open fallback (a small, wrong
        number). For each front contract we take the close of the last 1-min bar
        at or before 16:00 ET of the most recent COMPLETED session, matching how
        the live stream captures the settle. Populates self._settle, which takes
        precedence over prev_close, so the daily % lines up with a futures chart."""
        if db is None or not self._key:
            return
        try:
            now = dt.datetime.now(dt.timezone.utc)
            start = (now - dt.timedelta(days=5)).date().isoformat()
            sym_to_root, syms = {}, []
            for root, contract in contracts.items():
                c = (contract or "").upper().strip()
                if c and "." not in c:
                    sym_to_root[c] = root
                    syms.append(c)
            if not syms:
                return
            h = db.Historical(self._key)
            data = h.timeseries.get_range(
                dataset=DATASET, schema="ohlcv-1m",
                stype_in="raw_symbol", symbols=syms, start=start,
                **_hist_end_kwargs(h),
            )
            df = data.to_df()
            if df is None or len(df) == 0:
                return
            today_key = _session_key(now)
            try:
                from zoneinfo import ZoneInfo
                NY = ZoneInfo("America/New_York")
            except Exception:
                NY = dt.timezone(dt.timedelta(hours=-4))
            sym_col = "symbol" if "symbol" in df.columns else None
            # root -> (session_key, et_minute, close): latest completed session, last bar <= 16:00 ET
            best = {}
            for _, row in df.iterrows():
                sym = str(row[sym_col]).upper() if sym_col else None
                root = sym_to_root.get(sym)
                if root is None:
                    continue
                close = row.get("close")
                if close is None:
                    continue
                try:
                    ts_utc = row.name.to_pydatetime().astimezone(dt.timezone.utc)
                    skey = _session_key(ts_utc)
                    et = ts_utc.astimezone(NY)
                except Exception:
                    continue
                if skey >= today_key:
                    continue
                if (et.hour, et.minute) > (16, 0):
                    continue
                mins = et.hour * 60 + et.minute
                prev = best.get(root)
                if prev is None or skey > prev[0] or (skey == prev[0] and mins > prev[1]):
                    best[root] = (skey, mins, float(close))
            if not best:
                return
            applied = {}
            with self._lock:
                for root, (skey, mins, close) in best.items():
                    if self._apply_settle(root, close, skey):
                        applied[root] = close
                if applied:
                    self._persist_state(force=True)
            if applied:
                print("  [db] prior settle (intraday 16:00 ET): "
                      + ", ".join(f"{contracts.get(r, r)}={v:.2f}" for r, v in applied.items()))
        except Exception as e:
            print(f"  [db] intraday prior-settle fetch failed (keeping base): {e}")

    # ---- stream handling ---------------------------------------------------
    def _handle(self, record):
        """Callback for every live record. We only care about two kinds:
        symbol mappings (instrument_id -> 'MNQ.c.0') and 1-min OHLCV bars."""
        try:
            # SymbolMappingMsg: learn which numeric instrument is which root
            si = getattr(record, "stype_in_symbol", None)
            if si is not None:
                so = getattr(record, "stype_out_symbol", None)   # resolved contract e.g. 'MNQU6'
                iid = getattr(record, "instrument_id", None)
                if iid is None:
                    hd = getattr(record, "hd", None)
                    iid = getattr(hd, "instrument_id", None)
                root = _root_of(si)
                if iid is not None:
                    self._id_to_root[int(iid)] = root
                    if so:
                        self._id_to_contract[int(iid)] = str(so).upper()
                if so and (root in self._roots or root in self._extra):
                    with self._lock:
                        self._root_to_contract[root] = str(so).upper()
                return

            # OHLCVMsg: open/high/low/close present; price-only records skipped
            if not (hasattr(record, "close") and hasattr(record, "open")
                    and hasattr(record, "high") and hasattr(record, "low")):
                return
            iid = getattr(record, "instrument_id", None)
            if iid is None:
                hd = getattr(record, "hd", None)
                iid = getattr(hd, "instrument_id", None)
            root = self._id_to_root.get(int(iid)) if iid is not None else None
            if not root:
                return

            o = _px(getattr(record, "open", None))
            hi = _px(getattr(record, "high", None))
            lo = _px(getattr(record, "low", None))
            c = _px(getattr(record, "close", None))
            if c is None:
                return

            # which trading day this bar belongs to (O/H/L reset) + its ET
            # wall-clock, so we can find the prior session's settle-time bar
            ts_ns = getattr(record, "ts_event", None)
            try:
                ts_utc = dt.datetime.fromtimestamp(int(ts_ns) / 1e9, dt.timezone.utc)
                skey = _session_key(ts_utc)
            except Exception:
                ts_utc = dt.datetime.now(dt.timezone.utc)
                skey = self._sess.get(root)
            try:
                from zoneinfo import ZoneInfo
                et = ts_utc.astimezone(ZoneInfo("America/New_York"))
            except Exception:
                et = ts_utc.astimezone(dt.timezone(dt.timedelta(hours=-4)))
            at_or_before_settle = (et.hour, et.minute) <= (16, 0)   # <= 4:00pm ET
            today_key = _session_key(dt.datetime.now(dt.timezone.utc))

            with self._lock:
                q = self._quotes.get(root)
                new_session = (q is None) or (self._sess.get(root) != skey)
                if new_session:
                    # Promote the session we're leaving: if it's a COMPLETED prior
                    # session, its settle-time close is the baseline for the daily %.
                    old_skey = self._sess.get(root)
                    cand = self._sess_settle.get(root)
                    if old_skey and cand and old_skey < today_key:
                        self._settle[root] = cand
                        self._settle_sess[root] = old_skey
                        self._persist_state(force=True)
                    self._sess[root] = skey
                    self._sess_settle[root] = None
                    q = {"price": c,
                         "asof": ts_utc.timestamp(),
                         "open": o if o is not None else c,
                         "high": hi if hi is not None else c,
                         "low": lo if lo is not None else c,
                         "chg_pct": 0.0,
                         "prev_close": self._settle.get(root, 0.0)}
                else:
                    q["price"] = c
                    # when the bar behind this price happened. A reconnect
                    # replays the day through this handler, so a consumer that
                    # must not act on an old price (the futures lab) checks this.
                    q["asof"] = ts_utc.timestamp()
                    if hi is not None:
                        q["high"] = max(q.get("high", hi), hi)
                    if lo is not None:
                        q["low"] = min(q.get("low", lo) or lo, lo)
                # the contract this price came from (the lab watches it for the roll)
                q["contract"] = self._id_to_contract.get(int(iid))
                # rolling tape for the delayed (free-tier) view
                tape = self._hist.setdefault(root, [])
                try:
                    tape.append((ts_utc.timestamp(), q["price"],
                                 q.get("high"), q.get("low"), q.get("open")))
                except Exception:
                    pass
                # Trim by AGE so the free-tier shift always has enough tape at
                # any bar granularity (a count cap holds only minutes at 1s bars).
                if len(tape) >= 200 and (len(tape) % 200 == 0):
                    try:
                        cut = ts_utc.timestamp() - _TAPE_KEEP_SEC
                        k = 0
                        while k < len(tape) and tape[k][0] < cut:
                            k += 1
                        if k:
                            del tape[:k]
                    except Exception:
                        if len(tape) > 20000:
                            del tape[:10000]
                # Coarse 1-minute tape for session-anchored SMT swings: append a
                # point when the minute changes, otherwise refresh the minute's
                # close, and trim past ~26 hours.
                try:
                    mt = self._mtape.setdefault(root, [])
                    _t0 = ts_utc.timestamp()
                    if (not mt) or int(mt[-1][0] // 60) != int(_t0 // 60):
                        mt.append((_t0, q["price"]))
                        if len(mt) > 1700:
                            _cutm = _t0 - 26 * 3600
                            k = 0
                            while k < len(mt) and mt[k][0] < _cutm:
                                k += 1
                            if k:
                                del mt[:k]
                    else:
                        mt[-1] = (_t0, q["price"])
                except Exception:
                    pass
                # remember this session's settle-time close (last bar at/before 4pm ET)
                if at_or_before_settle:
                    self._sess_settle[root] = c
                    self._persist_state()
                # daily % vs the prior session's settle. Prefer the live-derived
                # settle, then the historical prior close, then (only if neither is
                # available) fall back transparently to change-from-session-open.
                pc = self._settle.get(root) or self._prev_close.get(root) or 0.0
                base = pc or q.get("open")
                if base:
                    q["prev_close"] = pc or q.get("prev_close", 0.0)
                    try:
                        q["chg_pct"] = (c - base) / base * 100.0
                    except Exception:
                        q["chg_pct"] = 0.0
                self._quotes[root] = q
                self._last_recv = time.time()
        except Exception as e:
            print(f"  [db] record handler error: {e}")

    def _run(self):
        """Connect, subscribe with session replay, stream forever; reconnect on
        drop. All failures are caught so a feed hiccup never takes down the app
        (the dashboard simply keeps its last numbers / proxy fallback)."""
        while self._running:
            if db is None:
                print("  [db] databento package not installed (pip install databento)")
                return
            try:
                # NOTE: do NOT wipe self._settle / self._sess_settle here. A
                # reconnect must preserve the prior-session settle, otherwise the
                # daily-% baseline is lost and the board falls back to
                # change-from-session-open until the next settle rolls over.
                live = db.Live(key=self._key)
                self._live = live
                syms = [_cont(r) for r in self._roots]
                # Replay far enough back to include the PRIOR session's settle-time
                # bar so the daily-% baseline is taken from the live feed itself.
                # Try the long window first; fall back to a shorter replay (current
                # session O/H/L still correct), then live-from-now.
                now = dt.datetime.now(dt.timezone.utc)
                # Databento's live intraday replay cannot start before the current
                # UTC day; a start before today 00:00 UTC is rejected at stream
                # start with "Invalid start time", which the subscribe loop cannot
                # catch (the gateway validates AFTER subscribe), so we would loop
                # forever without data. Clamp every replay candidate to >= today
                # 00:00 UTC. The prior-session settle for the daily-% baseline comes
                # from the historical tiers, not this replay.
                if getattr(self, "_no_replay", False):
                    starts = [None]                       # live-from-now (self-healed)
                else:
                    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
                    _cands = [max(now - dt.timedelta(hours=22), day0),
                              max(_session_open_utc(), day0)]
                    _seen = set(); starts = []
                    for _t in _cands:
                        _k = _t.isoformat()
                        if _k not in _seen:
                            _seen.add(_k); starts.append(_k)
                    starts.append(None)                   # live-from-now fallback
                subscribed = False
                for st in starts:
                    try:
                        kw = dict(dataset=DATASET, schema="ohlcv-1m",
                                  stype_in="continuous", symbols=syms)
                        if st:
                            kw["start"] = st
                        live.subscribe(**kw)
                        subscribed = True
                        print(f"  [db] subscribed ohlcv-1m (replay start={st or 'now'})")
                        break
                    except Exception as e_sub:
                        print(f"  [db] subscribe start={st or 'now'} rejected ({e_sub})")
                if not subscribed:
                    raise RuntimeError("all ohlcv-1m subscribe attempts failed")
                # Provenance print: the resolved bar schema and where it came
                # from. An env override here silently pins the feed to 1-minute
                # bars, which is invisible without this line.
                _sch_env = (os.getenv("DATABENTO_SCHEMA") or "").strip()
                print(f"  [db] bar schema: {DATABENTO_SCHEMA} "
                      f"({'env override: ' + _sch_env if _sch_env else 'code default'})")
                # Second, finer live subscription from NOW (no replay) so the
                # snapshot ticks second by second. The 1m replay above already
                # rebuilt the session O/H/L and settle; this only adds forward
                # ticks. Best-effort: on failure we keep running on 1m bars.
                if DATABENTO_SCHEMA == "ohlcv-1s":
                    try:
                        live.subscribe(dataset=DATASET, schema="ohlcv-1s",
                                       stype_in="continuous", symbols=syms)
                        print("  [db] subscribed ohlcv-1s (live ticks)")
                    except Exception as e_1s:
                        print(f"  [db] ohlcv-1s subscribe failed ({e_1s}) - staying on 1m bars")
                live.add_callback(self._handle)
                print(f"  [db] live: {DATASET} {DATABENTO_SCHEMA} {syms} (roll={DATABENTO_ROLL})")
                live.start()
                # Prime the prior-session settle (official settlement -> 16:00 ET
                # bar -> daily) so the daily % is measured from the settle the
                # chart uses, not from the session open. Daemon thread: never
                # blocks the stream. Without this the baseline is never fetched
                # and the board reads change-from-open.
                threading.Thread(target=self._refresh_prev_for_contracts,
                                 daemon=True).start()
                live.block_for_close()
                self._err_streak = 0          # clean close: replay is healthy
                self._no_replay = False
            except Exception as e:
                print(f"  [db] stream error: {e}")
                self._err_streak = getattr(self, "_err_streak", 0) + 1
                if self._err_streak >= 3 and not getattr(self, "_no_replay", False):
                    self._no_replay = True
                    print("  [db] repeated stream errors -> falling back to live-from-now")
            finally:
                self._live = None
            if self._running:
                time.sleep(5)   # brief backoff, then reconnect

    def _run_extra(self):
        """A second, separate live session for the extra roots (natural gas,
        Brent, cattle, hogs: see DATABENTO_EXTRA_ROOTS). It shares _handle and
        the per-root state with the board's session, but it has its own
        connection and its own reconnect loop, so a problem with an extra
        contract can never take the board down. On errors it backs off up to 5
        minutes instead of hammering the gateway."""
        fails = 0
        no_replay = False
        while self._running and self._extra:
            if db is None:
                return
            try:
                live = db.Live(key=self._key)
                self._live_extra = live
                syms = [_cont(r) for r in self._extra]
                # same replay rule as the board: never before today 00:00 UTC
                starts = [None]
                if not no_replay:
                    now = dt.datetime.now(dt.timezone.utc)
                    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
                    starts = [max(_session_open_utc(), day0).isoformat(), None]
                subscribed = False
                for st in starts:
                    try:
                        kw = dict(dataset=DATASET, schema="ohlcv-1m",
                                  stype_in="continuous", symbols=syms)
                        if st:
                            kw["start"] = st
                        live.subscribe(**kw)
                        subscribed = True
                        break
                    except Exception as e_sub:
                        print(f"  [db] extra roots: subscribe start={st or 'now'} rejected ({e_sub})")
                if not subscribed:
                    raise RuntimeError("all ohlcv-1m subscribe attempts failed")
                if DATABENTO_SCHEMA == "ohlcv-1s":
                    try:
                        live.subscribe(dataset=DATASET, schema="ohlcv-1s",
                                       stype_in="continuous", symbols=syms)
                    except Exception as e_1s:
                        print(f"  [db] extra roots: ohlcv-1s subscribe failed ({e_1s}) - staying on 1m bars")
                live.add_callback(self._handle)
                print(f"  [db] extra roots live: {DATASET} {DATABENTO_SCHEMA} {syms} (own session)")
                live.start()
                threading.Thread(target=self._refresh_prev_for_contracts,
                                 args=(list(self._extra),), daemon=True).start()
                live.block_for_close()
                fails = 0
                no_replay = False
            except Exception as e:
                fails += 1
                print(f"  [db] extra roots stream error: {e}")
                if fails >= 3 and not no_replay:
                    no_replay = True
                    print("  [db] extra roots: repeated errors -> live-from-now")
            finally:
                self._live_extra = None
            if self._running:
                time.sleep(min(300, 5 * (2 ** min(fails, 6))))

    # ---- public API --------------------------------------------------------
    def start(self, roots=None):
        """Begin streaming (idempotent: the socket starts only once)."""
        if db is None or not self._key:
            return
        if roots:
            # keep only roots we know are on this dataset
            self._roots = [r for r in roots if r in DATABENTO_ROOTS] or list(DATABENTO_ROOTS)
        # The _running check-then-set must be atomic: two threads arriving
        # together could otherwise both pass the check and spawn two stream
        # threads inside one client (a second paid connection).
        with self._lock:
            if self._running:
                return
            self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if self._extra:
            self._thread_extra = threading.Thread(target=self._run_extra, daemon=True)
            self._thread_extra.start()

    def stop(self):
        self._running = False
        for live in (self._live, self._live_extra):
            if live is not None:
                try:
                    live.stop()
                except Exception:
                    pass

    def status(self) -> dict:
        """Operator telemetry for the admin console: is the licensed stream
        live, at what bar granularity, how many roots are streaming, how many
        settle baselines are primed, and how many seconds since the last tick.
        Read-only and lock-guarded; safe to poll."""
        now = time.time()
        with self._lock:
            roots_live = sorted(r for r, c in self._root_to_contract.items() if c)
            settle_primed = sorted(k for k, v in self._settle.items() if v)
            symbols = len(self._quotes)
            last = self._last_recv
        age = round(now - last, 1) if isinstance(last, (int, float)) else None
        return {
            "running": bool(self._running),
            "schema": DATABENTO_SCHEMA,
            "roots_live": roots_live,
            "roots_count": len(roots_live),
            "settle_primed": settle_primed,
            "settle_count": len(settle_primed),
            "symbols": symbols,
            "last_tick_age_sec": age,
        }

    def get(self, roots) -> dict:
        """Return {root: {price, chg_pct, high, low, open, prev_close}} for the
        requested roots, reading the latest snapshot (non-blocking)."""
        out = {}
        with self._lock:
            for r in roots:
                if r in self._quotes:
                    out[r] = dict(self._quotes[r])
        return out

    def prior(self, roots) -> dict:
        """The last settled price of each root that has NOT traded yet this
        session: {root: {price, basis, session}}. Cattle and hogs trade a short
        day session, so overnight their board is empty; Karasu shows this in
        its place, marked as a closed market and never as a live price. basis
        is "settle" for the official settlement (session = that trading day)
        or "close" for the lagging daily close used when no settlement is in
        hand."""
        out = {}
        with self._lock:
            for r in roots:
                q = self._quotes.get(r)
                if q and q.get("price"):
                    continue
                settle = self._settle.get(r)
                price = settle or self._prev_close.get(r)
                if not price:
                    continue
                out[r] = {"price": price, "basis": "settle" if settle else "close",
                          "session": self._settle_sess.get(r) if settle else None}
        return out

    def last_ts(self, roots) -> dict:
        """Epoch time of each root's newest bar, {root: ts}. Bars exist only for
        intervals that traded, so this is when the contract last traded: the
        honest per-contract freshness stamp (cattle and hogs keep much shorter
        hours than the index futures, so one feed-wide age cannot label them)."""
        out = {}
        with self._lock:
            for r in roots:
                tape = self._hist.get(r)
                if tape:
                    out[r] = tape[-1][0]
        return out

    def series(self, roots, seconds: float = 3600.0) -> dict:
        """Recent price tape per root as ascending (ts_epoch, price) pairs, up
        to `seconds` back. Powers the SMT swing engine server-side. The stored
        high/low columns on the tape are session-cumulative, so swing analysis
        reads the close series, which is honest at 1-second granularity."""
        cutoff = time.time() - max(60.0, float(seconds))
        out = {}
        with self._lock:
            for r in roots:
                tape = self._hist.get(r) or []
                pts = [(it[0], it[1]) for it in tape
                       if it[0] >= cutoff and it[1]]
                if pts:
                    out[r] = pts
        return out

    def minute_series(self, roots, since_ts: float) -> dict:
        """Coarse 1-minute close tape per root since `since_ts`, ascending
        (ts_epoch, price) pairs, ~26h retained. Session-anchored SMT swings
        read this: session windows span hours, where 1-minute closes are the
        honest granularity and the fine tape is too short."""
        out = {}
        with self._lock:
            for r in roots:
                mt = self._mtape.get(r) or []
                pts = [(t, pr) for t, pr in mt if t >= since_ts and pr]
                if pts:
                    out[r] = pts
        return out

    def get_delayed(self, roots, delay_sec: float) -> dict:
        """Time-shifted snapshot for the free tier: the SAME licensed CME tape,
        served at least delay_sec behind live. Never under-delays: if nothing on
        the tape is old enough yet, the root is omitted. The daily % is
        recomputed at serve time against the current prior-session settle, so
        the delayed % matches what the live board showed at that moment."""
        cutoff = time.time() - max(0.0, float(delay_sec))
        out = {}
        with self._lock:
            for r in roots:
                tape = self._hist.get(r)
                if not tape:
                    continue
                pick = None
                for item in reversed(tape):
                    if item[0] <= cutoff:
                        pick = item
                        break
                if pick is None:
                    continue
                ts, price, hi, lo, op = pick
                pc = self._settle.get(r) or self._prev_close.get(r) or 0.0
                if pc:
                    chg = (price - pc) / pc * 100.0
                elif op:
                    chg = (price - op) / op * 100.0
                else:
                    chg = 0.0
                out[r] = {"price": price, "chg_pct": chg,
                          "high": hi if hi is not None else price,
                          "low": lo if lo is not None else price,
                          "open": op if op is not None else price,
                          "prev_close": pc, "delayed_asof": ts}
        return out

    def seconds_since_last_bar(self):
        """Age in seconds of the most recent bar we received, or None if we've
        never received one. A large/None value means the feed is quiet, i.e. the
        market is not trading right now (holiday close, weekend, maintenance,
        or a halt). This is the freshness signal the status layer trusts over
        any hardcoded clock, since CME holiday hours shift year to year."""
        with self._lock:
            if self._last_recv is None:
                return None
            return time.time() - self._last_recv


# module-level singleton the quotes layer imports
_client: Optional[DatabentoMD] = None


_client_lock = threading.Lock()


def get_client(key: str = "") -> DatabentoMD:
    """Process-wide singleton, double-check locked. Without the lock, the boot
    warmer and the first HTTP request can race through `if _client is None`
    in the same instant, each construct a client, and the loser's live stream
    keeps running ORPHANED: an invisible second CME connection billing usage
    forever. The boot log showed exactly that (every connect line doubled)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = DatabentoMD(key or DATABENTO_API_KEY)
    return _client


def feed_age():
    """Seconds since the live feed last produced a bar, or None if the stream
    hasn't started / no bars yet. Lets the quotes layer decide whether the CME
    market is actually trading right now without trusting a fixed clock."""
    if _client is None:
        return None
    try:
        return _client.seconds_since_last_bar()
    except Exception:
        return None


if __name__ == "__main__":
    # Manual smoke test:
    #   DATABENTO_API_KEY=... python korvus_databento.py
    # FULL DIAGNOSTIC (prints every baseline source side by side):
    #   DATABENTO_API_KEY=... python korvus_databento.py --diag
    import sys
    DIAG = "--diag" in sys.argv
    if not DATABENTO_API_KEY:
        print("DATABENTO_API_KEY not set - dormant, nothing to test.")
        raise SystemExit(0)
    roots = ["MNQ", "MES", "MYM", "M2K", "CL", "GC", "ZN", "6E"]
    if DIAG:
        print("=== KORVUS DATABENTO DIAGNOSTIC ===")
        print(f"dataset={DATASET}  key=...{DATABENTO_API_KEY[-4:]}  roots={','.join(roots)}")
        print(f"expected prior-settle session: {_last_completed_session_key(dt.datetime.now(dt.timezone.utc))}")
        try:
            with open(_SETTLE_CACHE) as fh:
                print("settle cache on disk: " + fh.read().strip())
        except FileNotFoundError:
            print("settle cache on disk: (none)")
        except Exception as e:
            print(f"settle cache on disk: unreadable ({e})")
        if db is not None:
            try:
                rng = db.Historical(DATABENTO_API_KEY).metadata.get_dataset_range(DATASET)
                print(f"historical availability: {rng}")
            except Exception as e:
                print(f"historical availability lookup FAILED: {e}")
    c = get_client()
    c.start(roots)
    print("connecting + replaying session... (give it ~15s for the first bars)")
    if DIAG:
        for _ in range(30):
            time.sleep(0.5)
            with c._lock:
                have = {r: k for r, k in c._root_to_contract.items() if k}
            if len(have) >= len(roots):
                break
        with c._lock:
            contracts = {r: k for r, k in c._root_to_contract.items() if k}
        print("resolved contracts: " + (", ".join(f"{r}={contracts.get(r, '?')}" for r in roots)))
        if contracts:
            print("--- tier 1: official settlement (statistics schema) ---")
            c._fetch_settlement_stats(contracts)
            print("--- tier 2: intraday 16:00 ET bar (ohlcv-1m) ---")
            c._fetch_prev_settle_intraday(contracts)
            print("--- tier 3: daily bars, may lag (ohlcv-1d) ---")
            c._fetch_prev_closes_for_contracts(contracts)
        else:
            print("NO CONTRACTS RESOLVED: live feed is not mapping symbols (subscription/entitlement)")
    try:
        for i in range(3 if DIAG else 12):
            time.sleep(5)
            snap = c.get(roots)
            if not snap:
                print(f"  [{(i+1)*5:>3}s] no bars yet...")
                continue
            print(f"  --- snapshot at {(i+1)*5}s ---")
            print(f"  {'root':5} {'contract':9} {'prev_close':>11} {'price':>11} {'chg%':>8}")
            for r in roots:
                q = snap.get(r)
                if not q:
                    continue
                pc = q.get("prev_close") or 0
                contract = c._root_to_contract.get(r, "?")
                base_note = "" if pc else "  (no prior settle -> chg vs session open)"
                print(f"  {r:5} {contract:9} {pc:>11.2f} {q.get('price',0):>11.2f} "
                      f"{q.get('chg_pct',0):>+7.2f}%{base_note}")
        if DIAG:
            print("--- baseline summary (which number the board measures from) ---")
            def _pct(px, b):
                try:
                    return f"{(px - b) / b * 100.0:+.2f}%" if (px and b) else "   n/a"
                except Exception:
                    return "   n/a"
            with c._lock:
                for r in roots:
                    q = c._quotes.get(r) or {}
                    px = q.get("price") or 0.0
                    st = c._settle.get(r) or 0.0
                    sk = c._settle_sess.get(r) or "no stamp"
                    pv = c._prev_close.get(r) or 0.0
                    print(f"  {r:5} price={px:>10.2f}  settle={st:>10.2f} [{sk}] -> {_pct(px, st)}"
                          f"   prev_close={pv:>10.2f} -> {_pct(px, pv)}")
            print("PASTE THIS ENTIRE OUTPUT BACK INTO THE CHAT.")
    except KeyboardInterrupt:
        pass
    finally:
        c.stop()
