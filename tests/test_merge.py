"""`cairn merge` (workspace-d3ct.1): two real clones of one git repo, both write, a real `git pull`
meets them, and the merge joins their stores or refuses naming what both changed."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import List

from cairn import sync as syncmod

from .helpers import StoreCase

FILES = ("issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl")
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class MergeCase(StoreCase):
    clone = ("clone", "-q")

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("BEADS_ACTOR", None)
        self.origin = self.workspace / "origin.git"
        self.a, self.b = self.workspace / "a", self.workspace / "b"
        self.git(self.workspace, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.workspace, *self.clone, str(self.origin), str(self.a))
        self.ok(self.a, "init", "--prefix", "t")
        self.shared = self.w(self.a, "create", "--silent", "--title", "shared work", "-d", "base text")
        self.parent = self.w(self.a, "create", "--silent", "--title", "an epic")
        self.w(self.a, "note", self.shared, "base note")
        self.w(self.a, "remember", "--key", "k", "a memory both clones carry")
        self.commit(self.a, "base")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.workspace, *self.clone, str(self.origin), str(self.b))
        self.ok(self.b, "sync")

    # -- helpers --
    def git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, encoding="utf-8",
                           env={**os.environ, **GIT_ENV}, check=False)
        if check:
            self.assertEqual(p.returncode, 0, f"git {args}: {p.stderr}")
        return p

    def ok(self, clone: Path, *argv: str) -> str:
        code, out, err = self.cli(*argv, cwd=clone)
        self.assertEqual(code, 0, f"{argv}: {err}")
        return out.strip()

    def w(self, clone: Path, *argv: str, actor: str = "alice") -> str:
        return self.ok(clone, *argv, "--actor", actor)

    def refresh(self, clone: Path) -> None:
        rows = self.ok(clone, "export", "--all").splitlines()
        d = clone / ".cairn"
        (d / "issues.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' not in r), encoding="utf-8")
        (d / "memories.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' in r), encoding="utf-8")
        self.ok(clone, "export", "--allocator", "-o", str(d / "allocator.json"))
        self.ok(clone, "export", "--events", "-o", str(d / "events.jsonl"))

    def commit(self, clone: Path, msg: str) -> None:
        self.refresh(clone)
        self.git(clone, "add", ".cairn")
        self.git(clone, "commit", "-q", "-m", msg)

    def both_wrote(self, write_a, write_b) -> None:
        write_a(self.a)
        self.commit(self.a, "a")
        self.git(self.a, "push", "-q", "origin", "main")
        write_b(self.b)
        self.commit(self.b, "b")
        self.git(self.b, "fetch", "-q")

    def pull(self, clone: Path, rebase: bool = False) -> None:
        p = self.git(clone, "pull", "-q", "--rebase" if rebase else "--no-rebase", "origin", "main",
                     check=False)
        self.assertNotEqual(p.returncode, 0, "the store files should have conflicted")

    def merge(self, clone: Path, *extra: str):
        return self.cli("merge", *extra, cwd=clone)

    def show(self, clone: Path, iid: str) -> dict:
        return json.loads(self.ok(clone, "show", iid, "--json"))[0]

    def under_way(self, clone: Path) -> str:
        gitdir = Path(self.git(clone, "rev-parse", "--absolute-git-dir").stdout.strip())
        if (gitdir / "rebase-merge").exists() or (gitdir / "rebase-apply").exists():
            return "rebase"
        return next((n for f, n in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"))
                     if (gitdir / f).exists()), "")

    def land(self, clone: Path) -> None:
        """Complete the git operation `cairn merge` staged files for, then bring the store up."""
        db = (clone / ".cairn" / "cairn.db").read_bytes()
        for _ in range(9):
            op = self.under_way(clone)
            if not op:
                break
            self.assertEqual(self.cli("merge", "--staged", cwd=clone)[0], 0)
            code, _, err = self.cli("sync", cwd=clone)
            self.assertEqual(code, 2, "the store must wait for the commit")
            self.assertIn("under way", err)
            p = self.git(clone, "-c", "core.editor=true", op, "--continue", check=False)
            if p.returncode != 0:                       # the next commit meets the merged files
                code, _, err = self.merge(clone)
                self.assertEqual(code, 0, err)
        self.assertEqual(self.under_way(clone), "")
        self.assertEqual((clone / ".cairn" / "cairn.db").read_bytes(), db)
        self.ok(clone, "sync")

    def join(self, *extra: str, clone: Path = None, rebase: bool = False) -> str:
        """pull, merge, land; what `cairn merge` printed."""
        clone = clone or self.b
        self.pull(clone, rebase=rebase)
        code, out, err = self.merge(clone, *extra)
        self.assertEqual(code, 0, err)
        self.land(clone)
        return out

    def finish_and_converge(self) -> None:
        """b's git operation is completed and pushed; a pulls and syncs; both export the same."""
        if self.under_way(self.b):
            self.land(self.b)
        self.assertEqual(self.ok(self.b, "sync", "--status").split(":")[0], "equal")
        self.git(self.b, "push", "-q", "origin", "main")
        self.git(self.a, "pull", "-q", "--no-rebase", "origin", "main")
        _, out, _ = self.cli("sync", "--status", cwd=self.a)
        self.assertEqual(out.split(":")[0], "behind", out)
        self.ok(self.a, "sync")
        for argv in (("export", "--all"), ("export", "--events"), ("export", "--allocator")):
            self.assertEqual(self.ok(self.a, *argv), self.ok(self.b, *argv))
        self.w(self.a, "create", "--silent", "--title", "a writes again")


