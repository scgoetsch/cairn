"""The write path, on writable stores made by `cairn init`. Real SQLite in temp
directories; concurrency through real subprocesses."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from cairn.queries import Snapshot
from cairn.store import db_path, open_db

from .helpers import StoreCase
from .test_cli import ROWS as ROWS_FOR_SHADOW

REPO = Path(__file__).resolve().parents[1]


class WritableCase(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("BEADS_ACTOR", None)
        code, _, err = self.cli("init", "--prefix", "t")
        self.assertEqual(code, 0, err)

    def w(self, *argv: str, actor: str = "alice") -> str:
        code, out, err = self.cli(*argv, "--actor", actor)
        self.assertEqual(code, 0, f"{argv}: {err}")
        return out.strip()

    def new(self, title: str, *argv: str, actor: str = "alice") -> str:
        return self.w("create", "--silent", "--title", title, *argv, actor=actor)

    def snap(self) -> Snapshot:
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        return Snapshot(conn)

    def row(self, issue_id: str):
        return self.snap().issues[issue_id]

    def events(self, issue_id: str) -> List[Dict[str, Any]]:
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        return [dict(r) for r in conn.execute(
            "SELECT * FROM events WHERE issue_id = ? ORDER BY rowid", (issue_id,))]

    def ready(self) -> List[str]:
        _, out, _ = self.cli("ready", "--json")
        return [i["id"] for i in json.loads(out)]


class InitTest(WritableCase):
    def test_init_twice_is_refused(self):
        code, _, err = self.cli("init", "--prefix", "t")
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)

    def test_a_shadow_store_refuses_every_write(self):
        other = self.workspace / "shadowws"
        other.mkdir()
        self.store_dir = other / ".cairn"
        self.build(ROWS_FOR_SHADOW)
        for argv in (["create", "--title", "x"], ["close", "t-epic"],
                     ["remember", "--key", "k", "v"], ["ready", "--claim"]):
            code, out, err = self.cli(*argv, "--actor", "a", cwd=other)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertIn("read-only shadow", err)


class IdTest(WritableCase):
    def test_root_ids_have_the_prefix_and_three_base36_characters(self):
        ids = {self.new(f"r{i}") for i in range(20)}
        self.assertEqual(len(ids), 20)
        for issue_id in ids:
            self.assertRegex(issue_id, r"^t-[0-9a-z]{3}$")

    def test_child_numbers_are_never_reissued(self):
        parent = self.new("parent")
        a, b, c = (self.new(x, "--parent", parent) for x in "abc")
        self.assertEqual([a, b, c], [f"{parent}.1", f"{parent}.2", f"{parent}.3"])
        self.w("delete", c, "--force")
        self.w("delete", b, "--force")
        self.assertEqual(self.new("d", "--parent", parent), f"{parent}.4")
        self.assertEqual(self.new("grandchild", "--parent", a), f"{a}.1")
        self.assertEqual(self.snap().parents_of[f"{parent}.4"], [parent])

    def test_create_id_of_an_existing_or_deleted_issue_is_refused(self):
        live = self.new("live")
        gone = self.new("gone")
        self.w("delete", gone, "--force")
        for taken in (live, gone):
            code, _, err = self.cli("create", "--id", taken, "--title", "x", "--actor", "a")
            self.assertEqual(code, 2)
            self.assertIn("refused", err)
        self.assertEqual(self.row(live)["title"], "live")

    def test_create_id_with_parent_or_foreign_prefix_is_refused(self):
        parent = self.new("p")
        for argv in (["--id", "t-zzz", "--parent", parent], ["--id", "x-abc"]):
            code, _, _ = self.cli("create", "--title", "x", *argv, "--actor", "a")
            self.assertEqual(code, 2, argv)

    def test_create_with_explicit_id(self):
        self.assertEqual(self.new("explicit", "--id", "t-abcd"), "t-abcd")
        self.assertRegex(self.new("next"), r"^t-[0-9a-z]{4}$")   # width follows the store


class FieldTest(WritableCase):
    def test_create_records_who_and_defaults(self):
        issue_id = self.new("x", "-d", "desc", "-p", "1", "-t", "bug", "-l", "a,b")
        row = self.row(issue_id)
        self.assertEqual((row["status"], row["priority"], row["issue_type"], row["created_by"],
                          row["description"]), ("open", 1, "bug", "alice", "desc"))
        self.assertEqual(row["created_at"], row["updated_at"])
        self.assertEqual(self.snap().labels[issue_id], ["a", "b"])
        self.assertEqual([e["kind"] for e in self.events(issue_id)], ["created"])

    def test_update_fields_append_notes_and_labels(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--title", "T2", "--design", "G", "--acceptance", "AC",
               "--notes", "N1", "-p", "P0", "-t", "feature")
        self.w("update", issue_id, "--append-notes", "N2", "--add-label", "x")
        self.w("note", issue_id, "N3")
        row = self.row(issue_id)
        self.assertEqual((row["title"], row["design"], row["acceptance_criteria"], row["notes"],
                          row["priority"], row["issue_type"]),
                         ("T2", "G", "AC", "N1\nN2\nN3", 0, "feature"))
        fields = [json.loads(e["data"]).get("field") for e in self.events(issue_id)
                  if e["kind"] == "field_change"]
        self.assertEqual(fields.count("notes"), 3)
        self.assertIn("title", fields)

    def test_a_notes_append_records_only_its_tail(self):
        """workspace-7m8.5.8: an append writes {field, appended}; setting or replacing the notes
        writes the full shape; the chain of events rebuilds the live text."""
        from cairn.eventdata import apply_field_change
        issue_id = self.new("x")
        self.w("update", issue_id, "--notes", "N1")              # from nothing: full shape
        self.w("update", issue_id, "--append-notes", "N2")
        self.w("note", issue_id, 'N3 "quoted" <a&b>\nline two')
        self.w("update", issue_id, "--notes", "replaced", "--force")  # not an append: full shape
        self.w("note", issue_id, "N4")
        notes = [json.loads(e["data"]) for e in self.events(issue_id)
                 if e["kind"] == "field_change" and json.loads(e["data"])["field"] == "notes"]
        self.assertEqual(notes, [
            {"field": "notes", "old_value": None, "new_value": "N1"},
            {"field": "notes", "appended": "\nN2"},
            {"field": "notes", "appended": '\nN3 "quoted" <a&b>\nline two'},
            {"field": "notes", "old_value": 'N1\nN2\nN3 "quoted" <a&b>\nline two',
             "new_value": "replaced"},
            {"field": "notes", "appended": "\nN4"},
        ])
        text = None
        for data in notes:
            text = apply_field_change(text, data)
        self.assertEqual(text, self.row(issue_id)["notes"])
        self.assertEqual(text, "replaced\nN4")
        with self.assertRaises(ValueError):
            apply_field_change(None, notes[1])

    def notes_events(self, issue_id: str) -> List[Dict[str, Any]]:
        return [d for d in (json.loads(e["data"]) for e in self.events(issue_id)
                            if e["kind"] == "field_change") if d["field"] == "notes"]

    def replay(self, issue_id: str) -> Any:
        from cairn.eventdata import apply_field_change
        text = None
        for data in self.notes_events(issue_id):
            text = apply_field_change(text, data)
        return text

    def test_the_first_notes_event_is_a_full_snapshot(self):
        """Grok's review of 12ad7b3: notes set by create (or carried over from bd) are in no
        event, so the first change of the field keeps the full shape and the chain has a start."""
        issue_id = self.new("x", "--notes", "from create")
        self.w("note", issue_id, "café ✓")
        self.w("note", issue_id, "again")
        self.assertEqual(self.notes_events(issue_id), [
            {"field": "notes", "old_value": "from create", "new_value": "from create\ncafé ✓"},
            {"field": "notes", "appended": "\nagain"},
        ])
        self.assertEqual(self.replay(issue_id), self.row(issue_id)["notes"])

    def test_the_shape_follows_the_text_not_the_command(self):
        issue_id = self.new("x")
        self.w("note", issue_id, "abc")                            # from nothing: full
        self.w("update", issue_id, "--notes", "abcdef", "--force")  # extends: an append
        self.w("update", issue_id, "--append-notes", "z")
        self.w("update", issue_id, "--clear-notes")                # cleared: full, to null
        self.w("note", issue_id, "fresh")                          # from null: full
        self.w("update", issue_id, "--append-notes", " ")          # whitespace tail kept
        self.assertEqual(self.notes_events(issue_id), [
            {"field": "notes", "old_value": None, "new_value": "abc"},
            {"field": "notes", "appended": "def"},
            {"field": "notes", "appended": "\nz"},
            {"field": "notes", "old_value": "abcdef\nz", "new_value": None},
            {"field": "notes", "old_value": None, "new_value": "fresh"},
            {"field": "notes", "appended": "\n "},
        ])
        self.assertEqual(self.replay(issue_id), self.row(issue_id)["notes"])

    def test_an_update_that_changes_nothing_leaves_no_event(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--title", "x")
        self.assertEqual([e["kind"] for e in self.events(issue_id)], ["created"])

    def test_close_reopen_follow_bd(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--claim")
        started = self.row(issue_id)["started_at"]
        self.w("close", issue_id)
        row = self.row(issue_id)
        self.assertEqual((row["status"], row["close_reason"], row["assignee"]),
                         ("closed", "Closed", "alice"))
        self.assertIsNotNone(row["closed_at"])
        self.w("reopen", issue_id)
        row = self.row(issue_id)
        self.assertEqual((row["status"], row["closed_at"], row["close_reason"],
                          row["started_at"], row["assignee"]),
                         ("open", None, None, started, "alice"))
        self.w("close", issue_id, "--reason", "done it")
        self.assertEqual(self.row(issue_id)["close_reason"], "done it")
        status_event = [json.loads(e["data"]) for e in self.events(issue_id)
                        if e["kind"] == "field_change"
                        and json.loads(e["data"])["field"] == "status"][-1]
        self.assertEqual(status_event, {"field": "status", "old_value": "open",
                                        "new_value": "closed", "reason": "done it"})

    def test_status_blocked_is_refused(self):
        issue_id = self.new("x")
        for argv in (["update", issue_id, "--status", "blocked"],
                     ["update", issue_id, "-s", "nonsense"]):
            code, _, err = self.cli(*argv, "--actor", "a")
            self.assertEqual(code, 2, argv)
        self.assertEqual(self.row(issue_id)["status"], "open")

    def test_defer_and_undefer(self):
        issue_id = self.new("x")
        self.w("defer", issue_id, "--until", "2099-01-01")
        row = self.row(issue_id)
        self.assertEqual((row["status"], row["defer_until"]), ("deferred", local_midnight(2099, 1, 1)))
        self.assertNotIn(issue_id, self.ready())
        self.w("undefer", issue_id)
        row = self.row(issue_id)
        self.assertEqual((row["status"], row["defer_until"]), ("open", None))
        self.assertIn(issue_id, self.ready())

    def test_comment(self):
        issue_id = self.new("x")
        self.w("comment", issue_id, "first")
        self.w("comments", "add", issue_id, "second")
        _, out, _ = self.cli("show", issue_id, "--json")
        comments = json.loads(out)[0]["comments"]
        self.assertEqual([(c["author"], c["text"]) for c in comments],
                         [("alice", "first"), ("alice", "second")])


def local_midnight(*day: int) -> str:
    return datetime(*day).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Bd14Test(WritableCase):
    """What bd changed after 1.1.2, as measured on 1.4.2 (README, "Following bd 1.4")."""

    def refused(self, *argv, actor="alice", code=1):
        got, _, err = self.cli(*argv, "--actor", actor)
        self.assertEqual(got, code, err)
        return err

    def test_notes_are_not_replaced_without_force(self):
        i = self.new("x")
        self.w("update", i, "--notes", "a")
        self.w("update", i, "--notes", "a")
        self.assertIn("--append-notes to preserve history", self.refused("update", i, "--notes", "b"))
        self.assertIn("--clear-notes", self.refused("update", i, "--notes", ""))
        self.refused("update", i, "--notes", "b", "--append-notes", "c")
        self.refused("update", i, "--notes", "b", "--clear-notes")
        self.assertEqual(self.row(i)["notes"], "a")
        self.w("update", i, "--notes", "b", "--force")
        self.assertEqual(self.row(i)["notes"], "b")
        self.w("update", i, "--clear-notes")
        self.assertIsNone(self.row(i)["notes"])

    def test_a_live_claim_of_another_is_not_closed(self):
        i = self.new("x")
        self.w("update", i, "--claim", actor="A")
        self.assertIn('held by "A"', self.refused("close", i, actor="B"))
        self.refused("update", i, "--status", "closed", actor="B")
        self.assertEqual(self.row(i)["status"], "in_progress")
        self.w("update", i, "-p", "0", actor="B")                  # other edits are open to all
        self.w("close", i, "--force", actor="B")
        assigned = self.new("assigned, never started", "-a", "A")
        self.w("close", assigned, actor="B")                       # only a live claim is protected

    def test_no_verb_releases_a_live_claim_of_another_unforced(self):
        for argv in (("defer", "ID"), ("defer", "ID", "--until", "+1d"), ("reopen", "ID"),
                     ("update", "ID", "--status", "open"), ("update", "ID", "--status", "deferred"),
                     ("update", "ID", "--defer", "+1d")):
            with self.subTest(argv=argv):
                i = self.new("x")
                self.w("update", i, "--claim", actor="A")
                call = [i if a == "ID" else a for a in argv]
                self.assertIn('held by "A"', self.refused(*call, actor="B"))
                self.assertEqual((self.row(i)["status"], self.row(i)["assignee"]), ("in_progress", "A"))
                self.w(*call, "--force", actor="B")
                self.assertNotEqual(self.row(i)["status"], "in_progress")
                j = self.new("own")
                self.w("update", j, "--claim", actor="A")
                self.w(*[j if a == "ID" else a for a in argv], actor="A")      # one's own: free
        i = self.new("no change")
        self.w("update", i, "--claim", actor="A")
        self.w("update", i, "--status", "in_progress", actor="B")

    def test_claim_with_force_takes_over(self):
        i = self.new("x")
        self.w("update", i, "--claim", actor="A")
        self.assertIn("already claimed by A", self.refused("update", i, "--claim", actor="B"))
        self.w("update", i, "--claim", "--force", actor="B")
        self.assertEqual((self.row(i)["status"], self.row(i)["assignee"]), ("in_progress", "B"))
        self.w("close", i, actor="B")
        self.assertIn("not claimable", self.refused("update", i, "--claim", "--force", actor="A"))

    def test_a_mistyped_filter_is_named(self):
        self.new("x")
        for verb in ("count", "list"):
            self.assertIn("unknown status 'opne'", self.refused_read(verb, "--status", "opne"))
        for verb in ("count", "list", "ready"):
            code, _, err = self.cli(verb, "--type", "tsk")
            self.assertEqual(code, 0)
            self.assertIn("no issue here has type 'tsk' (types in use: task)", err)
            self.assertEqual(self.cli(verb, "--type", "task")[2], "")
        code, _, err = self.cli("ready", "--claim", "--type", "tsk", "--actor", "A")
        self.assertEqual(code, 1)
        self.assertIn("no issue here has type 'tsk'", err)

    def refused_read(self, *argv):
        code, out, err = self.cli(*argv)
        self.assertEqual((code, out), (2, ""))
        return err

    def test_a_parent_with_an_open_child_is_not_closed(self):
        p = self.new("p")
        kid = self.new("kid", "--parent", p)
        self.assertIn("1 open child issue(s)", self.refused("close", p))
        self.w("close", kid)
        self.w("close", p)

    def test_unclaim(self):
        i = self.new("x")
        self.refused("unclaim", i)
        self.w("update", i, "--claim", actor="A")
        self.refused("unclaim", i, actor="B")
        self.w("unclaim", i, actor="A")
        self.assertEqual((self.row(i)["assignee"], self.row(i)["status"]), (None, "open"))

    def test_metadata_keeps_its_types_and_reaches_the_export(self):
        i = self.new("x")
        self.w("update", i, "--set-metadata", "n=2", "--set-metadata", "b=true",
               "--set-metadata", "s=007", "--set-metadata", 'o={"z":1}')
        self.w("update", i, "--unset-metadata", "b")
        self.refused("update", i, "--set-metadata", "bad")
        want = {"n": 2, "s": "007", "o": '{"z":1}'}
        self.assertEqual(json.loads(self.cli("show", i, "--json")[1])[0]["metadata"], want)
        rows = [json.loads(line) for line in self.cli("export")[1].splitlines()]
        self.assertEqual([r["metadata"] for r in rows if r["id"] == i], [want])

    def test_a_lease_ends_with_its_claim(self):
        i = self.new("x")
        self.w("update", i, "--claim")
        conn = sqlite3.connect(db_path(self.store_dir))      # as an import from bd 1.4 leaves it
        self.addCleanup(conn.close)
        conn.execute("UPDATE issues SET extra = ? WHERE id = ?", (json.dumps(
            {"lease_expires_at": "2099-01-01T00:00:00Z", "heartbeat_at": "2099-01-01T00:00:00Z",
             "kept": 1}), i))
        conn.commit()
        self.w("close", i)
        self.assertEqual(json.loads(self.row(i)["extra"]), {"kept": 1})

    def test_dates(self):
        from cairn.writer import WriteRefused, add_months, parse_when
        self.assertEqual(parse_when("2099-06-01"), local_midnight(2099, 6, 1))
        self.assertEqual(parse_when("2099-06-01T10:00:00Z"), "2099-06-01T10:00:00Z")
        for text in ("+30min", "+1h", "-1d", "+3m", "+1y", "tomorrow"):
            parse_when(text)
        for text in ("someday", "+1q", "+99999999y"):
            with self.assertRaises(WriteRefused):
                parse_when(text)
        self.assertEqual(add_months(datetime(2026, 1, 31), 1), datetime(2026, 3, 3))
        self.assertEqual(add_months(datetime(2026, 11, 5), 14), datetime(2028, 1, 5))

    def test_the_small_verbs(self):
        a, b = self.new("a"), self.new("b", "--parent", self.new("p"))
        self.w("label", "add", a, b, "x,y")
        self.w("label", "remove", a, "y")
        events = self.cli("export", "--events")[1]
        code, _, err = self.cli("label", "add", a, "typo", "z", "--actor", "alice")      # `typo` is read as an id
        self.assertNotEqual(code, 0)
        self.assertIn("comma-separated", err)
        self.assertEqual(self.cli("export", "--events")[1], events)                      # and `a` got no `z`
        self.assertEqual(json.loads(self.cli("label", "list", a, "--json")[1]), ["x"])
        self.assertEqual(json.loads(self.cli("label", "list-all", "--json")[1]),
                         [{"label": "x", "count": 2}, {"label": "y", "count": 1}])
        self.w("assign", a, "joe")
        self.w("priority", a, "0")
        self.w("tag", a, "t")
        self.w("link", a, b)
        self.assertEqual((self.row(a)["assignee"], self.row(a)["priority"]), ("joe", 0))
        self.assertIn(b, self.cli("dep", "list", a)[1])
        up = json.loads(self.cli("dep", "list", b, "--direction", "up", "--json")[1])
        self.assertEqual([x["id"] for x in up], [a])
        self.assertEqual(json.loads(self.cli("children", b.rsplit(".", 1)[0], "--json")[1])[0]["id"],
                         b)
        self.w("close", b)
        self.assertEqual(self.cli("count")[1], "3\n")
        self.assertEqual(self.cli("count", "--status", "closed")[1], "1\n")
        self.assertEqual(json.loads(self.cli("count", "--by-status", "--json")[1])["total"], 3)
        self.assertEqual(self.cli("list", "--assignee", "joe")[1].count(a), 1)
        self.assertEqual(self.cli("list", "--updated-after", "2099-01-01", "--json")[1].strip(), "[]")
        self.refused("list", "--sort", "bogus", code=2)
        self.assertIn("git push", self.refused("dolt", "push", code=2))


class ClaimTest(WritableCase):
    def test_compare_and_swap(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--claim", actor="A")
        row = self.row(issue_id)
        self.assertEqual((row["assignee"], row["status"]), ("A", "in_progress"))
        code, _, err = self.cli("update", issue_id, "--claim", "--actor", "B")
        self.assertEqual(code, 1)
        self.assertIn("already claimed by A", err)
        self.assertEqual(self.row(issue_id)["assignee"], "A")
        self.w("update", issue_id, "--claim", actor="A")                 # same actor: fine
        code, _, err = self.cli("update", issue_id, "--assignee", "B", "--actor", "B")
        self.assertEqual(code, 1)                                        # bd >= 1.3
        self.assertIn('held by "A" (in_progress)', err)
        self.assertEqual(self.row(issue_id)["assignee"], "A")
        self.w("update", issue_id, "--assignee", "B", "--force", actor="B")  # takeover, logged
        self.w("update", issue_id, "--claim", actor="B")
        self.assertEqual(self.row(issue_id)["assignee"], "B")
        changes = [json.loads(e["data"]) for e in self.events(issue_id)
                   if e["kind"] == "field_change" and json.loads(e["data"])["field"] == "assignee"]
        self.assertEqual([(c["old_value"], c["new_value"]) for c in changes],
                         [(None, "A"), ("A", "B")])

    def test_closed_is_not_claimable(self):
        issue_id = self.new("x")
        self.w("close", issue_id)
        code, _, err = self.cli("update", issue_id, "--claim", "--actor", "A")
        self.assertEqual(code, 1)
        self.assertIn("not claimable: status closed", err)

    def test_claim_without_an_actor_is_refused(self):
        issue_id = self.new("x")
        code, _, err = self.cli("update", issue_id, "--claim")
        self.assertEqual(code, 2)
        self.assertIn("needs an actor", err)
        self.assertEqual(self.row(issue_id)["assignee"], None)

    def test_missing_issue(self):
        code, _, err = self.cli("update", "t-nope", "--claim", "--actor", "A")
        self.assertEqual(code, 1)
        self.assertIn("no issue found", err)

    def test_ready_claim_takes_the_first_ready_issue(self):
        first = self.new("urgent", "-p", "0")
        self.new("later", "-p", "3")
        code, out, err = self.cli("ready", "--claim", "--json", "--actor", "A")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)[0]["id"], first)
        self.assertEqual(self.row(first)["assignee"], "A")

    def test_parallel_claims_one_winner(self):
        issue_id = self.new("contended")
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        procs = [subprocess.Popen(
            [sys.executable, "-m", "cairn", "-C", str(self.workspace), "update", issue_id,
             "--claim", "--actor", f"s{i}"], env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, encoding="utf-8") for i in range(8)]
        results = [(p.wait(timeout=60), p.stderr.read()) for p in procs]
        for p in procs:
            p.stdout.close()
            p.stderr.close()
        winners = [i for i, (code, _) in enumerate(results) if code == 0]
        self.assertEqual(len(winners), 1, results)
        for code, err in results:
            self.assertNotIn("locked", err)
            if code != 0:
                self.assertEqual(code, 1, err)
                self.assertIn("already claimed by", err)
        self.assertEqual(self.row(issue_id)["assignee"], f"s{winners[0]}")

    def test_parallel_creates_distinct_ids(self):
        parent = self.new("p")
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        procs = [subprocess.Popen(
            [sys.executable, "-m", "cairn", "-C", str(self.workspace), "create", "--silent",
             "--title", f"c{i}", "--actor", "a", *(["--parent", parent] if i % 2 else [])],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            for i in range(10)]
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err)
            outs.append(out.strip())
        self.assertEqual(len(set(outs)), 10)
        children = sorted(o for o in outs if o.startswith(parent + "."))
        self.assertEqual(sorted(children, key=lambda x: int(x.rsplit(".", 1)[1])),
                         [f"{parent}.{n}" for n in range(1, 6)])


class DependencyTest(WritableCase):
    def test_blocker_hides_and_returns(self):
        issue_id = self.new("work")
        blocker = self.new("blocker")
        self.w("dep", "add", issue_id, blocker)
        self.assertNotIn(issue_id, self.ready())
        self.w("close", blocker)
        self.assertIn(issue_id, self.ready())
        self.assertEqual(self.snap().deps_of[issue_id][0]["created_by"], "alice")

    def test_second_parent_is_refused(self):
        a, b = self.new("a"), self.new("b")
        kid = self.new("kid", "--parent", a)
        code, _, err = self.cli("dep", "add", kid, b, "--type", "parent-child", "--actor", "x")
        self.assertEqual(code, 2)
        self.assertIn("already has a parent", err)

    def test_a_blocks_cycle_is_refused_as_bd_refuses_it(self):
        # bd 1.1.2 and 1.3.0, measured (workspace-7m8.19): exit 1, "adding
        # dependency would create a cycle", through any number of blocks edges.
        a, b, c = self.new("a"), self.new("b"), self.new("c")
        self.w("dep", "add", a, b)
        self.w("dep", "add", b, c)
        code, _, err = self.cli("dep", "add", c, a, "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn("adding dependency would create a cycle", err)
        self.assertIn(f"{c} -> {a} -> {b} -> {c}", err)
        self.assertEqual(len(self.snap().deps), 2)
        self.assertEqual([e["kind"] for e in self.events(c)], ["created"])
        self.assertIn(c, self.ready())

    def test_a_closed_issue_on_the_path_still_closes_the_cycle(self):
        a, b = self.new("a"), self.new("b")
        self.w("dep", "add", a, b)
        self.w("close", b)
        code, _, err = self.cli("dep", "add", b, a, "--actor", "x")
        self.assertEqual(code, 1, err)

    def test_an_epic_cannot_depend_on_its_own_child(self):
        # bd 1.1.2 accepts this (measured) and both are then blocked for good: p by its
        # open blocker k, k through its blocked parent (workspace-lp2r).
        p, k = self.new("p"), self.new("k")
        self.w("dep", "add", k, p, "--type", "parent-child")
        code, _, err = self.cli("dep", "add", p, k, "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn(f"adding dependency would create a cycle: {p} -> {k} -> {p}", err)
        self.assertIn("a blocked parent blocks its children", err)
        self.assertEqual({p, k}, set(self.ready()))
        # at any depth, and from the other side: the child edge that would close it
        g = self.new("g", "--parent", k)
        self.assertEqual(self.cli("dep", "add", p, g, "--actor", "x")[0], 1)
        a, b = self.new("a"), self.new("b")
        self.w("dep", "add", a, b)
        code, _, err = self.cli("dep", "add", b, a, "--type", "parent-child", "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn("a blocked parent blocks its children", err)
        # a child may wait on its parent's sibling, or on its own parent: no cycle
        s = self.new("s", "--parent", p)
        self.w("dep", "add", k, s)
        self.w("dep", "add", g, p)
        self.assertEqual(self.cli("check", "--json")[0], 0)

    def test_a_parent_child_cycle_is_refused(self):
        x, y, z = self.new("x"), self.new("y"), self.new("z")      # workspace-zucd
        self.w("dep", "add", x, y, "--type", "parent-child")
        self.w("dep", "add", y, z, "--type", "parent-child")
        code, _, err = self.cli("dep", "add", z, x, "--type", "parent-child", "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn(f"would create a cycle: {z} -> {x} -> {y} -> {z} (parent-child edges)", err)
        self.assertEqual(len(self.snap().deps), 2)

    def test_check_names_a_cycle_through_parent_edges_already_in_the_store(self):
        # Stores written before 0.8.1, or imported from bd, can hold them.
        p, k, x, y = self.new("p"), self.new("k"), self.new("x"), self.new("y")
        self.w("dep", "add", k, p, "--type", "parent-child")
        self.w("dep", "add", x, y, "--type", "parent-child")
        conn = sqlite3.connect(db_path(self.store_dir))
        self.addCleanup(conn.close)
        with conn:
            conn.executemany(
                "INSERT INTO dependencies(issue_id, depends_on_id, type, created_at, created_by) "
                "VALUES (?, ?, ?, '2026-10-19T00:00:00Z', 'old')",
                [(p, k, "blocks"), (y, x, "parent-child")])
        code, out, _ = self.cli("check", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(sorted(e for e in json.loads(out)["errors"] if "cycle" in e), sorted([
            f"blocks and parent-child cycle: {', '.join(sorted([p, k]))} (a blocked parent "
            "blocks its children: none of them can become ready)",
            f"parent-child cycle: {', '.join(sorted([x, y]))}"]))

    def test_update_status_closed_is_the_same_close(self):
        b, d = self.new("b"), self.new("d")                        # workspace-2abx
        self.w("dep", "add", d, b)
        code, _, err = self.cli("update", d, "--status", "closed", "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn(f"cannot close {d}: blocked by open issues [{b}]", err)
        self.assertIn("(use --force to override)", err)
        self.assertEqual(self.row(d)["status"], "open")
        self.w("update", b, "--status", "closed")
        row = self.row(b)
        self.assertEqual((row["status"], row["close_reason"]), ("closed", "Closed"))
        self.assertTrue(row["closed_at"])
        status = [d for d in (json.loads(e["data"]) for e in self.events(b))
                  if d.get("field") == "status"]
        self.assertEqual(status[-1]["reason"], "Closed")
        # a closed issue is left as it is, as `close` leaves it
        before, events = dict(self.row(b)), len(self.events(b))
        self.w("update", b, "--status", "closed")
        self.assertEqual(dict(self.row(b)), before)
        self.assertEqual(len(self.events(b)), events)
        self.w("update", d, "--status", "closed")                 # the blocker is closed now

    def test_related_and_discovered_from_never_make_a_cycle(self):
        # bd accepts each of these (measured): only edges an issue waits along count.
        x, y = self.new("x"), self.new("y")
        self.w("dep", "add", x, y)
        self.w("dep", "add", y, x, "--type", "related")
        self.w("dep", "add", y, x, "--type", "discovered-from")
        code, out, _ = self.cli("check", "--json")
        self.assertEqual(code, 0, out)

    def test_check_names_a_blocks_cycle_already_in_the_store(self):
        # A store written before dep add refused cycles can hold one.
        a, b, c, d = self.new("a"), self.new("b"), self.new("c"), self.new("d")
        self.w("dep", "add", a, b)
        self.w("dep", "add", b, c)
        self.w("dep", "add", d, a)
        conn = sqlite3.connect(db_path(self.store_dir))      # a writable connection
        self.addCleanup(conn.close)
        with conn:
            conn.execute("INSERT INTO dependencies(issue_id, depends_on_id, type, created_at, "
                         "created_by) VALUES (?, ?, 'blocks', '2026-10-19T00:00:00Z', 'old')",
                         (c, a))
        code, out, _ = self.cli("check", "--json")
        self.assertEqual(code, 1)
        cycles = [e for e in json.loads(out)["errors"] if e.startswith("blocks cycle")]
        self.assertEqual(cycles, [f"blocks cycle: {', '.join(sorted([a, b, c]))} "
                                  "(none of them can become ready)"])

    def test_dep_remove_takes_every_type(self):
        a, b = self.new("a"), self.new("b")
        self.w("dep", "add", a, b)
        self.w("dep", "add", a, b, "--type", "related")
        self.w("dep", "rm", a, b)
        self.assertNotIn(a, self.snap().deps_of)

    def test_self_and_unknown(self):
        a = self.new("a")
        for argv, want in ((["dep", "add", a, a], 2), (["dep", "add", a, "t-nope"], 1),
                           (["dep", "add", a, a, "--type", "frobs"], 2)):
            code, _, _ = self.cli(*argv, "--actor", "x")
            self.assertEqual(code, want, argv)

    def test_delete_removes_edges_both_ways(self):
        a, b, c = self.new("a"), self.new("b"), self.new("c")
        self.w("dep", "add", a, b)
        self.w("dep", "add", b, c)
        out = self.w("delete", b, "--force")
        self.assertIn("removed 2", out)
        snap = self.snap()
        self.assertNotIn(b, snap.issues)
        self.assertEqual(snap.deps, [])

    def test_delete_needs_force(self):
        a = self.new("a")
        code, _, _ = self.cli("delete", a, "--actor", "x")
        self.assertEqual(code, 2)
        self.assertIn(a, self.snap().issues)


class ConfirmationTest(WritableCase):
    def test_lines_name_the_issue_by_title(self):
        a, b = self.new("first"), self.new("second")
        self.assertEqual(self.w("update", a, "--notes", "x"), f"✓ Updated issue: {a} — first")
        self.assertEqual(self.w("note", a, "hi"), f"✓ Note added to {a} — first")
        self.assertEqual(self.w("close", a, b, "-r", "done"),
                         f"✓ Closed {a} — first: done\n✓ Closed {b} — second: done")
        self.assertEqual(self.w("reopen", a), f"✓ Reopened {a} — first")
        self.assertEqual(self.w("close", a, "-q"), "")

    def test_a_write_builds_no_snapshot_unless_json_asks_for_one(self):
        # At 30k issues a snapshot cost a close ten times its own work (workspace-7m8.24).
        a = self.new("first")
        with mock.patch("cairn.cli.Snapshot", side_effect=AssertionError("snapshot built")):
            self.w("update", a, "--notes", "x")
            self.w("note", a, "hi")
            self.w("close", a)
            self.w("reopen", a)
        _, out, _ = self.cli("update", a, "--notes", "y", "--force", "--json",
                              "--actor", "alice")
        self.assertEqual(json.loads(out)[0]["notes"], "y")

    def test_suggest_next_lists_only_what_the_close_made_ready(self):
        blocker = self.new("blocker")
        work = self.new("work")
        epic = self.new("epic", "-t", "epic")
        kid = self.new("kid", "--parent", epic)
        already = self.new("already ready")
        self.w("dep", "add", work, blocker)
        self.w("dep", "add", epic, blocker)
        out = self.w("close", blocker, "--suggest-next").splitlines()
        self.assertEqual(out[0], f"✓ Closed {blocker} — blocker: Closed")
        surfaced = sorted(line.split()[3] for line in out[1:])
        self.assertTrue(all(line.startswith("  now ready: ○ ") for line in out[1:]), out)
        self.assertEqual(surfaced, sorted([work, epic, kid]))
        self.assertNotIn(already, surfaced)


class MemoryTest(WritableCase):
    def mem(self):
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        return conn

    def test_remember_update_forget_and_edges(self):
        issue_id = self.new("x")
        self.w("remember", "--key", "mem-one", f"see [[mem-two]] and [[{issue_id}]]")
        conn = self.mem()
        self.assertEqual(sorted(tuple(r) for r in conn.execute(
            "SELECT source_key, target, target_kind FROM memory_edges")),
            [("mem-one", "mem-two", "memory"), ("mem-one", issue_id, "issue")])
        out = self.w("remember", "--key", "mem-one", "supersedes::[[mem-three]]")
        self.assertTrue(out.startswith("Updated [mem-one]"))
        conn = self.mem()
        self.assertEqual([tuple(r) for r in conn.execute(
            "SELECT source_key, target, relation FROM memory_edges")],
            [("mem-one", "mem-three", "supersedes")])
        self.w("forget", "mem-one")
        conn = self.mem()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_edges").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT key FROM memory_tombstones").fetchone()[0], "mem-one")
        kinds = [r[0] for r in conn.execute(
            "SELECT kind FROM events WHERE memory_key = 'mem-one' ORDER BY rowid")]
        self.assertEqual(kinds, ["memory_set", "memory_set", "memory_deleted"])

    def test_memory_events_carry_the_body_they_replaced(self):
        import json
        self.w("remember", "--key", "mem-v", "first body")
        self.w("remember", "--key", "mem-v", "first body")      # same body: nothing replaced
        self.w("remember", "--key", "mem-v", "second body")
        self.w("forget", "mem-v")
        conn = self.mem()
        rows = [(r[0], json.loads(r[1])) for r in conn.execute(
            "SELECT kind, data FROM events WHERE memory_key = 'mem-v' ORDER BY rowid")]
        self.assertEqual([k for k, _ in rows],
                         ["memory_set", "memory_set", "memory_set", "memory_deleted"])
        self.assertIsNone(rows[0][1]["old_value"], "a new key replaced nothing")
        self.assertIsNone(rows[1][1]["old_value"], "the same body again replaced nothing")
        self.assertEqual(rows[1][1]["old_hash"], rows[1][1]["new_hash"])
        self.assertEqual(rows[2][1]["old_value"], "first body")
        self.assertEqual(rows[3][1]["old_value"], "second body")
        # The tracked export carries them: a fresh checkout gets every version back.
        code, out, err = self.cli("export", "--events")
        self.assertEqual(code, 0, err)
        exported = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([e["data"].get("old_value") for e in exported
                          if e.get("memory_key") == "mem-v"],
                         [None, None, "first body", "second body"])

    def test_remember_without_key_is_refused(self):
        code, _, err = self.cli("remember", "body", "--actor", "x")
        self.assertEqual(code, 2)
        self.assertIn("--key", err)

    def test_forget_missing(self):
        code, _, _ = self.cli("forget", "nope", "--actor", "x")
        self.assertEqual(code, 1)


class AdmissionTest(WritableCase):
    """remember carries bd-memgraph's evolve (workspace-7m8.20)."""
    BODY = ("sov2 scale runs: cairn ready latency stays under one second at thirty "
            "thousand issues while bd times out under eight workers; the claim storm "
            "has one winner, exports stay identical, and the rebuild reissues no id")

    def test_a_near_duplicate_of_another_key_is_refused_and_names_it(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        code, _, err = self.cli("remember", "--key", "scale-again", self.BODY + " today",
                                "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn("near-duplicate of memory 'scale-results'", err)
        self.assertIn("cairn recall scale-results", err)
        code, _, _ = self.cli("recall", "scale-again")
        self.assertEqual(code, 1)

    def test_a_short_near_duplicate_is_stored_with_the_advice(self):
        # Under MIN_WORDS_TO_REFUSE the score is mostly the floor: advice, not a refusal.
        self.w("remember", "--key", "scale-results", self.BODY)
        code, _, err = self.cli("remember", "--key", "scale-short",
                                "cairn ready latency at thirty thousand issues", "--actor", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("nearly duplicates memory 'scale-results'", err)
        self.assertIn("cairn recall scale-results", err)

    def test_force_stores_it_anyway(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        self.w("remember", "--key", "scale-again", self.BODY, "--force")
        _, out, _ = self.cli("recall", "scale-again")
        self.assertEqual(out.strip(), self.BODY)

    def test_rewriting_the_same_key_is_an_update_not_a_duplicate(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        out = self.w("remember", "--key", "scale-results", self.BODY + " (checked twice)")
        self.assertIn("Updated [scale-results]", out)

    def test_a_body_that_supersedes_the_key_it_resembles_is_admitted(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        self.w("remember", "--key", "scale-results-v2",
               self.BODY + " supersedes::[[scale-results]]")

    def test_a_related_body_without_links_gets_the_keys_to_link(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        draft = ("agent sessions on sov2 measured ready latency against a budget of two "
                 "seconds per verb, reported in the evaluation")
        code, _, err = self.cli("remember", "--key", "latency-note", draft, "--actor", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("[[scale-results]]", err)
        code, _, err = self.cli("remember", "--key", "latency-note",
                                draft + " see [[scale-results]]", "--actor", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(err.strip(), "")

    def test_a_standalone_body_says_nothing(self):
        self.w("remember", "--key", "scale-results", self.BODY)
        code, _, err = self.cli("remember", "--key", "tea", "green tea steeps two minutes",
                                "--actor", "x")
        self.assertEqual((code, err.strip()), (0, ""))


class TransactionTest(WritableCase):
    def test_a_failing_write_leaves_neither_change_nor_event(self):
        from cairn.store import open_writable
        from cairn.writer import Writer
        issue_id = self.new("x")
        conn = open_writable(db_path(self.store_dir))
        self.addCleanup(conn.close)
        writer = Writer(conn, actor="a")
        conn.execute("CREATE TRIGGER boom BEFORE INSERT ON events "
                     "WHEN NEW.kind = 'field_change' BEGIN SELECT RAISE(ABORT, 'boom'); END")
        with self.assertRaises(Exception):
            writer.update(issue_id, title="changed")
        self.assertEqual(self.row(issue_id)["title"], "x")

    def test_set_refuses_a_column_name_outside_the_schema(self):
        from cairn.store import open_writable
        from cairn.writer import Writer
        issue_id = self.new("x")
        conn = open_writable(db_path(self.store_dir))
        self.addCleanup(conn.close)
        writer = Writer(conn, actor="a")
        for bad in ("title = 'pwned', status", "id"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                with writer.transaction() as now:
                    writer._set(now, writer._issue(issue_id), {bad: "v"})
        self.assertEqual((self.row(issue_id)["title"], issue_id), ("x", self.row(issue_id)["id"]))
        self.assertEqual([e["kind"] for e in self.events(issue_id)], ["created"])

    def test_events_stay_append_only(self):
        import sqlite3
        from cairn.store import open_writable
        issue_id = self.new("x")
        conn = open_writable(db_path(self.store_dir))
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM events WHERE issue_id = ?", (issue_id,))
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("UPDATE events SET data = '{}' WHERE issue_id = ?", (issue_id,))

    def test_writable_store_is_in_wal_mode(self):
        self.new("x")
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")


class ReviewFindingsTest(WritableCase):
    """Defects found by the 2026-10-15 peer review (grok + agy) of f86445c."""

    def count_events(self) -> int:
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def test_shadow_sync_and_import_refuse_to_replace_a_writable_store(self):
        keep = self.new("keep me")
        export = self.workspace / "x.jsonl"
        export.write_text(json.dumps({"_type": "issue", "id": "t-new", "title": "n",
                                      "status": "open", "priority": 2, "issue_type": "task",
                                      "created_at": "2026-01-01T00:00:00Z",
                                      "updated_at": "2026-01-01T00:00:00Z"}) + "\n", encoding="utf-8")
        code, _, err = self.cli("import", str(export))
        self.assertEqual(code, 2)
        self.assertIn("writable cairn store", err)
        from cairn.importer import build_store
        from cairn.store import StoreError
        with self.assertRaises(StoreError):
            build_store(db_path(self.store_dir), export)     # the path shadow sync takes
        self.assertIn(keep, self.snap().issues)

    def test_defer_is_validated_before_anything_is_written(self):
        code, _, err = self.cli("create", "--title", "x", "--defer", "next-friday", "--actor", "a")
        self.assertEqual(code, 2, err)
        self.assertEqual(self.snap().issues, {})
        issue_id = self.new("y")
        before = self.count_events()
        code, _, _ = self.cli("update", issue_id, "--title", "z", "--defer", "soon", "--actor", "a")
        self.assertEqual(code, 2)
        self.assertEqual((self.row(issue_id)["title"], self.count_events()), ("y", before))

    def test_relative_defer_dates(self):
        issue_id = self.new("x", "--defer", "+30d")
        row = self.row(issue_id)
        self.assertEqual(row["status"], "deferred")
        self.assertRegex(row["defer_until"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        for when in ("+2w", "+3h", "tomorrow", "2027-02-03"):
            self.w("defer", issue_id, "--until", when)

    def test_closing_a_closed_issue_changes_nothing(self):
        issue_id = self.new("x")
        self.w("close", issue_id, "--reason", "one")
        before, closed_at = self.count_events(), self.row(issue_id)["closed_at"]
        out = self.w("close", issue_id, "--reason", "two")
        self.assertIn("already closed", out)
        row = self.row(issue_id)
        self.assertEqual((row["close_reason"], row["closed_at"], self.count_events()),
                         ("one", closed_at, before))

    def test_close_with_an_open_blocker_needs_force(self):
        work, blocker = self.new("work"), self.new("blocker")
        self.w("dep", "add", work, blocker)
        code, _, err = self.cli("close", work, "--actor", "a")
        self.assertEqual(code, 1)
        self.assertIn(f"blocked by open issues [{blocker}]", err)
        self.assertEqual(self.row(work)["status"], "open")
        self.w("close", work, "--force")
        self.assertEqual(self.row(work)["status"], "closed")

    def test_a_deferred_issue_is_not_claimable(self):
        issue_id = self.new("x", "--defer", "+1w")
        code, _, err = self.cli("update", issue_id, "--claim", "--actor", "A")
        self.assertEqual(code, 1)
        self.assertIn("not claimable: status deferred", err)

    def test_every_column_change_has_an_event(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--claim", actor="A")
        self.w("close", issue_id, "--reason", "r", actor="A")
        fields = {json.loads(e["data"])["field"] for e in self.events(issue_id)
                  if e["kind"] == "field_change"}
        self.assertTrue({"assignee", "status", "started_at", "closed_at", "close_reason"} <= fields,
                        fields)

    def test_reclaim_by_the_holder_writes_nothing(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--claim", actor="A")
        before = self.count_events()
        self.w("update", issue_id, "--claim", actor="A")
        self.assertEqual(self.count_events(), before)

    def test_delete_records_survivors_and_the_whole_record(self):
        a, b = self.new("a"), self.new("b", "-l", "keep")
        self.w("dep", "add", a, b)
        self.w("comment", b, "a comment")
        self.w("delete", b, "--force")
        lost = [json.loads(e["data"]) for e in self.events(a) if e["kind"] == "dependency_removed"]
        self.assertEqual(lost, [{"depends_on_id": b, "type": "blocks", "reason": "target deleted"}])
        gone = [json.loads(e["data"]) for e in self.events(b) if e["kind"] == "deleted"][0]
        self.assertEqual((gone["issue"]["title"], gone["labels"], gone["comments"][0]["text"]),
                         ("b", ["keep"], "a comment"))

    def test_an_explicit_child_shaped_id_moves_the_counter(self):
        parent = self.new("p")
        self.new("explicit", "--id", f"{parent}.5")
        self.assertEqual(self.new("next", "--parent", parent), f"{parent}.6")

    def test_ready_claim_uses_the_ready_filters(self):
        self.new("urgent", "-p", "0")
        low = self.new("low", "-p", "3")
        code, out, err = self.cli("ready", "--claim", "-p", "3", "--json", "--actor", "A")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)[0]["id"], low)

    def test_ready_claim_with_everything_held_elsewhere(self):
        issue_id = self.new("x")
        self.w("update", issue_id, "--assignee", "B")
        code, out, _ = self.cli("ready", "--claim", "--json", "--actor", "A")
        self.assertEqual((code, json.loads(out)), (1, []))

    def test_issue_prefixes_from_the_environment_apply_to_writes(self):
        os.environ["CAIRN_ISSUE_PREFIXES"] = "other"
        self.addCleanup(os.environ.pop, "CAIRN_ISSUE_PREFIXES", None)
        self.w("remember", "--key", "mem-one", "see [[other-abc]]")
        conn = open_db(db_path(self.store_dir))
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT target_kind FROM memory_edges").fetchone()[0], "issue")

    def test_json_on_every_write(self):
        a, b = self.new("a"), self.new("b")
        for argv in (["dep", "add", a, b], ["dep", "rm", a, b],
                     ["remember", "--key", "mem-one", "v"],
                     ["verify", "mem-one"], ["forget", "mem-one"],
                     ["delete", b, "--force"]):
            code, out, err = self.cli("--json", *argv, "--actor", "x")
            self.assertEqual(code, 0, f"{argv}: {err}")
            json.loads(out)
