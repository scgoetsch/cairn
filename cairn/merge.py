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

  sides     "mine" is the branch being worked on: HEAD in a merge, the branch being replayed in a
            rebase (its whole tip at the first step that conflicts, so the first commit takes the
            branch's store history and later store-only commits become empty). "Other" is what it
            meets. The base is their one merge base.
  events    HEAD's lines byte for byte, then the other commit's new ones, then one `merge_kept` for
            each issue --keep settled. Every line of the base must still be in both sides, byte for
            byte, and no other line may be in both: a write that reached both sides by different
            commits (a cherry-pick, a branch rebased after it was shared) has no ancestor to merge
            from, and is refused.
  issues    a field only one side changed: that side's. Both to one value: that value.
            notes both appended: base, HEAD's tail, the other's tail; the first notes of an issue
            written on both sides are two notes, HEAD's first, as `cairn note` joins them. labels,
            dependencies, comments: three-way sets. updated_at: the later. status, closed_at,
            close_reason, defer_until, assignee and started_at move as one group, so a claim is
            never spliced with a close, a defer or an assignment. Anything else both changed: a
            conflict.
  presence  created on one side: kept. Two issues under one id (a child number is certain to
            collide when both added a child to one parent): a conflict. Deleted on one side and
            changed on the other, or linked to from the other: a conflict.
  memories  the same rules on the body: one side changed it, kept; both differently, a conflict;
            forget against an edit, a conflict.
  allocator every id either side issued; each child counter the larger.

A conflict refuses the merge, names every one, and writes nothing. `--keep mine|other` settles
the contested plain fields (and the status group) of issues by taking one side's value, and records
it as an event: when the other clone settled the same conflict the other way, neither history holds
the other's, and sync and merge both refuse. It never settles an id collision, a delete against an edit, a memory body,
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
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import sync as syncmod
from . import timeutil
from .importer import SourceError, build_writable, detect_dep_order
from .queries import DEFAULT_DEP_ORDER, DEP_ORDERS, allocator_seed, check, events_lines, export_lines, go_json
from .store import DB_FILENAME, StoreError, db_path, get_meta, load_config, open_db, replace

MISSING = object()
OPERATIONS = (("REBASE_HEAD", "rebase"), ("MERGE_HEAD", "merge"), ("CHERRY_PICK_HEAD", "cherry-pick"))
STATUS_GROUP = ("status", "closed_at", "close_reason", "defer_until", "assignee", "started_at")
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
        out = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, encoding="utf-8",
                             timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoreError(f"git could not run: {exc}") from None
    return out.returncode, out.stdout


def operation(checkout: Path) -> Tuple[str, str]:
    """(what git is doing, the other commit)."""
    gitdir = git_dir(checkout)
    rebasing = gitdir is not None and any((gitdir / d).is_dir() for d in ("rebase-merge", "rebase-apply"))
    for ref, name in OPERATIONS:
        if name == "rebase" and not rebasing:
            continue                       # git leaves REBASE_HEAD behind when a rebase is over
        rc, out = _git(checkout, "rev-parse", "-q", "--verify", ref)
        if rc == 0:
            return name, out.strip()
    raise MergeRefused("no git merge or rebase is under way here: `cairn merge` "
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
    missing = [n for n in syncmod.EXPORT_FILES if _show(checkout, ref, f"{where}/{n}") is None]
    if missing and name != "the merge base":      # a base from before a file was tracked is just older
        # Read as empty, an untracked memories.jsonl would join to no memories at all.
        raise MergeRefused(f"{name} ({ref[:12]}) does not track {', '.join(missing)}: git has to carry all "
                           "four store files for two clones to be joined. Abort the git operation, commit "
                           "the missing file on both clones, and start it again")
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
               conflicts: List[Conflict], dep_order: str = DEFAULT_DEP_ORDER) -> Any:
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
    else:
        result.sort(key=lambda d: DEP_ORDERS[dep_order](target, str(d.get("depends_on_id"))))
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
                kept: Dict[str, List[str]], dep_order: str = DEFAULT_DEP_ORDER) -> Dict[str, Any]:
    """The base and both sides have the issue, and both changed it."""
    out: Dict[str, Any] = {}
    keys = list(m) + [k for k in o if k not in m]
    if b is not None:
        keys += [k for k in b if k not in keys]
    group = [(_get(b, s), _get(m, s), _get(o, s)) for s in STATUS_GROUP]
    gb, gm, go = (tuple(x[i] for x in group) for i in range(3))
    if gm == go or go == gb:
        pick = gm
    elif gm == gb:
        pick = go
    else:
        pick = gm if keep != "other" else go
        if keep:
            kept.setdefault(iid, []).extend(STATUS_GROUP)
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
            v = _merge_set(k, bv, mv, ov, iid, conflicts, dep_order)
        elif k in STATUS_GROUP:
            v = pick[STATUS_GROUP.index(k)]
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
            kept.setdefault(iid, []).append(k)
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
    until, who = (group[STATUS_GROUP.index(k)] for k in ("defer_until", "assignee"))
    return (_short(group[0]) + ("" if until is MISSING or until is None else f" until {until}")
            + (", no assignee" if who is MISSING or not who else f", assignee {who}"))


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