class CleanMergeTest(MergeCase):
    def disjoint(self) -> List[str]:
        made: List[str] = []
        def on_a(c):
            made.append(self.w(c, "create", "--silent", "--title", "from a"))
            self.w(c, "update", self.shared, "--title", "shared work, renamed on a")
            self.w(c, "remember", "--key", "only-a", "written on clone a")
        def on_b(c):
            made.append(self.w(c, "create", "--silent", "--title", "from b", actor="bob"))
            self.w(c, "update", self.shared, "-p", "1", actor="bob")
            self.w(c, "update", self.shared, "--add-label", "urgent", actor="bob")
            self.w(c, "comment", self.shared, "a comment from b", actor="bob")
            self.w(c, "remember", "--key", "only-b", "written on clone b", actor="bob")
        self.both_wrote(on_a, on_b)
        return made

    def check_disjoint(self, made: List[str]) -> None:
        s = self.show(self.b, self.shared)
        self.assertEqual((s["title"], s["priority"], s["labels"]), ("shared work, renamed on a", 1, ["urgent"]))
        self.assertEqual([c["text"] for c in s["comments"]], ["a comment from b"])
        for iid in made:
            self.show(self.b, iid)
        mem = json.loads(self.ok(self.b, "memories", "--json"))
        self.assertTrue({"k", "only-a", "only-b"} <= set(mem))
        self.assertEqual(self.ok(self.b, "check").split()[1], "OK")

    def test_merge(self):
        made = self.disjoint()
        self.pull(self.b)
        self.assertIn("diverged", self.cli("sync", "--status", cwd=self.b)[1])
        code, out, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
        self.assertIn("Merged (merge", out)
        self.assertEqual(self.git(self.b, "ls-files", "-u").stdout, "")     # conflicts resolved
        for name in ("issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl"):
            self.assertNotIn(b"\r", (syncmod.exports_dir(self.b / ".cairn") / name).read_bytes(), name)
        self.assertIn("a git merge is under way", self.cli("create", "--title", "x", "--actor", "bob", cwd=self.b)[2])
        self.land(self.b)
        self.check_disjoint(made)
        self.finish_and_converge()

    def test_rebase(self):
        made = self.disjoint()
        self.pull(self.b, rebase=True)
        code, out, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
        self.assertIn("rebase", out)
        self.land(self.b)
        self.check_disjoint(made)
        self.finish_and_converge()

    def test_rebase_of_two_commits(self):
        def on_a(c):
            self.w(c, "create", "--silent", "--title", "from a")
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "b first", actor="bob")
            self.commit(c, "b1")
            self.w(c, "create", "--silent", "--title", "b second", actor="bob")
        self.both_wrote(on_a, on_b)
        self.join(rebase=True)
        self.finish_and_converge()
        titles = {r["title"] for r in json.loads(self.ok(self.a, "list", "--all", "--json"))}
        self.assertTrue({"from a", "b first", "b second"} <= titles)

    def test_notes_appended_on_both_sides_keep_both_tails(self):
        self.both_wrote(lambda c: self.w(c, "note", self.shared, "from a"),
                        lambda c: self.w(c, "note", self.shared, "from b", actor="bob"))
        self.join()
        notes = self.show(self.b, self.shared)["notes"]
        self.assertEqual(notes, "base note\nfrom b\nfrom a")    # HEAD (b) first, then the other
        self.finish_and_converge()

    def test_comments_and_labels_on_one_issue_from_both_sides(self):
        self.both_wrote(lambda c: (self.w(c, "comment", self.shared, "from a"),
                                   self.w(c, "update", self.shared, "--add-label", "zeta")),
                        lambda c: (self.w(c, "comment", self.shared, "from b", actor="bob"),
                                   self.w(c, "update", self.shared, "--add-label", "alpha", actor="bob")))
        self.join()
        s = self.show(self.b, self.shared)
        self.assertEqual(sorted(c["text"] for c in s["comments"]), ["from a", "from b"])
        self.assertEqual(s["labels"], ["alpha", "zeta"])
        self.finish_and_converge()

    def test_close_on_one_side_and_a_note_on_the_other(self):
        self.both_wrote(lambda c: self.w(c, "close", self.shared),
                        lambda c: self.w(c, "note", self.shared, "late note", actor="bob"))
        self.join()
        s = self.show(self.b, self.shared)
        self.assertEqual(s["status"], "closed")
        self.assertTrue(s["notes"].endswith("late note"))
        self.finish_and_converge()

    def stale(self, clone: Path) -> List[str]:
        return [f["key"] for f in json.loads(self.ok(clone, "check", "--stale", "--json"))["stale"]]

    def backdate(self, clone: Path, sql: str, *args: str) -> None:
        conn = sqlite3.connect(clone / ".cairn" / "cairn.db")
        conn.execute(sql, args)
        conn.commit()
        conn.close()

    def test_a_check_travels_and_counts_for_the_body_it_was_made_on(self):
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "from a"),
                        lambda c: self.w(c, "verify", "k", "--note", "read it", actor="bob"))
        self.join()
        self.finish_and_converge()
        for clone in (self.a, self.b):
            self.assertIn("memory_verified", self.ok(clone, "export", "--events"))

    def test_a_check_of_the_old_text_does_not_vouch_for_the_other_clones_rewrite(self):
        def on_a(c):
            self.w(c, "remember", "--key", "k", f"rewritten on a: {self.shared} is still pending")
        self.both_wrote(on_a, lambda c: self.w(c, "verify", "k", actor="bob"))
        self.join()
        self.finish_and_converge()
        # the rewrite long ago, the check of the old text and the close just now
        self.w(self.b, "close", self.shared, actor="bob")
        self.backdate(self.b, "UPDATE memories SET updated_at = '2020-01-01T00:00:00Z' WHERE key = 'k'")
        self.assertEqual(self.stale(self.b), ["k"])
        self.w(self.b, "verify", "k", actor="bob")               # the text as it is now
        self.assertEqual(self.stale(self.b), [])

    def test_a_check_against_a_forget_leaves_it_forgotten(self):
        self.both_wrote(lambda c: self.w(c, "forget", "k"),
                        lambda c: self.w(c, "verify", "k", actor="bob"))
        self.join()
        self.assertNotIn("k", json.loads(self.ok(self.b, "memories", "--json")))
        self.finish_and_converge()

    def test_dry_run_writes_nothing(self):
        self.disjoint()
        self.pull(self.b)
        before = (self.b / ".cairn" / "cairn.db").read_bytes()
        code, out, _ = self.merge(self.b, "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("Would merge", out)
        self.assertEqual((self.b / ".cairn" / "cairn.db").read_bytes(), before)
        self.assertNotEqual(self.git(self.b, "ls-files", "-u").stdout, "")


class CrlfMergeTest(CleanMergeTest):
    """All of the above again, in checkouts whose files git gave CRLF."""
    clone = ("clone", "-q", "-c", "core.autocrlf=true")

    def test_git_gave_every_tracked_file_crlf(self):
        for name in (*FILES, "config.json"):
            self.assertIn(b"\r\n", (self.b / ".cairn" / name).read_bytes(), name)


class RefusedMergeTest(MergeCase):
    def assert_refused(self, *expect: str, keep_hint: bool = False) -> None:
        db = self.b / ".cairn" / "cairn.db"
        before = db.read_bytes()
        unmerged = self.git(self.b, "ls-files", "-u").stdout
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2, err)
        for e in expect:
            self.assertIn(e, err)
        self.assertEqual("--keep mine" in err, keep_hint)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(self.git(self.b, "ls-files", "-u").stdout, unmerged)

    def test_two_claims_refuse_and_keep_settles_them(self):
        self.both_wrote(lambda c: self.w(c, "update", self.shared, "--claim"),
                        lambda c: self.w(c, "update", self.shared, "--claim", actor="bob"))
        self.pull(self.b)
        self.assert_refused(self.shared, "assignee", keep_hint=True)
        code, out, err = self.merge(self.b, "--keep", "other")
        self.assertEqual(code, 0, err)
        self.assertIn("kept", out)
        self.land(self.b)
        self.assertEqual(self.show(self.b, self.shared)["assignee"], "alice")
        self.finish_and_converge()

    def test_the_same_child_number_on_both_sides(self):
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "child a", "--parent", self.parent),
                        lambda c: self.w(c, "create", "--silent", "--title", "child b", "--parent", self.parent, actor="bob"))
        self.pull(self.b)
        self.assert_refused(f"{self.parent}.1", "same id")
        self.assertEqual(self.merge(self.b, "--keep", "mine")[0], 2)          # never settled by --keep

    def test_a_memory_rewritten_differently(self):
        self.both_wrote(lambda c: self.w(c, "remember", "--key", "k", "rewritten on a"),
                        lambda c: self.w(c, "remember", "--key", "k", "rewritten on b", actor="bob"))
        self.pull(self.b)
        self.assert_refused("k: rewritten differently on both sides")

    def test_delete_against_an_edit(self):
        self.both_wrote(lambda c: self.w(c, "delete", self.shared, "--force"),
                        lambda c: self.w(c, "update", self.shared, "-p", "0", actor="bob"))
        self.pull(self.b)
        self.assert_refused("deleted on one side, changed on the other")

    def test_unexported_writes_refuse(self):
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "a"),
                        lambda c: self.w(c, "create", "--silent", "--title", "b", actor="bob"))
        self.pull(self.b)
        db = self.b / ".cairn" / "cairn.db"
        # a write after the commit, never exported: the store is no side's committed history
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO events(id, kind, issue_id, memory_key, actor, created_at, data) "
                     "VALUES ('ev-x', 'comment_added', ?, NULL, 'bob', '2026-11-09T00:00:00Z', '{}')",
                     (self.shared,))
        conn.commit()
        conn.close()
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("in neither side's commits", err)

    def test_no_git_operation(self):
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("no git merge or rebase", err)


