#!/usr/bin/env python3
"""run_now.py (v2.16): start the collectors Cameron's Run now button asked for.

The page can only write files to the data repo, so its Run now button saves a request on the search
(searches.json runRequest). The data repo's "Run now" GitHub workflow runs this script on every change to
searches.json (a new request) or heartbeat.json (a collector checked in, so one that was busy may be free).
`ds.py starts` decides which collectors to start (start_plan in ds.py); this script starts each one through its
scheduled task's own API trigger and records what came of it in heartbeat.json (cloudStart, pcStart), which the page
shows under the search.

Each scheduled task has its own start key, kept as a secret of the data repo: CLOUD_START_KEY and PC_START_KEY.
A key can only start that one task. With neither set, the script does nothing and the page works as it did before.
https://platform.claude.com/docs/en/api/claude-code/routines-fire

Usage: python3 DealScout/tools/run_now.py [--data PATH] [--dry]
"""
import json, os, sys, time, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ds

API = os.environ.get("RUN_NOW_API", "https://api.anthropic.com/v1/claude_code/routines")
TASKS = {"cloud": ("trig_012tDGGhu5twswDbBHK4afS1", "CLOUD_START_KEY"),
         "pc": ("trig_01GtfreW9iiKdX1Ga8iU9LWP", "PC_START_KEY")}
NAME = {"cloud": "cloud", "pc": "PC"}
SETTLE = float(os.environ.get("RUN_NOW_SETTLE", "20"))  # seconds: several searches tapped in a row share one start


def fire(collector, key):
    """POST the task's fire endpoint. (ok, note); the note is for Cameron, so it never carries the key."""
    req = urllib.request.Request(f"{API}/{TASKS[collector][0]}/fire", data=b"{}", method="POST", headers={
        "Authorization": "Bearer " + key, "anthropic-version": "2023-06-01", "Content-Type": "application/json",
        "anthropic-beta": "experimental-cc-routine-2026-04-01", "User-Agent": "run-now"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
            return True, ""
    except urllib.error.HTTPError as e:
        try:
            msg = str(json.loads(e.read().decode("utf-8", "replace"))["error"]["message"])
        except Exception:
            msg = ""
        if e.code in (401, 403, 404):
            return False, f"the start key saved in GitHub as {TASKS[collector][1]} was refused; make a new one"
        if e.code == 400:
            return False, "Claude wouldn't start it" + (f": {msg[:160]}" if msg else "; check that its scheduled task is on")
        if e.code == 429:
            return False, "too many starts this hour"
        return False, f"Claude's start service answered with error {e.code}"
    except Exception as e:  # no answer: it may or may not have started, so never try twice
        return False, f"no answer from Claude's start service ({type(e).__name__})"


def main():
    argv = sys.argv[1:]
    st = ds.Store(ds.find_data(argv))
    ds.set_kinds(st.rules())
    ds.set_fair(st.fair())
    keys = {c: os.environ.get(TASKS[c][1], "").strip() for c in TASKS}
    plan = ds.start_plan(st)
    for c, x in plan.items():
        print(f"{c}: {'start' if x['start'] else 'no start'}: {x['why']} {' '.join(x['searches'])}")
    if "--dry" in argv or not any(x["start"] for x in plan.values()):
        return
    if not any(keys.values()):
        print("No start key is set (CLOUD_START_KEY, PC_START_KEY), so nothing was started.")
        return
    if SETTLE:
        time.sleep(SETTLE)
        ds.pull(st)
        st.reset_cache()
        plan = ds.start_plan(st)
    done = []
    for c, x in plan.items():
        if not x["start"]:
            continue
        ok, note = fire(c, keys[c]) if keys[c] else (False, f"no start key is saved in GitHub as {TASKS[c][1]}")
        ds.record(st, "started", {"collector": c, "start": {"ok": ok, "note": note, "searches": x["searches"]}})
        done.append(f"{NAME[c]} {'started' if ok else 'not started'}")
    if done:
        ds.commit(st, "Run now: " + ", ".join(done))


if __name__ == "__main__":
    main()
