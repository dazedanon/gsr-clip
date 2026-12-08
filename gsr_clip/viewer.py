"""Local web viewer/trimmer for session recordings + highlight sidecars.

Starts a tiny localhost HTTP server (stdlib only) that serves the session videos
(with HTTP Range support so seeking works), thumbnails and loudness envelopes
for the timeline, and a single-page UI. Clips are exported to ``GSRClip/clips/``
in the background, either losslessly (stream copy) or re-encoded to a target
size, and the page lists, serves and can drag out each session's clips.

If a viewer is already running on the port, launching another one just opens
the browser on it. A viewer with no open page exits on its own after a while,
so launching it from the desktop never leaves a server behind.
"""

from __future__ import annotations

import errno
import functools
import json
import logging
import math
import re
import secrets
import signal
import socketserver
import subprocess
import threading
import time
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import focus, storage
from .cli import _send
from .config import Config, load_config
from .highlights import load_sidecar, sidecar_path_for
from .media import LOUDNESS_BIN_SECONDS, Media
from .trim import export_clip, remove_stale_parts

log = logging.getLogger("gsr-clip.viewer")

APP_ID = "gsr-clip-viewer"
DEFAULT_PORT = 8723
# A session file written to this recently is still being recorded.
RECORDING_GRACE_SECONDS = 20.0
# Exit after this long without any request (the page pings every minute).
IDLE_TIMEOUT_SECONDS = 600.0
# A finished export's result stays available to the page for this long.
EXPORT_KEEP_SECONDS = 600.0

WEB_DIR = Path(__file__).parent / "web"
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
_NAME_TIME_RE = re.compile(r"_(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})$")
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
}


