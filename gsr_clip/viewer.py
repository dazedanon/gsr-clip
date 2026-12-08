"""Local web viewer/trimmer for session recordings + highlight sidecars.

Starts a tiny localhost HTTP server (stdlib only) that serves the session videos
(with HTTP Range support so seeking works), thumbnails and loudness envelopes
for the timeline, and a single-page UI. Clips are exported to ``GSRClip/clips/``
either losslessly (stream copy) or re-encoded to a target size.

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
from .trim import transcode_clip, trim_clip

log = logging.getLogger("gsr-clip.viewer")

APP_ID = "gsr-clip-viewer"
DEFAULT_PORT = 8723
# A session file written to this recently is still being recorded.
RECORDING_GRACE_SECONDS = 20.0
# Exit after this long without any request (the page pings every minute).
IDLE_TIMEOUT_SECONDS = 600.0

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

    # ------------------------------------------------------------- lookup
    def session_file(self, name: str) -> Path | None:
        """Resolve a session recording's filename to its path in the sessions dir.

        Only recordings (``*.mp4``, as listed by ``sessions``) resolve, so no
        endpoint can serve, cut or delete a sidecar or any other file there.
        """
        path = _inside(self.sessions_dir, name)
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
        suffix = "" if target_mb is None else f"_{int(target_mb)}mb"
        out = self.clips_dir / f"{src.stem}_{safe_label}{suffix}.mp4"
        n = 1
        while out.exists():
            out = self.clips_dir / f"{src.stem}_{safe_label}{suffix}-{n}.mp4"
            n += 1
        cut_start, cut_end = _frame_cuts(start, end, probe.fps if probe else None)
        if target_mb is None:
            ok, msg = trim_clip(src, cut_start, cut_end, out)
        else:
            ok, msg = transcode_clip(src, cut_start, cut_end, out, target_mb)
        if not ok:
            return False, msg
        log.info("exported clip %s (target_mb=%s)", out, target_mb)
        # Keep total usage under the cap; the just-made clip is protected by
        # the keep-recent window in storage.enforce_limit.
        try:
            storage.enforce_limit(self.cfg)
        except Exception:  # noqa: BLE001
            log.exception("storage enforcement after export failed")
        return True, {"name": out.name, "output": str(out), "size": out.stat().st_size}

    def reveal(self, kind: str, name: str) -> tuple[bool, str]:
        folder = {"clip": self.clips_dir, "session": self.sessions_dir}.get(kind)
        path = _inside(folder, name) if folder else None
        if path is None:
            return False, "file not found"
        if _show_in_file_manager(path):
            return True, str(path)
        return False, "could not open a file manager"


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

    def _serve_video(self, name: str) -> None:
        path = self.library.session_file(name)
        if path is None:
            self.send_error(404)
            return
        size = path.stat().st_size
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
        with path.open("rb") as fh:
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
        elif route == "/api/thumb":
            self._thumb(query)
        elif route == "/api/loudness":
            self._loudness(query)
        elif route.startswith("/video/"):
            self._serve_video(route[len("/video/"):])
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
        if route == "/api/trim":
            self._export(payload)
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
            self._send_json({"ok": True, **result})
        else:
            self._send_json({"ok": False, "error": result}, 500 if result != "session not found" else 404)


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
    threading.Thread(
        target=lambda: media.prune_cache(list(cfg.paths.sessions_path.glob("*.mp4"))),
        daemon=True,
    ).start()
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
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
