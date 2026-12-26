"""bd's published output contract, run against cairn.

bd releases carry `beads_<version>_contract_corpus.tar.gz`: commands and the JSON bd prints for
each, in both of its shapes (flat, and BD_JSON_ENVELOPE=1), with times and versions replaced by
placeholders. tests/contract/ is the corpus of bd 1.4.2, unchanged (beads is MIT-licensed). To
check another release, unpack its corpus and point CAIRN_CONTRACT at the directory that holds
manifest.json.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
CORPUS = Path(os.environ.get("CAIRN_CONTRACT") or REPO / "tests" / "contract")
# The corpus names commands, not their order; this is one order in which each finds its issues
# in the state its answer shows.
ORDER = ("create_root", "create_dep", "create_closed", "create_deleted", "dep_add", "dep_list",
         "show", "dep_remove", "update", "delete", "count", "ready", "list", "close", "reopen",
         "error", "version")
# cairn keeps no row revision, so `show` has none to print.
NOT_IN_CAIRN = {"revision"}
PLACEHOLDER_KEYS = {"version", "build", "branch", "latest_schema_migration",
                    "latest_ignored_schema_migration"}


def canonical(obj: Any, *, version: bool = False) -> Any:
    if isinstance(obj, list):       # bd's own canonical form lists by id, not in output order
        items = [canonical(x, version=version) for x in obj]
        return sorted(items, key=lambda x: x.get("id", "") if isinstance(x, dict) else "")
    if isinstance(obj, dict):
        return {k: "<TS>" if k.endswith("_at") else "<ANY>" if version and k in PLACEHOLDER_KEYS
                else canonical(v, version=version)
                for k, v in obj.items() if k not in NOT_IN_CAIRN}
    return obj


class ContractTest(unittest.TestCase):
    maxDiff = None

    def run_shape(self, shape: str) -> None:
        manifest = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
        named = {k.split("/", 1)[1]: v for k, v in manifest["blobs"].items()
                 if k.startswith(f"{shape}/")}
        self.assertEqual(set(named), set(ORDER), "the corpus has commands this test does not run")
        env = {k: v for k, v in os.environ.items()
               if k not in ("CAIRN_DIR", "BD_JSON_ENVELOPE")}
        env.update(BEADS_ACTOR="protocol-test", PYTHONPATH=str(REPO))
        if shape == "envelope":
            env["BD_JSON_ENVELOPE"] = "1"
        with tempfile.TemporaryDirectory() as tmp:
            def cairn(*argv: str) -> subprocess.CompletedProcess:
                return subprocess.run([sys.executable, "-m", "cairn", *argv], cwd=tmp, env=env,
                                      capture_output=True, text=True, encoding="utf-8")
            subprocess.run(["git", "init", "-q", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "config", "user.email", "test@protocol.test"],
                           check=True)
            self.assertEqual(cairn("init", "--prefix", "corpus").returncode, 0)
            for name in ORDER:
                with self.subTest(shape=shape, command=named[name]["cmd"]):
                    proc = cairn(*shlex.split(named[name]["cmd"])[1:])
                    self.assertEqual(proc.returncode, 1 if name == "error" else 0, proc.stderr)
                    golden = json.loads((CORPUS / shape / f"{name}.json").read_text(
                        encoding="utf-8"))
                    self.assertEqual(canonical(json.loads(proc.stdout), version=name == "version"),
                                     canonical(golden, version=name == "version"))

    def test_corpus_is_unchanged(self) -> None:
        manifest = json.loads((CORPUS / "manifest.json").read_text(encoding="utf-8"))
        for name, blob in manifest["blobs"].items():
            data = (CORPUS / f"{name}.json").read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), blob["sha256"], name)

    def test_flat(self) -> None:
        self.run_shape("flat")

    def test_envelope(self) -> None:
        self.run_shape("envelope")


if __name__ == "__main__":
    unittest.main()
