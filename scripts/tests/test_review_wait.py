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


@unittest.skipIf(not shutil.which("bash"), "needs bash")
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

    def run_block(self, block: str, **env: str) -> subprocess.CompletedProcess[str]:
        path = str(self.directory) + os.pathsep + os.environ["PATH"]
        return subprocess.run(["bash", "-c", block], cwd=REPO, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PATH": path, "TMPDIR": str(self.directory), **env})

    def wait(self, output: str, code: int = 0, **env: str) -> str:
        (self.directory / "output").write_text(output, encoding="utf-8")
        self.executable("state.sh", 'cat "{}"\nexit {}\n'.format(self.directory / "output", code))
        loop = next(b for b in bash_blocks(WAIT) if "CODE_ONLY=0" in b)
        result = self.run_block(loop, PR_NUM="1", STATE_SCRIPT=str(self.directory / "state.sh"), **env)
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

    def test_a_state_error_stops_the_loop(self) -> None:
        self.assertEqual(self.wait("CODEX_STATE_ERROR=x\n", 1), "RESULT=error")

    def test_the_security_review_is_asked_for_once(self) -> None:
        self.assertEqual(self.wait(state("done", since=None), SECURITY_ASKED="1"), "RESULT=stalled")

    def test_the_unpacked_script_is_the_skills_own_with_its_inputs_from_the_environment(self) -> None:
        unpack = next(b for b in bash_blocks(FIX) if "STATE_SCRIPT=$(mktemp)" in b)
        result = self.run_block(unpack)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        script = Path(result.stdout.strip().removeprefix("STATE_SCRIPT=")).read_text(encoding="utf-8")
        original = next(b for b in bash_blocks(FIX) if "CODEX_STATE_ERROR=" in b)
        self.assertEqual(script.split("\n")[:2], ['PR="$CODEX_PR"', 'SINCE="$CODEX_SINCE"'])
        self.assertEqual(script.split("\n")[2:], original.split("\n")[2:])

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
