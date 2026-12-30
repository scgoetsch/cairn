"""More than one clone: the tracked exports are the channel, the database a local copy.

A writable store's database is git-ignored. What git carries between clones is four files
(issues.jsonl, memories.jsonl, allocator.json, events.jsonl): in the store directory itself since
0.7.0, under `.beads/` beside it before (exports_dir reads either, never both).
The database is a copy of those files plus the writes not yet exported. Which of the two is
ahead is read from the event history: `export --events` is one line per event in recording
order, so a later export of one store is a string prefix of the new one (EventsExportTest).
Comparing the store's lines with the file's gives one of:

  equal     in sync
  ahead     the store has writes the files do not have yet: the export refresh writes them
  behind    the files have events the store does not (a pull, or another clone's push): the
            store is rebuilt from the files, which hold everything it has (`cairn sync`)
  diverged  neither is a prefix of the other: two clones wrote. Refused here; `cairn merge`
            joins their files during the git merge or rebase that met them (since 0.13.0). Each
            clone then finds its history inside the merged file and is behind (merged_in).

While the store is behind or diverged every write is refused, so nobody claims work another
clone has finished, and the export refresh refuses to write, so nobody commits a revert of it
(workspace-7m8.21). Nothing is replayed and no rows are merged: the files are the state, the
events are the cursor.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import subprocess
import time
import uuid
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

from .queries import event_object, events_lines, go_json
from .store import (DB_FILENAME, StoreError, db_path, get_meta, load_config, open_db, open_writable,
                    place, replace, sqlite_uri)

EXPORTS_DIRNAME = ".beads"            # where they lived before 0.7.0 (bd's directory)
ISSUES, MEMORIES, ALLOCATOR, EVENTS = "issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl"
EXPORT_FILES = (ISSUES, MEMORIES, ALLOCATOR, EVENTS)
BEHIND, DIVERGED, AHEAD, EQUAL, NO_FILE = "behind", "diverged", "ahead", "equal", "no-exports"
EVENT_COLUMNS = "id, kind, issue_id, memory_key, actor, created_at, data"


def exports_dir(store_dir: Path) -> Path:
    """The tracked exports: in the store directory itself (`<checkout>/.cairn/`, since 0.7.0)
    when it holds any of the four files, else `<checkout>/.beads/`, where they were before. So a
    pull that moves them moves every clone with it, and a clone that has not pulled the move yet
    keeps reading the old place: no flag day."""
    here = [name for name in EXPORT_FILES if (store_dir / name).is_file()]
    old = store_dir.parent / EXPORTS_DIRNAME
    if here:
        there = [name for name in EXPORT_FILES if (old / name).is_file()]
        if there:
            # Half moved: whichever directory is read, the other's files are ignored and the
            # store would be compared with a history it is not reading. Refuse, by name.
            raise StoreError(f"the tracked exports are split: {', '.join(here)} in "
                             f"{store_dir.name}/ and {', '.join(there)} in {EXPORTS_DIRNAME}/. "
                             f"Move all four into {store_dir.name}/ (git mv), then run again")
        return store_dir
    return old


def file_lines(path: Path) -> List[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").split("\n") if line]


def relation(store: List[str], tracked: List[str]) -> str:
    if store == tracked:
        return EQUAL
    if len(store) < len(tracked) and tracked[:len(store)] == store:
        return BEHIND
    if len(tracked) < len(store) and store[:len(tracked)] == tracked:
        return AHEAD
    if merged_in(store, tracked):
        return BEHIND
    return DIVERGED


def merged_in(store: List[str], tracked: List[str]) -> bool:
    """After `cairn merge` (since 0.13.0): every line of this store's history is in the file, byte
    for byte, with other clones' lines around it. Their order may differ, because each merge puts
    the merging clone's lines first. A changed or dropped line of this store's is still diverged:
    lines are compared, not ids (an id-set test is what workspace-7m8.21 rejected, since an edited
    line keeps its id). The same lines in another order: both clones merged, and git took one of the
    two merges. What `--keep` decided is a line of its own, so nothing else differs but the order."""
    return len(tracked) >= len(store) and set(store) <= set(tracked)


def _line_at(conn: sqlite3.Connection, index: int) -> Optional[str]:
    row = conn.execute(f"SELECT {EVENT_COLUMNS} FROM events ORDER BY rowid LIMIT 1 OFFSET ?",  # noqa: S608 — EVENT_COLUMNS is a constant, offset bound
                       (index,)).fetchone()
    return None if row is None else go_json(event_object(row))


def merging(store_dir: Path) -> bool:
    """A merge is in progress in the checkout beside the store."""
    try:
        out = subprocess.run(["git", "-C", str(store_dir.parent), "rev-parse", "-q", "--verify",
                              "MERGE_HEAD"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0


def _git_out(store_dir: Path, *args: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(store_dir.parent), *args], capture_output=True,
                             encoding="utf-8", errors="surrogateescape", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def uncommitted_merge(store_dir: Path) -> Optional[str]:
    """The git operation whose `--abort` can still take the tracked files back, else None: until it
    is over the store must not follow them, because a store never goes backwards. A merge or a
    single cherry-pick is over for the files once HEAD holds them; a rebase, or a cherry-pick of
    several commits, only when it ends. (git reattaches HEAD to the branch as the last step of a
    rebase, before it runs post-rewrite and while its folder is still there.)"""
    gitdir = (_git_out(store_dir, "rev-parse", "--absolute-git-dir") or "").strip()
    if not gitdir:
        return None
    has = lambda name: (Path(gitdir) / name).exists()  # noqa: E731
    if (has("rebase-merge") or has("rebase-apply")) and _git_out(store_dir, "symbolic-ref", "-q", "HEAD") is None:
        return "rebase"
    if has("sequencer"):
        return "revert" if has("REVERT_HEAD") else "cherry-pick"
    name = next((n for ref, n in (("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick")) if has(ref)), None)
    if name and committed_lines(store_dir, "HEAD") != file_lines(exports_dir(store_dir) / EVENTS):
        return name
    return None


def committed_lines(store_dir: Path, ref: str) -> Optional[List[str]]:
    """The events file as `ref` committed it: at the store directory's path (since 0.7.0) or,
    in a commit from before the move, at `.beads/`."""
    for where in (store_dir.name, EXPORTS_DIRNAME):
        try:
            out = subprocess.run(["git", "-C", str(store_dir.parent), "show",
                                  f"{ref}:./{where}/{EVENTS}"],
                                 capture_output=True, encoding="utf-8", timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode == 0:
            return [l for l in out.stdout.split("\n") if l]
    return None


def merge_holds_nothing_new(conn: sqlite3.Connection, store_dir: Path) -> bool:
    """Mid-merge, the working events.jsonl holds both branches' lines (conflicted, or joined), a
    prefix of nothing. What matters is what the two sides COMMITTED: when the store already has
    both histories, it is ahead of the merge, as with worktrees that share one store (they
    exported one history, and regenerating the files from the store resolves the conflict). When
    the other side has events the store lacks, another clone wrote: that stays diverged."""
    if not merging(store_dir):
        return False
    store = set(events_lines(conn))
    for ref in ("HEAD", "MERGE_HEAD"):
        lines = committed_lines(store_dir, ref)
        if lines is None:
            # No history there: a commit from before the store, or one that could not be read.
            # Only of the first does git say that there is no issues file either.
            if _git_out(store_dir, "ls-tree", ref, "--", f"{store_dir.name}/{ISSUES}",
                        f"{EXPORTS_DIRNAME}/{ISSUES}") != "":
                return False
            continue
        if not set(lines) <= store:              # lines, not a prefix: see merged_in
            return False
    return True


Judged = Tuple[int, int, int]                  # inode, schema version, number of events
STAMP_FILENAME = "events-sync-stamp.json"   # in .cairn/, which git ignores
STAMP_FIELDS = ("file_dev", "file_ino", "file_size", "file_mtime_ns", "db_dev", "db_ino", "db_schema",
                "lines")


def _first_line(f) -> str:
    """The first non-empty line of an open binary file, as file_lines yields it ("" when none)."""
    f.seek(0)
    for raw in f:
        line = raw.rstrip(b"\r\n")                    # a checkout with core.autocrlf has \r\n
        if line:
            return line.decode("utf-8")
    return ""


def _last_line(f, size: int) -> str:
    """The last non-empty line, read back from the end of an open binary file; "" when the file has
    become shorter than `size` meanwhile."""
    tail = b""
    while True:
        start = max(0, size - len(tail) - (1 << 16))
        f.seek(start)
        tail = f.read(size - start)
        if len(tail) < size - start:
            return ""
        body = tail.rstrip(b"\r\n")
        cut = body.rfind(b"\n")
        if cut >= 0 or start == 0:
            return body[cut + 1:].decode("utf-8")


def _read_stamp(store_dir: Path) -> Optional[dict]:
    """The sidecar, or None for anything that is not a well-formed v1 stamp (a miss, never an
    error: every verb of a writable store reads it)."""
    try:
        stamp = json.loads((store_dir / STAMP_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stamp, dict) or stamp.get("v") != 1:
        return None
    if any(type(stamp.get(k)) is not int for k in STAMP_FIELDS):
        return None
    if stamp["lines"] < 1 or not all(isinstance(stamp.get(k), str) for k in ("first", "last")):
        return None
    return stamp


def schema_version(conn: sqlite3.Connection) -> int:
    """SQLite's own counter of schema changes. The tables are made anew by each `cairn sync`, so it
    tells a rewritten database from the one before, which inode and event count may not."""
    return conn.execute("PRAGMA main.schema_version").fetchone()[0]


def _judged(conn: sqlite3.Connection, path: Path) -> Judged:
    """What tells this store from another one, from itself after a write, and after a sync."""
    return (os.stat(path).st_ino, schema_version(conn),
            conn.execute("SELECT COUNT(*) FROM main.events").fetchone()[0])


def _file_stamp(st: os.stat_result) -> Tuple[int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _hit(conn: sqlite3.Connection, store_dir: Path, path: Path) -> Optional[str]:
    """`equal` or `ahead` when the sidecar says this exact file was verified a prefix of this
    exact database and nothing since says otherwise; None for a miss."""
    stamp = _read_stamp(store_dir)
    if stamp is None:
        return None
    try:
        db = os.stat(db_path(store_dir))
    except OSError:
        return None
    if (db.st_dev, db.st_ino, schema_version(conn)) != tuple(stamp[k] for k in STAMP_FIELDS[4:7]):
        return None                                   # another file, or rewritten by a sync
    with open(path, "rb") as f:
        before = os.fstat(f.fileno())
        if _file_stamp(before) != tuple(stamp[k] for k in STAMP_FIELDS[:4]):
            return None
        lines = stamp["lines"]
        if _first_line(f) != stamp["first"] or _last_line(f, before.st_size) != stamp["last"]:
            return None
        if _line_at(conn, 0) != stamp["first"] or _line_at(conn, lines - 1) != stamp["last"]:
            return None
        after = os.fstat(f.fileno())
        if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
            return None
    try:
        now = os.stat(path)
    except OSError:
        return None
    if (now.st_dev, now.st_ino) != (before.st_dev, before.st_ino):
        return None                                   # the path was replaced after the open
    count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    if count < lines:
        return None
    return EQUAL if count == lines else AHEAD


def _write_stamp(conn: sqlite3.Connection, store_dir: Path, path: Path, before: os.stat_result) -> None:
    """Record that the file at stamp `before` is a prefix of this database. Only when the file
    did not change while it was compared; a failed write leaves "compare every verb"."""
    try:
        lines = file_lines(path)                      # read first, so the restat covers the read
        after = os.stat(path)
        if not lines or not path.is_file() or _file_stamp(after) != _file_stamp(before):
            return
        db = os.stat(db_path(store_dir))
        stamp = dict(zip(STAMP_FIELDS[:4], _file_stamp(after)))
        stamp.update(v=1, db_dev=db.st_dev, db_ino=db.st_ino, db_schema=schema_version(conn),
                     lines=len(lines),
                     first=lines[0], last=lines[-1])
    except OSError:
        return
    import tempfile
    try:
        fd, tmp = tempfile.mkstemp(dir=store_dir, prefix=".stamp-")
    except OSError:                                   # a store directory that cannot be written to
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(stamp, f)
        os.replace(tmp, store_dir / STAMP_FILENAME)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def quick_state(conn: sqlite3.Connection, store_dir: Path) -> str:
    """The relation, cheaply. Every verb runs this. The common case is a sidecar hit: this exact
    file was verified a prefix of this exact database, so a count and two rows answer, with no
    decode of the history. Anything else is the full comparison, cached when it says the file
    is a prefix and no merge is under way. Comparing only the line where the two meet, as this
    did before, called an edit of an older line `equal` or `ahead` and let writes through
    (workspace-7m8.4 review; specs/2026-10-22-cairn-gap-closure.md, section 1)."""
    path = exports_dir(store_dir) / EVENTS
    if not path.is_file():
        return full_state(conn, store_dir)[0]         # no-exports: never opened, never cached
    hit = _hit(conn, store_dir, path)
    if hit is not None:
        return hit
    before = os.stat(path)
    state = full_state(conn, store_dir)[0]
    if state in (EQUAL, AHEAD) and not merging(store_dir):
        _write_stamp(conn, store_dir, path, before)
    return state


def full_state(conn: sqlite3.Connection, store_dir: Path) -> Tuple[str, str]:
    """(relation, what differs), over the whole history."""
    tracked = file_lines(exports_dir(store_dir) / EVENTS)
    if not tracked:
        return NO_FILE, f"no {EVENTS} in the store directory or in {EXPORTS_DIRNAME}/ beside it"
    store = events_lines(conn)
    state = relation(store, tracked)
    if state in (DIVERGED, BEHIND) and merge_holds_nothing_new(conn, store_dir):
        return AHEAD, "a merge is in progress and the store already holds both sides' history"
    if state == EQUAL:
        return state, f"{len(store)} events in both"
    if state == AHEAD:
        return state, f"{len(store) - len(tracked)} events not exported yet"
    if state == BEHIND:
        return state, f"{len(tracked) - len(store)} events in the files the store does not have"
    if set(tracked) <= set(store):
        return state, OLDER
    first = next(i for i, (a, b) in enumerate(zip(store + [""], tracked + [""])) if a != b)
    return state, (f"the histories part at event {first + 1}: the store has "
                   f"{len(store) - first} events the files lack, the files {len(tracked) - first} "
                   "the store lacks")


OLDER = ("this checkout is at a commit from before a `cairn merge` the store has taken in: the store has "
         "all its events, in the merged order")


def stale_message(state: str, store_dir: Path, detail: str = "") -> str:
    where = exports_dir(store_dir)
    if detail == OLDER:
        return ("to write here, bring this branch up to the merge first (git merge the branch that has it), "
                "or check that branch out again")
    if state == BEHIND:
        op = uncommitted_merge(store_dir)
        if op:
            return (f"a git {op} is under way and {where}/{EVENTS} is ahead of the store: finish it "
                    "(or abort it), then run `cairn sync`")
        return (f"the store is behind {where}/{EVENTS} (another clone's work came in with git): "
                "run `cairn sync` to bring it up to the files")
    return (f"the store and {where}/{EVENTS} have both moved on (two clones wrote): `cairn sync` "
            "shows where they part; during the git merge or rebase that met them, `cairn merge` "
            "joins the two (it refuses, naming them, when both changed the same thing)")


def unmerged(store_dir: Path) -> List[str]:
    """Export files git still has in conflict: never rebuilt from."""
    checkout = store_dir.parent
    try:
        out = subprocess.run(["git", "-C", str(checkout), "ls-files", "-u", "--", store_dir.name,
                              EXPORTS_DIRNAME],
                             capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({line.split("\t", 1)[-1] for line in out.stdout.splitlines() if "\t" in line})


def resolve_prefix(store_dir: Path) -> str:
    """The issue prefix for a rebuild: the store's own, else config.json's (cairn init writes it
    there), else the one prefix every root id in issues.jsonl carries."""
    path = db_path(store_dir)
    if path.is_file():
        conn = open_db(path)
        try:
            prefix = get_meta(conn, "prefix")
        finally:
            conn.close()
        if prefix:
            return prefix
    prefix = load_config(store_dir).get("prefix")
    if isinstance(prefix, str) and prefix:
        return prefix
    import json
    roots = set()
    for line in file_lines(exports_dir(store_dir) / ISSUES):
        issue_id = json.loads(line).get("id", "")
        if "-" in issue_id:
            roots.add(issue_id.split(".", 1)[0].rsplit("-", 1)[0])
    if len(roots) == 1:
        return roots.pop()
    raise StoreError("cannot tell the issue prefix (no store, none in .cairn/config.json, and "
                     f"issues.jsonl holds {len(roots)}): run `cairn init -p PREFIX --from ...`")


class SyncResult(NamedTuple):
    state: str
    detail: str
    rebuilt: bool = False
    backup: Optional[Path] = None
    warnings: Tuple[str, ...] = ()       # the rebuild's import warnings, as `init` prints them


def sync(store_dir: Path, *, hot_path: Optional[Path] = None) -> SyncResult:
    """Bring the store up to the tracked exports when it is behind (or absent). Refuses
    (StoreError) when the histories diverged or an export file is unmerged; leaves an
    equal or ahead store alone."""
    beads = exports_dir(store_dir)
    conflicted = unmerged(store_dir)
    if conflicted and db_path(store_dir).is_file():
        conn = open_db(db_path(store_dir))
        try:
            shared = merge_holds_nothing_new(conn, store_dir)
        finally:
            conn.close()
        if shared:
            return SyncResult(AHEAD, "a merge is in progress and the store already holds both "
                              "sides' history: regenerate the exports from it")
    if conflicted:
        raise StoreError(f"git still has {', '.join(conflicted)} in conflict; run `cairn merge` to "
                         "join the two clones' stores (not a regeneration of the files from this store)")
    path = db_path(store_dir)
    if path.is_file():
        conn = open_db(path)
        try:
            if get_meta(conn, "writable") != "1":     # before the rebuild, not after it
                raise StoreError(f"{path} is a read-only shadow of bd: `cairn shadow sync` rebuilds it")
            judged: Optional[Judged] = _judged(conn, path)
            state, detail = full_state(conn, store_dir)
        finally:
            conn.close()
        if state == DIVERGED:
            raise StoreError(f"{detail}; {stale_message(DIVERGED, store_dir, detail)}")
        if state != BEHIND:
            return SyncResult(state, detail)
    else:
        state, detail, judged = BEHIND, "no store database here yet (a fresh clone)", None
    if uncommitted_merge(store_dir):
        raise StoreError(stale_message(BEHIND, store_dir))
    # A store moved from bd without an interactions log has no history until its first cairn
    # write, so no events.jsonl yet: the rows and the allocator are then the whole state.
    if not (beads / ISSUES).is_file():
        raise StoreError(f"nothing to rebuild from: {beads} lacks {ISSUES}")
    prefix = resolve_prefix(store_dir)
    import tempfile                                   # these two only here: every verb imports this module
    from .importer import build_writable
    with tempfile.TemporaryDirectory(prefix="cairn-sync-") as tmp:
        source = Path(tmp) / "export.jsonl"
        with source.open("w", encoding="utf-8") as out:
            for name in (ISSUES, MEMORIES):
                for line in file_lines(beads / name):
                    out.write(line + "\n")
        _remove_abandoned(store_dir)
        fresh = store_dir / f"{DB_FILENAME}.sync-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        seed = beads / ALLOCATOR
        report = build_writable(fresh, source, prefix, seed_path=seed if seed.is_file() else None,
                       events_path=beads / EVENTS if (beads / EVENTS).is_file() else None,
                       hot_path=hot_path if hot_path and hot_path.is_file() else None,
                       extra_prefixes=load_config(store_dir).get("issue_prefixes", []))
        try:
            backup = _swap_in(path, fresh, judged)
        finally:
            for leftover in (fresh, Path(f"{fresh}-wal"), Path(f"{fresh}-shm")):
                with contextlib.suppress(OSError):     # must not hide the swap's own outcome
                    leftover.unlink()
    return SyncResult(state, detail, rebuilt=True, backup=backup, warnings=tuple(report.warnings))


def _remove_abandoned(store_dir: Path) -> None:
    """Rebuilds and copies that a killed sync left behind. An hour is far beyond any running one."""
    for left in store_dir.glob(f"{DB_FILENAME}.sync-*"):
        with contextlib.suppress(OSError):
            if time.time() - left.stat().st_mtime > 3600:
                left.unlink()


def _swap_in(path: Path, fresh: Path, judged: Optional[Judged]) -> Optional[Path]:
    """Give the store at `path` the content of `fresh`, in one transaction of its own database; a
    copy of what it held is kept beside it. `judged` is the store that was found behind, None when
    there was none: another one, or one written or synced since, is refused.

    The file itself is never moved. Renaming it, as this did before 0.13.1, needs every program to
    have closed it on Windows, and left a moment without a store in which another process could
    make an empty one, take the repo for a fresh clone, or write to the old file (workspace-0quz,
    workspace-jmgr). Now a reader sees the old content or the new, a write that waited for the lock
    lands on the new, and a crash leaves the old."""
    if judged is None:
        try:
            place(fresh, path)
        except FileExistsError as exc:
            raise StoreError("another process built the store meanwhile; run `cairn sync` again") from exc
        return None
    conn = open_writable(path)
    backup = None
    try:
        backup = _backup(path)                         # before the lock: writers wait 5 s at most
        conn.execute("PRAGMA foreign_keys = OFF")      # cannot change inside a transaction
        # mode=rw: a plain ATTACH makes an empty database if the file went away meanwhile
        conn.execute("ATTACH DATABASE ? AS fresh", (sqlite_uri(fresh, "rw"),))
        conn.execute("BEGIN IMMEDIATE")
        if _judged(conn, path) != judged:              # so the copy, too, is of what was judged
            raise StoreError("a write landed while the store was being rebuilt; run `cairn sync` again")
        _copy_content(conn)
        backup = _keep(path, backup)                   # under the write lock, so no other sync names one
        conn.execute("COMMIT")
    except BaseException:
        undone = conn.in_transaction                   # not when a signal came just after the COMMIT
        if undone:
            conn.execute("ROLLBACK")
        if backup is not None and (undone or backup.name.endswith("-backup")):
            with contextlib.suppress(OSError):         # the store is unchanged
                backup.unlink()
        raise
    finally:
        conn.close()
    return backup


def _keep(path: Path, backup: Path) -> Path:
    """Give the finished copy the name it is kept under."""
    kept = path.with_name(f"{path.name}.before-sync-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    if kept.exists():
        kept = kept.with_name(f"{kept.name}-{uuid.uuid4().hex[:8]}")
    replace(backup, kept)
    return kept


def _backup(path: Path) -> Path:
    """A copy of the store as it is now, its -wal included. Until the swap is about to commit it has
    the name of a rebuild, so that `_remove_abandoned` finds it when this sync is killed."""
    backup = path.with_name(f"{path.name}.sync-{os.getpid()}-{uuid.uuid4().hex[:8]}-backup")
    try:
        with contextlib.closing(open_db(path)) as source, contextlib.closing(sqlite3.connect(str(backup))) as dest:
            source.commit()                            # backup() starts its own read
            source.backup(dest)
    except BaseException:
        with contextlib.suppress(OSError):
            backup.unlink()
        raise
    return backup


def _copy_content(conn: sqlite3.Connection) -> None:
    """Make `main` hold what the attached `fresh` holds, schema and row order included (rowid is
    the order of the history). Dropping a table fires no trigger, so the append-only events go too.
    For ordinary tables, indexes and triggers only: a schema with a view, a WITHOUT ROWID table or
    AUTOINCREMENT needs more here, and CopySchemaTest fails until it has it."""
    def quoted(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'
    tables = "SELECT name, sql FROM {}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite~_%' ESCAPE '~'"
    for name, _ in conn.execute(tables.format("main")).fetchall():
        conn.execute(f"DROP TABLE main.{quoted(name)}")
    for name, sql in conn.execute(tables.format("fresh")).fetchall():
        conn.execute(sql)
        columns = ", ".join(["rowid", *(quoted(r[1]) for r in conn.execute(
            f"PRAGMA fresh.table_info({quoted(name)})"))])
        conn.execute(f"INSERT INTO main.{quoted(name)} ({columns}) "  # noqa: S608 — names from our own schema, quoted
                     f"SELECT {columns} FROM fresh.{quoted(name)} ORDER BY rowid")
    for (sql,) in conn.execute("SELECT sql FROM fresh.sqlite_master WHERE type <> 'table' "
                               "AND sql IS NOT NULL").fetchall():
        conn.execute(sql)                              # indexes and triggers, after the rows
