"""`cairn merge`: join two clones that both wrote, during the git merge or rebase that met them.

Until 0.13.0 a divergence was refused and one side's writes were redone by hand
(workspace-7m8.21). This joins them when nothing is contested, and refuses the whole merge
otherwise (workspace-d3ct.1, designed with grok-peer; the operator reversed the 2026-10-20
no-merge decision on 2026-11-09).

It is a function from commits to the four tracked files: it writes those files and stages them, and
never touches the database. The store is then behind the files, and `cairn sync` brings it up once
git's commit exists (sync refuses before that). So `git merge --abort` or `git rebase --abort` has
nothing to undo in the store, and a run that failed half way is run again.

Why the snapshots and not the log: the event history is a cursor, not a replay log. `created`
carries only the title and parent, `memory_set` only the new body's hash, `comment_added` only the
comment id, so no fold of events rebuilds a store. The four tracked files are the state. So this
is a three-way merge of those files, with git's merge base as the ancestor, and a union of the two
event logs:

  sides     "mine" is the branch being worked on: HEAD in a merge or a cherry-pick, the branch being
            replayed in a rebase (its whole tip at the first step that conflicts, so the first
            commit takes the branch's store history and later store-only commits become empty).
            "Other" is what it meets. The base is their merge base; for a cherry-pick, the picked
            commit's parent, as git itself does.
  events    HEAD's lines byte for byte, then the other commit's lines that neither HEAD nor the
            base has. Every line of the base must still be in both sides, byte for byte.
  issues    a field only one side changed: that side's. Both to one value: that value.
            notes both appended: base, HEAD's tail, the other's tail; the first notes of an issue
            written on both sides are two notes, HEAD's first, as `cairn note` joins them. labels,
            dependencies, comments: three-way sets. updated_at: the later. status, closed_at,
            close_reason and defer_until move as one group. Anything else both changed: a conflict.
  presence  created on one side: kept. Two issues under one id (a child number is certain to
            collide when both added a child to one parent): a conflict. Deleted on one side and
            changed on the other, or linked to from the other: a conflict.
  memories  the same rules on the body: one side changed it, kept; both differently, a conflict;
            forget against an edit, a conflict.
  allocator every id either side issued; each child counter the larger.

A conflict refuses the merge, names every one, and writes nothing. `--keep mine|other` settles
the contested plain fields (and the status group, with the claim that goes with it) of issues by
taking one side's value; it never settles an id collision, a delete against an edit, a memory body,
or notes one side replaced.

What must hold before a file is written: every event of the store is in the result (no unexported
writes); a database built from the joined files by the importer every rebuild uses (its round-trip
and event checks included) exports the joined history byte for byte; every event of both sides,
every issue and memory of either side or the event that deleted it, and every id either side issued
is in it; `check` finds no error that neither side has already (one parent, no blocks cycle).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import sync as syncmod
from .importer import SourceError, build_writable
from .queries import allocator_seed, check, events_lines, export_lines, go_json
from .store import DB_FILENAME, StoreError, db_path, get_meta, load_config, open_db

MISSING = object()
OPERATIONS = (("MERGE_HEAD", "merge"), ("REBASE_HEAD", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"))
STATUS_GROUP = ("status", "closed_at", "close_reason", "defer_until")
CLAIM = ("assignee", "started_at")     # follow the status group when --keep settles it
RECORD = "cairn-merge.json"            # in the git directory: what this merge staged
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


def operation(checkout: Path) -> Tuple[str, str]:
    """(what git is doing, the other commit)."""
    for ref, name in OPERATIONS:
        rc, out = _git(checkout, "rev-parse", "-q", "--verify", ref)
        if rc == 0:
            return name, out.strip()
    raise MergeRefused("no git merge, rebase or cherry-pick is under way here: `cairn merge` "
                       "joins two clones' stores while git joins their commits (git pull, then "
                       "`cairn merge` when the store files conflict)")


def _merge_base(checkout: Path, a: str, b: str, what: str) -> str:
    rc, out = _git(checkout, "merge-base", "--all", a, b)
    bases = out.split()
    if rc != 0 or not bases:
        raise MergeRefused(f"{what} have no merge base")
    if len(bases) > 1:
        raise MergeRefused(f"{what} have more than one merge base (a criss-cross merge): there "
                           "is no single ancestor to merge from")
    return bases[0]


def _parent(checkout: Path, commit: str, what: str) -> str:
    rc, out = _git(checkout, "rev-parse", "-q", "--verify", f"{commit}^")
    if rc != 0:
        raise MergeRefused(f"{what} has no parent to merge from")
    return out.strip()


def git_dir(checkout: Path) -> Optional[Path]:
    rc, out = _git(checkout, "rev-parse", "--absolute-git-dir")
    return Path(out.strip()) if rc == 0 else None


def _show(checkout: Path, ref: str, path: str) -> Optional[str]:
    # "./": relative to the checkout the store is in, which may be a subdirectory of the repo
    rc, out = _git(checkout, "show", f"{ref}:./{path}")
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


def _bare_dep(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if k not in ("created_at", "created_by")}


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
                elif name == "dependencies" and not in_b and _bare_dep(mi[k]) == _bare_dep(oi[k]):
                    # one link added on both sides: the earlier writing of it
                    out[k] = min(mi[k], oi[k], key=lambda d: (str(d.get("created_at")), str(d.get("created_by"))))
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
    if not result:
        return MISSING                 # the export leaves an empty set out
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
    follow: Dict[str, Any] = {}        # the claim fields, when --keep settled the status
    group = [(_get(b, s), _get(m, s), _get(o, s)) for s in STATUS_GROUP]
    gb, gm, go = (tuple(x[i] for x in group) for i in range(3))
    if gm == go or go == gb:
        pick = gm
    elif gm == gb:
        pick = go
    else:
        pick = gm if keep != "other" else go
        if keep:
            side = m if keep == "mine" else o
            follow = {f: _get(side, f) for f in CLAIM}
            kept.append(f"{iid}: status {_short(pick[0])} from {keep}, with its close, defer and claim fields")
        else:
            conflicts.append(Conflict("status", iid, f"status: {_status(gm)} on mine, {_status(go)} "
                                      f"on the other side (from {_status(gb)})", keepable=True))
    for k in keys:
        bv, mv, ov = _get(b, k), _get(m, k), _get(o, k)
        if k in DERIVED:
            v = mv if mv is not MISSING else ov
        elif k == "updated_at":
            v = _later(mv, ov)
        elif k in SETS:
            v = _merge_set(k, bv, mv, ov, iid, conflicts)
        elif k in STATUS_GROUP:
            v = pick[STATUS_GROUP.index(k)]
        elif k in follow:
            v = follow[k]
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
    base, mt, ot = ("" if v is MISSING or v is None else v for v in (b, m, o))
    first, second = (mt, ot) if head_is_mine else (ot, mt)
    if not base:
        # Two first notes (both set: one alone was settled above). `cairn note` puts a line
        # break between notes, so the join is what the two would have made one after the other.
        return f"{first}\n{second}"
    # An append starts a new line; "foo" grown to "foobar" is a replacement.
    if all(x.startswith(base + "\n") for x in (mt, ot)):
        return first + second[len(base):]
    conflicts.append(Conflict("notes", iid, "notes: one side replaced them, not only appended"))
    return m


def _status(group: Tuple[Any, ...]) -> str:
    until = group[STATUS_GROUP.index("defer_until")]
    return _short(group[0]) + ("" if until is MISSING or until is None else f" until {until}")


def _short(v: Any) -> str:
    if v is MISSING or v is None:
        return "(unset)"
    s = " ".join(str(v).split())
    return repr(s if len(s) <= 60 else s[:57] + "...")


def _content(row: Dict[str, Any], present: Dict[str, Any]) -> Dict[str, Any]:
    """The row as its own clone wrote it: without the counts cairn derives, and without what
    deleting ANOTHER issue does to it (the link to that issue goes, updated_at moves)."""
    out = {k: v for k, v in row.items() if k not in DERIVED and k != "updated_at"}
    deps = [d for d in out.pop("dependencies", None) or [] if d.get("depends_on_id") in present]
    return {**out, **({"dependencies": deps} if deps else {})}


def _created(lines: Sequence[str]) -> Dict[str, Set[str]]:
    """Each issue id's `created` event ids: two of them are two issues under one id."""
    out: Dict[str, Set[str]] = {}
    for line in lines:
        e = json.loads(line)
        if e.get("kind") == "created":
            out.setdefault(e.get("issue_id"), set()).add(e["id"])
    return out


