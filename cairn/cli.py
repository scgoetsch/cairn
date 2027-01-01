"""Command line. Verbs and flags follow bd's, so a hook written against bd ports
by changing the program name. Write verbs work only on a store made by
`cairn init`; on a shadow of bd (`cairn shadow sync`) they are refused, because
bd is that store's only writer.

Exit codes: 0 ok; 1 not found, differences, or `check` errors; 2 refused, bad
arguments, or could not run. A crash is reported as 2 — never as 1, which a
caller would read as "differences found". 141 when the reader of stdout went
away (`| head`), quietly, as bd and any process killed by SIGPIPE.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import importlib
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import PROG, __version__, cues, links, sync as syncmod, timeutil
from .queries import (LINKED_OMITS, allocator_seed, Snapshot, check, citing_memories, events_lines, export_lines,
                      history_events, memories, recall, stats)
from .store import (replace, write_lf, GITIGNORE, SCHEMA_VERSION, STORE_DIRNAME, StoreError, db_path, find_store_dir,
                    get_meta, init_store, load_config, migrate, nearest_store_dir, open_db, open_writable)


class _Lazy:
    """A module of this package, imported when one of its names is first used. Hooks run `cairn cue`
    before every command an agent runs, so a verb pays only for what it needs (workspace-fbwp)."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attribute: str) -> Any:
        return getattr(importlib.import_module(f"{__package__}.{self._name}"), attribute)


dolthistory, doltseed, importer, memgraph, prime, shadow = (
    _Lazy(n) for n in ("dolthistory", "doltseed", "importer", "memgraph", "prime", "shadow"))
curate, mergemod, searchmod, stalemod, writermod = (
    _Lazy(n) for n in ("curate", "merge", "search", "stale", "writer"))

GLYPH = {"open": "○", "in_progress": "◐", "blocked": "●", "closed": "✓", "deferred": "❄"}
LEGEND = "Status: ○ open  ◐ in_progress  ● blocked  ✓ closed  ❄ deferred"
RULE = "-" * 80
# bd verbs cairn does not implement; refused, never mistaken for something else.
UNSUPPORTED_VERBS = {
    "claim": "use `cairn update ID --claim`", "supersede": "", "duplicate": "", "edit": "",
    # Failing loudly is the point: a script that thinks it pushed has not saved anything.
    "dolt": "there is no Dolt here; refresh the exports in .cairn/, commit them, and `git push`",
    "vc": "there is no Dolt here; history is `cairn history ID`, and git carries the exports",
    "sql": "read .cairn/cairn.db with sqlite3 (read-only), or use the --json verbs"}
# Every verb build_parser defines; tests compare the two.
VERBS = frozenset(
    "where stats ready list children count status version blocked show memories related recall "
    "history prime export check cue search import shadow init migrate seed-from-dolt "
    "history-from-dolt create q assign priority tag unclaim label link update close reopen note comment comments "
    "defer undefer delete dep remember sync merge verify forget".split())
SORT_FIELDS = {"priority": "priority", "created": "created_at", "updated": "updated_at",
               "closed": "closed_at", "status": "status", "id": "id", "title": "title",
               "type": "issue_type", "assignee": "assignee"}
PREVIEW = 120
JSON_SCHEMA_VERSION = 1       # of bd's JSON output, not of the store


class Refused(Exception):
    """A request cairn will not carry out (exit 2)."""


def refuse_write(what: str) -> int:
    hint = UNSUPPORTED_VERBS.get(what)
    print(f"{PROG}: '{what}' is not supported by cairn." + (f" {hint[0].upper()}{hint[1:]}."
          if hint else ""), file=sys.stderr)
    return 2


def emit_json(obj: Any) -> None:
    """bd's two JSON shapes: flat, and (BD_JSON_ENVELOPE=1) `data` beside `schema_version`."""
    if os.environ.get("BD_JSON_ENVELOPE") == "1":
        if isinstance(obj, dict):
            obj = {k: v for k, v in obj.items() if k != "schema_version"}
        obj = {"data": obj, "schema_version": JSON_SCHEMA_VERSION}
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def emit_object(obj: Dict[str, Any]) -> None:
    """One object: bd stamps these, and not its arrays, with the schema version."""
    emit_json({**obj, "schema_version": JSON_SCHEMA_VERSION})


def parse_priority(text: Optional[str]) -> Optional[int]:
    if text is None:
        return None
    digits = text[1:] if text[:1] in ("P", "p") else text
    if not digits.isdigit() or not 0 <= int(digits) <= 4:
        raise Refused(f"invalid priority '{text}' (expected 0-4 or P0-P4)")
    return int(digits)


def limited(ids: List[str], limit: int, *, json_out: bool = False) -> List[str]:
    if limit < 0:
        raise Refused(f"invalid limit {limit} (use 0 for unlimited)")
    if limit == 0 or len(ids) <= limit:
        return ids
    if json_out:
        # bd truncates at the same default without a word, and a capped listing
        # reads as a complete one. The JSON array keeps bd's shape; the notice
        # goes to stderr where it cannot break a parser.
        print(f"{PROG}: showing {limit} of {len(ids)} issues (use --limit 0 for all)",
              file=sys.stderr)
    return ids[:limit]


def issue_line(snap: Snapshot, issue_id: str, *, with_parent: bool = False) -> str:
    row = snap.issues[issue_id]
    kind = "" if row["issue_type"] == "task" else f"[{row['issue_type']}] "
    line = f"{GLYPH[row['status']]} {issue_id} ● P{row['priority']} {kind}{row['title']}"
    if with_parent:
        parents = [p for p in snap.parents_of.get(issue_id, []) if p in snap.issues]
        if parents:
            line += f" ← {snap.issues[parents[0]]['title']}"
    return line


def store_dir_or_fail(start: Path) -> Path:
    found = find_store_dir(start)
    if found is None:
        raise StoreError(f"no {STORE_DIRNAME}/ store found from {start} upwards "
                         f"(set CAIRN_DIR, or run `{PROG} shadow sync` next to a .beads/ store)")
    return found


# Connections opened while serving one command; main() closes them all, so an
# in-process caller (the tests, or an embedding tool) does not leak handles.
_OPEN: List[sqlite3.Connection] = []


def stale(state: str, conn: sqlite3.Connection, store: Path) -> str:
    detail = syncmod.full_state(conn, store)[1] if state == syncmod.DIVERGED else ""
    return syncmod.stale_message(state, store, detail)


def connect(start: Path) -> sqlite3.Connection:
    store = store_dir_or_fail(start)
    conn = open_db(db_path(store))
    _OPEN.append(conn)
    if get_meta(conn, "writable") == "1":
        state = syncmod.quick_state(conn, store)
        if state in (syncmod.BEHIND, syncmod.DIVERGED):
            print(f"{PROG}: warning: {stale(state, conn, store)}", file=sys.stderr)
    return conn


def ensure_store_dir(path: Path) -> None:
    """Create the store directory. Git ignores everything in it except its
    config.json and the four tracked files: the database and the log are derived and rebuilt
    on each sync."""
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.exists():
        write_lf(ignore, GITIGNORE)


# -- verbs ----------------------------------------------------------------

def cmd_where(args, start: Path) -> int:
    store = store_dir_or_fail(start)
    if args.json:
        emit_json({"store": str(store), "database": str(db_path(store))})
    else:
        print(store)
        print(f"  database: {db_path(store)}")
    return 0


def cmd_stats(args, start: Path) -> int:
    conn = connect(start)
    data = stats(conn)
    if args.json:
        emit_json(data)
        return 0
    print(f"Issues: {data['issues']}  (" + ", ".join(
        f"{n} {s}" for s, n in data["by_status"].items()) + f"; {data['blocked']} blocked)")
    print(f"Dependencies: {data['dependencies']}  Comments: {data['comments']}  "
          f"Events: {data['events']}")
    print(f"Memories: {data['memories']}  Memory links: {data['memory_edges']}")
    return 0


def cmd_ready(args, start: Path) -> int:
    if args.claim:
        # bd's `ready --claim` claims the first ready issue: a write behind a read
        # verb, under the same compare-and-swap as `update --claim`.
        writer = open_writer(args, start, claim=True)
        claimed = writer.claim_ready(
            include_deferred=args.include_deferred, priority=parse_priority(args.priority),
            issue_type=args.type, parent=args.parent, assignee=args.assignee,
            unassigned=args.unassigned)
        if claimed is None:
            note_unused_type(Snapshot(writer.conn), args.type)
            if args.json:
                emit_json([])
            else:
                print("No ready issue to claim.", file=sys.stderr)
            return 1
        return report_issues(args, writer, [claimed], "Claimed", shape="list")
    snap = Snapshot(connect(start))
    note_unused_type(snap, args.type)
    ids = snap.ready(now=timeutil.now_iso(), include_deferred=args.include_deferred,
                     priority=parse_priority(args.priority), issue_type=args.type,
                     parent=args.parent, assignee=args.assignee, unassigned=args.unassigned)
    total = len(ids)
    ids = limited(ids, args.limit, json_out=args.json)
    if args.json:
        emit_json([snap.issue_object(i) for i in ids])
        return 0
    for issue_id in ids:
        print(issue_line(snap, issue_id, with_parent=True))
    print()
    print(RULE)
    shown = "" if len(ids) == total else f" (showing {len(ids)})"
    print(f"Ready: {total} issues with no active blockers{shown}")
    print()
    print(LEGEND)
    return 0


def statuses_arg(args) -> Optional[List[str]]:
    statuses = [s.strip() for s in args.status.split(",")] if args.status else None
    for status in statuses or []:
        if status not in GLYPH:
            raise Refused(f"unknown status '{status}' (expected one of {', '.join(GLYPH)})")
    return statuses


def note_unused_type(snap: Snapshot, issue_type: Optional[str]) -> None:
    """Any type can be stored, so one nobody uses is not an error; but an empty answer to a
    mistyped filter must not read as `there are none`."""
    used = sorted({row["issue_type"] for row in snap.issues.values()})
    if issue_type and issue_type not in used:
        print(f"note: no issue here has type '{issue_type}'"
              + (f" (types in use: {', '.join(used)})" if used else ""), file=sys.stderr)


