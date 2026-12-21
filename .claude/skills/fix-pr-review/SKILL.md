---
name: fix-pr-review
description: Fix PR review comments from GitHub left by this repo's configured reviewer (CodeRabbit, or Codex Review with its Security Review), named in .claude/CLAUDE.md. This handles inline review threads, plus CodeRabbit's outside-diff-range comments and nitpicks.
---

# Fix PR Reviews

## Summary

Fix the configured reviewer's comments on a GitHub PR. The reviewer is either CodeRabbit or Codex (Codex Review plus
Codex Security Review), as named by the `PR reviewer:` line in `.claude/CLAUDE.md`. Generic steps below say "the
reviewer"; where a step differs, it has a **CodeRabbit:** and a **Codex:** version, or a CodeRabbit and a Codex
section.

### What differs between the reviewers

| Topic | CodeRabbit | Codex |
| --- | --- | --- |
| Bot login | REST `coderabbitai[bot]`, GraphQL `coderabbitai` | REST `chatgpt-codex-connector[bot]`, GraphQL `chatgpt-codex-connector` |
| Reviews | One review, posted in batches | Two separate reviews: Codex Review (code) and Codex Security Review |
| Is it done? | Batches stop arriving | Both parts of the `codex-review-state:v1` JSON in the summary comment are `completed` on the PR head |
| Where findings are | Review threads, plus the review body (outside-diff-range, nitpicks, "🤖 Fix all issues") | Review threads with a `codex-code-review-finding:v1` or `codex-security-review-finding:v1` marker, plus "Security findings" in the summary comment |
| Severity | Major / Minor in the comment | **Critical/Major tier**: P0, P1 and every Security Review finding. **Minor**: P2, P3 |
| Review on push | Automatic | Never. Ask with a comment whose whole body is `@codex review` |
| Usage limit | Not handled here | A "You have reached your Codex usage limits…" comment instead of a review. Stop and report |
| Working document | `/tmp/coderabbit-gh-review.md` | `/tmp/codex-gh-review.md` |
| Fix commit | `fix({scope}): coderabbit review fix`, footer `(Authored by Claude during CodeRabbit Review)` | `fix({scope}): codex review fix`, footer `(Authored by Claude during Codex Review)` |
| PR comment for items without a thread | Starts with `@coderabbitai [From Claude]` | Starts with `[From Claude]` |
| Mentions | `@coderabbitai` in the PR comment is fine | **Never write `@codex`** in a reply, PR comment or commit message, except as the whole body of a review request. Any `@codex` mention is a task Codex may act on, including updating the PR |
| Approval | Not part of this skill | None: Codex reviews are always `COMMENTED` |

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

If this prints `ERROR`, stop and report it. Otherwise follow the sections for `$REVIEWER` only.

### Preamble: API Rate Limit Routing

Before making `gh` CLI calls, determine the preferred API mode (the `rate_limit` endpoint is free):

```bash
REST_USED=$(gh api rate_limit --jq '(.resources.core.limit - .resources.core.remaining) * 100 / .resources.core.limit' 2>/dev/null || echo "0")
GQL_USED=$(gh api rate_limit --jq '(.resources.graphql.limit - .resources.graphql.remaining) * 100 / .resources.graphql.limit' 2>/dev/null || echo "0")
# Tie-break: when usage is equal, prefer REST (simpler, cacheable)
PREFER_REST=$([ "${REST_USED%.*}" -le "${GQL_USED%.*}" ] && echo true || echo false)
```

Use `$PREFER_REST` to choose between REST and GraphQL variants for dual-mode commands below. Commands that are already REST (`gh api repos/...`) or GraphQL-only (`gh api graphql`, review thread queries, mutations) are unaffected.

### Phase 1: Gather Review Items