def merge_sides(base: Side, mine: Side, other: Side, head_is_mine: bool,
                keep: Optional[str] = None, picked: bool = False) -> Tuple[Dict[str, Dict[str, Any]], List[str], Dict[str, str],
                                                     Dict[str, Any], List[str], List[Conflict], List[str]]:
    """(issues in output order, ..., memories, allocator, merged event lines, conflicts, kept)."""
    conflicts: List[Conflict] = []
    kept: List[str] = []
    head, tail = (mine, other) if head_is_mine else (other, mine)

    # events: HEAD's lines, then the other's that are new. The orders may differ (an earlier merge
    # put each clone's own lines first), so the base is looked for line by line, not as a prefix.
    old = set(base.events)
    for side in (head, tail):
        if not old <= set(side.events) and not picked:
            raise MergeRefused(f"{side.name} ({side.ref[:12]}) lacks events of the merge base: an "
                               "older event line was changed or dropped there")
    head_ids = {json.loads(l)["id"]: l for l in head.events}
    extra = []
    for line in tail.events:
        eid = json.loads(line)["id"]
        if eid in head_ids:
            if head_ids[eid] != line:
                raise MergeRefused(f"event {eid} has different contents on the two sides")
        elif line not in old:
            extra.append(line)
    events = head.events + extra
    born_m, born_o = _created(mine.events), _created(other.events)

    def twins(iid: str) -> bool:
        """The id names two different issues: each side has a creation the other lacks."""
        bm, bo = born_m.get(iid, set()), born_o.get(iid, set())
        return bool(bm - bo and bo - bm)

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
                if m == o:
                    merged[iid] = m
                elif twins(iid) or not born_m.get(iid) or any(_get(m, k) != _get(o, k) for k in IDENTITY):
                    conflicts.append(Conflict("id", iid, "created on both sides as different issues "
                                              "(two clones issued the same id)"))
                    merged[iid] = m
                else:             # one issue that reached both sides, by a cherry-pick
                    merged[iid] = merge_issue(iid, None, m, o, head_is_mine, keep, conflicts, kept)
                continue
            row, gone, there = (m, used_o, born_o) if m is not None else (o, used_m, born_m)
            if row is None:
                continue
            # A cherry-pick brings ids its side had issued without their issues: an id counts as
            # issued there only when that side's history has the issue.
            if iid in gone and iid in there:
                conflicts.append(Conflict("id", iid, "issued on both sides as different issues, one "
                                          "of them deleted since") if twins(iid) else
                                 Conflict("delete", iid, "deleted on one side, on the other not"))
            merged[iid] = row
            continue
        if m is None and o is None:
            continue                                      # deleted on both sides
        if m is None or o is None:
            survivor, there = (o, other) if m is None else (m, mine)
            if _content(survivor, there.issues) == _content(b, there.issues):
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
    known = base.issues.keys() | mine.issues.keys() | other.issues.keys()
    named = {c.target for c in conflicts}
    for iid, row in merged.items():
        for d in row.get("dependencies") or []:
            target = d.get("depends_on_id")
            if target in known and target not in merged and iid not in named:
                conflicts.append(Conflict("delete", iid, f"has a {d.get('type')} link to {target}, "
                                          "deleted on the other side"))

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

