#!/usr/bin/env python3
"""run_now.py (v2.16): start the collectors Cameron's Run now button asked for.

The page can only write files to the data repo, so its Run now button saves a request on the search
(searches.json runRequest). The data repo's "Run now" GitHub workflow runs this script on every change to
searches.json (a new request) or heartbeat.json (a collector checked in, so one that was busy may be free).
`ds.py starts` decides which collectors to start (start_plan in ds.py). This script starts the cloud collector
through its scheduled task's API trigger. The PC collector's task offers no such trigger, so the cloud run starts it
(collectors/cloud.md, START THE PC); when only the PC is wanted, the cloud run is started just for that. What came of
each start is in heartbeat.json (cloudStart, pcStart), which the page shows under the search.

The cloud task's start key is a secret of the data repo, CLOUD_START_KEY, and can only start that one task. Without it
the script does nothing, and the next scheduled cloud run answers the request and starts the PC.
https://platform.claude.com/docs/en/api/claude-code/routines-fire

Usage: python3 DealScout/tools/run_now.py [--data PATH] [--dry]
"""
import json, os, sys, time, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ds

API = os.environ.get("RUN_NOW_API", "https://api.anthropic.com/v1/claude_code/routines")
TASK, KEY = "trig_012tDGGhu5twswDbBHK4afS1", "CLOUD_START_KEY"  # Deal Scout: cloud collector
SETTLE = float(os.environ.get("RUN_NOW_SETTLE", "20"))  # seconds: several searches tapped in a row share one start


def fire(key):
    """POST the cloud task's fire endpoint. (ok, note); the note is for Cameron, so it never carries the key."""
    req = urllib.request.Request(f"{API}/{TASK}/fire", data=b"{}", method="POST", headers={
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
            return False, f"the start key saved in GitHub as {KEY} was refused; make a new one"
        if e.code == 400:
            return False, "Claude wouldn't start it" + (f": {msg[:160]}" if msg else "; check that its scheduled task is on")
        if e.code == 429:
            return False, "too many starts this hour"
        return False, f"Claude's start service answered with error {e.code}"
    except Exception as e:  # no answer: it may or may not have started, so never try twice
        return False, f"no answer from Claude's start service ({type(e).__name__})"


def wanted(st):
    """(cloud, pc): the plan of each collector this script should get started now, or None."""
    plan = ds.start_plan(st)
    for c, x in plan.items():
        print(f"{c}: {'start' if x['start'] else 'no start'}: {x['why']} {' '.join(x['searches'])}")
    cloud, pc = plan["cloud"], plan["pc"]
    if cloud["busy"]:  # the run that is going, or about to, checks in when it ends and this is looked at again then
        return None, None
    return (cloud if cloud["start"] else None), (pc if pc["start"] else None)


def main():
    argv = sys.argv[1:]
    st = ds.Store(ds.find_data(argv))
    ds.set_kinds(st.rules())
    ds.set_fair(st.fair())
    key = os.environ.get(KEY, "").strip()
    if not any(wanted(st)) or "--dry" in argv:
        return
    if not key:
        print(f"No start key is set ({KEY}), so nothing was started.")
        return
    if SETTLE:
        time.sleep(SETTLE)
        ds.pull(st)
        st.reset_cache()
    cloud, pc = wanted(st)
    if not (cloud or pc):
        return
    ok, note = fire(key)
    ds.record(st, "started", {"collector": "cloud", "start": {"ok": ok, "note": note, "searches": cloud["searches"] if cloud else []}})
    if pc:
        ds.record(st, "started", {"collector": "pc", "start": {
            "ok": None if ok else False, "note": "" if ok else "the cloud run that starts it didn't start", "searches": pc["searches"]}})
    ds.commit(st, "Run now: cloud run " + ("started" if ok else "not started") + (" for the PC" if pc and not cloud else ""))


if __name__ == "__main__":
    main()
