from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cairn import cli as cli_module
from cairn.store import STORE_DIRNAME, find_store_dir, replace

from .helpers import StoreCase, child, dep, issue, with_deps

ROWS = [
    issue("t-epic", issue_type="epic", priority=1),
    child("t-epic.1", "t-epic", status="in_progress", assignee="ann",
          started_at="2026-09-11T10:00:00Z"),
    with_deps(issue("t-blocked", issue_type="bug"), dep("t-blocked", "t-epic.1")),
    issue("t-done", status="closed", closed_at="2026-09-12T10:00:00Z", close_reason="ok"),
    issue("t-parked", status="deferred", defer_until="2026-01-01T00:00:00Z"),
]


class HookContractTest(StoreCase):
    """The shapes the existing session hooks parse (bd-prerun-hook.sh,
    bd-stop-hook.sh): a JSON array, or text rows that start with the ◐ glyph."""

    def setUp(self):
        super().setUp()
        self.build(ROWS)

    def test_json_flag_works_before_and_after_the_verb(self):
        before = self.cli("--json", "list", "--status=in_progress")
        after = self.cli("list", "--status=in_progress", "--json")
        self.assertEqual(before, after)
        data = json.loads(before[1])
        self.assertIsInstance(data, list)
        self.assertEqual([i["id"] for i in data], ["t-epic.1"])
        self.assertEqual(data[0]["status"], "in_progress")
        self.assertEqual(data[0]["parent"], "t-epic")

    def test_empty_result_is_an_empty_json_array(self):
        code, out, _ = self.cli("list", "--status=blocked", "--json")
        self.assertEqual((code, json.loads(out)), (0, []))

    def test_text_rows_start_with_the_status_glyph(self):
        _, out, _ = self.cli("list", "--status=in_progress")
        rows = [line for line in out.splitlines() if line.startswith("◐ ")]
        self.assertEqual(rows, ["◐ t-epic.1 ● P2 title of t-epic.1"])
        # the legend mentions every glyph but must not look like an issue row
        self.assertFalse(any(line.startswith("◐ ") for line in out.splitlines()[1:]))

    def test_list_hides_closed_unless_asked(self):
        ids = lambda *argv: [i["id"] for i in json.loads(self.cli(*argv, "--json")[1])]
        self.assertNotIn("t-done", ids("list"))
        self.assertIn("t-done", ids("list", "--all"))
        self.assertEqual(ids("list", "--status=closed"), ["t-done"])
        self.assertEqual(set(ids("list", "--status=open,deferred")),
                         {"t-epic", "t-blocked", "t-parked"})

    def test_limit(self):
        ids = lambda *argv: [i["id"] for i in json.loads(self.cli(*argv, "--json")[1])]
        self.assertEqual(len(ids("list", "--all", "--limit", "2")), 2)
        self.assertEqual(len(ids("list", "--all", "--limit", "0")), 5)

    def test_default_limits_match_bd_and_a_truncated_json_listing_says_so(self):
        self.build([issue(f"t-{n:03d}") for n in range(120)])
        for verb, default in (("list", 50), ("ready", 100)):
            code, out, err = self.cli(verb, "--json")
            self.assertEqual((code, len(json.loads(out))), (0, default), verb)
            self.assertEqual(
                err, f"cairn: showing {default} of 120 issues (use --limit 0 for all)\n")
            code, out, err = self.cli(verb, "--json", "--limit", "0")
            self.assertEqual((len(json.loads(out)), err), (120, ""), verb)
            _, text, err = self.cli(verb)
            self.assertEqual(err, "")
            self.assertIn("120", text)
        _, out, err = self.cli("list", "--json", "--limit", "120")
        self.assertEqual((len(json.loads(out)), err), (120, ""))

    def test_ready_and_blocked(self):
        _, out, _ = self.cli("ready", "--json")
        self.assertEqual([i["id"] for i in json.loads(out)], ["t-epic"])
        _, out, _ = self.cli("blocked", "--json")
        blocked = json.loads(out)
        self.assertEqual([(i["id"], i["blocked_by"], i["blocked_by_count"]) for i in blocked],
                         [("t-blocked", ["t-epic.1"], 1)])
        _, text, _ = self.cli("ready")
        self.assertIn("○ t-epic ● P1 [epic] title of t-epic", text)
        self.assertIn("Ready: 1 issues with no active blockers", text)

    def test_show(self):
        code, out, _ = self.cli("show", "t-blocked", "--json")
        obj = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(len(obj), 1)
        self.assertEqual(obj[0]["dependencies"][0]["id"], "t-epic.1")
        self.assertEqual(obj[0]["dependencies"][0]["dependency_type"], "blocks")
        code, out, _ = self.cli("show", "t-epic.1", "--json")
        self.assertEqual(json.loads(out)[0]["dependents"][0]["id"], "t-blocked")
        _, text, _ = self.cli("show", "t-blocked")
        self.assertIn("BLOCKED BY\n  t-epic.1", text)

    def test_show_counts_every_edge_type_but_list_counts_only_blocks(self):
        # bd is inconsistent here and cairn reproduces it: an epic's children
        # count as dependents in `show`, not in `list`.
        shown = json.loads(self.cli("show", "t-epic", "--json")[1])[0]
        listed = {i["id"]: i for i in json.loads(self.cli("list", "--json")[1])}
        self.assertEqual((shown["dependent_count"], listed["t-epic"]["dependent_count"]), (1, 0))
        child_shown = json.loads(self.cli("show", "t-epic.1", "--json")[1])[0]
        self.assertEqual((child_shown["dependency_count"], child_shown["dependent_count"]),
                         (1, 1))
        nested = child_shown["dependencies"][0]
        self.assertEqual((nested["id"], nested["dependency_type"]), ("t-epic", "parent-child"))
        self.assertNotIn("dependency_count", nested)
        self.assertEqual(nested["title"], "title of t-epic")

    def test_blocked_objects_omit_counts_and_edges(self):
        blocked = json.loads(self.cli("blocked", "--json")[1])[0]
        for key in ("dependencies", "parent", "dependency_count", "dependent_count",
                    "comment_count"):
            self.assertNotIn(key, blocked)
        self.assertEqual(blocked["issue_type"], "bug")

    def test_show_of_a_missing_issue_fails_like_bd(self):
        code, out, err = self.cli("show", "t-nope")
        self.assertEqual((code, out), (1, ""))
        self.assertIn('no issue found matching "t-nope"', err)

    def test_show_takes_several_ids_like_bd(self):
        # bd 1.1.2, measured 2026-10-23 (workspace-7m8.31): `bd show A B` prints each, a rule
        # between them; --json is one array; a missing id is reported and skipped, exit 0.
        code, out, err = self.cli("show", "t-blocked", "t-nope", "t-epic.1", "--json")
        self.assertEqual((code, [i["id"] for i in json.loads(out)]), (0, ["t-blocked", "t-epic.1"]))
        self.assertIn('no issue found matching "t-nope"', err)
        code, text, _ = self.cli("show", "t-blocked", "t-epic.1")
        self.assertEqual(code, 0)
        first, second = text.split(f"\n\n{cli_module.SHOW_RULE}\n\n")
        self.assertTrue(first.startswith("○ t-blocked "))
        self.assertTrue(second.startswith("◐ t-epic.1 "))

    def test_show_fails_only_when_no_id_is_found(self):
        code, out, err = self.cli("show", "t-nope", "t-nope2", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"], "no issues found matching the provided IDs")
        self.assertEqual(err.count("no issue found matching"), 2)
        code, out, err = self.cli("show", "t-nope")
        self.assertEqual((code, out), (1, ""))


class RefusalTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.build(ROWS)

    def test_write_verbs_are_refused_in_shadow_mode(self):
        for argv in (["create", "--title", "x"], ["update", "t-epic", "--claim"],
                     ["close", "t-epic"], ["remember", "--key", "k", "v"],
                     ["dep", "add", "t-epic", "t-done"]):
            code, out, err = self.cli(*argv)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertIn("read-only shadow", err)
        _, out, _ = self.cli("list", "--all", "--json")
        self.assertEqual(len(json.loads(out)), 5)

    def test_ready_claim_is_a_write_and_is_refused(self):
        for argv in (["ready", "--claim"], ["ready", "--claim", "--json"],
                     ["--json", "ready", "-n", "1", "--claim"]):
            code, out, err = self.cli(*argv)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertIn("read-only shadow", err)
        _, out, _ = self.cli("list", "--status=in_progress", "--json")
        self.assertEqual([i["id"] for i in json.loads(out)], ["t-epic.1"])

    def test_ready_claim_is_refused_where_there_is_no_store(self):
        with tempfile.TemporaryDirectory() as elsewhere:
            code, out, err = self.cli("ready", "--claim", cwd=Path(elsewhere))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("no .cairn/ store found", err)

    def test_the_value_of_dash_C_is_not_mistaken_for_a_verb(self):
        odd = self.workspace / "create"
        odd.mkdir()
        code, out, _ = self.cli("stats", "--json", cwd=odd)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["issues"], 5)

    def test_bad_arguments_are_rejected(self):
        for argv, fragment in ((["ready", "-p", "9"], "invalid priority '9'"),
                               (["ready", "-p", "high"], "invalid priority 'high'"),
                               (["list", "--status=wontfix"], "unknown status 'wontfix'"),
                               (["list", "--limit", "-1"], "invalid limit -1")):
            code, out, err = self.cli(*argv)
            self.assertEqual((code, out), (2, ""), argv)
            self.assertIn(fragment, err)

    def test_priority_accepts_both_spellings(self):
        for spelling in ("1", "P1", "p1"):
            _, out, _ = self.cli("ready", "-p", spelling, "--json")
            self.assertEqual([i["id"] for i in json.loads(out)], ["t-epic"])

    def test_an_internal_error_exits_2_with_a_message_not_a_traceback(self):
        from unittest import mock
        from cairn import cli
        with mock.patch.object(cli, "stats", side_effect=KeyError("surprise")):
            code, out, err = self.cli("stats")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("internal error: KeyError", err)
        self.assertNotIn("Traceback", err)

    def test_more_than_one_parent_is_a_check_error(self):
        self.build(ROWS + [with_deps(issue("t-two"), dep("t-two", "t-epic", "parent-child"),
                                     dep("t-two", "t-done", "parent-child"))])
        code, out, _ = self.cli("check")
        self.assertEqual(code, 1)
        self.assertIn("✗ t-two has 2 parents (expected at most one)", out)

    def test_unknown_verb_is_a_usage_error(self):
        code, _, _ = self.cli("frobnicate")
        self.assertEqual(code, 2)


class DiscoveryTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.build(ROWS)

    def test_store_is_found_from_inside_a_nested_git_repo(self):
        nested = self.workspace / "nested" / "deep"
        nested.mkdir(parents=True)
        (self.workspace / "nested" / ".git").mkdir()
        self.assertEqual(find_store_dir(nested, env={}), self.store_dir.resolve())
        code, out, _ = self.cli("stats", "--json", cwd=nested)
        self.assertEqual((code, json.loads(out)["issues"]), (0, 5))

    def test_cairn_dir_overrides_the_walk(self):
        elsewhere = self.workspace / "elsewhere"
        self.assertEqual(find_store_dir(self.workspace, env={"CAIRN_DIR": str(elsewhere)}),
                         elsewhere)

    def test_store_path_with_uri_metacharacters(self):
        import shutil
        odd = self.workspace / ("we ird#dir%41" if os.name == "nt" else "we ird#dir?x%41") / "project"
        odd.mkdir(parents=True)
        shutil.copytree(self.store_dir, odd / STORE_DIRNAME)
        code, out, err = self.cli("stats", "--json", cwd=odd)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["issues"], 5)

    def test_no_store_is_a_clear_error(self):
        import tempfile
        with tempfile.TemporaryDirectory() as empty:
            code, out, err = self.cli("ready", cwd=Path(empty))
        self.assertEqual((code, out), (2, ""))
        self.assertIn(f"no {STORE_DIRNAME}/ store found", err)

    def test_a_foreign_sqlite_file_is_not_mistaken_for_a_store(self):
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as other:
            store = Path(other) / STORE_DIRNAME
            store.mkdir()
            conn = sqlite3.connect(store / "cairn.db")
            conn.execute("CREATE TABLE unrelated (x)")
            conn.commit()
            conn.close()
            code, _, err = self.cli("ready", cwd=Path(other))
        self.assertEqual(code, 2)
        self.assertIn("is not a cairn store", err)


