#!/usr/bin/env bash
# Shared runner for the job-search agent.
#
# Discovers roles, opens an issue per match, saves dedup memory, posts a
# heartbeat confirmation to the monitor issue, and (if configured) pings an
# external dead-man's-switch. Called by BOTH job-search.yml (scheduled) and
# watchdog.yml (self-heal) so the two paths can never drift apart.
#
# Required env: ANTHROPIC_API_KEY, GH_TOKEN, GITHUB_REPOSITORY, REPO_OWNER
# Optional env: HEALTHCHECK_URL
# Arg 1: a short reason string for the heartbeat ("scheduled", "self-heal …").
set -uo pipefail

REASON="${1:-scheduled}"
ISSUE_DIR="issues_out"
export JOB_AGENT_ISSUE_DIR="$ISSUE_DIR"
export GITHUB_TOKEN="${GH_TOKEN}"   # cli.py feedback + gh both read this

# 0. PREFLIGHT: confirm the GitHub API is reachable BEFORE spending on discovery.
#    Discovery is the costly step (a few dollars of model tokens); GitHub is what reads
#    your feedback and delivers the results (issues + saved memory). If GitHub
#    isn't responding, there's no point burning credit on a run we can't deliver.
#    Try a few times to ride out a momentary blip; if it's still down, skip
#    cleanly (exit 0, no stamp) so a later tick or the watchdog retries when
#    GitHub recovers — and so the auto-fix agent is NOT triggered for an outage.
gh_ok=false
for i in 1 2 3; do
  if gh api /rate_limit >/dev/null 2>&1; then gh_ok=true; break; fi
  echo "  preflight: GitHub API not responding (attempt ${i}/3)…"
  sleep 5
done
if [ "$gh_ok" != true ]; then
  echo "::warning::GitHub API unreachable — skipping this run to avoid wasted API spend; a later tick will retry."
  exit 0
fi

# 0a. PREFLIGHT: a fresh copy of the template has no profile yet, and the daily
#    watchdog will try to run it anyway. Without this check that run crashes,
#    which reads as a code bug (and, with auto-fix enabled, pays a model to
#    debug a file that simply has not been written yet). Skip cleanly instead.
if [ ! -f config/profile.yaml ]; then
  echo "::warning::config/profile.yaml not found — skipping. Copy"
  echo "::warning::config/profile.example.yaml to config/profile.yaml, fill it in,"
  echo "::warning::and commit it to your PRIVATE repo (see README)."
  exit 0
fi

# 0b. PREFLIGHT: confirm the DIRECT python deps actually imported. httpx is
#     imported by boards.py, verify.py, feedback.py and outreach.py, each
#     behind a try/except that degrades to a no-op. It used to arrive only
#     transitively via anthropic, and when that stopped, one run silently lost
#     the ATS board crawl (71 roles -> 0), ALL HTTP liveness verification
#     (23 confirmed -> 0, everything falling back to the paid model read) and
#     the GitHub feedback sync — while still reporting success. Fail loudly
#     instead of producing a quiet, degraded run.
if ! python -c "import httpx, yaml, anthropic" 2>/dev/null; then
  echo "::error::Required Python dependency missing (httpx / pyyaml / anthropic)."
  python -c "import httpx" 2>&1 | tail -2 || true
  echo "::error::Aborting before spending on discovery — a degraded run would"
  echo "::error::silently skip board reads and HTTP liveness checks."
  exit 1
fi

# 0c. PREFLIGHT: confirm the Anthropic API + key + CREDIT are usable with a
#     ~1-token call (≈$0.00) BEFORE the expensive discovery. Catches an invalid
#     key, an out-of-credit account, or an API outage so we never burn a partial
#     run. Retry a few times to ride out a blip.
anthropic_ok=false
for i in 1 2 3; do
  if python - <<'PY'
import os, sys
try:
    import anthropic
    anthropic.Anthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API")
    ).messages.create(
        model=os.environ.get("JOB_AGENT_MODEL", "claude-sonnet-4-6"),
        max_tokens=1, messages=[{"role": "user", "content": "ping"}],
    )
except Exception as e:
    sys.stderr.write(f"{type(e).__name__}: {e}\n")
    sys.exit(1)
PY
  then
    anthropic_ok=true
    break
  fi
  echo "  preflight: Anthropic API/credit not usable (attempt ${i}/3)…"
  sleep 5
done
if [ "$anthropic_ok" != true ]; then
  echo "::warning::Anthropic API/credit unusable — skipping run (no discovery spend)."
  # Tell the owner why nothing ran (deduped so 6 Monday ticks don't post 6 alerts).
  existing="$(gh issue list --state open --search 'Job search skipped: Anthropic in:title' \
             --json number --jq '.[0].number' 2>/dev/null || true)"
  if [ -z "$existing" ] || [ "$existing" = "null" ]; then
    gh label create job-status --color ededed --description "Job-search run status" || true
    gh issue create \
      --title "⚠️ Job search skipped: Anthropic API/credit unavailable" \
      --body "A 1-token preflight to the Anthropic API failed, so the run was skipped **before** spending on discovery — likely out of credit, an invalid key, or an API outage. Top up / check the key; the next scheduled tick retries automatically. Close this once resolved." \
      --assignee "$REPO_OWNER" --label job-status \
      || true
  fi
  exit 0
