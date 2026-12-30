#!/usr/bin/env python3
"""`cairn sync` under load: does a write that returned survive a rebuild of the store beside it?

The check that found the lost write of workspace-jmgr and passed 0.13.1 (workspace-0quz). A round
is one store that is behind its exports, two syncs, a reader that keeps opening it, and one to three
writers with one write each at a random moment near the swap. After the round every write that
returned must be in the store, and a store must be there. Odd rounds add random waits around the
steps of the swap, which is where the interleavings are.

    python3 dev/sync-stress.py [SECONDS] [--control] [--seed N] [--json]

Exit 1 when a write was lost or a round ended without a usable store. `--control` swaps the way
cairn 0.13.0 did, by renaming the file, and writes the way it did, reading the file's inode after
opening it: the known-bad case, there to show that this script can see a loss. It always exits 0.
A short run that loses nothing proves little; the loss is rare per round.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cairn import __version__  # noqa: E402 — after the path
from cairn import sync as syncmod  # noqa: E402
from cairn.store import BUSY_TIMEOUT_MS, StoreError, open_db, open_writable  # noqa: E402
from cairn.writer import Writer  # noqa: E402

ENV = {**os.environ, "BEADS_ACTOR": "stress", "PYTHONPATH": str(ROOT)}
WIDE = [False]                                   # this round waits around the swap's steps


def cairn(cwd: Path, *argv: str) -> bytes:
    done = subprocess.run([sys.executable, str(ROOT / "bin" / "cairn"), *argv], cwd=cwd, env=ENV,
                          capture_output=True, check=False, timeout=120)
    if done.returncode:
        sys.exit(f"setup: cairn {' '.join(argv)}: {done.stderr.decode(errors='replace')}")
    return done.stdout.replace(b"\r\n", b"\n")


def slow(function):
    def waited(*args):
        if WIDE[0]:
            time.sleep(random.random() * 0.02)
        result = function(*args)
        if WIDE[0]:
            time.sleep(random.random() * 0.02)
        return result
    return waited


def rename_swap(path: Path, fresh: Path, judged):
    """cairn 0.13.0's swap: the store file is renamed away and the new one linked in its place."""
    if judged is None:
        os.link(fresh, path)
        return None
    inode, _, events = judged
    backup = path.with_name(f"{path.name}.before-sync-{uuid.uuid4().hex[:8]}")
    stale = StoreError("a write landed while the store was being rebuilt; run `cairn sync` again")
    if os.name == "nt":                              # cannot rename an open file: close, then rename
        open_writable(path).close()
        deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                os.rename(path, backup)
                break
            except PermissionError as exc:
                if time.monotonic() > deadline:
                    raise StoreError(f"another program keeps {path} open") from exc
                time.sleep(0.05)
        try:
            conn = open_writable(backup)
            try:
                found = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            finally:
                conn.close()
            if os.stat(backup).st_ino != inode or found != events:
                raise stale
            os.link(fresh, path)
        except BaseException:
            if not path.exists():
                os.rename(backup, path)
            raise
        return backup
    conn = open_writable(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("BEGIN IMMEDIATE")
        if os.stat(path).st_ino != inode or conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] != events:
            raise stale
        os.replace(path, backup)
        for suffix in ("-wal", "-shm"):
            if Path(f"{path}{suffix}").exists():
                os.replace(f"{path}{suffix}", f"{backup}{suffix}")
        os.link(fresh, path)
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    open_writable(path).close()
    return backup


def seed(root: Path):
    """A clone whose exports hold two issues, and a copy of its database from when it held one."""
    clone = root / "seed"
    clone.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=clone, check=True, timeout=60)
    store = clone / ".cairn"

    def export() -> None:
        (store / syncmod.ISSUES).write_bytes(cairn(clone, "export"))
        (store / syncmod.EVENTS).write_bytes(cairn(clone, "export", "--events"))
        (store / syncmod.MEMORIES).write_bytes(b"")

    cairn(clone, "init", "-p", "t")
    cairn(clone, "create", "--title", "one")
    conn = open_writable(store / "cairn.db")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    behind = root / "behind.db"
    shutil.copy(store / "cairn.db", behind)
    cairn(clone, "create", "--title", "two")
    export()
    return store, behind