class Helpers(MergeCase):
    def seed(self, *writes) -> None:
        """More shared history before the clones part."""
        for argv in writes:
            self.w(self.a, *argv)
        self.commit(self.a, "more base")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.b, "pull", "-q", "origin", "main")
        self.ok(self.b, "sync")

    def one_each(self) -> None:
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "from a"),
                        lambda c: self.w(c, "create", "--silent", "--title", "from b", actor="bob"))

    def titles(self, clone: Path) -> set:
        return {r["title"] for r in json.loads(self.ok(clone, "list", "--all", "--json"))}


class ReviewedCasesTest(Helpers):
    """What grok and agy found in the first version (workspace-d3ct.1, 2026-12-26)."""

    def test_first_notes_on_both_sides_are_two_notes(self):
        self.both_wrote(lambda c: self.w(c, "note", self.parent, "from a"),
                        lambda c: self.w(c, "note", self.parent, "from b", actor="bob"))
        self.join()
        self.assertEqual(self.show(self.b, self.parent)["notes"], "from b\nfrom a")
        self.finish_and_converge()

    def test_notes_that_only_look_appended_are_a_replacement(self):
        self.both_wrote(lambda c: self.w(c, "note", self.shared, "from a"),
                        lambda c: self.w(c, "update", self.shared, "--notes", "base notebook", "--force", actor="bob"))
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("replaced them", err)

    def abort(self, op: str) -> None:
        self.one_each()
        before = (self.b / ".cairn" / "cairn.db").read_bytes()
        self.pull(self.b, rebase=op == "rebase")
        self.assertEqual(self.merge(self.b)[0], 0)
        self.assertEqual(self.cli("sync", cwd=self.b)[0], 2)
        self.git(self.b, op, "--abort")
        self.assertEqual((self.b / ".cairn" / "cairn.db").read_bytes(), before)
        self.assertEqual(self.ok(self.b, "sync", "--status").split(":")[0], "equal")
        self.w(self.b, "create", "--silent", "--title", "b goes on", actor="bob")
        self.assertNotIn("from a", self.titles(self.b))
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 1)
        self.commit(self.b, "b goes on")
        self.join(rebase=op == "rebase")                 # and the merge can still be done later
        self.assertTrue({"from a", "from b", "b goes on"} <= self.titles(self.b))
        self.finish_and_converge()

    def test_merge_abort_leaves_the_store_as_it_was(self):
        self.abort("merge")

    def test_rebase_abort_leaves_the_store_as_it_was(self):
        self.abort("rebase")

    def test_run_twice(self):
        self.one_each()
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
        staged = self.git(self.b, "ls-files", "-s").stdout
        self.assertEqual(self.merge(self.b)[0], 0)
        self.assertEqual(self.git(self.b, "ls-files", "-s").stdout, staged)
        self.finish_and_converge()

    def test_a_failure_at_every_file_is_repaired_by_running_again(self):
        self.one_each()
        self.pull(self.b)
        real = os.replace
        for fail_at in range(1, 5):
            calls = []
            def flaky(src, dst):
                if ".merge-" in str(src):
                    calls.append(dst)
                    if len(calls) == fail_at:
                        raise OSError("disk full")
                return real(src, dst)
            os.replace = flaky
            try:
                code = self.merge(self.b)[0]
            finally:
                os.replace = real
            self.assertNotEqual(code, 0)
            self.assertEqual([f for f in os.listdir(self.b / ".cairn") if ".merge-" in f], [])
            self.assertEqual(self.cli("sync", cwd=self.b)[0], 2)
        self.assertEqual(self.merge(self.b)[0], 0)
        self.finish_and_converge()

    def test_a_locked_index_is_a_failure(self):
        self.one_each()
        self.pull(self.b)
        lock = self.b / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")
        code, out, err = self.merge(self.b)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("git add", err)
        lock.unlink()
        self.assertEqual(self.merge(self.b)[0], 0)
        self.finish_and_converge()

    def second_round(self, rebase: bool) -> None:
        self.one_each()
        self.join()
        self.git(self.b, "push", "-q", "origin", "main")
        self.w(self.a, "create", "--silent", "--title", "a again")       # before pulling b's merge
        self.commit(self.a, "a2")
        self.w(self.b, "create", "--silent", "--title", "b again", actor="bob")
        self.commit(self.b, "b2")
        self.git(self.b, "push", "-q", "origin", "main")
        self.join(clone=self.a, rebase=rebase)
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.b, "pull", "-q", "--no-rebase", "origin", "main")
        self.ok(self.b, "sync")
        self.assertEqual(self.ok(self.a, "export", "--all"), self.ok(self.b, "export", "--all"))
        self.assertEqual(self.ok(self.a, "export", "--events"), self.ok(self.b, "export", "--events"))
        self.assertTrue({"from a", "from b", "a again", "b again"} <= self.titles(self.a))
        self.one_each()                                                  # and a third round
        self.join()
        self.finish_and_converge()

    def test_a_second_round_by_merge(self):
        self.second_round(False)

    def test_a_second_round_by_rebase(self):
        self.second_round(True)

    def test_three_clones(self):
        c = self.workspace / "c"
        self.git(self.workspace, "clone", "-q", str(self.origin), str(c))
        self.ok(c, "sync")
        self.one_each()
        self.join()
        self.git(self.b, "push", "-q", "origin", "main")
        self.w(c, "create", "--silent", "--title", "from c", actor="carol")
        self.commit(c, "c")
        self.join(clone=c)
        self.git(c, "push", "-q", "origin", "main")
        for clone in (self.a, self.b):
            self.git(clone, "pull", "-q", "--no-rebase", "origin", "main")
            self.ok(clone, "sync")
            self.assertEqual(self.ok(clone, "export", "--all"), self.ok(c, "export", "--all"))
        self.assertTrue({"from a", "from b", "from c"} <= self.titles(self.a))

    def test_the_last_label_and_the_last_link_removed(self):
        self.seed(("update", self.shared, "--add-label", "urgent"), ("dep", "add", self.shared, self.parent))
        self.both_wrote(lambda c: (self.w(c, "update", self.shared, "--remove-label", "urgent"),
                                   self.w(c, "dep", "remove", self.shared, self.parent)),
                        lambda c: self.w(c, "update", self.shared, "--title", "renamed", actor="bob"))
        self.join()
        s = self.show(self.b, self.shared)
        self.assertEqual((s["title"], s.get("labels"), s.get("dependencies")), ("renamed", None, None))
        self.finish_and_converge()

    def test_close_against_defer(self):
        kid = self.w(self.a, "create", "--silent", "--title", "kid", "--parent", self.parent)
        self.seed()
        def on_b(c):
            self.w(c, "defer", self.parent, "--until", "2090-01-01", actor="bob")
        self.both_wrote(lambda c: self.w(c, "close", self.parent, "--force"), on_b)
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("until 2090", err)
        self.assertEqual(self.merge(self.b, "--keep", "other")[0], 0)
        self.land(self.b)
        s = self.show(self.b, self.parent)
        self.assertEqual((s["status"], s.get("defer_until")), ("closed", None))
        self.assertIn(kid, self.ok(self.b, "ready"))
        self.finish_and_converge()

    def test_close_against_claim_keeps_one_sides_claim_fields(self):
        self.both_wrote(lambda c: self.w(c, "close", self.shared),
                        lambda c: self.w(c, "update", self.shared, "--claim", actor="bob"))
        self.join("--keep", "other")
        s = self.show(self.b, self.shared)
        self.assertEqual((s["status"], s.get("assignee"), s.get("started_at")), ("closed", None, None))
        self.finish_and_converge()

    def test_two_linked_issues_deleted_one_on_each_side(self):
        y = self.w(self.a, "create", "--silent", "--title", "y")
        self.seed(("dep", "add", y, self.shared))
        self.both_wrote(lambda c: self.w(c, "delete", self.shared, "--force"),
                        lambda c: self.w(c, "delete", y, "--force", actor="bob"))
        self.join()
        self.assertEqual(self.titles(self.b), {"an epic"})
        self.finish_and_converge()

    def test_a_link_to_an_issue_the_other_side_deleted(self):
        self.both_wrote(lambda c: self.w(c, "delete", self.shared, "--force"),
                        lambda c: self.w(c, "dep", "add", self.parent, self.shared, actor="bob"))
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn(self.shared, err)

    def test_a_dangling_link_one_side_has_already_is_no_reason_to_refuse(self):
        self.seed(("remember", "--key", "anchor", "what the other one leans on"),
                  ("remember", "--key", "leans", "see [[anchor]] for the rest of it"))
        self.both_wrote(lambda c: self.w(c, "forget", "anchor"),
                        lambda c: self.w(c, "create", "--silent", "--title", "from b", actor="bob"))
        self.assertNotEqual(self.cli("check", cwd=self.a)[0], 0)
        self.assertIn("one side's store has this already", self.join())
        self.finish_and_converge()

    def test_a_link_to_a_memory_the_other_side_forgot(self):
        self.seed(("remember", "--key", "anchor", "what the other one leans on"))
        self.both_wrote(lambda c: self.w(c, "forget", "anchor"),
                        lambda c: self.w(c, "remember", "--key", "leans", "see [[anchor]] for more", actor="bob"))
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("dangling link", err)

    def test_one_link_added_on_both_sides(self):
        self.both_wrote(lambda c: self.w(c, "dep", "add", self.shared, self.parent),
                        lambda c: self.w(c, "dep", "add", self.shared, self.parent, actor="bob"))
        self.join()
        self.assertEqual(len(self.show(self.b, self.shared)["dependencies"]), 1)
        self.finish_and_converge()

    def test_links_that_close_a_loop_across_the_clones(self):
        self.both_wrote(lambda c: self.w(c, "dep", "add", self.shared, self.parent),
                        lambda c: self.w(c, "dep", "add", self.parent, self.shared, actor="bob"))
        self.pull(self.b)
        before = self.git(self.b, "ls-files", "-u").stdout
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("cycle", err)
        self.assertEqual(self.git(self.b, "ls-files", "-u").stdout, before)

    def stones(self, clone: Path) -> list:
        conn = sqlite3.connect(clone / ".cairn" / "cairn.db")
        try:
            return [r[0] for r in conn.execute("SELECT key FROM memory_tombstones")]
        finally:
            conn.close()

    def test_forget_against_an_unchanged_rewrite_keeps_the_tombstone(self):
        def on_b(c):
            self.w(c, "forget", "k", actor="bob")
            self.w(c, "remember", "--key", "k2", "supersedes::[[k]] the newer one", actor="bob")
        self.both_wrote(lambda c: self.w(c, "remember", "--key", "k", "a memory both clones carry"), on_b)
        self.join()
        self.assertEqual(self.stones(self.b), ["k"])
        self.finish_and_converge()
        self.assertEqual(self.stones(self.a), ["k"])

    def test_a_memory_made_and_forgotten_on_the_other_side_leaves_the_times_alone(self):
        def on_a(c):
            self.w(c, "remember", "--key", "new", "a draft on clone a")
            self.w(c, "forget", "new")
        self.both_wrote(on_a, lambda c: self.w(c, "remember", "--key", "new", "kept on clone b", actor="bob"))
        def times(c):
            conn = sqlite3.connect(c / ".cairn" / "cairn.db")
            try:
                return conn.execute("SELECT value, created_at, updated_at FROM memories WHERE key = 'new'").fetchall()
            finally:
                conn.close()
        before = times(self.b)
        self.join()
        self.assertEqual(times(self.b), before)
        self.assertEqual(self.stones(self.b), [])
        self.finish_and_converge()

    def test_opposite_keeps_are_never_settled_in_silence(self):
        for rebase in (False, True):
            with self.subTest(rebase=rebase):
                iid = self.w(self.a, "create", "--silent", "--title", f"v0 {rebase}")
                self.seed()
                self.both_wrote(lambda c: self.w(c, "update", iid, "--title", "vA"),
                                lambda c: self.w(c, "update", iid, "--title", "vB", actor="bob"))
                self.git(self.a, "fetch", "-q", str(self.b), "+main:refs/remotes/b/main")
                self.git(self.a, "merge", "-q", "b/main", check=False)
                self.assertEqual(self.merge(self.a, "--keep", "mine")[0], 0)
                self.land(self.a)
                self.join("--keep", "mine")
                self.git(self.a, "fetch", "-q", str(self.b), "+main:refs/remotes/b/main")
                self.git(self.a, *(["rebase", "b/main"] if rebase else ["merge", "-q", "b/main"]), check=False)
                if rebase:       # git drops a's merge commit and is done; the store says so
                    self.assertEqual(self.under_way(self.a), "")
                    code, _, err = self.cli("sync", cwd=self.a)
                    self.assertEqual(code, 2)
                    self.assertIn("the histories part", err)
                else:
                    code, _, err = self.merge(self.a)
                    self.assertEqual(code, 2)
                    self.assertIn("more than one merge base", err)
                    self.git(self.a, "merge", "--abort")
                self.git(self.a, "reset", "-q", "--hard", "b/main")
                self.git(self.a, "push", "-q", "-f", "origin", "main")
                (self.a / ".cairn" / "cairn.db").unlink()
                self.ok(self.a, "sync")

    def test_a_rebase_that_leaves_a_commit_out(self):
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "dropped", actor="bob")
            self.commit(c, "b1")
            self.w(c, "create", "--silent", "--title", "kept", actor="bob")
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "from a"), on_b)
        self.git(self.b, "-c", "sequence.editor=sed -i.bak 1s/^pick/drop/", "rebase", "-i", "origin/main", check=False)
        self.assertEqual(self.under_way(self.b), "rebase")
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("leaves out commit", err)

    def test_a_worktree_that_shares_the_store(self):
        wt = self.workspace / "wt"
        self.git(self.b, "worktree", "add", "-q", "-b", "side", str(wt))
        (wt / ".cairn" / "redirect").write_text(str(self.b / ".cairn"), encoding="utf-8")
        code, _, err = self.merge(wt)
        self.assertEqual(code, 2)
        self.assertIn("shares the store", err)

    def test_a_store_in_a_subdirectory(self):
        for c in (self.a, self.b):
            (c / "sub").mkdir()
        self.ok(self.a / "sub", "init", "--prefix", "s")
        def commit(c, msg):
            self.refresh(c / "sub")
            self.git(c, "add", "sub")
            self.git(c, "commit", "-q", "-m", msg)
        self.w(self.a / "sub", "create", "--silent", "--title", "sub base")
        commit(self.a, "sub")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.b, "pull", "-q", "origin", "main")
        self.ok(self.b / "sub", "sync")
        for c, who in ((self.a, "a"), (self.b, "b")):
            self.w(c / "sub", "create", "--silent", "--title", f"sub {who}")
            commit(c, who)
        self.git(self.a, "push", "-q", "origin", "main")
        self.pull(self.b)
        code, _, err = self.merge(self.b / "sub")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.cli("sync", cwd=self.b / "sub")[0], 2)
        self.git(self.b, "commit", "-q", "--no-edit")
        self.ok(self.b / "sub", "sync")
        self.assertEqual(self.titles(self.b / "sub"), {"sub base", "sub a", "sub b"})

    def test_staged_asks_about_the_index_as_it_is(self):
        self.one_each()
        self.pull(self.b)
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 1)
        self.assertEqual(self.merge(self.b)[0], 0)
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 0)
        with open(self.b / ".cairn" / "memories.jsonl", "a", encoding="utf-8") as f:
            f.write("{}\n")
        self.git(self.b, "add", ".cairn/memories.jsonl")
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 1)

    def test_a_code_conflict_in_the_same_pull(self):
        def code(text):
            def write(c):
                (c / "code.txt").write_text(text, encoding="utf-8")
                self.git(c, "add", "code.txt")
                self.w(c, "create", "--silent", "--title", f"with {text}")
            return write
        self.both_wrote(code("a"), code("b"))
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
        self.assertIn("code.txt", self.git(self.b, "ls-files", "-u").stdout)
        self.assertEqual(self.cli("sync", cwd=self.b)[0], 2)
        (self.b / "code.txt").write_text("both", encoding="utf-8")
        self.git(self.b, "add", "code.txt")
        self.finish_and_converge()


