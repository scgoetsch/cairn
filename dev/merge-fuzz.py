#!/usr/bin/env python3
"""Random writes on two clones of a real store, then `git pull` and `cairn merge` (workspace-d3ct.1).

Each trial: a bare origin and two clones seeded with the four files of a real checkout's store; then
one to three rounds. A round: a few random writes on each clone (over a handful of shared issues, so
they overlap), a commit on each, one side pushes, the other pulls (merge or rebase) and runs `cairn
merge`. `predict` works the outcome out from three snapshots (the store at the last common commit and
each clone's now), not from the merge code: the joined value of every field, or that it is contested.

  predicted clean   -> the merge succeeds, sometimes after an abort and a rerun; the merged store holds
                       exactly the predicted issues and memories; and after a push, a pull and a sync
                       both clones export the same files;
  predicted refused -> the merge exits 2, and the store and the conflicted files are untouched.

    python3 dev/merge-fuzz.py /path/to/checkout [trials] [seed]
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "PYTHONPATH": str(ROOT)}
ENV.pop("BEADS_ACTOR", None)
FILES = ("issues.jsonl", "memories.jsonl", "allocator.json", "events.jsonl")


def run(cwd, *argv, ok=True):
    p = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, env=ENV, check=False)
    if ok and p.returncode != 0:
        raise RuntimeError(f"{argv} in {cwd}: {p.returncode}\n{p.stderr}{p.stdout}")
    return p


def cairn(cwd, *argv, ok=True):
    return run(cwd, sys.executable, "-m", "cairn", *argv, ok=ok)


def refresh(clone: Path):
    rows = cairn(clone, "export", "--all").stdout.splitlines()
    d = clone / ".cairn"
    (d / "issues.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' not in r), encoding="utf-8")
    (d / "memories.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' in r), encoding="utf-8")
    cairn(clone, "export", "--allocator", "-o", str(d / "allocator.json"))
    cairn(clone, "export", "--events", "-o", str(d / "events.jsonl"))


def commit(clone: Path, msg: str):
    refresh(clone)
    run(clone, "git", "add", ".cairn")
    run(clone, "git", "commit", "-q", "--allow-empty", "-m", msg)    # a side whose writes all failed


def setup(tmp: Path, source: Path):
    origin, a, b = tmp / "o.git", tmp / "a", tmp / "b"
    run(tmp, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    run(tmp, "git", "clone", "-q", str(origin), str(a))
    (a / ".cairn").mkdir()
    for f in FILES + ("config.json",):
        shutil.copyfile(source / ".cairn" / f, a / ".cairn" / f)
    (a / ".cairn" / ".gitignore").write_text("*\n!.gitignore\n!config.json\n" + "".join(f"!{f}\n" for f in FILES), encoding="utf-8")
    cairn(a, "sync")
    run(a, "git", "add", ".cairn")
    run(a, "git", "commit", "-q", "-m", "base")
    run(a, "git", "push", "-q", "origin", "main")
    run(tmp, "git", "clone", "-q", str(origin), str(b))
    cairn(b, "sync")
    return a, b


def random_writes(rng, clone, actor, targets, parents, keys):
    a = ["--actor", actor]
    for _ in range(rng.randint(1, 5)):
        t, other = rng.choice(targets), rng.choice(targets)
        label, key = f"l{rng.randint(0, 3)}", rng.choice(keys)
        argv = rng.choice([
            ("create", "--silent", "--title", f"new {actor} {rng.random():.6f}"),
            ("create", "--silent", "--title", f"child {actor}", "--parent", rng.choice(parents)),
            ("update", t, "--title", f"title by {actor} {rng.randint(0, 2)}"),
            ("update", t, "-p", str(rng.randint(0, 4))),
            ("update", t, "--claim"),
            ("unclaim", t),
            ("update", t, "--assignee", actor, "--force"),
            ("note", t, f"note by {actor} {rng.random():.6f}"),
            ("note", t, f"note by {actor} {rng.random():.6f}"),
            ("update", t, "--notes", f"replaced by {actor}", "--force"),
            ("update", t, "--add-label", label),
            ("update", t, "--remove-label", label),
            ("comment", t, f"comment by {actor} {rng.random():.6f}"),
            ("dep", "add", t, other),
            ("dep", "remove", t, other),
            ("defer", t, "--until", f"20{rng.randint(80, 82)}-01-01", "--force"),
            ("remember", "--key", key, "--force", f"body for {key} by {actor} {rng.randint(0, 1)}"),
            ("verify", key),
            ("forget", key),
            ("close", t, "--force"),
            ("reopen", t, "--force"),
            ("delete", t, "--force") if rng.random() < 0.4 else ("verify", key),
        ])
        cairn(clone, *argv, *a, ok=False)               # a refused write is no write


DERIVED = ("dependency_count", "dependent_count", "comment_count")
GROUP = ("status", "closed_at", "close_reason", "defer_until", "assignee", "started_at")
KEEPABLE = ("group", "title", "priority")


def snapshot(clone):
    rows = [json.loads(l) for l in cairn(clone, "export", "--all").stdout.splitlines() if l]
    issues = {}
    for r in rows:
        if r.get("_type") == "issue":
            issues[r["id"]] = {k: v for k, v in r.items() if k not in DERIVED}
    return issues, {r["key"]: r["value"] for r in rows if r.get("_type") == "memory"}


def deps(row):
    return {(d["depends_on_id"], d["type"]) for d in row.get("dependencies") or []}


def flat(row):
    """An issue as comparable parts: plain values, and sets for what has no order."""
    out = {k: v for k, v in row.items() if k not in ("labels", "comments", "dependencies", "updated_at") + GROUP}
    out["group"] = tuple(row.get(k) for k in GROUP)
    out["labels"], out["deps"] = set(row.get("labels") or []), deps(row)
    out["comments"] = {c["id"]: c["text"] for c in row.get("comments") or []}
    return out


def predict(base, ours, theirs, keep_ours=None):
    """(contested, issues, memories): `ours` is git's HEAD side, whose notes come first. keep_ours:
    None, or which side `--keep` takes for the plain fields."""
    (bi, bm), (hi, hm), (oi, om) = base, ours, theirs
    contested, issues, mems = [], {}, {}
    for iid in bi.keys() | hi.keys() | oi.keys():
        b, h, o = (flat(x[iid]) if iid in x else None for x in (bi, hi, oi))
        if b is None:
            if h and o and h != o:
                contested.append(("same id", iid))
            issues[iid] = h or o
            continue
        if h is None and o is None:
            continue
        if h is None or o is None:
            row, there = (o, oi) if h is None else (h, hi)
            if {**row, "deps": 0} != {**b, "deps": 0} or row["deps"] != {d for d in b["deps"] if d[0] in there}:
                contested.append(("delete against change", iid))
            continue
        row = {}
        for k in b.keys() | h.keys() | o.keys():
            vb, vh, vo = b.get(k), h.get(k), o.get(k)
            if k in ("labels", "deps"):
                row[k] = (vh & vo) | (vh - vb) | (vo - vb)
            elif k == "comments":
                row[k] = {**vh, **vo}
            elif vh == vo or vo == vb:
                row[k] = vh
            elif vh == vb:
                row[k] = vo
            elif k == "notes" and all(v and (not vb or v.startswith(vb + "\n")) for v in (vh, vo)):
                row[k] = vh + (vo[len(vb):] if vb else "\n" + vo)
            elif keep_ours is not None and k in KEEPABLE:
                row[k] = vh if keep_ours else vo
            else:
                contested.append((k, iid))
        issues[iid] = {k: v for k, v in row.items() if v is not None}
    for iid, row in issues.items():
        contested += [("link to a deleted issue", iid) for d in (row or {}).get("deps", ()) if d[0] not in issues]
    for k in bm.keys() | hm.keys() | om.keys():
        b, h, o = bm.get(k), hm.get(k), om.get(k)
        if h != o and h != b and o != b:
            contested.append(("memory", k))
        mems[k] = h if o == b or h == o else o
    if not contested and (loop(issues) or any(sum(t == "parent-child" for _, t in r["deps"]) > 1
                                              for r in issues.values())):
        contested.append(("graph", "a loop or two parents"))
    return contested, issues, {k: v for k, v in mems.items() if v is not None}


def loop(issues) -> bool:
    edges = {i: [t for t, kind in r["deps"] if kind in ("blocks", "parent-child")] for i, r in issues.items()}
    state = {}
    for start in edges:
        stack = [(start, iter(edges[start]))]
        if state.get(start):
            continue
        state[start] = 1
        while stack:
            node, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[node] = 2
                stack.pop()
            elif state.get(nxt) == 1:
                return True
            elif not state.get(nxt) and nxt in edges:
                state[nxt] = 1
                stack.append((nxt, iter(edges[nxt])))
    return False


def step(b, op):
    return run(b, "git", "-c", "core.editor=true", op, "--continue", ok=False)


def one_round(rng, a, b, targets, parents, keys):
    """a pushes, b pulls and merges. The verdict, and whether the two go on from one commit."""
    base = snapshot(a)
    random_writes(rng, a, "alice", targets, parents, keys)
    random_writes(rng, b, "bob", targets, parents, keys)
    sa, sb = snapshot(a), snapshot(b)
    had_errors = any(cairn(c, "check", ok=False).returncode for c in (a, b))
    commit(a, "a")
    run(a, "git", "push", "-q", "origin", "main")
    commit(b, "b")
    op = rng.choice(["merge", "rebase"])
    pull = ["git", "pull", "-q", "--rebase" if op == "rebase" else "--no-rebase", "origin", "main"]
    # HEAD is b's branch in a merge and a's commit in a rebase
    keep = rng.choice([None, None, "mine", "other"])                 # "mine" is b's branch in both
    keep_ours = None if keep is None else (keep == "mine") == (op == "merge")
    contested, issues, mems = predict(base, *((sb, sa) if op == "merge" else (sa, sb)), keep_ours)
    keeping = ("--keep", keep) if keep else ()
    if run(b, *pull, ok=False).returncode == 0:
        return "git joined them itself (one side wrote nothing)" if sa == base or sb == base else \
            "GIT JOINED TWO WRITERS", False
    db = (b / ".cairn" / "cairn.db").read_bytes()
    unmerged = run(b, "git", "ls-files", "-u").stdout
    m = cairn(b, "merge", *keeping, ok=False)
    said = " | ".join(m.stderr.strip().splitlines())[:600]
    if (b / ".cairn" / "cairn.db").read_bytes() != db:
        return "THE STORE CHANGED BEFORE THE COMMIT", False
    if m.returncode == 2:
        if not contested:
            return f"REFUSED UNEXPECTEDLY: {said}", False
        return ("refused" if run(b, "git", "ls-files", "-u").stdout == unmerged else
                "REFUSED BUT THE FILES CHANGED"), False
    if m.returncode != 0:
        return f"ERROR: {m.returncode} {said}", False
    if contested:
        return f"MERGED A CONFLICT: {contested}", False
    again = ""
    if rng.random() < 0.3:
        run(b, "git", op, "--abort")
        if snapshot(b) != sb or not cairn(b, "sync", "--status").stdout.startswith("equal"):
            return "ABORT LEFT SOMETHING", False
        run(b, *pull, ok=False)
        cairn(b, "merge", *keeping)
        again = ", after an abort"
    while step(b, op).returncode != 0:
        cairn(b, "merge")
    cairn(b, "sync")
    got_issues, got_mems = snapshot(b)
    got = {i: flat(r) for i, r in got_issues.items()}
    if got != issues or got_mems != mems:
        wrong = [(i, k, (got.get(i) or {}).get(k), (issues.get(i) or {}).get(k)) for i in got.keys() | issues.keys()
                 for k in (got.get(i) or {}).keys() | (issues.get(i) or {}).keys()
                 if (got.get(i) or {}).get(k) != (issues.get(i) or {}).get(k)][:3]
        return f"NOT THE PREDICTED STORE: {op} {wrong or 'memories'}", False
    run(b, "git", "push", "-q", "origin", "main")
    run(a, "git", "pull", "-q", "--no-rebase", "origin", "main")
    cairn(a, "sync")
    for argv in (("export", "--all"), ("export", "--events"), ("export", "--allocator")):
        if cairn(a, *argv).stdout != cairn(b, *argv).stdout:
            return f"CLONES DIFFER: {argv}", False
    if not had_errors and cairn(b, "check", ok=False).returncode != 0:
        return "CHECK FAILS", False
    return f"joined as predicted ({op}{again}{', --keep' if keep else ''})", True


def trial(rng, source):
    out = []
    with tempfile.TemporaryDirectory(prefix="cairn-fuzz-") as tmpd:
        a, b = setup(Path(tmpd), source)
        live = [r["id"] for r in json.loads(cairn(a, "list", "--json", "-n", "0").stdout)]
        keys = rng.sample(sorted(json.loads(cairn(a, "memories", "--json").stdout).keys() - {"schema_version"}), 2)
        args = rng.sample(live, 4), rng.sample(live, 2), [*keys, "fresh-key"]
        for _ in range(rng.randint(1, 3)):
            verdict, go_on = one_round(rng, a, b, *args)
            out.append(verdict)
            if not go_on:
                break
            a, b = b, a
    return out


def main():
    source = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    trials = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    seed = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    rng = random.Random(seed)
    tally, bad = {}, 0
    for n in range(trials):
        for verdict in trial(rng, source):
            key = verdict.split(":")[0]
            tally[key] = tally.get(key, 0) + 1
            if key.isupper():
                bad += 1
                print(f"trial {n}: {verdict}", flush=True)
    for k, v in sorted(tally.items()):
        print(f"  {v:3d}  {k}")
    print(f"{trials} trials, seed {seed}: {bad} bad")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