def run_merge(store_dir: Path, *, keep: Optional[str] = None, dry_run: bool = False,
              hot_path: Optional[Path] = None) -> MergeResult:
    checkout = store_dir.parent
    where = store_dir.name
    if (checkout / syncmod.EXPORTS_DIRNAME / syncmod.EVENTS).is_file() and where != syncmod.EXPORTS_DIRNAME \
            and not (store_dir / syncmod.EVENTS).is_file():
        raise MergeRefused("the tracked files are still in .beads/: move them to .cairn/ first (cairn 0.7.0)")
    op, other_ref = operation(checkout)
    rc, head_ref = _git(checkout, "rev-parse", "HEAD")
    if rc != 0:
        raise MergeRefused("git has no HEAD commit here")
    head_ref = head_ref.strip()
    ref_name = {n: r for r, n in OPERATIONS}[op]
    head = read_side(checkout, where, head_ref, "HEAD")
    if op == "rebase":
        # A rebase replays the branch one commit at a time, but the store holds the history of the
        # branch's tip (orig-head): that tip is joined whole, at the first step that conflicts.
        tip = _orig_head(checkout)
        if not tip:
            raise MergeRefused("cannot tell which branch git is rebasing (no orig-head)")
        base_ref = _merge_base(checkout, head_ref, tip, "HEAD and the branch being rebased")
        mine, other, head_is_mine = read_side(checkout, where, tip, "the branch being rebased"), head, False
        done = set(mine.events) <= set(head.events)
        if not done:
            _refuse_dropped(checkout, where, base_ref, tip, set(head.events))
    else:
        mine, head_is_mine, done = head, True, False
        other = read_side(checkout, where, other_ref, ref_name)
        base_ref = (_merge_base(checkout, head_ref, other_ref, "HEAD and MERGE_HEAD") if op == "merge"
                    else _parent(checkout, other_ref, ref_name))
    result = MergeResult(op, f"{mine.name} ({mine.ref[:12]})")

    path = db_path(store_dir)
    store_events: List[str] = []
    if path.is_file():
        conn = open_db(path)
        try:
            if get_meta(conn, "writable") != "1":
                raise MergeRefused("this is a shadow store; only a writable store is merged")
            store_events = events_lines(conn)
        finally:
            conn.close()

    if done:
        # A later step: HEAD already holds the whole branch's store history. The step brings
        # nothing, and HEAD's files are the state.
        _refuse_unexported(store_events, head.events, head)
        out = {}
        for n in syncmod.EXPORT_FILES:
            out[n] = _show(checkout, head_ref, f"{where}/{n}") or ""
        if not dry_run:
            _write_files(store_dir, where, checkout, out, result, other_ref, head_ref)
        return result

    if op == "merge" and len(store_events) > max(len(head.events), len(other.events)) and all(
            store_events[:len(s.events)] == s.events for s in (head, other)):
        raise MergeRefused("the store already holds both sides' history (two worktrees of one "
                           "store): regenerate the files from it (tools/refresh-beads-exports.sh)")
    base = read_side(checkout, where, base_ref, "the merge base")
    merged, order, mems, alloc, events, conflicts, kept = merge_sides(
        base, mine, other, head_is_mine, keep, picked=op == "cherry-pick")
    result.conflicts, result.kept = conflicts, kept
    result.added_events = len(events) - len(mine.events)
    result.issues_in = {"base": len(base.issues), "mine": len(mine.issues), "other": len(other.issues),
                        "merged": len(merged)}
    _refuse_unexported(store_events, events, mine)
    if conflicts:
        raise MergeRefused(f"{len(conflicts)} conflict(s); nothing was written", conflicts)
    with tempfile.TemporaryDirectory(prefix="cairn-merge-") as tmp:
        def build(name: str, rows: Sequence[Dict[str, Any]], bodies: Dict[str, str],
                  used: Dict[str, Any], history: List[str]) -> Tuple[Path, List[str]]:
            t = Path(tmp) / name
            t.mkdir()
            src, seed, log = t / "export.jsonl", t / syncmod.ALLOCATOR, t / syncmod.EVENTS
            lines = [go_json(row) for row in rows]
            lines += [go_json({"_type": "memory", "key": k, "value": bodies[k]}) for k in sorted(bodies)]
            src.write_text("".join(l + "\n" for l in lines), encoding="utf-8")
            log.write_text("".join(l + "\n" for l in history), encoding="utf-8")
            seed.write_text(json.dumps(used, indent=1, sort_keys=True) + "\n", encoding="utf-8")
            report = build_writable(t / DB_FILENAME, src, syncmod.resolve_prefix(store_dir),
                                    seed_path=seed if used else None, events_path=log if history else None,
                                    hot_path=hot_path if hot_path and hot_path.is_file() else None,
                                    extra_prefixes=load_config(store_dir).get("issue_prefixes", []))
            return t / DB_FILENAME, report.warnings

        try:
            fresh, warned = build("joined", [merged[i] for i in order if i in merged], mems, alloc, events)
        except SourceError as exc:
            raise MergeRefused(f"the joined rows do not make a valid store: {exc}") from exc
        # A cherry-pick brings one commit's changes, not all its side has.
        out, problems = _verify(fresh, events, [mine] if op == "cherry-pick" else [mine, other], base)
        if problems:
            # An error a side's own store has already is no reason not to join it: `cairn forget`
            # leaves the links to what it deleted, which `check` calls an error in one store too.
            had: Set[str] = set()
            for n, side in enumerate((mine, other)):
                had |= set(_errors(build(f"side{n}", list(side.issues.values()), side.memories,
                                         side.allocator, side.events)[0]))
            new = [p for p in problems if p not in had]
            if new:
                raise MergeRefused("the merged store fails `cairn check`: " + "; ".join(new[:5]))
        result.warnings = (*(w for w in warned if "derived count" not in w),
                           *(f"{p} (one side's store has this already)" for p in problems))
    if not dry_run:
        _write_files(store_dir, where, checkout, out, result, other_ref, head_ref)
    return result