def cmd_list(args, start: Path) -> int:
    snap = Snapshot(connect(start))
    statuses = statuses_arg(args)
    note_unused_type(snap, args.type)
    ids = snap.select(statuses=statuses, include_closed=args.all, parent=args.parent,
                      issue_type=args.type, priority=parse_priority(args.priority),
                      labels=labels_arg(args.label), assignee=args.assignee,
                      no_assignee=args.no_assignee, spans=spans_arg(args))
    if args.sort:
        ids = sort_ids(snap, ids, args.sort, reverse=args.reverse)
    elif args.reverse:          # the priorities turned round, newest still first within each
        ids.sort(key=lambda i: -snap.issues[i]["priority"])
    total = len(ids)
    limit = args.limit if args.limit is not None else 0 if args.all else 50
    ids = limited(ids, limit, json_out=args.json)
    if args.json:
        emit_json([snap.issue_object(i) for i in ids])
        return 0
    if not ids:
        print("No issues found.")
        return 0
    for issue_id in ids:
        print(issue_line(snap, issue_id))
    counts: Dict[str, int] = {}
    for issue_id in ids:
        status = snap.issues[issue_id]["status"]
        counts[status] = counts.get(status, 0) + 1
    print()
    print(RULE)
    shown = "" if len(ids) == total else f" of {total}"
    print(f"Total: {len(ids)}{shown} issues (" + ", ".join(
        f"{counts.get(s, 0)} {s.replace('_', ' ')}" for s in ("open", "in_progress")) + ")")
    print()
    print(LEGEND)
    return 0


def spans_arg(args) -> List[Any]:
    """The --created/updated/closed-after/-before filters, a date being local midnight."""
    spans = []
    for col in ("created", "updated", "closed"):
        for side in ("after", "before"):
            text = getattr(args, f"{col}_{side}")
            if text is None:
                continue
            when = timeutil.parse(text, local=True)
            if when is None:
                raise Refused(f"invalid --{col}-{side} '{text}' (use YYYY-MM-DD or a timestamp)")
            spans.append((f"{col}_at", when.isoformat(), side == "after"))
    return spans


def sort_ids(snap: Snapshot, ids: List[str], field: str, *, reverse: bool = False) -> List[str]:
    """Times newest first, the rest ascending; `reverse` turns the field round, never the ties:
    by id, or the default order for priority (bd 1.4)."""
    if field not in SORT_FIELDS:
        raise Refused(f"invalid sort field '{field}' (valid: {', '.join(SORT_FIELDS)})")
    col = SORT_FIELDS[field]
    if col == "priority":
        return sorted(ids, key=lambda i: snap.issues[i][col], reverse=reverse)
    ids = sorted(ids)
    if col.endswith("_at"):
        return sorted(ids, key=lambda i: timeutil.epoch_seconds(snap.issues[i][col])
                      if snap.issues[i][col] else 0, reverse=not reverse)
    return sorted(ids, key=lambda i: snap.issues[i][col] or "", reverse=reverse)


def cmd_children(args, start: Path) -> int:
    snap = Snapshot(connect(start))
    if args.id not in snap.issues:
        print(f'Error: no issue found matching "{args.id}"', file=sys.stderr)
        return 1
    ids = snap.select(include_closed=True, parent=args.id)
    if args.json:
        emit_json([snap.issue_object(i) for i in ids])
        return 0
    for issue_id in ids:
        print(issue_line(snap, issue_id))
    print(f"\n{len(ids)} children of {args.id}")
    return 0


def cmd_count(args, start: Path) -> int:
    snap = Snapshot(connect(start))
    note_unused_type(snap, args.type)
    ids = snap.select(statuses=statuses_arg(args),
                      include_closed=True, parent=args.parent, issue_type=args.type,
                      priority=parse_priority(args.priority), labels=labels_arg(args.label),
                      assignee=args.assignee)
    if args.by is None:
        if args.json:
            emit_object({"count": len(ids)})
        else:
            print(len(ids))
        return 0
    groups: Dict[str, int] = {}
    for issue_id in ids:
        row = snap.issues[issue_id]
        names = {"status": [row["status"]], "type": [row["issue_type"]],
                 "priority": [f"P{row['priority']}"],
                 "assignee": [row["assignee"] or "(unassigned)"],
                 "label": snap.labels.get(issue_id) or ["(no labels)"]}[args.by]
        for name in names:
            groups[name] = groups.get(name, 0) + 1
    if args.json:
        emit_object({"groups": [{"count": n, "group": g} for g, n in sorted(groups.items())],
                     "total": len(ids)})
        return 0
    print(f"Total: {len(ids)}\n")
    for name, n in sorted(groups.items()):
        print(f"{name}: {n}")
    return 0


def cmd_version(args, start: Path) -> int:
    if args.json:
        emit_object({"version": __version__, "build": PROG, "branch": "",
                     "latest_schema_migration": SCHEMA_VERSION,
                     "latest_ignored_schema_migration": 0})
    else:
        print(f"{PROG} version {__version__}")
    return 0


def cmd_blocked(args, start: Path) -> int:
    snap = Snapshot(connect(start))
    blocked = snap.blocked()
    ids = snap.ordered(blocked)
    if args.json:
        out = []
        for issue_id in ids:
            # bd's `blocked` prints a narrower object than `list` does.
            obj = {k: v for k, v in snap.issue_object(issue_id).items()
                   if k not in LINKED_OMITS}
            obj["blocked_by"] = blocked[issue_id]
            obj["blocked_by_count"] = len(blocked[issue_id])
            out.append(obj)
        emit_json(out)
        return 0
    for issue_id in ids:
        print(issue_line(snap, issue_id))
        print(f"    blocked by: {', '.join(blocked[issue_id])}")
    print()
    print(f"Blocked: {len(ids)} issues")
    return 0


SHOW_RULE = "─" * 60    # bd's line between issues in `show A B`


def cmd_show(args, start: Path) -> int:
    # Several ids as bd 1.1.2 takes them (measured): a missing one is reported and skipped, the
    # exit is 1 only when none was found, and --json is one array of the issues found.
    conn = connect(start)
    snap = Snapshot(conn, around=args.ids)      # only these issues: no whole-store load
    found = []
    for issue_id in args.ids:
        if issue_id in snap.issues:
            found.append(issue_id)
        else:
            print(f'Error fetching {issue_id}: no issue found matching "{issue_id}"',
                  file=sys.stderr)
    if not found:
        if args.json:
            emit_object({"error": "no issues found matching the provided IDs",
                         "hint": "some IDs may reference deleted/purged records with no trace left "
                                 "in the live database — try 'bd history <id>' to check"})
        return 1
    objs = {issue_id: snap.issue_object(issue_id, shape="show") for issue_id in found}
    for issue_id, obj in objs.items():
        keys = citing_memories(conn, issue_id)
        if keys:
            obj["cited_by"] = keys
    if args.json:
        emit_json([objs[issue_id] for issue_id in found])
        return 0
    for n, issue_id in enumerate(found):
        if n:
            print(f"\n{SHOW_RULE}\n")
        print_issue(snap, issue_id, objs[issue_id])
    return 0


def print_issue(snap: Snapshot, issue_id: str, obj: Dict[str, Any]) -> None:
    row = snap.issues[issue_id]
    print(f"{GLYPH[row['status']]} {issue_id} · {row['title']}   "
          f"[P{row['priority']} · {row['status'].upper()}]")
    people = [f"Owner: {row['owner']}" if row["owner"] else "",
              f"Assignee: {row['assignee']}" if row["assignee"] else "",
              f"Type: {row['issue_type']}"]
    print(" · ".join(p for p in people if p))
    dates = [f"Created: {row['created_at'][:10]}", f"Updated: {row['updated_at'][:10]}"]
    if row["defer_until"]:
        dates.append(f"Deferred until: {row['defer_until'][:10]}")
    print(" · ".join(dates))
    if row["close_reason"]:
        print(f"Close reason: {row['close_reason']}")
    for heading, col in (("DESCRIPTION", "description"), ("DESIGN", "design"),
                         ("NOTES", "notes"), ("ACCEPTANCE CRITERIA", "acceptance_criteria")):
        if row[col]:
            print(f"\n{heading}\n")
            for line in row[col].splitlines():
                print(f"  {line}")
    blocked_by = snap.blocked().get(issue_id)
    if blocked_by:
        print(f"\nBLOCKED BY\n  {', '.join(blocked_by)}")
    for heading, key in (("DEPENDS ON", "dependencies"), ("DEPENDENTS", "dependents")):
        if obj.get(key):
            print(f"\n{heading}")
            for linked in obj[key]:
                title = linked.get("title", "(missing)")
                print(f"  {linked['dependency_type']}: {linked['id']} {title}")
    if obj.get("cited_by"):
        print("\nMEMORIES THAT NAME THIS ISSUE (cairn recall KEY)")
        for key in obj["cited_by"]:
            print(f"  {key}")
    for comment in obj.get("comments", []):
        print(f"\nCOMMENT {comment['created_at'][:10]} {comment['author'] or ''}\n")
        for line in comment["text"].splitlines():
            print(f"  {line}")


def cmd_memories(args, start: Path) -> int:
    conn = connect(start)
    rows = memories(conn, args.keyword)
    if args.rank:
        return print_rank(conn, args, {r["key"] for r in rows})
    if args.json:
        out: Dict[str, Any] = {r["key"]: r["value"] for r in rows}
        out["schema_version"] = 1          # bd includes this key; consumers strip it
        emit_json(out)
        return 0
    if args.keyword:
        print(f'Memories matching "{args.keyword}":')
    else:
        print(f"Memories ({len(rows)}):")
    print()
    for row in rows:
        body = " ".join(row["value"].split())
        print(f"  {row['key']}")
        print(f"    {body[:PREVIEW]}{'...' if len(body) > PREVIEW else ''}")
        print()
    if not rows:
        print("  (none)")
    return 0


def print_rank(conn, args, keys) -> int:
    """`memories --rank`: the link graph's ranking (cairn/memgraph.py), filtered to the keyword's
    matches when one is given (the rank itself is over the whole graph)."""
    try:
        today = datetime.date.fromisoformat(args.today) if args.today else datetime.date.today()
    except ValueError:
        raise Refused(f"invalid --today '{args.today}' (expected YYYY-MM-DD)") from None
    if not 0 <= args.recency_weight <= 1:
        raise Refused(f"--recency-weight must be between 0 and 1, got {args.recency_weight}")
    if args.half_life <= 0:
        raise Refused(f"--half-life must be more than 0, got {args.half_life}")
    ranked = [r for r in memgraph.rank(conn, today, half_life=args.half_life,
                                       recency_weight=args.recency_weight) if r["key"] in keys]
    if args.limit:
        ranked = ranked[:args.limit]
    if args.json:
        emit_json(ranked)
        return 0
    print(f"{'score':>8}  {'deg':>3}  {'age':>5}  key")
    for r in ranked:
        age = "?" if r["age_days"] is None else f"{r['age_days']}d"
        flag = "  [superseded]" if r["superseded"] else ""
        print(f"{r['score']:8.4f}  {r['degree']:3d}  {age:>5}  {r['key']}{flag}")
    if not ranked:
        print("  (none)")
    return 0


