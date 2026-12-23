"""Defects in the memory-link code found by review on 2026-12-22 (fixed in 0.10.1): a walk that lost
memories, links `check` passed in silence, a refusal over three shared words, a date not yet come."""

from __future__ import annotations

import datetime
import json
import random
import sqlite3
from collections import defaultdict

from cairn import links, memgraph
from cairn.store import db_path

from .helpers import StoreCase, issue, memory
from .test_writer import WritableCase


class WalkTest(StoreCase):
    def test_a_memory_reached_first_by_a_longer_path_keeps_its_depth(self):
        self.build([memory("aaa", "[[bbb]] [[ccc]]"), memory("bbb", "[[ccc]]"),
                    memory("ccc", "[[ddd]]"), memory("ddd", "[[eee]]"), memory("eee", "leaf")])
        _, out, _ = self.cli("related", "aaa", "--depth", "3", "--json")
        self.assertIn(("eee", 3), {(i["key"], i["level"]) for i in json.loads(out)})
        _, out, _ = self.cli("related", "eee", "--depth", "3", "--json")
        self.assertIn(("aaa", 3), {(i["key"], i["level"]) for i in json.loads(out)})

    def test_every_memory_within_depth_is_listed_at_its_distance(self):
        rng = random.Random(7)
        names = [f"m{n:03d}" for n in range(40)]
        bodies = {n: " ".join(f"[[{t}]]" for t in rng.sample(names, 2) if t != n) for n in names}
        conn, _ = self.build([memory(k, v) for k, v in bodies.items()])
        out, inn = defaultdict(set), defaultdict(set)
        for source, _, target, _ in links.parse_edges(bodies)[0]:
            out[source].add(target)
            inn[target].add(source)
        for start in names:
            for depth in (1, 2, 3, 4):
                items = memgraph.related(conn, start, depth)
                for direction, hops in (("out", out), ("in", inn)):
                    want, frontier = {start: 0}, {start}
                    for level in range(1, depth + 1):
                        frontier = {t for f in frontier for t in hops[f]} - set(want)
                        want.update((t, level) for t in frontier)
                    del want[start]
                    got = {}
                    for i in items:
                        if i["direction"] == direction and i["key"] != start:
                            got[i["key"]] = min(i["level"], got.get(i["key"], 99))
                    self.assertEqual(got, want, (start, depth, direction))