class LauncherTest(StoreCase):
    def test_bin_launcher_runs_through_a_symlink(self):
        self.build(ROWS)
        launcher = Path(__file__).resolve().parents[1] / "bin" / "cairn"
        link = self.workspace / "cairn-link"
        os.symlink(launcher, link)
        proc = subprocess.run([sys.executable, str(link), "--json", "list",
                               "--status=in_progress"], cwd=self.workspace,
                              capture_output=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([i["id"] for i in json.loads(proc.stdout)], ["t-epic.1"])

    def test_the_script_has_lf_in_any_checkout(self):
        script = Path(__file__).resolve().parents[1] / "bin" / "cairn"
        self.assertNotIn(b"\r", script.read_bytes())        # Git Bash: "python3\r: No such file"

    @unittest.skipUnless(os.name == "nt", "cmd and PowerShell")
    def test_the_ways_to_start_it_on_windows(self):
        script = Path(__file__).resolve().parents[1] / "bin" / "cairn"

        def run(command, code=0, **env):
            proc = subprocess.run(command, cwd=self.workspace, capture_output=True, encoding="utf-8",
                                  env={**os.environ, **env})
            self.assertEqual(proc.returncode, code, proc.stderr)
            return proc.stdout.strip()

        def cmd(line, code=0, options="", **env):
            return run(f'cmd /d {options} /s /c ""{script}.cmd" {line}"', code, **env)

        def powershell(call, code=0):
            return run(["powershell", "-NoProfile", "-Command", f"& {call}; exit $LASTEXITCODE"], code)

        def title(made):
            return json.loads(cmd(f"show {made} --json"))[0]["title"]
        cmd("init --prefix t")
        hard = "a (b) & c | d ^ e; it's 5!"
        self.assertEqual(title(cmd(f'create --silent --actor a --title "{hard}"')), hard)
        # where ! is special; without a ^, which cmd itself then takes from the line it is given
        self.assertEqual(title(cmd('create --silent --actor a --title "fix it!"', options="/v:on")), "fix it!")
        cmd("show t-none", 1)
        cmd("nonsense", 2)
        # without the py launcher (it is in C:/Windows), `python` is used
        path = os.pathsep.join([str(Path(sys.executable).parent), os.path.join(os.environ["SystemRoot"], "System32")])
        self.assertEqual(title(cmd(f'create --silent --actor a --title "{hard}"', PATH=path)), hard)
        cmd("show t-none", 1, PATH=path)
        powershell(f"'{script}.cmd' show t-none", 1)
        # what the README's PowerShell function runs
        for text in ("a&b", "a|b c"):
            made = powershell(f"'{sys.executable}' '{script}' create --silent --actor a --title '{text}'")
            self.assertEqual(title(made), text)
        made = powershell(f"'{sys.executable}' '{script}' create --silent --actor a --title t -d \"one`ntwo\"")
        self.assertEqual(json.loads(cmd(f"show {made} --json"))[0]["description"], "one\ntwo")

    def test_a_closed_pipe_ends_quietly_like_bd(self):
        # `cairn ready --json | true`: the output fits Python's buffer, so the broken pipe
        # surfaced only at interpreter exit, as exit 120 and "Exception ignored ... BrokenPipeError"
        # (workspace-7m8.32). bd 1.1.2 exits 141 and prints nothing. The read end is closed
        # before the process starts, so the first write fails every time.
        self.build(ROWS)
        launcher = Path(__file__).resolve().parents[1] / "bin" / "cairn"
        def closed(*python):
            read_end, write_end = os.pipe()
            os.close(read_end)
            try:
                proc = subprocess.run([sys.executable, *python, str(launcher), "--json", "list", "--all"],
                                      cwd=self.workspace, stdout=write_end, stderr=subprocess.PIPE,
                                      encoding="utf-8")
            finally:
                os.close(write_end)
            self.assertEqual((proc.returncode, proc.stderr), (141, ""))
        closed()
        closed("-u")
        # more than the buffer holds: the write itself fails and leaves nothing to flush
        self.build([issue(f"t-{n}", description="x" * 500) for n in range(100)])
        closed()


class StartupTest(StoreCase):
    """A verb pays only for itself (workspace-fbwp): its own part of the command line, the modules it
    needs. Both shortcuts must be invisible."""

    @staticmethod
    def verbs(parser):
        return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices

    def test_one_verbs_parser_is_the_one_in_the_full_command_line(self):
        def shape(parser):
            return ([{k: v for k, v in vars(a).items() if k != "container"} for a in parser._actions],
                    parser._defaults, parser.format_help(),
                    [(g.required, [a.dest for a in g._group_actions]) for g in parser._mutually_exclusive_groups])
        full = self.verbs(cli_module.build_parser())
        self.assertEqual(set(full), cli_module.VERBS)
        for name in full:
            with self.subTest(name):
                alone = self.verbs(cli_module.build_parser(name))
                self.assertEqual(list(alone), [name])
                self.assertEqual(repr(shape(alone[name])), repr(shape(full[name])))

    def test_the_shortcut_is_taken_only_when_the_verb_is_plain(self):
        for argv, verb in ((["show", "x"], "show"), (["--json", "-C", "d", "list"], "list"),
                           (["--directory", "show", "list"], "list"), (["-C", "show"], None), ([], None),
                           (["--help"], None), (["--dir", "show", "list"], None), (["-Cd", "show"], None),
                           (["--directory=d", "show"], None), (["nonsense"], None), (["--version"], None)):
            with self.subTest(argv):
                self.assertEqual(cli_module._plain_verb(argv), verb)

    def test_read_verbs_do_not_load_what_only_other_verbs_need(self):
        self.assertEqual(self.cli("init", "--prefix", "t")[0], 0)
        made = self.cli("create", "--silent", "--title", "one", "--actor", "a")[1].strip()
        nowhere = tempfile.TemporaryDirectory()
        self.addCleanup(nowhere.cleanup)
        # urllib.request: Path.as_uri imports it, and http and ssl with it, to quote one path
        heavy = ("shadow", "doltseed", "dolthistory", "merge", "importer", "writer", "memgraph")
        here = str(self.workspace)
        for argv, where, expected in ((["cue", "--running", "ls"], here, 0), (["show", made], here, 0),
                                      (["list"], here, 0), (["memories"], here, 0), (["export", "--all"], here, 0),
                                      (["cue", "--running", "ls"], nowhere.name, 2)):
            code = (f"import sys; from cairn import cli; code = cli.main({['-C', where, *argv]!r}); "
                    f"print(code, [m for m in {heavy!r} if 'cairn.' + m in sys.modules] + "
                    f"[m for m in ('urllib.request', 'ssl') if m in sys.modules], file=sys.stderr)")
            done = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8",
                                  cwd=Path(cli_module.__file__).parent.parent, check=False)
            with self.subTest(argv[0], where=where):
                self.assertEqual(done.stderr.strip().splitlines()[-1:], [f"{expected} []"], done.stderr)


