#!/usr/bin/env python3
"""How long cairn's everyday verbs take, start-up included, on a real store (read verbs only).

    python3 dev/bench.py /path/to/checkout [CAIRN ...]     # default: this checkout's bin/cairn

Several executables are timed in turn, so they see the same machine load. Prints the median in ms.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

VERBS = (["--version"], ["cue", "--running", "ls"], ["show"], ["ready"], ["list"], ["search", "sync windows"],
         ["memories"], ["export", "--events"], ["sync", "--status"])
ROUNDS = 25


def main() -> int:
    where = sys.argv[1] if len(sys.argv) > 1 else "."
    tools = [str(Path(t).resolve()) for t in sys.argv[2:]] or [str(Path(__file__).resolve().parent.parent / "bin" / "cairn")]

    def call(tool, argv):
        begun = time.perf_counter()
        done = subprocess.run([sys.executable, tool, *argv], cwd=where, capture_output=True, check=False, timeout=60)
        if done.returncode not in (0, 1):
            sys.exit(f"{tool} {argv}: {done.stderr.decode(errors='replace')}")
        return (time.perf_counter() - begun) * 1000, done.stdout

    first = call(tools[0], ["list", "--all", "--limit", "1", "--json"])[1]
    issue = json.loads(first)[0]["id"]
    for argv in VERBS:
        argv = [*argv, issue] if argv == ["show"] else argv
        times = [[] for _ in tools]
        for _ in range(ROUNDS):
            for i, tool in enumerate(tools):
                times[i].append(call(tool, argv)[0])
        print(f"{' '.join(argv):28}" + "".join(f"{statistics.median(t):8.1f}" for t in times))
    return 0


if __name__ == "__main__":
    sys.exit(main())