def cmd_related(args, start: Path) -> int:
    conn = connect(start)
    if conn.execute("SELECT 1 FROM memories WHERE key = ?", (args.key,)).fetchone() is None:
        print(f'no memory with key "{args.key}"', file=sys.stderr)
        return 1
    if args.depth < 1:
        raise Refused(f"--depth must be 1 or more, got {args.depth}")
    items = memgraph.related(conn, args.key, depth=args.depth)
    if args.json:
        emit_json(items)
        return 0
    bodies = {r["key"]: " ".join(r["value"].split()) for r in conn.execute(
        "SELECT key, value FROM memories")}
    print(f"Links of {args.key}")
    for direction, title in (("out", "out (this memory links to)"), ("in", "in (linked from)")):
        print(f"\n{title}:")
        mine = [i for i in items if i["direction"] == direction]
        for i in mine:
            arrow = f"--{i['relation']}-->" if direction == "out" else f"<--{i['relation']}--"
            if i["kind"] == "issue":
                tail = " (issue)"
            elif not i["exists"]:
                tail = " (no such memory)"
            else:
                tail = f": {bodies[i['key']][:90]}"
            print(f"{'    ' * i['level']}{arrow} {i['key']}{tail}")
        if not mine:
            print("    (none)")
    return 0


def cmd_recall(args, start: Path) -> int:
    conn = connect(start)
    row = recall(conn, args.key)
    if args.json:
        emit_json({"found": row is not None, "key": args.key, "schema_version": 1,
                   **({"value": row["value"]} if row is not None else {})})
        return 0 if row is not None else 1
    if row is None:
        print(f'No memory with key "{args.key}"')
        return 1
    print(row["value"])
    flagged = False
    for finding in stalemod.stale_memories(conn, None, args.key)["stale"]:
        print(f"⌛ {finding['message']}", file=sys.stderr)
        flagged = True
    if flagged:
        print(settle_text(args.key), file=sys.stderr)
    return 0