class Library:
    """The recordings the viewer can show, and what it may do to them."""

    def __init__(self, cfg: Config, media: Media) -> None:
        self.cfg = cfg
        self.media = media
        self.sessions_dir = cfg.paths.sessions_path
        self.clips_dir = cfg.clips_path
        self._exports: dict[str, _Export] = {}
        self._exports_lock = threading.Lock()

    # ------------------------------------------------------------- lookup
    def session_file(self, name: str) -> Path | None:
        """Resolve a session recording's filename to its path in the sessions dir.

        Only recordings (``*.mp4``, as listed by ``sessions``) resolve, so no
        endpoint can serve, cut or delete a sidecar or any other file there.
        """
        path = _inside(self.sessions_dir, name)
        return path if path is not None and path.suffix == ".mp4" else None

    def clip_file(self, name: str) -> Path | None:
        """Resolve an exported clip's filename to its path in the clips dir."""
        path = _inside(self.clips_dir, name)
        return path if path is not None and path.suffix == ".mp4" else None

    def is_recording(self, path: Path) -> bool:
        try:
            return time.time() - path.stat().st_mtime < RECORDING_GRACE_SECONDS
        except OSError:
            return False

    def sessions(self) -> list[dict]:
        if not self.sessions_dir.is_dir():
            return []
        files = []
        for mp4 in self.sessions_dir.glob("*.mp4"):
            try:
                files.append((mp4, mp4.stat()))
            except OSError:
                continue
        files.sort(key=lambda f: f[1].st_mtime, reverse=True)
        recording = {p for p, st in files if time.time() - st.st_mtime < RECORDING_GRACE_SECONDS}
        with ThreadPoolExecutor(max_workers=8) as pool:
            probes = dict(zip(
                [p for p, _ in files],
                pool.map(lambda f: None if f[0] in recording else self.media.probe(f[0]), files),
            ))
        live = self._live_session() if recording else {}
        out = []
        for mp4, st in files:
            sidecar = _read_sidecar(mp4)
            if mp4 in recording:
                for key, value in live.items():
                    sidecar.setdefault(key, value)
            probe = probes[mp4]
            duration = probe.duration if probe else None
            state = "recording" if mp4 in recording else ("ready" if probe else "broken")
            out.append({
                "name": mp4.name,
                "game": _display_game(sidecar, mp4.stem),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "start": _start_time(mp4, sidecar, duration, st.st_mtime),
                "duration": duration,
                "fps": probe.fps if probe else None,
                "state": state,
                "version": f"{st.st_size}-{st.st_mtime_ns}",
                "highlights": sidecar.get("highlights", []),
            })
        return out

    def _live_session(self) -> dict:
        """Game and app id of the session the daemon is recording now (the file
        keeps GSR's own name until it ends)."""
        status = _send({"cmd": "status"}, timeout=1.0, sock_path=self.cfg.socket_path).get("status")
        if isinstance(status, dict) and status.get("session_active"):
            return {k: status[k] for k in ("game", "appid") if status.get(k)}
        return {}

    def clips(self, session: str) -> list[dict] | None:
        """The clips exported from ``session``, newest first (None: no such session)."""
        src = self.session_file(session)
        if src is None:
            return None
        prefix = src.stem + "_"
        files = []
        if self.clips_dir.is_dir():
            for p in self.clips_dir.iterdir():
                # Only what /clip/ serves, or the row's thumbnail and drag are dead.
                if not p.name.startswith(prefix) or self.clip_file(p.name) is None:
                    continue
                try:
                    files.append((p, p.stat()))
                except OSError:
                    continue
        files.sort(key=lambda f: f[1].st_mtime, reverse=True)
        with ThreadPoolExecutor(max_workers=8) as pool:
            probes = list(pool.map(lambda f: self.media.probe(f[0]), files))
        return [
            {
                "name": p.name,
                "path": str(p),
                "label": p.stem[len(prefix):],
                "size": st.st_size,
                "mtime": st.st_mtime,
                "duration": probe.duration if probe else None,
                "version": f"{st.st_size}-{st.st_mtime_ns}",
            }
            for (p, st), probe in zip(files, probes)
        ]

    def usage(self) -> dict:
        """Bytes all recordings and clips take, and the cap (0: none) past which
        the oldest are deleted."""
        return {"used": storage.total_bytes(self.cfg), "cap": self.cfg.storage.max_size_bytes}

    # ------------------------------------------------------------ actions
    def delete(self, name: str) -> tuple[bool, str]:
        path = self.session_file(name)
        if path is None:
            return False, "session not found"
        if self.is_recording(path):
            return False, "this session is still being recorded"
        try:
            path.unlink()
            sidecar_path_for(path).unlink(missing_ok=True)
        except OSError as exc:
            return False, f"could not delete: {exc.strerror or exc}"
        self.media.forget(path)
        log.info("deleted session %s", path)
        return True, path.name

    def export(
        self, name: str, start: float, end: float, target_mb: float | None, label: str | None
    ) -> tuple[bool, dict | str]:
        """Start cutting a clip in the background.

        Returns the export's state (see :meth:`export_state`) or why it can't
        start. The clip gets a name no other clip or running export has.
        """
        src = self.session_file(name)
        if src is None:
            return False, "session not found"
        probe = self.media.probe(src)
        start = max(0.0, start)
        if probe:
            end = min(end, probe.duration)
        if end <= start:  # any longer selection holds at least the frame shown at In
            return False, "the selection is empty"
        label = label or f"{_clock(start)}-{_clock(end)}"
        safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", str(label)).strip("-") or "clip"
        suffix = "" if target_mb is None else f"_{target_mb:g}mb".replace(".", "-")
        cut_start, cut_end = _frame_cuts(start, end, probe.fps if probe else None)
        with self._exports_lock:
            now = time.time()
            for job_id in [j.id for j in self._exports.values() if j.ended and now - j.ended > EXPORT_KEEP_SECONDS]:
                del self._exports[job_id]
            busy = {j.out for j in self._exports.values() if not j.ended}
            out = self.clips_dir / f"{src.stem}_{safe_label}{suffix}.mp4"
            n = 1
            while out.exists() or out in busy:
                out = self.clips_dir / f"{src.stem}_{safe_label}{suffix}-{n}.mp4"
                n += 1
            job = _Export(secrets.token_hex(8), name, out)
            self._exports[job.id] = job
        job.thread = threading.Thread(
            target=self._run_export, args=(job, src, cut_start, cut_end, target_mb),
            daemon=True, name="export",
        )
        job.thread.start()
        return True, self.export_state(job.id)

    def _run_export(self, job: "_Export", src: Path, start: float, end: float, target_mb: float | None) -> None:
        def progress(done: float) -> None:
            job.progress = done

        try:
            ok, msg = export_clip(src, start, end, job.out, target_mb, progress, job.cancel)
        except Exception as exc:  # noqa: BLE001 - the page must still learn it ended
            log.exception("export of %s crashed", job.out.name)
            ok, msg = False, f"export crashed: {exc}"
        size, error = 0, ""
        if ok:
            log.info("exported clip %s (target_mb=%s)", job.out, target_mb)
            try:
                size = job.out.stat().st_size
            except OSError:
                pass
            # Keep total usage under the cap without touching the new clip.
            try:
                storage.enforce_limit(self.cfg, protect={job.out})
            except Exception:  # noqa: BLE001
                log.exception("storage enforcement after export failed")
            state = "done"
        elif msg == "cancelled":
            state = "cancelled"
        else:
            log.warning("export of %s failed: %s", job.out.name, msg)
            state, error = "failed", msg
        with self._exports_lock:
            job.size, job.error, job.state, job.ended = size, error, state, time.time()

    def export_state(self, job_id: str) -> dict | None:
        """What became of an export: ``state`` is running, done, failed or
        cancelled; ``progress`` runs 0..1 while it is running."""
        with self._exports_lock:
            job = self._exports.get(job_id)
            if job is None:
                return None
            return {
                "id": job.id,
                "session": job.session,
                "name": job.out.name,
                "state": job.state,
                "progress": 1.0 if job.state == "done" else round(job.progress, 3),
                "size": job.size,
                "error": job.error,
            }

    def cancel_export(self, job_id: str) -> bool:
        with self._exports_lock:
            job = self._exports.get(job_id)
        if job is None:
            return False
        job.cancel.set()
        return True

    def close(self) -> None:
        """Cancel running exports and wait for ffmpeg to stop."""
        with self._exports_lock:
            running = [j for j in self._exports.values() if not j.ended]
        for job in running:
            job.cancel.set()
        for job in running:
            if job.thread is not None:
                job.thread.join(timeout=10)

    def reveal(self, kind: str, name: str) -> tuple[bool, str]:
        folder = {"clip": self.clips_dir, "session": self.sessions_dir}.get(kind)
        path = _inside(folder, name) if folder else None
        if path is None:
            return False, "file not found"
        if _show_in_file_manager(path):
            return True, str(path)
        return False, "could not open a file manager"