def run(seconds: float, control: bool) -> dict:
    root = Path(tempfile.mkdtemp(prefix="cairn-sync-stress-"))
    exports, behind = seed(root)
    os.rename, os.link = slow(os.rename), slow(os.link)        # the control's steps, and place()
    for name in ("_backup", "_copy_content"):                  # 0.13.1's steps
        setattr(syncmod, name, slow(getattr(syncmod, name)))
    if control:
        syncmod._swap_in = rename_swap
    said: collections.Counter = collections.Counter()
    total = {"rounds": 0, "rebuilds": 0, "writes": 0, "writes_beside_a_rebuild": 0, "lost": 0, "no_store": 0}
    span = [0.0]                                                # how long one sync takes here
    lock = threading.Lock()
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        number = total["rounds"]
        clone = root / f"r{number}"
        store = clone / ".cairn"
        store.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=clone, check=True, timeout=60)
        for file in exports.iterdir():
            if not file.name.startswith("cairn.db"):
                shutil.copy(file, store / file.name)
        path = store / "cairn.db"
        shutil.copy(behind, path)
        WIDE[0] = number % 2 == 1
        returned: list = []
        over = threading.Event()
        rebuilds_before = total["rebuilds"]

        def note(who: str, exc: Exception, number=number) -> None:
            text = str(exc).replace(str(root), "~").replace(f"r{number}", "rN")[:150]
            with lock:
                said[f"{who}: {type(exc).__name__}: {text}"] += 1

        def write(index: int, number=number, path=path, returned=returned, note=note) -> None:
            time.sleep(random.random() * span[0] * 2.5)
            token = f"w{number}-{index}"
            try:
                inode = None if control else os.stat(path).st_ino
                conn = open_writable(path)
                try:
                    if control:                      # 0.13.0 read it after opening (workspace-jmgr)
                        inode = os.stat(path).st_ino
                    writer = Writer(conn, actor="w", db_file=path, db_inode=inode)
                    with writer.transaction() as now:
                        writer._event(now, "probe", {}, memory_key=token)
                finally:
                    conn.close()
                returned.append(token)
            except Exception as exc:  # noqa: BLE001 — a refused write is an outcome, counted below
                note("writer", exc)

        def read(path=path, over=over, note=note) -> None:
            while not over.is_set():
                try:
                    conn = open_db(path)
                    try:
                        conn.execute("SELECT COUNT(*) FROM events").fetchone()
                    finally:
                        conn.close()
                except Exception as exc:  # noqa: BLE001 — counted
                    note("reader", exc)
                time.sleep(random.random() * 0.01)

        def sync(store=store, note=note) -> None:
            begun = time.monotonic()
            try:
                if syncmod.sync(store).rebuilt:
                    took = time.monotonic() - begun
                    with lock:
                        total["rebuilds"] += 1
                        span[0] = span[0] * 0.8 + took * 0.2 if span[0] else took
            except Exception as exc:  # noqa: BLE001 — counted
                note("sync", exc)

        # round 0 has no writer: it measures how long a sync takes
        writers = [threading.Thread(target=write, args=(i,)) for i in range(random.randint(1, 3) if number else 0)]
        threads = writers + [threading.Thread(target=sync) for _ in range(2)]
        reader = threading.Thread(target=read)
        reader.start()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        over.set()
        reader.join()

        total["writes"] += len(returned)
        if total["rebuilds"] > rebuilds_before:
            total["writes_beside_a_rebuild"] += len(returned)
        kind = "wide" if WIDE[0] else "plain"
        try:
            conn = open_db(path)
            try:
                have = {row[0] for row in conn.execute("SELECT memory_key FROM events WHERE kind = 'probe'")}
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — reported
            total["no_store"] += 1
            print(f"NO USABLE STORE after round {number} ({kind}): {exc}; "
                  f"{sorted(f.name for f in store.iterdir())}", file=sys.stderr)
        else:
            gone = [token for token in returned if token not in have]
            total["lost"] += len(gone)
            if gone and total["lost"] < 12:
                print(f"LOST {gone} ({kind}); {sorted(f.name for f in store.iterdir())}", file=sys.stderr)
            if not gone:
                shutil.rmtree(clone, ignore_errors=True)        # keep only the rounds that failed
        total["rounds"] += 1
    total.update(version=__version__, os=os.name, control=control, seconds_per_sync=round(span[0], 3),
                 said=dict(said.most_common(20)), kept=str(root))
    if not total["lost"] and not total["no_store"]:
        shutil.rmtree(root, ignore_errors=True)
        total["kept"] = None
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("seconds", nargs="?", type=float, default=60.0)
    parser.add_argument("--control", action="store_true", help="swap by renaming the file, as before 0.13.1")
    parser.add_argument("--seed", type=int, help="for the random waits; thread timing is still the machine's")
    parser.add_argument("--json", action="store_true", help="one JSON object on stdout")
    args = parser.parse_args()
    random.seed(args.seed)
    result = run(args.seconds, args.control)
    if args.json:
        print(json.dumps(result))
    else:
        print(f"cairn {result['version']} on {result['os']}{' (control: rename swap)' if args.control else ''}: "
              f"{result['rounds']} rounds, {result['rebuilds']} rebuilds, {result['writes']} writes returned "
              f"({result['writes_beside_a_rebuild']} in rounds with a rebuild), {result['lost']} lost, "
              f"{result['no_store']} rounds without a usable store; one sync takes {result['seconds_per_sync']}s")
        for text, count in result["said"].items():
            print(f"{count:6} {text}")
        if result["kept"]:
            print(f"failed rounds kept in {result['kept']}")
    return 0 if args.control or not (result["lost"] or result["no_store"]) else 1


if __name__ == "__main__":
    sys.exit(main())
