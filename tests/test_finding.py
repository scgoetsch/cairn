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
        self.conn.close()                                   # Windows will not replace an open file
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


class CloseReminderTest(WritableCase):
    """0.12.0: closing an issue names the memories that may have been about it."""

    def setUp(self) -> None:
        super().setUp()
        self.a, self.b = self.new("first"), self.new("second")
        self.w("remember", "--key", "seam", f"The payload is too long and gets cut; tracked in {self.a}.")
        self.w("remember", "--key", "other", "nothing to do with it")
        self.age()

    def age(self) -> None:
        conn = sqlite3.connect(db_path(self.store_dir))
        conn.execute("UPDATE memories SET updated_at = '2026-01-01T00:00:00Z', "
                     "created_at = '2026-01-01T00:00:00Z'")
        conn.commit()
        conn.close()

    def run_cli(self, *argv: str):
        code, out, err = self.cli(*argv, "--actor", "x")
        self.assertEqual(code, 0, err)
        return out, err

    def test_close_names_the_memory_with_its_words(self):
        out, err = self.run_cli("close", self.a)
        self.assertNotIn("seam", out)                       # stdout stays what bd prints
        self.assertIn("still true", err)
        self.assertIn(f"seam ({self.a}): ", err)
        self.assertIn("gets cut; tracked in", err)
        self.assertLess(err.index("cairn remember --key KEY"), err.index("cairn verify KEY"))
        self.assertNotIn("other", err)

    def test_update_to_closed_counts_and_other_updates_do_not(self):
        self.assertNotIn("⌛", self.run_cli("update", self.a, "--priority", "1")[1])
        self.assertIn("seam", self.run_cli("update", self.a, "--status", "closed")[1])

    def test_silent_when_nothing_names_it_or_the_memory_is_fresh(self):
        self.assertNotIn("⌛", self.run_cli("close", self.b)[1])
        self.w("verify", "seam")
        self.assertNotIn("⌛", self.run_cli("close", self.a)[1])

    def test_a_longer_id_is_not_this_issue(self):
        self.w("remember", "--key", "child", f"about {self.b}.7 and x{self.b}")
        self.age()
        self.assertNotIn("⌛", self.run_cli("close", self.b)[1])

    def test_a_memory_naming_two_closed_issues_is_listed_once_and_json_is_clean(self):
        self.w("remember", "--key", "both", f"waits for {self.a} and {self.b}")
        self.age()
        out, err = self.run_cli("close", self.a, self.b, "--json")
        self.assertEqual(len(json.loads(out)), 2)
        self.assertEqual(err.count("both ("), 1)

    def test_a_much_named_issue_is_capped_and_says_so(self):
        for n in range(8):
            self.w("remember", "--key", f"note-{n}", f"lesson number {n} {'word' * (n + 1)} from {self.b}",
                   "--force")
        self.age()
        err = self.run_cli("close", self.b)[1]
        self.assertEqual(err.count("    note-"), 5)
        self.assertIn("3 more", err)
        self.assertIn("check --stale", err)
