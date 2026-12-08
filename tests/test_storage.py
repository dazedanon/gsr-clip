from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from gsr_clip import storage
from gsr_clip.config import Config


class EnforceLimitTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = Config()
        self.cfg.paths.sessions = str(Path(tmp.name) / "sessions")
        self.cfg.paths.replays = str(Path(tmp.name) / "replays")
        self.cfg.ensure_dirs()

    def recording(self, name: str, age_s: float, size: int = 100) -> Path:
        p = self.cfg.paths.sessions_path / name
        p.write_bytes(b"x" * size)
        then = time.time() - age_s
        os.utime(p, (then, then))
        return p

    def test_each_deleted_recording_is_logged_by_name(self) -> None:
        oldest = self.recording("Game_2026-11-01_10-00-00.mp4", 3000)
        older = self.recording("Game_2026-11-02_10-00-00.mp4", 2000)
        newest = self.recording("Game_2026-11-03_10-00-00.mp4", 1000)
        self.cfg.storage.max_size_gb = 150 / 1024 ** 3

        with self.assertLogs("gsr-clip.storage", "INFO") as logs:
            freed, deleted = storage.enforce_limit(self.cfg)

        self.assertEqual(deleted, [oldest, older])
        self.assertEqual(freed, 200)
        self.assertTrue(newest.exists())
        text = "\n".join(logs.output)
        self.assertIn(str(oldest), text)
        self.assertIn(str(older), text)
        self.assertNotIn(newest.name, text)


if __name__ == "__main__":
    unittest.main()
