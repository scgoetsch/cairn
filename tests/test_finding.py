"""0.11.0: search follows the memory links, and a memory can be verified."""

from __future__ import annotations

import json
import sqlite3

from cairn import search as searchmod
from cairn.store import db_path

from .helpers import StoreCase, issue, memory
from .test_sync import SyncCase
from .test_writer import WritableCase


class LinkedSearchTest(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.conn, _ = self.build([
            memory("mount-drops", "the cluster mount drops overnight; see [[keepalive-recipe]]"),
            memory("keepalive-recipe", "set ServerAliveInterval and restart autofs"),
            memory("uses-the-recipe", "a laptop note, refines::[[keepalive-recipe]] [[gone-key]]"),
            memory("tea", "green tea steeps two minutes"),
            issue("t-1", title="cluster mount drops")])

    def ids(self, *words: str, **kw):
        return [(r["id"], r["via"]) for r in searchmod.search(self.conn, " ".join(words), **kw)]

    def test_a_memory_linked_from_a_hit_is_found_and_says_why(self):
        self.assertEqual(self.ids("mount", "drops", kinds=("memory",)),
                         [("mount-drops", None), ("keepalive-recipe", "mount-drops")])

    def test_links_are_followed_from_either_end_and_one_hop(self):
        found = self.ids("autofs", kinds=("memory",))
        self.assertEqual(found[0], ("keepalive-recipe", None))
        self.assertEqual({k for k, _ in found[1:]}, {"mount-drops", "uses-the-recipe"})
        self.assertNotIn("uses-the-recipe", dict(self.ids("overnight", kinds=("memory",))))

    def test_missing_targets_issues_only_and_the_limit(self):
        self.assertNotIn("gone-key", dict(self.ids("laptop", kinds=("memory",))))
        self.assertEqual(self.ids("mount", "drops", kinds=("issue",)), [("t-1", None)])
        self.assertEqual(len(self.ids("mount", "drops", limit=2)), 2)
        self.assertEqual(self.ids("mount", "drops", kinds=("memory",), linked=False),
                         [("mount-drops", None)])

    def test_the_best_match_by_text_stays_first(self):
        hits = [memory(f"hit-{n}", f"zebra {'stripes ' * (n + 1)} [[hub-note]]") for n in range(5)]
        conn, _ = self.build([*hits, memory("hub-note", "one zebra among a great many other words here")])
        plain = searchmod.search(conn, "zebra stripes", kinds=("memory",), linked=False)
        found = searchmod.search(conn, "zebra stripes", kinds=("memory",))
        self.assertEqual(found[0]["id"], plain[0]["id"])
        self.assertEqual((plain[-1]["id"], found[1]["id"]), ("hub-note", "hub-note"))

    def test_text_says_linked_from(self):
        _, out, _ = self.cli("search", "mount", "drops", "--memories")
        self.assertIn("  memory keepalive-recipe  (linked with mount-drops)", out)
        self.assertIn("set ServerAliveInterval", out)


class VerifyTest(WritableCase):
    def setUp(self) -> None:
        super().setUp()
        self.issue = self.new("a task")
        self.w("remember", "--key", "waits", f"pending until {self.issue} lands")
        self.w("close", self.issue)
        self.sql("UPDATE memories SET updated_at = '2026-01-01T00:00:00Z', "
                 "created_at = '2026-01-01T00:00:00Z'")

    def sql(self, statement: str) -> None:
        conn = sqlite3.connect(db_path(self.store_dir))
        conn.execute(statement)
        conn.commit()
        conn.close()

    def stale(self):
        return json.loads(self.cli("check", "--stale", "--json")[1])["stale"]

    def test_recall_warns_and_verify_settles_it(self):
        code, out, err = self.cli("recall", "waits")
        self.assertEqual((code, out), (0, f"pending until {self.issue} lands\n"))
        self.assertIn(f"names {self.issue}, closed", err)
        self.assertIn("cairn verify waits", err)
        self.assertEqual(len(self.stale()), 1)
        self.assertIn("Verified [waits]", self.w("verify", "waits", "--note", "still the plan"))
        self.assertEqual(self.stale(), [])
        self.assertNotIn("⌛", self.cli("recall", "waits")[2])
        history = json.loads(self.cli("history", "--memory", "waits", "--json")[1])
        self.assertEqual((history[-1]["kind"], history[-1]["data"]["note"]),
                         ("memory_verified", "still the plan"))

    def test_a_change_after_the_verification_is_flagged_again(self):
        self.w("verify", "waits")
        self.assertEqual(self.stale(), [])
        self.sql("UPDATE issues SET closed_at = '2999-01-01T00:00:00Z'")      # closed once more, later
        found = self.stale()
        self.assertEqual(len(found), 1)
        self.assertIn("after the memory was last verified (", found[0]["message"])

    def test_json_recall_and_an_unknown_key(self):
        code, _, err = self.cli("recall", "waits", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("⌛", err)
        self.assertEqual(self.cli("verify", "nope", "--actor", "x")[0], 1)


class VerifySurvivesTest(SyncCase):
    def test_a_rebuilt_clone_keeps_the_verification(self):
        self.w(self.a, "remember", "--key", "fact", "a fact")
        self.w(self.a, "verify", "fact")
        self.refresh(self.a)
        self.push(self.a, self.b)
        code, _, err = self.cli("sync", cwd=self.b)
        self.assertEqual(code, 0, err)
        _, out, _ = self.cli("history", "--memory", "fact", "--json", cwd=self.b)
        self.assertEqual([e["kind"] for e in json.loads(out)], ["memory_set", "memory_verified"])