class NarrowedCasesTest(Helpers):
    """What the second review found (2026-12-26): refused by name, rather than joined."""

    def refused(self, clone: Path, *extra: str) -> str:
        db = (clone / ".cairn" / "cairn.db").read_bytes()
        unmerged = self.git(clone, "ls-files", "-u").stdout
        code, _, err = self.merge(clone, *extra)
        self.assertEqual(code, 2, err)
        self.assertEqual((clone / ".cairn" / "cairn.db").read_bytes(), db)
        self.assertEqual(self.git(clone, "ls-files", "-u").stdout, unmerged)
        return err

    def take(self, clone: Path, source: Path, op: str) -> None:
        self.git(clone, "fetch", "-q", str(source), "+main:refs/remotes/x/main")
        self.git(clone, op, *(["-q"] if op == "merge" else []), "x/main", check=False)

    def test_a_cherry_pick_is_refused_and_can_go_on_without_the_store_files(self):
        self.git(self.b, "checkout", "-q", "-b", "feat")
        self.w(self.b, "create", "--silent", "--title", "f1", actor="bob")
        (self.b / "code.txt").write_text("f1", encoding="utf-8")
        self.git(self.b, "add", "code.txt")
        self.commit(self.b, "f1")
        self.w(self.a, "create", "--silent", "--title", "from a")
        self.commit(self.a, "a")
        self.git(self.a, "fetch", "-q", str(self.b), "feat:feat")
        self.git(self.a, "cherry-pick", "feat", check=False)
        err = self.refused(self.a)
        self.assertIn("a cherry-pick is not joined", err)
        way = err[err.index("git checkout HEAD"):err.index(", then")].split()[1:]     # as the message says
        self.git(self.a, *way)
        self.git(self.a, "-c", "core.editor=true", "cherry-pick", "--continue")
        self.assertEqual((self.a / "code.txt").read_text(encoding="utf-8"), "f1")
        self.assertEqual(self.ok(self.a, "sync", "--status").split(":")[0], "equal")
        self.git(self.a, "merge", "-q", "feat", check=False)              # the branch itself, later
        self.assertEqual(self.merge(self.a)[0], 0)
        self.land(self.a)
        self.assertTrue({"from a", "f1"} <= self.titles(self.a))

    def test_writes_that_came_by_a_cherry_pick_and_again_by_a_merge(self):
        self.git(self.a, "checkout", "-q", "-b", "feat")
        iid = self.w(self.a, "create", "--silent", "--title", "X")
        self.w(self.a, "note", iid, "note 1")
        self.commit(self.a, "f1")
        self.git(self.b, "commit", "-q", "--allow-empty", "-m", "b")
        self.git(self.b, "fetch", "-q", str(self.a), "feat:feat")
        self.git(self.b, "cherry-pick", "feat")                           # git needs no help here
        self.ok(self.b, "sync")
        self.w(self.b, "note", iid, "note 2", actor="bob")
        self.commit(self.b, "b2")
        self.w(self.a, "create", "--silent", "--title", "f2")
        self.commit(self.a, "f2")
        self.git(self.b, "fetch", "-q", str(self.a), "feat:feat")
        for op in ("merge", "rebase"):
            self.git(self.b, op, "feat", check=False)
            self.assertIn("are on both sides but not in their merge base", self.refused(self.b), op)
            self.git(self.b, op, "--abort")
        self.assertEqual(self.ok(self.b, "sync", "--status").split(":")[0], "equal")

    def opposed(self, op: str) -> None:
        self.both_wrote(lambda c: self.w(c, "update", self.shared, "--title", "vA"),
                        lambda c: self.w(c, "update", self.shared, "--title", "vB", actor="bob"))
        self.take(self.a, self.b, op)
        self.assertEqual(self.merge(self.a, "--keep", "mine")[0], 0)
        self.land(self.a)
        self.join("--keep", "mine", rebase=op == "rebase")
        self.assertEqual([self.show(c, self.shared)["title"] for c in (self.a, self.b)], ["vA", "vB"])

    def test_opposite_keeps_by_merge_then_one_more_write(self):
        self.opposed("merge")
        self.w(self.b, "create", "--silent", "--title", "next", actor="bob")
        self.commit(self.b, "b2")
        self.take(self.a, self.b, "rebase")                               # git drops a's merge commit
        self.assertEqual(self.under_way(self.a), "")
        code, _, err = self.cli("sync", cwd=self.a)
        self.assertEqual(code, 2)
        self.assertIn("the histories part", err)
        self.assertEqual(self.show(self.a, self.shared)["title"], "vA")

    def test_opposite_keeps_by_rebase(self):
        self.opposed("rebase")
        for op in ("rebase", "merge"):
            self.take(self.a, self.b, op)
            self.assertIn("are on both sides but not in their merge base", self.refused(self.a), op)
            self.git(self.a, op, "--abort")

    def test_what_keep_decided_is_in_the_history(self):
        self.both_wrote(lambda c: self.w(c, "update", self.shared, "--title", "vA"),
                        lambda c: self.w(c, "update", self.shared, "--title", "vB", actor="bob"))
        self.join("--keep", "other", "--actor", "carol")
        event = json.loads(self.ok(self.b, "history", self.shared, "--json"))[-1]
        self.assertEqual((event["kind"], event["actor"], event["data"]),
                         ("merge_kept", "carol", {"fields": ["title"], "side": "other", "values": {"title": "vA"}}))
        self.finish_and_converge()

    def test_an_assignment_against_a_claim(self):
        self.seed(("update", self.shared, "--assignee", "alice"))
        self.both_wrote(lambda c: self.w(c, "update", self.shared, "--assignee", "bob", "--force"),
                        lambda c: self.w(c, "update", self.shared, "--claim"))
        self.pull(self.b)
        self.assertIn("assignee bob", self.refused(self.b))
        self.assertEqual(self.merge(self.b, "--keep", "other")[0], 0)
        self.land(self.b)
        s = self.show(self.b, self.shared)
        self.assertEqual((s["status"], s["assignee"], s.get("started_at")), ("open", "bob", None))
        self.finish_and_converge()

    def test_a_claim_against_a_new_title_joins(self):
        self.both_wrote(lambda c: self.w(c, "update", self.shared, "--title", "renamed"),
                        lambda c: self.w(c, "update", self.shared, "--claim", actor="bob"))
        self.join()
        s = self.show(self.b, self.shared)
        self.assertEqual((s["title"], s["status"], s["assignee"]), ("renamed", "in_progress", "bob"))
        self.finish_and_converge()

    def test_one_body_written_on_both_sides_has_the_later_time(self):
        def at(when):
            def write(c):
                self.w(c, "remember", "--key", "same", "one body on both sides")
                conn = sqlite3.connect(c / ".cairn" / "cairn.db")
                conn.execute("DROP TRIGGER IF EXISTS events_no_update")
                conn.execute("UPDATE events SET created_at = ? WHERE memory_key = 'same'", (when,))
                conn.execute("UPDATE memories SET updated_at = ?, created_at = ? WHERE key = 'same'", (when, when))
                conn.commit()
                conn.close()
            return write
        self.both_wrote(at("2026-12-01T00:00:00Z"), at("2026-12-02T00:00:00Z"))    # b, the later, is HEAD
        self.join()
        conn = sqlite3.connect(self.b / ".cairn" / "cairn.db")
        got = conn.execute("SELECT updated_at FROM memories WHERE key = 'same'").fetchone()[0]
        conn.close()
        self.assertEqual(got, "2026-12-02T00:00:00Z")
        self.finish_and_converge()

    def test_different_links_added_on_both_sides_keep_the_stores_order(self):
        more = [self.w(self.a, "create", "--silent", "--title", f"t{n}") for n in range(6)]
        self.seed()
        self.both_wrote(lambda c: [self.w(c, "dep", "add", self.shared, t) for t in more[:3]],
                        lambda c: [self.w(c, "dep", "add", self.shared, t, actor="bob") for t in more[3:]])
        self.assertNotIn("dependency order", self.join())
        self.assertEqual(len(self.show(self.b, self.shared)["dependencies"]), 6)
        self.finish_and_converge()

    def test_every_conflict_is_named_at_once(self):
        other = self.w(self.a, "create", "--silent", "--title", "other")
        self.seed()
        self.both_wrote(lambda c: (self.w(c, "update", self.shared, "--title", "vA"),
                                   self.w(c, "delete", other, "--force")),
                        lambda c: (self.w(c, "update", self.shared, "--title", "vB", actor="bob"),
                                   self.w(c, "dep", "add", self.shared, other, actor="bob")))
        self.pull(self.b)
        err = self.refused(self.b)
        self.assertIn("title:", err)
        self.assertIn(f"link to {other}", err)

    def test_a_skipped_commit_with_store_writes(self):
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "skipped", actor="bob")
            self.commit(c, "b1")
            self.w(c, "create", "--silent", "--title", "kept", actor="bob")
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "from a"), on_b)
        self.pull(self.b, rebase=True)
        self.git(self.b, "rebase", "--skip", check=False)
        self.assertEqual(self.under_way(self.b), "rebase")
        self.assertIn("leaves out commit", self.refused(self.b))

    def test_a_commented_out_pick_without_a_space(self):
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "dropped", actor="bob")
            self.commit(c, "b1")
            self.w(c, "create", "--silent", "--title", "kept", actor="bob")
        self.both_wrote(lambda c: self.w(c, "create", "--silent", "--title", "from a"), on_b)
        self.git(self.b, "-c", "sequence.editor=sed -i.bak 1s/^pick/#pick/", "rebase", "-i", "origin/main", check=False)
        self.assertIn("leaves out commit", self.refused(self.b))

    def test_a_merge_after_a_rebase_is_not_taken_for_one(self):
        self.one_each()
        self.join(rebase=True)
        self.finish_and_converge()
        self.one_each()
        self.git(self.b, "update-ref", "REBASE_HEAD", "HEAD")              # as git leaves it
        self.assertIn("no git merge or rebase", self.refused(self.b))
        self.assertIn("Merged (merge", self.join())
        self.finish_and_converge()

    def test_a_clone_that_does_not_track_the_memories(self):
        self.git(self.a, "rm", "-q", "--cached", ".cairn/memories.jsonl")
        self.git(self.a, "commit", "-q", "-m", "untrack")
        self.git(self.a, "push", "-q", "origin", "main")
        self.w(self.b, "create", "--silent", "--title", "from b", actor="bob")
        self.commit(self.b, "b")
        self.w(self.a, "create", "--silent", "--title", "from a")
        self.refresh(self.a)
        self.git(self.a, "commit", "-q", "-a", "-m", "a")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.b, "pull", "-q", "--no-rebase", "origin", "main", check=False)
        self.assertIn("does not track memories.jsonl", self.refused(self.b))

    def test_both_clones_merged_and_git_took_one_of_the_merges(self):
        self.one_each()
        self.take(self.a, self.b, "merge")
        self.assertEqual(self.merge(self.a)[0], 0)
        self.land(self.a)
        self.join()
        self.take(self.a, self.b, "rebase")
        self.ok(self.a, "sync")
        self.assertEqual(self.ok(self.a, "export", "--all"), self.ok(self.b, "export", "--all"))
        self.assertTrue({"from a", "from b"} <= self.titles(self.a))

    def test_a_branch_from_before_the_merge_says_what_to_do(self):
        self.one_each()
        self.git(self.a, "branch", "old")
        self.join()
        self.finish_and_converge()
        self.commit(self.a, "again")
        self.git(self.a, "checkout", "-q", "old")
        for argv in (("sync",), ("create", "--title", "x", "--actor", "al")):
            code, _, err = self.cli(*argv, cwd=self.a)
            self.assertEqual(code, 2)
            self.assertIn("git merge the branch that has it", err)
        self.git(self.a, "merge", "-q", "main")
        self.assertEqual(self.ok(self.a, "sync", "--status").split(":")[0], "equal")

    def test_the_apply_backend(self):
        self.one_each()
        self.git(self.b, "rebase", "--apply", "origin/main", check=False)
        self.assertEqual(self.under_way(self.b), "rebase")
        self.assertIn("rebase without --apply", self.refused(self.b))

    def test_staged_in_a_worktree_says_nothing_about_the_other_checkouts_index(self):
        wt = self.workspace / "wt"
        self.git(self.b, "worktree", "add", "-q", "-b", "side", str(wt))
        (wt / ".cairn" / "redirect").write_text(str(self.b / ".cairn"), encoding="utf-8")
        self.one_each()
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 0)
        self.assertEqual(self.cli("merge", "--staged", cwd=wt)[0], 1)


