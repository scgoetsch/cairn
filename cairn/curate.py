"""`cairn check --links`: memories that look as if they should be linked, and are not.

Two findings, both prompts for review (whether a link holds, and which type it is, takes reading
the two memories):

  named    the body of one names the other's key, without the [[brackets]] that make it a link;
  similar  the two share rare words: cosine of TF-IDF vectors over key and body, the words in the
           links themselves left out. Every unlinked pair is scored; the best LIMIT are listed,
           those below FLOOR never.

Measured 2027-01-01, by how many of the 20 best-scored pairs carry a link their authors wrote
(linked pairs included, the link text hidden): 12 of 20 on a store of 59 memories (51 of its 1,711
pairs are linked) and 15 of 20 on one of 25 (45 of 300). The overlap score `remember` uses
(admission.py) got 6 and 13; naming the same issues, 1 and 13. A memory without any link is not a
finding: many are facts that stand alone. Of the 10 pairs listed for the first store, 6 deserved
a link when both memories were read.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from itertools import combinations
from typing import Any, Dict, List

from . import admission, links

LIMIT = 10
FLOOR = 0.05


def _named(body: str, key: str) -> bool:
    # A key of one word is an ordinary word too.
    return "-" in key and re.search(rf"(?<![\w.-]){re.escape(key)}(?![\w-])", body) is not None


def link_candidates(conn: sqlite3.Connection, limit: int = LIMIT) -> List[Dict[str, Any]]:
    """Unlinked pairs worth a look: every named one, then the `limit` most similar (0: all)."""
    bodies = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM memories ORDER BY key")}
    joined = {frozenset((r["source_key"], r["target"])) for r in conn.execute(
        "SELECT source_key, target FROM memory_edges WHERE target_kind = 'memory'")}
    plain = {k: links.EDGE_RE.sub(" ", body) for k, body in bodies.items()}
    words = {k: admission.tokens(k.replace("-", " ") + " " + text) for k, text in plain.items()}
    spread = Counter(w for ws in words.values() for w in ws)
    weight = {w: math.log(len(bodies) / n) ** 2 for w, n in spread.items()}
    norm = {k: math.sqrt(sum(weight[w] for w in sorted(ws))) for k, ws in words.items()}
    named, similar = [], []
    for a, b in combinations(bodies, 2):
        if frozenset((a, b)) in joined:
            continue
        shared = sorted(words[a] & words[b], key=lambda w: (-weight[w], w))
        size = norm[a] * norm[b]
        score = round(sum(weight[w] for w in shared) / size, 4) if size else 0.0
        found = {"a": a, "b": b, "score": score, "shared": shared[:5]}
        if _named(plain[a], b):
            named.append({"why": "named", **found})
        elif _named(plain[b], a):
            named.append({"why": "named", **found, "a": b, "b": a})
        elif score >= FLOOR:
            similar.append({"why": "similar", **found})
    similar.sort(key=lambda f: (-f["score"], f["a"], f["b"]))
    return named + (similar[:limit] if limit else similar)
