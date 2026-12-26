"""`cairn search`: ranked full-text search over issues and memories.

BM25 over SQLite's FTS5, built in memory from the store for each call (a few
hundred rows index in milliseconds, and nothing has to be kept in step with
the writer). Any query word may match (OR): this is for finding related
earlier work, where recall matters more than precision.

Measured on the workspace store with dev/search-eval.py (workspace-d3ct,
2026-11-09). Finding the earlier issues a new one links to (126 issues), the
top 10 held 79% of them against 62% for newest-first; 65% with notes left out,
which is the floor, since notes written later can carry the newer issue's words.
Finding the memories an issue names (30 issues), 75% against 19% for the hot
tier and 72% for substring matching. Embeddings (nomic-embed-text) did no better,
and worse on issues, so there are none here.

Memories one link away from a memory the words found are ranked with them (0.11.0).
Measured 2026-12-22 on a store of 182 memories, R@10 without and with the links: the
memories an issue names, counting only memories and links older than the issue (60 issues),
0.68 and 0.76; the memories an agent opened after a search it typed (53 searches), 0.40 and
0.46, with 8 searches better and none worse. With the links scrambled, every memory keeping its
number of them, the second was 0.42. The first wanted memory comes no later than without the
links (mean reciprocal rank 0.53 and 0.58; 0.30 and 0.31).
Tried and left out: stemming and splitting bodies into passages (no gain on the first
measure), embeddings (no better than the links, and they need a model server).
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Sequence

KINDS = ("issue", "memory")
# Words too common to rank by. The match itself drops nothing else: an id such
# as proj-7m8 is two tokens to FTS5 and still finds its issue.
STOPWORDS = frozenset(
    "the a an of to in on for and or is are be with by from at as it this that not no into than "
    "then was were has have had but if its can".split())
# Column weights for bm25(): a word in the title counts more than one in a long
# notes field (dev/search-eval.py: 3/1/0.5 and 1/1/1 measured
# within 0.02 of each other; notes left out lost 0.14 of R@10).
WEIGHTS = {"title": 3.0, "body": 1.0, "notes": 0.5}


# The best LINK_FROM memories by text lend each neighbour LINK_SHARE of their rank score,
# 1 / (RANK_FLOOR + position). 0.25-0.75 and 3-10 measured within 0.04 of each other.
LINK_FROM = 5
LINK_SHARE = 0.5
RANK_FLOOR = 11


class SearchUnavailable(RuntimeError):
    """This Python's SQLite was built without FTS5."""


def query_terms(text: str) -> List[str]:
    """The words of `text` that take part in ranking, in order, without repeats."""
    seen: Dict[str, None] = {}
    for word in re.findall(r"[^\W_]+", text.lower()):
        if len(word) > 1 and word not in STOPWORDS:
            seen.setdefault(word, None)
    return list(seen)


def _index() -> sqlite3.Connection:
    idx = sqlite3.connect(":memory:")
    try:
        idx.execute("CREATE VIRTUAL TABLE docs USING fts5(kind UNINDEXED, ref UNINDEXED, "
                    "title, body, notes, tokenize = 'unicode61 remove_diacritics 2')")
    except sqlite3.OperationalError as exc:
        idx.close()
        raise SearchUnavailable(f"this Python's SQLite has no FTS5 ({exc})") from None
    return idx


def search(conn: sqlite3.Connection, text: str, *, kinds: Sequence[str] = KINDS,
           include_closed: bool = True, limit: int = 10, linked: bool = True
           ) -> List[Dict[str, Any]]:
    """Rows best first: kind, id (issue id or memory key), title, status (issues),
    score (higher is better) and a snippet around the matched words. A memory that holds none of
    the words and is linked with one that does has no score, the start of its body as snippet,
    and that memory's key as `via`; `linked=False` leaves the links out."""
    terms = query_terms(text)
    if not terms:
        return []
    idx = _index()
    try:
        if "issue" in kinds:
            sql = ("SELECT id, title, status, description, design, acceptance_criteria, notes "
                   "FROM issues" + ("" if include_closed else " WHERE status != 'closed'"))
            for r in conn.execute(sql):
                body = "\n".join(t for t in (r["description"], r["design"],
                                             r["acceptance_criteria"]) if t)
                idx.execute("INSERT INTO docs VALUES ('issue', ?, ?, ?, ?)",
                            (r["id"], r["title"], body, r["notes"] or ""))
        if "memory" in kinds:
            for r in conn.execute("SELECT key, value FROM memories"):
                # The key's words count as its title: keys are written as phrases.
                idx.execute("INSERT INTO docs VALUES ('memory', ?, ?, ?, '')",
                            (r["key"], r["key"].replace("-", " "), r["value"]))
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        w = WEIGHTS
        rows = idx.execute(
            "SELECT kind, ref, title, bm25(docs, 0, 0, ?, ?, ?) AS rank, "
            "snippet(docs, -1, '[', ']', '…', 12) AS snip "
            "FROM docs WHERE docs MATCH ? ORDER BY rank, ref",
            (w["title"], w["body"], w["notes"], match)).fetchall()
    finally:
        idx.close()
    status = {}
    if any(r[0] == "issue" for r in rows):
        status = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM issues")}
    found = [{"kind": kind, "id": ref, "title": title if kind == "issue" else None,
              "status": status.get(ref) if kind == "issue" else None,
              "score": round(-rank, 4), "snippet": " ".join(snip.split()), "via": None}
             for kind, ref, title, rank, snip in rows]
    if linked and "memory" in kinds:
        found = _with_linked(conn, found)
    return found[:limit] if limit > 0 else found


def _with_linked(conn: sqlite3.Connection, found: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`found`, best first, with the neighbours of its best memories ranked in."""
    near: Dict[str, set] = {}
    for source, target in conn.execute(
            "SELECT source_key, target FROM memory_edges WHERE target_kind = 'memory' "
            "AND source_key != target AND target IN (SELECT key FROM memories)"):
        near.setdefault(source, set()).add(target)
        near.setdefault(target, set()).add(source)
    rows = {(r["kind"], r["id"]): r for r in found}
    base = {ref: 1 / (RANK_FLOOR + place) for place, ref in enumerate(rows)}
    total = dict(base)
    for ref in [ref for ref in rows if ref[0] == "memory"][:LINK_FROM]:
        for key in sorted(near.get(ref[1], ())):
            other = ("memory", key)
            total[other] = total.get(other, 0) + LINK_SHARE * base[ref]
            if other not in rows:                    # its best source: they come best first
                body = conn.execute("SELECT value FROM memories WHERE key = ?", (key,)).fetchone()[0]
                rows[other] = {"kind": "memory", "id": key, "title": None, "status": None,
                               "score": None, "snippet": " ".join(body.split()[:14]), "via": ref[1]}
    if not found:
        return found
    # The best match by text stays first: without this a memory linked with several hits took
    # its place, and the first wanted result came later.
    best, *rest = rows.values()
    return [best, *sorted(rest, key=lambda r: -total[(r["kind"], r["id"])])]