def merge_sides(base: Side, mine: Side, other: Side, head_is_mine: bool,
                keep: Optional[str] = None) -> Tuple[Dict[str, Dict[str, Any]], List[str], Dict[str, str],
                                                     Dict[str, Any], List[str], List[Conflict], Dict[str, List[str]]]:
    """(issues in output order, ..., memories, allocator, merged event lines, conflicts, kept)."""
    conflicts: List[Conflict] = []
    kept: Dict[str, List[str]] = {}         # issue id -> the fields --keep settled
    dep_order = detect_dep_order(list(mine.issues.values()) + list(other.issues.values())) or DEFAULT_DEP_ORDER
    head, tail = (mine, other) if head_is_mine else (other, mine)

    # events: HEAD's lines, then the other's that are new. The orders may differ (an earlier merge
    # put each clone's own lines first), so the base is looked for line by line, not as a prefix.
    old = set(base.events)
    for side in (head, tail):
        if not old <= set(side.events):
            raise MergeRefused(f"{side.name} ({side.ref[:12]}) lacks events of the merge base: an "
                               "older event line was changed or dropped there")
    _refuse_shared((set(head.events) & set(tail.events)) - old)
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

    # issues
    ids = list(mine.issues) + [i for i in other.issues if i not in mine.issues]
    ids += [i for i in base.issues if i not in ids]
    merged: Dict[str, Dict[str, Any]] = {}
    used_m = set(mine.allocator.get("used_ids") or [])
    used_o = set(other.allocator.get("used_ids") or [])
    used_b = set(base.allocator.get("used_ids") or [])
    for iid in ids:
        b, m, o = base.issues.get(iid), mine.issues.get(iid), other.issues.get(iid)
        if b is None:
            if m is not None and o is not None:
                if m == o:
                    merged[iid] = m
                else:
                    conflicts.append(Conflict("id", iid, "created on both sides as different issues "
                                              "(two clones issued the same id)"))
                    merged[iid] = m
                continue
            row, gone = (m, used_o) if m is not None else (o, used_m)
            if row is None:
                continue
            if iid in gone and iid not in used_b:
                conflicts.append(Conflict("id", iid, "issued on both sides as different issues, one "
                                          "of them deleted since"))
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
            merged[iid] = merge_issue(iid, b, m, o, head_is_mine, keep, conflicts, kept, dep_order)
    known = base.issues.keys() | mine.issues.keys() | other.issues.keys()
    named = {c.target for c in conflicts if c.kind in ("id", "delete")}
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
    used = sorted(used_m | used_o | used_b)
    counters: Dict[str, int] = {}
    for side in (base, mine, other):
        for parent, n_ in (side.allocator.get("child_counters") or {}).items():
            counters[parent] = max(counters.get(parent, 0), int(n_))
    if alloc or used:
        alloc["used_ids"] = used
        alloc["child_counters"] = dict(sorted(counters.items()))
    return merged, ids, mems, alloc, events, conflicts, kept


def _refuse_shared(lines: Set[str]) -> None:
    if lines:
        raise MergeRefused(f"{len(lines)} store event(s) are on both sides but not in their merge base: the "
                           "same writes came by different commits (a cherry-pick, or a branch rebased "
                           "after another clone had it), so there is no common state to compare with. "
                           "Abort the git operation and redo the fewer writes on the other side")


