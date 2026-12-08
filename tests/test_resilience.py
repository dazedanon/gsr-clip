from __future__ import annotations

import asyncio
import os
import signal
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from gsr_clip import storage
from gsr_clip.config import Config
from gsr_clip.daemon import Daemon
from gsr_clip.gsr_process import GSRProcess
from gsr_clip.highlights import SessionRecord


class FakeGSR:
    def __init__(self, alive: bool, fail_toggle: bool = False) -> None:
        self.alive = alive
        self.fail_toggle = fail_toggle
        self.pid = 1234 if alive else None
        self.returncode = None if alive else 1
        self.toggles = 0
        self.starts = 0

    def is_alive(self) -> bool:
        return self.alive

    def toggle_session(self) -> None:
        if not self.alive or self.fail_toggle:
            self.alive = False
            raise RuntimeError("dead recorder")
        self.toggles += 1

    def start(self) -> None:
        self.starts += 1
        self.alive = True

    def stop(self, timeout: float = 5.0) -> None:
        self.alive = False


def active_record(pid: int = 4242) -> SessionRecord:
    return SessionRecord(
        game="Test Game",
        appid="123",
        watched_pid=pid,
        started_at=datetime.now().isoformat(timespec="seconds"),
        started_monotonic=0.0,
        planned_name="Test_Game.mp4",
    )


class StorageGrowthTests(unittest.TestCase):
    def test_counts_only_growth_since_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            directory = Path(td)
            old = directory / "old.mp4"
            old.write_bytes(b"old")
            baseline = storage.video_sizes(directory)
            old.write_bytes(b"old-more")
            (directory / "new.mkv").write_bytes(b"new")
            (directory / "note.txt").write_bytes(b"ignored")

            self.assertEqual(storage.bytes_grown_since(directory, baseline), 8)


class CaptureSourceTests(unittest.TestCase):
    def test_portal_source_includes_restore_options(self) -> None:
        cfg = Config()
        cfg.recording.capture_source = "portal"

        argv = GSRProcess(cfg).build_argv()

        self.assertEqual(argv[argv.index("-w") + 1], "portal")
        self.assertIn("-restore-portal-session", argv)

    def test_direct_monitor_skips_portal_options(self) -> None:
        cfg = Config()
        cfg.recording.capture_source = "HDMI-A-1"

        argv = GSRProcess(cfg).build_argv()

        self.assertEqual(argv[argv.index("-w") + 1], "HDMI-A-1")
        self.assertNotIn("-restore-portal-session", argv)

    def test_recorder_does_not_print_fps_every_second(self) -> None:
        argv = GSRProcess(Config()).build_argv()

        self.assertEqual(argv[argv.index("-v") + 1], "no")


class DaemonResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = Config()
        self.cfg.recording.always_on = False
        self.cfg.paths.sessions = str(Path(self.tmp.name) / "sessions")
        self.cfg.paths.replays = str(Path(self.tmp.name) / "replays")
        self.cfg.ensure_dirs()

    def make_daemon(self, alive: bool) -> Daemon:
        daemon = Daemon(self.cfg)
        daemon.gsr = FakeGSR(alive)  # type: ignore[assignment]
        daemon.notify = lambda *_args: None  # type: ignore[method-assign]
        daemon.session = active_record()
        daemon.session_active = True
        daemon._session_size_baseline = storage.video_sizes(self.cfg.paths.sessions_path)
        return daemon

    async def test_dead_recorder_clears_sessions_only_state(self) -> None:
        daemon = self.make_daemon(alive=False)

        await daemon._health_check()

        self.assertFalse(daemon.session_active)
        self.assertIsNone(daemon.session)
        self.assertEqual(daemon.gsr.starts, 0)  # type: ignore[attr-defined]

    async def test_size_limit_stops_and_blocks_auto_restart(self) -> None:
        daemon = self.make_daemon(alive=True)
        self.cfg.session.max_size_gb = 1 / (1024 ** 3)  # one byte
        (self.cfg.paths.sessions_path / "active.mp4").write_bytes(b"over")

        with patch("gsr_clip.daemon.steam_gate.pid_exists", return_value=True):
            await daemon._health_check()
            self.assertTrue(daemon._is_size_limited(4242, "123"))

        self.assertFalse(daemon.session_active)
        self.assertEqual(daemon.gsr.toggles, 1)  # type: ignore[attr-defined]
        if daemon._finalize_timer:
            daemon._finalize_timer.cancel()

    async def test_exit_race_still_clears_session_state(self) -> None:
        daemon = self.make_daemon(alive=True)
        daemon.gsr = FakeGSR(alive=True, fail_toggle=True)  # type: ignore[assignment]

        await daemon._stop_session(reason="game-exit")

        self.assertFalse(daemon.session_active)
        self.assertIsNone(daemon.session)
        self.assertIsNone(daemon._finalizing)

    # A session must always end as <game>_<start>.mp4 beside its sidecar, never
    # as GSR's own Video_*.mp4 with the highlights in a file of another name.
    def gsr_output(self) -> Path:
        path = self.cfg.paths.sessions_path / "Video_2026-12-06_18-33-52.mp4"
        path.write_bytes(b"recording")
        return path

    def assert_settled(self, daemon: Daemon) -> None:
        folder = self.cfg.paths.sessions_path
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Test_Game.highlights.json", "Test_Game.mp4"])
        self.assertEqual((folder / "Test_Game.mp4").read_bytes(), b"recording")
        self.assertFalse(daemon.session_active)
        self.assertIsNone(daemon._finalizing)

    async def test_shutdown_finishes_the_active_session(self) -> None:
        daemon = self.make_daemon(alive=True)
        daemon.play_sound = lambda *_args: None  # type: ignore[method-assign]
        output = self.gsr_output()
        # Like GSR: stopping the recording runs the save hook with the file.
        daemon.gsr.toggle_session = lambda: asyncio.get_running_loop().call_soon(  # type: ignore[method-assign]
            lambda: asyncio.ensure_future(daemon._on_save("regular", str(output)))
        )

        await daemon.shutdown(signal.SIGTERM)

        self.assert_settled(daemon)

    async def test_missing_save_hook_still_renames_the_recording(self) -> None:
        daemon = self.make_daemon(alive=True)
        daemon.play_sound = lambda *_args: None  # type: ignore[method-assign]
        self.gsr_output()

        with patch("gsr_clip.daemon.FINALIZE_FALLBACK_S", 0.05):
            await daemon._stop_session(reason="game-exit")
            await asyncio.sleep(0.3)

        self.assert_settled(daemon)

    async def test_dead_recorder_still_renames_the_recording(self) -> None:
        daemon = self.make_daemon(alive=False)
        self.gsr_output()

        await daemon._stop_session(reason="game-exit")

        self.assert_settled(daemon)

    async def test_size_limit_block_expires_with_game_process(self) -> None:
        daemon = self.make_daemon(alive=True)
        daemon._size_limited_games[4242] = "123"

        with patch("gsr_clip.daemon.steam_gate.pid_exists", return_value=False):
            self.assertFalse(daemon._is_size_limited(4242, "123"))

        self.assertEqual(daemon._size_limited_games, {})