1. Get the current PR number:

   ```bash
   if [ "$PREFER_REST" = "true" ]; then
     BRANCH=$(git rev-parse --abbrev-ref HEAD)
     PRS_JSON=$(gh api "repos/{owner}/{repo}/pulls?head={owner}:$BRANCH&state=open")
     PR_COUNT=$(printf '%s' "$PRS_JSON" | jq 'length')
     if [ "$PR_COUNT" -ne 1 ]; then
       echo "Expected exactly one open PR for branch '$BRANCH', found $PR_COUNT" >&2
       exit 1
     fi
     printf '%s' "$PRS_JSON" | jq -r '.[0].number'
   else
     gh pr view --json number -q '.number'
   fi
   ```

#### Phase 1: CodeRabbit

2. Fetch CodeRabbit review data:

   ```bash
   # Get UNRESOLVED review threads with ALL comments (inline comments)
   # Filter: isResolved == false AND first comment author is coderabbitai
   gh api graphql -f query='
   query {
     repository(owner: "{owner}", name: "{repo}") {
       pullRequest(number: PR_NUMBER) {
         reviewThreads(first: 50) {
           nodes {
             id
             isResolved
             path
             line
             comments(first: 10) {
               nodes {
                 id
                 body
                 author { login }
               }
               pageInfo {
                 hasNextPage
                 endCursor
               }
             }
           }
         }
       }
     }
   }'
   # Then filter in your processing: only threads where isResolved=false
   # AND comments[0].author.login == "coderabbitai"
   ```

   **Paginate thread comments**: If any thread's `comments.pageInfo.hasNextPage`
   is true, fetch additional pages until all comments are retrieved:

   ```bash
   # Fetch next page of comments for a specific thread
   gh api graphql -f query='
   query {
     node(id: "THREAD_ID") {
       ... on PullRequestReviewThread {
         comments(first: 10, after: "END_CURSOR") {
           nodes {
             id
             body
             author { login }
           }
           pageInfo {
             hasNextPage
             endCursor
           }
         }
       }
     }
   }'
   # Repeat until hasNextPage is false, appending nodes to the thread's comment list
   ```

   **Read the full conversation**: All comments in a thread matter, not just the
   initial CodeRabbit comment. Human replies may clarify, override, or reject the
   suggestion (e.g., "this finding is not needed", "use approach X instead").
   When deciding how to fix each item, consider the entire thread conversation —
   if a maintainer has replied with context or a rejection, respect that over
   the original suggestion.

   ```bash
   # Get LATEST review body only (contains Outside Diff Range + Nitpicks)
   # Sort by submitted_at and take the last one
   gh api repos/{owner}/{repo}/pulls/PR_NUMBER/reviews \
     --jq '[.[] | select(.user.login == "coderabbitai[bot]")] | sort_by(.submitted_at) | last | .body'
   ```

   **Important**: Only process UNRESOLVED threads. Resolved threads are from previous
   reviews and should be ignored.

3. Create `/tmp/coderabbit-gh-review.md` with this structure:

```markdown
# CodeRabbit GitHub Review - PR #XXX

## Review Threads (Inline Comments)

Items that have GitHub thread IDs - will reply individually.

- [ ] **{file}:{line}** | Thread: `{thread_id}`
  - **Issue**: {description}
  - **Suggested fix**: {suggestion}
  - **Thread context**: {summary of any replies — human overrides, rejections, or clarifications}
  - **Status**: PENDING
  - **Fix notes**:
  - **Commit**:

## Outside Diff Range Comments

Items embedded in review body - cannot be replied to as threads.

- [ ] **{file}:{lines}** | Severity: {Major/Minor}
  - **Issue**: {description}
  - **Suggested fix**: {suggestion}
  - **Status**: PENDING
  - **Fix notes**:
  - **Commit**:

## Nitpick Comments

Lower priority suggestions.

- [ ] **{file}:{lines}**
  - **Issue**: {description}
  - **Suggested fix**: {suggestion}
  - **Status**: PENDING
  - **Fix notes**:
  - **Commit**:

## Cross-Reference Check

Verify against "🤖 Fix all issues with AI agents" section:

- [ ] All items accounted for
```

4. Parse the review body to extract:
   - `⚠️ Outside diff range comments (N)` section
   - `🧹 Nitpick comments (N)` section
   - `🤖 Fix all issues with AI agents` section (for cross-reference)

