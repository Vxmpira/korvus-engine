"""
korvus_crown_compare.py - try Crown models side by side on real Korvus stories.

Reads the newest high-impact stories from korvus.db and has each model you
name write its desk read with the same prompt the engine uses. Nothing is
saved and the feed is not touched; it only prints the reads so you can judge
quality before switching KORVUS_CROWN_MODEL.

  venv/bin/python korvus_crown_compare.py google/gemma-4-31b-it:free nvidia/nemotron-3-ultra-550b-a55b:free
  venv/bin/python korvus_crown_compare.py --n 5 --impact med <model> <model> ...

A paid model in the list is billed as usual (a few reads cost very little).
"""
import argparse
import sqlite3
import textwrap
import time

import korvus_engine as ke


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+")
    ap.add_argument("--n", type=int, default=3, help="stories to test (default 3)")
    ap.add_argument("--impact", default="high", help="high | med | low (default high)")
    a = ap.parse_args()
    if not ke.CROWN_KEY:
        raise SystemExit("No OPENROUTER_API_KEY or CROWN_API_KEY in .env")
    conn = sqlite3.connect(ke.DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM items WHERE processed=1 AND COALESCE(noise,0)=0 AND impact=? "
        "ORDER BY created_at DESC LIMIT ?", (a.impact, a.n)).fetchall()
    conn.close()
    if not rows:
        raise SystemExit(f"No scored {a.impact}-impact stories yet.")
    ke.CROWN_READY = True
    for row in rows:
        item = dict(row)
        if item.get("source") == "wire":
            item["article_text"] = ke.fetch_article_text(item.get("url") or "")
        print("=" * 78)
        print(item["headline"])
        for m in a.models:
            ke.CROWN_MODEL = m
            t0 = time.time()
            r = ke.score_with_crown(item)
            dt = time.time() - t0
            print("-" * 78)
            if not r:
                print(f"[{m}] no usable read ({dt:.0f}s), see the line above")
            else:
                print(f"[{m}] {r['impact']} | {r['direction']} | {r['confidence']}% | "
                      f"{', '.join(r.get('instruments') or [])} | {dt:.0f}s | "
                      f"{len(r.get('impact_desc') or '')} chars")
                print(textwrap.fill(r.get("summary") or "", 78))
                print()
                print(textwrap.fill(r.get("impact_desc") or "", 78))
            time.sleep(3.5)   # free models allow 20 requests a minute
    print("=" * 78)


if __name__ == "__main__":
    main()