def _kept_events(kept: Dict[str, List[str]], keep: Optional[str], result: "MergeResult",
                 merged: Dict[str, Dict[str, Any]], actor: str) -> List[str]:
    """What --keep decided, one event per issue: without it two clones that decided opposite ways
    would hold the same history and different issues."""
    now = timeutil.now_iso()
    out = []
    for iid, fields in kept.items():
        result.kept.append(f"{iid}: {', '.join(fields)} from {keep}")
        data = {"fields": fields, "side": keep, "values": {f: merged[iid][f] for f in sorted(fields)
                                                           if merged[iid].get(f) is not None}}
        out.append(go_json({"_type": "event", "id": f"ev-{uuid.uuid4().hex}", "kind": "merge_kept",
                            "issue_id": iid, "memory_key": None, "actor": actor, "created_at": now,
                            "data": data}))
    return out


# -- applying ---------------------------------------------------------------------------------

def run_merge(store_dir: Path, *, keep: Optional[str] = None, dry_run: bool = False,
              hot_path: Optional[Path] = None, actor: str = "") -> MergeResult:
    checkout = store_dir.parent
    where = store_dir.name
    if (checkout / syncmod.EXPORTS_DIRNAME / syncmod.EVENTS).is_file() and where != syncmod.EXPORTS_DIRNAME \
            and not (store_dir / syncmod.EVENTS).is_file():
        raise MergeRefused("the tracked files are still in .beads/: move them to .cairn/ first (cairn 0.7.0)")
    op, other_ref = operation(checkout)
    if op == "cherry-pick":
        files = " ".join(f"{where}/{n}" for n in syncmod.EXPORT_FILES)
        raise MergeRefused("a cherry-pick is not joined: its store writes would later meet themselves "
                           "when the branch is merged. Abort it and merge or rebase the branch; or take "
                           f"only the commit's other files: git checkout HEAD -- {files}, then "
                           "git cherry-pick --continue")
    rc, head_ref = _git(checkout, "rev-parse", "HEAD")
    if rc != 0:
        raise MergeRefused("git has no HEAD commit here")
    head_ref = head_ref.strip()
    head = read_side(checkout, where, head_ref, "HEAD")
    done = False
    if op == "rebase":
        # A rebase replays the branch one commit at a time, but the store holds the history of the
        # branch's tip (orig-head): that tip is joined whole, at the first step that conflicts.
        folder, tip, onto = _rebase_state(checkout)
        base_ref = _merge_base(checkout, head_ref, tip, "HEAD and the branch being rebased")
        mine, other, head_is_mine = read_side(checkout, where, tip, "the branch being rebased"), head, False
        fresh_lines = set(mine.events) - set(read_side(checkout, where, base_ref, "the merge base").events)
        _refuse_shared(fresh_lines & set(read_side(checkout, where, onto, "the commit rebased onto").events))
        done = bool(fresh_lines) and fresh_lines <= set(head.events)
        if not done:
            _refuse_dropped(checkout, where, folder, base_ref, tip, other_ref, set(head.events))
    else:
        mine, head_is_mine = head, True
        other = read_side(checkout, where, other_ref, "MERGE_HEAD")
        base_ref = _merge_base(checkout, head_ref, other_ref, "HEAD and MERGE_HEAD")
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

    if set(mine.events) | set(other.events) <= set(store_events):
        raise MergeRefused("the store already holds both sides' history (two worktrees of one "
                           "store): regenerate the files from it (tools/refresh-beads-exports.sh)")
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

    base = read_side(checkout, where, base_ref, "the merge base")
    merged, order, mems, alloc, events, conflicts, kept = merge_sides(
        base, mine, other, head_is_mine, keep)
    result.conflicts = conflicts
    result.added_events = len(events) - len(mine.events)
    result.issues_in = {"base": len(base.issues), "mine": len(mine.issues), "other": len(other.issues),
                        "merged": len(merged)}
    _refuse_unexported(store_events, events, mine)
    if conflicts:
        raise MergeRefused(f"{len(conflicts)} conflict(s); nothing was written", conflicts)
    events += _kept_events(kept, keep, result, merged, actor)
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
        out, problems = _verify(fresh, events, [mine, other], base)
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


