---
name: wait-then-fix-pr-review
description: Wait for this repo's configured PR reviewer (CodeRabbit, or Codex Review and Codex Security Review on the PR head) to finish, then fix its comments with /fix-pr-review
allowed-tools: Bash, Skill
---

# Wait for Reviews Then Fix

Wait for the configured reviewer to finish reviewing a PR, then invoke `/fix-pr-review` to address its comments. The
reviewer is CodeRabbit or Codex, as named by the `PR reviewer:` line in `.claude/CLAUDE.md`.

## Arguments

- `$ARGUMENTS` (required) - PR number (e.g., `622`)

## Instructions

### Preamble: Reviewer

Read the reviewer from `.claude/CLAUDE.md` at the start of every run. Read the file, not memory: Codex agents running
the `.codex` wrapper don't load `.claude/CLAUDE.md`.

```bash
CLAUDE_MD="$(git rev-parse --show-toplevel)/.claude/CLAUDE.md"
REVIEWER_LINES=$(grep -E 'PR reviewer:' "$CLAUDE_MD" 2>/dev/null)
if [ "$(printf '%s' "$REVIEWER_LINES" | grep -c 'PR reviewer:')" -ne 1 ]; then
  echo "ERROR: expected exactly one 'PR reviewer:' line in $CLAUDE_MD. Stopping."
  exit 1
fi
REVIEWER=$(printf '%s\n' "$REVIEWER_LINES" | sed -nE 's/^- \*\*PR reviewer: ([a-z]+)\*\*[[:space:]]*$/\1/p')
case "$REVIEWER" in
  coderabbit|codex) echo "REVIEWER: $REVIEWER" ;;
  *) echo "ERROR: PR reviewer line is not '- **PR reviewer: coderabbit**' or '- **PR reviewer: codex**': $REVIEWER_LINES. Stopping."; exit 1 ;;
esac
```

If this prints `ERROR`, stop and report it. Otherwise follow the section for `$REVIEWER` only.

### CodeRabbit

#### Phase 1: Poll for Reviews

Run a blocking poll that checks for inline review comments every 15 seconds, for up to 8 minutes. Once the first comment is detected, wait 2 minutes for remaining batches (CodeRabbit often posts in multiple rounds), then exit.

Use a single Bash call with **timeout 600000** (10 minutes):

```bash
PR_NUM="$ARGUMENTS"
REPO="FilamentSoftware/filament-api-python"

if [ -z "$PR_NUM" ] || ! [[ "$PR_NUM" =~ ^[0-9]+$ ]]; then
  echo "Error: PR number is required and must be numeric. Got: '$PR_NUM'"
  exit 1
fi

echo "Polling PR #$PR_NUM for review comments (every 15s, up to 8 min)..."

for i in $(seq 1 32); do
  if ! COUNT=$(gh api "repos/$REPO/pulls/$PR_NUM/comments" --jq 'length' 2>/dev/null); then
    echo "Error: failed to query PR comments (gh api). Check GitHub auth and repo access."
    exit 1
  fi
  if [ "$COUNT" -gt 0 ]; then
    echo "Found $COUNT review comment(s) at $(date +%H:%M:%S)."
    echo "Waiting 2 minutes for remaining batches..."
    sleep 120
    if ! FINAL=$(gh api "repos/$REPO/pulls/$PR_NUM/comments" --jq 'length' 2>/dev/null); then
      echo "Error: failed to re-query PR comments after wait window."
      exit 1
    fi
    echo "Final count: $FINAL review comment(s). Proceeding to fix."
    exit 0
  fi
  sleep 15
done

echo "No review comments found after 8 minutes."
exit 1
```

#### Phase 2: Fix Reviews

- If Phase 1 **succeeded** (reviews found): invoke `/fix-pr-review` to address the comments
- If Phase 1 **timed out** (exit 1): report "No reviews arrived within 8 minutes" and stop

### Codex

Codex posts two reviews separately, the **Codex Review** (code) and the **Codex Security Review**. **Wait for both**:
fix nothing until both are `completed` on the current head. Codex reviews when a PR is opened for review, marked
ready, or asked with `@codex review`. **It does not review a push by itself.**

**Never write `@codex`** in a reply, PR comment or commit message. Any `@codex` mention is a task Codex may act on,
including updating the PR. The only exception is a review request whose whole body is the command.

#### Phase 1: Wait for Both Codex Reviews

