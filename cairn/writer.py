"""Writes. Only on stores made by `cairn init` (meta `writable`); a shadow rebuilt
from bd is refused by `store.open_writable`.

Every write is one transaction, opened with BEGIN IMMEDIATE so two writers
serialise on the database lock (busy_timeout makes the second one wait) instead
of failing on a lock upgrade. The history row for a change is inserted in the
same transaction as the change: a mutation without its event cannot commit.

Semantics follow bd 1.4.2 (measured 2026-12-22 on throwaway stores; the older
measurements on 1.1.2 still hold where not named), with these deliberate differences:
  - `--claim` is refused without an actor (bd falls back to git user.name,
    which collapses every session into one claimant);
  - stored status `blocked` cannot be written (blocked-ness is computed from
    dependencies); bd accepts it;
  - a second parent is refused; bd accepts it;
  - `create --id` with an id that exists or ever existed is refused; bd
    silently REPLACES the issue;
  - `delete` without --force is refused (exit 2); bd prints a preview, exit 0;
  - `delete` does not rewrite mentions of the id in other issues' text; bd does;
  - `remember` requires a key (the session hooks' admission rule);
  - closing a closed issue is a no-op, as in bd, but without bd's exit 0 text;
  - `dep add` refuses a cycle through `blocks` and `parent-child` edges taken
    together (an epic that depends on its own child; a parent-child loop). bd
    1.1.2 walks blocks edges only and accepts both (measured), which leaves
    every member blocked for good: a blocked parent blocks its children;
  - `update --status closed` closes as `close` does: refused over an open
    blocker (the override is `close --force`), the default reason written, a
    closed issue left as it is (bd not measured);
  - no verb takes an issue in progress from another actor without --force: not
    `update --status`, `update --defer`, `defer` or `reopen` either, which would
    otherwise be ways round what `close` and `--assignee` refuse (bd not
    measured); `update --claim --force` takes it over in one step.
Measured and matched: a deferred or closed issue is not claimable; `close`
refuses an issue with an open blocker unless forced; since bd
1.3 a claim held by someone else, or an open child, refuses it too.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import admission, credentials, links, timeutil
from .eventdata import APPEND_FIELDS, field_change_data
from .importer import ISSUE_COLUMNS, body_hash
from .queries import BLOCKING_TYPE, PARENT_TYPE, Snapshot
from .store import STATUSES, get_meta

ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
MIN_WIDTH = 3
TRIES_PER_WIDTH = 64
DEP_TYPES = (BLOCKING_TYPE, PARENT_TYPE, "related", "discovered-from")
# The edges an issue waits along: on its blockers, and on its parent's (queries.blocked).
CYCLE_TYPES = (BLOCKING_TYPE, PARENT_TYPE)
FIELD_COLUMNS = ("title", "description", "design", "acceptance_criteria", "notes",
                 "priority", "issue_type", "assignee", "status", "defer_until")
DEFAULT_CLOSE_REASON = "Closed"
# What _set may write: every issue column but the key and the timestamp _set itself moves.
_SETTABLE = frozenset(ISSUE_COLUMNS) - {"id", "updated_at"}


class WriteRefused(Exception):
    """cairn will not do this (exit 2)."""


class WriteConflict(Exception):
    """Not found, or the state does not allow it (exit 1): a claim held by
    another actor, a closed issue claimed."""


def now_iso() -> str:
    return timeutil.now_iso()


RELATIVE_RE = re.compile(r"^([+-]?)(\d+)(min|h|d|w|m|y)$")
STEPS = {"min": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1),
         "w": timedelta(weeks=1)}
# bd 1.4 holds these for a claim it granted (its lease); they end with the claim.
LEASE_FIELDS = ("lease_expires_at", "heartbeat_at")
METADATA_KEY_RE = re.compile(r"^[^=\s]+$")


def add_months(when: datetime, months: int) -> datetime:
    """Calendar months, a day past the month's end running over (Jan 31 + 1m is Mar 3), as
    Go's AddDate, which bd uses."""
    year, month = divmod(when.year * 12 + when.month - 1 + months, 12)
    return when.replace(year=year, month=month + 1, day=1) + timedelta(days=when.day - 1)


def metadata_value(text: str) -> Any:
    """`--set-metadata k=v` as bd types it (measured on 1.4.2): a JSON number, true, false and
    null keep their type; everything else, quotes and braces included, is the text."""
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if isinstance(value, (str, list, dict)) or value != value or value in (
            float("inf"), float("-inf")):
        return text
    return value


