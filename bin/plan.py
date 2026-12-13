#!/usr/bin/env python3
"""Print the X calls to make in this round (JSON). Usage:
  bin/plan.py --new-run   # first call of a run (every 3 hours) (sets this run's call allowance)
  bin/plan.py --new-run --max-calls N   # same, but cap this run at N X calls
  add --publish-if-done to run bin/publish.sh automatically when no calls are needed
  bin/plan.py             # re-print the plan for the current round (ingest.py prints it too)
"""
import json
import math
import sys
import uuid
from datetime import timedelta

from common import (RUN_INTERVAL_HOURS, BATCH, EXPANSIONS, FRESH_HOURS, FRESH_INTERVAL, INITIAL_LOOKBACK_HOURS, MAX_CALLS_PER_ROUND,
                    MAX_CALLS_PER_RUN, MAX_PAGES_PER_QUERY_PER_RUN, MEDIA_FIELDS, MIN_CALLS_PER_RUN, OLD_INTERVAL,
                    PLAN_FILE, POST_FIELDS, USER_FIELDS, Lock, _atomic_write, budget_remaining_today, budget_roll,
                    jst_iso, load_all, now_utc, parse_iso, save_all, x_time_iso)

COMMON_ARGS = {"post.fields": POST_FIELDS, "expansions": EXPANSIONS, "media.fields": MEDIA_FIELDS,
               "user.fields": USER_FIELDS}


def start_run(st, now, cap=None):
    rem = budget_remaining_today(st, now)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    hours_left = max(1, math.ceil((nxt - now).total_seconds() / 3600))
    runs_left = max(1, math.ceil(hours_left / RUN_INTERVAL_HOURS))
    allowance = math.ceil(rem / runs_left)
    allowance = max(MIN_CALLS_PER_RUN, min(MAX_CALLS_PER_RUN, allowance))
    allowance = min(allowance, rem)
    if cap is not None:
        allowance = min(allowance, cap)
    st["run"] = {"id": now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6], "started_at": jst_iso(now),
                 "allowance": allowance, "used": 0, "round": 0, "fresh_searched": [], "pages": {},
                 "recounted": [], "new_posts": 0, "gone": 0}
    return st["run"]


def due_posts(posts, now, exclude):
    out = []
    ts = now.timestamp()
    for pid, p in posts.items():
        if p.get("gone") or pid in exclude:
            continue
        posted = parse_iso(p["posted_at"]).timestamp()
        target = FRESH_INTERVAL if ts - posted < FRESH_HOURS * 3600 else OLD_INTERVAL
        ratio = (ts - p.get("_counted_ts", 0)) / target
        if ratio >= 0.9:
            out.append((ratio, posted, pid))
    out.sort(key=lambda t: (-t[0], -t[1]))
    return [pid for _, _, pid in out]


def make_plan(st, posts, now):
    run = st.get("run")
    if not run:
        run = start_run(st, now)
    rem_day = budget_remaining_today(st, now)
    avail = max(0, min(run["allowance"] - run["used"], MAX_CALLS_PER_ROUND, rem_day))
    calls = []

    def add(kind, tool, args, **extra):
        cid = "C%d" % (len(calls) + 1)
        calls.append(dict(call_id=cid, kind=kind, tool=tool, arguments=args, **extra))

    # 1) new-post searches
    for key, q in st["queries"].items():
        if len(calls) >= avail:
            break
        pg = q.get("paging")
        pages = run["pages"].get(key, 0)
        if pg and pages < MAX_PAGES_PER_QUERY_PER_RUN:
            args = {"query": q["query"], "max_results": 25, "sort_order": "recency", "next_token": pg["next_token"]}
            if pg.get("since_id"):
                args["since_id"] = pg["since_id"]
            elif pg.get("start_time"):
                args["start_time"] = pg["start_time"]
            args.update(COMMON_ARGS)
            add("search", "search_posts_all", args, query_key=key, page="next",
                since_id=args.get("since_id"), start_time=args.get("start_time"))
        elif not pg and key not in run["fresh_searched"]:
            args = {"query": q["query"], "max_results": 25, "sort_order": "recency"}
            if q.get("since_id"):
                args["since_id"] = q["since_id"]
            else:
                args["start_time"] = x_time_iso(now - timedelta(hours=INITIAL_LOOKBACK_HOURS))
            args.update(COMMON_ARGS)
            add("search", "search_posts_all", args, query_key=key, page="first",
                since_id=args.get("since_id"), start_time=args.get("start_time"))
    n_search = len(calls)

    # 2) hydrate newly found candidates (search results lack entities)
    pend = sorted(st["pending"].keys(), key=lambda s: int(s), reverse=True)
    while pend and len(calls) < avail:
        batch, pend = pend[:BATCH], pend[BATCH:]
        add("hydrate", "get_posts_by_ids", dict({"ids": batch}, **COMMON_ARGS), ids=batch)

    # 3) recounts, keeping a reserve for hydration/pagination when searches are still in flight
    reserve = min(6, max(0, run["allowance"] - run["used"] - len(calls))) if n_search else 0
    room = min(avail, run["allowance"] - run["used"] - reserve) - len(calls)
    if room > 0:
        due = due_posts(posts, now, set(run["recounted"]))
        while due and room > 0:
            batch, due = due[:BATCH], due[BATCH:]
            add("recount", "get_posts_by_ids", dict({"ids": batch}, **COMMON_ARGS), ids=batch)
            room -= 1

    plan = {"run_id": run["id"], "round": run["round"] + 1, "created_at": jst_iso(now),
            "calls": {c["call_id"]: {k: v for k, v in c.items() if k not in ("arguments",)} for c in calls}}
    _atomic_write(PLAN_FILE, json.dumps(plan, ensure_ascii=False, indent=1) + "\n")
    return run, calls, rem_day


def print_plan(st, posts, now):
    run, calls, rem_day = make_plan(st, posts, now)
    out = {
        "run_id": run["id"], "round": run["round"] + 1,
        "run_calls_used": run["used"], "run_allowance": run["allowance"],
        "budget_left_today": rem_day, "pending_candidates": len(st["pending"]),
        "done": not calls,
        "next_step": ("Make every call below with CallDynamicTool(namespace='x', toolName=<tool>, "
                      "arguments=<arguments>, write_to_file=true) in parallel, then run: "
                      "python3 bin/ingest.py " + " ".join("%s=<file>" % c["call_id"] for c in calls))
        if calls else ("No X calls left this run. " + ("Publishing now (see output below)." if "--publish-if-done" in sys.argv
                                            else "Run: bash bin/publish.sh")),
        "calls": [{"call_id": c["call_id"], "tool": c["tool"], "arguments": c["arguments"]} for c in calls],
    }
    print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    return calls


def publish_if_done(calls):
    """Called after the lock is released: when nothing is left to call, publish."""
    import os
    import subprocess
    if "--publish-if-done" in sys.argv and not calls:
        sys.stdout.flush()
        subprocess.run(["bash", os.path.join(os.path.dirname(os.path.abspath(__file__)), "publish.sh")], check=True)


def main():
    with Lock():
        st, posts, cache = load_all()
        now = now_utc()
        budget_roll(st, now)
        cap = None
        if "--max-calls" in sys.argv:
            cap = int(sys.argv[sys.argv.index("--max-calls") + 1])
        if "--new-run" in sys.argv or not st.get("run"):
            start_run(st, now, cap)
        calls = print_plan(st, posts, now)
        save_all(st, posts, cache)
    publish_if_done(calls)


if __name__ == "__main__":
    main()