def history_value(value: Any) -> str:
    """One `data` value as `history` prints it (gap-closure spec, section 3): strings and
    numbers unquoted, JSON null as `null`, booleans `true`/`false` (bool is tested before
    int), lists and objects as one sorted `json.dumps` line. A multi-line string (a notes
    snapshot, a memory body) keeps its lines; each one after the first is indented under
    its key so the next key still starts a line of its own."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value).replace("\n", "\n    ")


def history_subject_exists(conn, issue_id: Optional[str], key: Optional[str]) -> bool:
    """Whether the subject of an empty (or empty after --kind) history exists: any event of it,
    whatever its kind (a deleted issue, a key known only from its events), or an issue row, or a
    memory row or tombstone (gap-closure spec, section 3: missing only when all are absent)."""
    if issue_id is not None:
        return (conn.execute("SELECT 1 FROM events WHERE issue_id = ? LIMIT 1",
                             (issue_id,)).fetchone() is not None
                or conn.execute("SELECT 1 FROM issues WHERE id = ?", (issue_id,)).fetchone()
                is not None)
    return (conn.execute("SELECT 1 FROM events WHERE memory_key = ? LIMIT 1",
                         (key,)).fetchone() is not None
            or conn.execute("SELECT 1 FROM memories WHERE key = ?", (key,)).fetchone() is not None
            or conn.execute("SELECT 1 FROM memory_tombstones WHERE key = ?",
                            (key,)).fetchone() is not None)


def cmd_history(args, start: Path) -> int:
    # A read verb (connect, not open_writer): it answers on a shadow and on a store that is
    # behind or diverged, with the warning connect prints. Order is the recording order.
    if (args.id is None) == (args.memory is None):
        print(f"{PROG}: error: history takes an issue id or --memory KEY, exactly one",
              file=sys.stderr)
        return 2
    conn = connect(start)
    events = history_events(conn, issue_id=args.id, memory_key=args.memory, kind=args.kind)
    if not events and not history_subject_exists(conn, args.id, args.memory):
        if args.id is not None:
            print(f'Error fetching {args.id}: no issue found matching "{args.id}"',
                  file=sys.stderr)
        else:
            print(f'no memory with key "{args.memory}"', file=sys.stderr)
        return 1
    if args.limit:
        events = events[-args.limit:]
    if args.json:
        emit_json(events)
        return 0
    subject = args.id if args.id is not None else f"memory {args.memory}"
    if not events:
        print(f"No events for {args.id if args.id is not None else args.memory}")
        return 0
    print(f"History for {subject} ({len(events)} event{'' if len(events) == 1 else 's'})\n")
    for event in events:
        print(f"{event['created_at']}  {event['kind']}  actor={history_value(event['actor'])}")
        for key in sorted(event["data"] or {}):
            print(f"  {key}: {history_value(event['data'][key])}")
    return 0


def non_negative(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: '{text}'") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return value


def cmd_prime(args, start: Path) -> int:
    conn = connect(start)
    sys.stdout.write(prime.build(conn, now=timeutil.now_iso(), budget=args.budget))
    return 0


def cmd_export(args, start: Path) -> int:
    conn = connect(start)
    if args.events:
        if args.include_memories or args.all or args.allocator:
            raise Refused("--events writes the event history alone")
        lines = events_lines(conn)
        issue_count = 0
    elif args.allocator:
        if args.include_memories or args.all:
            raise Refused("--allocator writes the allocator state alone")
        if conn.execute("SELECT value FROM meta WHERE key = 'writable'").fetchone() is None:
            raise Refused("a shadow has no allocator state (bd allocates); --allocator needs "
                          "a writable store")
        seed = allocator_seed(conn)
        lines = [json.dumps(seed, indent=1, sort_keys=True)]
        issue_count = 0
    else:
        lines = export_lines(conn, bool(args.include_memories or args.all))
        issue_count = sum(1 for line in lines if line.startswith('{"_type":"issue"'))
    text = "".join(line + "\n" for line in lines)
    if not args.output:
        sys.stdout.write(text)
        return 0
    target = Path(args.output)
    temp = target.with_name(f"{target.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        write_lf(temp, text)
        replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()
    # On stderr, as bd prints it: a caller that keeps stdout (a session hook) gets no notice.
    print(f"Exported {len(lines)} events to {args.output}" if args.events
          else f"Exported the allocator state to {args.output}" if args.allocator
          else f"Exported {issue_count} issues to {args.output}", file=sys.stderr)
    return 0


def cmd_check(args, start: Path) -> int:
    conn = connect(start)
    result: Dict[str, Any] = dict(check(conn))
    stale = None
    if args.stale:
        # The checkout the store belongs to: through a worktree's redirect, the main one.
        stale = stalemod.stale_memories(conn, store_dir_or_fail(start).resolve().parent)
        result["stale"] = stale["stale"]
    if args.links:
        result["link_candidates"] = curate.link_candidates(conn)
    if args.json:
        emit_json(result)
        return 1 if result["errors"] else 0
    for message in result["errors"]:
        print(f"✗ {message}")
    for message in result["warnings"]:
        print(f"⚠ {message}")
    for message in result["notes"]:
        print(f"ℹ {message}")
    if stale is not None:
        for finding in stale["stale"]:
            print(f"⌛ {finding['message']}")
        if not stale["paths_checked"]:
            print("ℹ paths not checked: git could not list this checkout's deleted files")
        if stale["unchecked"]:
            print(f"ℹ {stale['unchecked']} memories have no recorded write time and were not checked")
    for pair in result.get("link_candidates", []):
        why = ("is named there without a link" if pair["why"] == "named" else
               f"shares {', '.join(pair['shared'])}")
        print(f"🔗 {pair['a']} and {pair['b']} are not linked: "
              + (f"the second {why}" if pair["why"] == "named" else f"each {why}"))
    counts = stats(conn)
    verdict = "✗ FAIL" if result["errors"] else "✓ OK"
    print(f"{verdict} — {counts['issues']} issues, {counts['dependencies']} dependencies, "
          f"{counts['memories']} memories, {counts['memory_edges']} memory links, "
          f"{len(result['errors'])} errors, {len(result['warnings'])} warnings"
          + (f", {len(stale['stale'])} stale anchors" if stale is not None else "")
          + (f", {len(result['link_candidates'])} link candidates" if args.links else ""))
    return 1 if result["errors"] else 0


def cmd_search(args, start: Path) -> int:
    conn = connect(start)
    kinds = ("issue",) if args.issues else ("memory",) if args.memories else searchmod.KINDS
    text = " ".join(args.query)
    try:
        rows = searchmod.search(conn, text, kinds=kinds, include_closed=not args.open,
                                limit=args.limit)
    except searchmod.SearchUnavailable as exc:
        raise Refused(str(exc)) from None
    if args.json:
        emit_json(rows)
        return 0
    if not searchmod.query_terms(text):
        raise Refused("nothing to search for: every word of the query is too common to rank by")
    for r in rows:
        if r["kind"] == "issue":
            print(f"  {r['id']}  [{r['status']}]  {r['title']}")
        else:
            print(f"  memory {r['id']}" + (f"  (linked with {r['via']})" if r["via"] else ""))
        print(f"      {r['snippet']}")
    if not rows:
        print("  (no matches)")
    return 0


def cmd_cue(args, start: Path) -> int:
    conn = connect(start)
    bodies = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM memories")}
    found = cues.matching(bodies, running=args.running or "", editing=args.editing or "")
    kind = "running" if args.running is not None else "editing"
    if args.json:
        emit_json([{"key": k, "cue": c, "value": bodies[k]} for k, c in found.items()])
        return 0
    for key, cue in found.items():
        print(f"memory {key} (when-{kind}::`{cue}`)\n    {' '.join(bodies[key].split())[:300]}")
    return 0


def cmd_import(args, start: Path) -> int:
    for option in (args.file, args.interactions, args.ledger, args.hot):
        if option and not Path(option).is_file():
            raise Refused(f"no such file: {option}")
    store = find_store_dir(start) or start / STORE_DIRNAME
    ensure_store_dir(store)
    report = importer.build_store(
        db_path(store), Path(args.file),
        interactions_path=Path(args.interactions) if args.interactions else None,
        ledger_path=Path(args.ledger) if args.ledger else None,
        hot_path=Path(args.hot) if args.hot else None,
        extra_prefixes=load_config(store).get("issue_prefixes", []))
    if args.json:
        emit_json({"counts": report.counts, "losses": report.losses,
                   "warnings": report.warnings})
    else:
        print("Imported " + ", ".join(f"{n} {k}" for k, n in report.counts.items()))
        for loss in report.losses:
            print(f"✗ {loss}")
        for warning in report.warnings:
            print(f"⚠ {warning}")
    return 1 if report.losses else 0


def cmd_shadow(args, start: Path) -> int:
    if args.action == "status":
        store = find_store_dir(start) or shadow.find_workspace(start) / STORE_DIRNAME
        data = shadow.status(store)
        if args.json:
            emit_json(data)
            return 0
        print(f"Shadow runs: {data['runs']} ({data['failed_runs']} not clean, "
              f"{data['could_not_run']} could not run)")
        print(f"Current clean streak: {data['clean_streak']} runs over "
              f"{data['clean_streak_days']} days (since {data['clean_streak_since']})")
        print(f"Exit criteria ({data['criteria']}): "
              f"{'MET' if data['criteria_met'] else 'not yet'}")
        if data["last_failure"]:
            print(f"Last not-clean run: {data['last_failure']['at']} — "
                  f"{'; '.join(data['last_failure'].get('first', []))}")
        if data["last_error"]:
            print(f"Last run that could not complete: {data['last_error']['at']} — "
                  f"{data['last_error'].get('error')}")
        if data["unreadable_log_lines"]:
            print(f"Unreadable log lines skipped: {data['unreadable_log_lines']}")
        return 0

    # bd runs where the .beads store is; the cairn store may live elsewhere (CAIRN_DIR).
    workspace = shadow.find_workspace(start)
    store = find_store_dir(start) or workspace / STORE_DIRNAME
    ensure_store_dir(store)
    losses: List[str] = []
    warnings: List[str] = []
    differences: List[str] = []
    retried = False
    if args.action == "run":
        result = shadow.run(store, workspace, args.bd,
                            args.deadline or shadow.DEFAULT_DEADLINE_SECONDS)
        differences, retried = result.differences, result.retried
        losses, warnings = result.report.losses, result.report.warnings
    else:
        deadline = shadow.Deadline(args.deadline or shadow.MANUAL_DEADLINE_SECONDS)
        if args.action == "sync":
            report, differences = shadow.sync(store, workspace, args.bd, deadline)
            losses, warnings = report.losses, report.warnings
            if not args.quiet and not args.json:
                print("Synced " + ", ".join(f"{n} {k}" for k, n in report.counts.items()))
        else:
            differences = shadow.diff(store, workspace, args.bd, deadline=deadline)

    if args.json:
        emit_json({"differences": differences, "losses": losses, "warnings": warnings,
                   "retried": retried})
    else:
        for message in differences:
            print(f"DIFF {message}")
        for message in losses:
            print(f"LOSS {message}")
        if not args.quiet:
            # Oddities in bd's own data: worth seeing, but not a disagreement.
            for message in warnings:
                print(f"WARN {message}")
            if args.action != "sync" and not differences and not losses:
                note = " after a retry (bd changed during the first attempt)" if retried else ""
                print(f"✓ cairn agrees with bd ({args.action}){note}")
    return 1 if differences or losses else 0


# -- write verbs ------------------------------------------------------------

def git_config(key: str, start: Path) -> Optional[str]:
    try:
        proc = subprocess.run(["git", "config", key], cwd=start, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() or None


def resolve_actor(args, start: Path, *, claim: bool = False) -> str:
    """--actor, else BEADS_ACTOR, else (not for a claim) git user.name, else the login name.
    A claim needs a session's own name: bd's fallback to git user.name makes every
    session the same claimant, and the compare-and-swap then protects nothing."""
    actor = getattr(args, "actor", None) or os.environ.get("BEADS_ACTOR")
    if actor:
        return actor
    if claim:
        raise Refused("a claim needs an actor: set BEADS_ACTOR or pass --actor")
    return (git_config("user.name", start) or os.environ.get("USER")
            or os.environ.get("USERNAME") or "")                       # USERNAME: Windows


def open_writer(args, start: Path, *, claim: bool = False) -> writermod.Writer:
    store = store_dir_or_fail(start)
    path = db_path(store)
    inode = os.stat(path).st_ino if path.is_file() else 0    # before the open: see writermod.Writer.__init__
    conn = open_writable(path)
    _OPEN.append(conn)
    state = syncmod.quick_state(conn, store)
    if state in (syncmod.BEHIND, syncmod.DIVERGED):
        raise Refused(f"write refused: {stale(state, conn, store)}")
    prefixes = [*load_config(store).get("issue_prefixes", []),
                *(p.strip() for p in os.environ.get(importer.ENV_PREFIXES, "").split(",") if p.strip())]
    return writermod.Writer(conn, actor=resolve_actor(args, start, claim=claim),
                  owner=git_config("user.email", start), issue_prefixes=prefixes,
                  db_file=path, db_inode=inode,
                  allow_credentials=os.environ.get("CAIRN_ALLOW_CREDENTIALS") == "1")


def report_issues(args, writer: writermod.Writer, ids: Sequence[str], verb: str, extra: str = "",
                  snap: Optional[Snapshot] = None, *, shape: str = "write",
                  single: bool = False) -> int:
    """The confirmation lines. Only --json needs a snapshot, scoped to the written issues: the
    line needs a title, and a snapshot of a 30k-issue store cost a write ten times its own
    work (workspace-7m8.24)."""
    if args.json:
        snap = snap or Snapshot(writer.conn, around=ids)
        objs = [snap.issue_object(i, shape=shape) for i in ids if i in snap.issues]
        if single:                    # bd prints one object, not an array, for these verbs
            emit_object(objs[0])
        else:
            emit_json(objs)
        return 0
    if getattr(args, "quiet", False):
        return 0
    for issue_id in ids:
        if snap is not None:
            row = snap.issues.get(issue_id)
        else:
            row = writer.conn.execute("SELECT title FROM issues WHERE id = ?",
                                      (issue_id,)).fetchone()
        title = row["title"] if row is not None else ""
        print(f"✓ {verb} {issue_id} — {title}{extra}")
    return 0


def record_prefix(store: Path, prefix: str) -> None:
    """Write the issue prefix into the tracked .cairn/config.json, so `cairn sync` in a fresh
    clone knows it without -p. Other keys are kept."""
    path = store / "config.json"
    data = load_config(store)
    if data.get("prefix") == prefix:
        return
    data["prefix"] = prefix
    write_lf(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def cmd_sync(args, start: Path) -> int:
    store = store_dir_or_fail(start) if find_store_dir(start) else start / STORE_DIRNAME
    if args.status:
        if not db_path(store).is_file():
            state, detail = syncmod.BEHIND, "no store database here yet"
        else:
            conn = connect_quiet(store)
            state, detail = syncmod.full_state(conn, store)
        if syncmod.unmerged(store) and state != syncmod.AHEAD:
            state, detail = syncmod.DIVERGED, "export files unmerged in git"
        if args.json:
            emit_json({"state": state, "detail": detail})
        else:
            print(f"{state}: {detail}")
        return {syncmod.BEHIND: 1, syncmod.DIVERGED: 2}.get(state, 0)
    try:
        result = syncmod.sync(store, hot_path=store.parent / ".claude" / "memory-hot.txt")
    except StoreError as exc:
        raise Refused(str(exc)) from exc
    if args.json:
        emit_json({"state": result.state, "detail": result.detail, "rebuilt": result.rebuilt,
                   "backup": str(result.backup) if result.backup else None,
                   "warnings": list(result.warnings)})
    elif not args.quiet:
        if result.rebuilt:
            kept = f"; the old database is {result.backup}" if result.backup else ""
            print(f"Synced {store} from {syncmod.exports_dir(store)} ({result.detail}){kept}")
            for warning in result.warnings:      # after the Synced line: the prime hook matches it
                print(f"⚠ {warning}")
        else:
            print(f"Nothing to do: {result.state}, {result.detail}")
    return 0


def cmd_merge(args, start: Path) -> int:
    store = store_dir_or_fail(start)
    shared = not os.environ.get("CAIRN_DIR") and store != nearest_store_dir(start)
    if args.staged:
        # A worktree on another checkout's store: that checkout's index says nothing about this one.
        ok = not shared and mergemod.staged_by_merge(store)
        if args.json:
            emit_json({"staged": ok})
        elif not ok:
            print(f"{PROG}: the staged store files are not ones a git operation under way here "
                  "accounts for: compare them with the store", file=sys.stderr)
        return 0 if ok else 1
    if shared:
        raise Refused(f"this worktree shares the store at {store}: merge another clone's writes in that "
                      "checkout, not here (abort this, merge there, then merge that branch here). When "
                      "both branches' writes were made on this machine, the store has them already: "
                      "regenerate the files from it (tools/refresh-beads-exports.sh)")
    try:
        result = mergemod.run_merge(store, keep=args.keep, dry_run=args.dry_run,
                                    hot_path=store.parent / ".claude" / "memory-hot.txt",
                                    actor=resolve_actor(args, start))
    except mergemod.MergeRefused as exc:
        if args.json:
            emit_json({"merged": False, "error": str(exc),
                       "conflicts": [vars(c) for c in exc.conflicts]})
            return 2
        print(f"{PROG}: merge refused: {exc}", file=sys.stderr)
        for c in exc.conflicts:
            print(f"  ✗ {c.line()}", file=sys.stderr)
        if any(c.keepable for c in exc.conflicts):
            print("  `cairn merge --keep mine` or `--keep other` settles the ones not marked; the "
                  "rest need one side changed by hand after aborting the git operation.", file=sys.stderr)
        return 2
    except StoreError as exc:
        if args.json:
            emit_json({"merged": False, "error": str(exc), "conflicts": []})
            return 2
        raise Refused(str(exc)) from exc
    if args.json:
        emit_json({"merged": result.applied or args.dry_run, "operation": result.operation,
                   "mine": result.mine, "events_added": result.added_events,
                   "kept": result.kept,
                   "warnings": list(result.warnings), "dry_run": args.dry_run})
        return 0
    what = "Would merge" if args.dry_run else "Merged"
    print(f"{what} ({result.operation}; mine is {result.mine}): "
          f"{result.added_events} events from the other side")
    for k in result.kept:
        print(f"  kept {k}")
    for w in result.warnings:
        print(f"⚠ {w}")
    if result.applied:
        print(f"The four store files are written and staged. Finish with git {result.operation} "
              "--continue, then run `cairn sync`: the store itself is unchanged until then.")
        if result.operation == "rebase":
            print("They hold the store writes of the whole branch: `git rebase --skip` of a later "
                  "commit does not take its writes out.")
    return 0


def connect_quiet(store: Path) -> sqlite3.Connection:
    conn = open_db(db_path(store))
    _OPEN.append(conn)
    return conn


def cmd_init(args, start: Path) -> int:
    # CAIRN_DIR names the store directory for every verb, init included.
    store = Path(os.environ["CAIRN_DIR"]) if os.environ.get("CAIRN_DIR") else start / STORE_DIRNAME
    if db_path(store).exists():
        raise Refused(f"{db_path(store)} already exists")
    sources = (args.seed, args.interactions, args.events, args.ledger, args.hot)
    if not args.source and any(sources):
        raise Refused("--seed, --interactions, --events, --ledger and --hot need --from")
    for option in (args.source, *sources):
        if option and not Path(option).is_file():
            raise Refused(f"no such file: {option}")
    ensure_store_dir(store)
    record_prefix(store, args.prefix)
    if not args.source:
        init_store(db_path(store), args.prefix).close()
        if not args.quiet:
            print(f"Initialised a writable cairn store at {store} (prefix {args.prefix})")
        return 0
    report = importer.build_writable(
        db_path(store), Path(args.source), args.prefix,
        seed_path=Path(args.seed) if args.seed else None, bd_version=args.bd_version,
        interactions_path=Path(args.interactions) if args.interactions else None,
        events_path=Path(args.events) if args.events else None,
        ledger_path=Path(args.ledger) if args.ledger else None,
        hot_path=Path(args.hot) if args.hot else None,
        extra_prefixes=load_config(store).get("issue_prefixes", []))
    conn = open_db(db_path(store))
    try:
        bd_version = conn.execute("SELECT value FROM meta WHERE key = 'bd_version'").fetchone()
    finally:
        conn.close()
    bd_version = bd_version[0] if bd_version else None
    layout = ("byte-identical to the source" if report.byte_identical else
              "equal in content to the source; layout differs (the tracked export will be "
              "rewritten once)")
    if args.json:
        emit_json({"store": str(store), "counts": report.counts, "warnings": report.warnings,
                   "byte_identical": report.byte_identical, "bd_version": bd_version})
    elif not args.quiet:
        print(f"Initialised a writable cairn store at {store} (prefix {args.prefix}) from "
              f"{args.source}: " + ", ".join(f"{n} {k}" for k, n in report.counts.items()))
        print(f"✓ Verified: its export is {layout}. Source bd version: "
              f"{bd_version or 'unknown (pass --seed or --bd-version)'}")
        for warning in report.warnings:
            print(f"⚠ {warning}")
    return 0


def cmd_migrate(args, start: Path) -> int:
    store = find_store_dir(start)
    if store is None:
        raise Refused(f"no {STORE_DIRNAME}/ store found from {start} upwards")
    before, after, backup = migrate(db_path(store))
    if args.json:
        emit_json({"from": before, "to": after, "backup": str(backup) if backup else None})
    elif backup is None:
        print(f"{db_path(store)} is at schema version {after}; nothing to do")
    else:
        print(f"Migrated {db_path(store)} from schema version {before} to {after} "
              f"(backup: {backup})")
    return 0


def cmd_seed_from_dolt(args, start: Path) -> int:
    try:
        seed = doltseed.read_seed(Path(args.source), args.dolt)
    except doltseed.DoltError as exc:
        raise Refused(str(exc)) from exc
    text = json.dumps(seed, indent=1, sort_keys=True) + "\n"
    if args.output:
        write_lf(Path(args.output), text)
        print(f"Seed written to {args.output}: bd {seed['bd_version'] or 'version unknown'}, "
              f"{len(seed['used_ids'])} ids ever issued ({len(seed['deleted_ids'])} deleted), "
              f"{len(seed['child_counters'])} child counters", file=sys.stderr)
        for note in seed["notes"]:
            print(f"⚠ {note}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def cmd_history_from_dolt(args, start: Path) -> int:
    output = Path(args.output)
    if output.exists():
        raise Refused(f"{output} exists; this verb writes a new file (on a store that is already "
                      "cairn, the history is spliced into its events file by hand, never "
                      "written over it)")
    export = [r for _, r in importer.read_jsonl(Path(args.export))]
    try:
        with dolthistory.dolt_copy(Path(args.source), args.dolt) as (repo, query):
            events, manifest = dolthistory.read_history(query, export=export, source=str(repo))
    except doltseed.DoltError as exc:
        raise Refused(str(exc)) from exc
    earlier = (dolthistory.interactions_events(Path(args.interactions))
               if args.interactions else [])
    merged = dolthistory.merge(events, earlier, manifest)
    manifest["written"] = {"events": len(merged), "from_dolt": len(merged) - len(earlier),
                           "from_interactions": len(earlier)}
    dolthistory.write_events(merged, Path(args.output))
    text = dolthistory.manifest_json(manifest) + "\n"
    if args.manifest:
        write_lf(Path(args.manifest), text)
    else:
        sys.stderr.write(text)
    print(f"History written to {args.output}: {len(merged)} events ({len(merged) - len(earlier)} "
          f"from Dolt, {len(earlier)} from interactions); load it with "
          f"`cairn init --from EXPORT --seed SEED --events {args.output}`", file=sys.stderr)
    for warning in manifest["warnings"]:
        print(f"⚠ {warning}", file=sys.stderr)
    return 0


def read_text_arg(path: Optional[str]) -> Optional[str]:
    if path is None:
        return None
    if path == "-":
        if os.name == "nt" and hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8")            # else the code page, as no file here is
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc.strerror}") from exc


def body_arg(args) -> Optional[str]:
    body = read_text_arg(getattr(args, "body_file", None))
    if body is not None and args.description is not None:
        raise Refused("--description and --body-file both given")
    return body if body is not None else args.description


def labels_arg(values: Optional[List[str]]) -> List[str]:
    return [x.strip() for v in values or [] for x in v.split(",") if x.strip()]


def cmd_create(args, start: Path) -> int:
    title = args.title or args.title_pos
    if args.title and args.title_pos and args.title != args.title_pos:
        raise Refused("title given twice")
    writer = open_writer(args, start)
    new_id = writer.create(
        title or "", description=body_arg(args), design=args.design,
        acceptance=args.acceptance, notes=args.notes,
        priority=2 if args.priority is None else parse_priority(args.priority),
        issue_type=args.type or "task", parent=args.parent, issue_id=args.id,
        labels=labels_arg(args.labels), assignee=args.assignee, defer=args.defer)
    if args.silent:
        print(new_id)
        return 0
    if args.json:
        emit_object(Snapshot(writer.conn, around=[new_id]).issue_object(new_id, shape="write"))
        return 0
    if not args.quiet:
        print(f"✓ Created issue: {new_id} — {title}")
    return 0


def cmd_update(args, start: Path) -> int:
    writer = open_writer(args, start, claim=args.claim)
    for issue_id in args.ids:
        writer.update(issue_id, claim=args.claim, title=args.title, description=body_arg(args),
                      design=args.design, acceptance=args.acceptance, notes=args.notes,
                      append_notes=args.append_notes,
                      priority=None if args.priority is None else parse_priority(args.priority),
                      issue_type=args.type, status=args.status, assignee=args.assignee,
                      add_labels=labels_arg(args.add_label),
                      remove_labels=labels_arg(args.remove_label), defer=args.defer,
                      force=args.force, clear_notes=args.clear_notes,
                      set_metadata=args.set_metadata or [],
                      unset_metadata=args.unset_metadata or [])
    code = report_issues(args, writer, args.ids, "Updated issue:")
    if args.status == "closed":
        remind_of_memories(writer, args.ids)
    return code


CLOSE_REMINDER_MAX = 5


def settle_text(key: str) -> str:
    """What to do about a memory that may be out of date, the correction first: with only
    `verify` spelled out, agents ran it on memories that were wrong (trial, 2026-12-22)."""
    return (f"  Out of date: cairn remember --key {key} 'corrected text'   (or cairn forget {key})\n"
            f"  Still true exactly as written: cairn verify {key}")


def remind_of_memories(writer: writermod.Writer, closed: Sequence[str]) -> None:
    """On stderr, the memories that name an issue just closed and were not written or verified
    around now. The one closing it knows whether they still hold; whoever recalls them later
    does not. The same findings as `check --stale`, at the moment they arise."""
    conn, bodies = writer.conn, {}
    for issue_id in closed:                # cheap first: most closes have no memory to name
        bodies.update((r["key"], r["value"]) for r in conn.execute(
            "SELECT key, value FROM memories WHERE instr(value, ?)", (issue_id,)))
    if not bodies:
        return
    named: Dict[str, List[str]] = {}
    for finding in stalemod.stale_memories(conn, None)["stale"]:
        if finding["target"] in closed:
            named.setdefault(finding["key"], []).append(finding["target"])
    if not named:
        return
    print("⌛ Memories that name what you closed. Is each still true now?", file=sys.stderr)
    for key in list(named)[:CLOSE_REMINDER_MAX]:
        body = " ".join(bodies[key].split())
        at = body.find(named[key][0])
        lo, hi = max(0, at - 90), at + len(named[key][0]) + 50
        text = ("…" if lo else "") + body[lo:hi].strip() + ("…" if hi < len(body) else "")
        print(f"    {key} ({', '.join(named[key])}): {text}", file=sys.stderr)
    if len(named) > CLOSE_REMINDER_MAX:
        print(f"    and {len(named) - CLOSE_REMINDER_MAX} more: cairn check --stale", file=sys.stderr)
    print(settle_text("KEY"), file=sys.stderr)


def cmd_close(args, start: Path) -> int:
    writer = open_writer(args, start)
    before = set(Snapshot(writer.conn).ready(now=timeutil.now_iso())) if args.suggest_next else set()
    closed = [i for i in args.ids if writer.close(i, args.reason, force=args.force)]
    for issue_id in args.ids:
        if issue_id not in closed and not args.json:
            print(f"{issue_id} was already closed; unchanged")
    snap = Snapshot(writer.conn) if args.suggest_next and not args.json else None
    code = report_issues(args, writer, closed, "Closed", f": {args.reason or 'Closed'}", snap)
    if snap is not None:
        newly = [i for i in snap.ready(now=timeutil.now_iso()) if i not in before]
        for issue_id in newly:
            print(f"  now ready: {issue_line(snap, issue_id)}")
    remind_of_memories(writer, closed)
    return code


def cmd_reopen(args, start: Path) -> int:
    writer = open_writer(args, start)
    for issue_id in args.ids:
        writer.reopen(issue_id, force=args.force)
    return report_issues(args, writer, args.ids, "Reopened")


def cmd_note(args, start: Path) -> int:
    text = read_text_arg(args.file) if args.file else args.text
    if not text or (args.file and args.text):
        raise Refused("note needs exactly one of <text> or --file")
    writer = open_writer(args, start)
    writer.note(args.id, text.rstrip("\n"))
    return report_issues(args, writer, [args.id], "Note added to", single=True)


def cmd_comment(args, start: Path) -> int:
    writer = open_writer(args, start)
    comment_id = writer.comment(args.id, args.text)
    if args.json:
        row = writer.conn.execute("SELECT * FROM comments WHERE id = ?", (comment_id,)).fetchone()
        emit_object({k: row[k] for k in ("id", "issue_id", "author", "text", "created_at")})
        return 0
    return report_issues(args, writer, [args.id], "Comment added to")


def cmd_comments(args, start: Path) -> int:
    """bd's two shapes: `comments <id>` lists, `comments add <id> <text>` writes."""
    words = args.words
    if words[0] == "add":
        if len(words) != 3:
            raise Refused("usage: comments add <id> <text>")
        args.id, args.text, args.verb = words[1], words[2], "comment"
        return cmd_comment(args, start)
    if len(words) != 1:
        raise Refused("usage: comments <id>  |  comments add <id> <text>")
    snap = Snapshot(connect(start))
    issue_id = words[0]
    if issue_id not in snap.issues:
        print(f'Error: no issue found matching "{issue_id}"', file=sys.stderr)
        return 1
    rows = snap.comments.get(issue_id, [])
    if args.json:
        emit_json([{"id": c["id"], "issue_id": c["issue_id"], "author": c["author"],
                    "text": c["text"], "created_at": c["created_at"]} for c in rows])
        return 0
    if not rows:
        print(f"No comments on {issue_id}")
    for c in rows:
        print(f"[{c['author'] or ''}] {c['created_at']}\n  {c['text']}")
    return 0


