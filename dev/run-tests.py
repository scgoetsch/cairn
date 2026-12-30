#!/usr/bin/env python3
"""The suite, one process per test class, as many at a time as there are cores: about a quarter of
the time of `python3 -m unittest discover`. Prints the output of the classes that failed.

    python3 dev/run-tests.py [MODULE ...]      # e.g. test_sync test_merge; all without arguments

Reading or writing text without naming an encoding is an error here (Python 3.10 on): it works on
Linux and decodes with another code page on Windows (workspace-hli5).
"""

from __future__ import annotations

import concurrent.futures
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PYTHONWARNDEFAULTENCODING": "1"}
if sys.version_info >= (3, 10):
    ENV["PYTHONWARNINGS"] = "error::EncodingWarning"


def classes(module: str):
    source = (ROOT / "tests" / f"{module}.py").read_text(encoding="utf-8")
    found = [(m.group(1), len(re.findall(r"^    def test_", body, re.M))) for m, body in
             ((m, source[m.end():].split("\nclass ")[0]) for m in re.finditer(r"^class (\w+)\(.*\):", source, re.M))]
    return [(f"{module}.{name}", tests) for name, tests in found if tests]


def run(module: str):
    begun = time.monotonic()
    try:
        done = subprocess.run([sys.executable, "-m", "unittest", "-v", f"tests.{module}"], cwd=ROOT, env=ENV,
                              check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
        code, output = done.returncode, done.stdout
    except subprocess.TimeoutExpired as exc:
        code, output = 1, (exc.stdout or b"") + b"\nstopped after 600 s"
    return module, code, output.decode("utf-8", "replace"), time.monotonic() - begun


def main() -> int:
    names = sys.argv[1:] or sorted(p.stem for p in (ROOT / "tests").glob("test_*.py"))
    # the classes with the most tests first, so that none of them runs alone at the end
    modules = [c for c, _ in sorted((c for n in names for c in classes(n)), key=lambda c: -c[1])]
    failed, ran = [], 0
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        for module, code, output, took in pool.map(run, modules):
            count = re.search(r"^Ran (\d+) test", output, re.M)
            ran += int(count.group(1)) if count else 0
            last = output.strip().splitlines()[-1] if output.strip() else "no output"
            print(f"{module}: {last} ({count.group(1) if count else 0} tests, {took:.0f}s)", flush=True)
            if code or not count:
                failed.append((module, output))
    for module, output in failed:
        print(f"\n===== {module}\n{output}")
    print(f"{ran} tests in {len(modules)} classes; failed: {', '.join(m for m, _ in failed) or 'none'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
