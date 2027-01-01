"""`show` names the memories that cite the issue; `check --links` lists likely missing links."""

from __future__ import annotations

import json

from .helpers import StoreCase, issue, memory

WORDS = "quokka telescope harmonica gearbox"


class CitedByTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.build([issue("t-a1"), issue("t-a1.2"), issue("t-a10"), issue("t-zz"),
                    memory("bare", "learned in t-a1."), memory("linked", "justified-by::[[t-a1]]"),
                    memory("child", "only t-a1.2 here"), memory("longer", "only t-a10 and xt-a1 and t-a1-b")])

    def cited(self, issue_id):
        code, out, err = self.cli("show", issue_id, "--json")
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)[0].get("cited_by")

    def test_bare_ids_and_links_count_and_lookalikes_do_not(self):
        self.assertEqual(self.cited("t-a1"), ["bare", "linked"])
        self.assertEqual(self.cited("t-a1.2"), ["child"])
        self.assertEqual(self.cited("t-a10"), ["longer"])

    def test_text_lists_the_keys_and_an_uncited_issue_says_nothing(self):
        _, out, _ = self.cli("show", "t-a1")
        self.assertIn("MEMORIES THAT NAME THIS ISSUE (cairn recall KEY)\n  bare\n  linked\n", out)
        _, out, _ = self.cli("show", "t-zz")
        self.assertNotIn("MEMORIES", out)
        self.assertIsNone(self.cited("t-zz"))


class LinkCandidatesTest(StoreCase):
    def candidates(self, *memories):
        self.build([issue("t-a1"), *memories])
        code, out, _ = self.cli("check", "--links", "--json")
        self.assertEqual(code, 0)
        return [(c["why"], c["a"], c["b"]) for c in json.loads(out)["link_candidates"]]

    FILL = [memory(f"fill-{n}", f"filler{n} padding{n} nothing{n}") for n in range(6)]

    def test_shared_rare_words_suggest_a_link(self):
        self.assertEqual(self.candidates(memory("one-a", WORDS), memory("two-b", WORDS + " more"), *self.FILL),
                         [("similar", "one-a", "two-b")])

    def test_a_link_in_either_direction_settles_the_pair(self):
        self.assertEqual(self.candidates(memory("one-a", WORDS), memory("two-b", WORDS + " [[one-a]]"),
                                         *self.FILL), [])

    def test_a_key_named_without_brackets_comes_first(self):
        got = self.candidates(memory("one-a", "see two-b for it"), memory("two-b", "other"),
                              memory("red", WORDS), memory("blue", WORDS), *self.FILL)
        self.assertEqual(got, [("named", "one-a", "two-b"), ("similar", "blue", "red")])

    def test_unrelated_or_few_memories_give_nothing(self):
        self.assertEqual(self.candidates(*self.FILL), [])
        self.assertEqual(self.candidates(memory("only-one", WORDS)), [])
        self.assertEqual(self.candidates(), [])

    def test_text_and_plain_check(self):
        self.build([issue("t-a1"), memory("one-a", WORDS), memory("two-b", WORDS), *self.FILL])
        code, out, _ = self.cli("check", "--links")
        self.assertEqual(code, 0)
        self.assertIn("one-a and two-b are not linked: each shares gearbox, harmonica, quokka, telescope", out)
        self.assertIn(", 1 link candidates", out)
        _, out, _ = self.cli("check")
        self.assertNotIn("link candidates", out)