def cmd_defer(args, start: Path) -> int:
    writer = open_writer(args, start)
    for issue_id in args.ids:
        if args.verb == "defer":
            writer.defer(issue_id, args.until, force=args.force)
        else:
            writer.undefer(issue_id)
    return report_issues(args, writer, args.ids,
                         "Deferred" if args.verb == "defer" else "Undeferred")


def cmd_delete(args, start: Path) -> int:
    if not args.force:
        raise Refused(f"delete is permanent; repeat with --force to delete {', '.join(args.ids)}")
    writer = open_writer(args, start)
    removed = 0
    for issue_id in args.ids:
        edges = writer.delete(issue_id)
        removed += edges
        if not args.json:
            print(f"✓ Deleted {issue_id} (removed {edges} dependency link(s))")
    if args.json:
        # references_updated: cairn leaves mentions in other issues' text alone (README).
        out = {"dependencies_removed": removed, "references_updated": 0}
        emit_object({"deleted": args.ids[0], **out} if len(args.ids) == 1 else
                    {"deleted": args.ids, "deleted_ids": args.ids,
                     "deleted_count": len(args.ids), **out})
    return 0


def cmd_dep_list(args, start: Path) -> int:
    if args.depends_on:
        raise Refused("dep list takes one issue id")
    snap = Snapshot(connect(start))
    if args.issue not in snap.issues:
        print(f'Error: no issue found matching "{args.issue}"', file=sys.stderr)
        return 1
    up = args.direction == "up"
    edges = (snap.dependents_of if up else snap.deps_of).get(args.issue, [])
    linked = [snap._linked(d["issue_id" if up else "depends_on_id"], d["type"]) for d in edges
              if args.type in (None, d["type"])]
    if args.json:
        emit_json(linked)
        return 0
    for obj in linked:
        about = (f"{obj['title']} [P{obj['priority']}] ({obj['status']})" if "title" in obj
                 else "(missing)")
        print(f"  {obj['id']}: {about} via {obj['dependency_type']}")
    if not linked:
        print(f"{args.issue} has no {'dependents' if up else 'dependencies'}")
    return 0


