"""Presidential Wire and forex actuals: nothing is posted twice.

The bug this pins: the list of posted ids was rebuilt from a set, which has
no order, and then trimmed. Once the list was full, the trim dropped ids at
random. When it dropped one still in the feed, that post looked new on the
next pass and went out again, every pass, for as long as it stayed in the
feed. The random drop depends on Python's per-process hash seed, so the check
runs the passes under several seeds in child processes.

Offline: the feed and the webhook are replaced. Run: python tests/test_wire_repeats.py"""
import os, sys, json, subprocess, tempfile, shutil
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="wire_")

CHILD = r'''
import os, sys, json, collections
sys.path.insert(0, %(root)r)
os.environ["TRUTH_STATE_FILE"] = %(state)r
os.environ["TRUTH_DISCORD_WEBHOOK"] = "http://example.invalid/hook"
os.environ["TRUTH_FILTER"] = "keyword"
import korvus_truth_discord as t
mode = sys.argv[1]
old = ["https://x/statuses/%%d" %% i for i in range(30000, 30790)]
feed = [{"guid": "https://x/statuses/%%d" %% i, "link": "x", "text": "Stocks and the market, post %%d" %% i, "pub": ""} for i in range(31000, 31040)]
state = {"posted": old + [f["guid"] for f in feed][:10], "initialized": True}
if mode != "upgrade":
    state["texts"] = {}
json.dump(state, open(os.environ["TRUTH_STATE_FILE"], "w"))
sent = collections.Counter()
t._fetch_items = lambda: list(reversed(feed))
t._send = lambda embed: sent.update([embed["description"].split("\n")[0]]) or True
if mode == "nosave":
    # the state file cannot be written at all: the process still must not repeat
    t.STATE_FILE = "/proc/nope/state.json"
    real_load = t._load_state
    t._load_state = lambda: json.loads(json.dumps(state))
for i in range(25):
    if mode == "reissue" and i == 5:
        # the archive re-issues an old post under a brand new id
        feed.append({"guid": "https://x/statuses/99999", "link": "x", "text": "Stocks and the MARKET, post 31020!!", "pub": ""})
    t.post_new_truths()
print(json.dumps({"sends": sum(sent.values()), "distinct": len(sent), "max": max(sent.values()) if sent else 0,
                  "ids": len(json.load(open(os.environ["TRUTH_STATE_FILE"]))["posted"]) if mode != "nosave" else 0}))
'''


def run(mode, seed):
    code = CHILD % {"root": ROOT, "state": os.path.join(TMP, f"s-{mode}-{seed}.json")}
    env = dict(os.environ, PYTHONHASHSEED=str(seed))
    out = subprocess.run([sys.executable, "-c", code, mode], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr[-600:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_each_post_goes_out_once():
    # 30 posts in the feed are new; 25 passes; each is sent exactly once
    for seed in range(1, 9):
        r = run("normal", seed)
        assert r == {"sends": 30, "distinct": 30, "max": 1, "ids": 800}, (seed, r)


def test_same_words_under_a_new_id_stay_quiet():
    for seed in (1, 4):
        r = run("reissue", seed)
        assert r["sends"] == 30 and r["max"] == 1, (seed, r)


def test_unwritable_state_does_not_repeat():
    for seed in (1, 4):
        r = run("nosave", seed)
        assert r["sends"] == 30 and r["max"] == 1, (seed, r)


def test_old_state_file_upgrades_without_posting():
    # a state file from before the fix: the first pass seeds and posts nothing,
    # so the post that was stuck repeating is not sent one more time
    for seed in (1, 4):
        r = run("upgrade", seed)
        assert r["sends"] == 0, (seed, r)


def test_trim_keeps_order_and_current_ids():
    sys.path.insert(0, ROOT)
    import korvus_truth_discord as t
    import korvus_forex_discord as fx
    for mod, cap, name in ((t, t.KEEP_IDS, "STATE_FILE"), (fx, 500, "STATE_FILE")):
        setattr(mod, name, os.path.join(TMP, f"trim-{mod.__name__}.json"))
        ids = [f"id{i}" for i in range(cap)]
        merged = mod._merge(ids, {"id3", "new1", "new2"})
        assert merged[:cap] == ids and set(merged[cap:]) == {"new1", "new2"}
        s = {"posted": merged, "initialized": True}
        mod._save_state(s, keep=["id0", "new1"])
        kept = s["posted"]
        assert len(kept) == cap and "id0" in kept and "new1" in kept and "new2" in kept
        assert "id1" not in kept and "id2" not in kept, "the oldest ids not in the feed are the ones dropped"


if __name__ == "__main__":
    try:
        for n in ("test_each_post_goes_out_once", "test_same_words_under_a_new_id_stay_quiet",
                  "test_unwritable_state_does_not_repeat", "test_old_state_file_upgrades_without_posting",
                  "test_trim_keeps_order_and_current_ids"):
            globals()[n](); print("ok", n)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