def parse_when(text: str) -> str:
    """A defer date as bd 1.4 accepts it (measured on 1.4.2): an ISO date or timestamp, an
    offset `[+-]N` with unit min, h, d, w, m (months) or y, or `tomorrow` (now + 24 h). A
    value without a zone is LOCAL time, so a date is local midnight: bd >= 1.3.4 reads it so
    (1.1.2 took it as UTC). Not taken: bd's natural language beyond `tomorrow`. Parsed BEFORE
    a transaction opens, so a bad date never leaves half a write behind."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    value = text.strip().lower()
    match = RELATIVE_RE.match(value)
    if match:
        n, unit = int(match.group(1) + match.group(2)), match.group(3)
        try:
            when = now + STEPS[unit] * n if unit in STEPS else add_months(
                now, n * (12 if unit == "y" else 1))
        except (OverflowError, ValueError):
            raise WriteRefused(f"not a date: {text!r} is out of range") from None
    elif value == "tomorrow":
        when = now + timedelta(days=1)
    else:
        parsed = timeutil.parse(text, local=True)
        if parsed is None:
            raise WriteRefused(f"not a date: {text!r} (use YYYY-MM-DD, a timestamp, "
                               "+N with min, h, d, w, m or y, or tomorrow)")
        when = parsed
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def uuid7() -> str:
    """A time-ordered UUID (RFC 9562 version 7, sub-millisecond precision in
    rand_a), as bd uses for comment ids. Comments are listed by (created_at, id)
    and created_at has whole seconds, so the id has to keep creation order."""
    ns = time.time_ns()
    ms, sub = divmod(ns, 1_000_000)
    rand_a = sub * 4096 // 1_000_000
    rand_b = secrets.randbits(62)
    value = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(int=value))


class Writer:
    def __init__(self, conn: sqlite3.Connection, *, actor: str, owner: Optional[str] = None,
                 issue_prefixes: Sequence[str] = (), clock=now_iso,
                 db_file: Optional[Path] = None, db_inode: Optional[int] = None,
                 allow_credentials: bool = False) -> None:
        if not actor:
            raise WriteRefused("no actor (set BEADS_ACTOR or pass --actor)")
        self.conn = conn
        self.allow_credentials = allow_credentials
        self.actor = actor
        self.owner = owner or None
        self.prefix = get_meta(conn, "prefix") or ""
        self.issue_prefixes = [self.prefix, *issue_prefixes]
        self.clock = clock
        # A file that was replaced under an open connection (`cairn sync` did that before 0.13.1, and
        # another version may be running) is the old store: a write must not land there. `db_inode` is the file's inode from
        # BEFORE `conn` was opened: read here, it can already be the new file's (workspace-jmgr).
        self.db_file = db_file
        self.db_inode = db_inode
        if db_file is not None and db_inode is None:
            raise ValueError("db_file needs the db_inode it had before it was opened")

    # -- plumbing -----------------------------------------------------------

    @contextlib.contextmanager
    def transaction(self) -> Iterator[str]:
        """BEGIN IMMEDIATE ... COMMIT; yields the transaction's timestamp."""
        self.conn.execute("BEGIN IMMEDIATE")
        if self.db_file is not None and os.stat(self.db_file).st_ino != self.db_inode:
            self.conn.execute("ROLLBACK")
            raise WriteConflict("the store was replaced by `cairn sync` while this write waited; "
                                "run it again")
        try:
            yield self.clock()
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def _screen(self, **fields: Any) -> None:
        """Refuse new text that holds a credential. Only what the caller wrote is looked at: a
        rewrite that takes one out must pass, though the event keeps the old text."""
        if self.allow_credentials:
            return
        for field, value in fields.items():
            for text in value if isinstance(value, (list, tuple)) else (value,):
                kind = credentials.found(text)
                if kind:
                    raise WriteRefused(
                        f"the {field.replace('_', ' ')} seems to hold {kind}; nothing was written. What is stored "
                        "here reaches git and is hard to take out again: leave the value out and say "
                        "where it is kept. If it is not a credential, run the command again with "
                        "CAIRN_ALLOW_CREDENTIALS=1")

    def _event(self, now: str, kind: str, data: Dict[str, Any], *,
               issue_id: Optional[str] = None, memory_key: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT INTO events(id, kind, issue_id, memory_key, actor, created_at, data) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"ev-{uuid.uuid4().hex}", kind, issue_id, memory_key, self.actor, now,
             json.dumps(data, sort_keys=True)))

    def _has_field_event(self, issue_id: str, field: str) -> bool:
        """Whether the history already holds a field_change of `field` on this issue, so a
        notes append can be rebuilt from the events before it (eventdata)."""
        return self.conn.execute(
            "SELECT 1 FROM events WHERE issue_id = ? AND kind = 'field_change' "
            "AND json_extract(data, '$.field') = ? LIMIT 1", (issue_id, field)).fetchone() is not None

    def _issue(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is None:
            raise WriteConflict(f'no issue found matching "{issue_id}"')
        return row

    def _set(self, now: str, row: sqlite3.Row, changes: Dict[str, Any],
             reason: Optional[str] = None) -> Dict[str, Any]:
        """Apply column changes; one field_change event per column that changed
        (bd's audit vocabulary; a notes append records only its tail, eventdata).
        updated_at moves only when something changed."""
        # Column names cannot be bound as parameters, so they are checked against the schema's.
        unknown = sorted(set(changes) - _SETTABLE - {"updated_at"})
        if unknown:
            raise ValueError(f"not a settable issue column: {unknown}")
        changed = {k: v for k, v in changes.items() if k != "updated_at" and row[k] != v}
        if not changed:
            return {}
        sets = ", ".join(f"{k} = ?" for k in changed)
        self.conn.execute(f"UPDATE issues SET {sets}, updated_at = ? WHERE id = ?",  # noqa: S608 — names checked against _SETTABLE, values bound
                          (*changed.values(), now, row["id"]))
        for col, new in changed.items():
            data = field_change_data(col, row[col], new,
                                     anchored=col not in APPEND_FIELDS
                                     or self._has_field_event(row["id"], col))
            if reason is not None and col == "status":
                data["reason"] = reason
            self._event(now, "field_change", data, issue_id=row["id"])
        if {"assignee", "status"} & set(changed):
            self._end_lease(now, row)
        return changed

    def _end_lease(self, now: str, row: sqlite3.Row) -> None:
        """An imported lease belongs to the claim bd granted. cairn grants none, so a change of
        holder or status drops it rather than exporting it as live."""
        extra = json.loads(row["extra"]) if row["extra"] else {}
        if any(extra.pop(field, None) is not None for field in LEASE_FIELDS):
            for field in LEASE_FIELDS:
                extra.pop(field, None)
            self._write_extra(now, row["id"], extra)

    # -- ids ----------------------------------------------------------------

    def _taken(self, issue_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM issues WHERE id = ? UNION ALL SELECT 1 FROM used_ids WHERE id = ?",
            (issue_id, issue_id)).fetchone() is not None

    def _root_width(self) -> int:
        stem = f"{self.prefix}-"
        width = MIN_WIDTH
        for (issue_id,) in self.conn.execute(
                "SELECT id FROM issues UNION SELECT id FROM used_ids"):
            if issue_id.startswith(stem) and "." not in issue_id:
                width = max(width, len(issue_id) - len(stem))
        return width

    def _new_root_id(self) -> str:
        width = self._root_width()
        while True:
            for _ in range(TRIES_PER_WIDTH):
                candidate = f"{self.prefix}-" + "".join(
                    secrets.choice(ALPHABET) for _ in range(width))
                if not self._taken(candidate):
                    return candidate
            width += 1          # this width is (nearly) used up: widen, never reuse

    def _new_child_id(self, parent: str) -> str:
        """parent.N with N one past both the stored counter and every child
        number this store has seen, so a number is never issued twice."""
        pattern = re.compile(re.escape(parent) + r"\.(\d+)$")
        seen = [int(m.group(1)) for (i,) in self.conn.execute(
            "SELECT id FROM issues UNION SELECT id FROM used_ids") if (m := pattern.match(i))]
        row = self.conn.execute("SELECT next_n FROM id_counters WHERE parent_id = ?",
                                (parent,)).fetchone()
        n = max([row["next_n"] if row else 1, *(s + 1 for s in seen)])
        self.conn.execute(
            "INSERT INTO id_counters(parent_id, next_n) VALUES (?, ?) "
            "ON CONFLICT(parent_id) DO UPDATE SET next_n = excluded.next_n", (parent, n + 1))
        return f"{parent}.{n}"

    # -- issues -------------------------------------------------------------

    def create(self, title: str, *, description: Optional[str] = None,
               design: Optional[str] = None, acceptance: Optional[str] = None,
               notes: Optional[str] = None, priority: int = 2, issue_type: str = "task",
               parent: Optional[str] = None, issue_id: Optional[str] = None,
               labels: Sequence[str] = (), assignee: Optional[str] = None,
               defer: Optional[str] = None) -> str:
        self._screen(title=title, description=description, design=design, acceptance=acceptance,
                     notes=notes, label=labels, assignee=assignee)
        defer_until = parse_when(defer) if defer else None
        if not title or not title.strip():
            raise WriteRefused("a title is required")
        if not 0 <= priority <= 4:
            raise WriteRefused(f"invalid priority {priority} (expected 0-4)")
        with self.transaction() as now:
            if issue_id is not None:
                if parent is not None:
                    raise WriteRefused("--id and --parent cannot be combined (as in bd)")
                if not issue_id.startswith(f"{self.prefix}-"):
                    raise WriteRefused(f"id {issue_id} is not under this store's prefix "
                                       f"'{self.prefix}-'")
                if self._taken(issue_id):
                    raise WriteRefused(
                        f"id {issue_id} exists or existed in this store; refused "
                        "(bd would silently replace the issue)")
                new_id = issue_id
            elif parent is not None:
                self._issue(parent)
                new_id = self._new_child_id(parent)
            else:
                new_id = self._new_root_id()
            self.conn.execute(
                "INSERT INTO issues(id, title, description, design, acceptance_criteria, notes, "
                "status, priority, issue_type, assignee, owner, created_at, created_by, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)",
                (new_id, title, description or None, design or None, acceptance or None,
                 notes or None, priority, issue_type, assignee or None, self.owner, now,
                 self.actor, now))
            self.conn.execute("INSERT INTO used_ids(id, created_at) VALUES (?, ?)", (new_id, now))
            for label in dict.fromkeys(labels):
                self.conn.execute("INSERT INTO labels(issue_id, label) VALUES (?, ?)",
                                  (new_id, label))
            if parent is not None:
                self._insert_dep(now, new_id, parent, PARENT_TYPE)
            self._event(now, "created", {"title": title, "parent": parent},
                        issue_id=new_id)
            if defer_until:
                row = self._issue(new_id)
                changes = self._status_changes(now, row, "deferred")
                changes["defer_until"] = defer_until
                self._set(now, row, changes)
        return new_id

    def update(self, issue_id: str, *, claim: bool = False, title: Optional[str] = None,
               description: Optional[str] = None, design: Optional[str] = None,
               acceptance: Optional[str] = None, notes: Optional[str] = None,
               append_notes: Optional[str] = None, priority: Optional[int] = None,
               issue_type: Optional[str] = None, status: Optional[str] = None,
               assignee: Optional[str] = None, add_labels: Sequence[str] = (),
               remove_labels: Sequence[str] = (), defer: Optional[str] = None,
               force: bool = False, clear_notes: bool = False,
               set_metadata: Sequence[str] = (), unset_metadata: Sequence[str] = ()) -> None:
        """`force` overrides what bd >= 1.3 refuses without it: taking an in-progress issue
        from its holder, replacing notes that are there (bd >= 1.4), and what `close` refuses."""
        self._screen(title=title, description=description, design=design, acceptance=acceptance,
                     notes=notes, note=append_notes, label=add_labels, assignee=assignee,
                     metadata=set_metadata)
        defer_until = parse_when(defer) if defer else None
        if notes is not None and append_notes is not None:
            raise WriteConflict("cannot specify both --notes and --append-notes")
        if notes is not None and clear_notes:
            raise WriteConflict("cannot specify both --notes and --clear-notes")
        if notes == "":
            raise WriteConflict('--notes "" would clear the notes field (an empty command '
                                "substitution is the usual accident); use --clear-notes to clear "
                                "it deliberately")
        metadata: Dict[str, Any] = {}
        for item in set_metadata:
            key, eq, value = item.partition("=")
            if not eq or not METADATA_KEY_RE.match(key):
                raise WriteConflict(f'invalid --set-metadata: expected key=value, got "{item}"')
            metadata[key] = metadata_value(value)
        if status is not None:
            self._check_status(status)
        if priority is not None and not 0 <= priority <= 4:
            raise WriteRefused(f"invalid priority {priority} (expected 0-4)")
        with self.transaction() as now:
            row = self._issue(issue_id)
            if claim:
                self._claim(now, row, force=force)
                row = self._issue(issue_id)
            changes: Dict[str, Any] = {}
            close_reason: Optional[str] = None
            for col, value in (("title", title), ("description", description),
                               ("design", design), ("acceptance_criteria", acceptance),
                               ("priority", priority), ("issue_type", issue_type)):
                if value is not None:
                    changes[col] = value
            if assignee is not None:
                if (assignee or None) != row["assignee"] and not force:
                    self._refuse_other_holder(row, "reassign")
                changes["assignee"] = assignee or None
            if notes is not None:
                if row["notes"] and row["notes"] != notes and not force:
                    raise WriteConflict(
                        f"{issue_id}: --notes would replace existing notes; use --force to "
                        "overwrite (or --append-notes to preserve history)")
                changes["notes"] = notes
            elif clear_notes:
                changes["notes"] = None
            if append_notes is not None:
                base = changes.get("notes", row["notes"])
                changes["notes"] = f"{base}\n{append_notes}" if base else append_notes
            if status == "closed":
                # The same close as `close`, not a way round its refusal.
                if row["status"] != "closed":
                    if not force:
                        self._refuse_close(row, override="--force")
                    changes.update(self._status_changes(now, row, status))
                    changes["close_reason"] = close_reason = DEFAULT_CLOSE_REASON
            elif status is not None:
                if status != row["status"] and not force:
                    self._refuse_other_holder(row, "change the status of")
                changes.update(self._status_changes(now, row, status))
            if defer_until:
                if status not in (None, "deferred"):
                    raise WriteRefused("--defer and --status together: pick one")
                if not force:
                    self._refuse_other_holder(row, "defer")
                changes.update(self._status_changes(now, row, "deferred"))
                changes["defer_until"] = defer_until
            self._set(now, row, changes, reason=close_reason)
            if metadata or unset_metadata:
                self._set_metadata(now, issue_id, metadata, unset_metadata)
            for label in dict.fromkeys(add_labels):
                if self.conn.execute("INSERT OR IGNORE INTO labels(issue_id, label) VALUES (?, ?)",
                                     (issue_id, label)).rowcount:
                    self._label_event(now, issue_id, "label_added", label)
            for label in dict.fromkeys(remove_labels):
                if self.conn.execute("DELETE FROM labels WHERE issue_id = ? AND label = ?",
                                     (issue_id, label)).rowcount:
                    self._label_event(now, issue_id, "label_removed", label)

    def _set_metadata(self, now: str, issue_id: str, changes: Dict[str, Any],
                      unset: Sequence[str]) -> None:
        """Metadata has no column: it lives in `extra`, where an import puts bd's."""
        extra = json.loads(self._issue(issue_id)["extra"] or "{}")
        old = extra.get("metadata") or {}
        new = {k: v for k, v in {**old, **changes}.items() if k not in unset}
        if json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True):
            return
        extra.pop("metadata", None)
        if new:
            extra["metadata"] = new
        self._write_extra(now, issue_id, extra)
        self._event(now, "field_change", {"field": "metadata", "old_value": old or None,
                                          "new_value": new or None}, issue_id=issue_id)

    def _write_extra(self, now: str, issue_id: str, extra: Dict[str, Any]) -> None:
        self.conn.execute("UPDATE issues SET extra = ?, updated_at = ? WHERE id = ?",
                          (json.dumps(extra, sort_keys=True) if extra else None, now, issue_id))

    def _label_event(self, now: str, issue_id: str, kind: str, label: str) -> None:
        self.conn.execute("UPDATE issues SET updated_at = ? WHERE id = ?", (now, issue_id))
        self._event(now, kind, {"label": label}, issue_id=issue_id)

    @staticmethod
    def _check_status(status: str) -> None:
        if status == "blocked":
            raise WriteRefused("status 'blocked' cannot be set: blocked-ness is computed from "
                               "dependencies — add a blocker with `dep add` instead")
        if status not in STATUSES:
            raise WriteRefused(f"unknown status '{status}' (expected one of "
                               f"{', '.join(s for s in STATUSES if s != 'blocked')})")

    def _status_changes(self, now: str, row: sqlite3.Row, status: str) -> Dict[str, Any]:
        """Columns that move with a status (measured on bd 1.1.2): in_progress
        stamps started_at once; closed stamps closed_at; leaving closed clears
        closed_at and close_reason; leaving deferred clears defer_until."""
        changes: Dict[str, Any] = {"status": status}
        if status == "in_progress" and not row["started_at"]:
            changes["started_at"] = now
        if status == "closed":
            changes["closed_at"] = now
        elif row["status"] == "closed":
            changes.update(closed_at=None, close_reason=None)
        if status != "deferred" and row["status"] == "deferred":
            changes["defer_until"] = None
        return changes

    def _claim(self, now: str, row: sqlite3.Row, *, force: bool = False) -> None:
        """Compare-and-swap on the assignee: succeeds when the issue is neither
        closed nor deferred (bd 1.1.2 refuses both) and is unassigned or already
        this actor's. Overwrites another actor only with `force`. Re-claiming one's own
        in-progress issue changes nothing and writes nothing."""
        if row["assignee"] == self.actor and row["status"] == "in_progress":
            return
        cur = self.conn.execute(
            "UPDATE issues SET assignee = ?, status = 'in_progress', "
            "started_at = COALESCE(started_at, ?), updated_at = ? "
            "WHERE id = ? AND status NOT IN ('closed', 'deferred') "
            "AND (assignee IS NULL OR assignee = '' OR assignee = ? OR ?)",
            (self.actor, now, now, row["id"], self.actor, force))
        if cur.rowcount != 1:
            fresh = self._issue(row["id"])
            if fresh["status"] in ("closed", "deferred"):
                raise WriteConflict(f"issue {row['id']} not claimable: status {fresh['status']}")
            raise WriteConflict(f"issue {row['id']} already claimed by {fresh['assignee']}")
        self._end_lease(now, row)
        if not row["started_at"]:
            self._event(now, "field_change",
                        {"field": "started_at", "old_value": None, "new_value": now},
                        issue_id=row["id"])
        for col, new in (("assignee", self.actor), ("status", "in_progress")):
            if row[col] != new:
                self._event(now, "field_change",
                            {"field": col, "old_value": row[col], "new_value": new},
                            issue_id=row["id"])

    def claim_ready(self, **filters: Any) -> Optional[str]:
        """`ready --claim`: claim the first issue `ready` with the same filters
        would list, under the same CAS. An issue assigned to someone else is
        skipped, as bd 1.1.2 does (measured)."""
        with self.transaction() as now:
            ids = Snapshot(self.conn).ready(now=now, **filters)
            for issue_id in ids:
                row = self._issue(issue_id)
                if row["assignee"] in (None, "", self.actor):
                    self._claim(now, row)
                    return issue_id
        return None

    def close(self, issue_id: str, reason: Optional[str] = None, *,
              force: bool = False) -> bool:
        """False when the issue was already closed: bd 1.1.2 leaves it untouched
        (measured), reason and all. Unless forced, refused as bd >= 1.3 refuses it: over an
        open `blocks` dependency, over an open child, and on an issue in progress under
        another actor."""
        self._screen(reason=reason)
        with self.transaction() as now:
            row = self._issue(issue_id)
            if row["status"] == "closed":
                return False
            if not force:
                self._refuse_close(row, override="--force")
            changes = self._status_changes(now, row, "closed")
            changes["close_reason"] = reason or DEFAULT_CLOSE_REASON
            self._set(now, row, changes, reason=changes["close_reason"])
        return True

    def _refuse_other_holder(self, row: sqlite3.Row, what: str) -> None:
        """bd >= 1.3 (measured): only a claim that is live, an issue in progress, is protected."""
        if row["status"] == "in_progress" and row["assignee"] not in (None, "", self.actor):
            raise WriteConflict(
                f"cannot {what} {row['id']}: held by \"{row['assignee']}\" (in_progress), actor "
                f"is \"{self.actor}\"; pass --force only if that claim is abandoned or its "
                "holder agrees")

    def _refuse_close(self, row: sqlite3.Row, *, override: str) -> None:
        self._refuse_other_holder(row, "close")
        self._refuse_open_blockers(row["id"], override=override)
        children = self.conn.execute(
            "SELECT COUNT(*) FROM dependencies d JOIN issues i ON i.id = d.issue_id "
            "WHERE d.depends_on_id = ? AND d.type = ? AND i.status != 'closed'",
            (row["id"], PARENT_TYPE)).fetchone()[0]
        if children:
            raise WriteConflict(f"cannot close {row['id']}: {children} open child issue(s); close "
                                f"children first or use {override} to override")

    def _refuse_open_blockers(self, issue_id: str, *, override: Optional[str] = None) -> None:
        """An open `blocks` dependency refuses a close, whichever verb asks for it."""
        open_blockers = [r[0] for r in self.conn.execute(
            "SELECT d.depends_on_id FROM dependencies d JOIN issues i "
            "ON i.id = d.depends_on_id WHERE d.issue_id = ? AND d.type = 'blocks' "
            "AND i.status != 'closed' ORDER BY d.depends_on_id", (issue_id,))]
        if open_blockers:
            raise WriteConflict(
                f"cannot close {issue_id}: blocked by open issues "
                f"[{', '.join(open_blockers)}] "
                f"(use {override or f'`cairn close {issue_id} --force`'} to override)")

    def reopen(self, issue_id: str, *, force: bool = False) -> None:
        with self.transaction() as now:
            row = self._issue(issue_id)
            if not force:
                self._refuse_other_holder(row, "reopen")
            self._set(now, row, self._status_changes(now, row, "open"))

    def unclaim(self, issue_id: str, *, force: bool = False) -> None:
        """Release a claim: no assignee, status open (bd >= 1.3)."""
        with self.transaction() as now:
            row = self._issue(issue_id)
            if row["status"] == "closed":
                raise WriteConflict(f"cannot unclaim closed issue {issue_id}")
            if not row["assignee"]:
                raise WriteConflict(f"issue {issue_id} is not assigned")
            if row["assignee"] != self.actor and not force:
                raise WriteConflict(f"cannot unclaim {issue_id}: held by \"{row['assignee']}\", "
                                    f"actor is \"{self.actor}\" (--force releases it anyway)")
            changes = (self._status_changes(now, row, "open")
                       if row["status"] == "in_progress" else {})
            changes["assignee"] = None
            self._set(now, row, changes)

    def label(self, issue_ids: Sequence[str], labels: Sequence[str], *, add: bool) -> List[Tuple[str, str, bool]]:
        """Add or remove every label on every issue, all or nothing; (issue, label, whether it changed)."""
        if not all(label.strip() for label in labels):
            raise WriteRefused("an empty label")
        if add:
            self._screen(label=labels)
        out = []
        with self.transaction() as now:
            for issue_id in issue_ids:
                self._issue(issue_id)
                for label in labels:
                    changed = bool(self.conn.execute(
                        "INSERT OR IGNORE INTO labels(issue_id, label) VALUES (?, ?)" if add else
                        "DELETE FROM labels WHERE issue_id = ? AND label = ?", (issue_id, label)).rowcount)
                    if changed:
                        self._label_event(now, issue_id, "label_added" if add else "label_removed", label)
                    out.append((issue_id, label, changed))
        return out

    def defer(self, issue_id: str, until: Optional[str] = None, *, force: bool = False) -> None:
        """Without a date the issue is parked until `undefer`, as in bd."""
        defer_until = parse_when(until) if until else None
        with self.transaction() as now:
            row = self._issue(issue_id)
            if not force:
                self._refuse_other_holder(row, "defer")
            changes = self._status_changes(now, row, "deferred")
            changes["defer_until"] = defer_until
            self._set(now, row, changes)

    def undefer(self, issue_id: str) -> None:
        with self.transaction() as now:
            row = self._issue(issue_id)
            changes = self._status_changes(now, row, "open") if row["status"] == "deferred" else {}
            changes["defer_until"] = None
            self._set(now, row, changes)

    def note(self, issue_id: str, text: str) -> None:
        self.update(issue_id, append_notes=text)

    def comment(self, issue_id: str, text: str) -> str:
        if not text:
            raise WriteRefused("an empty comment")
        self._screen(comment=text)
        with self.transaction() as now:
            self._issue(issue_id)
            comment_id = uuid7()
            self.conn.execute(
                "INSERT INTO comments(id, issue_id, author, text, created_at) VALUES (?, ?, ?, ?, ?)",
                (comment_id, issue_id, self.actor, text, now))
            self.conn.execute("UPDATE issues SET updated_at = ? WHERE id = ?", (now, issue_id))
            self._event(now, "comment_added", {"comment_id": comment_id}, issue_id=issue_id)
        return comment_id

    def delete(self, issue_id: str) -> int:
        """Remove an issue and every edge to or from it. Its id stays in used_ids,
        so it is never issued again. Returns the number of edges removed."""
        with self.transaction() as now:
            row = self._issue(issue_id)
            edges = [dict(r) for r in self.conn.execute(
                "SELECT * FROM dependencies WHERE issue_id = ? OR depends_on_id = ?",
                (issue_id, issue_id))]
            labels = [r[0] for r in self.conn.execute(
                "SELECT label FROM labels WHERE issue_id = ? ORDER BY label", (issue_id,))]
            comments = [dict(r) for r in self.conn.execute(
                "SELECT * FROM comments WHERE issue_id = ? ORDER BY created_at, id", (issue_id,))]
            self.conn.execute("DELETE FROM dependencies WHERE issue_id = ? OR depends_on_id = ?",
                              (issue_id, issue_id))
            # Each surviving issue that lost an edge gets its own history row.
            for edge in edges:
                if edge["issue_id"] != issue_id:
                    self._event(now, "dependency_removed",
                                {"depends_on_id": issue_id, "type": edge["type"],
                                 "reason": "target deleted"}, issue_id=edge["issue_id"])
                    self.conn.execute("UPDATE issues SET updated_at = ? WHERE id = ?",
                                      (now, edge["issue_id"]))
            self.conn.execute("DELETE FROM issues WHERE id = ?", (issue_id,))
            # The deleted issue's whole record, so the history can say what was lost.
            self._event(now, "deleted", {"issue": dict(row), "labels": labels,
                                         "comments": comments, "dependencies": edges},
                        issue_id=issue_id)
        return len(edges)

    # -- dependencies -------------------------------------------------------

    def _insert_dep(self, now: str, issue_id: str, depends_on: str, dep_type: str) -> None:
        self.conn.execute(
            "INSERT INTO dependencies(issue_id, depends_on_id, type, created_at, created_by, "
            "metadata) VALUES (?, ?, ?, ?, ?, '{}')", (issue_id, depends_on, dep_type, now,
                                                      self.actor))
        self._event(now, "dependency_added", {"depends_on_id": depends_on, "type": dep_type},
                    issue_id=issue_id)

    def dep_add(self, issue_id: str, depends_on: str, dep_type: str = "blocks") -> bool:
        """`dep add A B`: A depends on B. False when the edge already exists."""
        if dep_type not in DEP_TYPES:
            raise WriteRefused(f"unknown dependency type '{dep_type}' "
                               f"(expected one of {', '.join(DEP_TYPES)})")
        if issue_id == depends_on:
            raise WriteRefused(f"{issue_id} cannot depend on itself")
        with self.transaction() as now:
            self._issue(issue_id)
            self._issue(depends_on)
            if self.conn.execute(
                    "SELECT 1 FROM dependencies WHERE issue_id = ? AND depends_on_id = ? "
                    "AND type = ?", (issue_id, depends_on, dep_type)).fetchone():
                return False
            if dep_type == PARENT_TYPE:
                other = self.conn.execute(
                    "SELECT depends_on_id FROM dependencies WHERE issue_id = ? AND type = ?",
                    (issue_id, PARENT_TYPE)).fetchone()
                if other is not None:
                    raise WriteRefused(f"{issue_id} already has a parent ({other[0]}); "
                                       "an issue has one parent")
            if dep_type in CYCLE_TYPES:
                path = (self._path(depends_on, issue_id, (BLOCKING_TYPE,))
                        if dep_type == BLOCKING_TYPE else None)
                why = ""
                if path is None:
                    path = self._path(depends_on, issue_id, CYCLE_TYPES)
                    why = (" (through parent-child edges: a blocked parent blocks its "
                           "children, so no issue on it could become ready)"
                           if path is not None and (dep_type == BLOCKING_TYPE or self._path(
                               depends_on, issue_id, (PARENT_TYPE,)) is None)
                           else " (parent-child edges)")
                if path is not None:
                    raise WriteConflict("adding dependency would create a cycle: "
                                        + " -> ".join([issue_id] + path) + why)
            self._insert_dep(now, issue_id, depends_on, dep_type)
            self.conn.execute("UPDATE issues SET updated_at = ? WHERE id = ?", (now, issue_id))
        return True

    def _path(self, start: str, goal: str, types: Sequence[str]) -> Optional[List[str]]:
        """The edges of `types` from `start` to `goal` (start first, goal last), or
        None. bd walks blocks edges only, whatever the issues' status (measured on
        1.1.2; the refusal itself also on 1.3.0; workspace-7m8.19): a closed issue on
        the path still counts. cairn walks parent-child edges as well (dep_add: a
        cycle through both is a deadlock too); a related edge never counts. Neighbours
        are read per node through the primary key, so the walk touches only what
        `start` reaches, not the whole graph."""
        came_from: Dict[str, Optional[str]] = {start: None}
        queue = deque([start])
        while queue:
            node = queue.popleft()
            if node == goal:
                path = []
                while node is not None:
                    path.append(node)
                    node = came_from[node]
                return path[::-1]
            for (nxt,) in self.conn.execute(
                    "SELECT DISTINCT depends_on_id FROM dependencies WHERE issue_id = ? "
                    "AND type IN (SELECT value FROM json_each(?)) ORDER BY depends_on_id",
                    (node, json.dumps(list(types)))):
                if nxt not in came_from:
                    came_from[nxt] = node
                    queue.append(nxt)
        return None

    def dep_remove(self, issue_id: str, depends_on: str) -> int:
        """Remove every edge from A to B, whatever its type (bd's behaviour)."""
        with self.transaction() as now:
            self._issue(issue_id)
            rows = list(self.conn.execute(
                "SELECT type FROM dependencies WHERE issue_id = ? AND depends_on_id = ?",
                (issue_id, depends_on)))
            if not rows:
                raise WriteConflict(f"{issue_id} does not depend on {depends_on}")
            self.conn.execute("DELETE FROM dependencies WHERE issue_id = ? AND depends_on_id = ?",
                              (issue_id, depends_on))
            for (dep_type,) in rows:
                self._event(now, "dependency_removed",
                            {"depends_on_id": depends_on, "type": dep_type}, issue_id=issue_id)
            self.conn.execute("UPDATE issues SET updated_at = ? WHERE id = ?", (now, issue_id))
        return len(rows)

    # -- memories -----------------------------------------------------------

    def _rederive_edges(self) -> None:
        """memory_edges is a projection of the bodies: rebuilt whole, in the same
        transaction as the change, by the parser the importer uses. Whole, not
        per key: a new key can change how another body's link resolves."""
        bodies = {r["key"]: r["value"] for r in self.conn.execute("SELECT key, value FROM memories")}
        issue_ids = [r[0] for r in self.conn.execute("SELECT id FROM issues")]
        deleted = {r[0] for r in self.conn.execute("SELECT key FROM memory_tombstones")}
        # Unknown link types are reported by `remember` and by `check`.
        edges, _unknown = links.parse_edges(bodies, issue_ids=issue_ids,
                                            prefixes=self.issue_prefixes, deleted_keys=deleted)
        self.conn.execute("DELETE FROM memory_edges")
        self.conn.executemany(
            "INSERT INTO memory_edges(source_key, target, relation, target_kind) "
            "VALUES (?, ?, ?, ?)", [(s, t, r, k) for s, r, t, k in edges])

    def remember(self, key: str, value: str, *, force: bool = False
                 ) -> Tuple[bool, List[str], Optional[str]]:
        """Set a memory: (True when the key is new, keys worth linking to, the key
        this one nearly duplicates where either body is too short to refuse on).

        Admission control first (admission.py): a body of at least
        MIN_WORDS_TO_REFUSE words that is a near-duplicate of ANOTHER key with as
        many is refused unless `force`, since the right write is an update of that
        key; where either is shorter it is stored and that key returned as advice. A key the body
        supersedes is not a candidate: that is the documented way to replace one.
        A related body that links to no memory comes back with the keys worth
        linking to. Rewriting the same key replaces silently, as bd does; the
        event row is the record of what was there: `old_value` carries the body
        that was replaced (null for a new key, and for a rewrite with the same
        body, where old_hash equals new_hash). bd kept those bodies only in
        Dolt's history, where no bd verb reached them (workspace-7m8.5.2)."""
        if not key or not key.strip():
            raise WriteRefused("remember needs --key: keyless memories cannot be found, "
                               "deduplicated or updated")
        if not value:
            raise WriteRefused("an empty memory body")
        self._screen(key=key, memory=value)
        with self.transaction() as now:
            bodies = {r["key"]: r["value"] for r in self.conn.execute(
                "SELECT key, value FROM memories")}
            written = links.EDGE_RE.findall(value)
            superseded = {t for rel, t in written if rel == "supersedes"}
            scored = admission.score(value, bodies, exclude={key} | superseded)
            alike = [(s, k) for s, k in scored if s >= admission.NEAR_DUPLICATE]
            near = alike[0][1] if alike else None
            # Both sides need the words: against a stored memory of a few words the floor
            # decides the score just as it does for a short draft.
            sure = ([] if admission.is_short(value) else
                    [(s, k) for s, k in alike if not admission.is_short(bodies[k])])
            if sure and not force:
                overlap, other = sure[0]
                raise WriteConflict(
                    f"near-duplicate of memory '{other}' (overlap {overlap:.2f}): update "
                    f"it in place (cairn recall {other}, then cairn remember --key {other} "
                    f"\"<merged>\"), or write supersedes::[[{other}]] to replace it; "
                    "--force stores it under this key anyway")
            related: List[str] = []
            if near is None and not any(t in bodies for _, t in written):
                related = [k for s, k in scored[:3] if s >= admission.RELATED]
            old = self.conn.execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone()
            if old is None:
                self.conn.execute(
                    "INSERT INTO memories(key, value, body_hash, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)", (key, value, body_hash(value), now, now))
                self.conn.execute("DELETE FROM memory_tombstones WHERE key = ?", (key,))
            elif old["value"] != value:
                self.conn.execute(
                    "UPDATE memories SET value = ?, body_hash = ?, updated_at = ? WHERE key = ?",
                    (value, body_hash(value), now, key))
            changed = old is not None and old["value"] != value
            self._event(now, "memory_set",
                        {"old_hash": old["body_hash"] if old else None,
                         "new_hash": body_hash(value),
                         "old_value": old["value"] if changed else None}, memory_key=key)
            self._rederive_edges()
        return old is None, related, (near if not force else None)

    def verify(self, key: str, note: Optional[str] = None) -> None:
        """Record that a memory was checked and still holds. An event and nothing else: the body
        and updated_at are as they were, and the event travels in events.jsonl."""
        self._screen(note=note)
        with self.transaction() as now:
            row = self.conn.execute("SELECT body_hash FROM memories WHERE key = ?", (key,)).fetchone()
            if row is None:
                raise WriteConflict(f'no memory with key "{key}"')
            self._event(now, "memory_verified", {"hash": row["body_hash"], "note": note},
                        memory_key=key)

    def forget(self, key: str) -> str:
        with self.transaction() as now:
            old = self.conn.execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone()
            if old is None:
                raise WriteConflict(f'no memory with key "{key}"')
            self.conn.execute("DELETE FROM memories WHERE key = ?", (key,))
            self.conn.execute(
                "INSERT OR REPLACE INTO memory_tombstones(key, first_seen, deleted_at) "
                "VALUES (?, ?, ?)", (key, old["created_at"], now))
            self._event(now, "memory_deleted",
                        {"old_hash": old["body_hash"], "old_value": old["value"]}, memory_key=key)
            self._rederive_edges()
        return old["value"]
