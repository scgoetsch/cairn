"""Cues: a memory that says when it applies (0.11.0)."""

from __future__ import annotations

import json
import unittest

from cairn import cues

from .test_writer import WritableCase


class MatchTest(unittest.TestCase):
    def hit(self, cue: str, **what) -> bool:
        return bool(cues.matching({"k": f"a lesson. {cue}"}, **what))

    def test_a_command_is_matched_from_its_name(self):
        cue = "when-running::`git add -A`"
        for command in ("git add -A", "cd x && git add -A", "FOO=1 sudo git add -A .",
                        "/usr/bin/git add -A", "timeout 30 git add -A\necho done", "x | git  add  -A"):
            self.assertTrue(self.hit(cue, running=command), command)
        for command in ("git add -Av", "git add a.txt", "echo git add -A", "legit add -A", ""):
            self.assertFalse(self.hit(cue, running=command), command)

    def test_a_command_is_found_behind_what_the_shell_puts_before_it(self):
        cue = "when-running::`git add -A`"
        for command in ("for d in a b; do git add -A; done", "if true; then git add -A; fi",
                        "! git add -A", "{ git add -A; }", "while git add -A; do :; done",
                        "sudo -u root git add -A", "env -u X A=1 git add -A",
                        "timeout -k 5 60 git add -A", "timeout -s TERM 60 git add -A",
                        "# don't panic\ngit add -A", "ls # it's fine\ngit add -A",
                        "grep a <<<foo\ngit add -A", "echo a#b $# ; git add -A",
                        'echo "# it\'s" && git add -A'):
            self.assertTrue(self.hit(cue, running=command), command)
        for command in ("# git add -A", "ls # x; git add -A", "ls # then\n# git add -A",
                        "echo do git add -A", "echo '# x\ngit add -A'"):
            self.assertFalse(self.hit(cue, running=command), command)

    def test_quotes_comments_and_heredocs_do_not_hide_each_other(self):
        cue = "when-running::`git add -A`"
        for command in ('echo "<<EOF"\ngit add -A\nEOF\necho done', "# see <<EOF\ngit add -A",
                        "cat <<-E\n\tx\n\tE\ngit add -A", "cat <<A <<B\na\nA\nb\nB\ngit add -A",
                        "echo $((1<<x))\ngit add -A", "if (( 1<<2 )); then\ngit add -A\nfi",
                        'echo "$(( (1<<2)*(3) ))"\ngit add -A', "((git add -A); true)", "((n<<=1))\ngit add -A",
                        "cat <<\\E\nit's\nE\ngit add -A",
                        "git commit -m \"$(cat <<'EOF'\ndon't \"quote\"\nEOF\n)\" && git add -A",
                        "/usr/bin/sudo -u root git add -A", "/usr/bin/env X=1 git add -A"):
            self.assertTrue(self.hit(cue, running=command), command)
        for command in ("cat <<'END-HERE'\ngit add -A\nEND-HERE\necho ok",
                        "cat <<EOF\nbody\n EOF\ngit add -A\nEOF", "cat <<A <<B\na\nA\ngit add -A\nB\n:",
                        "cat <<'A B'\ngit add -A\nA B", "echo $((1<<x\ngit add -A\n))",
                        "cat <<E\ngit add -A",
                        "git commit -m \"$(cat <<'EOF'\ndon't\ngit add -A\nEOF\n)\"",
                        "sudo --prompt 'git add -A' true"):
            self.assertFalse(self.hit(cue, running=command), command)

    def test_prose_about_a_command_is_not_running_it(self):
        cue = "when-running::`git add -A`"
        for command in ('git commit -m "never git add -A; use paths"', "echo 'x; git add -A'",
                        "cat > n.md <<'E'\ngit add -A\nE\necho ok", "echo 'open quote"):
            self.assertFalse(self.hit(cue, running=command), command)
        self.assertTrue(self.hit(cue, running="cat <<E | sort\ntext\nE\ngit add -A"))
        self.assertTrue(self.hit("when-running::`sort`", running="cat <<E | sort\ntext\nE"))

    def test_globs_and_paths(self):
        self.assertTrue(self.hit("when-running::`pandoc *.docx`", running="pandoc a.md -o b.docx"))
        self.assertTrue(self.hit("when-running::`ssh *nucleus*`", running="ssh -o A=b nucleus 'ls; pwd'"))
        for path in ("a.pml", "phf7/x/a.pml", "/abs/a.pml"):
            self.assertTrue(self.hit("when-editing::`*.pml`", editing=path), path)
        self.assertTrue(self.hit("when-editing::`hpc/*.sh`", editing="/w/hpc/submit.sh"))
        self.assertFalse(self.hit("when-editing::`hpc/*.sh`", editing="/w/myhpc/submit.sh"))
        self.assertFalse(self.hit("when-editing::`*.pml`", running="cat a.pml"))

    def test_a_cue_that_fits_everything_never_fires(self):
        for cue in ("when-running::`*`", "when-running::`* add`", "when-editing::`*`",
                    "when-runing::`git add`"):
            self.assertFalse(self.hit(cue, running="git add", editing="a"), cue)


class VerbTest(WritableCase):
    def setUp(self) -> None:
        super().setUp()
        self.w("remember", "--key", "add-paths", "Stage by path. when-running::`git add -A` Peers "
               "share the index.")

    def test_text_json_and_silence(self):
        code, out, _ = self.cli("cue", "--running", "git add -A && git commit")
        self.assertEqual((code, out), (0, "memory add-paths (when-running::`git add -A`)\n    Stage by path. "
                                          "when-running::`git add -A` Peers share the index.\n"))
        _, out, _ = self.cli("cue", "--json", "--running", "git add -A")
        self.assertEqual([(r["key"], r["cue"]) for r in json.loads(out)], [("add-paths", "git add -A")])
        self.assertEqual(self.cli("cue", "--running", "git status")[:2], (0, ""))
        self.assertEqual(self.cli("cue")[0], 2)

    def test_check_warns_of_a_cue_that_cannot_work(self):
        self.w("remember", "--key", "typo", "x when-runing::`git add` and when-editing::`*`")
        warnings = json.loads(self.cli("check", "--json")[1])["warnings"]
        self.assertEqual(warnings, [
            "memory typo: unknown cue 'when-runing::' (the cues are when-running:: and when-editing::)",
            "memory typo: cue when-editing::`*` matches nearly everything"])
