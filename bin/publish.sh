#!/usr/bin/env bash
# Refresh generated_at, validate, then commit + push only if something changed.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 bin/ingest.py --rebuild
python3 bin/validate.py
git add -A data state bin README.md RUNBOOK.md .gitignore 2>/dev/null || true
if git diff --cached --quiet; then
  echo "nothing changed; not committing"
  exit 0
fi
git commit -q -m "feed update $(TZ=Asia/Tokyo date '+%Y-%m-%d %H:%M JST')"
git pull -q --rebase --autostash origin main 2>/dev/null || true
git push -q origin HEAD:main
echo "pushed $(git rev-parse --short HEAD)"
echo "feed: https://raw.githubusercontent.com/zeichi126-dot/fanclip-feed/main/data/fanclip-feed.json"
