"""Tests for the Codex review state reader embedded in .claude/skills/fix-pr-review/SKILL.md (§ Codex 1).

    python3 -m unittest discover -s scripts/tests

The reader is a script inside the skill's Markdown. /merge-pr-safely, /shipit and /wait-then-fix-pr-review rely on
what it prints, so a `LANDED=true` or `disposition=FIXED` printed too readily lets an unreviewed or unfixed head
through the merge gate.

The tests take the block out of the skill and run it as the skill says to, as one bash script, with a stand-in `gh`
on PATH that answers from a JSON file. Nothing reads GitHub.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SKILL = Path(__file__).resolve().parents[2] / ".claude" / "skills" / "fix-pr-review" / "SKILL.md"

HEAD = "a" * 40
OLD_HEAD = "b" * 40
BOT = "chatgpt-codex-connector"
ME = "me"

OPENED = "2026-01-01T00:00:00Z"
REQUESTED = "2026-01-03T00:00:00Z"
SUMMARISED = "2026-01-04T00:00:00Z"
LATER = "2026-01-05T00:00:00Z"

P1 = "![P1 Badge](https://example.invalid/p1)"
P2 = "![P2 Badge](https://example.invalid/p2)"
SECURITY_MARKER = "<!-- codex-security-review-finding:v1 -->\n"
FIXED = "[From Claude][FIXED] Done.\n\n"

# The files each commit changes, as [filename, previous_filename]. The finding is on a.cs.
FILES = {
    "1111111": [["b.cs", None], ["a.cs", None]],
    "2222222": [["a.cs", None]],
    "3333333": [["a.cs", None]],
    "5555555": [["renamed.cs", "a.cs"]],
    "6666666": [["b.cs", None]],
}

# What GitHub's compare endpoint says of the commits the replies name. Codex raised each finding on OLD_HEAD.
COMPARED = {
    "1111111..." + HEAD: "ahead",  # On the head, and made after OLD_HEAD.
    OLD_HEAD + "...1111111": "ahead",
    "2222222..." + HEAD: "ahead",  # On the head, and already in OLD_HEAD.
    OLD_HEAD + "...2222222": "behind",
    "3333333..." + HEAD: "diverged",  # Not on the head.
    OLD_HEAD + "...3333333": "ahead",
    "5555555..." + HEAD: "ahead",  # On the head after a rebase, which OLD_HEAD is no longer part of.
    OLD_HEAD + "...5555555": "diverged",
    "6666666..." + HEAD: "ahead",  # On the head and new to Codex, but it changes another file.
    OLD_HEAD + "...6666666": "ahead",
    OLD_HEAD + "..." + HEAD: "ahead",
    OLD_HEAD + "..." + OLD_HEAD: "identical",
}

FAKE_GH = '''\
import json, os, sys

args = sys.argv[1:]
line = " ".join(args)
with open(os.environ["FAKE_GH_DATA"], encoding="utf-8") as file:
    data = json.load(file)

def fail(message):
    sys.stderr.write(message + "\\n")
    sys.exit(1)

if data["fail"] and data["fail"] in line:
    fail("gh: Server Error (HTTP 500)")
if args[:2] == ["pr", "view"]:
    # The reader asks for the head first and last: a second value stands for a push in between.
    counter = os.environ["FAKE_GH_DATA"] + ".heads"
    seen = os.path.exists(counter)
    open(counter, "w").close()
    print(data["heads"][-1 if seen else 0])
elif args[:2] == ["api", "user"]:
    print(data["me"])
elif "/compare/" in line:
    status = data["compared"].get(line.split("/compare/")[1].split(" ")[0])
    if status is None:
        fail("gh: Not Found (HTTP 404)")
    print(status)
elif "/commits/" in line:
    for names in data["files"][line.split("/commits/")[1].split("?")[0]]:
        print(json.dumps(names))
elif "graphql" in args:
    for thread in data["threads"]:
        print(json.dumps(thread))
elif "/timeline" in line:
    for time in data["ready"]:
        print(json.dumps(time))
elif "/reactions" in line:
    for reaction in data["reactions"]:
        print(json.dumps(reaction))
elif "/reviews" in line:
    for review in data["reviews"]:
        print(json.dumps(review))
elif "/comments" in line:
    for comment in data["comments"]:
        print(json.dumps(comment))
else:
    fail("unexpected call: " + line)
'''


def reader() -> str:
    """The skill's script, with its two inputs taken from the environment."""
    blocks = re.findall(r"^```bash\n(.*?)^```$", SKILL.read_text(encoding="utf-8"), re.S | re.M)
    found = [block for block in blocks if "CODEX_STATE_ERROR=" in block]
    assert len(found) == 1, "expected one Codex state script in the fix-pr-review skill, found {}".format(len(found))
    script, inputs = re.subn(r"^(PR|SINCE)=.*$", r'\1="$TEST_\1"', found[0], count=2, flags=re.M)
    assert inputs == 2, "the script no longer starts by setting PR and SINCE"
    return script


