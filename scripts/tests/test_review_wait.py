"""Tests for the scripts around the Codex state reader: how /fix-pr-review unpacks it, and the loop with which
/wait-then-fix-pr-review runs it. The reader itself is tested by test_codex_review_state.py.

    python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from test_skill_bash import REPO, SKILLS, bash_blocks

FIX = SKILLS / "fix-pr-review" / "SKILL.md"
WAIT = SKILLS / "wait-then-fix-pr-review" / "SKILL.md"


def state(code: str = "not-done", security: str = "not-done", since: int | None = 1, picked_up: bool = True,
          limited: str = "false", landed: str = "false", commit: str = "old") -> str:
    lines = ["HEAD=new", "CODE_REVIEW={} (status any, commit {})".format(code, commit),
             "SECURITY_REVIEW={} (status None, commit None)".format(security), "USAGE_LIMITED=" + limited]
    if since is not None:
        lines.append("SINCE=2026-01-01T00:00:00Z ({} minutes ago)".format(since))
    return "\n".join([*lines, "PICKED_UP=" + str(picked_up).lower(), "LANDED=" + landed]) + "\n"


@unittest.skipIf(not (shutil.which("bash") and shutil.which("git")), "needs bash and git")
class ReviewWaitTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.executable("sleep", "exit 0\n")

    def executable(self, name: str, body: str) -> None:
        path = self.directory / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8", newline="\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def run_block(self, block: str, cwd: Path = REPO, **env: str) -> subprocess.CompletedProcess[str]:
        path = str(self.directory) + os.pathsep + os.environ["PATH"]
        return subprocess.run(["bash", "-c", block], cwd=cwd, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": path, "TMPDIR": str(self.directory), **env})

    def wait(self, output: str, code: int = 0, **env: str) -> str:
        (self.directory / "output").write_text(output, encoding="utf-8")
        self.executable("state.sh", 'cat "{}"\nexit {}\n'.format(self.directory / "output", code))
        loop = next(b for b in bash_blocks(WAIT) if "CODE_ONLY=0" in b)
        result = self.run_block(loop, PR_NUM="1", STATE_SCRIPT=str(self.directory / "state.sh"), cwd=REPO, **env)
        return result.stdout.strip().split("\n")[-1]

    def test_the_loop_stops_for_each_result(self) -> None:
        for name, output, expected in (
            ("landed", state("done", "done", landed="true"), "landed"),
            ("usage limit", state(limited="true since 2026-01-01T00:00:00Z"), "usage_limit"),
            ("not picked up", state(since=5, picked_up=False), "not_picked_up"),
            ("stalled", state(since=45), "stalled"),
            ("stalled with nothing to measure from", state(since=None), "stalled"),
            ("security missing", state("done"), "security_missing"),
            ("an older commit is not work on the head", state(since=6, picked_up=False), "not_picked_up"),
            ("work on the head counts as picked up", state(since=None, picked_up=False, commit="new"), "stalled"),
            ("no output", "", "error"),
        ):
            with self.subTest(name):
                self.assertEqual(self.wait(output), "RESULT=" + expected)

    def test_a_missing_thumbs_up_is_waited_for_and_never_asked_for(self) -> None:
        unconfirmed = "SECURITY_REVIEW_UNCONFIRMED=true\n"
        # Past every shorter limit, the loop still ends only at the 45 minutes, not with a result that asks again.
        self.assertEqual(self.wait(unconfirmed + state("done", "done", since=None)), "RESULT=stalled")
        self.assertEqual(self.wait(unconfirmed + state("done", "done", since=45)), "RESULT=stalled")

    def test_a_state_error_stops_the_loop(self) -> None:
        self.assertEqual(self.wait("CODEX_STATE_ERROR=x\n", 1), "RESULT=error")

    def test_the_security_review_is_asked_for_once(self) -> None:
        self.assertEqual(self.wait(state("done", since=None), SECURITY_ASKED="1"), "RESULT=stalled")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(["git", "-C", str(self.checkout), *identity, *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, text: str) -> str:
        path = self.checkout / ".claude/skills/fix-pr-review/SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        return self.git("rev-parse", "HEAD")

    def pull_request(self, develop: str) -> None:
        """A checkout of a PR branch that has the real skill, over a develop whose skill is `develop`."""
        origin = self.directory / "origin.git"
        self.checkout = self.directory / "checkout"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "develop", str(self.checkout)], check=True)
        self.git("remote", "add", "origin", str(origin))
        self.base = self.commit(develop)
        self.git("push", "-q", "origin", "develop")
        self.git("checkout", "-q", "-b", "topic")
        self.head = self.commit(FIX.read_text(encoding="utf-8"))
        self.git("push", "-q", "origin", "topic", "HEAD:refs/pull/1/head")

    def unpack(self, view: str = "OPEN develop {head} false me topic",
               pushes: tuple[str, ...] = ("push me {base} {head}", "branch_creation me {zero} {base}"),
               ) -> subprocess.CompletedProcess[str]:
        def rows(*lines: str) -> str:
            filled = [line.format(head=self.head, base=self.base, zero="0" * 40) for line in lines]
            return "".join(line.replace(" ", "\t") + "\n" for line in filled)

        (self.directory / "view").write_text(rows(view), encoding="utf-8")
        (self.directory / "pushes").write_text(rows(*pushes), encoding="utf-8")
        self.executable("gh", 'case "$*" in "api user"*) echo me ;; "pr view"*) cat "{0}/view" ;;\n'
                              '*activity*) cat "{0}/pushes" ;; *) exit 1 ;; esac\n'.format(self.directory))
        block = next(b for b in bash_blocks(FIX) if "STATE_SCRIPT=$(mktemp)" in b)
        return self.run_block(block, cwd=self.checkout, CODEX_PR="1")

    def unpacked(self, result: subprocess.CompletedProcess[str]) -> str:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return Path(result.stdout.strip().split("STATE_SCRIPT=")[1]).read_text(encoding="utf-8")

    def refused(self, reason: str, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertRegex(result.stdout, "ERROR: .*" + reason)
        self.assertNotIn("STATE_SCRIPT=", result.stdout)

    def test_the_state_script_comes_from_develop_whatever_the_branch_holds(self) -> None:
        self.pull_request(FIX.read_text(encoding="utf-8"))
        self.commit(FIX.read_text(encoding="utf-8").replace("def codex_eyes(", "evil = 1\ndef codex_eyes("))
        # Not this account's PR, either: develop's copy needs no trust in the branch.
        result = self.unpack(view="OPEN develop {head} true someone topic")
        script = self.unpacked(result)
        self.assertNotIn("BOOTSTRAP", result.stdout)
        original = next(b for b in bash_blocks(FIX) if "CODEX_STATE_ERROR=" in b)
        self.assertEqual(script.split("\n")[:2], ['PR="$CODEX_PR"', 'SINCE="$CODEX_SINCE"'])
        self.assertEqual(script.split("\n")[2:], original.split("\n")[2:])

    def test_the_bootstrap_takes_the_script_from_ones_own_pr(self) -> None:
        self.pull_request("No script yet.\n")
        result = self.unpack()
        self.assertIn("def codex_eyes(", self.unpacked(result))
        self.assertIn("BOOTSTRAP", result.stdout)

    def test_the_bootstrap_refuses_what_someone_else_could_have_written(self) -> None:
        self.pull_request("No script yet.\n")
        created, pushed, own = "branch_creation me {zero} {base}", "push me {base} {head}", "only your own open PR"
        cases: tuple[tuple[str, dict[str, Any]], ...] = (
            (own, {"view": "CLOSED develop {head} false me topic"}),
            (own, {"view": "OPEN main {head} false me topic"}),
            (own, {"view": "OPEN develop {head} true me topic"}),
            (own, {"view": "OPEN develop {head} false someone topic"}),
            ("could not read the PR", {"view": "OPEN develop abc false me topic"}),
            ("someone pushed", {"pushes": ("push someone {base} {head}", created)}),
            ("someone pushed", {"pushes": (pushed, "branch_creation someone {zero} {base}")}),
            ("does not lead to", {"pushes": (created,)}),
            ("does not (lead|reach)", {"pushes": (pushed,)}),
        )
        for reason, given in cases:
            with self.subTest(given):
                self.refused(reason, self.unpack(**given))
        self.commit(FIX.read_text(encoding="utf-8") + "Changed.\n")
        self.refused("not the one pushed", self.unpack())

    def test_a_failed_fetch_unpacks_nothing(self) -> None:
        self.pull_request(FIX.read_text(encoding="utf-8"))
        self.git("remote", "set-url", "origin", str(self.directory / "gone"))
        self.refused("could not fetch develop", self.unpack())

    def test_a_coderabbit_wait_counts_only_coderabbits_comments(self) -> None:
        poll = next(b for b in bash_blocks(WAIT) if "seq 1 32" in b)
        calls = [line for line in poll.split("\n") if "/comments" in line]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn('select(.user.login == "coderabbitai[bot]")', call)

    def test_an_audit_stops_when_the_fetch_fails(self) -> None:
        scope = next(b for b in bash_blocks(SKILLS / "audit-branch" / "SKILL.md") if "BASE=develop" in b)
        self.executable("git", "exit 1\n")
        result = self.run_block(scope)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ERROR: could not fetch", result.stdout)

    def test_the_wrappers_carry_the_skills_descriptions(self) -> None:
        for skill in (FIX, WAIT):
            wrapper = REPO / ".codex" / skill.relative_to(REPO / ".claude")
            found = [re.findall(r"^description: .*$", p.read_text(encoding="utf-8"), re.M)[0] for p in (skill, wrapper)]
            self.assertEqual(found[0], found[1])


if __name__ == "__main__":
    unittest.main()