class GitHooksTest(Helpers):
    """Ordinary pulls through the hooks beads-agent-pipeline installs, cut down to what they ask
    cairn: a pre-commit that blocks files the store does not account for, and `cairn sync` after a
    checkout, a merge and a rebase."""

    def setUp(self) -> None:
        super().setUp()
        hooks = self.workspace / "hooks"
        hooks.mkdir()
        launcher = Path(__file__).resolve().parent.parent / "bin" / "cairn"
        run = f'cairn() {{ "{Path(sys.executable).as_posix()}" "{launcher.as_posix()}" "$@"; }}\n'
        for name, body in (("pre-commit", 'cairn merge --staged 2>/dev/null && exit 0\n'
                                          'case $(cairn sync --status) in equal*) exit 0;; esac\nexit 1\n'),
                           ("post-checkout", "cairn sync >&2 || :\n"), ("post-merge", "cairn sync >&2 || :\n"),
                           ("post-rewrite", 'if [ "$1" = rebase ]; then cairn sync >&2 || :; fi\n')):
            (hooks / name).write_text("#!/bin/sh\n" + run + body, encoding="utf-8")
            (hooks / name).chmod(0o755)
        for c in (self.a, self.b):
            self.git(c, "config", "core.hooksPath", str(hooks))

    def code(self, clone: Path, text: str) -> None:
        (clone / "code.txt").write_text(text, encoding="utf-8")
        self.git(clone, "add", "code.txt")

    def a_writes_b_only_codes(self, conflict: bool = True) -> None:
        self.round = getattr(self, "round", 0) + 1
        def on_a(c):
            self.w(c, "create", "--silent", "--title", "from a")
            if conflict:
                self.code(c, f"a{self.round}")
        self.both_wrote(on_a, lambda c: self.code(c, f"b{self.round}"))

    def state(self, clone: Path) -> str:
        return self.cli("sync", "--status", cwd=clone)[1].split(":")[0]

    def test_a_code_conflict_in_a_pull_that_brings_store_writes(self):
        for op in ("merge", "rebase", "cherry-pick"):
            with self.subTest(op=op):
                self.a_writes_b_only_codes()
                self.git(self.b, op, "origin/main", check=False)
                self.assertEqual((self.under_way(self.b), self.state(self.b)), (op, "behind"))
                self.assertEqual(self.cli("sync", cwd=self.b)[0], 2)
                self.code(self.b, f"both {op}")
                p = self.git(self.b, "-c", "core.editor=true", op, "--continue", check=False)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.ok(self.b, "sync")
                self.assertIn("from a", self.titles(self.b))
                self.git(self.b, "push", "-q", "-f", "origin", "main")
                self.git(self.a, "fetch", "-q")
                self.git(self.a, "reset", "-q", "--hard", "origin/main")
                self.ok(self.a, "sync")

    def test_aborting_that_pull_leaves_the_store_as_it_was(self):
        self.a_writes_b_only_codes()
        db = (self.b / ".cairn" / "cairn.db").read_bytes()
        for op in ("merge", "rebase", "cherry-pick"):
            with self.subTest(op=op):
                self.git(self.b, op, "origin/main", check=False)
                self.assertEqual(self.under_way(self.b), op)
                self.git(self.b, op, "--abort")
                self.assertEqual((self.b / ".cairn" / "cairn.db").read_bytes(), db)
                self.assertEqual(self.state(self.b), "equal")

    def test_aborting_a_pick_of_several_commits(self):
        self.a_writes_b_only_codes(conflict=False)
        self.code(self.a, "a")
        self.commit(self.a, "a2")
        self.git(self.b, "fetch", "-q", str(self.a), "main:x")
        self.git(self.b, "cherry-pick", "main..x", check=False)            # the first lands, the second stops
        self.assertEqual((self.under_way(self.b), self.state(self.b)), ("cherry-pick", "behind"))
        self.assertEqual(self.cli("sync", cwd=self.b)[0], 2)
        self.git(self.b, "cherry-pick", "--abort")
        self.assertEqual(self.state(self.b), "equal")

    def test_a_pull_without_conflicts_syncs_by_itself(self):
        for rebase in ("--rebase", "--no-rebase"):
            with self.subTest(rebase=rebase):
                self.a_writes_b_only_codes(conflict=False)
                self.git(self.b, "pull", "-q", rebase, "origin", "main")
                self.assertEqual(self.state(self.b), "equal")
                self.git(self.b, "push", "-q", "origin", "main")
                self.git(self.a, "pull", "-q", "origin", "main")

    def test_both_wrote_and_later_commits_of_the_rebase_carry_code(self):
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "from b", actor="bob")
            self.commit(c, "b1")
            self.code(c, "b2")
            self.git(c, "commit", "-q", "-m", "b2")
            self.w(c, "create", "--silent", "--title", "b third", actor="bob")
        self.both_wrote(lambda c: (self.w(c, "create", "--silent", "--title", "from a"), self.code(c, "a")), on_b)
        self.pull(self.b, rebase=True)
        self.assertEqual(self.merge(self.b)[0], 0)
        for _ in range(4):
            if not self.under_way(self.b):
                break
            if self.git(self.b, "-c", "core.editor=true", "rebase", "--continue", check=False).returncode:
                if "code.txt" in self.git(self.b, "ls-files", "-u").stdout:
                    self.code(self.b, "both")
                    self.git(self.b, "commit", "-q", "-m", "by hand")      # the hook runs here
                else:
                    self.assertEqual(self.merge(self.b)[0], 0)
        self.assertEqual((self.under_way(self.b), self.state(self.b)), ("", "equal"))   # post-rewrite synced
        self.assertTrue({"from a", "from b", "b third"} <= self.titles(self.b))
        self.assertEqual((self.b / "code.txt").read_text(encoding="utf-8"), "both")

    def test_a_merge_that_would_drop_the_other_sides_writes_is_not_accounted_for(self):
        self.a_writes_b_only_codes()
        self.git(self.b, "merge", "origin/main", check=False)
        self.code(self.b, "both")
        self.git(self.b, "checkout", "HEAD", "--", ".cairn")
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 1)

    def test_unexported_writes_are_not_accounted_for(self):
        self.a_writes_b_only_codes()
        self.w(self.b, "create", "--silent", "--title", "not exported", actor="bob")
        self.git(self.b, "merge", "origin/main", check=False)
        self.assertEqual(self.cli("merge", "--staged", cwd=self.b)[0], 1)


