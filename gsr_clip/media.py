"""What the viewer can learn about a recording: its length and its frames.

Everything here shells out to ffprobe/ffmpeg and is cached, so the viewer can
ask freely while the user scrubs:

- :meth:`Media.probe` reads length and frame rate once per (size, mtime).
- :meth:`Media.thumbnail` grabs one JPEG frame; a small in-memory LRU absorbs
  repeat hovers and filmstrip redraws.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import subprocess
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("gsr-clip.media")

_THUMB_CACHE_ITEMS = 800
_THUMB_PARALLEL = 4


@dataclass(frozen=True)
class Probe:
    duration: float  # seconds
    fps: float  # nominal frame rate (GSR records variable rate around this)


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "gsr-clip"


def _identity(path: Path) -> str | None:
    """A key that changes whenever the file's contents could have changed."""
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{path.name}.{st.st_size}.{st.st_mtime_ns}"


class Media:
    def __init__(self, cache_dir: Path | None = None) -> None:
        self._cache_dir = cache_dir or default_cache_dir()
        self._lock = threading.Lock()
        self._probes: dict[str, Probe | None] = {}
        self._thumbs: OrderedDict[tuple, bytes] = OrderedDict()
        self._thumb_slots = threading.BoundedSemaphore(_THUMB_PARALLEL)

    # --------------------------------------------------------------- probe
    def probe(self, path: Path) -> Probe | None:
        """Length and frame rate, or None if the file can't be read as video."""
        key = _identity(path)
        if key is None:
            return None
        with self._lock:
            if key in self._probes:
                return self._probes[key]
        value = _probe(path)
        with self._lock:
            self._probes[key] = value
        return value

    # ----------------------------------------------------------- thumbnail
    def thumbnail(self, path: Path, t: float, width: int) -> bytes | None:
        """A JPEG of the frame at ``t`` seconds, ``width`` px wide."""
        key = _identity(path)
        if key is None:
            return None
        width = max(32, min(640, int(width)))
        t = max(0.0, round(float(t), 2))
        ck = (key, t, width)
        with self._lock:
            hit = self._thumbs.get(ck)
            if hit is not None:
                self._thumbs.move_to_end(ck)
                return hit
        with self._thumb_slots:
            data = _grab_frame(path, t, width)
        if data:
            with self._lock:
                self._thumbs[ck] = data
                while len(self._thumbs) > _THUMB_CACHE_ITEMS:
                    self._thumbs.popitem(last=False)
        return data

    # ----------------------------------------------------------- lifecycle
    def forget(self, path: Path) -> None:
        """Drop everything cached for ``path`` (call after deleting it)."""
        prefix = f"{path.name}."
        with self._lock:
            for k in [k for k in self._probes if k.startswith(prefix)]:
                del self._probes[k]
            for k in [k for k in self._thumbs if k[0].startswith(prefix)]:
                del self._thumbs[k]

    def prune_cache(self) -> None:
        """Delete what older versions cached on disk and nothing reads now.

        Versions that drew an audio waveform kept one loudness envelope per
        recording in the cache folder.
        """
        shutil.rmtree(self._cache_dir / "loudness", ignore_errors=True)


def _probe(path: Path) -> Probe | None:
    if shutil.which("ffprobe") is None:
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=r_frame_rate:format=duration",
                "-of", "default=noprint_wrappers=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    fields = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    try:
        duration = float(fields.get("duration", ""))
    except ValueError:
        return None
    if not (duration > 0 and math.isfinite(duration)):
        return None
    try:
        num, _, den = fields.get("r_frame_rate", "").partition("/")
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return Probe(duration, fps if 1 <= fps <= 1000 else 60.0)


def _grab_frame(path: Path, t: float, width: int) -> bytes | None:
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin",
        "-ss", f"{t:.3f}", "-i", str(path),
        "-frames:v", "1", "-an",
        "-vf", f"scale={width}:-2",
        "-q:v", "5", "-f", "mjpeg", "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None

