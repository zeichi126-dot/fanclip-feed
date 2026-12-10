# RUNBOOK — hourly collector run (for an agent with no prior context)

Goal: refresh `data/fanclip-feed.json` (X video posts that link to a myfans.jp post) and push it to
GitHub at least once an hour. X data comes **only** from the `x` MCP namespace via
`CallDynamicTool`; the scripts never call X themselves. They plan the calls, you make them,
the scripts merge the results. Never put any key, token, password or cookie in the repo.

Budget rules are built into the scripts (≤800 X calls per UTC day, the account is never pushed
below 200 reads left, ≤20 calls per round, per-run allowance spread over the hours left in the
UTC day). Don't override them. Just follow the plan.

## Step 0: make sure the repo exists (only if `/workspace/fanclip-feed` is missing)
```bash
gh repo clone zeichi126-dot/fanclip-feed /workspace/fanclip-feed && cd /workspace/fanclip-feed \
 && git config user.name zeichi126-dot \
 && git config user.email 367127768+zeichi126-dot@users.noreply.github.com
```
(`gh` on the box is logged in as `zeichi126-dot`. All state lives in the repo, so a fresh clone resumes exactly.)

## Step 1: start the run (one Shell call)
```bash
cd /workspace/fanclip-feed && git pull -q --rebase --autostash origin main; python3 bin/plan.py --new-run --publish-if-done
```
It prints one JSON line: `{"run_id", "round", "done", "next_step", "calls": [{"call_id","tool","arguments"}, ...]}`.
If `"done": true`, the script has already published, and the run is finished.

## Step 2: make the listed X calls (one parallel batch)
For **every** entry in `calls`, call:
```
CallDynamicTool(namespace="x", toolName=<tool>, arguments=<arguments exactly as printed>, write_to_file=true)
```
Make them all in the same parallel batch. Copy `arguments` verbatim (don't edit fields, ids, tokens).
Each call returns `Result written to file: <path>`. Note which path belongs to which `call_id`.
If a call errors or times out, just leave it out of step 3. It will be planned again.

## Step 3: ingest (one Shell call), which also prints the next round's plan
```bash
cd /workspace/fanclip-feed && python3 bin/ingest.py --publish-if-done C1=<path> C2=<path> ...
```
- stderr shows a one-line summary (new posts, gone posts, feed size, X calls used today, reads left).
- stdout is the next plan, in the same format as step 1.
  - `"done": false`: go back to **step 2** with the new `calls`. Call ids restart at C1 each round,
    so always use the ids from the latest plan.
  - `"done": true`: the script has already run `bin/publish.sh` (refresh `generated_at`, validate, commit, push). **Run finished.**

A normal hourly run takes 1–3 rounds: round 1 is new-post searches plus due recounts, and later rounds
fetch more search pages and fill in the newly found posts.

## MyFans works ("works" in the feed): automatic, nothing to do
`bin/ingest.py` (also in `--rebuild` mode, i.e. `publish.sh`) reads the public `https://myfans.jp/posts/<id>` page of every
work linked from a post (plain HTTP, no login/cookies, <=4 requests/s, ~0.25 s each). New works are read in the run that finds
them (a few seconds); every work is re-read about once a day (at most 300 re-reads per ingest call). The stderr line
`works: N in feed; read X new + Y re-read (Z failed) in S s` reports it. A failed read (network, 5xx, 403/429) keeps the old data and
is retried automatically next time. State: `state/works.json`. `found:false` works stay 7 days, then are dropped.
Each work also carries `creator` (the myfans creator of the work: username, name, about, avatar_url, id), read from the same page
response (`__NEXT_DATA__` → `initialData.post.user`), so no extra requests. If the creator can't be determined the key is omitted.
(The public API `api.myfans.jp/api/v2/posts/<id>` answers 403 to plain HTTP from this box, so it isn't used.)
No change to the steps above.

## If something goes wrong
- `bin/publish.sh` alone always rewrites the feed with a fresh `generated_at`, validates it, and pushes.
  Run it at the end of any run that broke halfway, so the feed is still rewritten every hour.
- `python3 bin/validate.py` checks the feed against the spec (exit 1 on a problem).
- If the "X reads left" note is not inside a result file, add `--reads-left=<minute>/<today>` to the ingest command (optional).
- If `reads_left_minute` was low (<10), wait one minute before the next batch.
- Recent warnings are in `state/state.json` → `errors`.
- Push rejected: `git pull --rebase origin main && git push origin HEAD:main`.

## What the scripts do (reference)
- `bin/plan.py`: per round, in priority order: (1) `search_posts_all` for `url:"mfco.link" has:videos -is:retweet`
  and `url:"myfans.jp/posts" has:videos -is:retweet` using each query's `since_id`, following `next_token` up to 6
  pages per query per run; (2) `get_posts_by_ids` for newly found candidates (search results carry no link
  entities, so new posts are fetched in full once); (3) `get_posts_by_ids` recounts, 25 ids per call, most overdue first
  (target: hourly if <48h old, daily if older; posts are recounted less often when the budget is short, never dropped).
- `bin/ingest.py`: parses the raw files (it follows the "Full text:" pointer when a file was truncated), counts
  budget plus the "X reads left" line, resolves mfco.link links over HTTP (302 or meta-refresh, cached in
  `state/cache.json`), keeps own non-repost video posts with a myfans.jp/posts/<id> link (via mfco.link or direct),
  marks posts that come back "not found" as `gone: true`, drops gone posts after 7 days, enforces the 50,000-post and
  20MB caps (oldest first), and rewrites `data/fanclip-feed.json`.
- State: `state/state.json` (queries/since_ids, budget, run, queues), `state/posts.json` (posts db),
  `state/cache.json` (authors and the mfco.link cache), `state/plan.json` (call_id → call for the current round).