class _Export:
    """A clip being cut in the background, and what became of it."""

    def __init__(self, job_id: str, session: str, out: Path) -> None:
        self.id = job_id
        self.session = session
        self.out = out
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None
        self.progress = 0.0
        self.state = "running"
        self.size = 0
        self.error = ""
        self.ended = 0.0  # time.time() once it is no longer running


def _inside(folder: Path, name: str) -> Path | None:
    """``folder/name`` if it exists and really is inside ``folder``."""
    if not name:
        return None
    base = folder.resolve()
    candidate = (base / Path(name).name).resolve()
    if candidate.parent == base and candidate.is_file():
        return candidate
    return None


def _read_sidecar(video: Path) -> dict:
    sc = sidecar_path_for(video)
    if not sc.exists():
        return {}
    try:
        data = load_sidecar(sc)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _game_from_name(stem: str) -> str:
    return _NAME_TIME_RE.sub("", stem) or stem


def _display_game(sidecar: dict, stem: str) -> str:
    """The name to show and group a session under.

    The launcher's own name for the session's app id wins, since the name
    recorded at the start often comes from a launcher or console window. Else
    the recorded name, with the dashes that stand in for spaces undone.
    """
    name = _launcher_name(str(sidecar.get("appid") or ""))
    if name:
        return name
    game = sidecar.get("game")
    if not (isinstance(game, str) and game):
        if stem.startswith("Video_"):
            return "Unknown game"  # GSR's own name: the daemon never finished it
        game = _game_from_name(stem)
    return game.replace("-", " ")


@functools.lru_cache(maxsize=128)
def _launcher_name(appid: str) -> str | None:
    return focus.name_for_appid(appid) if appid else None


def _start_time(path: Path, sidecar: dict, duration: float | None, mtime: float) -> float:
    """When the session started (epoch seconds), best source first."""
    stamp = sidecar.get("started_at")
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            pass
    m = _NAME_TIME_RE.search(path.stem)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M-%S").timestamp()
        except ValueError:
            pass
    return mtime - (duration or 0.0)


def _frame_cuts(start: float, end: float, fps: float | None) -> tuple[float, float]:
    """ffmpeg cut points for the frames the trimmer shows from ``start`` to ``end``.

    As in the page, a time belongs to the frame whose 1/fps slot contains it, and
    a clip holds every frame whose slot overlaps [start, end), so the frame shown
    at In comes first. ffmpeg keeps the frames stamped in [cut start, cut end);
    putting both cuts half a frame before a slot edge keeps the recorder's
    timestamps, which wander a few ms off the slot grid, from adding or dropping
    a frame.
    """
    if not fps:
        return start, end
    first = math.floor(start * fps + 1e-6)
    stop = math.ceil(end * fps - 1e-6)
    return max(0.0, (first - 0.5) / fps), (stop - 0.5) / fps


