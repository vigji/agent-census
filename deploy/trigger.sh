#!/usr/bin/env bash
# Start the census workflow from one of our own machines (GitHub's own cron is often hours late).
# Skips if a server-started (workflow_dispatch) census run was created in the last SKIP_MIN minutes, so a second machine can run the
# same line 30 min later as a backup without doubling runs.
# Token: fine-grained PAT, repo vigji/agent-census only, "Actions: read and write", in $TOKEN_FILE.
set -euo pipefail
REPO=vigji/agent-census
TOKEN_FILE=${TOKEN_FILE:-$HOME/.census-trigger-token}
SKIP_MIN=${SKIP_MIN:-150}
T=$(cat "$TOKEN_FILE")
H=(-H "Authorization: Bearer $T" -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28")
# newest dispatched run; per_page=5 and max(), because the filtered listing has been seen to lag a fresh run.
# Any queued or running census run also counts as "just started".
last=$(curl -fsS "${H[@]}" "https://api.github.com/repos/$REPO/actions/workflows/census.yml/runs?per_page=10" \
  | python3 -c "
import json,sys,datetime as d
r=json.load(sys.stdin)['workflow_runs']
busy=[x for x in r if x['status'] in ('queued','in_progress','waiting','pending')]
disp=[x['created_at'] for x in r if x['event']=='workflow_dispatch']
print(d.datetime.now(d.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if busy else max(disp, default=''))")
if [ -n "$last" ]; then
  age=$(( ( $(date -u +%s) - $(date -u -d "$last" +%s) ) / 60 ))
  if [ "$age" -lt "$SKIP_MIN" ]; then echo "$(date -u +%FT%TZ) skip: last run created ${age} min ago"; exit 0; fi
fi
curl -fsS -X POST "${H[@]}" "https://api.github.com/repos/$REPO/actions/workflows/census.yml/dispatches" -d '{"ref":"main"}'
echo "$(date -u +%FT%TZ) dispatched (last run: ${last:-none})"