def _rebase_state(checkout: Path) -> Tuple[Path, str, str]:
    """(git's folder, the branch's tip before the rebase, the commit it is rebased onto)."""
    gitdir = git_dir(checkout)
    folder = gitdir / "rebase-merge" if gitdir else None
    try:
        tip, onto = ((folder / n).read_text(encoding="utf-8").strip() for n in ("orig-head", "onto")) if folder else ("", "")
    except OSError:
        tip = onto = ""
    if not folder or not tip or not onto or not (folder / "git-rebase-todo").is_file():
        raise MergeRefused("cannot tell what git is rebasing (`git rebase --apply` keeps no list of its "
                           "commits): abort it, and rebase without --apply, or merge")
    return folder, tip, onto


PICKS = ("pick", "p", "reword", "r", "edit", "e", "squash", "s", "fixup", "f", "merge", "m")


def _refuse_dropped(checkout: Path, where: str, folder: Path, base_ref: str, tip: str, current: str,
                    onto: Set[str]) -> None:
    """The branch's tip is joined whole, so a commit the rebase leaves out (`rebase -i` with a line
    removed, `--onto`, `rebase --skip` before this step) would come back in the store files. Refused
    when it holds store writes that HEAD lacks: what is not lost is the step at hand, or to come."""
    coming = {current}
    for line in (folder / "git-rebase-todo").read_text(encoding="utf-8", errors="replace").splitlines():
        words = [w for w in line.split() if not w.startswith("-")]
        if len(words) > 1 and words[0] in PICKS:
            rc, out = _git(checkout, "rev-parse", "-q", "--verify", f"{words[1]}^{{commit}}")
            if rc == 0:
                coming.add(out.strip())
    rc, out = _git(checkout, "rev-list", "--no-merges", f"{base_ref}..{tip}")
    if rc != 0:
        raise MergeRefused("git cannot list the commits being rebased")
    for commit in out.split():
        if commit in coming:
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
            replace(tmp, store_dir / name)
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


def _index(checkout: Path, where: str, commit: Optional[str] = None) -> Dict[str, str]:
    """{file: blob id} of the four files as staged (an unmerged one is left out), or in a commit."""
    ask = ("ls-files", "-s") if commit is None else ("ls-tree", commit)
    rc, out = _git(checkout, *ask, "--", *[f"{where}/{n}" for n in syncmod.EXPORT_FILES])
    found: Dict[str, str] = {}
    for line in out.splitlines() if rc == 0 else []:
        meta, _, path = line.partition("\t")
        fields = meta.split()                  # "mode blob stage", or "mode blob <id>" in a commit
        blob = fields[1] if commit is None else fields[2]
        if commit is not None or fields[2] == "0":
            found[path.rsplit("/", 1)[-1]] = blob
    return found


def staged_by_merge(store_dir: Path) -> bool:
    """For a pre-commit check, during a git merge, rebase or cherry-pick: the staged store files are
    ahead of the store on purpose, and `cairn sync` takes them in after the commit. True when the
    index holds exactly what `cairn merge` staged for this operation; or, when only one side had
    store writes and git took its files by itself, exactly that commit's four files, with every
    event of the commits being joined and of this store in them."""
    checkout, where = store_dir.parent, store_dir.name
    gitdir = git_dir(checkout)
    try:
        op, other = operation(checkout)
    except MergeRefused:
        return False
    rc, head = _git(checkout, "rev-parse", "HEAD")
    index = _index(checkout, where)
    if rc != 0 or len(index) != len(syncmod.EXPORT_FILES):
        return False
    head = head.strip()
    try:
        record = json.loads((gitdir / RECORD).read_text(encoding="utf-8")) if gitdir else {}
    except (OSError, ValueError):
        record = {}
    if (record.get("head"), record.get("other"), record.get("files")) == (head, other, index):
        return True

    def events(ref: str) -> Set[str]:
        return {l for l in (_show(checkout, ref, f"{where}/{syncmod.EVENTS}") or "").split("\n") if l}
    taken = next((c for c in (other, head) if _index(checkout, where, c) == index), None)
    if taken is None or not db_path(store_dir).is_file():
        return False
    conn = open_db(db_path(store_dir))
    try:
        needed = set(events_lines(conn)) | events(head) | (events(other) if op == "merge" else set())
    finally:
        conn.close()
    return needed <= events(taken)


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
