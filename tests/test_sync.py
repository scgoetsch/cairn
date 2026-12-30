"""More than one clone (workspace-7m8.21): the tracked exports carry the work between clones,
`cairn sync` brings a store up to them, and a stale store can neither write nor be exported over
the files. Two real stores in temp directories; "git" is a copy of the four files."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from cairn import importer
from cairn import sync as syncmod
from cairn.store import StoreError, db_path, open_db, open_writable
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
        config = json.loads((self.a / ".cairn" / "config.json").read_text(encoding="utf-8"))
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
        (self.b / ".cairn" / "config.json").write_text("{}\n", encoding="utf-8")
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

    def test_a_write_that_starts_during_a_sync_lands_in_the_store(self):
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
            self.ok(self.b, "create", "--title", "mine", "--actor", "bob")
        self.assertEqual(rebuilt, [True])
        listed = self.ok(self.b, "list")
        self.assertIn("mine", listed)
        self.assertIn("from a", listed)

    def test_opening_a_store_that_was_just_renamed_away_creates_nothing(self):
        path = self.workspace / "gone.db"
        with mock.patch.object(Path, "is_file", return_value=True), \
                self.assertRaisesRegex(StoreError, "run this again"):
            open_writable(path)
        self.assertFalse(os.path.exists(path))

    @unittest.skipIf(os.name == "nt", "Windows refuses to move an open store")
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
        proc = subprocess.run(["git", "-C", str(clone), *argv], capture_output=True, encoding="utf-8",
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


class EndLinesTest(StoreCase):
    """The stamp check reads only the first and last line of the tracked history, as bytes
    (workspace-7m8.24); they must be file_lines' own, whatever line ends the checkout has."""

    def test_agrees_with_file_lines(self):
        long_line = "x" * 70_000                    # longer than one tail read
        cases = {
            "empty": "", "one": "a\n", "unterminated": "a\nb", "trailing blank lines": "a\nb\n\n\n",
            "leading newline": "\na\n", "long last line": f"a\n{long_line}\n",
            "only a long line": long_line, "unicode": "é\n€\n",
        }
        for name, text in cases.items():
            for end in ("\n", "\r\n"):             # \r\n: git's core.autocrlf, usual on Windows
                with self.subTest(name, end=end):
                    path = self.workspace / "lines.jsonl"
                    path.write_bytes(text.replace("\n", end).encode("utf-8"))
                    lines = syncmod.file_lines(path) or [""]
                    with open(path, "rb") as f:
                        got = syncmod._first_line(f), syncmod._last_line(f, path.stat().st_size)
                    self.assertEqual(got, (lines[0], lines[-1]))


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

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "needs a directory the process cannot write to")
    def test_a_store_directory_that_cannot_be_written_still_answers(self):
        """Third review of workspace-0quz: mkstemp was outside the try, so every read verb of a
        store in a read-only directory ended in PermissionError."""
        self.assertEqual(self.state(), syncmod.EQUAL)
        self.stamp.unlink()
        other = open_db(db_path(self.store))    # SQLite itself reads a WAL store in such a directory
        self.addCleanup(other.close)            # only while its -shm exists: another process has it
        os.chmod(self.store, 0o555)
        self.addCleanup(os.chmod, self.store, 0o755)
        code, out, err = self.cli("list", cwd=self.a)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.stamp.exists())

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
                              check=True, capture_output=True, encoding="utf-8").stdout.strip()
        index = "".join(f"100644 {blob} {stage}\t.cairn/allocator.json\n" for stage in (1, 2, 3))
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.b,
                       input=index.encode("utf-8"), check=True)      # bytes: text would end in \r\n on Windows
        self.assertEqual(syncmod.unmerged(self.b / ".cairn"), [".cairn/allocator.json"])

    def test_beads_is_read_while_the_store_directory_has_none(self):
        self.started()
        self.assertEqual(syncmod.exports_dir(self.b / ".cairn"), self.b / ".beads")