def cmd_link(args, start: Path) -> int:
    args.action = "add"
    return cmd_dep(args, start)


def cmd_label(args, start: Path) -> int:
    """bd's shapes: `label add|remove ID... LABEL[,LABEL]`, `label list ID`, `label list-all`."""
    words = args.words
    if args.action in ("list", "list-all"):
        snap = Snapshot(connect(start))
        if args.action == "list-all":
            counts: Dict[str, int] = {}
            for labels in snap.labels.values():
                for label in labels:
                    counts[label] = counts.get(label, 0) + 1
            if args.json:
                emit_json([{"label": k, "count": n} for k, n in sorted(counts.items())])
            else:
                for label, n in sorted(counts.items()):
                    print(f"  {label}  ({n} issues)")
            return 0
        if len(words) != 1:
            raise Refused("usage: label list <id>")
        if words[0] not in snap.issues:
            print(f'Error: no issue found matching "{words[0]}"', file=sys.stderr)
            return 1
        labels = list(snap.labels.get(words[0], []))
        if args.json:
            emit_json(labels)
        else:
            print("\n".join(f"  - {x}" for x in labels) or f"{words[0]} has no labels")
        return 0
    if len(words) < 2:
        raise Refused(f"usage: label {args.action} <id>... <label>[,<label>]")
    writer = open_writer(args, start)
    add = args.action == "add"
    try:
        done = writer.label(words[:-1], labels_arg([words[-1]]), add=add)
    except writermod.WriteConflict as exc:             # a label typed as an id, say: nothing was changed
        if "no issue found" not in str(exc):
            raise
        raise writermod.WriteConflict(f"{exc} (several labels go in one comma-separated argument: "
                                      f"label {args.action} ID a,b)") from exc
    out = [{"issue_id": issue_id, "label": label, "status":
            "unchanged" if not changed else "added" if add else "removed"} for issue_id, label, changed in done]
    if args.json:
        emit_json(out)
    elif not args.quiet:
        for item in out:
            print(f"✓ {item['issue_id']}: label '{item['label']}' {item['status']}")
    return 0


def cmd_shorthand(args, start: Path) -> int:
    """`assign ID WHO`, `priority ID P`, `tag ID LABEL`: `update` with one field."""
    writer = open_writer(args, start)
    if args.verb == "assign":
        writer.update(args.id, assignee=args.value, force=args.force)
    elif args.verb == "priority":
        writer.update(args.id, priority=parse_priority(args.value))
    else:
        writer.update(args.id, add_labels=labels_arg([args.value]))
    return report_issues(args, writer, [args.id], "Updated issue:", single=True)


def cmd_quick(args, start: Path) -> int:
    writer = open_writer(args, start)
    print(writer.create(" ".join(args.title), issue_type=args.type or "task",
                        priority=2 if args.priority is None else parse_priority(args.priority),
                        labels=labels_arg(args.labels)))
    return 0


def cmd_unclaim(args, start: Path) -> int:
    writer = open_writer(args, start)
    for issue_id in args.ids:
        writer.unclaim(issue_id, force=args.force)
    return report_issues(args, writer, args.ids, "Unclaimed")


def cmd_dep(args, start: Path) -> int:
    if args.action == "list":
        return cmd_dep_list(args, start)
    if not args.depends_on:
        raise Refused(f"usage: dep {args.action} <issue> <depends-on>")
    args.type = args.type or "blocks"
    writer = open_writer(args, start)
    if args.action == "add":
        added = writer.dep_add(args.issue, args.depends_on, args.type)
        result = {"issue_id": args.issue, "depends_on_id": args.depends_on, "type": args.type,
                  "status": "added" if added else "exists"}
        text = (f"✓ Added dependency: {args.issue} depends on {args.depends_on} ({args.type})"
                if added else f"{args.issue} already depends on {args.depends_on} ({args.type})")
    else:
        removed = writer.dep_remove(args.issue, args.depends_on)
        result = {"issue_id": args.issue, "depends_on_id": args.depends_on,
                  "status": "removed", "removed": bool(removed)}
        text = f"✓ Removed dependency: {args.issue} no longer depends on {args.depends_on}"
    if args.json:
        emit_object(result)
    elif not args.quiet:
        print(text)
    return 0


def cmd_remember(args, start: Path) -> int:
    writer = open_writer(args, start)
    new, related, near = writer.remember(args.key or "", args.value, force=args.force)
    if args.json:
        emit_object({"action": "remembered" if new else "updated", "key": args.key,
                     "value": args.value})
    elif not args.quiet:
        print(f"{'Remembered' if new else 'Updated'} [{args.key}]: {args.value[:PREVIEW]}")
    if near and not args.quiet:
        print(f"note: nearly duplicates memory '{near}' (stored: with this few words the "
              "overlap is no proof); "
              f"if it adds to that memory, merge it in (cairn recall {near}, then cairn remember "
              f"--key {near} \"<merged>\") and forget this key", file=sys.stderr)
    if not args.quiet:
        for found in links.parse_edges({args.key: args.value})[1]:
            print(f"⚠ {links.unknown_type_message(*found)}; the types are "
                  f"{', '.join(links.EDGE_TYPES)}", file=sys.stderr)
    if related and not args.quiet:
        links_hint = " ".join(f"[[{k}]]" for k in related)
        print(f"note: related to {links_hint} but links to no memory; add the link that "
              "holds (supersedes::, depends-on::, contradicts:: where the relation is causal) "
              f"with cairn remember --key {args.key}", file=sys.stderr)
    return 0


def cmd_verify(args, start: Path) -> int:
    open_writer(args, start).verify(args.key, args.note)
    if args.json:
        emit_object({"action": "verified", "key": args.key})
    elif not args.quiet:
        print(f"Verified [{args.key}]")
    return 0


def cmd_forget(args, start: Path) -> int:
    writer = open_writer(args, start)
    old = writer.forget(args.key)
    if args.json:
        emit_object({"deleted": "true", "key": args.key})
    elif not args.quiet:
        print(f"Forgot [{args.key}]: {old[:PREVIEW]}")
    return 0


# -- argument parsing -------------------------------------------------------

