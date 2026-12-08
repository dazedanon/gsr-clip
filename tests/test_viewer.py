from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from gsr_clip import trim, viewer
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


# Stands in for ffmpeg: reports some progress, creates its output file, then
# works until killed, or fails at once when FAKE_FFMPEG_FAIL is set.
FAKE_FFMPEG = """#!/bin/sh
for last; do :; done
if [ -n "$FAKE_FFMPEG_FAIL" ]; then echo "boom: $FAKE_FFMPEG_FAIL" >&2; exit 1; fi
echo $$ >> "$FAKE_FFMPEG_PIDS"
: > "$last"
echo "out_time_us=1000000"
echo "progress=continue"
exec sleep 30
"""


def fake_ffmpeg(folder: Path) -> dict[str, str]:
    """Environment that runs FAKE_FFMPEG as ffmpeg (ffprobe stays real)."""
    bin_dir = folder / "fakebin"
    bin_dir.mkdir()
    script = bin_dir / "ffmpeg"
    script.write_text(FAKE_FFMPEG)
    script.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_FFMPEG_PIDS": str(folder / "ffmpeg.pids")}


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of a still-running parent lingers as a zombie.
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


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
        self.server.library.close()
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

    def start_export(self, payload: dict) -> dict:
        status, body = self.post("/api/export", payload)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["state"], "running")
        return body

    def wait_export(self, job_id: str, until=lambda s: s["state"] != "running", timeout: float = 60) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            status, body, _ = self.get(f"/api/export?id={job_id}")
            self.assertEqual(status, 200, body)
            state = json.loads(body)
            if until(state):
                return state
            self.assertLess(time.monotonic(), deadline, state)
            time.sleep(0.05)

    def export(self, payload: dict) -> Path:
        """Export through the API, wait for it and return the finished clip."""
        state = self.wait_export(self.start_export(payload)["id"])
        self.assertEqual(state["state"], "done", state)
        self.assertEqual(state["progress"], 1.0)
        out = self.cfg.clips_path / state["name"]
        self.assertEqual(state["size"], out.stat().st_size)
        return out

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
        out = self.export({"file": "A.mp4", "start": 1.5, "end": 3.5})
        self.assertEqual(out.parent, self.cfg.clips_path)
        self.assertAlmostEqual(probe_duration(out), 2.0, delta=0.05)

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
            out = self.export({"file": "J.mp4", "start": start, "end": end})
            self.assertEqual(frame_md5s(out), frames[60:120], (start, end))

    def test_export_clamps_to_the_recording_and_rejects_empty(self) -> None:
        self.add_session("A.mp4")
        out = self.export({"file": "A.mp4", "start": 4.0, "end": 999})
        self.assertAlmostEqual(probe_duration(out), 1.0, delta=0.1)
        status, body = self.post("/api/export", {"file": "A.mp4", "start": 3.0, "end": 3.0})
        self.assertEqual(status, 400)
        self.assertIn("empty", body["error"])
        self.assertEqual(self.post("/api/export", {"file": "nope.mp4", "start": 0, "end": 1})[0], 404)
        # The page lets a selection shrink to one frame; that frame exports.
        out = self.export({"file": "A.mp4", "start": 3.0, "end": 3.0 + 1 / 30})
        self.assertEqual(len(frame_md5s(out)), 1)

    def test_size_capped_export_fits_the_cap(self) -> None:
        self.add_session("A.mp4")
        out = self.export({"file": "A.mp4", "start": 0, "end": 5, "target_mb": 0.5})
        self.assertLessEqual(out.stat().st_size, 0.5 * 1024 * 1024)
        self.assertTrue(out.name.endswith("_0-5mb.mp4"), out.name)

    def test_export_reports_progress_and_cancel_leaves_nothing(self) -> None:
        self.add_session("A.mp4")
        with patch.dict(os.environ, fake_ffmpeg(self.tmp)):
            job = self.start_export({"file": "A.mp4", "start": 0, "end": 2, "target_mb": 8})
            # Two at once with the same selection never share a name.
            other = self.start_export({"file": "A.mp4", "start": 0, "end": 2, "target_mb": 8})
            self.assertNotEqual(job["name"], other["name"])
            state = self.wait_export(job["id"], until=lambda s: s["progress"] > 0)
            self.assertEqual(state["state"], "running")
            self.assertAlmostEqual(state["progress"], 0.5, delta=0.02)
            for j in (job, other):
                self.assertEqual(self.post("/api/cancel", {"id": j["id"]})[0], 200)
                self.assertEqual(self.wait_export(j["id"])["state"], "cancelled")
        pids = [int(p) for p in (self.tmp / "ffmpeg.pids").read_text().split()]
        self.assertEqual(len(pids), 2)
        self.assertFalse(any(pid_alive(p) for p in pids))
        self.assertEqual(list(self.cfg.clips_path.iterdir()), [])
        self.assertEqual(self.post("/api/cancel", {"id": "nope"})[0], 404)
        self.assertEqual(self.get("/api/export?id=nope")[0], 404)

    def test_failed_export_reports_ffmpeg_error_and_leaves_nothing(self) -> None:
        self.add_session("A.mp4")
        with patch.dict(os.environ, {**fake_ffmpeg(self.tmp), "FAKE_FFMPEG_FAIL": "disk full"}):
            state = self.wait_export(self.start_export({"file": "A.mp4", "start": 0, "end": 2})["id"])
        self.assertEqual(state["state"], "failed")
        self.assertIn("boom: disk full", state["error"])
        self.assertEqual(list(self.cfg.clips_path.iterdir()), [])

    def test_stale_part_files_are_removed(self) -> None:
        clips = self.cfg.clips_path
        clips.mkdir(parents=True, exist_ok=True)
        stale, fresh, clip = clips / ".A_x.mp4.part", clips / ".A_y.mp4.part", clips / "A_z.mp4"
        for p in (stale, fresh, clip):
            p.write_bytes(b"x")
        age(stale, 3600)
        age(clip, 3600)
        trim.remove_stale_parts(clips)
        self.assertEqual(sorted(p.name for p in clips.iterdir()), sorted([fresh.name, clip.name]))

    def test_clips_are_listed_served_and_thumbnailed(self) -> None:
        self.add_session("A.mp4")
        self.add_session("AB.mp4")
        first = self.export({"file": "A.mp4", "start": 0, "end": 1, "label": "h1"})
        age(first, 60)
        second = self.export({"file": "A.mp4", "start": 1, "end": 3})
        self.export({"file": "AB.mp4", "start": 0, "end": 1})
        (self.cfg.clips_path / f".{second.name}-2.part").write_bytes(b"x")
        status, body, _ = self.get("/api/clips?file=A.mp4")
        self.assertEqual(status, 200)
        clips = json.loads(body)
        self.assertEqual([c["name"] for c in clips], [second.name, first.name])
        self.assertEqual(clips[1]["label"], "h1")
        self.assertEqual(clips[0]["label"], "0m01s-0m03s")
        self.assertAlmostEqual(clips[0]["duration"], 2.0, delta=0.1)
        self.assertEqual(clips[0]["size"], second.stat().st_size)
        self.assertEqual(clips[0]["path"], str(second))
        self.assertEqual(self.get("/api/clips?file=nope.mp4")[0], 404)

        status, data, headers = self.get(f"/clip/{second.name}")
        self.assertEqual((status, headers["Content-Type"]), (200, "video/mp4"))
        self.assertEqual(data, second.read_bytes())
        status, data, _ = self.get_range(f"/clip/{second.name}", "bytes=0-9")
        self.assertEqual((status, data), (206, second.read_bytes()[:10]))
        for bad in ("../sessions/A.mp4", f".{second.name}-2.part"):
            self.assertEqual(self.get(f"/clip/{bad}")[0], 404, bad)

        status, data, headers = self.get(f"/api/thumb?clip={second.name}&t=0.5&w=96")
        self.assertEqual((status, headers["Content-Type"]), (200, "image/jpeg"))
        self.assertTrue(data.startswith(b"\xff\xd8"))

    def test_clips_list_only_what_it_serves(self) -> None:
        # A link in the clips folder to a file elsewhere is not served, so it
        # must not be listed either (it would show a dead thumbnail and drag).
        self.add_session("A.mp4")
        clip = self.export({"file": "A.mp4", "start": 0, "end": 1})
        elsewhere = self.tmp / "elsewhere.mp4"
        shutil.copy(clip, elsewhere)
        (self.cfg.clips_path / "A_linked.mp4").symlink_to(elsewhere)
        self.assertEqual(self.get("/clip/A_linked.mp4")[0], 404)
        _, body, _ = self.get("/api/clips?file=A.mp4")
        self.assertEqual([c["name"] for c in json.loads(body)], [clip.name])

    def test_storage_reports_usage_and_cap(self) -> None:
        a = self.add_session("A.mp4")
        clip = self.export({"file": "A.mp4", "start": 0, "end": 1})
        self.cfg.storage.max_size_gb = 2
        status, body, _ = self.get("/api/storage")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"used": a.stat().st_size + clip.stat().st_size, "cap": 2 * 1024 ** 3})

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
        clip = self.export({"file": "A.mp4", "start": 0, "end": 2})
        with patch.object(viewer, "_show_in_file_manager", return_value=True) as show:
            self.assertEqual(self.post("/api/reveal", {"kind": "clip", "name": clip.name})[0], 200)
            show.assert_called_once_with(clip.resolve())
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

    def test_sigterm_stops_running_exports(self) -> None:
        # The tray app stops the viewer with SIGTERM; an export's ffmpeg must
        # not outlive it or leave its partial file behind.
        sessions = self.tmp / "sessions"
        sessions.mkdir()
        make_video(sessions / "A.mp4", 2.0)
        age(sessions / "A.mp4", 3600)
        config = self.tmp / "config.toml"
        config.write_text(
            f'[paths]\nsessions = "{sessions}"\nreplays = "{self.tmp / "replays"}"\n'
            f'[recording]\nportal_token = "{self.tmp / "state" / "portal.token"}"\n'
        )
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {**os.environ, **fake_ffmpeg(self.tmp), "XDG_CACHE_HOME": str(self.tmp / "cache")}
        code = (
            "import sys; from pathlib import Path; from gsr_clip import viewer; "
            "from gsr_clip.config import load_config; "
            f"sys.exit(viewer.serve(load_config(Path({str(config)!r})), port={port}, open_browser=False))"
        )
        proc = subprocess.Popen([sys.executable, "-c", code], env=env, cwd=Path(__file__).parent.parent,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.kill)
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 15
        while not viewer._running_viewer(base + "/"):
            self.assertLess(time.monotonic(), deadline, "viewer never came up")
            time.sleep(0.1)
        req = urllib.request.Request(
            base + "/api/export", data=json.dumps({"file": "A.mp4", "start": 0, "end": 1}).encode(), method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            job = json.load(resp)
        pids = self.tmp / "ffmpeg.pids"
        while not pids.exists() or not pids.read_text().strip():
            self.assertLess(time.monotonic(), deadline, "ffmpeg never started")
            time.sleep(0.05)
        ffmpeg_pid = int(pids.read_text().split()[0])
        self.addCleanup(lambda: pid_alive(ffmpeg_pid) and os.kill(ffmpeg_pid, signal.SIGKILL))
        self.assertTrue(pid_alive(ffmpeg_pid))
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=15), 0)
        self.assertFalse(pid_alive(ffmpeg_pid))
        clips = self.tmp / "clips"
        self.assertEqual(list(clips.iterdir()), [], job)


if __name__ == "__main__":
    unittest.main()
