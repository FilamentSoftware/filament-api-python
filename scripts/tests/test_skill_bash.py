"""Tests for the bash in the skills' Markdown, and for the reviewer check in .claude/skills/fix-pr-review/SKILL.md.

    python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SKILLS = REPO / ".claude" / "skills"
LINE = "- **PR reviewer: codex**\n"


def bash_blocks(path: Path) -> list[str]:
    # A four-backtick fence quotes an example, which is not a script.
    text = re.sub(r"^````.*?^````$", "", path.read_text(encoding="utf-8"), flags=re.S | re.M)
    return [
        re.sub("^" + indent, "", block, flags=re.M)
        for indent, block in re.findall(r"^( *)```bash\n(.*?)^\1```$", text, re.S | re.M)
    ]


@unittest.skipIf(not shutil.which("bash"), "needs bash")
class SkillBashTests(unittest.TestCase):
    def test_every_block_parses_and_has_no_token_the_skill_loader_replaces(self) -> None:
        paths = sorted([*SKILLS.rglob("*.md"), *(REPO / ".codex" / "skills").rglob("*.md")])
        self.assertGreater(sum(len(bash_blocks(path)) for path in paths), 30)
        for path in paths:
            for block in bash_blocks(path):
                with self.subTest(file=str(path.relative_to(REPO)), block=block[:60]):
                    self.assertNotRegex(block, r"\$\{?[0-9]")
                    filled = re.sub(r"<[A-Za-z][^<>\n]*>", "X", block)
                    result = subprocess.run(["bash", "-n"], input=filled, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_reviewer_block_exists_once(self) -> None:
        holders = [p.parent.name for p in SKILLS.glob("*/SKILL.md") if "REVIEWER_LINES=$(" in p.read_text("utf-8")]
        self.assertEqual(holders, ["fix-pr-review"])

    def test_the_reviewer_block_accepts_exactly_one_valid_line(self) -> None:
        block = next(b for b in bash_blocks(SKILLS / "fix-pr-review" / "SKILL.md") if "REVIEWER_LINES=$(" in b)
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            memory = Path(directory) / ".claude" / "CLAUDE.md"
            memory.parent.mkdir()
            for name, text, expected in (
                ("codex", LINE, "REVIEWER=codex\n"),
                ("coderabbit", LINE.replace("codex", "coderabbit"), "REVIEWER=coderabbit\n"),
                ("CRLF", "# Notes\r\n" + LINE.replace("\n", "\r\n"), "REVIEWER=codex\n"),
                ("missing", "# Notes\n", None),
                ("duplicate", LINE * 2, None),
                ("two values", LINE + LINE.replace("codex", "coderabbit"), None),
                ("unknown", LINE.replace("codex", "other"), None),
                ("trailing space", LINE.replace("\n", " \n"), None),
            ):
                with self.subTest(name):
                    memory.write_bytes(text.encode())
                    result = subprocess.run(["bash", "-c", block], cwd=directory, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1 if expected is None else 0)
                    if expected is None:
                        self.assertTrue(result.stdout.startswith("ERROR: "), result.stdout)
                    else:
                        self.assertEqual(result.stdout, expected)


if __name__ == "__main__":
    unittest.main()