class SwapTest(SyncCase):
    """The new content goes into the open database in one transaction (workspace-0quz, workspace-jmgr)."""

    def setUp(self):
        super().setUp()
        self.started()
        self.ok(self.b, "sync")
        self.db = db_path(self.b / ".cairn")
        self.w(self.a, "create", "--silent", "--title", "from a")
        self.refresh(self.a)
        self.push(self.a, self.b)

    def dump(self, path):
        conn = open_writable(path)
        try:
            names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return (sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master")),
                    {n: [tuple(r) for r in conn.execute(f"SELECT rowid, * FROM {n} ORDER BY rowid")]  # noqa: S608 — table names from the store's own schema
                     for n in names})
        finally:
            conn.close()

    def files(self):
        return sorted(p.name for p in self.db.parent.iterdir() if p.name.startswith("cairn.db"))

    def test_the_content_is_the_rebuilt_one_and_the_copy_the_old_one(self):
        old, real, seen = self.dump(self.db), syncmod._swap_in, []
        with mock.patch.object(syncmod, "_swap_in", lambda path, fresh, *a: (
                seen.append(self.dump(fresh)), real(path, fresh, *a))[1]):
            backup = syncmod.sync(self.b / ".cairn").backup
        self.assertEqual(self.dump(self.db), seen[0])
        self.assertNotEqual(seen[0], old)
        self.assertEqual(self.dump(backup), old)
        conn = open_writable(self.db)
        self.addCleanup(conn.close)
        for sql in ("DELETE FROM events", "UPDATE events SET actor = 'x'"):
            with self.assertRaisesRegex(sqlite3.DatabaseError, "append-only"):
                conn.execute(sql)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_a_program_that_has_the_store_open_does_not_stop_it(self):
        reader = open_db(self.db)
        self.addCleanup(reader.close)
        count = "SELECT COUNT(*) FROM events"
        before = reader.execute(count).fetchone()[0]
        self.ok(self.b, "sync")
        self.assertEqual(reader.execute(count).fetchone()[0], before)      # its own view, to its end
        reader.commit()
        self.assertEqual(reader.execute(count).fetchone()[0], before + 1)

    def test_a_failure_part_way_leaves_the_store_and_no_copy(self):
        old = self.dump(self.db)
        real = syncmod._copy_content
        def fails(conn):
            real(conn)
            raise KeyboardInterrupt
        with mock.patch.object(syncmod, "_copy_content", fails), self.assertRaises(KeyboardInterrupt):
            syncmod.sync(self.b / ".cairn")
        self.assertEqual(self.dump(self.db), old)
        self.assertEqual([n for n in self.files() if "sync" in n], [])

    def test_a_process_killed_part_way_leaves_the_store(self):
        old = self.dump(self.db)
        code = ("import os,sys; from pathlib import Path; from cairn import sync as s; real=s._copy_content\n"
                "def die(conn): real(conn); os._exit(9)\n"
                "s._copy_content=die; s.sync(Path(sys.argv[1]))")
        root = Path(syncmod.__file__).resolve().parents[1]
        done = subprocess.run([sys.executable, "-c", code, str(self.b / ".cairn")], cwd=root, check=False)
        self.assertEqual(done.returncode, 9)
        self.assertEqual(self.dump(self.db), old)
        self.ok(self.b, "sync")
        self.assertIn("from a", self.ok(self.b, "list"))

    def test_a_second_sync_that_comes_later_is_told_to_run_again(self):
        real, inner = syncmod._swap_in, []
        def late(*args):
            if not inner:
                inner.append(1)
                self.assertTrue(syncmod.sync(self.b / ".cairn").rebuilt)
            return real(*args)
        with mock.patch.object(syncmod, "_swap_in", late), self.assertRaisesRegex(StoreError, "again"):
            syncmod.sync(self.b / ".cairn")
        self.assertIn("Nothing to do", self.ok(self.b, "sync"))
        self.assertIn("from a", self.ok(self.b, "list"))

    def test_a_store_built_meanwhile_is_not_replaced(self):
        self.db.unlink()
        real = syncmod._swap_in
        def late(path, *args):
            shutil.copy(db_path(self.a / ".cairn"), path)
            return real(path, *args)
        with mock.patch.object(syncmod, "_swap_in", late), self.assertRaisesRegex(StoreError, "meanwhile"):
            syncmod.sync(self.b / ".cairn")
        self.assertIn("from a", self.ok(self.b, "list"))

    def test_a_snapshot_is_one_view_of_the_store(self):
        from cairn import queries
        conn = open_db(self.db)
        self.addCleanup(conn.close)
        conn.commit()                                 # out of open_db's own view: Snapshot makes one
        real = queries.scope_around
        def then_sync(*args):
            got = real(*args)
            self.assertTrue(syncmod.sync(self.b / ".cairn").rebuilt)
            return got
        ids = [r[0] for r in conn.execute("SELECT id FROM issues")]
        with mock.patch.object(queries, "scope_around", then_sync):
            snap = queries.Snapshot(conn, around=ids)
        self.assertEqual(sorted(snap.issues), sorted(ids))
        self.assertFalse(conn.in_transaction)

    def test_an_export_during_a_sync_is_all_old(self):
        from cairn import queries
        self.w(self.a, "remember", "--key", "new", "from a too")
        self.refresh(self.a)
        self.push(self.a, self.b)
        old, real, synced = self.ok(self.b, "export", "--all"), queries.Snapshot, []
        def then_sync(*args, **kwargs):
            snap = real(*args, **kwargs)
            if not synced:
                synced.append(1)
                self.assertTrue(syncmod.sync(self.b / ".cairn").rebuilt)
            return snap
        with mock.patch.object(queries, "Snapshot", then_sync):
            self.assertEqual(self.ok(self.b, "export", "--all"), old)
        self.assertEqual(synced, [1])
        self.assertIn("from a too", self.ok(self.b, "export", "--all"))

    def test_no_store_is_placed_where_one_was_just_moved_away(self):
        real, moved = syncmod._swap_in, self.db.with_name("moved.db")
        def late(path, *args):
            os.rename(path, moved)
            return real(path, *args)
        with mock.patch.object(syncmod, "_swap_in", late), self.assertRaises(StoreError):
            syncmod.sync(self.b / ".cairn")
        self.assertFalse(self.db.exists())

    def test_a_sync_since_is_seen_when_the_number_of_events_is_the_same(self):
        self.ok(self.b, "sync")
        fresh = self.db.with_name("fresh.db")
        with contextlib.closing(open_db(self.db)) as conn:
            judged = syncmod._judged(conn, self.db)
        os.rename(syncmod._backup(self.db), fresh)
        self.assertIsNotNone(syncmod._swap_in(self.db, fresh, judged))
        before = self.files()
        with self.assertRaisesRegex(StoreError, "a write landed"):
            syncmod._swap_in(self.db, fresh, judged)
        self.assertEqual(self.files(), before)        # and no copy is left of the refused one

    def test_the_remembered_comparison_does_not_outlive_a_sync(self):
        self.ok(self.b, "sync")
        self.ok(self.b, "list")
        path = syncmod.exports_dir(self.b / ".cairn") / syncmod.EVENTS
        with contextlib.closing(open_db(self.db)) as conn:
            self.assertIsNotNone(syncmod._hit(conn, self.b / ".cairn", path))
            judged = syncmod._judged(conn, self.db)
        fresh = self.db.with_name("fresh.db")
        os.rename(syncmod._backup(self.db), fresh)
        syncmod._swap_in(self.db, fresh, judged)
        with contextlib.closing(open_db(self.db)) as conn:
            self.assertIsNone(syncmod._hit(conn, self.b / ".cairn", path))