def _clock(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def _show_in_file_manager(path: Path) -> bool:
    """Open the file manager with ``path`` selected (folder as a fallback)."""
    try:
        proc = subprocess.run(
            [
                "gdbus", "call", "--session",
                "--dest", "org.freedesktop.FileManager1",
                "--object-path", "/org/freedesktop/FileManager1",
                "--method", "org.freedesktop.FileManager1.ShowItems",
                f"['{path.as_uri()}']", "",
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        subprocess.Popen(
            ["xdg-open", str(path.parent)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


class Handler(BaseHTTPRequestHandler):
    server: "_Server"

    def log_message(self, fmt: str, *args) -> None:  # quieter
        log.debug("%s - %s", self.address_string(), fmt % args)

    @property
    def library(self) -> Library:
        return self.server.library

    # ----- helpers -----
    def _send_json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj).encode()
        self._send_bytes(body, "application/json", status, cache="no-store")

    def _send_bytes(self, body: bytes, ctype: str, status: int = 200, cache: str = "no-cache",
                    headers: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_static(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        self._send_bytes(path.read_bytes(), _CONTENT_TYPES.get(path.suffix, "application/octet-stream"))

    def _read_json(self) -> dict | None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _serve_video(self, path: Path | None) -> None:
        if path is None:
            self.send_error(404)
            return
        try:
            size = path.stat().st_size
        except OSError:
            self.send_error(404)
            return
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if rng:
            m = RANGE_RE.search(rng)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = int(m.group(2))
                else:  # "bytes=-N": the last N bytes
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                status = 206
        if start > end:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            fh = path.open("rb")
        except OSError:
            return
        with fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(262144, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    # ----- routing -----
    def do_GET(self) -> None:
        self.server.touch()
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
        if route in ("/", "/index.html"):
            self._send_static(WEB_DIR / "index.html")
        elif route in ("/app.js", "/style.css"):
            self._send_static(WEB_DIR / route.lstrip("/"))
        elif route == "/icon.svg":
            self._send_static(Path(__file__).parent / "assets" / "icon.svg")
        elif route == "/api/ping":
            self._send_json({"ok": True, "app": APP_ID})
        elif route == "/api/config":
            trim = self.library.cfg.trim
            self._send_json({"highlight_pre": trim.highlight_pre, "highlight_post": trim.highlight_post})
        elif route == "/api/sessions":
            self._send_json(self.library.sessions())
        elif route == "/api/clips":
            clips = self.library.clips(query.get("file", ""))
            if clips is None:
                self._send_json({"ok": False, "error": "session not found"}, 404)
            else:
                self._send_json(clips)
        elif route == "/api/storage":
            self._send_json(self.library.usage())
        elif route == "/api/export":
            state = self.library.export_state(query.get("id", ""))
            if state is None:
                self._send_json({"ok": False, "error": "no such export"}, 404)
            else:
                self._send_json(state)
        elif route == "/api/thumb":
            self._thumb(query)
        elif route == "/api/loudness":
            self._loudness(query)
        elif route.startswith("/video/"):
            self._serve_video(self.library.session_file(route[len("/video/"):]))
        elif route.startswith("/clip/"):
            self._serve_video(self.library.clip_file(route[len("/clip/"):]))
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        self.server.touch()
        route = urlparse(self.path).path
        payload = self._read_json()
        if not self._from_own_page():
            self._send_json({"ok": False, "error": "request from another site"}, 403)
            return
        if payload is None:
            self._send_json({"ok": False, "error": "bad json"}, 400)
            return
        if route == "/api/export":
            self._export(payload)
        elif route == "/api/cancel":
            ok = self.library.cancel_export(str(payload.get("id", "")))
            self._send_json({"ok": True} if ok else {"ok": False, "error": "no such export"}, 200 if ok else 404)
        elif route == "/api/delete":
            ok, msg = self.library.delete(str(payload.get("file", "")))
            self._send_json({"ok": True} if ok else {"ok": False, "error": msg}, 200 if ok else 400)
        elif route == "/api/reveal":
            ok, msg = self.library.reveal(str(payload.get("kind", "")), str(payload.get("name", "")))
            self._send_json({"ok": True} if ok else {"ok": False, "error": msg}, 200 if ok else 400)
        else:
            self.send_error(404)

    def _from_own_page(self) -> bool:
        """False when the request comes from another site.

        Browsers name the page's origin on every cross-site POST, so this stops
        other web pages, including a DNS-rebound name for 127.0.0.1, from
        exporting, deleting or opening files. Tools like curl send no Origin.
        """
        port = self.server.server_address[1]
        ours = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if host is not None and host not in ours:
            return False
        return origin is None or origin in {f"http://{h}" for h in ours}

    # ----- api impl -----
    def _thumb(self, query: dict) -> None:
        if "clip" in query:
            path = self.library.clip_file(query["clip"])
        else:
            path = self.library.session_file(query.get("file", ""))
        try:
            t = float(query.get("t", "0"))
            w = int(query.get("w", "240"))
        except ValueError:
            self.send_error(400)
            return
        data = self.library.media.thumbnail(path, t, w) if path else None
        if not data:
            self.send_error(404)
            return
        self._send_bytes(data, "image/jpeg", cache="max-age=86400")

    def _loudness(self, query: dict) -> None:
        path = self.library.session_file(query.get("file", ""))
        if path is None:
            self.send_error(404)
            return
        data = self.library.media.loudness(path)
        if data is None:
            self._send_json({"pending": True}, 202)
            return
        self._send_bytes(data, "application/octet-stream", cache="max-age=86400",
                         headers={"X-Bin-Seconds": str(LOUDNESS_BIN_SECONDS)})

    def _export(self, payload: dict) -> None:
        try:
            start = float(payload["start"])
            end = float(payload["end"])
        except (KeyError, TypeError, ValueError):
            self._send_json({"ok": False, "error": "invalid start/end"}, 400)
            return
        target_mb = payload.get("target_mb")
        if target_mb is not None:
            try:
                target_mb = float(target_mb)
                if not 0 < target_mb < 1e6:
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json({"ok": False, "error": "invalid target_mb"}, 400)
                return
        ok, result = self.library.export(
            str(payload.get("file", "")), start, end, target_mb, payload.get("label")
        )
        if ok:
            self._send_json({"ok": True, **result}, 202)
        else:
            self._send_json({"ok": False, "error": result}, 404 if result == "session not found" else 400)


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, library: Library) -> None:
        super().__init__(address, Handler)
        self.library = library
        self.last_request = time.monotonic()

    def touch(self) -> None:
        self.last_request = time.monotonic()


def make_server(cfg: Config, port: int = DEFAULT_PORT, media: Media | None = None) -> _Server:
    """Bind the viewer on 127.0.0.1:``port`` (0 = any free port)."""
    cfg.ensure_dirs()
    media = media or Media()
    library = Library(cfg, media)
    server = _Server(("127.0.0.1", port), library)
    def tidy() -> None:
        media.prune_cache(list(cfg.paths.sessions_path.glob("*.mp4")))
        remove_stale_parts(cfg.clips_path)

    threading.Thread(target=tidy, daemon=True).start()
    return server


def _running_viewer(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "api/ping", timeout=2) as resp:
            return json.load(resp).get("app") == APP_ID
    except (OSError, ValueError):
        return False


def _exit_when_idle(server: _Server, idle_timeout: float) -> None:
    while True:
        time.sleep(min(30.0, idle_timeout / 4))
        if time.monotonic() - server.last_request > idle_timeout:
            log.info("no viewer page open for %.0fs; exiting", idle_timeout)
            server.shutdown()
            return


def serve(
    cfg: Config | None = None,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    idle_timeout: float = IDLE_TIMEOUT_SECONDS,
) -> int:
    cfg = cfg or load_config()
    url = f"http://127.0.0.1:{port}/"
    try:
        server = make_server(cfg, port)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        if not _running_viewer(url):
            print(f"error: port {port} is in use by another program (try --port)")
            return 1
        print(f"gsr-clip viewer already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return 0
    print(f"gsr-clip viewer running at {url}")
    print("  sessions:", cfg.paths.sessions_path)
    print("  exports :", cfg.clips_path)
    print("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    if idle_timeout > 0:
        threading.Thread(target=_exit_when_idle, args=(server, idle_timeout), daemon=True).start()
    if threading.current_thread() is threading.main_thread():
        # The tray app stops the viewer with SIGTERM: stop running exports too,
        # or their ffmpeg would outlive the viewer.
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.library.close()
        server.server_close()
    return 0
