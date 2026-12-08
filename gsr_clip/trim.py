"""Cutting clips out of recordings with ffmpeg.

One entry point, :func:`export_clip`, makes either a lossless stream copy or a
re-encode sized to fit a target, reports how far it got and can be cancelled.
ffmpeg writes to a hidden ``.part`` file next to the clip, which takes the
clip's name only once it is complete, so a failed or cancelled export never
leaves a partial clip behind.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

AUDIO_KBPS = 128
# Below this much video bitrate a 1080p re-encode looks worse than a 720p one.
MIN_1080P_KBPS = 2500
# An export's .part file that has not been written to for this long belongs
# to an export that died (viewer killed) and can be removed.
STALE_PART_SECONDS = 600.0
# The container for each clip file type. ffmpeg writes to a .part file, so it
# can't tell the type from the clip's name and is told it instead.
_MUXERS = {
    ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".mkv": "matroska",
    ".webm": "webm", ".flv": "flv", ".ts": "mpegts", ".avi": "avi",
}


def export_clip(
    src: Path,
    start: float,
    end: float,
    out: Path,
    target_mb: float | None = None,
    on_progress: Callable[[float], None] | None = None,
    cancel: threading.Event | None = None,
) -> tuple[bool, str]:
    """Cut ``src`` from ``start`` to ``end`` seconds into ``out``.

    With no ``target_mb`` the streams are copied, so quality is untouched.
    With one, the clip is re-encoded (H.264/AAC) to about that many megabytes;
    frame rate and frame count stay, bitrate and resolution give.

    ``on_progress`` gets the done fraction (0..1) as ffmpeg works; setting
    ``cancel`` stops ffmpeg. Returns ``(True, str(out))`` or ``(False, why)``,
    with "cancelled" as the reason after a cancel.
    """
    if shutil.which("ffmpeg") is None:
        return False, "ffmpeg not found"
    start = max(0.0, start)
    duration = end - start
    if duration <= 0:
        return False, "the selection is empty"
    muxer = _MUXERS.get(out.suffix.lower())
    if muxer is None:
        return False, f"can't write {out.suffix or 'extension-less'} clips; use one of {', '.join(_MUXERS)}"
    out.parent.mkdir(parents=True, exist_ok=True)
    part = part_path(out)
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-v", "error",
        "-progress", "pipe:1", "-nostats",
        "-ss", f"{start:.3f}",
        "-i", str(src),
        "-t", f"{duration:.3f}",
        *_codec_args(duration, target_mb),
        # Index first, so players and chat apps can start before the end loads.
        *(["-movflags", "+faststart"] if muxer in ("mp4", "mov") else []),
        "-f", muxer, str(part),
    ]
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
        )
    except OSError as exc:
        return False, f"could not run ffmpeg: {exc}"
    errors: list[str] = []
    readers = [
        threading.Thread(target=_read_progress, args=(proc, duration, on_progress), daemon=True),
        threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True),
    ]
    for t in readers:
        t.start()
    cancelled = False
    while True:
        try:
            proc.wait(timeout=0.1)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                proc.kill()
                proc.wait()
                cancelled = True
                break
    for t in readers:
        t.join()
    for pipe in (proc.stdout, proc.stderr):
        pipe.close()
    if cancelled or proc.returncode != 0:
        part.unlink(missing_ok=True)
        if cancelled:
            return False, "cancelled"
        return False, "".join(errors)[-800:].strip() or "ffmpeg failed"
    part.replace(out)
    if on_progress:
        on_progress(1.0)
    return True, str(out)


def part_path(out: Path) -> Path:
    """Where ffmpeg writes ``out`` until it is complete."""
    return out.with_name(f".{out.name}.part")


def remove_stale_parts(folder: Path) -> None:
    """Delete .part files that exports which died left behind in ``folder``."""
    if not folder.is_dir():
        return
    now = time.time()
    for p in folder.glob(".*.part"):
        try:
            if now - p.stat().st_mtime > STALE_PART_SECONDS:
                p.unlink()
        except OSError:
            continue


def resized_height(duration: float, target_mb: float) -> int:
    """The height a ``target_mb`` re-encode of ``duration`` seconds gets."""
    return 720 if _video_kbps(duration, target_mb) < MIN_1080P_KBPS else 1080


def _video_kbps(duration: float, target_mb: float) -> int:
    # 4% container/overhead headroom so the clip stays under the cap.
    total_kbps = target_mb * 8 * 1024 * 1024 * 0.96 / duration / 1000.0
    return int(max(200, total_kbps - AUDIO_KBPS))


def _codec_args(duration: float, target_mb: float | None) -> list[str]:
    if target_mb is None:
        return ["-c", "copy"]
    kbps = _video_kbps(duration, target_mb)
    return [
        "-vf", f"scale=-2:{resized_height(duration, target_mb)}",
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{kbps}k",
        "-maxrate", f"{int(kbps * 1.3)}k",
        "-bufsize", f"{int(kbps * 2)}k",
        "-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k",
    ]


def _read_progress(
    proc: subprocess.Popen, duration: float, on_progress: Callable[[float], None] | None
) -> None:
    assert proc.stdout is not None
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key != "out_time_us" or on_progress is None:
            continue
        try:
            done = int(value) / 1e6
        except ValueError:  # "N/A" before the first frame
            continue
        on_progress(min(1.0, max(0.0, done / duration)) * 0.99)