class LeftoverTest(SyncCase):
    def test_a_history_cut_short_while_it_is_read_ends_the_read(self):
        path = self.workspace / "short"
        path.write_bytes(b"x\n")
        with open(path, "rb") as f:
            self.assertEqual(syncmod._last_line(f, 200_000), "")      # looped for ever before 0.14.0

    def test_a_shadow_beside_exports_is_refused_and_left_alone(self):
        self.started()
        db = db_path(self.b / ".cairn")
        if db.exists():
            db.unlink()
        importer.build_store(db, self.b / ".beads" / "issues.jsonl")
        before = db.read_bytes()
        with mock.patch.object(importer, "build_writable", side_effect=AssertionError("rebuilt")):
            code, _, err = self.cli("sync", cwd=self.b)
        self.assertEqual(code, 2)
        self.assertIn("read-only shadow", err)
        self.assertEqual(db.read_bytes(), before)

    def test_a_rebuild_abandoned_by_a_killed_sync_is_removed_and_a_running_one_is_not(self):
        self.started()
        self.w(self.a, "create", "--title", "more")
        self.refresh(self.a)
        self.push(self.a, self.b)
        old, running = (self.b / ".cairn" / f"cairn.db.sync-{n}" for n in ("1-old-backup", "2-running"))
        for path in (old, running):
            path.write_bytes(b"x")
        os.utime(old, (1, 1))
        self.ok(self.b, "sync")
        self.assertEqual((old.exists(), running.exists()), (False, True))

    def swap(self):
        """b is behind; the arguments of the swap that `cairn sync` is about to make."""
        self.started()
        self.ok(self.b, "sync")
        self.w(self.a, "create", "--title", "more")
        self.refresh(self.a)
        self.push(self.a, self.b)
        return mock.patch.object(syncmod, "_swap_in", wraps=syncmod._swap_in)

    def test_a_rebuild_that_went_away_does_not_empty_the_store(self):
        real = syncmod._backup
        with self.swap():
            def gone(path):
                for left in path.parent.glob("cairn.db.sync-*"):
                    left.unlink()
                return real(path)
            before = self.ok(self.b, "export", "--all")
            with mock.patch.object(syncmod, "_backup", gone):
                self.assertNotEqual(self.cli("sync", cwd=self.b)[0], 0)
        self.assertEqual(self.ok(self.b, "export", "--all"), before)
        self.assertEqual(list((self.b / ".cairn").glob("cairn.db.*sync-*")), [])

    def test_a_signal_just_after_the_commit_does_not_take_the_copy(self):
        class Interrupted:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, *args):
                done = self.conn.execute(sql, *args)
                if sql == "COMMIT":
                    raise KeyboardInterrupt
                return done
        with self.swap(), mock.patch.object(syncmod, "open_writable", lambda p: Interrupted(open_writable(p))):
            with self.assertRaises(KeyboardInterrupt):
                syncmod.sync(self.b / ".cairn")
        self.assertEqual(self.ok(self.b, "sync", "--status").split(":")[0], "equal")
        self.assertEqual(len(list((self.b / ".cairn").glob("cairn.db.before-sync-*"))), 1)

    def test_the_copy_a_killed_sync_made_is_under_a_name_that_is_cleaned_up(self):
        self.started()
        self.ok(self.b, "sync")
        self.w(self.a, "create", "--title", "more")
        self.refresh(self.a)
        self.push(self.a, self.b)

        def names():
            return {p.name for p in (self.b / ".cairn").glob("cairn.db.*")}
        seen, real = [], syncmod._copy_content
        with mock.patch.object(syncmod, "_copy_content", lambda conn: (seen.append(names()), real(conn))):
            self.ok(self.b, "sync")
        left = {n for n in seen[0] if not n.endswith(("-wal", "-shm"))}                  # what a kill leaves
        self.assertEqual(len([n for n in left if n.endswith("-backup")]), 1, left)
        self.assertTrue(all(n.startswith("cairn.db.sync-") for n in left), left)
        self.assertEqual([n.split("-2")[0] for n in names()], ["cairn.db.before-sync"])  # what a finished one keeps