Keep these values across poll calls, starting with: `PR_NUM="$ARGUMENTS"` (must be numeric; stop otherwise),
`START` = now in UTC (`date -u +%Y-%m-%dT%H:%M:%SZ`), and `REQ_ID`, `REQ_TIME`, `CODE_DONE_AT`, `SEC_REQUESTED`,
`REPOSTED` all empty.

Run the poll below in a single Bash call with **timeout 600000** (10 minutes), with those values set at the top. It
checks every 30 seconds for up to 9 minutes and prints a `RESULT=` line as soon as there is something to act on. It
reads the state from the machine-readable `codex-review-state:v1` line in Codex's summary comment, never the table.

```bash
PR_NUM="${PR_NUM:?set PR_NUM}"        # set by the caller, as are the variables below
START="${START:?set START}"           # ISO-8601 UTC time this run started waiting
REQ_ID="${REQ_ID:-}"                  # this run's latest review-request comment id, or empty
REQ_TIME="${REQ_TIME:-}"              # its created_at, or empty
CODE_DONE_AT="${CODE_DONE_AT:-}"      # when the code review was first seen done for the head, or empty
SEC_REQUESTED="${SEC_REQUESTED:-}"    # 1 once this run has posted the security review request
REPO="FilamentSoftware/filament-api-python"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
for i in $(seq 1 18); do   # every 30s, up to 9 minutes
  HEAD_SHA=$(gh api "repos/$REPO/pulls/$PR_NUM" --jq '.head.sha') \
    || { echo "RESULT=error (cannot read PR #$PR_NUM)"; exit 1; }
  HEAD_DATE=$(gh api "repos/$REPO/commits/$HEAD_SHA" --jq '.commit.committer.date') \
    || { echo "RESULT=error (cannot read head commit)"; exit 1; }
  gh api --paginate --slurp "repos/$REPO/issues/$PR_NUM/comments?per_page=100" > "$WORK/comments.json" \
    || { echo "RESULT=error (cannot read PR comments)"; exit 1; }
  echo '[]' > "$WORK/reactions.json"
  if [ -n "$REQ_ID" ]; then
    gh api --paginate --slurp "repos/$REPO/issues/comments/$REQ_ID/reactions?per_page=100" > "$WORK/reactions.json" \
      || { echo "RESULT=error (cannot read reactions on $REQ_ID)"; exit 1; }
  fi
  OUT=$(CODEX_WORK="$WORK" HEAD_SHA="$HEAD_SHA" HEAD_DATE="$HEAD_DATE" SEC_REQUESTED="$SEC_REQUESTED" START="$START" REQ_TIME="$REQ_TIME" CODE_DONE_AT="$CODE_DONE_AT" python3 -I - <<'PY'
import json, os, re
from datetime import datetime, timezone
work = os.environ["CODEX_WORK"]
bot = "chatgpt-codex-connector[bot]"
def load(name):
    with open(os.path.join(work, name)) as f:
        return json.load(f)
def flat(pages):
    return [x for page in pages for x in (page if isinstance(page, list) else [page])]
def ts(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
now = datetime.now(timezone.utc)
iso_now = now.strftime("%Y-%m-%dT%H:%M:%SZ")
start, req_time = os.environ["START"], os.environ.get("REQ_TIME", "")
code_done_at = os.environ.get("CODE_DONE_AT", "")
head, head_date = os.environ["HEAD_SHA"], os.environ["HEAD_DATE"]
sec_requested = os.environ.get("SEC_REQUESTED") == "1"
comments = flat(load("comments.json"))
mine = [c for c in comments if (c.get("user") or {}).get("login") == bot]
# An existing request for this head that this run didn't post (e.g. from /fix-pr-review Phase 6).
requests = [c for c in comments
            if (c.get("body") or "").strip() in ("@codex review", "@codex security review")
            and c["created_at"] >= head_date]
last_req = max(requests, key=lambda c: c["created_at"]) if requests else None
limited = any(c["created_at"] > (req_time or head_date) and re.search(r"reached your Codex usage limits", c.get("body") or "", re.I)
              for c in mine)
eyes = any(r.get("content") == "eyes" and (r.get("user") or {}).get("login") == bot
           for r in flat(load("reactions.json")))
summaries = sorted((c for c in mine if (c.get("body") or "").lstrip().startswith("<!-- codex-pull-request-review-summary -->")),
                   key=lambda c: c["updated_at"])
state, summary = None, (summaries[-1] if summaries else None)
if summary:
    for m in re.finditer(r"<!-- codex-review-state:v1 (\{.*\}) -->", summary["body"]):
        try:
            state = json.loads(m.group(1))
        except ValueError:
            state = None
def part(p):
    if not isinstance(p, dict):
        return "missing"
    if p.get("commit_sha") == head:
        return "done" if p.get("status") == "completed" else f"on-head:{p.get('status')}"
    return f"stale:{p.get('status')}"
code = part(state.get("code_review")) if isinstance(state, dict) else "missing"
sec = part(state.get("security_review")) if isinstance(state, dict) else "missing"
fresh = bool(summary) and summary["updated_at"] > (req_time or "1970-01-01T00:00:00Z")
if code == "done" and not code_done_at:
    code_done_at = iso_now
mins = lambda t: (now - ts(t)).total_seconds() / 60
print(f"HEAD_SHA={head}")
print(f"CODE_REVIEW={code}")
print(f"SECURITY_REVIEW={sec}")
print(f"EYES={str(eyes).lower()}")
print(f"CODE_DONE_AT={code_done_at}")
if last_req:
    print(f"LAST_REQ_ID={last_req['id']}")
    print(f"LAST_REQ_TIME={last_req['created_at']}")
if limited:
    result = "usage_limit"
elif summary and not isinstance(state, dict):
    result = "unparseable"
elif not req_time and last_req:
    result = "found_request"
elif code == "done" and sec == "done" and fresh:
    result = "done"
elif req_time and not eyes and mins(req_time) >= 5:
    result = "no_eyes"
elif req_time and mins(req_time) >= 45:
    result = "stalled"
elif code == "done" and sec != "done" and not sec_requested and mins(code_done_at) >= 15:
    result = "need_security_request"
elif not req_time and mins(start) >= 5 and not code.startswith(("done", "on-head")) and not sec.startswith(("done", "on-head")):
    result = "need_request"
else:
    result = "waiting"
print(f"RESULT={result}")
PY
) || { echo "RESULT=error (Codex state parser failed)"; exit 1; }
  case "$OUT" in
    *RESULT=waiting*)
      CODE_DONE_AT=$(printf '%s\n' "$OUT" | sed -n 's/^CODE_DONE_AT=//p')
      [ "$i" -lt 18 ] && sleep 30 ;;
    *) printf '%s\n' "$OUT"; exit 0 ;;
  esac
done
printf '%s\n' "$OUT"
```