class BytesTest(StoreCase):
    """The same bytes on every platform; reading them back as text would hide a \\r\\n."""

    def raw(self, *argv, stdin=b"", env=None):
        done = subprocess.run([sys.executable, str(Path(cli_module.__file__).parent.parent / "bin" / "cairn"), *argv],
                              cwd=self.workspace, input=stdin, capture_output=True, check=False,
                              env={**os.environ, "BEADS_ACTOR": "a", **(env or {})})
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_what_cairn_writes_has_no_carriage_return(self):
        self.raw("init", "--prefix", "t")
        self.raw("create", "--title", "Größe → 5 €")
        self.raw("remember", "--key", "k", "body")
        for flags in (["--all", "--include-memories"], ["--events"], ["--allocator"]):
            with self.subTest(flags):
                self.raw("export", *flags, "-o", "out")
                written = (self.workspace / "out").read_bytes()
                self.assertTrue(written.endswith(b"\n"))
                self.assertNotIn(b"\r", written)
                self.assertEqual(self.raw("export", *flags), written)
        for name in (".gitignore", "config.json"):
            self.assertNotIn(b"\r", (self.store_dir / name).read_bytes(), name)

    def test_text_from_a_pipe_is_utf8(self):
        self.raw("init", "--prefix", "t")
        made = self.raw("create", "--silent", "--title", "one", "--body-file", "-",
                        stdin="Größe → 5 €".encode("utf-8")).decode().strip()
        shown = json.loads(self.raw("--json", "show", made).decode("utf-8"))
        self.assertEqual(shown[0]["description"], "Größe → 5 €")

    def test_a_git_name_in_another_encoding_is_no_crash(self):
        config = self.workspace / "gitconfig"
        config.write_bytes(b"[user]\n\tname = J\xf6rg\n")
        self.raw("init", "--prefix", "t")
        self.raw("create", "--title", "one", env={"BEADS_ACTOR": "", "GIT_CONFIG_GLOBAL": str(config)})


