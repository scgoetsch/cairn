"""More than one clone (workspace-7m8.21): the tracked exports carry the work between clones,
`cairn sync` brings a store up to them, and a stale store can neither write nor be exported over
the files. Two real stores in temp directories; "git" is a copy of the four files."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from cairn import sync as syncmod
from cairn.store import StoreError, db_path, open_writable
from cairn.writer import WriteConflict, Writer

from .helpers import StoreCase

FILES = ("issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl")


class SyncCase(StoreCase):
    """Two clones, a and b, and the helpers; no tests of its own."""

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("BEADS_ACTOR", None)
        self.a, self.b = self.workspace / "a", self.workspace / "b"
        for clone in (self.a, self.b):
            (clone / ".beads").mkdir(parents=True)
        self.ok(self.a, "init", "--prefix", "t")

    def ok(self, clone: Path, *argv: str) -> str:
        code, out, err = self.cli(*argv, cwd=clone)
        self.assertEqual(code, 0, f"{argv}: {err}")
        return out.strip()

    def w(self, clone: Path, *argv: str) -> str:
        return self.ok(clone, *argv, "--actor", "alice")

    def refresh(self, clone: Path) -> None:
        """What tools/refresh-beads-exports.sh writes under cairn."""
        rows = self.ok(clone, "export", "--all").splitlines()
        beads = clone / ".beads"
        (beads / "issues.jsonl").write_text(
            "".join(r + "\n" for r in rows if '"_type":"memory"' not in r), encoding="utf-8")
        (beads / "memories.jsonl").write_text(
            "".join(r + "\n" for r in rows if '"_type":"memory"' in r), encoding="utf-8")
        self.ok(clone, "export", "--allocator", "-o", str(beads / "allocator.json"))
        self.ok(clone, "export", "--events", "-o", str(beads / "events.jsonl"))

    def push(self, src: Path, dst: Path) -> None:
        """git push from one clone and pull into the other: the four files and the config."""
        for name in FILES:
            shutil.copyfile(src / ".beads" / name, dst / ".beads" / name)
        (dst / ".cairn").mkdir(exist_ok=True)
        shutil.copyfile(src / ".cairn" / "config.json", dst / ".cairn" / "config.json")

    def started(self) -> str:
        issue = self.w(self.a, "create", "--silent", "--title", "shared work")
        self.w(self.a, "remember", "--key", "k", "a memory both clones should carry")
        self.refresh(self.a)
        self.push(self.a, self.b)
        return issue


class SyncTest(SyncCase):
    def test_init_records_the_prefix_for_a_fresh_clone(self):
        config = json.loads((self.a / ".cairn" / "config.json").read_text())
        self.assertEqual(config["prefix"], "t")

    def test_a_fresh_clone_is_told_to_sync_and_sync_builds_it(self):
        self.started()
        code, _, err = self.cli("ready", cwd=self.b)
        self.assertNotEqual(code, 0)
        self.assertIn("cairn sync", err)
        self.assertIn("Synced", self.ok(self.b, "sync"))
        self.assertEqual(self.ok(self.a, "export", "--all"), self.ok(self.b, "export", "--all"))
        self.assertEqual(self.ok(self.a, "export", "--events"), self.ok(self.b, "export", "--events"))

    def test_a_fresh_clone_builds_before_any_event_was_written(self):
        # A store moved from bd without an interactions log has no history until its first
        # cairn write: the clone gets issues, memories and the allocator but no events.jsonl.
        self.started()
        (self.b / ".beads" / "events.jsonl").unlink()
        code, _, err = self.cli("ready", cwd=self.b)
        self.assertIn("cairn sync", err)
        self.ok(self.b, "sync")
        self.assertEqual(self.ok(self.a, "export", "--all"), self.ok(self.b, "export", "--all"))

    def test_the_prefix_comes_from_the_issues_when_config_has_none(self):
        self.started()
        (self.b / ".cairn" / "config.json").write_text("{}\n")
        self.ok(self.b, "sync")
        self.assertTrue(self.w(self.b, "create", "--silent", "--title", "x").startswith("t-"))

    def test_behind_refuses_writes_warns_reads_and_sync_catches_up(self):
        issue = self.started()
        self.ok(self.b, "sync")
        self.w(self.a, "close", issue)
        self.refresh(self.a)
        self.push(self.a, self.b)
        code, out, _ = self.cli("sync", "--status", cwd=self.b)
        self.assertEqual((code, out.split(":")[0]), (1, "behind"))
        code, _, err = self.cli("update", issue, "--claim", "--actor", "bob", cwd=self.b)
        self.assertEqual(code, 2)
        self.assertIn("write refused", err)
        self.assertIn("cairn sync", err)
        code, _, err = self.cli("ready", cwd=self.b)
        self.assertEqual(code, 0)
        self.assertIn("warning", err)
        code, out, err = self.cli("history", issue, "--json", cwd=self.b)   # a read: answers, warns
        self.assertEqual(code, 0, err)
        self.assertIn("warning", err)
        self.assertNotIn("status", [e["data"].get("field") for e in json.loads(out)])
        self.assertIn("old database is", self.ok(self.b, "sync"))
        self.assertTrue(any(p.name.startswith("cairn.db.before-sync-")
                            for p in (self.b / ".cairn").iterdir()))
        _, out, _ = self.cli("show", issue, "--json", cwd=self.b)
        self.assertEqual(json.loads(out)[0]["status"], "closed")
        self.w(self.b, "create", "--silent", "--title", "after the catch-up")

    def test_ahead_is_left_alone(self):
        self.started()
        self.ok(self.b, "sync")
        self.w(self.b, "create", "--silent", "--title", "local only")
        code, out, _ = self.cli("sync", "--status", cwd=self.b)
        self.assertEqual((code, out.split(":")[0]), (0, "ahead"))
        self.assertIn("Nothing to do", self.ok(self.b, "sync"))

    def test_diverged_refuses_writes_and_sync(self):
        self.started()
        self.ok(self.b, "sync")
        self.w(self.a, "create", "--silent", "--title", "written in a")
        self.w(self.b, "create", "--silent", "--title", "written in b")
        self.refresh(self.a)
        self.push(self.a, self.b)
        code, out, _ = self.cli("sync", "--status", cwd=self.b)
        self.assertEqual((code, out.split(":")[0]), (2, "diverged"))
        code, _, err = self.cli("create", "--title", "more", "--actor", "bob", cwd=self.b)
        self.assertEqual(code, 2)
        self.assertIn("both moved on", err)
        code, _, err = self.cli("sync", cwd=self.b)
        self.assertEqual(code, 2)
        self.assertIn("part at event", err)

    @unittest.skipIf(os.name == "nt", "Windows does not let sync replace a store a writer has open")
    def test_a_store_replaced_while_a_write_starts_refuses_it(self):
        """The writer has opened the store, then a pull and a sync go by (workspace-jmgr)."""
        self.started()
        self.ok(self.b, "sync")
        self.w(self.a, "create", "--silent", "--title", "from a")
        self.refresh(self.a)
        real, rebuilt = syncmod.quick_state, []

        def then_sync(conn, store):
            state = real(conn, store)
            if not rebuilt:
                self.push(self.a, self.b)
                rebuilt.append(syncmod.sync(store).rebuilt)
            return state
        with mock.patch.object(syncmod, "quick_state", then_sync):
            code, _, err = self.cli("create", "--title", "mine", "--actor", "bob", cwd=self.b)
        self.assertEqual(rebuilt, [True])
        self.assertNotEqual(code, 0)
        self.assertIn("run it again", err)
        self.ok(self.b, "create", "--title", "mine", "--actor", "bob")
        self.assertIn("mine", self.ok(self.b, "list"))

    def test_opening_a_store_that_was_just_renamed_away_creates_nothing(self):
        path = self.workspace / "gone.db"
        with mock.patch.object(Path, "is_file", return_value=True), \
                self.assertRaisesRegex(StoreError, "run this again"):
            open_writable(path)
        self.assertFalse(os.path.exists(path))

    def test_a_write_that_waited_on_the_replaced_file_is_refused(self):
        self.started()
        self.ok(self.b, "sync")
        path = db_path(self.b / ".cairn")
        inode = os.stat(path).st_ino
        writer = Writer(open_writable(path), actor="bob", db_file=path, db_inode=inode)
        self.addCleanup(writer.conn.close)
        os.replace(path, path.with_name("moved.db"))
        shutil.copyfile(path.with_name("moved.db"), path)
        with self.assertRaises(WriteConflict):
            writer.create("late")


class MergeTest(SyncCase):
    """A merge in the checkout beside the store (workspace-7m8.18 re-measure, 2026-10-20): the
    working events.jsonl holds both branches' lines, and that alone must not stop writes when
    the store already has both sides' history (worktrees share one store)."""

    def git(self, clone: Path, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        proc = subprocess.run(["git", "-C", str(clone), *argv], capture_output=True, text=True,
                              env=env)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def commit_exports(self, clone: Path, message: str) -> None:
        self.refresh(clone)
        self.git(clone, "add", ".beads", ".cairn/config.json", ".cairn/.gitignore")
        self.git(clone, "commit", "-q", "-m", message)

    def test_a_merge_over_one_shared_store_leaves_writes_open(self):
        self.git(self.a, "init", "-q", "-b", "main")
        self.w(self.a, "create", "--silent", "--title", "base")
        self.commit_exports(self.a, "base")
        self.git(self.a, "branch", "lane")
        self.w(self.a, "create", "--silent", "--title", "on main")
        self.commit_exports(self.a, "main")
        self.git(self.a, "checkout", "-q", "lane")          # same store: it has "on main" too
        self.w(self.a, "create", "--silent", "--title", "on the lane")
        self.commit_exports(self.a, "lane")
        self.git(self.a, "checkout", "-q", "main")
        merge = self.git(self.a, "merge", "--no-edit", "lane", check=False)
        self.assertNotEqual(merge.returncode, 0, "expected the exports to conflict")
        code, out, _ = self.cli("sync", "--status", cwd=self.a)
        self.assertEqual((code, out.split(":")[0]), (0, "ahead"))
        self.w(self.a, "create", "--silent", "--title", "written during the merge")
        self.assertIn("Nothing to do", self.ok(self.a, "sync"))

    def test_a_merge_of_another_clones_history_stays_refused(self):
        self.git(self.a, "init", "-q", "-b", "main")
        self.w(self.a, "create", "--silent", "--title", "base")
        self.commit_exports(self.a, "base")
        self.git(self.b, "init", "-q", "-b", "main")
        self.git(self.b, "pull", "-q", str(self.a), "main")
        self.ok(self.b, "sync")
        self.w(self.b, "create", "--silent", "--title", "in b")
        self.commit_exports(self.b, "b")
        self.w(self.a, "create", "--silent", "--title", "in a")
        self.commit_exports(self.a, "a")
        merge = self.git(self.a, "pull", "--no-rebase", "--no-edit", str(self.b), "main", check=False)
        self.assertNotEqual(merge.returncode, 0, "expected the exports to conflict")
        code, out, _ = self.cli("sync", "--status", cwd=self.a)
        self.assertEqual((code, out.split(":")[0]), (2, "diverged"))
        code, _, err = self.cli("create", "--title", "more", "--actor", "x", cwd=self.a)
        self.assertEqual(code, 2, err)


class LineCountTest(StoreCase):
    """quick_state counts the tracked history without decoding it (workspace-7m8.24); the
    count and the last line must be file_lines' own."""

    def test_agrees_with_file_lines(self):
        long_line = "x" * 70_000                    # longer than one tail read
        at_chunk = "a" * ((1 << 20) - 1)            # its newline is the chunk's last byte
        cases = {
            "missing": None, "empty": "", "one": "a\n", "unterminated": "a\nb",
            "trailing blank lines": "a\nb\n\n\n", "blank inside": "a\n\nb\n",
            "leading newline": "\na\n", "long last line": f"a\n{long_line}\n",
            "only a long line": long_line, "blank across a chunk": f"{at_chunk}\n\nb\n",
            "line across a chunk": f"{at_chunk}b\nc\n", "unicode": "é\n€\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                path = self.workspace / f"{name}.jsonl"
                if text is not None:
                    path.write_text(text, encoding="utf-8")
                lines = syncmod.file_lines(path)
                got = syncmod.count_and_last_line(path)
                if got is None:
                    self.assertIn("\n\n", "\n" + (text or ""), "only blank lines force a full read")
                else:
                    self.assertEqual(got, (len(lines), lines[-1] if lines else ""))


class QuickStateTest(SyncCase):
    """The per-verb check (workspace-7m8.4 review; specs/2026-10-22-cairn-gap-closure.md,
    section 1). It compared only the line where file and store meet, so an edit of an older
    line of events.jsonl read as `equal` or `ahead` and writes went on. Now: a sidecar hit when
    this exact file was verified a prefix of this exact database, the full comparison otherwise."""

    def setUp(self) -> None:
        super().setUp()
        self.started()
        self.store = self.a / ".cairn"
        self.events = self.a / ".beads" / "events.jsonl"
        self.stamp = self.store / syncmod.STAMP_FILENAME

    def state(self) -> str:
        conn = open_writable(db_path(self.store))
        try:
            return syncmod.quick_state(conn, self.store)
        finally:
            conn.close()

    def counting_full_state(self) -> list:
        calls, real = [], syncmod.full_state
        def counted(conn, store_dir):
            calls.append(1)
            return real(conn, store_dir)
        syncmod.full_state = counted
        self.addCleanup(setattr, syncmod, "full_state", real)
        return calls

    def edit_line(self, index: int, old: str, new: str, keep_mtime: bool = False) -> None:
        st = self.events.stat()
        lines = self.events.read_text(encoding="utf-8").split("\n")
        self.assertIn(old, lines[index])
        lines[index] = lines[index].replace(old, new, 1)
        self.events.write_text("\n".join(lines), encoding="utf-8")
        if keep_mtime:
            os.utime(self.events, ns=(st.st_atime_ns, st.st_mtime_ns))

    def test_an_older_line_edited_with_the_store_ahead_refuses_writes(self):
        self.w(self.a, "create", "--silent", "--title", "not exported yet")
        self.edit_line(0, '"alice"', '"mallory"')
        self.assertEqual(self.state(), syncmod.DIVERGED)
        code, _, err = self.cli("create", "--title", "more", "--actor", "bob", cwd=self.a)
        self.assertEqual(code, 2)
        self.assertIn("both moved on", err)
        code, out, _ = self.cli("sync", "--status", cwd=self.a)
        self.assertEqual((code, out.split(":")[0]), (2, "diverged"))
        self.assertIn("event 1", out)
        self.assertEqual(self.state(), syncmod.DIVERGED)          # diverged is never cached

    def test_an_older_line_edited_at_equal_length_is_diverged(self):
        self.edit_line(0, '"alice"', '"alicf"')
        self.assertEqual(self.state(), syncmod.DIVERGED)
        code, _, _ = self.cli("create", "--title", "more", "--actor", "bob", cwd=self.a)
        self.assertEqual(code, 2)

    def test_an_unchanged_file_is_a_hit_and_not_compared_again(self):
        self.w(self.a, "create", "--silent", "--title", "local")
        calls = self.counting_full_state()
        self.assertEqual(self.state(), syncmod.AHEAD)
        self.assertTrue(self.stamp.is_file())
        first = len(calls)
        self.assertEqual(self.state(), syncmod.AHEAD)
        self.assertEqual(len(calls), first, "the second call must not run full_state")

    def test_an_edit_after_a_cached_ahead_is_seen(self):
        self.w(self.a, "create", "--silent", "--title", "local")
        self.assertEqual(self.state(), syncmod.AHEAD)
        self.edit_line(0, '"alice"', '"mallory"')
        self.assertEqual(self.state(), syncmod.DIVERGED)
        code, _, _ = self.cli("create", "--title", "more", "--actor", "bob", cwd=self.a)
        self.assertEqual(code, 2)

    def test_a_replaced_database_does_not_trust_the_sidecar(self):
        self.assertEqual(self.state(), syncmod.EQUAL)
        path = db_path(self.store)
        shutil.copyfile(path, path.with_name("copy.db"))
        os.replace(path.with_name("copy.db"), path)              # same bytes, new inode
        calls = self.counting_full_state()
        self.assertEqual(self.state(), syncmod.EQUAL)
        self.assertEqual(len(calls), 1)

    def test_the_last_line_rewritten_with_its_mtime_restored_is_a_miss(self):
        self.assertEqual(self.state(), syncmod.EQUAL)
        last = len([l for l in self.events.read_text(encoding="utf-8").split("\n") if l]) - 1
        self.edit_line(last, '"alice"', '"alicf"', keep_mtime=True)
        calls = self.counting_full_state()
        self.assertEqual(self.state(), syncmod.DIVERGED)
        self.assertEqual(len(calls), 1)

    def test_a_malformed_sidecar_is_a_miss_not_an_error(self):
        good = None
        self.assertEqual(self.state(), syncmod.EQUAL)
        good = json.loads(self.stamp.read_text(encoding="utf-8"))
        bodies = ["{", "[]", json.dumps({**good, "v": 2}), json.dumps({**good, "lines": None}),
                  json.dumps({**good, "lines": "2"}), json.dumps({**good, "lines": 0}),
                  json.dumps({**good, "lines": True}), json.dumps({**good, "first": 7})]
        for body in bodies:
            with self.subTest(body[:40]):
                self.stamp.write_text(body, encoding="utf-8")
                calls = self.counting_full_state()
                self.assertEqual(self.state(), syncmod.EQUAL)
                self.assertEqual(len(calls), 1)
                self.ok(self.a, "ready")

    def test_a_stale_file_stamp_is_a_miss(self):
        self.assertEqual(self.state(), syncmod.EQUAL)
        stamp = json.loads(self.stamp.read_text(encoding="utf-8"))
        stamp["file_mtime_ns"] += 1
        self.stamp.write_text(json.dumps(stamp), encoding="utf-8")
        calls = self.counting_full_state()
        self.assertEqual(self.state(), syncmod.EQUAL)
        self.assertEqual(len(calls), 1)

    def test_an_unwritable_sidecar_still_answers(self):
        real = os.replace
        def refuse(src, dst, *a, **k):
            if str(dst).endswith(syncmod.STAMP_FILENAME):
                raise OSError("read-only")
            return real(src, dst, *a, **k)
        os.replace = refuse
        self.addCleanup(setattr, os, "replace", real)
        self.assertEqual(self.state(), syncmod.EQUAL)
        self.assertFalse(self.stamp.exists())
        self.assertEqual([p.name for p in self.store.glob(".stamp-*")], [])

    def test_nothing_is_cached_during_a_merge(self):
        real = syncmod.merging
        syncmod.merging = lambda store_dir: True
        self.addCleanup(setattr, syncmod, "merging", real)
        self.assertEqual(self.state(), syncmod.EQUAL)
        self.assertFalse(self.stamp.exists())

    def test_no_events_file_is_no_exports_and_writes_work(self):
        fresh = self.workspace / "fresh"
        (fresh / ".beads").mkdir(parents=True)
        self.ok(fresh, "init", "--prefix", "f")
        self.w(fresh, "create", "--silent", "--title", "first")
        conn = open_writable(db_path(fresh / ".cairn"))
        self.addCleanup(conn.close)
        self.assertEqual(syncmod.quick_state(conn, fresh / ".cairn"), syncmod.NO_FILE)
        self.assertFalse((fresh / ".cairn" / syncmod.STAMP_FILENAME).exists())


class ExportsInTheStoreDirectoryTest(SyncCase):
    """Since 0.7.0 the four files may live in the store directory (.cairn/); .beads/ is read
    only when .cairn/ holds none of them, so a clone that has not pulled the move keeps working."""

    def move_to_store_dir(self, clone: Path) -> None:
        for name in FILES:
            shutil.move(str(clone / ".beads" / name), str(clone / ".cairn" / name))

    def test_a_fresh_clone_builds_from_the_store_directory(self):
        issue = self.started()
        self.move_to_store_dir(self.b)
        self.ok(self.b, "sync")
        self.assertIn(issue, self.ok(self.b, "show", issue))
        self.assertEqual(syncmod.exports_dir(self.b / ".cairn"), self.b / ".cairn")

    def test_a_split_between_the_two_directories_is_refused(self):
        self.started()
        self.ok(self.b, "sync")
        shutil.move(str(self.b / ".beads" / "issues.jsonl"), str(self.b / ".cairn" / "issues.jsonl"))
        for argv in (("sync",), ("ready",), ("create", "--title", "x", "--actor", "bob")):
            code, _, err = self.cli(*argv, cwd=self.b)
            self.assertEqual(code, 2, argv)
            self.assertIn("the tracked exports are split: issues.jsonl in .cairn/", err)

    def test_an_unmerged_file_in_the_store_directory_is_seen(self):
        self.started()
        self.move_to_store_dir(self.b)
        subprocess.run(["git", "init", "-q"], cwd=self.b, check=True)
        blob = subprocess.run(["git", "hash-object", "-w", ".cairn/allocator.json"], cwd=self.b,
                              check=True, capture_output=True, text=True).stdout.strip()
        index = "".join(f"100644 {blob} {stage}\t.cairn/allocator.json\n" for stage in (1, 2, 3))
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.b, input=index,
                       check=True, text=True)
        self.assertEqual(syncmod.unmerged(self.b / ".cairn"), [".cairn/allocator.json"])

    def test_beads_is_read_while_the_store_directory_has_none(self):
        self.started()
        self.assertEqual(syncmod.exports_dir(self.b / ".cairn"), self.b / ".beads")


class SwapClosedTest(SyncCase):
    """The swap Windows gets (workspace-0quz), run on every platform; `held` stands in for its refusal
    to rename an open file."""

    def setUp(self):
        super().setUp()
        self.started()
        self.ok(self.b, "sync")
        self.db = db_path(self.b / ".cairn")
        self.fresh = self.db.with_name("fresh.db")
        self.w(self.a, "create", "--silent", "--title", "from a")
        source = open_writable(db_path(self.a / ".cairn"))
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        source.close()
        shutil.copy(db_path(self.a / ".cairn"), self.fresh)
        self.backup = self.db.with_name("cairn.db.before-sync-x")
        self.judged, self.events = os.stat(self.db).st_ino, self.count(self.db)

    def count(self, path):
        conn = open_writable(path)
        try:
            return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            conn.close()

    def swap(self):
        return syncmod._swap_in_closed(self.db, self.fresh, self.judged, self.events, self.backup)

    def test_the_new_store_is_in_place_and_the_old_one_kept(self):
        self.assertEqual(self.swap(), self.backup)
        self.assertEqual(self.count(self.db), self.events + 1)
        self.assertEqual(self.count(self.backup), self.events)

    def test_a_write_that_lands_first_is_kept_and_the_swap_refused(self):
        real = os.rename
        def late(src, dst):
            if Path(src) == self.db:                  # the last moment before the rename
                self.w(self.b, "create", "--silent", "--title", "late")
            real(src, dst)
        with mock.patch.object(syncmod.os, "rename", late), self.assertRaisesRegex(StoreError, "a write landed"):
            self.swap()
        self.assertIn("late", self.ok(self.b, "list"))
        self.assertFalse(self.backup.exists())

    def test_a_store_held_open_for_a_moment_is_waited_for(self):
        real, held = os.rename, [2]
        def rename(src, dst):
            if held[0]:
                held[0] -= 1
                raise PermissionError(13, "in use")
            real(src, dst)
        with mock.patch.object(syncmod.os, "rename", rename):
            self.swap()
        self.assertEqual(self.count(self.db), self.events + 1)

    def test_a_store_that_stays_open_is_left_alone(self):
        with mock.patch.object(syncmod.os, "rename", side_effect=PermissionError(13, "in use")), \
                mock.patch.object(syncmod, "BUSY_TIMEOUT_MS", 0), \
                self.assertRaisesRegex(StoreError, "keeps .* open"):
            self.swap()
        self.assertEqual(self.count(self.db), self.events)

    def test_a_failure_after_the_rename_puts_the_store_back(self):
        with mock.patch.object(syncmod.os, "link", side_effect=OSError("no links here")), \
                self.assertRaisesRegex(OSError, "no links"):
            self.swap()
        self.assertEqual(self.count(self.db), self.events)
        self.assertFalse(self.backup.exists())

    def test_a_store_built_meanwhile_is_not_replaced(self):
        def link(src, dst):
            shutil.copy(self.fresh, self.db)
            raise FileExistsError(17, "exists")
        with mock.patch.object(syncmod.os, "link", link), self.assertRaises(FileExistsError):
            self.swap()
        self.assertEqual(self.count(self.db), self.events + 1)
        self.assertEqual(self.count(self.backup), self.events)