class CheckTest(WritableCase):
    def check(self):
        code, out, _ = self.cli("check", "--json")
        return code, json.loads(out)

    def test_a_deleted_memory_named_like_an_issue_is_a_dangling_link(self):
        self.w("remember", "--key", "t-guide", "guide")
        self.w("remember", "--key", "note", "see [[t-guide]]")
        self.w("remember", "--key", "newer", "supersedes::[[t-guide]]")
        self.w("forget", "t-guide")
        code, result = self.check()
        self.assertEqual(code, 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("dangling link: memory note -related-> t-guide (deleted ", result["errors"][0])
        self.assertIn("lineage: memory newer -supersedes-> t-guide", result["notes"][0])

    def test_a_link_one_slip_from_a_memory_key_is_a_warning(self):
        self.w("remember", "--key", "t-handbook", "guide")
        self.w("remember", "--key", "note", "see [[t-handbok]] and [[t-404]]")
        code, result = self.check()
        self.assertEqual((code, result["errors"]), (0, []))
        self.assertEqual(result["warnings"], ["memory note links to t-handbok, which is neither an "
                                              "issue nor a memory here; did you mean t-handbook?"])
        self.assertEqual(result["notes"],
                         ["memory note refers to issue t-404, which is not in this store"])

    def test_an_unknown_relation_is_reported_on_write_and_by_check(self):
        self.w("remember", "--key", "old", "fact")
        code, _, err = self.cli("remember", "--key", "new", "supercedes::[[old]] new fact",
                                "--actor", "x")
        self.assertEqual(code, 0)
        self.assertIn("unknown link type 'supercedes::' on [[old]]", err)
        code, result = self.check()
        self.assertEqual(code, 0)
        self.assertEqual(result["warnings"], ["memory new: unknown link type 'supercedes::' on "
                                              "[[old]] (stored as related)"])

    def test_a_contradiction_is_a_warning_until_one_side_is_superseded(self):
        self.w("remember", "--key", "one", "claim A")
        self.w("remember", "--key", "two", "contradicts::[[one]] claim B")
        said = "unresolved contradiction: one <-> two (one should supersede the other)"
        self.assertEqual(self.check()[1]["warnings"], [said])
        self.w("remember", "--key", "one", "contradicts::[[two]] claim A")
        self.assertEqual(self.check()[1]["warnings"], [said])        # one pair, one warning
        self.w("remember", "--key", "three", "supersedes::[[one]] settled")
        self.assertEqual(self.check()[1]["warnings"],
                         ["unswept supersedes: three supersedes one, which is still stored"])


class ImportTest(StoreCase):
    def test_an_import_knows_the_deleted_keys_too(self):
        ledger = self.workspace / "ledger.json"
        ledger.write_text(json.dumps(
            {"t-guide": {"first_seen": "2026-08-09", "deleted_at": "2026-09-30"}}), encoding="utf-8")
        self.build([memory("note", "see [[t-guide]]"), issue("t-1")], ledger_path=ledger)
        code, out, _ = self.cli("check", "--json")
        self.assertEqual((code, json.loads(out)["errors"]),
                         (1, ["dangling link: memory note -related-> t-guide (deleted 2026-09-30)"]))


class ShortStoredMemoryTest(WritableCase):
    LONG = ("the nightly backup job copies every laboratory folder onto a remote server, verifies "
            "checksums, rotates archives weekly and emails operators; sqlite files in wal mode need "
            "special handling")

    def test_a_tiny_memory_does_not_refuse_a_long_one(self):
        self.w("remember", "--key", "tip", "sqlite wal mode")
        code, _, err = self.cli("remember", "--key", "backup-job", self.LONG, "--actor", "x")
        self.assertEqual(code, 0, err)
        self.assertIn("nearly duplicates memory 'tip'", err)

    def test_a_tiny_memory_does_not_hide_a_real_duplicate(self):
        self.w("remember", "--key", "backup-job", self.LONG)
        self.w("remember", "--key", "tip", "sqlite wal mode")
        self.w("remember", "--key", "archives", "sqlite wal mode backup nightly job")   # 1.0, first
        code, _, err = self.cli("remember", "--key", "backup-again", self.LONG + " today",
                                "--actor", "x")
        self.assertEqual(code, 1)
        self.assertIn("near-duplicate of memory 'backup-job'", err)


class FutureDateTest(WritableCase):
    def test_a_date_not_yet_come_does_not_date_a_memory(self):
        self.w("remember", "--key", "cert", "written 2026-01-01, the certificate expires 2029-06-01")
        self.w("remember", "--key", "deadline", "due 2029-06-01")
        conn = sqlite3.connect(db_path(self.store_dir))
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("UPDATE memories SET updated_at = NULL")
        by_key = {r["key"]: r for r in memgraph.rank(conn, datetime.date(2026, 11, 8))}
        self.assertEqual(by_key["cert"]["age_days"], 311)
        self.assertEqual(by_key["deadline"]["recency"], memgraph.UNDATED_RECENCY)
        later = {r["key"]: r for r in memgraph.rank(conn, datetime.date(2029, 6, 2))}
        self.assertEqual(later["cert"]["age_days"], 1)               # it dates it once it has come

    def test_the_present_month_counts_before_its_fifteenth(self):
        today = datetime.date(2026, 11, 8)
        self.assertEqual(memgraph.latest_date("since 2026-11", today), today)
        self.assertEqual(memgraph.latest_date("since 2026-10", today), datetime.date(2026, 10, 15))
        self.assertIsNone(memgraph.latest_date("by 2026-12", today))