class _NotBuilt:
    """Stands in for the parser of a verb that was not asked for."""

    def add_argument(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    set_defaults = add_argument

    def add_mutually_exclusive_group(self, **_kwargs: Any) -> "_NotBuilt":
        return self


def build_parser(only: Optional[str] = None) -> argparse.ArgumentParser:
    """The command line. With `only`, just that verb's part: the thirty-odd verbs take 13 ms to build,
    more than most of them take to answer (workspace-fbwp)."""
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Agent-facing work and memory store: a read-only shadow of bd, "
                    "or a writable store of its own (cairn init).")
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument("-C", "--directory", help="run as if started in this directory")
    parser.add_argument("--json", action="store_true", help="print JSON")
    # bd accepts --json before or after the verb. SUPPRESS keeps a verb-level
    # parser from resetting a --json given before the verb.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="print JSON")
    verbs = parser.add_subparsers(dest="verb", metavar="<verb>")

    class _Sub:
        @staticmethod
        def add_parser(name: str, **kwargs: Any) -> Any:
            if only is not None and name != only:
                return _NotBuilt()
            return verbs.add_parser(name, parents=[common], **kwargs)

    sub = _Sub()

    sub.add_parser("where", help="show the resolved store").set_defaults(func=cmd_where)
    sub.add_parser("stats", help="store statistics").set_defaults(func=cmd_stats)

    p = sub.add_parser("ready", help="issues ready to work (open, not blocked, not deferred)")
    p.add_argument("-n", "--limit", type=int, default=100)
    p.add_argument("-p", "--priority")
    p.add_argument("-t", "--type")
    p.add_argument("--parent", help="only descendants of this issue")
    p.add_argument("-a", "--assignee")
    p.add_argument("-u", "--unassigned", action="store_true")
    p.add_argument("--include-deferred", action="store_true")
    p.add_argument("--claim", action="store_true",
                   help="claim the first ready issue (writable stores only)")
    p.add_argument("--actor")
    p.set_defaults(func=cmd_ready)

    p = sub.add_parser("list", help="list issues (closed hidden unless --all or --status)")
    p.add_argument("-s", "--status", help="comma-separated stored statuses")
    p.add_argument("--all", action="store_true", help="include closed issues")
    p.add_argument("-n", "--limit", type=int,
                   help="at most N, 0 for all (default 50; with --all, all)")
    p.add_argument("-a", "--assignee")
    p.add_argument("--no-assignee", action="store_true")
    p.add_argument("--sort", metavar="FIELD", help=", ".join(SORT_FIELDS))
    p.add_argument("-r", "--reverse", action="store_true")
    for name in ("created", "updated", "closed"):
        for side in ("after", "before"):
            p.add_argument(f"--{name}-{side}", metavar="DATE")
    p.add_argument("--parent", help="only direct children of this issue")
    p.add_argument("-t", "--type")
    p.add_argument("-p", "--priority")
    p.add_argument("-l", "--label", action="append")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("children", help="direct children of an issue, closed ones too")
    p.add_argument("id")
    p.set_defaults(func=cmd_children)

    p = sub.add_parser("count", help="count issues, closed ones too (--by-status, --by-label, ...)")
    p.add_argument("-s", "--status")
    p.add_argument("-a", "--assignee")
    p.add_argument("-t", "--type")
    p.add_argument("-p", "--priority")
    p.add_argument("-l", "--label", action="append")
    p.add_argument("--parent")
    group = p.add_mutually_exclusive_group()
    for by in ("status", "priority", "type", "assignee", "label"):
        group.add_argument(f"--by-{by}", dest="by", action="store_const", const=by)
    p.set_defaults(func=cmd_count)

    sub.add_parser("status", help="store statistics (bd's name for stats)").set_defaults(
        func=cmd_stats)
    sub.add_parser("version", help="cairn's version").set_defaults(func=cmd_version)

    sub.add_parser("blocked", help="blocked issues and what blocks them").set_defaults(
        func=cmd_blocked)

    p = sub.add_parser("show", help="issues in full")
    p.add_argument("ids", nargs="+", metavar="id")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("memories", help="list or search memories (--rank: by the link graph)")
    p.add_argument("keyword", nargs="?")
    p.add_argument("--rank", action="store_true",
                   help="rank by links and recency, highest first (bd-memgraph's rank)")
    p.add_argument("-n", "--limit", type=non_negative, default=0,
                   help="with --rank: only the top N (0: all)")
    p.add_argument("--half-life", type=float, default=90, help="with --rank: recency half-life, days")
    p.add_argument("--recency-weight", type=float, default=0.5,
                   help="with --rank: 0 = links only, 1 = links times recency")
    p.add_argument("--today", help="with --rank: the reference date, YYYY-MM-DD")
    p.set_defaults(func=cmd_memories)

    p = sub.add_parser("related", help="the links of one memory, out and in (--depth: walk them)")
    p.add_argument("key")
    p.add_argument("--depth", type=non_negative, default=1, help="hops to walk (default 1)")
    p.set_defaults(func=cmd_related)

    p = sub.add_parser("recall", help="print one memory by key")
    p.add_argument("key")
    p.set_defaults(func=cmd_recall)

    p = sub.add_parser("history", help="events of one issue, or of one memory key (--memory), "
                                       "oldest first")
    p.add_argument("id", nargs="?", help="issue id")
    p.add_argument("--memory", metavar="KEY", help="a memory key instead of an issue")
    p.add_argument("--kind", help="only events of this kind (created, field_change, "
                                  "memory_set, ...)")
    p.add_argument("--limit", type=non_negative, default=0,
                   help="only the newest N, printed oldest first (0: all)")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("prime", help="session priming payload, held to a byte budget")
    p.add_argument("--budget", type=int, default=prime.DEFAULT_BUDGET if only in (None, "prime") else 0)
    p.set_defaults(func=cmd_prime)

    p = sub.add_parser("export", help="JSONL export in bd's row format, sorted")
    p.add_argument("-o", "--output")
    p.add_argument("--include-memories", action="store_true")
    p.add_argument("--all", action="store_true")
    p.add_argument("--allocator", action="store_true",
                   help="write the allocator state (ids ever issued, child counters) as a seed "
                        "for `init --from ... --seed`, instead of rows")
    p.add_argument("--events", action="store_true",
                   help="write the event history (one JSON line per event, oldest first) for "
                        "`init --from ... --events`, instead of rows")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("check", help="referential integrity of issues and memory links")
    p.add_argument("--stale", action="store_true",
                   help="also list memories naming an issue closed, or a path git deleted, "
                        "after the memory last changed (does not change the exit code)")
    p.add_argument("--links", action="store_true",
                   help="also list pairs of memories that look related and are not linked, to read "
                        "and judge (does not change the exit code)")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("cue", help="the memories that say they apply to this command or file "
                                   "(when-running::`...`, when-editing::`...` in the body)")
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--running", metavar="COMMAND", help="a shell command about to run")
    what.add_argument("--editing", metavar="PATH", help="a file about to be changed")
    p.set_defaults(func=cmd_cue)

    p = sub.add_parser("search", help="ranked full-text search over issues and memories "
                                      "(BM25; any word may match) and the memories linked with the best ones")
    p.add_argument("query", nargs="+")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--issues", action="store_true", help="issues only")
    which.add_argument("--memories", action="store_true", help="memories only")
    p.add_argument("--open", action="store_true", help="leave closed issues out")
    p.add_argument("-n", "--limit", type=non_negative, default=10, help="at most N (0: all)")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("import", help="build the store from a bd JSONL export")
    p.add_argument("file")
    p.add_argument("--interactions", help="bd interactions.jsonl (becomes the event history)")
    p.add_argument("--ledger", help="bd-memgraph ledger (memory timestamps and deletions)")
    p.add_argument("--hot", help="hot list: one memory key per line")
    p.set_defaults(func=cmd_import)

    if only in (None, "shadow"):             # its help names constants of a module of its own
        p = sub.add_parser("shadow", help="mirror bd and compare answers with it")
        p.add_argument("action", choices=("sync", "diff", "run", "status"))
        p.add_argument("--bd", default="bd", help="bd executable (default: bd)")
        p.add_argument("-q", "--quiet", action="store_true",
                       help="print nothing when cairn and bd agree")
        p.add_argument("--deadline", type=float, metavar="SECONDS",
                       help=f"time budget for all bd calls (run: "
                            f"{shadow.DEFAULT_DEADLINE_SECONDS:g}s, sync/diff: "
                            f"{shadow.MANUAL_DEADLINE_SECONDS:g}s)")
        p.set_defaults(func=cmd_shadow)

    # Write verbs: writable stores only (cairn init).
    def writer_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        w = sub.add_parser(name, help=help_text)
        w.add_argument("--actor", help="who writes (default: $BEADS_ACTOR)")
        # bd's global flags that agents type after the verb; meaningless here.
        w.add_argument("--sandbox", action="store_true", help=argparse.SUPPRESS)
        w.add_argument("-q", "--quiet", action="store_true", help="print nothing on success")
        return w

    p = writer_parser("init", "create a writable store in this directory")
    p.add_argument("-p", "--prefix", required=True, help="issue id prefix")
    p.add_argument("--from", dest="source", metavar="EXPORT",
                   help="build it from a `bd export --all` file (the cutover from bd)")
    p.add_argument("--seed", help="allocator seed from `cairn seed-from-dolt` (ids bd "
                                  "deleted, bd's child counters)")
    p.add_argument("--interactions", help="bd interactions.jsonl (becomes the event history)")
    p.add_argument("--events", help="a `cairn export --events` file (the tracked "
                                    ".beads/events.jsonl): the event history comes back")
    p.add_argument("--ledger", help="bd-memgraph ledger (memory timestamps and deletions)")
    p.add_argument("--hot", help="hot list: one memory key per line")
    p.add_argument("--bd-version", help="the bd version that wrote EXPORT (default: from "
                                        "the seed); recorded, not trusted for checks")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("migrate", help="bring a writable store to this build's schema")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("seed-from-dolt", help="read the allocator seed from a copy of "
                                              "bd's Dolt store")
    p.add_argument("source", help="the .beads directory or the Dolt repository in it")
    p.add_argument("--dolt", default="dolt", help="dolt executable (bd ships none)")
    p.add_argument("-o", "--output", help="write the seed here (default: stdout)")
    p.set_defaults(func=cmd_seed_from_dolt)

    p = sub.add_parser("history-from-dolt", help="read bd's history (memory versions, issue "
                                                 "changes, deletions) from a copy of its Dolt "
                                                 "store as an events file for init --events")
    p.add_argument("source", help="the .beads directory or the Dolt repository in it")
    p.add_argument("--dolt", default="dolt", help="dolt executable (bd ships none)")
    p.add_argument("--interactions", help="bd interactions.jsonl, merged in by time")
    p.add_argument("--export", required=True, help="the bd export (`bd export --all`) taken with this Dolt "
                                    "store: the history must end at it (every memory body and "
                                    "issue column), or the read fails")
    p.add_argument("-o", "--output", required=True, help="the events file to write")
    p.add_argument("--manifest", help="write what was carried and left behind here "
                                      "(default: stderr)")
    p.set_defaults(func=cmd_history_from_dolt)

    def issue_fields(w: argparse.ArgumentParser) -> None:
        w.add_argument("-d", "--description")
        w.add_argument("--design")
        w.add_argument("--acceptance")
        w.add_argument("--notes")
        w.add_argument("-p", "--priority")
        w.add_argument("-t", "--type")
        w.add_argument("-a", "--assignee")

    p = writer_parser("create", "create an issue")
    p.add_argument("title_pos", nargs="?", metavar="title")
    p.add_argument("--title")
    issue_fields(p)
    p.add_argument("--parent")
    p.add_argument("--id")
    p.add_argument("-l", "--labels", action="append")
    p.add_argument("--body-file", help="read the description from a file ('-' = stdin)")
    p.add_argument("--defer", metavar="DATE", help="create deferred until DATE")
    p.add_argument("--silent", action="store_true", help="print only the new id")
    p.add_argument("--force", action="store_true",
                   help="accepted for bd's sake; an id that was ever used is still refused")
    p.set_defaults(func=cmd_create)

    p = writer_parser("q", "quick capture: create an issue, print only its id")
    p.add_argument("title", nargs="+")
    p.add_argument("-p", "--priority")
    p.add_argument("-t", "--type")
    p.add_argument("-l", "--labels", action="append")
    p.set_defaults(func=cmd_quick)

    for name, value, text in (("assign", "assignee", "set the assignee ('' clears it)"),
                              ("priority", "priority", "set the priority"),
                              ("tag", "label", "add a label")):
        p = writer_parser(name, text)
        p.add_argument("id")
        p.add_argument("value", metavar=value)
        if name == "assign":
            p.add_argument("--force", action="store_true", help="take it from its holder")
        p.set_defaults(func=cmd_shorthand)

    p = writer_parser("unclaim", "release a claim: no assignee, status open")
    p.add_argument("ids", nargs="+")
    p.add_argument("--force", action="store_true", help="also when another actor holds it")
    p.set_defaults(func=cmd_unclaim)

    p = writer_parser("label", "label add|remove <id>... <label>[,<label>] | list <id> | list-all")
    p.add_argument("action", choices=("add", "remove", "list", "list-all"))
    p.add_argument("words", nargs="*", metavar="arg")
    p.set_defaults(func=cmd_label)

    p = writer_parser("link", "link <a> <b>: a depends on b")
    p.add_argument("issue")
    p.add_argument("depends_on")
    p.add_argument("-t", "--type", default="blocks")
    p.set_defaults(func=cmd_link)

    p = writer_parser("update", "change issues")
    p.add_argument("ids", nargs="+")
    p.add_argument("--title")
    issue_fields(p)
    p.add_argument("--append-notes")
    p.add_argument("--clear-notes", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="replace existing notes, take an issue from its holder, close over what "
                        "`close` refuses")
    p.add_argument("--set-metadata", action="append", metavar="KEY=VALUE")
    p.add_argument("--unset-metadata", action="append", metavar="KEY")
    p.add_argument("-s", "--status")
    p.add_argument("--claim", action="store_true")
    p.add_argument("--add-label", action="append")
    p.add_argument("--remove-label", action="append")
    p.add_argument("--body-file", help="read the description from a file ('-' = stdin)")
    p.add_argument("--defer", metavar="DATE", help="defer until DATE (as `defer --until`)")
    p.set_defaults(func=cmd_update)

    p = writer_parser("close", "close issues")
    p.add_argument("ids", nargs="+")
    p.add_argument("-r", "--reason")
    p.add_argument("-f", "--force", action="store_true",
                   help="close over open blockers, open children or another's claim")
    p.add_argument("--suggest-next", action="store_true",
                   help="after closing, list issues this close made ready")
    p.set_defaults(func=cmd_close)

    p = writer_parser("reopen", "reopen issues")
    p.add_argument("ids", nargs="+")
    p.add_argument("--force", action="store_true", help="also when another actor holds it")
    p.set_defaults(func=cmd_reopen)

    p = writer_parser("note", "append a line to an issue's notes")
    p.add_argument("id")
    p.add_argument("text", nargs="?")
    p.add_argument("--file", help="read the note from a file ('-' = stdin)")
    p.set_defaults(func=cmd_note)

    p = writer_parser("comment", "add a comment")
    p.add_argument("id")
    p.add_argument("text")
    p.set_defaults(func=cmd_comment, action="add")

    p = writer_parser("comments", "comments <id> (list) | comments add <id> <text>")
    p.add_argument("words", nargs="+", metavar="add <id> <text> | <id>")
    p.set_defaults(func=cmd_comments)

    for name in ("defer", "undefer"):
        p = writer_parser(name, f"{name} issues")
        p.add_argument("ids", nargs="+")
        if name == "defer":
            p.add_argument("--until")
            p.add_argument("--force", action="store_true", help="also when another actor holds it")
        p.set_defaults(func=cmd_defer)

    p = writer_parser("delete", "delete issues permanently (--force)")
    p.add_argument("ids", nargs="+")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = writer_parser("dep", "add or remove a dependency, or list an issue's")
    p.add_argument("action", choices=("add", "remove", "rm", "list"))
    p.add_argument("issue")
    p.add_argument("depends_on", nargs="?")
    p.add_argument("-t", "--type", help="default for add: blocks; for list: every type")
    p.add_argument("--direction", choices=("down", "up"), default="down",
                   help="list: down = dependencies, up = dependents")
    p.set_defaults(func=cmd_dep)

    p = writer_parser("remember", "set a memory (--key required)")
    p.add_argument("value")
    p.add_argument("--key")
    p.add_argument("--force", action="store_true",
                   help="store a body that is a near-duplicate of another key")
    p.set_defaults(func=cmd_remember)

    p = sub.add_parser("sync", help="bring the store up to the tracked exports a pull brought in "
                       "(a fresh clone builds it); refused when two clones both wrote (see merge)")
    p.add_argument("--status", action="store_true",
                   help="say equal / ahead / behind / diverged; exit 1 behind, 2 diverged")
    p.add_argument("-q", "--quiet", action="store_true", help="print nothing on success")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("merge", help="join two clones' stores during the git merge or rebase "
                       "that met them; all or nothing, refused on any contested change")
    p.add_argument("--keep", choices=("mine", "other"),
                   help="settle contested plain issue fields (and the status group) with this "
                        "side's value; never id collisions, deletes, memory bodies or notes")
    p.add_argument("--actor", help="who settles with --keep (default: $BEADS_ACTOR)")
    p.add_argument("--dry-run", action="store_true", help="check and report; write nothing")
    p.add_argument("--staged", action="store_true",
                   help="only ask whether the git operation under way accounts for the staged store "
                        "files, so that the store may follow after the commit (exit 0) or not (1); for a pre-commit hook")
    p.set_defaults(func=cmd_merge)

    p = writer_parser("verify", "record that a memory was checked and still holds")
    p.add_argument("key")
    p.add_argument("--note", help="what was checked")
    p.set_defaults(func=cmd_verify)

    p = writer_parser("forget", "delete a memory")
    p.add_argument("key")
    p.set_defaults(func=cmd_forget)
    return parser


