"""`cairn merge`: join two clones that both wrote, during the git merge or rebase that met them.

Until 0.13.0 a divergence was refused and one side's writes were redone by hand
(workspace-7m8.21). This joins them when nothing is contested, and refuses the whole merge
otherwise (workspace-d3ct.1, designed with grok-peer; the operator reversed the 2026-10-20
no-merge decision on 2026-11-09).

Why the snapshots and not the log: the event history is a cursor, not a replay log. `created`
carries only the title and parent, `memory_set` only the new body's hash, `comment_added` only the
comment id, so no fold of events rebuilds a store. The four tracked files are the state. So this
is a three-way merge of those files, with git's merge base as the ancestor, and a union of the two
event logs:

  sides     HEAD and the other commit git is joining (MERGE_HEAD, REBASE_HEAD, CHERRY_PICK_HEAD);
            the base is their merge base (for a rebase or a cherry-pick, the picked commit's
            parent, which is the base git itself used). "Mine" is the side whose history this
            store holds, so the verb is symmetric: ours/theirs swap in a rebase and nothing here
            depends on which is which, except where the merged log starts.
  events    HEAD's lines byte for byte, then the other side's lines past the base. The base must
            be a byte prefix of both, or this is no fork and nothing is done.
  issues    a field only one side changed: that side's. Both to one value: that value.
            notes both appended to the base: base, HEAD's tail, the other's tail (the order of
            the merged log). labels, dependencies, comments: three-way sets. updated_at: the later.
            status, closed_at and close_reason move as one group. Anything else both changed:
            a conflict.
  presence  created on one side: kept. Created on both with different rows (two clones drew
            one id; a child number is certain to collide when both added a child to one parent):
            a conflict. Deleted on one side and changed on the other: a conflict.
  memories  the same rules on the body: one side changed it, kept; both differently, a conflict;
            forget against an edit, a conflict.
  allocator every id either side issued; each child counter the larger.

A conflict refuses the merge, names every one, and writes nothing. `--keep mine|other` settles
the contested plain fields (and the status group) of issues by taking one side's value; it never
settles an id collision, a delete against an edit, a memory body, or notes one side replaced.

What is written, only after every check below holds: a new database built from the merged files
by the importer every rebuild uses (its round-trip and event checks included), swapped in under
the old one's write lock with the old one kept beside it; then the four files, re-exported from
that database, git-added. The checks: the store is exactly one side's committed history (no
unexported writes); the export of the new database holds the merged event lines byte for byte;
both sides' histories are inside it, in order; every issue and memory of either side is in it
or was deleted by an event in it; used_ids covers every id either side issued; `check` finds no
error (one parent, no blocks cycle).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import sync as syncmod
from .importer import build_writable
from .queries import allocator_seed, check, events_lines, export_lines, go_json
from .store import DB_FILENAME, StoreError, db_path, load_config, open_db

MISSING = object()
OPERATIONS = (("MERGE_HEAD", "merge"), ("REBASE_HEAD", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"))
STATUS_GROUP = ("status", "closed_at", "close_reason")
DERIVED = ("dependency_count", "dependent_count", "comment_count")   # cairn counts these itself
IDENTITY = ("_type", "id", "created_at", "created_by")
SETS = {"labels": None, "dependencies": ("depends_on_id", "type"), "comments": ("id",)}


@dataclass
class Side:
    name: str
    ref: str
    issues: Dict[str, Dict[str, Any]]
    memories: Dict[str, str]
    allocator: Dict[str, Any]
    events: List[str]


@dataclass
class Conflict:
    kind: str          # "field", "status", "id", "delete", "memory", "notes", "comment", "set"
    target: str        # issue id or memory key
    detail: str
    keepable: bool = False

    def line(self) -> str:
        return f"{self.target}: {self.detail}" + ("" if self.keepable else "  (not settled by --keep)")


@dataclass
class MergeResult:
    operation: str
    mine: str
    issues_in: Dict[str, int] = field(default_factory=dict)
    added_events: int = 0
    kept: List[str] = field(default_factory=list)
    conflicts: List[Conflict] = field(default_factory=list)
    applied: bool = False
    backup: Optional[Path] = None
    warnings: Tuple[str, ...] = ()


class MergeRefused(StoreError):
    def __init__(self, message: str, conflicts: Sequence[Conflict] = ()):
        super().__init__(message)
        self.conflicts = list(conflicts)


# -- reading the sides ----------------------------------------------------------------------

def _git(checkout: Path, *args: str) -> Tuple[int, str]:
    try:
        out = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True,
                             timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"git could not run: {exc}") from None
    return out.returncode, out.stdout


def operation(checkout: Path) -> Tuple[str, str, str]:
    """(what git is doing, the other commit, the base commit)."""
    for ref, name in OPERATIONS:
        rc, out = _git(checkout, "rev-parse", "-q", "--verify", ref)
        if rc == 0:
            other = out.strip()
            if name == "merge":
                rc, bases = _git(checkout, "merge-base", "--all", "HEAD", other)
                bases_list = bases.split()
                if rc != 0 or not bases_list:
                    raise MergeRefused("HEAD and MERGE_HEAD have no merge base")
                if len(bases_list) > 1:
                    raise MergeRefused("HEAD and MERGE_HEAD have more than one merge base (a "
                                       "criss-cross merge): there is no single ancestor to merge from")
                return name, other, bases_list[0]
            rc, parent = _git(checkout, "rev-parse", "-q", "--verify", f"{other}^")
            if rc != 0:
                raise MergeRefused(f"{ref} has no parent to merge from")
            return name, other, parent.strip()
    raise MergeRefused("no git merge, rebase or cherry-pick is under way here: `cairn merge` "
                       "joins two clones' stores while git joins their commits (git pull, then "
                       "`cairn merge` when the store files conflict)")


def _show(checkout: Path, ref: str, path: str) -> Optional[str]:
    rc, out = _git(checkout, "show", f"{ref}:{path}")
    return out if rc == 0 else None


def read_side(checkout: Path, where: str, ref: str, name: str) -> Side:
    issues_text = _show(checkout, ref, f"{where}/{syncmod.ISSUES}")
    if issues_text is None:
        raise MergeRefused(f"{name} ({ref[:12]}) has no {where}/{syncmod.ISSUES}: not a cairn "
                           "store of 0.7.0 or later there")
    issues: Dict[str, Dict[str, Any]] = {}
    memories: Dict[str, str] = {}
    for text in (issues_text, _show(checkout, ref, f"{where}/{syncmod.MEMORIES}") or ""):
        for n, line in enumerate(l for l in text.split("\n") if l):
            try:
                row = json.loads(line)
            except ValueError:
                raise MergeRefused(f"{name}: a line of {where} is not JSON (line {n + 1}; a "
                                   "conflict marker?)") from None
            if row.get("_type") == "memory":
                memories[row["key"]] = row["value"]
            elif row.get("_type") == "issue":
                issues[row["id"]] = row
    alloc_text = _show(checkout, ref, f"{where}/{syncmod.ALLOCATOR}")
    try:
        allocator = json.loads(alloc_text) if alloc_text else {}
    except ValueError:
        raise MergeRefused(f"{name}: {where}/{syncmod.ALLOCATOR} is not JSON") from None
    events = [l for l in (_show(checkout, ref, f"{where}/{syncmod.EVENTS}") or "").split("\n") if l]
    return Side(name, ref, issues, memories, allocator, events)


# -- the merge itself (pure) ------------------------------------------------------------------

def _get(row: Optional[Dict[str, Any]], key: str) -> Any:
    return MISSING if row is None else row.get(key, MISSING)


def _set_key(item: Any, spec: Optional[Tuple[str, ...]]) -> Any:
    if spec is None:
        return json.dumps(item, sort_keys=True)
    return tuple(item.get(k) for k in spec)


def _merge_set(name: str, b: Any, m: Any, o: Any, target: str,
               conflicts: List[Conflict]) -> Any:
    """Three-way merge of a list treated as a set (labels: strings; dependencies, comments: dicts
    keyed by spec). Order: mine's, then the other's additions."""
    spec = SETS[name]
    def index(v):
        return {} if v is MISSING or v is None else {_set_key(x, spec): x for x in v}
    bi, mi, oi = index(b), index(m), index(o)
    out: Dict[Any, Any] = {}
    for k in list(mi) + [k for k in oi if k not in mi]:
        in_b, in_m, in_o = k in bi, k in mi, k in oi
        if in_m and in_o:
            if mi[k] != oi[k]:
                if bi.get(k) == mi[k]:
                    out[k] = oi[k]
                elif bi.get(k) == oi[k]:
                    out[k] = mi[k]
                else:
                    conflicts.append(Conflict("set", target, f"{name} entry {k}: changed on both sides"))
                    out[k] = mi[k]
            else:
                out[k] = mi[k]
        elif in_m:           # absent from the other side: removed there, or added here
            if not in_b:
                out[k] = mi[k]
            elif bi[k] != mi[k]:
                conflicts.append(Conflict("set", target, f"{name} entry {k}: removed on one side, changed on the other"))
        else:                # in_o only
            if not in_b:
                out[k] = oi[k]
            elif bi[k] != oi[k]:
                conflicts.append(Conflict("set", target, f"{name} entry {k}: removed on one side, changed on the other"))
    result = list(out.values())
    if not result and (m is MISSING and o is MISSING):
        return MISSING
    # The order the export writes, so the rebuilt store's export matches the merged rows (found by
    # dev/merge-fuzz.py: both clones commented on one issue, mine's then the other's order).
    if name == "comments":
        result.sort(key=lambda c: (str(c.get("created_at") or ""), str(c.get("id") or "")))
    elif name == "labels":
        result.sort()
    return result


def _later(a: Any, b: Any) -> Any:
    from .timeutil import parse
    if a is MISSING:
        return b
    if b is MISSING:
        return a
    pa, pb = parse(a), parse(b)
    if pa is None or pb is None:
        return a if str(a) >= str(b) else b
    return a if pa >= pb else b


def merge_issue(iid: str, b: Optional[Dict[str, Any]], m: Dict[str, Any], o: Dict[str, Any],
                head_is_mine: bool, keep: Optional[str], conflicts: List[Conflict],
                kept: List[str]) -> Dict[str, Any]:
    """Both sides have the issue and both changed it."""
    out: Dict[str, Any] = {}
    keys = list(m) + [k for k in o if k not in m]
    if b is not None:
        keys += [k for k in b if k not in keys]
    status_done = False
    for k in keys:
        bv, mv, ov = _get(b, k), _get(m, k), _get(o, k)
        if k in DERIVED:
            v = mv if mv is not MISSING else ov
        elif k == "updated_at":
            v = _later(mv, ov)
        elif k in SETS:
            v = _merge_set(k, bv, mv, ov, iid, conflicts)
        elif k in STATUS_GROUP:
            if status_done:
                continue
            status_done = True
            g = {s: (_get(b, s), _get(m, s), _get(o, s)) for s in STATUS_GROUP}
            gm = tuple(x[1] for x in g.values())
            go = tuple(x[2] for x in g.values())
            gb = tuple(x[0] for x in g.values())
            if gm == go or go == gb:
                pick = gm
            elif gm == gb:
                pick = go
            elif keep:
                pick = gm if keep == "mine" else go
                kept.append(f"{iid}: status group from {keep} ({_short(pick[0])})")
            else:
                conflicts.append(Conflict("status", iid, f"status: {_short(gm[0])} on mine, "
                                          f"{_short(go[0])} on the other side (from {_short(gb[0])})",
                                          keepable=True))
                pick = gm
            for s, v in zip(STATUS_GROUP, pick):
                if v is not MISSING:
                    out[s] = v
            continue
        elif mv == ov or ov == bv:
            v = mv
        elif mv == bv:
            v = ov
        elif k == "notes":
            v = _merge_notes(iid, bv, mv, ov, head_is_mine, conflicts)
        elif k in IDENTITY:
            conflicts.append(Conflict("id", iid, f"two different issues have this id ({k} differs)"))
            v = mv
        elif keep:
            v = mv if keep == "mine" else ov
            kept.append(f"{iid}: {k} from {keep}")
        else:
            conflicts.append(Conflict("field", iid, f"{k}: {_short(mv)} on mine, {_short(ov)} on "
                                      f"the other side (from {_short(bv)})", keepable=True))
            v = mv
        if v is not MISSING:
            out[k] = v
    return out


def _merge_notes(iid: str, b: Any, m: Any, o: Any, head_is_mine: bool,
                 conflicts: List[Conflict]) -> Any:
    base = "" if b is MISSING or b is None else b
    mt, ot = ("" if m is MISSING or m is None else m), ("" if o is MISSING or o is None else o)
    if mt.startswith(base) and ot.startswith(base):
        tails = (mt[len(base):], ot[len(base):]) if head_is_mine else (ot[len(base):], mt[len(base):])
        return base + tails[0] + tails[1]
    conflicts.append(Conflict("notes", iid, "notes: one side replaced them, not only appended"))
    return m


def _short(v: Any) -> str:
    if v is MISSING or v is None:
        return "(unset)"
    s = " ".join(str(v).split())
    return repr(s if len(s) <= 60 else s[:57] + "...")


def merge_sides(base: Side, mine: Side, other: Side, head_is_mine: bool,
                keep: Optional[str] = None) -> Tuple[Dict[str, Dict[str, Any]], List[str], Dict[str, str],
                                                     Dict[str, Any], List[str], List[Conflict], List[str]]:
    """(issues in output order, ..., memories, allocator, merged event lines, conflicts, kept)."""
    conflicts: List[Conflict] = []
    kept: List[str] = []
    head, tail = (mine, other) if head_is_mine else (other, mine)

    # events: the fork, then HEAD's suffix, then the other's
    n = len(base.events)
    for side in (head, tail):
        if side.events[:n] != base.events:
            raise MergeRefused(f"the base's history is not a prefix of {side.name}'s ({side.ref[:12]}): "
                               "an older event line was changed or dropped, so this is not a fork")
    head_ids = {json.loads(l)["id"]: l for l in head.events}
    extra = []
    for line in tail.events[n:]:
        eid = json.loads(line)["id"]
        if eid in head_ids:
            if head_ids[eid] != line:
                raise MergeRefused(f"event {eid} has different contents on the two sides")
            continue
        extra.append(line)
    events = head.events + extra

    # issues
    ids = list(mine.issues) + [i for i in other.issues if i not in mine.issues]
    ids += [i for i in base.issues if i not in ids]
    merged: Dict[str, Dict[str, Any]] = {}
    used_m = set(mine.allocator.get("used_ids") or [])
    used_o = set(other.allocator.get("used_ids") or [])
    for iid in ids:
        b, m, o = base.issues.get(iid), mine.issues.get(iid), other.issues.get(iid)
        if b is None:
            if m is not None and o is not None:
                if m != o:
                    conflicts.append(Conflict("id", iid, "created on both sides as different issues "
                                              "(two clones issued the same id)"))
                merged[iid] = m
            elif m is not None:
                if iid in used_o:
                    conflicts.append(Conflict("id", iid, "created here, but the other side issued "
                                              "this id too (and deleted it)"))
                merged[iid] = m
            elif o is not None:
                if iid in used_m:
                    conflicts.append(Conflict("id", iid, "created on the other side, but this side "
                                              "issued this id too (and deleted it)"))
                merged[iid] = o
            continue
        if m is None and o is None:
            continue                                      # deleted on both sides
        if m is None or o is None:
            survivor = o if m is None else m
            if survivor == b:
                continue                                  # deleted on one side, untouched on the other
            conflicts.append(Conflict("delete", iid, "deleted on one side, changed on the other"))
            merged[iid] = survivor
            continue
        if m == o or o == b:
            merged[iid] = m
        elif m == b:
            merged[iid] = o
        else:
            merged[iid] = merge_issue(iid, b, m, o, head_is_mine, keep, conflicts, kept)

    # memories
    mems: Dict[str, str] = {}
    keys = list(mine.memories) + [k for k in other.memories if k not in mine.memories]
    keys += [k for k in base.memories if k not in keys]
    for key in keys:
        b, m, o = base.memories.get(key), mine.memories.get(key), other.memories.get(key)
        if m == o:
            if m is not None:
                mems[key] = m
        elif o == b:
            if m is not None:
                mems[key] = m
        elif m == b:
            if o is not None:
                mems[key] = o
        elif m is None or o is None:
            conflicts.append(Conflict("memory", key, "forgotten on one side, rewritten on the other"))
            mems[key] = m if m is not None else o  # type: ignore[assignment]
        else:
            conflicts.append(Conflict("memory", key, "rewritten differently on both sides"))
            mems[key] = m

    # allocator
    alloc = dict(head.allocator) if head.allocator else dict(tail.allocator)
    used = sorted(used_m | used_o | set(base.allocator.get("used_ids") or []))
    counters: Dict[str, int] = {}
    for side in (base, mine, other):
        for parent, n_ in (side.allocator.get("child_counters") or {}).items():
            counters[parent] = max(counters.get(parent, 0), int(n_))
    if alloc or used:
        alloc["used_ids"] = used
        alloc["child_counters"] = dict(sorted(counters.items()))
    return merged, ids, mems, alloc, events, conflicts, kept


# -- applying ---------------------------------------------------------------------------------

def _in_order(sub: List[str], full: List[str]) -> bool:
    it = iter(full)
    return all(any(x == y for y in it) for x in sub)


def run_merge(store_dir: Path, *, keep: Optional[str] = None, dry_run: bool = False,
              hot_path: Optional[Path] = None) -> MergeResult:
    checkout = store_dir.parent
    where = store_dir.name
    if (checkout / syncmod.EXPORTS_DIRNAME / syncmod.EVENTS).is_file() and where != syncmod.EXPORTS_DIRNAME \
            and not (store_dir / syncmod.EVENTS).is_file():
        raise MergeRefused("the tracked files are still in .beads/: move them to .cairn/ first (cairn 0.7.0)")
    op, other_ref, base_ref = operation(checkout)
    _, head_ref = _git(checkout, "rev-parse", "HEAD")
    head_ref = head_ref.strip()
    other_name = {n: r for r, n in OPERATIONS}[op]
    head = read_side(checkout, where, head_ref, "HEAD")
    oth = read_side(checkout, where, other_ref, other_name)
    # A rebase replays the branch one commit at a time, but the store holds the history of the
    # branch's tip: that tip (orig-head) is then "mine", against HEAD, from their merge base.
    orig = None
    if op == "rebase":
        orig_ref = _orig_head(checkout)
        if orig_ref and orig_ref not in (head_ref, other_ref):
            orig = read_side(checkout, where, orig_ref, "the branch being rebased")

    path = db_path(store_dir)
    if not path.is_file():
        raise MergeRefused("there is no store database here: a fresh clone has nothing of its own "
                           "to merge; finish the git operation and run `cairn sync`")
    conn = open_db(path)
    try:
        store_events = events_lines(conn)
        writable = conn.execute("SELECT value FROM meta WHERE key = 'writable'").fetchone()
    finally:
        conn.close()
    if not writable:
        raise MergeRefused("this is a shadow store; only a writable store is merged")
    if store_events == head.events:
        mine, other, head_is_mine = head, oth, True
    elif store_events == oth.events:
        mine, other, head_is_mine = oth, head, False
    elif orig is not None and store_events == orig.events:
        mine, other, head_is_mine = orig, head, False
        rc, mb = _git(checkout, "merge-base", "HEAD", orig.ref)
        if rc != 0 or not mb.strip():
            raise MergeRefused("HEAD and the branch being rebased have no merge base")
        base_ref = mb.strip()
    else:
        raise MergeRefused("this store's history is neither side's committed history: export and "
                           "commit its writes first (tools/refresh-beads-exports.sh), or it is not "
                           "the store of either commit")
    result = MergeResult(op, f"{mine.name} ({mine.ref[:12]})")
    have = set(mine.events)
    if all(line in have for line in other.events):
        # The other side brings no event this store lacks (a later step of a rebase whose first
        # step merged already, or a rerun): the files are this store's own.
        return _write_own(store_dir, where, checkout, result, dry_run)
    base = read_side(checkout, where, base_ref, "the merge base")
    merged, order, mems, alloc, events, conflicts, kept = merge_sides(base, mine, other, head_is_mine, keep)
    result.conflicts, result.kept = conflicts, kept
    result.added_events = len(events) - len(mine.events)
    result.issues_in = {"base": len(base.issues), "mine": len(mine.issues), "other": len(other.issues),
                        "merged": len(merged)}
    if conflicts:
        raise MergeRefused(f"{len(conflicts)} conflict(s); nothing was written", conflicts)
    prefix = syncmod.resolve_prefix(store_dir)
    with tempfile.TemporaryDirectory(prefix="cairn-merge-") as tmp:
        t = Path(tmp)
        src = t / "export.jsonl"
        with src.open("w", encoding="utf-8") as fh:
            for iid in order:
                if iid in merged:
                    fh.write(go_json(merged[iid]) + "\n")
            for key in sorted(mems):
                fh.write(go_json({"_type": "memory", "key": key, "value": mems[key]}) + "\n")
        (t / syncmod.EVENTS).write_text("".join(l + "\n" for l in events), encoding="utf-8")
        seed = t / syncmod.ALLOCATOR
        seed.write_text(json.dumps(alloc, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        fresh = store_dir / f"{DB_FILENAME}.merge-{os.getpid()}"
        try:
            report = build_writable(fresh, src, prefix, seed_path=seed if alloc else None,
                                    events_path=t / syncmod.EVENTS if events else None,
                                    hot_path=hot_path if hot_path and hot_path.is_file() else None,
                                    extra_prefixes=load_config(store_dir).get("issue_prefixes", []))
            result.warnings = tuple(w for w in report.warnings if "derived count" not in w)
            out = _verify(fresh, events, mine, other, base, merged, mems)
            if dry_run:
                return result
            backup = syncmod._swap_in(path, fresh, expect_events=len(store_events), label="merge")
        finally:
            for leftover in (fresh, Path(f"{fresh}-wal"), Path(f"{fresh}-shm")):
                if leftover.exists():
                    leftover.unlink()
    result.backup = backup
    _write_files(store_dir, where, checkout, out, result)
    return result


def _orig_head(checkout: Path) -> Optional[str]:
    rc, gitdir = _git(checkout, "rev-parse", "--absolute-git-dir")
    if rc != 0:
        return None
    for sub in ("rebase-merge", "rebase-apply"):
        f = Path(gitdir.strip()) / sub / "orig-head"
        if f.is_file():
            return f.read_text().strip() or None
    return None


def _write_own(store_dir: Path, where: str, checkout: Path, result: MergeResult,
               dry_run: bool) -> MergeResult:
    conn = open_db(db_path(store_dir))
    try:
        rows = export_lines(conn, True)
        out = {syncmod.ISSUES: "".join(l + "\n" for l in rows if l.startswith('{"_type":"issue"')),
               syncmod.MEMORIES: "".join(l + "\n" for l in rows if l.startswith('{"_type":"memory"')),
               syncmod.ALLOCATOR: json.dumps(allocator_seed(conn), indent=1, sort_keys=True) + "\n",
               syncmod.EVENTS: "".join(l + "\n" for l in events_lines(conn))}
    finally:
        conn.close()
    if dry_run:
        return result
    _write_files(store_dir, where, checkout, out, result)
    return result


def _write_files(store_dir: Path, where: str, checkout: Path, out: Dict[str, str],
                 result: MergeResult) -> None:
    for name, text in out.items():
        target = store_dir / name
        tmpf = target.with_name(f".{name}.merge-{os.getpid()}")
        tmpf.write_text(text, encoding="utf-8")
        os.replace(tmpf, target)
    rc, _ = _git(checkout, "add", "--", *[f"{where}/{n}" for n in out])
    if rc != 0:
        result.warnings += ("git add of the merged files failed; add them by hand",)
    result.applied = True


def _verify(fresh: Path, events: List[str], mine: Side, other: Side, base: Side,
            merged: Dict[str, Dict[str, Any]], mems: Dict[str, str]) -> Dict[str, str]:
    """The checks that must hold before the swap; returns the four files to write."""
    conn = open_db(fresh)
    try:
        exported_events = events_lines(conn)
        if exported_events != events:
            raise MergeRefused("the rebuilt store does not export the merged history byte for byte")
        for side in (mine, other):
            if not _in_order(side.events, exported_events):
                raise MergeRefused(f"{side.name}'s history is not inside the merged one in order")
        rows = export_lines(conn, True)
        got_issues = {json.loads(l)["id"] for l in rows if l.startswith('{"_type":"issue"')}
        got_mems = {json.loads(l)["key"] for l in rows if l.startswith('{"_type":"memory"')}
        deleted = {json.loads(l).get("issue_id") for l in events if '"kind":"deleted"' in l}
        forgot = {json.loads(l).get("memory_key") for l in events if '"kind":"memory_deleted"' in l}
        for side in (mine, other):
            lost = [i for i in side.issues if i not in got_issues and i not in deleted]
            if lost:
                raise MergeRefused(f"issues of {side.name} would be lost: {', '.join(lost[:5])}")
            lost = [k for k in side.memories if k not in got_mems and k not in forgot]
            if lost:
                raise MergeRefused(f"memories of {side.name} would be lost: {', '.join(lost[:5])}")
        seed = allocator_seed(conn)
        used = set(seed.get("used_ids") or [])
        for side in (mine, other, base):
            missing = set(side.allocator.get("used_ids") or []) - used
            if missing:
                raise MergeRefused(f"ids {side.name} issued are missing from the allocator: "
                                   f"{', '.join(sorted(missing)[:5])}")
        problems = check(conn)["errors"]
        if problems:
            raise MergeRefused("the merged store fails `cairn check`: " + "; ".join(problems[:5]))
        issue_lines = [l for l in rows if l.startswith('{"_type":"issue"')]
        mem_lines = [l for l in rows if l.startswith('{"_type":"memory"')]
        return {syncmod.ISSUES: "".join(l + "\n" for l in issue_lines),
                syncmod.MEMORIES: "".join(l + "\n" for l in mem_lines),
                syncmod.ALLOCATOR: json.dumps(seed, indent=1, sort_keys=True) + "\n",
                syncmod.EVENTS: "".join(l + "\n" for l in exported_events)}
    finally:
        conn.close()
