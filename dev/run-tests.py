#!/usr/bin/env python3
"""The suite, one process per test module, as many at a time as there are cores: about a third of
the time of `python3 -m unittest discover`. Prints the output of the modules that failed.

    python3 dev/run-tests.py [MODULE ...]      # e.g. test_sync test_merge; all without arguments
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


def run(module: str):
    begun = time.monotonic()
    done = subprocess.run([sys.executable, "-m", "unittest", f"tests.{module}"], cwd=ROOT, check=False,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=1000)
    return module, done.returncode, done.stdout.decode("utf-8", "replace"), time.monotonic() - begun


def main() -> int:
    modules = sys.argv[1:] or sorted(p.stem for p in (ROOT / "tests").glob("test_*.py"))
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
    print(f"{ran} tests in {len(modules)} modules; failed: {', '.join(m for m, _ in failed) or 'none'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
