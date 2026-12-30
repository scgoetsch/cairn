"""The bd on PATH, for the opt-in real-bd tests. bd's behaviour changed between
releases; the tests assert what was measured for each, so a run against a bd
nobody has measured yet fails exactly where it behaves differently."""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Tuple


def bd_version() -> Tuple[int, ...]:
    if shutil.which("bd") is None:
        return ()
    out = subprocess.run(["bd", "version"], capture_output=True, encoding="utf-8").stdout
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in match.groups()) if match else ()


VERSION = bd_version()
# Measured 2026-10-15 on 1.3.1 against 1.1.2: closing a parent with an open child
# needs --force; --assignee over another actor's in_progress claim needs --force
# (or `bd reclaim`); closing an issue assigned to another actor is refused;
# create --id over an existing id fails instead of replacing; an issue's
# dependencies are listed by target id, not by edge id. Since 0.10.0 cairn's verbs follow
# the newer rules (README, "Following bd 1.4").
STRICT_CLOSE = STRICT_TAKEOVER = CREATE_ID_REFUSED = TARGET_DEP_ORDER = VERSION >= (1, 3)
# Measured 2026-12-22 on 1.3.4, 1.4.0 and 1.4.2: a bare date is local midnight (1.1.2: UTC);
# `ready` lists the oldest first within a priority.
LOCAL_DATES = VERSION >= (1, 3, 4)
# Read-side differences: `show` adds a `revision` field, which cairn has no use for.
# The shadow comparison reports it; it does not touch the export, so a migration is
# unaffected. (Before 1.3 `ready` listed the newest first; the comparison takes either.)
# Measured 2026-11-08 with dev/measure-bd-version.sh on 1.1.2, 1.3.1 and 1.3.4: the Dolt history
# reads the same on all three (memories in config kv.memory.*), but 1.3 keeps its events table in
# dolt_ignore, so actors come only from auto-commit messages (README, the version table).
KNOWN_READ_DIFFERENCES = (
    (r"^show \S+: bd and cairn differ in \['revision'\]$",)
    if VERSION >= (1, 3) else ())


def unexplained(differences):
    return [d for d in differences
            if not any(re.search(p, d) for p in KNOWN_READ_DIFFERENCES)]
