"""`cairn merge` (workspace-d3ct.1): two real clones of one git repo, both write, a real `git pull`
meets them, and the merge joins their stores or refuses naming what both changed."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import List

from cairn import sync as syncmod

from .helpers import StoreCase

FILES = ("issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl")
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class MergeCase(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("BEADS_ACTOR", None)
        self.origin = self.workspace / "origin.git"
        self.a, self.b = self.workspace / "a", self.workspace / "b"
        self.git(self.workspace, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(self.workspace, "clone", "-q", str(self.origin), str(self.a))
        self.ok(self.a, "init", "--prefix", "t")
        self.shared = self.w(self.a, "create", "--silent", "--title", "shared work", "-d", "base text")
        self.parent = self.w(self.a, "create", "--silent", "--title", "an epic")
        self.w(self.a, "note", self.shared, "base note")
        self.w(self.a, "remember", "--key", "k", "a memory both clones carry")
        self.commit(self.a, "base")
        self.git(self.a, "push", "-q", "origin", "main")
        self.git(self.workspace, "clone", "-q", str(self.origin), str(self.b))
        self.ok(self.b, "sync")

    # -- helpers --
    def git(self, cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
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
        (d / "issues.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' not in r))
        (d / "memories.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' in r))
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

    def finish_and_converge(self, rebase: bool = False) -> None:
        """b completes the git operation and pushes; a pulls and syncs; both export the same."""
        if rebase:
            # A later step can apply cleanly by git's own three-way merge (the same lines appended
            # on both sides), and then the rebase is already over.
            gitdir = Path(self.git(self.b, "rev-parse", "--absolute-git-dir").stdout.strip())
            if (gitdir / "rebase-merge").exists() or (gitdir / "rebase-apply").exists():
                p = self.git(self.b, "-c", "core.editor=true", "rebase", "--continue", check=False)
                self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        else:
            self.git(self.b, "commit", "-q", "--no-edit")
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
        self.check_disjoint(made)
        self.finish_and_converge()

    def test_rebase(self):
        made = self.disjoint()
        self.pull(self.b, rebase=True)
        code, out, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
        self.assertIn("rebase", out)
        self.check_disjoint(made)
        self.finish_and_converge(rebase=True)

    def test_rebase_of_two_commits(self):
        def on_a(c):
            self.w(c, "create", "--silent", "--title", "from a")
        def on_b(c):
            self.w(c, "create", "--silent", "--title", "b first", actor="bob")
            self.commit(c, "b1")
            self.w(c, "create", "--silent", "--title", "b second", actor="bob")
        self.both_wrote(on_a, on_b)
        self.pull(self.b, rebase=True)
        self.assertEqual(self.merge(self.b)[0], 0)
        p = self.git(self.b, "-c", "core.editor=true", "rebase", "--continue", check=False)
        if p.returncode != 0:                       # the second commit meets the merged files
            code, _, err = self.merge(self.b)
            self.assertEqual(code, 0, err)
        self.finish_and_converge(rebase=True)
        titles = {r["title"] for r in json.loads(self.ok(self.a, "list", "--all", "--json"))}
        self.assertTrue({"from a", "b first", "b second"} <= titles)

    def test_notes_appended_on_both_sides_keep_both_tails(self):
        self.both_wrote(lambda c: self.w(c, "note", self.shared, "from a"),
                        lambda c: self.w(c, "note", self.shared, "from b", actor="bob"))
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
        notes = self.show(self.b, self.shared)["notes"]
        self.assertEqual(notes, "base note\nfrom b\nfrom a")    # HEAD (b) first, then the other
        self.finish_and_converge()

    def test_comments_and_labels_on_one_issue_from_both_sides(self):
        self.both_wrote(lambda c: (self.w(c, "comment", self.shared, "from a"),
                                   self.w(c, "update", self.shared, "--add-label", "zeta")),
                        lambda c: (self.w(c, "comment", self.shared, "from b", actor="bob"),
                                   self.w(c, "update", self.shared, "--add-label", "alpha", actor="bob")))
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
        s = self.show(self.b, self.shared)
        self.assertEqual(sorted(c["text"] for c in s["comments"]), ["from a", "from b"])
        self.assertEqual(s["labels"], ["alpha", "zeta"])
        self.finish_and_converge()

    def test_close_on_one_side_and_a_note_on_the_other(self):
        self.both_wrote(lambda c: self.w(c, "close", self.shared),
                        lambda c: self.w(c, "note", self.shared, "late note", actor="bob"))
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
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
        self.pull(self.b)
        self.assertEqual(self.merge(self.b)[0], 0)
        self.finish_and_converge()
        for clone in (self.a, self.b):
            self.assertIn("memory_verified", self.ok(clone, "export", "--events"))

    def test_a_check_of_the_old_text_does_not_vouch_for_the_other_clones_rewrite(self):
        def on_a(c):
            self.w(c, "remember", "--key", "k", f"rewritten on a: {self.shared} is still pending")
        self.both_wrote(on_a, lambda c: self.w(c, "verify", "k", actor="bob"))
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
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
        self.pull(self.b)
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 0, err)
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
        self.assertIn("neither side's committed history", err)

    def test_no_git_operation(self):
        code, _, err = self.merge(self.b)
        self.assertEqual(code, 2)
        self.assertIn("no git merge, rebase or cherry-pick", err)


class MergedInTest(StoreCase):
    def test_the_other_clone_after_a_merge_is_behind(self):
        base, mine, theirs = ["b1", "b2"], ["m1", "m2"], ["t1"]
        store = base + mine
        self.assertEqual(syncmod.relation(store, base + theirs + mine), syncmod.BEHIND)
        self.assertEqual(syncmod.relation(store, base + theirs + mine + ["later"]), syncmod.BEHIND)

    def test_an_edited_or_split_or_dropped_line_stays_diverged(self):
        store = ["b1", "m1", "m2"]
        for tracked in (["b1", "t1", "m1", "M2"], ["b1", "m2", "t1", "m1"], ["b1", "t1", "m2"],
                        ["b1", "m1", "t1", "m1", "m2"]):
            self.assertEqual(syncmod.relation(store, tracked), syncmod.DIVERGED, tracked)