#### Phase 1: Codex

2. Check the review state. Set `PR_NUMBER`. Set `SINCE` to the time (ISO 8601, UTC) of this run's last push or
   review request and `REQ_ID` to the id of that request comment; leave both empty if this run has done neither.
   The state comes from the machine-readable line in Codex's summary comment, never from its table.

```bash
# Inputs: PR_NUMBER; SINCE = ISO-8601 UTC time of this run's last push or
# review request (empty if neither); REQ_ID = id of this run's latest
# review-request comment (empty if none).
REPO="FilamentSoftware/filament-api-python"
WORK=$(mktemp -d)
gh api "repos/$REPO/pulls/$PR_NUMBER" > "$WORK/pr.json" \
  || { echo "ERROR: cannot read PR #$PR_NUMBER"; exit 1; }
gh api --paginate --slurp "repos/$REPO/issues/$PR_NUMBER/comments?per_page=100" > "$WORK/comments.json" \
  || { echo "ERROR: cannot read PR comments"; exit 1; }
echo '[]' > "$WORK/reactions.json"
if [ -n "$REQ_ID" ]; then
  gh api --paginate --slurp "repos/$REPO/issues/comments/$REQ_ID/reactions?per_page=100" > "$WORK/reactions.json" \
    || { echo "ERROR: cannot read reactions on comment $REQ_ID"; exit 1; }
fi
CODEX_WORK="$WORK" SINCE="$SINCE" python3 -I - <<'PY'
import json, os, re
work = os.environ["CODEX_WORK"]
since = os.environ.get("SINCE") or "1970-01-01T00:00:00Z"
bot = "chatgpt-codex-connector[bot]"
def load(name):
    with open(os.path.join(work, name)) as f:
        return json.load(f)
def flat(pages):
    return [x for page in pages for x in (page if isinstance(page, list) else [page])]
head = load("pr.json")["head"]["sha"]
mine = [c for c in flat(load("comments.json")) if (c.get("user") or {}).get("login") == bot]
limited = any(c["created_at"] > since and re.search(r"reached your Codex usage limits", c.get("body") or "", re.I)
              for c in mine)
eyes = any(r.get("content") == "eyes" and (r.get("user") or {}).get("login") == bot
           for r in flat(load("reactions.json")))
print(f"HEAD_SHA={head}")
print(f"USAGE_LIMITED={str(limited).lower()}")
print(f"EYES={str(eyes).lower()}")
summaries = sorted((c for c in mine if (c.get("body") or "").lstrip().startswith("<!-- codex-pull-request-review-summary -->")),
                   key=lambda c: c["updated_at"])
if not summaries:
    print("SUMMARY=missing")
    raise SystemExit(0)
summary = summaries[-1]
state = None
for m in re.finditer(r"<!-- codex-review-state:v1 (\{.*\}) -->", summary["body"]):
    try:
        state = json.loads(m.group(1))
    except ValueError:
        state = None
if not isinstance(state, dict):
    print("SUMMARY=unparseable")
    raise SystemExit(0)
def part(p):
    if not isinstance(p, dict):
        return "missing"
    status = p.get("status")
    if p.get("commit_sha") == head:
        return "done" if status == "completed" else f"on-head:{status}"
    return f"stale:{status}"
def unresolved(p):
    v = p.get("has_unresolved_findings") if isinstance(p, dict) else None
    return "unknown" if v is None else str(v).lower()
print("SUMMARY=ok")
print(f"SUMMARY_ID={summary['id']}")
print(f"SUMMARY_UPDATED={summary['updated_at']}")
print(f"FRESH={str(summary['updated_at'] > since).lower()}")
print(f"CODE_REVIEW={part(state.get('code_review'))}")
print(f"SECURITY_REVIEW={part(state.get('security_review'))}")
print(f"CODE_UNRESOLVED={unresolved(state.get('code_review'))}")
print(f"SECURITY_UNRESOLVED={unresolved(state.get('security_review'))}")
PY
STATUS=$?
rm -rf "$WORK"
[ "$STATUS" -eq 0 ] || { echo "ERROR: Codex state parser failed"; exit 1; }
```

   - `ERROR`, `SUMMARY=missing` or `SUMMARY=unparseable`: stop and report it. This is not a clean result.
   - `USAGE_LIMITED=true`: Codex replied with a usage limit instead of a review. Stop and report it. This skill has
     no `auto` mode, so it doesn't wait and ask again.
   - `CODE_REVIEW` or `SECURITY_REVIEW` is anything but `done` (`missing`, `stale:…`, `on-head:…`): **wait for both.**
     Fix nothing. Report which part is not done for the head and suggest `/wait-then-fix-pr-review PR_NUMBER`.
   - `FRESH=false`: the summary predates this run's last push or review request. Treat it as not done.
   - Otherwise both parts are done for the head. Keep `HEAD_SHA` and `SUMMARY_ID` for the next steps.

