"""README, "Taking text out for good": its commands are run here as they stand there."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEXT = 'pa"ss\\<w>ö&9\tend'                 # every kind of character the store files spell another way


def block(name: str) -> str:
    """The shell block that follows `<!-- removal: NAME -->` in the README."""
    found = re.findall(rf"<!-- removal: {name} -->\n```bash\n(.*?)```", (ROOT / "README.md").read_text(encoding="utf-8"), re.S)
    assert len(found) == 1, f"README: {len(found)} blocks named {name}"
    return found[0]


@unittest.skipIf(os.name == "nt", "the procedure is written for a POSIX shell")
@unittest.skipUnless(shutil.which("git-filter-repo"), "git-filter-repo is not installed")
class RemovalTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        (self.top / "gitconfig").write_text(
            "[user]\nname = t\nemail = t@example.invalid\n[init]\ndefaultBranch = main\n", encoding="utf-8")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "CAIRN_"))},
                    "PATH": f"{ROOT / 'bin'}{os.pathsep}{os.environ['PATH']}", "BEADS_ACTOR": "t",
                    "GIT_CONFIG_GLOBAL": str(self.top / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
                    "remote": f"file://{self.top}/remote.git", "words": str(self.top / "work" / "words")}
        self.a, self.b, self.work = self.top / "a", self.top / "b", self.top / "work"
        self.work.mkdir()
        (self.work / "secret.txt").write_text(TEXT + "\n", encoding="utf-8")
        self.sh(self.top, "git init -q --bare remote.git && git clone -q remote.git a")
        self.run_in(self.a, "cairn", "init", "-p", "t")
        self.run_in(self.a, "cairn", "create", "--id", "t-aaa", "--title", "before it")
        self.commit("first")
        self.first = self.sh(self.a, "git rev-parse HEAD")

    def run_in(self, cwd: Path, *argv: str) -> str:
        done = subprocess.run(argv, cwd=cwd, env=self.env, capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.returncode, 0, f"{argv}: {done.stdout}{done.stderr}")
        return done.stdout.strip()

    def sh(self, cwd: Path, script: str) -> str:
        return self.run_in(cwd, "bash", "-euo", "pipefail", "-c", script)

    def commit(self, message: str) -> None:
        self.sh(self.a, "cairn export --all > rows; grep -v '\"_type\":\"memory\"' rows > .cairn/issues.jsonl || true;"
                        "grep '\"_type\":\"memory\"' rows > .cairn/memories.jsonl || true; rm rows;"
                        "cairn export --allocator -o .cairn/allocator.json; cairn export --events -o .cairn/events.jsonl;"
                        "git add .cairn; git add -u")
        self.run_in(self.a, "git", "commit", "-qm", message)

    def spill(self) -> None:
        """The text in every place a store can hold it, some of it overwritten or deleted since."""
        self.run_in(self.a, "cairn", "create", "--id", "t-bbb", "--title", f"title {TEXT}")
        self.run_in(self.a, "cairn", "create", "--id", "t-ccc", "--title", "gone", "--description", TEXT)
        self.run_in(self.a, "cairn", "note", "t-bbb", f"note {TEXT}")
        self.run_in(self.a, "cairn", "comment", "t-bbb", f"comment {TEXT}")
        self.run_in(self.a, "cairn", "remember", "--key", "k", f"body {TEXT}")
        (self.a / "plain.txt").write_text(f"plain {TEXT}\n", encoding="utf-8")
        self.run_in(self.a, "git", "add", "plain.txt")
        self.commit(f"spilled {TEXT}")
        self.run_in(self.a, "cairn", "update", "t-bbb", "--title", "clean")
        self.run_in(self.a, "cairn", "delete", "t-ccc", "--force")
        self.run_in(self.a, "cairn", "forget", "k")
        self.commit("tidied")

    def check(self, checkout: Path) -> str:
        done = subprocess.run(["bash", "-c", block("check")], cwd=checkout, env=self.env,
                              capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.stderr, "")
        return done.stdout

    def assert_clean(self, checkout: Path) -> None:
        self.assertEqual(self.check(checkout), "")
        self.assertIn("equal", self.run_in(checkout, "cairn", "sync", "--status"))
        shown = self.run_in(checkout, "cairn", "show", "t-bbb")
        self.assertIn("note [removed]", shown)
        self.assertIn("comment [removed]", shown)
        self.assertIn("body [removed]", self.run_in(checkout, "cairn", "history", "--memory", "k"))
        self.run_in(checkout, "cairn", "create", "--title", "writes work again")

    def test_the_text_leaves_the_remote_and_every_clone(self) -> None:
        self.spill()
        self.sh(self.a, "git push -q -u origin main && git tag old && git push -q origin old")
        self.sh(self.top, "git clone -q remote.git b && cd b && cairn sync")
        (self.b / ".cairn" / "cairn.db.before-sync-1").write_text(TEXT, encoding="utf-8")
        (self.b / ".gitattributes").write_text("mine\n", encoding="utf-8")
        self.sh(self.work, block("words"))
        found = self.check(self.b)
        for place in ("events.jsonl", "issues.jsonl", "cairn.db", "before-sync-1", "plain.txt", "spilled"):
            self.assertIn(place, found)

        self.sh(self.work, block("rewrite"))
        self.sh(self.work, block("push"))
        for checkout in (self.a, self.b):
            self.sh(checkout, block("checkout"))
            self.assert_clean(checkout)
            self.assertEqual(self.sh(checkout, "git merge-base HEAD " + self.first), self.first)
        self.assertEqual((self.b / ".gitattributes").read_text(encoding="utf-8"), "mine\n")
        self.sh(self.top, "git clone -q remote.git fresh && cd fresh && cairn sync")
        self.assert_clean(self.top / "fresh")

    def test_an_old_database_cannot_bring_the_text_back_by_itself(self) -> None:
        self.spill()
        self.sh(self.a, "git push -q -u origin main")
        for name in ("words", "rewrite", "push"):
            self.sh(self.work, block(name))
        self.sh(self.a, "\n".join(block("checkout").splitlines()[:2]))
        for argv in (["cairn", "create", "--title", "x"], ["cairn", "sync"]):
            done = subprocess.run(argv, cwd=self.a, env=self.env, capture_output=True, encoding="utf-8", timeout=60)
            self.assertEqual(done.returncode, 2, argv)

    def test_a_commit_that_was_never_pushed(self) -> None:
        self.sh(self.a, "git push -q -u origin main")
        self.spill()
        self.env["remote"] = f"file://{self.a}"
        self.sh(self.work, block("words"))
        self.sh(self.work, block("rewrite").replace("git clone", "git clone --no-local"))
        self.sh(self.a, "\n".join([f"git fetch {self.work / 'clean'} main && git reset --keep FETCH_HEAD",
                                    *block("checkout").splitlines()[2:]]))
        self.assert_clean(self.a)
        self.assertEqual(self.sh(self.a, "git rev-parse origin/main"), self.first)


if __name__ == "__main__":
    unittest.main()