fi

# 1. Discover + score. A hard failure here must fail the step so the
#    auto-fix agent and GitHub's failure email both fire — do NOT swallow it.
#
#    ONE exception: running out of Anthropic credit is an account condition,
#    not a code defect. The preflight above catches it when credit is already
#    gone, but credit can also run out MID-RUN (it did: discovery and phase-1
#    searches drained the last of it, then scoring raised a 400 "credit
#    balance is too low"). Failing hard there fires the auto-fix agent to
#    debug a billing problem it cannot fix, spending more of the credit that
#    just ran out. Detect that specific case, alert the owner, and exit clean.
run_log="$(mktemp)"
if ! python cli.py run --dry-run 2>&1 | tee "$run_log"; then
  :  # exit status of the pipeline is checked via PIPESTATUS below
fi
run_rc="${PIPESTATUS[0]}"
if [ "$run_rc" -ne 0 ]; then
  if grep -qi "credit balance is too low" "$run_log"; then
    echo "::warning::Anthropic credit exhausted mid-run — not a code failure."
    existing="$(gh issue list --state open --search 'Job search skipped: Anthropic in:title' \
               --json number --jq '.[0].number' 2>/dev/null || true)"
    if [ -z "$existing" ] || [ "$existing" = "null" ]; then
      gh label create job-status --color ededed --description "Job-search run status" || true
      gh issue create \
        --title "⚠️ Job search stopped: Anthropic credit exhausted" \
        --body "The run reached discovery successfully but ran out of Anthropic credit partway through (the API returned \`credit balance is too low\`). This is a billing condition, not a bug — top up credit and the next scheduled run will pick up normally. Close this once resolved." \
        --assignee "$REPO_OWNER" --label job-status \
        || true
    fi
    rm -f "$run_log"
    exit 0
  fi
  rm -f "$run_log"
  echo "::error::Discovery run failed."
  exit 1
fi
rm -f "$run_log"

# 2. Stamp the run so duplicate ticks skip and the monitor sees it ran.
mkdir -p data
date -u +%F > data/last_run_date
date -u +"%Y-%m-%dT%H:%M:%SZ" > data/last_run_at

# 3. Open one GitHub issue per matched role.
COUNT=0
if compgen -G "$ISSUE_DIR/*.md" > /dev/null; then
  gh label create job-match --color 1f883d --description "Surfaced job match" || true
  for f in "$ISSUE_DIR"/*.md; do
    title="$(sed -n '1p' "$f")"
    body="$(sed '1d' "$f")"
    # Count only issues that were actually created, so the heartbeat is honest.
    if gh issue create --title "$title" --body "$body" \
         --assignee "$REPO_OWNER" --label job-match \
       || gh issue create --title "$title" --body "$body" --assignee "$REPO_OWNER"; then
      COUNT=$((COUNT + 1))
    else
      echo "::warning::failed to create issue from $f"
    fi
  done
fi

# 4. Heartbeat confirmation to the single pinned monitor issue. The @mention
#    makes GitHub email the owner — that is the zero-setup notification path.
post_monitor_comment() {
  local body="$1" num url
  num="$(gh issue list --state all --search 'Job Search Monitor in:title' \
        --json number --jq '.[0].number' 2>/dev/null || true)"
  if [ -z "$num" ] || [ "$num" = "null" ]; then
    url="$(gh issue create --title '🔔 Job Search Monitor' \
          --body 'Automated heartbeat + alert thread for the job-search agent. Leave this open.' \
          2>/dev/null || true)"
    num="${url##*/}"
  fi
  if [ -n "$num" ]; then gh issue comment "$num" --body "$body" || true; fi
}

# Notification model: roles found → the per-role issues (assigned to the owner)
# ARE the notification. An empty run does NOT open a junk issue — it just records
# a heartbeat on the monitor thread below. The owner is alerted with a real
# assigned issue only when something actually needs attention (a missed run).
post_monitor_comment "✅ **Job search ran** (_${REASON}_) — $(date -u +%F). Surfaced **${COUNT}** new role(s). @${REPO_OWNER}"

# 5. Persist dedup memory + run stamps. Concurrent ticks/self-heal can race on
#    the same branch, so rebase-and-retry instead of failing on a rejected push.
git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"
git add -f data/applications.db data/last_run_date data/last_run_at || true
if ! git diff --cached --quiet; then
  git commit -m "chore: update dedup memory [skip ci]"
  branch="$(git rev-parse --abbrev-ref HEAD)"
  [ "$branch" = "HEAD" ] && branch="${GITHUB_REF_NAME:-main}"
  for attempt in 1 2 3 4 5; do
    if git push origin "HEAD:${branch}"; then
      echo "Saved run stamp + dedup memory."
      break
    fi
    echo "Push rejected (attempt ${attempt}/5) — rebasing on remote and retrying."
    git pull --rebase --autostash origin "$branch" || true
    sleep 2
  done
else
  echo "No dedup changes to save."
fi

# 6. External dead-man's-switch ping (only the GitHub-down case needs this).
#    Dormant until HEALTHCHECK_URL is added as a repo secret.
if [ -n "${HEALTHCHECK_URL:-}" ]; then
  curl -fsS -m 10 --retry 3 "$HEALTHCHECK_URL" > /dev/null || true
fi
