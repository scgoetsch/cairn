#!/usr/bin/env python3
"""Random writes on two clones of a real store, then `git pull` and `cairn merge` (workspace-d3ct.1).

Each trial: a bare origin and two clones seeded with the four files of a real checkout's store,
a few random writes on each clone (over a handful of shared issues, so they overlap), a commit
on each, a merge on clone b. The expected outcome is worked out from three snapshots (the store before
the writes, and each clone's after), not from the merge code: a conflict whenever both clones
moved one field of one issue off the base to different values (claims included), both made a
new issue under one id (both added a child to one parent), both rewrote one memory key
differently, or one deleted an issue the other changed. Then:

  expected clean  -> the merge succeeds, every write of both clones is in the result, and after
                     b pushes and a pulls and syncs, both clones export the same four files;
  expected refused -> the merge exits 2 and the store and the conflicted files are untouched.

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
    (d / "issues.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' not in r))
    (d / "memories.jsonl").write_text("".join(r + "\n" for r in rows if '"_type":"memory"' in r))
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
    (a / ".cairn" / ".gitignore").write_text("*\n!.gitignore\n!config.json\n" + "".join(f"!{f}\n" for f in FILES))
    cairn(a, "sync")
    run(a, "git", "add", ".cairn")
    run(a, "git", "commit", "-q", "-m", "base")
    run(a, "git", "push", "-q", "origin", "main")
    run(tmp, "git", "clone", "-q", str(origin), str(b))
    cairn(b, "sync")
    return a, b


def random_writes(rng, clone, actor, targets, parents, keys, log):
    """Apply 1-5 writes; record what each changed in `log` (a list of (kind, target, value))."""
    for _ in range(rng.randint(1, 5)):
        op = rng.choice(["create", "child", "title", "priority", "claim", "note", "label", "comment",
                         "remember", "verify", "close", "reopen", "delete"])
        t = rng.choice(targets)
        a = ["--actor", actor]
        if op == "create":
            iid = cairn(clone, "create", "--silent", "--title", f"new {actor} {rng.random():.6f}", *a).stdout.strip()
            log.append(("created", iid, None))
        elif op == "child":
            p = rng.choice(parents)
            r = cairn(clone, "create", "--silent", "--title", f"child {actor}", "--parent", p, *a, ok=False)
            if r.returncode == 0:                         # the parent may have been deleted
                log.append(("child", p, r.stdout.strip()))
        elif op == "title":
            v = f"title by {actor} {rng.randint(0, 2)}"
            if cairn(clone, "update", t, "--title", v, *a, ok=False).returncode == 0:
                log.append(("field", t, ("title", v)))
        elif op == "priority":
            v = rng.randint(0, 4)
            if cairn(clone, "update", t, "-p", str(v), *a, ok=False).returncode == 0:
                log.append(("field", t, ("priority", v)))
        elif op == "claim":
            if cairn(clone, "update", t, "--assignee", actor, "--force", *a, ok=False).returncode == 0:
                log.append(("field", t, ("assignee", actor)))
        elif op == "note":
            if cairn(clone, "note", t, f"note by {actor}", *a, ok=False).returncode == 0:
                log.append(("note", t, f"note by {actor}"))
        elif op == "label":
            lab = f"l{rng.randint(0, 3)}"
            if cairn(clone, "update", t, "--add-label", lab, *a, ok=False).returncode == 0:
                log.append(("label", t, lab))
        elif op == "comment":
            txt = f"comment by {actor} {rng.random():.6f}"
            if cairn(clone, "comment", t, txt, *a, ok=False).returncode == 0:
                log.append(("comment", t, txt))
        elif op == "remember":
            k = rng.choice(keys)
            v = f"body for {k} by {actor} {rng.randint(0, 1)}"
            if cairn(clone, "remember", "--key", k, "--force", v, *a, ok=False).returncode == 0:
                log.append(("memory", k, v))
        elif op == "verify":                              # an event only: never a conflict
            cairn(clone, "verify", rng.choice(keys), *a, ok=False)
        elif op == "reopen":
            cairn(clone, "reopen", t, "--force", *a, ok=False)
        elif op == "close":
            if cairn(clone, "close", t, "--force", *a, ok=False).returncode == 0:
                log.append(("field", t, ("status", "closed")))
        elif op == "delete" and rng.random() < 0.3:
            if cairn(clone, "delete", t, "--force", *a, ok=False).returncode == 0:
                log.append(("deleted", t, None))
                targets.remove(t)
                if not targets:
                    return


def expected_conflict(la, lb) -> bool:
    def final(log, kind):
        out = {}
        for k, t, v in log:
            if k == kind:
                out[(t, v[0]) if kind == "field" else t] = v[1] if kind == "field" else v
        return out
    fa, fb = final(la, "field"), final(lb, "field")
    if any(k in fb and fb[k] != v for k, v in fa.items()):
        return True
    if {t for k, t, _ in la if k == "child"} & {t for k, t, _ in lb if k == "child"}:
        return True
    ma, mb = final(la, "memory"), final(lb, "memory")
    if any(k in mb and mb[k] != v for k, v in ma.items()):
        return True
    da = {t for k, t, _ in la if k == "deleted"}
    db = {t for k, t, _ in lb if k == "deleted"}
    touched_a = {t for k, t, _ in la if k not in ("deleted", "created", "child", "memory")}
    touched_b = {t for k, t, _ in lb if k not in ("deleted", "created", "child", "memory")}
    return bool((da & touched_b) | (db & touched_a))


def snapshot(clone):
    rows = [json.loads(l) for l in cairn(clone, "export", "--all").stdout.splitlines() if l]
    return ({r["id"]: r for r in rows if r.get("_type") == "issue"},
            {r["key"]: r["value"] for r in rows if r.get("_type") == "memory"})


PLAIN = ("title", "description", "priority", "issue_type", "assignee", "defer_until", "started_at")


def snapshot_conflict(base, fa, fb) -> list:
    """Three-way conflicts from the three snapshots alone: a value both sides moved off the base
    to different places; a delete against a change; one id two different new rows; one memory
    key rewritten differently or forgotten against a rewrite. Notes: a conflict only when one
    side did not just append."""
    (bi, bm), (ai, am), (ci, cm) = base, fa, fb
    out = []
    for iid in set(bi) | set(ai) | set(ci):
        b, a, c = bi.get(iid), ai.get(iid), ci.get(iid)
        if b is None:
            if a is not None and c is not None and a != c:
                out.append(("same id", iid))
            continue
        if (a is None) != (c is None):
            survivor = a if c is None else c
            if survivor != b:
                out.append(("delete vs change", iid))
            continue
        if a is None:
            continue
        for f in PLAIN:
            if a.get(f) != b.get(f) and c.get(f) != b.get(f) and a.get(f) != c.get(f):
                out.append((f, iid))
        g = lambda r: (r.get("status"), r.get("closed_at"), r.get("close_reason"))
        if g(a) != g(b) and g(c) != g(b) and g(a) != g(c):
            out.append(("status", iid))
        nb, na, nc = (b.get("notes") or ""), (a.get("notes") or ""), (c.get("notes") or "")
        if na != nb and nc != nb and na != nc and not (na.startswith(nb) and nc.startswith(nb)):
            out.append(("notes", iid))
    for k in set(bm) | set(am) | set(cm):
        b, a, c = bm.get(k), am.get(k), cm.get(k)
        if a != b and c != b and a != c:
            out.append(("memory", k))
    return out


def present(clone, la, lb) -> list:
    """Writes of either side missing from the merged store."""
    missing = []
    issues = {r["id"]: r for r in json.loads(cairn(clone, "list", "--all", "--json", "-n", "0").stdout)}
    mems = json.loads(cairn(clone, "memories", "--json").stdout)
    deleted = {t for log in (la, lb) for k, t, _ in log if k == "deleted"}
    for log in (la, lb):
        for k, t, v in log:
            if t in deleted and k != "memory":
                continue
            if k == "created" and t not in issues:
                missing.append(("created", t))
            elif k == "child" and v not in issues:
                missing.append(("child", v))
            elif k in ("note", "comment", "label") and t in issues:
                full = json.loads(cairn(clone, "show", t, "--json").stdout)[0]
                if k == "note" and v not in (full.get("notes") or ""):
                    missing.append((k, t, v))
                if k == "comment" and v not in [c["text"] for c in full.get("comments") or []]:
                    missing.append((k, t, v))
                if k == "label" and v not in (full.get("labels") or []):
                    missing.append((k, t, v))
            elif k == "memory" and t not in mems:
                missing.append((k, t))
    return missing


def trial(n, rng, source):
    with tempfile.TemporaryDirectory(prefix="cairn-fuzz-") as tmpd:
        tmp = Path(tmpd)
        a, b = setup(tmp, source)
        live = [r["id"] for r in json.loads(cairn(a, "list", "--json", "-n", "0").stdout)]
        targets = rng.sample(live, 4)
        parents = rng.sample(live, 2)
        keys = rng.sample(sorted(json.loads(cairn(a, "memories", "--json").stdout)
                                 .keys() - {"schema_version"}), 2) + ["fresh-key"]
        la, lb = [], []
        base = snapshot(a)
        random_writes(rng, a, "alice", list(targets), parents, keys, la)
        fa = snapshot(a)
        commit(a, "a")
        run(a, "git", "push", "-q", "origin", "main")
        random_writes(rng, b, "bob", list(targets), parents, keys, lb)
        fb = snapshot(b)
        commit(b, "b")
        rebase = rng.random() < 0.5
        p = run(b, "git", "pull", "-q", "--rebase" if rebase else "--no-rebase", "origin", "main", ok=False)
        expected = snapshot_conflict(base, fa, fb)
        want_conflict = bool(expected)
        if p.returncode == 0:
            return ("git merged cleanly (no store conflict)", want_conflict)
        db_before = (b / ".cairn" / "cairn.db").read_bytes()
        m = cairn(b, "merge", ok=False)
        if m.returncode == 2:
            same = (b / ".cairn" / "cairn.db").read_bytes() == db_before
            verdict = "refused" + ("" if same else " BUT THE STORE CHANGED")
            return (verdict if want_conflict else "REFUSED UNEXPECTEDLY: " + " | ".join(m.stderr.strip().splitlines())[:600], want_conflict)
        if m.returncode != 0:
            return (f"ERROR {m.returncode}: " + " | ".join(m.stderr.strip().splitlines())[:600], want_conflict)
        if want_conflict:
            return (f"MERGED A CONFLICT: expected {expected}; a={la} b={lb}", want_conflict)
        miss = present(b, la, lb)
        if miss:
            return (f"LOST WRITES: {miss}", want_conflict)
        if rebase:
            while True:
                c = run(b, "git", "-c", "core.editor=true", "rebase", "--continue", ok=False)
                if c.returncode == 0:
                    break
                if cairn(b, "merge", ok=False).returncode != 0:
                    return ("REBASE STEP NOT MERGEABLE", want_conflict)
        else:
            run(b, "git", "commit", "-q", "--no-edit")
        run(b, "git", "push", "-q", "origin", "main")
        run(a, "git", "pull", "-q", "--no-rebase", "origin", "main")
        cairn(a, "sync")
        for argv in (("export", "--all"), ("export", "--events"), ("export", "--allocator")):
            if cairn(a, *argv).stdout != cairn(b, *argv).stdout:
                return (f"CLONES DIFFER after sync: {argv}", want_conflict)
        chk = cairn(b, "check", ok=False)
        if chk.returncode != 0:
            return (f"CHECK FAILS: {chk.stdout[-300:]}", want_conflict)
        return ("merged, converged" + (" (rebase)" if rebase else " (merge)"), want_conflict)


def main():
    source = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    trials = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    seed = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    rng = random.Random(seed)
    tally = {}
    bad = 0
    for n in range(trials):
        verdict, _want = trial(n, rng, source)
        key = verdict.split(":")[0]
        tally[key] = tally.get(key, 0) + 1
        if verdict.isupper() or verdict.split(":")[0].isupper() or "BUT" in verdict:
            bad += 1
            print(f"trial {n}: {verdict}")
    for k, v in sorted(tally.items()):
        print(f"  {v:3d}  {k}")
    print(f"{trials} trials, seed {seed}: {bad} bad")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