Act on `RESULT`, then run the poll again unless told to stop:

| `RESULT` | Meaning | Action |
| --- | --- | --- |
| `done` | Both parts are `completed` on the head, and the state is newer than this run's last request | Go to Phase 2 |
| `waiting` | Nothing to act on yet | Copy `CODE_DONE_AT` from the output, poll again |
| `found_request` | Someone already asked Codex to review this head | Set `REQ_ID`/`REQ_TIME` from `LAST_REQ_ID`/`LAST_REQ_TIME`, poll again |
| `need_request` | 5 minutes in, and neither part has started on the head | Post `@codex review` (below), poll again |
| `need_security_request` | The code review reached the head 15+ minutes ago, the security review hasn't | Post `@codex security review` (below) once, set `SEC_REQUESTED=1`, poll again |
| `no_eyes` | No 👀 on the request after 5 minutes: Codex never saw it (code review off, or the command not exact) | If `REPOSTED` is empty, post the same command once more and set `REPOSTED=1`, poll again. Otherwise stop and report |
| `stalled` | 👀, but no review 45 minutes after the request: a slow or failed task | Stop. Report it, and say the task can be inspected in Codex on chatgpt.com |
| `usage_limit` | Codex replied with a usage limit instead of a review | Stop and report it. This skill has no `auto` mode, so it doesn't wait and ask again |
| `unparseable` | The summary's state line is missing or isn't valid JSON | Stop and report it. This is not a clean result |
| `error` | A `gh` call or the parser failed | Stop and report it |

To post a request, use a new top-level comment whose whole body is the command, and keep its id and time as
`REQ_ID`/`REQ_TIME` (this resets the 5-minute and 45-minute clocks):

```bash
gh api "repos/FilamentSoftware/filament-api-python/issues/$PR_NUM/comments" -f body='@codex review' \
  --jq '"REQ_ID=\(.id) REQ_TIME=\(.created_at)"'
```

For the security request, use `-f body='@codex security review'`.

#### Phase 2: Fix Reviews

Invoke `/fix-pr-review` to address the findings. It re-checks the state, gathers the unresolved Codex threads and
the summary comment's "Security findings", and stops for user review before committing.

If there are no unresolved Codex threads and no finding without a disposition, report that the Codex review is clean
for the head instead (a 👍 reaction with no findings means Codex found nothing).