class SqliteUriTest(StoreCase):
    def test_a_store_under_any_name_opens_and_no_other_file_appears(self):
        names = ["plain", "with space", "100%", "%41", "a#b", "Größe €", "a&b=c;d", "it's"]
        if os.name != "nt":                           # not allowed in a Windows file name
            if sys.platform.startswith("linux"):
                names.append(os.fsdecode(b"not utf-8 \x80"))
            names += ["what?", "a?mode=rwc", 'q"q', "back\\slash"]
        for name in names:
            with self.subTest(name):
                home = self.workspace / name
                home.mkdir()
                for argv in (["init", "--prefix", "t"], ["create", "--title", "one", "--actor", "a"], ["list"]):
                    code, _, err = self.cli(*argv, cwd=home)
                    self.assertEqual(code, 0, err)
                self.assertEqual(self.cli("count", cwd=home)[1].strip(), "1")
        self.assertEqual(sorted(p.name for p in self.workspace.iterdir()), sorted(names))


class WindowsReplaceTest(unittest.TestCase):
    """What Windows does to os.replace, played by a stub."""

    def attempt(self, name, failures):
        calls = []

        def refuse(*_args):
            calls.append(1)
            if len(calls) <= failures:
                raise PermissionError(5, "Access is denied")
        with mock.patch("cairn.store.os", mock.Mock(replace=refuse)) as fake, mock.patch("cairn.store.time.sleep"):
            fake.name = name
            replace("a", "b")
        return len(calls)

    def test_a_file_open_for_a_moment_is_waited_for_on_windows_only(self):
        self.assertEqual(self.attempt("nt", 3), 4)
        with self.assertRaises(PermissionError):
            self.attempt("nt", 1000)
        with self.assertRaises(PermissionError):
            self.attempt("posix", 1)