def part(**changes: Any) -> dict[str, Any]:
    return {"commit_sha": HEAD, "has_any_findings": False, "status": "completed", **changes}


def summary(security: dict[str, Any] | None, code: dict[str, Any] | None = None, section: str = "") -> str:
    state = {"code_review": code or part(), "security_review": security}
    return (
        "<!-- codex-pull-request-review-summary -->\n"
        "<!-- codex-review-state:v1 " + json.dumps(state) + " -->\n"
        "<details>\n<summary>Codex Review Summary</summary>\n\n" + section + "\n<details> <summary>About</summary>\n"
    )


def findings_section(*lines: str) -> str:
    return "### Security findings\n\n#### Advisory findings (1)\n\n" + "\n".join(lines) + "\n"


def link(thread: int) -> str:
    return "- [A finding](https://example.invalid/pull/1#discussion_r{}) · **High**".format(thread)


def comment(login: str, body: str, created: str, updated: str | None = None) -> dict[str, Any]:
    return {"id": 1, "created_at": created, "updated_at": updated or created, "login": login, "body": body}


ABOUT = (
    "\n    \n\n<details> <summary>\u2139\ufe0f About Codex in GitHub</summary>\n<br/>\n\n"
    "Reviews are triggered.\n\n</details>"
)
TURN = "\n\n<!-- codex-review-turn:04150cccf4953cf5:findings -->"


def receipt(commit: str = HEAD[:10], said: str = "No security issues were found in this pull request.") -> str:
    return (
        "<!-- codex-review-receipt:v1 -->\n\n"
        "### \U0001f6e1\ufe0f Codex Security Review \u00b7 _Automatically triggered_\n\n"
        "Security review completed. " + said + "\n\n**Reviewed commit:** `" + commit + "`\n" + ABOUT
    )


def review(
    extra: str = "", login: str = BOT + "[bot]", commit: str = HEAD, kind: str = "", after: str = ""
) -> dict[str, Any]:
    body = (
        "<!-- codex-review-receipt:v1 -->\n\n\n### \U0001f4a1 Codex " + kind.title() + "Review\n\n"
        "Here are some automated " + kind + "review suggestions for this pull request.\n\n"
        "**Reviewed commit:** `" + commit[:10] + "`\n" + extra + ABOUT + ("" if kind else TURN) + after
    )
    return {"login": login, "commit_id": commit, "html_url": "https://example.invalid/review", "body": body}


def thread(finding: str, *replies: tuple[str, str], number: int = 100, resolved: bool = True) -> dict[str, Any]:
    said = [(BOT, finding), *replies]
    notes = [
        {"fullDatabaseId": str(number), "originalCommit": {"oid": OLD_HEAD}, "author": {"login": login}, "body": body}
        for login, body in said
    ]
    comments = {"pageInfo": {"hasNextPage": False}, "nodes": notes}
    return {"id": "T{}".format(number), "isResolved": resolved, "path": "a.cs", "line": 1, "comments": comments}


@unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "needs bash and an executable script on PATH")
class CodexReviewStateTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        fake = self.root / "gh"
        fake.write_text("#!{}\n{}".format(sys.executable, FAKE_GH), encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.script = self.root / "state.sh"
        self.script.write_text(reader(), encoding="utf-8")

    def read(
        self,
        body: str | None = None,
        *,
        threads: list[dict[str, Any]] | None = None,
        comments: list[dict[str, Any]] | None = None,
        eyes: bool = False,
        thumb: tuple[str, str] | None = None,
        heads: list[str] | None = None,
        since: str = "",
        ready: list[str] | None = None,
        reviews: list[dict[str, Any]] | None = None,
        fail: str = "",
    ) -> tuple[int, str]:
        """Run the reader over a PR whose summary comment is `body` (a clean one by default, "" for none)."""
        body = summary(part()) if body is None else body
        posted = [comment(BOT + "[bot]", body, OPENED, SUMMARISED)] if body else []
        data = {
            "me": ME,
            "heads": heads or [HEAD],
            "comments": posted + (comments or []),
            "threads": threads or [],
            "reactions": [
                *([{"login": BOT + "[bot]", "content": "eyes", "created_at": OPENED}] if eyes else []),
                *([{"login": thumb[0], "content": "+1", "created_at": thumb[1]}] if thumb else []),
            ],
            "compared": COMPARED,
            "files": FILES,
            "ready": ready or [],
            "reviews": reviews or [],
            "fail": fail,
        }
        path = self.root / "data.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        (self.root / "data.json.heads").unlink(missing_ok=True)
        environment = {
            **os.environ,
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "FAKE_GH_DATA": str(path),
            "TEST_PR": "1",
            "TEST_SINCE": since,
        }
        result = subprocess.run(["bash", str(self.script)], env=environment, capture_output=True, text=True)
        self.assertEqual(result.stderr, "")
        return result.returncode, result.stdout

    def assert_landed(self, expected: bool, output: tuple[int, str]) -> None:
        self.assertEqual(output[0], 0, output[1])
        self.assertIn("\nLANDED={}\n".format(str(expected).lower()), output[1])

    def assert_stops(self, reason: str, output: tuple[int, str]) -> None:
        self.assertEqual(output[0], 1, output[1])
        self.assertRegex(output[1], "CODEX_STATE_ERROR=.*" + re.escape(reason))
        self.assertNotIn("LANDED=", output[1])

    def assert_thread(self, expected: str, finding: str, *replies: tuple[str, str]) -> None:
        code, output = self.read(threads=[thread(finding, *replies)])
        self.assertEqual(code, 0, output)
        self.assertIn(expected + ' "a.cs":1\n', output)

    # Whether a review landed

    def test_both_reviews_of_the_head_land(self) -> None:
        self.assert_landed(True, self.read())

    def test_a_review_that_is_missing_running_or_of_an_older_commit_has_not_landed(self) -> None:
        for name, body in {
            "security running": summary(part(status="running", has_any_findings=None)),
            "security missing": summary(None),
            "security of an older commit": summary(part(commit_sha=OLD_HEAD)),
            "code of an older commit": summary(part(), part(commit_sha=OLD_HEAD)),
        }.items():
            with self.subTest(name):
                self.assert_landed(False, self.read(body))

    def test_no_summary_has_not_landed(self) -> None:
        output = self.read("")
        self.assertIn("SUMMARY=missing\n", output[1])
        self.assert_landed(False, output)

    def test_a_summary_someone_else_posted_is_not_codex(self) -> None:
        for login in ("someone", BOT, "coderabbitai[bot]"):
            with self.subTest(login):
                output = self.read("", comments=[comment(login, summary(part()), OPENED, SUMMARISED)])
                self.assertIn("SUMMARY=missing\n", output[1])
                self.assert_landed(False, output)

    def test_a_usage_limit_someone_else_posted_is_not_codex(self) -> None:
        for login in ("someone", BOT, "coderabbitai[bot]"):
            with self.subTest(login):
                output = self.read(comments=[comment(login, "You have reached your Codex usage limits.", LATER)])
                self.assertIn("USAGE_LIMITED=false\n", output[1])
                self.assert_landed(True, output)

    def test_a_state_older_than_the_pr_being_marked_ready_does_not_count(self) -> None:
        self.assert_landed(True, self.read(ready=[OPENED, REQUESTED]))
        self.assert_landed(False, self.read(ready=[LATER, OPENED]))
        limit = comment(BOT + "[bot]", "You have reached your Codex usage limits.", REQUESTED)
        running = summary(part(status="running", has_any_findings=None))
        self.assertIn("USAGE_LIMITED=false\n", self.read(running, comments=[limit], ready=[LATER])[1])

    def test_a_state_older_than_the_latest_request_does_not_answer_it(self) -> None:
        self.assert_landed(True, self.read(comments=[comment(ME, "@codex review", REQUESTED)]))
        self.assert_landed(False, self.read(comments=[comment(ME, "@codex review", LATER)]))
        self.assert_landed(False, self.read(comments=[comment(ME, "@codex security review", LATER)]))
        self.assert_landed(False, self.read(since=LATER))

    def test_work_in_progress_or_a_push_during_the_read_has_not_landed(self) -> None:
        self.assert_landed(False, self.read(eyes=True))
        moved = self.read(heads=[HEAD, OLD_HEAD])
        self.assertIn("HEAD_MOVED=true\n", moved[1])
        self.assert_landed(False, moved)

    def test_a_usage_limit_counts_until_a_later_review_supersedes_it(self) -> None:
        limit = "You have reached your Codex usage limits for code reviews."
        refused = self.read(comments=[comment(BOT + "[bot]", limit, LATER)])
        self.assertIn("USAGE_LIMITED=true since " + LATER, refused[1])
        self.assert_landed(False, refused)
        superseded = self.read(comments=[comment(BOT + "[bot]", limit, OPENED)])
        self.assertIn("USAGE_LIMITED=false\n", superseded[1])
        self.assert_landed(True, superseded)

    def test_a_state_that_cannot_be_read_stops(self) -> None:
        marker = "<!-- codex-pull-request-review-summary -->\n"
        for reason, body in {
            "has 0 state lines": marker,
            "not valid JSON": marker + "<!-- codex-review-state:v1 {oops -->\n",
            "has 2 state lines": summary(part()) + summary(part()),
        }.items():
            with self.subTest(reason):
                self.assert_stops(reason, self.read(body))

    def test_two_summary_comments_stop(self) -> None:
        second = comment(BOT + "[bot]", summary(part()), OPENED, SUMMARISED)
        self.assert_stops("more than one Codex summary comment", self.read(comments=[second]))

    def test_a_head_that_is_not_a_full_commit_sha_stops(self) -> None:
        for head in ("", "abc1234", "A" * 40, HEAD + "a", "null"):
            with self.subTest(head):
                self.assert_stops("head is not a commit SHA", self.read(heads=[head]))
        self.assert_stops("head is not a commit SHA", self.read(heads=[HEAD, ""]))

    def test_a_malformed_since_stops(self) -> None:
        self.assert_stops("SINCE is not a GitHub time", self.read(since="yesterday"))

    def test_a_failed_call_stops(self) -> None:
        for call in ("pr view", "api user", "/comments", "/timeline", "/reactions", "graphql", "/reviews"):
            with self.subTest(call):
                self.assert_stops("gh failed", self.read(fail=call))

    # The list of security findings

    def test_a_security_list_that_is_missing_or_unreadable_stops(self) -> None:
        found = part(has_any_findings=True)
        unlisted, prose = "lists no security finding", "has a line that is not a finding"
        renamed = findings_section(link(100)).replace("Security f", "F")
        for name, reason, body in (
            ("no section", unlisted, summary(found)),
            ("nothing says there were no findings", unlisted, summary(part(has_any_findings=None))),
            ("empty section", unlisted, summary(found, section=findings_section())),
            ("renamed heading", unlisted, summary(found, section=renamed)),
            ("only prose", prose, summary(found, section=findings_section("See the dashboard."))),
            ("prose beside a finding", prose, summary(found, section=findings_section(link(100), "One more."))),
            ("a thread that is not there", "were not found: 999", summary(found, section=findings_section(link(999)))),
        ):
            with self.subTest(name):
                self.assert_stops(reason, self.read(body, threads=[thread(P2)]))

    def test_a_clean_security_review_is_accepted_from_codexs_own_comment(self) -> None:
        clean = summary(part(has_any_findings=None))
        bot = BOT + "[bot]"
        self.assert_landed(True, self.read(clean, comments=[comment(bot, receipt(), SUMMARISED)]))
        asked = comment(ME, "@codex review", REQUESTED)
        self.assert_landed(True, self.read(clean, comments=[asked, comment(bot, receipt(), SUMMARISED)]))
        # A new request makes the state old. That is a review to wait for, not a state that cannot be read.
        again = comment(ME, "@codex review", LATER)
        self.assert_landed(False, self.read(clean, comments=[again, comment(bot, receipt(), SUMMARISED)]))
        for name, body, posted in (
            ("someone else's", clean, [comment("someone", receipt(), SUMMARISED)]),
            ("another commit", clean, [comment(bot, receipt(OLD_HEAD[:10]), SUMMARISED)]),
            ("says something else", clean, [comment(bot, receipt(said="2 security issues were found."), SUMMARISED)]),
            ("the state says it found something", summary(part(has_any_findings=True)),
             [comment(bot, receipt(), SUMMARISED)]),
        ):
            with self.subTest(name):
                self.assert_stops("lists no security finding", self.read(body, comments=posted))

    def test_a_second_clean_security_review_of_a_commit_needs_a_new_thumbs_up(self) -> None:
        clean = summary(part(has_any_findings=None))
        bot, waiting = BOT + "[bot]", "SECURITY_REVIEW_UNCONFIRMED=true\n"
        old = comment(bot, receipt(), OPENED)
        asked = comment(ME, "@codex review", REQUESTED)
        cases: dict[str, dict[str, Any]] = {
            "asked again": {"comments": [old, asked]},
            "marked ready": {"comments": [old], "ready": [REQUESTED]},
        }
        for name, given in cases.items():
            with self.subTest(name):
                output = self.read(clean, thumb=(bot, SUMMARISED), **given)
                self.assertNotIn(waiting, output[1])
                self.assert_landed(True, output)
                for thumb in (None, (bot, OPENED), (bot, REQUESTED), ("someone", SUMMARISED), (BOT, SUMMARISED)):
                    output = self.read(clean, thumb=thumb, **given)
                    self.assertIn(waiting, output[1])
                    self.assert_landed(False, output)
        # No thumbs-up comes when the code review found something, so its findings are not held back for one.
        both_parts = summary(part(has_any_findings=None), part(has_any_findings=True))
        output = self.read(both_parts, comments=[old, asked], threads=[thread(P2)])
        self.assertNotIn(waiting, output[1])
        self.assert_landed(True, output)
        # A thumbs-up alone does not say for which commit, and it does not outweigh a finding.
        fresh = (bot, SUMMARISED)
        other = comment(bot, receipt(OLD_HEAD[:10]), OPENED)
        self.assert_stops("lists no security finding", self.read(clean, comments=[other, asked], thumb=fresh))
        found = summary(part(has_any_findings=True))
        self.assert_stops("lists no security finding", self.read(found, comments=[old, asked], thumb=fresh))

    def test_a_listed_finding_with_no_thread_is_printed(self) -> None:
        output = self.read(summary(part(has_any_findings=True), section=findings_section("- A finding")))
        self.assertIn('FINDING_WITHOUT_THREAD="- A finding"\n', output[1])

    def test_a_listed_thread_is_a_security_finding_without_its_marker(self) -> None:
        body = summary(part(has_any_findings=True), section=findings_section(link(100)))
        output = self.read(body, threads=[thread(P2), thread(P2, number=101)])
        self.assertIn("THREAD T100 resolved security P2 major disposition=NONE", output[1])
        self.assertIn("THREAD T101 resolved code P2 minor disposition=NONE", output[1])

    def test_a_code_review_that_found_something_needs_a_code_thread(self) -> None:
        security = thread(SECURITY_MARKER + P2, number=101)
        for found in (True, None):
            body = summary(part(), part(has_any_findings=found))
            with self.subTest(found):
                self.assert_stops("the code review does not say it found nothing", self.read(body, threads=[security]))
                self.assert_landed(True, self.read(body, threads=[thread(P2)]))
        # A review still running has nothing to show yet.
        self.assert_landed(False, self.read(summary(part(), part(status="running", has_any_findings=None))))

    def test_a_finding_only_in_a_review_body_is_printed(self) -> None:
        body = summary(part(), part(has_any_findings=True))
        printed = "REVIEW_BODY_TO_READ=https://example.invalid/review\n"
        output = self.read(body, reviews=[review("a.cs:3 loses the error.\n")])
        self.assertIn(printed, output[1])
        self.assert_landed(True, output)
        self.assertIn(printed, self.read(body, threads=[thread(P2)], reviews=[review("One more.\n")])[1])
        for name, given in {
            "only the fixed text": review(),
            "someone else's": review("A finding.", login="someone"),
            "another commit": review("A finding.", commit=OLD_HEAD),
            "only the security review's": review("A finding.", kind="security "),
        }.items():
            with self.subTest(name):
                self.assert_stops("the code review does not say it found nothing", self.read(body, reviews=[given]))
        self.assertNotIn(printed, self.read(reviews=[review(), review(kind="security ")])[1])
        # Text below the footer counts, and so does a footer that never closes.
        self.assertIn(printed, self.read(body, reviews=[review(after="\n\na.cs:3 loses the error.")])[1])
        self.assertIn(printed, self.read(reviews=[review(kind="security ", after="\n\nA finding.")])[1])
        unclosed = review()
        unclosed["body"] = unclosed["body"].replace("</details>", "")
        self.assertIn(printed, self.read(reviews=[unclosed])[1])

    # Tiers and dispositions

    def test_tiers(self) -> None:
        self.assert_thread("code P2 minor disposition=NONE", P2)
        self.assert_thread("code P1 major disposition=NONE", P1)
        self.assert_thread("code no-badge major disposition=NONE", "No badge.")
        self.assert_thread("security P2 major disposition=NONE", SECURITY_MARKER + P2)

    def test_a_major_fix_needs_a_commit_on_the_head_that_codex_had_not_reviewed(self) -> None:
        for reply in ("commit: 1111111", "_commit: 1111111_", "commit: `1111111`", "commit: 2222222\ncommit: 1111111",
                      "commit: 5555555"):
            with self.subTest(reply):
                self.assert_thread("major disposition=FIXED", P1, (ME, FIXED + reply))
        for name, reply in {
            "no commit": "",
            "already in the reviewed commit": "commit: 2222222",
            "the reviewed commit": "commit: " + OLD_HEAD,
            "not on the head": "commit: 3333333",
            "unknown": "commit: 4444444",
            "another file": "commit: 6666666",
            "another file, with no reason": "commit: 6666666\nelsewhere:",
            "another file, with only markup as the reason": "commit: 6666666\n_elsewhere: _",
            "a reason does not replace being new": "commit: 2222222\nelsewhere: the caller was wrong",
            "a reason does not replace being on the head": "commit: 3333333\nelsewhere: the caller was wrong",
        }.items():
            with self.subTest(name):
                self.assert_thread("major disposition=FIXED-UNPROVEN", P1, (ME, FIXED + reply))

    def test_a_fix_in_another_file_needs_the_reason(self) -> None:
        for reply in ("commit: 6666666\nelsewhere: the caller was wrong", "_commit: 6666666_\n_elsewhere: the caller_"):
            with self.subTest(reply):
                self.assert_thread("major disposition=FIXED", P1, (ME, FIXED + reply))

    def test_a_commit_that_cannot_be_checked_stops(self) -> None:
        fixed = thread(P1, (ME, FIXED + "commit: 1111111"))
        for call in ("/compare/", "/commits/"):
            with self.subTest(call):
                self.assert_stops("gh failed", self.read(threads=[fixed], fail=call))

    def test_only_the_logged_in_account_answers_a_finding(self) -> None:
        self.assert_thread("major disposition=NONE", P1, ("someone", FIXED + "commit: 1111111"))
        self.assert_thread("major disposition=NONE", P1, ("someone", "[From Claude][SKIPPED] Decided by the user: ok"))
        self.assert_thread("minor disposition=NONE", P2, ("someone", FIXED))
        self.assert_thread("minor disposition=FIXED", P2, (ME, FIXED))

    def test_a_thread_someone_else_opened_is_not_a_codex_finding(self) -> None:
        copied = thread(P1)
        copied["comments"]["nodes"][0]["author"]["login"] = "someone"
        self.assertNotIn("THREAD", self.read(threads=[copied])[1])

    def test_a_skip_the_user_decided_is_told_apart(self) -> None:
        self.assert_thread("major disposition=SKIPPED", P1, (ME, "[From Claude][SKIPPED] Not worth it."))
        self.assert_thread(
            "major disposition=SKIPPED-BY-USER", P1, (ME, "[From Claude][SKIPPED] Decided by the user: accepted.")
        )

    def test_a_thread_with_more_comments_than_were_read_stops(self) -> None:
        long = thread(P2, (ME, FIXED))
        long["comments"]["pageInfo"]["hasNextPage"] = True
        self.assert_stops("thread T100 has more comments than were read", self.read(threads=[long]))

    def test_the_latest_reply_is_the_disposition(self) -> None:
        self.assert_thread(
            "major disposition=SKIPPED", P1, (ME, FIXED + "commit: 1111111"), (ME, "[From Claude][SKIPPED] Reverted.")
        )


if __name__ == "__main__":
    unittest.main()