class CopySchemaTest(StoreCase):
    def test_the_schema_is_what_copy_content_can_copy(self):
        self.cli("init", "--prefix", "t")
        conn = open_db(db_path(self.workspace / ".cairn"))
        self.addCleanup(conn.close)
        rows = conn.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
        self.assertTrue(rows)
        for kind, name, sql in rows:
            self.assertIn(kind, ("table", "index", "trigger"), name)
            self.assertNotRegex(sql.upper(), r"WITHOUT\s+ROWID|AUTOINCREMENT|VIRTUAL\s+TABLE", name)


class CrlfCheckoutTest(SyncCase):
    """core.autocrlf, the default of Git for Windows, turns every tracked file into CRLF."""

    def crlf(self) -> None:
        for path in [self.b / ".beads" / name for name in FILES] + [self.b / ".cairn" / "config.json"]:
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            self.assertIn(b"\r\n", path.read_bytes(), path.name)

    def test_a_fresh_build_and_a_catch_up_equal_the_clone_they_came_from(self):
        issue = self.started()
        self.w(self.a, "note", issue, "two lines\nand é ✓")
        for step in ("a fresh clone", "a store that is behind"):
            self.w(self.a, "create", "--silent", "--title", step)
            self.refresh(self.a)
            self.push(self.a, self.b)
            self.crlf()
            self.ok(self.b, "sync")
            for argv in (("export", "--all"), ("export", "--events"), ("export", "--allocator")):
                self.assertEqual(self.ok(self.b, *argv), self.ok(self.a, *argv), step)
            self.assertEqual(self.ok(self.b, "sync", "--status").split(":")[0], "equal", step)
            self.assertEqual(self.ok(self.b, "check").split()[1], "OK", step)
        self.w(self.b, "create", "--silent", "--title", "b can write")

    def test_a_history_in_crlf_with_text_beyond_ascii_is_equal_and_remembered(self):
        self.w(self.a, "create", "--title", "Größe → 5 €")
        self.refresh(self.a)
        events = self.a / ".beads" / "events.jsonl"
        events.write_bytes(events.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        self.assertTrue(self.ok(self.a, "sync", "--status").startswith("equal"))
        self.ok(self.a, "list")                       # writes the stamp
        store = self.a / ".cairn"
        with contextlib.closing(open_db(db_path(store))) as conn:
            self.assertEqual(syncmod._hit(conn, store, events), syncmod.EQUAL)


class OpenTest(SyncCase):
    """Third review of workspace-0quz: what opening a store says and holds."""

    @staticmethod
    def journal(path, change: str = "") -> str:
        """The journal mode, through a connection that is closed again: on Windows an open one
        keeps the file from being renamed or removed."""
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return conn.execute(f"PRAGMA journal_mode{change}").fetchone()[0]

    def test_a_reader_of_a_store_not_in_wal_holds_no_lock(self):
        """open_db keeps one view of a writable store, which in WAL blocks nobody. A writable store
        in another journal mode (between `init --from` naming it and switching it) is read without
        a held transaction: the next writer could not switch or write under it."""
        path = db_path(self.a / ".cairn")
        self.assertEqual(self.journal(path, " = DELETE"), "delete")
        reader = open_db(path)
        self.addCleanup(reader.close)
        self.assertFalse(reader.in_transaction)
        open_writable(path).close()
        self.assertEqual(self.journal(path), "wal")

    def test_a_reader_of_a_wal_store_keeps_its_view(self):
        reader = open_db(db_path(self.a / ".cairn"))
        self.addCleanup(reader.close)
        self.assertTrue(reader.in_transaction)

    def test_an_imported_store_has_wal_before_it_has_its_name(self):
        self.started()
        seen = []
        real = importer.place
        def placing(temp, target):
            seen.append(self.journal(temp))
            return real(temp, target)
        with mock.patch.object(importer, "place", placing):
            self.ok(self.b, "sync")
        self.assertEqual(seen, ["wal"])
        self.assertEqual([p.name for p in (self.b / ".cairn").glob("cairn.db.*")], [])

    def test_a_locked_store_is_not_called_no_store(self):
        path = db_path(self.a / ".cairn")
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("BEGIN EXCLUSIVE")
        self.addCleanup(conn.close)
        with mock.patch("cairn.store.BUSY_TIMEOUT_MS", 50):
            with self.assertRaises(StoreError) as caught:
                open_writable(path)
        self.assertIn("cannot open", str(caught.exception))
        self.assertIn("run this again", str(caught.exception))
        self.assertNotIn("is not a cairn store", str(caught.exception))

    def test_a_write_on_a_fresh_clone_names_sync_not_init(self):
        self.started()
        code, _, err = self.cli("create", "--title", "x", "--actor", "bob", cwd=self.b)
        self.assertEqual(code, 2)
        self.assertIn("cairn sync", err)
        self.assertNotIn("cairn init", err)