class SyncGuardTest(MergeCase):
    def test_a_write_between_the_comparison_and_the_swap_stops_the_swap(self):
        self.w(self.a, "create", "--silent", "--title", "from a")
        self.commit(self.a, "a")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.b, "pull", "-q", "origin", "main")
        db, real = self.b / ".cairn" / "cairn.db", syncmod._swap_in
        def late(*args):
            conn = sqlite3.connect(db)
            conn.execute("INSERT INTO events(id, kind, issue_id, memory_key, actor, created_at, data) "
                         "VALUES ('ev-late', 'comment_added', ?, NULL, 'bob', '2026-12-26T00:00:00Z', '{}')",
                         (self.shared,))
            conn.commit()
            conn.close()
            return real(*args)
        syncmod._swap_in = late
        try:
            code, _, err = self.cli("sync", cwd=self.b)
        finally:
            syncmod._swap_in = real
        self.assertEqual(code, 2)
        self.assertIn("a write landed", err)
        self.assertIn("ev-late", self.ok(self.b, "export", "--events"))


class MergedInTest(StoreCase):
    def test_a_clone_after_a_merge_is_behind_whatever_the_order(self):
        store = ["b1", "b2", "m1", "m2"]
        for tracked in (["b1", "b2", "t1", "m1", "m2"], ["b1", "b2", "t1", "m1", "m2", "later"],
                        ["b1", "b2", "m2", "t1", "m1"], ["b1", "b2", "m2", "m1"]):
            self.assertEqual(syncmod.relation(store, tracked), syncmod.BEHIND, tracked)

    def test_an_edited_or_dropped_line_stays_diverged(self):
        store = ["b1", "m1", "m2"]
        for tracked in (["b1", "t1", "m1", "M2"], ["b1", "t1", "m2"], ["b1", "t1", "t2", "t3"],
                        ["b1", "m2"]):
            self.assertEqual(syncmod.relation(store, tracked), syncmod.DIVERGED, tracked)
