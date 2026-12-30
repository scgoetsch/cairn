"""A short run of dev/sync-stress.py: writers, a reader and two syncs on one store that is behind.
No write that returned may be missing afterwards (workspace-jmgr, workspace-0quz). Six seconds
finds a gross break, not a rare one; CI runs it for minutes, and with the renaming control."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "dev" / "sync-stress.py"


class SyncStressTest(unittest.TestCase):
    def test_no_write_that_returned_is_lost_beside_a_sync(self) -> None:
        done = subprocess.run([sys.executable, str(SCRIPT), "6", "--json"], capture_output=True,
                              encoding="utf-8", check=False, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["lost"], result["no_store"]), (0, 0), result)
        self.assertGreater(result["rebuilds"], 0, result)     # else nothing was tested
        self.assertGreater(result["writes"], 0, result)
