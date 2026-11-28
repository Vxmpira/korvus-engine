#!/usr/bin/env python3
"""
==============================================================================
 KORVUS PROOF  ·  the public record of the futures lab's champions
                                                          (BlackCrownVxJ LLC)
==============================================================================
 One read-only view of the lab's book, shaped for people outside the company:
 for MNQ and MES, the strategy holding the crown and what it has done SINCE
 it was crowned. That after-the-crown record is the only number the lab
 itself counts as evidence, so it is the only record shown.

 WHAT IT LEAVES OUT, ON PURPOSE
   - every other strategy on the bench and its trades
   - any strategy's dials (the rule set is the company's own work)
   - the company stock book, which stays behind the admin panel

 HONESTY RULES
   - Every answer says the trades are simulated, and what costs were charged.
   - A market with no champion says so. It does not show the current leader.
   - The count of strategies tried and the t-score luck alone would reach are
     shown beside the record, because a best-of-many is partly luck.
   - Nothing here is advice, and nothing is posted before a trade has closed.
==============================================================================
"""
import datetime as dt

KEEP = ("trades", "wins", "win_rate", "pnl", "profit_factor", "avg_hold_min", "max_drawdown", "exp_r", "total_r", "t_stat")


def _slim(st):
    return {k: st.get(k) for k in KEEP} if st else None


def public_record(trade_limit=30):
    import korvus_lab as lab
    b = lab.book(trade_limit=2000, log_limit=1)
    out = {
        "simulated": True,
        "note": ("Simulated trades on live prices. No real orders are placed. Fills take one tick of slippage on each side "
                 "and a round trip commission per contract. This is a record, not advice."),
        "started": bool(b.get("started")),
        "rules": b.get("rules"),
        "style": (b.get("style") or {}).get("label"),
        "risk_per_trade_usd": (b.get("style") or {}).get("risk_usd"),
        "costs": b.get("costs"),
        "crown_t": (b.get("style") or {}).get("crown_t"),
        "asof_utc": (b.get("last_tick") or {}).get("t") or dt.datetime.now(dt.timezone.utc).isoformat(),
        "markets": [],
    }
    for m in b.get("markets", []):
        champ = next((s for s in m["strategies"] if s["status"] == "champion" and s.get("promoted_utc")), None)
        row = {"sym": m["sym"], "name": m["name"], "strategies_tried": m.get("created"), "luck_t": m.get("luck_bar"),
               "champion": None, "record": None, "trades": []}
        if champ:
            since = champ["promoted_utc"]
            mine = [t for t in b["trades"] if t["strat"] == champ["id"] and t["status"] == "closed"
                    and t.get("exit_utc") and t["exit_utc"] > since]
            mine.sort(key=lambda t: t["exit_utc"], reverse=True)
            row["champion"] = {"id": champ["id"], "family": champ.get("family_label"), "crowned_utc": since,
                               "confirmed": bool(champ.get("confirmed")),
                               "picked_on": _slim({k: champ.get(k) for k in KEEP})}
            row["record"] = _slim(champ.get("since_crowned"))
            row["trades"] = [{"id": t["id"], "side": t["side"], "qty": t["qty"], "entry_utc": t["entry_utc"],
                              "entry_px": t["entry_px"], "exit_utc": t["exit_utc"], "exit_px": t["exit_px"],
                              "target_px": t["target_px"], "stop_px": t.get("init_stop_px") or t["stop_px"],
                              "reason": t["reason"], "pnl": t["pnl"], "r": t["r"], "why": t["note"]}
                             for t in mine[:trade_limit]]
        out["markets"].append(row)
    return out
