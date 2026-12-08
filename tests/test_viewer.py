from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from gsr_clip import viewer
from gsr_clip.config import Config
from gsr_clip.media import Media

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def make_video(path: Path, seconds: float = 5.0) -> None:
    # Like gpu-screen-recorder's output: H.264 without B-frames, keyframe every
    # 2 s. (B-frames would make stream-copy cuts end a few frames late.)
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=30:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
            "-c:v", "libx264", "-bf", "0", "-g", "60", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
            str(path),
        ],
        check=True,
    )


def make_jittery_video(path: Path) -> None:
    # 60 fps with every frame after the first stamped 2 ms early, like the
    # recorder's timestamps, which wander a few ms off the 1/fps grid.
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=60:duration=3",
            "-vf", r"settb=1/60000,setpts=if(eq(N\,0)\,0\,N*1000-120)", "-fps_mode", "passthrough",
            "-c:v", "libx264", "-bf", "0", "-g", "120", "-pix_fmt", "yuv420p",
            "-video_track_timescale", "60000",
            str(path),
        ],
        check=True,
    )


def frame_md5s(path: Path) -> list[str]:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-f", "framemd5", "-pix_fmt", "yuv420p", "-"],
        capture_output=True, text=True, check=True,
    )
    return [line.split(",")[-1].strip() for line in out.stdout.splitlines() if line and not line.startswith("#")]


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def age(path: Path, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class ViewerApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.master = Path(tempfile.mkdtemp(prefix="gsr-clip-test-src-"))
        make_video(cls.master / "five.mp4", 5.0)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.master, ignore_errors=True)

    def setUp(self) -> None:
        no_daemon = patch.object(viewer, "_send", return_value={"ok": False, "error": "test"})
        no_daemon.start()
        self.addCleanup(no_daemon.stop)
        self.tmp = Path(tempfile.mkdtemp(prefix="gsr-clip-test-"))
        self.sessions = self.tmp / "sessions"
        self.sessions.mkdir()
        cfg = Config()
        cfg.paths.sessions = str(self.sessions)
        cfg.paths.replays = str(self.tmp / "replays")
        cfg.recording.portal_token = str(self.tmp / "state" / "portal.token")
        cfg.storage.max_size_gb = 0
        self.cfg = cfg
        self.cache = self.tmp / "cache"
        self.server = viewer.make_server(cfg, 0, media=Media(self.cache))
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------- helpers
    def add_session(self, name: str, old: bool = True, sidecar: dict | None = None) -> Path:
        path = self.sessions / name
        shutil.copy(self.master / "five.mp4", path)
        if sidecar is not None:
            path.with_suffix(".highlights.json").write_text(json.dumps(sidecar))
        if old:
            age(path, 3600)
        return path

    def get(self, route: str) -> tuple[int, bytes, dict]:
        try:
            with urllib.request.urlopen(self.base + route, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read(), dict(err.headers)

    def post(self, route: str, payload: dict, headers: dict | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base + route, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **(headers or {})}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.load(err)

    def sessions_by_name(self) -> dict[str, dict]:
        status, body, _ = self.get("/api/sessions")
        self.assertEqual(status, 200)
        return {s["name"]: s for s in json.loads(body)}

    # ------------------------------------------------------------ tests
    def test_session_list_reports_length_start_and_state(self) -> None:
        self.add_session(
            "Game_2026-12-01_10-00-00.mp4",
            sidecar={"game": "Game", "started_at": "2026-12-01T10:00:00",
                     "highlights": [{"time": 2.0, "label": "Highlight 1"}]},
        )
        self.add_session("Other_2026-11-02_09-30-15.mp4")  # no sidecar: name gives game + start
        broken = self.sessions / "broken.mp4"
        broken.write_bytes(b"not a video" * 100)
        age(broken, 3600)
        self.add_session("Video_2026-12-07_17-33-36.mp4", old=False)

        self.add_session("Video_2026-12-06_18-33-52.mp4")  # a session the daemon never finished
        self.add_session("Shortcut-Launcher_2026-12-02_08-00-00.mp4", sidecar={"game": "Shortcut-Launcher", "appid": "3055475161"})

        live = {"ok": True, "status": {"session_active": True, "game": "Live-Game", "appid": "faugus285a2607"}}
        names = {"3055475161": "Longshot", "faugus285a2607": "GTA VI (larp)"}
        viewer._launcher_name.cache_clear()
        self.addCleanup(viewer._launcher_name.cache_clear)
        with patch.object(viewer.focus, "name_for_appid", side_effect=names.get), \
                patch.object(viewer, "_send", return_value=live) as send:
            s = self.sessions_by_name()
        self.assertEqual(send.call_args.kwargs["sock_path"], self.cfg.socket_path)
        game = s["Game_2026-12-01_10-00-00.mp4"]
        self.assertEqual(game["state"], "ready")
        self.assertAlmostEqual(game["duration"], 5.0, delta=0.2)
        self.assertEqual(game["start"], datetime(2026, 12, 1, 10, 0, 0).timestamp())
        self.assertEqual(len(game["highlights"]), 1)
        self.assertEqual(game["fps"], 30.0)
        other = s["Other_2026-11-02_09-30-15.mp4"]
        self.assertEqual(other["game"], "Other")
        self.assertEqual(game["game"], "Game")
        self.assertEqual(other["start"], datetime(2026, 11, 2, 9, 30, 15).timestamp())
        self.assertEqual(s["broken.mp4"]["state"], "broken")
        self.assertIsNone(s["broken.mp4"]["duration"])
        rec = s["Video_2026-12-07_17-33-36.mp4"]
        self.assertEqual((rec["state"], rec["game"]), ("recording", "GTA VI (larp)"))
        self.assertEqual(s["Shortcut-Launcher_2026-12-02_08-00-00.mp4"]["game"], "Longshot")
        self.assertEqual(s["Video_2026-12-06_18-33-52.mp4"]["game"], "Unknown game")
        self.assertIsNone(rec["duration"])
        self.assertEqual(rec["start"], datetime(2026, 12, 7, 17, 33, 36).timestamp())

    def get_range(self, route: str, rng: str) -> tuple[int, bytes, dict]:
        req = urllib.request.Request(self.base + route, headers={"Range": rng})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read(), dict(err.headers)

    def test_video_serves_byte_ranges(self) -> None:
        data = self.add_session("A.mp4").read_bytes()
        size = len(data)
        status, body, headers = self.get_range("/video/A.mp4", "bytes=0-99")
        self.assertEqual((status, body, headers["Content-Range"]), (206, data[:100], f"bytes 0-99/{size}"))
        status, body, headers = self.get_range("/video/A.mp4", "bytes=100-")
        self.assertEqual((status, body), (206, data[100:]))
        status, body, headers = self.get_range("/video/A.mp4", "bytes=-500")
        self.assertEqual((status, body, headers["Content-Range"]), (206, data[-500:], f"bytes {size - 500}-{size - 1}/{size}"))
        self.assertEqual(self.get_range("/video/A.mp4", f"bytes={size}-")[0], 416)

    def test_thumbnail_is_a_jpeg_and_names_cannot_escape(self) -> None:
        self.add_session("A.mp4")
        status, body, headers = self.get("/api/thumb?file=A.mp4&t=2.5&w=160")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertTrue(body.startswith(b"\xff\xd8"))
        self.assertEqual(self.get("/api/thumb?file=../../etc/passwd&t=1")[0], 404)
        self.assertEqual(self.get("/api/thumb?file=missing.mp4&t=1")[0], 404)
        self.assertEqual(self.get("/video/..%2F..%2Fetc%2Fpasswd")[0], 404)

    def test_loudness_is_computed_in_background_then_cached(self) -> None:
        self.add_session("A.mp4")
        status, _, _ = self.get("/api/loudness?file=A.mp4")
        self.assertEqual(status, 202)
        deadline = time.time() + 20
        while time.time() < deadline:
            status, body, headers = self.get("/api/loudness?file=A.mp4")
            if status == 200:
                break
            time.sleep(0.2)
        self.assertEqual(status, 200)
        self.assertEqual(float(headers["X-Bin-Seconds"]), 0.05)
        self.assertAlmostEqual(len(body), 100, delta=2)  # 5 s / 50 ms
        # lavfi's sine is a steady -18 dBFS tone: (48 - 18) / 48 * 255 = 159.
        self.assertTrue(all(150 <= b <= 165 for b in body[2:-2]), list(body))
        self.assertEqual(len(list((self.cache / "loudness").glob("A.mp4.*.u8"))), 1)

    def test_delete_removes_video_sidecar_and_cache(self) -> None:
        path = self.add_session("A.mp4", sidecar={"game": "A", "highlights": []})
        cache_file = self.cache / "loudness" / "A.mp4.1.2.u8"
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"x")
        status, body = self.post("/api/delete", {"file": "A.mp4"})
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertFalse(path.exists())
        self.assertFalse(path.with_suffix(".highlights.json").exists())
        self.assertFalse(cache_file.exists())

    def test_delete_refuses_recording_and_outside_files(self) -> None:
        live = self.add_session("Video_live.mp4", old=False)
        status, body = self.post("/api/delete", {"file": "Video_live.mp4"})
        self.assertEqual(status, 400)
        self.assertIn("recorded", body["error"])
        self.assertTrue(live.exists())
        outside = self.tmp / "keep.mp4"
        outside.write_bytes(b"x")
        self.assertEqual(self.post("/api/delete", {"file": "../keep.mp4"})[0], 400)
        self.assertTrue(outside.exists())

    def test_lossless_export_matches_selection(self) -> None:
        self.add_session("A.mp4")
        status, body = self.post("/api/trim", {"file": "A.mp4", "start": 1.5, "end": 3.5})
        self.assertEqual(status, 200, body)
        out = Path(body["output"])
        self.assertEqual(out.parent, self.cfg.clips_path)
        self.assertAlmostEqual(probe_duration(out), 2.0, delta=0.05)
        self.assertEqual(body["size"], out.stat().st_size)

    def test_lossless_export_holds_the_frames_the_trimmer_shows(self) -> None:
        # The page shows the frame whose 1/fps slot holds the time, so a clip
        # from In must start with that frame even when it is stamped a little
        # before the slot edge, whether In is on the edge or inside the slot.
        src = self.sessions / "J.mp4"
        make_jittery_video(src)
        age(src, 3600)
        frames = frame_md5s(src)
        self.assertEqual(len(set(frames)), len(frames))
        for start, end in [(1.0, 2.0), (1.01, 2.0), (1.0, 1.99)]:
            status, body = self.post("/api/trim", {"file": "J.mp4", "start": start, "end": end})
            self.assertEqual(status, 200, body)
            self.assertEqual(frame_md5s(Path(body["output"])), frames[60:120], (start, end))

    def test_export_clamps_to_the_recording_and_rejects_empty(self) -> None:
        self.add_session("A.mp4")
        status, body = self.post("/api/trim", {"file": "A.mp4", "start": 4.0, "end": 999})
        self.assertEqual(status, 200, body)
        self.assertAlmostEqual(probe_duration(Path(body["output"])), 1.0, delta=0.1)
        status, body = self.post("/api/trim", {"file": "A.mp4", "start": 3.0, "end": 3.0})
        self.assertEqual(status, 500)
        self.assertIn("empty", body["error"])
        # The page lets a selection shrink to one frame; that frame exports.
        status, body = self.post("/api/trim", {"file": "A.mp4", "start": 3.0, "end": 3.0 + 1 / 30})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(frame_md5s(Path(body["output"]))), 1)

    def test_size_capped_export_fits_the_cap(self) -> None:
        self.add_session("A.mp4")
        status, body = self.post("/api/trim", {"file": "A.mp4", "start": 0, "end": 5, "target_mb": 0.5})
        self.assertEqual(status, 200, body)
        self.assertLessEqual(body["size"], 0.5 * 1024 * 1024)

    def test_delete_only_takes_recordings(self) -> None:
        self.add_session("A.mp4", sidecar={"highlights": []})
        sidecar = self.sessions / "A.highlights.json"
        junk = self.sessions / "notes.txt"
        junk.write_text("keep me")
        age(sidecar, 3600)
        age(junk, 3600)
        for name in ("A.highlights.json", "notes.txt"):
            status, _ = self.post("/api/delete", {"file": name})
            self.assertEqual(status, 400, name)
        self.assertTrue(sidecar.exists())
        self.assertTrue(junk.exists())
        self.assertEqual(self.get("/video/notes.txt")[0], 404)

    def test_other_sites_cannot_post(self) -> None:
        # A page on another site (or a DNS-rebound name for 127.0.0.1) must not
        # be able to delete, export or open files through the viewer.
        path = self.add_session("A.mp4")
        port = self.server.server_address[1]
        for headers in (
            {"Origin": "http://localhost:8813"},
            {"Origin": "null"},
            {"Host": f"rebound.example:{port}", "Origin": f"http://rebound.example:{port}"},
        ):
            status, _ = self.post("/api/delete", {"file": "A.mp4"}, headers)
            self.assertEqual(status, 403, headers)
            self.assertTrue(path.exists())
        status, _ = self.post("/api/delete", {"file": "A.mp4"}, {"Origin": f"http://localhost:{port}"})
        self.assertEqual(status, 200)
        self.assertFalse(path.exists())

    def test_reveal_only_opens_files_in_its_folders(self) -> None:
        self.add_session("A.mp4")
        _, body = self.post("/api/trim", {"file": "A.mp4", "start": 0, "end": 2})
        with patch.object(viewer, "_show_in_file_manager", return_value=True) as show:
            self.assertEqual(self.post("/api/reveal", {"kind": "clip", "name": body["name"]})[0], 200)
            show.assert_called_once_with(Path(body["output"]).resolve())
            self.assertEqual(self.post("/api/reveal", {"kind": "clip", "name": "../sessions/A.mp4"})[0], 400)
            self.assertEqual(self.post("/api/reveal", {"kind": "other", "name": "A.mp4"})[0], 400)
            self.assertEqual(show.call_count, 1)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class ViewerLaunchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gsr-clip-test-"))
        cfg = Config()
        cfg.paths.sessions = str(self.tmp / "sessions")
        cfg.paths.replays = str(self.tmp / "replays")
        cfg.recording.portal_token = str(self.tmp / "state" / "portal.token")
        self.cfg = cfg

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_second_launch_reuses_the_running_viewer(self) -> None:
        server = viewer.make_server(self.cfg, 0, media=Media(self.tmp / "cache"))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(viewer.webbrowser, "open") as browser:
                self.assertEqual(viewer.serve(self.cfg, port=port, open_browser=True), 0)
                browser.assert_called_once_with(f"http://127.0.0.1:{port}/")
        finally:
            server.shutdown()
            server.server_close()

    def test_port_held_by_another_program_is_an_error(self) -> None:
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            self.assertEqual(viewer.serve(self.cfg, port=port, open_browser=False), 1)

    def test_viewer_exits_when_no_page_is_open(self) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        result: list[int] = []
        t = threading.Thread(
            target=lambda: result.append(viewer.serve(self.cfg, port=port, open_browser=False, idle_timeout=0.4)),
            daemon=True,
        )
        t.start()
        t.join(timeout=10)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [0])


if __name__ == "__main__":
    unittest.main()