def _first_verb(argv: Sequence[str]) -> Optional[str]:
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
        elif arg in ("-C", "--directory"):
            skip_value = True
        elif not arg.startswith("-"):
            return arg
    return None


def _reader_gone(exc: OSError) -> bool:
    """Whether stdout's reader closed the pipe. Windows calls that EINVAL, as it does other things: there
    it counts only when stdout is a pipe that takes nothing any more."""
    if isinstance(exc, BrokenPipeError):
        return True
    if os.name != "nt" or exc.errno != errno.EINVAL or exc.filename is not None:
        return False
    try:
        fd = sys.stdout.fileno()
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
        os.write(fd, b"\n")
    except OSError:
        return True
    return False


def _plain_verb(argv: Sequence[str]) -> Optional[str]:
    """The verb, when nothing but -C DIR and --json comes before it; None when argparse has to see
    every verb to answer (--help, an unknown verb, an abbreviated or misspelt option)."""
    rest = list(argv)
    while rest and rest[0] in ("--json", "-C", "--directory"):
        del rest[:1 if rest[0] == "--json" else 2]
    return rest[0] if rest and rest[0] in VERBS else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):      # glyphs must not crash an ASCII locale
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                # \n also on Windows: `cairn export > file` must be what `-o file` writes
                reconfigure(encoding="utf-8", errors="replace", newline="\n")
            except (ValueError, OSError):
                pass

    verb = _first_verb(argv)
    if verb in UNSUPPORTED_VERBS:
        return refuse_write(verb)

    parser = build_parser(_plain_verb(argv))
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    start = Path(args.directory) if args.directory else Path.cwd()

    # A supervisor's SIGTERM would otherwise end the process without running
    # `finally` blocks, leaving a temporary export and database behind.
    def terminate(signum, _frame):
        raise SystemExit(128 + signum)
    previous = None
    try:
        previous = signal.signal(signal.SIGTERM, terminate)
    except (ValueError, OSError):            # not the main thread
        pass
    try:
        code = args.func(args, start)
        sys.stdout.flush()      # a reader that went away surfaces here, not at interpreter exit
        return code
    except (StoreError, Refused) as exc:
        print(f"{PROG}: error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        if not _reader_gone(exc):
            print(f"{PROG}: error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        # The reader closed the pipe (`| head`). End quietly, as a process killed by SIGPIPE does
        # and bd does: exit 141. Point stdout at /dev/null so the interpreter's final flush of
        # what is still buffered does not print "Exception ignored ... BrokenPipeError".
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):          # stdout is not a file (a test's capture)
            pass
        return 141
    except sqlite3.Error as exc:
        print(f"{PROG}: error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    # Named last: naming them imports their modules, which `cairn cue` outside any store must not pay for.
    except (importer.SourceError, shadow.BdError, writermod.WriteRefused) as exc:
        print(f"{PROG}: error: {exc}", file=sys.stderr)
        return 2
    except writermod.WriteConflict as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:        # broad on purpose: see the exit-code note at the top
        if os.environ.get("CAIRN_DEBUG"):
            raise
        print(f"{PROG}: internal error: {type(exc).__name__}: {exc} "
              "(set CAIRN_DEBUG=1 for a traceback)", file=sys.stderr)
        return 2
    finally:
        while _OPEN:
            _OPEN.pop().close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