3. Fetch the review threads with the same GraphQL query and comment pagination as the CodeRabbit section (step 2),
   but keep only threads where `isResolved=false` AND `comments[0].author.login == "chatgpt-codex-connector"`.
   For each thread, from its first comment:
   - **Kind**: `Code` if the body contains `<!-- codex-code-review-finding:v1 -->`, `Security` if it contains
     `<!-- codex-security-review-finding:v1 -->`. A Codex thread with neither marker is still a finding: record
     its kind as `Unknown` and treat it as Critical/Major.
   - **Badge**: the `P0`–`P3` badge (for example `![P1 Badge](…)`).
   - **Tier**: Critical/Major for P0, P1, and every Security finding whatever its badge. Minor for P2 and P3.

   Read the full conversation, as in the CodeRabbit section: a human reply may clarify, override or reject the
   finding, and that takes precedence over the original suggestion.

4. Read the summary comment (`gh api repos/{owner}/{repo}/issues/comments/SUMMARY_ID --jq .body`) and its
   "Security findings" list. Any security finding there that has no Codex thread (match on file, line and title)
   goes in "Findings Without a Thread". It still needs a `[From Claude][FIXED]`/`[SKIPPED]` disposition, which is
   posted as a row in the PR comment in Phase 5b.

5. Create `/tmp/codex-gh-review.md` with this structure:

```markdown
# Codex Review - PR #XXX (head {short_sha})

## Review Threads

Items that have GitHub thread IDs - will reply individually.

- [ ] **{file}:{line}** | Thread: `{thread_id}` | {Code/Security/Unknown} {P0-P3} | Tier: {Critical/Major or Minor}
  - **Issue**: {description}
  - **Suggested fix**: {suggestion}
  - **Thread context**: {summary of any replies — human overrides, rejections, or clarifications}
  - **Status**: PENDING
  - **Fix notes**:
  - **Commit**:

## Findings Without a Thread

Findings listed in the summary comment with no review thread - will get a row in the PR comment.

- [ ] **{file}:{lines}** | Security {P0-P3} | Tier: Critical/Major
  - **Issue**: {description}
  - **Suggested fix**: {suggestion}
  - **Status**: PENDING
  - **Fix notes**:
  - **Commit**:
```

### Phase 2: Fix Issues

1. For each item, spawn a subagent:

   ```text
   Task(subagent_type="general-purpose", prompt="Fix: {item details}")
   ```

2. As fixes complete, update the document:
   - Mark checkbox `[x]`
   - Set **Status**: `FIXED` or `SKIPPED`
   - Add **Fix notes**: What was done (or why skipped)
   - Leave **Commit**: blank for now

3. Continue until all items are processed.

**Codex:** skipping a Critical/Major-tier finding (P0, P1, or any Security finding) is the user's decision, not
yours. Record it as SKIPPED with your reasoning; Phase 3 hands it back to the user.

### Phase 3: User Review

**STOP HERE** and present a summary to the user with two tables:

**GitHub Posts** — what will be posted to the PR after committing:

| #   | Thread                                          | Reply                              |
| --- | ----------------------------------------------- | ---------------------------------- |
| 1   | service.py stale IDs (PRRT_kw...)  | [From Claude][FIXED] Refactored... |
| 2   | handlers.py marks (PRRT_kw...)     | [From Claude][SKIPPED] Aligned...  |

If there are items not tied to a thread, also show a preview of the aggregated PR comment that will be posted for
those items (**CodeRabbit:** outside-diff-range and nitpick items; **Codex:** findings without a thread).

**Commits:**

| #   | File                            | Issue             | Status  | Notes                   |
| --- | ------------------------------- | ----------------- | ------- | ----------------------- |
| 1   | service.py:137    | None check order  | FIXED   | Reordered checks        |
| 2   | service.py:588    | Description limit | SKIPPED | Intentional for testing |

**Codex:** add the badge and tier to each row, and list every skipped Critical/Major finding separately under
"Needs your decision". The review is not complete while one stands (see "Codex: Completion Check").

Ask: "Ready to commit and post to GitHub?"

### Phase 4: Commit Each Fix

#### Commit Granularity

When a file has multiple fixes:

1. Check if hunks are separable: `git diff <file> | grep "^@@" | wc -l`
2. If multiple hunks: stage individually with `git add -p` (pipe responses)
3. If single hunk (fixes overlap): combine into one commit, note in fix notes

#### Commit Message Rules

See `.claude/skills/commit/SKILL.md` for format and rules.

#### Commit Process

For each FIXED item (not SKIPPED):

1. Stage only the files/hunks changed for that fix
2. Commit with format:

   **CodeRabbit:**

   ```text
   fix({scope}): coderabbit review fix

   {Paste the full item from the document including issue and fix notes}
   ```

   **Codex:**

   ```text
   fix({scope}): codex review fix

   {Paste the full item from the document including issue and fix notes}
   ```

   End the message with the reviewer's footer: **CodeRabbit:** `(Authored by Claude during CodeRabbit Review)`;
   **Codex:** `(Authored by Claude during Codex Review)`. **Codex:** never write `@codex` in a commit message; if
   pasted finding text contains it, drop the `@`.

3. Record the commit hash in the document under **Commit**: `{hash}`

Example (CodeRabbit):

```bash
git add src/services/service.py
git commit -m "$(cat <<'EOF'
fix(service): coderabbit review fix

**service.py:137** | Thread: PRRT_kwDOM2fKEc5sBTEK
- **Issue**: None check order misses edge case
- **Fix notes**: Reordered None checks to handle empty collections first

(Authored by Claude during CodeRabbit Review)
EOF
)"
```

Example (Codex):

```bash
git add src/filament/_client.py
git commit -m "$(cat <<'EOF'
fix(client): codex review fix

**_client.py:212** | Thread: PRRT_kwDOM2fKEc5sBTEK | Code P1 | Tier: Critical/Major
- **Issue**: Subscription callback is dropped when the connection reconnects
- **Fix notes**: Re-register stored callbacks after reconnect

(Authored by Claude during Codex Review)
EOF
)"
```

### Phase 5: Post to GitHub

#### 5a. Reply to Review Threads

For each item in "Review Threads" section, reply using GraphQL:

```bash
gh api graphql -f query='
mutation {
  addPullRequestReviewThreadReply(input: {
    pullRequestReviewThreadId: "THREAD_ID",
    body: "[From Claude][FIXED] Reordered null checks to handle empty collections first.\n\ncommit: abc123f"
  }) {
    comment { id }
  }
}'
```

Reply format:

```text
[From Claude][{FIXED | SKIPPED}] {Details - one line or formatted markdown}

commit: {commit_hash}
```

- For SKIPPED items, omit the commit line
- Keep commit hash bare (no surrounding punctuation) for GitHub auto-linking
- **Codex:** never write `@codex` in a reply

#### 5b. Post PR Comment for Other Items

**CodeRabbit:** for Outside Diff Range and Nitpick items, post a single PR comment using tables:

```bash
gh pr comment PR_NUMBER --body "$(cat <<'EOF'
@coderabbitai [From Claude]

## Outside Diff Range Fixes

| File | Action | Notes |
|------|--------|-------|
| `service.py:88-112` | FIXED<br>def456g | Removed unnecessary type: ignore. Refactored to use proper typing. |
| `handlers.py:100` | SKIPPED | Intentional for testing purposes |

## Nitpick Fixes

| File | Action | Notes |
|------|--------|-------|
| `model.py:1-6` | FIXED<br>ghi789h | Added docstrings |

EOF
)"
```

**Codex:** for Findings Without a Thread, post a single PR comment with one row per finding. It starts with
`[From Claude]` and contains no `@codex` mention anywhere:

```bash
gh pr comment PR_NUMBER --body "$(cat <<'EOF'
[From Claude]

## Codex Findings Without a Thread

| File | Finding | Action | Notes |
|------|---------|--------|-------|
| `_client.py:88-112` | Security P2 | [FIXED]<br>def456g | Validated the server URL before connecting. |
| `options.py:40` | Security P3 | [SKIPPED] | Value is never user-controlled; see thread on line 12. |

EOF
)"
```

#### 5c. Resolve Review Threads

After replying, resolve each thread using GraphQL:

```bash
gh api graphql -f query='
mutation {
  resolveReviewThread(input: {
    threadId: "THREAD_ID"
  }) {
    thread { isResolved }
  }
}'
```

### Phase 6: Push and Request a Re-review

Ask the user before pushing. Don't push without their approval.

- **CodeRabbit:** CodeRabbit reviews the push by itself. Nothing more to do.
- **Codex:** Codex does **not** review a push by itself. After every push, post a new top-level comment whose whole
  body is the review command, and keep its id and time:

  ```bash
  gh api "repos/{owner}/{repo}/issues/PR_NUMBER/comments" -f body='@codex review' \
    --jq '"REQ_ID=\(.id) REQ_TIME=\(.created_at)"'
  ```

  Then suggest `/wait-then-fix-pr-review PR_NUMBER`, which waits for both Codex parts on the new head and handles
  usage limits and silent failures. If the user doesn't want to push now, tell them Codex won't review the fixes
  until they push and ask again.

### Phase 7: Cleanup

Delete the working document:

```bash
rm /tmp/coderabbit-gh-review.md   # CodeRabbit
rm /tmp/codex-gh-review.md        # Codex
```

### Codex: Completion Check

Report whether the Codex review is complete for this PR. It is complete only when all of these hold:

- Both parts are done for the head (`CODE_REVIEW=done` and `SECURITY_REVIEW=done` from the Phase 1 state check)
- Codex is not usage-limited (`USAGE_LIMITED=false`)
- No Codex thread is unresolved
- Every Codex finding has a `[From Claude][FIXED]` or `[From Claude][SKIPPED]` disposition, either as a thread
  reply or as a row in the Phase 5b PR comment
- No skipped finding is in the Critical/Major tier (a skipped one hands back to the user)
- The state is newer than this run's last push or review request (`FRESH=true` with `SINCE` set), and is of the
  current head

After a push, the head has changed, so the review is not complete until Codex has reviewed the new head.

## Notes

- **Resolve threads after replying** - Keeps the PR clean
- **Always post details** - Whether FIXED or SKIPPED, explain what/why
- **One commit per fix** - Even for small changes like typo fixes
- **Cross-check completeness** - **CodeRabbit:** use the "🤖 Fix all issues" section to verify nothing was missed.
  **Codex:** check the summary comment's "Security findings" against the threads
- **Note verbosity** - Simple fixes can have brief notes, but complex changes (refactors, architectural decisions, moving code between files) should have fuller explanations. Don't over-compress notes that involve design decisions or multi-step changes.
- **Codex: no `@codex`** - Any `@codex` mention is a task Codex may act on, including updating the PR. Only ever
  write it as the whole body of a review request

## Persistence

- Follow phases 1-3 without stopping
- **Stop at Phase 3** for user review before commits
- Proceed to phases 4-5 after user approval (no separate review for GitHub posts)
- Ask before the push in Phase 6, then finish with Phase 7 and, for Codex, the completion check
