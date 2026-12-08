"""What the viewer can learn about a recording: length, frames and loudness.

Everything here shells out to ffprobe/ffmpeg and is cached, so the viewer can
ask freely while the user scrubs:

- :meth:`Media.probe` reads length and frame rate once per (size, mtime).
- :meth:`Media.thumbnail` grabs one JPEG frame; a small in-memory LRU absorbs
  repeat hovers and filmstrip redraws.
- :meth:`Media.loudness` returns a per-bin peak envelope of the audio, computed
  once in the background and kept on disk (a 3-hour session takes ~10 s to
  scan, after which the envelope is a few hundred KB read instantly).
"""

from __future__ import annotations

import array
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

# Loudness envelope resolution: one byte per bin, the peak level in that bin
# mapped from LOUDNESS_FLOOR_DB..0 dBFS onto 0..255.
LOUDNESS_BIN_SECONDS = 0.05
LOUDNESS_FLOOR_DB = -48.0
_LOUDNESS_RATE = 2000  # Hz; enough for an envelope, cheap to decode
_SAMPLES_PER_BIN = int(_LOUDNESS_RATE * LOUDNESS_BIN_SECONDS)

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


def _level_byte(peak: int) -> int:
    if peak <= 0:
        return 0
    db = 20.0 * math.log10(peak / 32768.0)
    return max(0, min(255, round((db - LOUDNESS_FLOOR_DB) / -LOUDNESS_FLOOR_DB * 255)))


class Media:
    def __init__(self, cache_dir: Path | None = None) -> None:
        self._cache_dir = cache_dir or default_cache_dir()
        self._lock = threading.Lock()
        self._probes: dict[str, Probe | None] = {}
        self._thumbs: OrderedDict[tuple, bytes] = OrderedDict()
        self._thumb_slots = threading.BoundedSemaphore(_THUMB_PARALLEL)
        # Loudness scans read the whole file; run one at a time so opening
        # several sessions never stacks up full-disk reads while gaming.
        self._scan_slot = threading.Lock()
        self._scanning: set[str] = set()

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

    # ------------------------------------------------------------ loudness
    def loudness(self, path: Path) -> bytes | None:
        """The loudness envelope, or None while it is still being computed.

        The first call for a file starts a background scan; later calls return
        None until it lands, then the cached bytes. A file without audio gets
        an empty envelope rather than None, so callers stop waiting.
        """
        key = _identity(path)
        if key is None:
            return b""
        cached = self._loudness_file(key)
        try:
            return cached.read_bytes()
        except FileNotFoundError:
            pass
        except OSError:
            log.exception("reading loudness cache %s", cached)
        with self._lock:
            if key in self._scanning:
                return None
            self._scanning.add(key)
        threading.Thread(
            target=self._scan_loudness, args=(path, key), daemon=True, name="loudness"
        ).start()
        return None

    def _scan_loudness(self, path: Path, key: str) -> None:
        try:
            with self._scan_slot:
                data = _scan_envelope(path)
                target = self._loudness_file(key)
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(target)
        except Exception:  # noqa: BLE001
            log.exception("loudness scan failed for %s", path)
            # Cache an empty envelope so the UI stops polling for this file.
            try:
                target = self._loudness_file(key)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"")
            except OSError:
                pass
        finally:
            with self._lock:
                self._scanning.discard(key)

    def _loudness_file(self, key: str) -> Path:
        return self._cache_dir / "loudness" / f"{key}.u8"

    # ----------------------------------------------------------- lifecycle
    def forget(self, path: Path) -> None:
        """Drop everything cached for ``path`` (call after deleting it)."""
        prefix = f"{path.name}."
        with self._lock:
            for k in [k for k in self._probes if k.startswith(prefix)]:
                del self._probes[k]
            for k in [k for k in self._thumbs if k[0].startswith(prefix)]:
                del self._thumbs[k]
        folder = self._cache_dir / "loudness"
        if folder.is_dir():
            for f in folder.glob(f"{_glob_escape(path.name)}.*.u8"):
                f.unlink(missing_ok=True)

    def prune_cache(self, live: list[Path]) -> None:
        """Delete cached envelopes except those of the current ``live`` files."""
        folder = self._cache_dir / "loudness"
        if not folder.is_dir():
            return
        keep = {f"{k}.u8" for k in (_identity(p) for p in live) if k}
        for f in folder.iterdir():
            if f.name not in keep:
                f.unlink(missing_ok=True)


def _glob_escape(name: str) -> str:
    return "".join(f"[{c}]" if c in "*?[" else c for c in name)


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


def _scan_envelope(path: Path) -> bytes:
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", str(path),
        "-map", "0:a:0?", "-vn", "-ac", "1", "-ar", str(_LOUDNESS_RATE),
        "-f", "s16le", "pipe:1",
    ]
    out = bytearray()
    chunk_bins = 4096
    chunk_bytes = chunk_bins * _SAMPLES_PER_BIN * 2
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout is not None
        pending = b""
        while True:
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            data = pending + data
            usable = len(data) - len(data) % 2
            pending = data[usable:]
            samples = array.array("h")
            samples.frombytes(data[:usable])
            for i in range(0, len(samples), _SAMPLES_PER_BIN):
                part = samples[i:i + _SAMPLES_PER_BIN]
                out.append(_level_byte(max(max(part), -min(part))))
        proc.wait()
    return bytes(out)