def _refuse_unexported(store: List[str], joined: List[str], mine: Side) -> None:
    """The files must hold every event the store has, or the `cairn sync` after the commit would
    be refused (and a merge of commits cannot see a write that is in none of them)."""
    have = set(joined)
    lost = [l for l in store if l not in have]
    if lost:
        raise MergeRefused(f"this store has {len(lost)} event(s) that are in neither side's commits: "
                           f"writes made since {mine.name} was committed, or on another branch. "
                           "Abort the git operation, export and commit them "
                           "(tools/refresh-beads-exports.sh), then start it again")


def _orig_head(checkout: Path) -> Optional[str]:
    gitdir = git_dir(checkout)
    for sub in ("rebase-merge", "rebase-apply"):
        f = gitdir / sub / "orig-head" if gitdir else None
        if f and f.is_file():
            return f.read_text().strip() or None
    return None


def _refuse_dropped(checkout: Path, where: str, base_ref: str, tip: str, onto: Set[str]) -> None:
    """The branch's tip is joined whole, so a commit the rebase leaves out (`rebase -i` with a
    line removed, `--onto`) would come back in the store files. Refused when it holds store
    writes that HEAD lacks."""
    gitdir = git_dir(checkout)
    folder = gitdir / "rebase-merge" if gitdir else None
    if folder is None or not (folder / "git-rebase-todo").is_file():
        return                                             # the old `apply` backend keeps no list
    listed: Set[str] = set()
    for name in ("done", "git-rebase-todo"):
        f = folder / name
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines() if f.is_file() else []:
            words = [w for w in line.split() if not w.startswith("-")]
            if len(words) > 1 and words[0] not in ("#", "drop", "d", "exec", "x", "label", "l", "reset", "t"):
                rc, out = _git(checkout, "rev-parse", "-q", "--verify", f"{words[1]}^{{commit}}")
                if rc == 0:
                    listed.add(out.strip())
    rc, out = _git(checkout, "rev-list", "--no-merges", f"{base_ref}..{tip}")
    for commit in out.split() if rc == 0 else []:
        if commit in listed:
            continue
        new = set((_show(checkout, commit, f"{where}/{syncmod.EVENTS}") or "").split("\n"))
        old = set((_show(checkout, f"{commit}^", f"{where}/{syncmod.EVENTS}") or "").split("\n"))
        if new - old - onto - {""}:
            raise MergeRefused(f"this rebase leaves out commit {commit[:12]}, which holds store writes; "
                               "the branch's store history is joined whole. Abort it, and merge "
                               "instead or rebase with every commit")


