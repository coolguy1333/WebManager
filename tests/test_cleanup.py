import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from webmanager import cleanup


class CleanFilesTests(unittest.TestCase):
    def test_removes_only_old_snapshots_and_logs(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryDirectory() as logs:
            temp, logs = Path(temp), Path(logs)
            old = time.time() - 7200
            for name in ("wm-data-snapshot-a.tar", "wm-data-snapshot-new.tar", "other.tar"):
                (temp / name).write_bytes(b"x" * 2048)
            os.utime(temp / "wm-data-snapshot-a.tar", (old, old))
            os.utime(temp / "other.tar", (old, old))
            (logs / "1.log").write_text("old")
            (logs / "2.log").write_text("new")
            ancient = time.time() - 90 * 86400
            os.utime(logs / "1.log", (ancient, ancient))
            cleanup.clean_files(logs, temp)
            self.assertFalse((temp / "wm-data-snapshot-a.tar").exists())
            self.assertTrue((temp / "wm-data-snapshot-new.tar").exists())
            self.assertTrue((temp / "other.tar").exists())
            self.assertFalse((logs / "1.log").exists())
            self.assertTrue((logs / "2.log").exists())


class CleanContainersTests(unittest.TestCase):
    def test_never_removes_app_containers(self):
        calls = []

        def fake(binary, arguments, timeout=600):
            calls.append(arguments)
            if arguments[0] == "ps":
                return "webmanager-app-3\nbuildleft\n"
            return "Total reclaimed space: 1GB\n"

        with patch.object(cleanup, "_docker", fake):
            cleanup.clean_containers("docker", aggressive=True)
        removal = [c for c in calls if c[0] == "rm"][0]
        self.assertEqual(removal, ["rm", "buildleft"])
        self.assertIn(["builder", "prune", "-f"], calls)
        self.assertNotIn("-a", [a for c in calls for a in c if c[0] != "ps"])

    def test_routine_keeps_recent_cache(self):
        calls = []
        with patch.object(cleanup, "_docker", lambda b, a, timeout=600: calls.append(a) or ""):
            cleanup.clean_containers("docker")
        self.assertIn(["builder", "prune", "-f", "--filter", "until=24h"], calls)


if __name__ == "__main__":
    unittest.main()