def _write_files(store_dir: Path, where: str, checkout: Path, out: Dict[str, str],
                 result: MergeResult, other_ref: str, head_ref: str) -> None:
    """The four files, then git add, then the record `staged_by_merge` reads. Every input is a
    commit, so a run that fails anywhere in here is simply run again."""
    for name, text in out.items():
        fd, tmp = tempfile.mkstemp(dir=store_dir, prefix=f".{name}.merge-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            os.chmod(tmp, 0o644)
            os.replace(tmp, store_dir / name)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
    rc, _ = _git(checkout, "add", "-f", "--", *[f"{where}/{n}" for n in out])
    if rc != 0:
        raise StoreError("the four store files are written but `git add` failed (is another git "
                         "command running?): run `cairn merge` again")
    gitdir = git_dir(checkout)
    if gitdir is not None:
        (gitdir / RECORD).write_text(json.dumps({"head": head_ref, "other": other_ref,
                                                 "files": _index(checkout, where)}), encoding="utf-8")
    result.applied = True


def _index(checkout: Path, where: str) -> Dict[str, str]:
    """{file: blob id} of the four files as staged; an unmerged one is left out."""
    rc, out = _git(checkout, "ls-files", "-s", "--", *[f"{where}/{n}" for n in syncmod.EXPORT_FILES])
    found: Dict[str, str] = {}
    for line in out.splitlines() if rc == 0 else []:
        meta, _, path = line.partition("\t")
        _mode, blob, stage = meta.split()
        if stage == "0":
            found[path.rsplit("/", 1)[-1]] = blob
    return found


def staged_by_merge(store_dir: Path) -> bool:
    """The index holds exactly what `cairn merge` staged for the git operation now under way.
    For a pre-commit check: such files are ahead of the store on purpose until the commit."""
    checkout = store_dir.parent
    gitdir = git_dir(checkout)
    try:
        record = json.loads((gitdir / RECORD).read_text(encoding="utf-8")) if gitdir else {}
        _op, other = operation(checkout)
    except (OSError, ValueError, MergeRefused):
        return False
    rc, head = _git(checkout, "rev-parse", "HEAD")
    return (rc == 0 and record.get("head") == head.strip() and record.get("other") == other
            and len(record.get("files") or {}) == len(syncmod.EXPORT_FILES)
            and record["files"] == _index(checkout, store_dir.name))


def _errors(db: Path) -> List[str]:
    conn = open_db(db)
    try:
        return [str(p) for p in check(conn)["errors"]]
    finally:
        conn.close()


def _verify(fresh: Path, events: List[str], sides: Sequence[Side],
            base: Side) -> Tuple[Dict[str, str], List[str]]:
    """The checks that must hold before a file is written; returns the four files, and what
    `cairn check` calls an error in them."""
    conn = open_db(fresh)
    try:
        exported_events = events_lines(conn)
        if exported_events != events:
            raise MergeRefused("the rebuilt store does not export the merged history byte for byte")
        have = set(exported_events)
        issue_lines, mem_lines = [], []
        got_issues, got_mems = set(), set()
        for line in export_lines(conn, True):
            row = json.loads(line)
            if row.get("_type") == "memory":
                mem_lines.append(line)
                got_mems.add(row["key"])
            else:
                issue_lines.append(line)
                got_issues.add(row["id"])
        kinds = [json.loads(l) for l in events]
        deleted = {e.get("issue_id") for e in kinds if e.get("kind") == "deleted"}
        forgot = {e.get("memory_key") for e in kinds if e.get("kind") == "memory_deleted"}
        for side in sides:
            if not set(side.events) <= have:
                raise MergeRefused(f"events of {side.name} would be lost")
            lost = [i for i in side.issues if i not in got_issues and i not in deleted]
            if lost:
                raise MergeRefused(f"issues of {side.name} would be lost: {', '.join(lost[:5])}")
            lost = [k for k in side.memories if k not in got_mems and k not in forgot]
            if lost:
                raise MergeRefused(f"memories of {side.name} would be lost: {', '.join(lost[:5])}")
        seed = allocator_seed(conn)
        used = set(seed.get("used_ids") or [])
        for side in (*sides, base):
            missing = set(side.allocator.get("used_ids") or []) - used
            if missing:
                raise MergeRefused(f"ids {side.name} issued are missing from the allocator: "
                                   f"{', '.join(sorted(missing)[:5])}")
        return {syncmod.ISSUES: "".join(l + "\n" for l in issue_lines),
                syncmod.MEMORIES: "".join(l + "\n" for l in mem_lines),
                syncmod.ALLOCATOR: json.dumps(seed, indent=1, sort_keys=True) + "\n",
                syncmod.EVENTS: "".join(l + "\n" for l in exported_events)}, [
                    str(p) for p in check(conn)["errors"]]
    finally:
        conn.close()
