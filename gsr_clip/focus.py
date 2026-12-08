"""Active-window detection (KDE Wayland) via kdotool, plus game-name resolution.

kdotool loads a transient KWin script over D-Bus and is non-interactive, unlike
``org.kde.KWin queryWindowInfo`` (which forces the user to click a window and is
therefore unusable for automation).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import zlib
from pathlib import Path

from . import steam_gate

log = logging.getLogger("gsr-clip.focus")

KDOTOOL = "kdotool"
_NAME_SANITIZE = re.compile(r"[^A-Za-z0-9]+")
# Faugus Launcher runs games with SteamAppId "faugus" + crc32(its game id).
_FAUGUS_APPID = re.compile(r"^(?:umu-)?faugus([0-9a-f]{8})$")
_DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"))
FAUGUS_GAME_LISTS = [
    _DATA_HOME / "faugus-launcher" / "games.json",
    Path(os.path.expanduser("~/.var/app/io.github.Faugus.faugus-launcher/data/faugus-launcher/games.json")),
]


def kdotool_available() -> bool:
    return shutil.which(KDOTOOL) is not None


def _run(args: list[str], timeout: float = 1.5) -> str | None:
    try:
        out = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("command %s failed: %s", args, exc)
        return None
    if out.returncode != 0:
        log.debug("command %s rc=%s stderr=%s", args, out.returncode, out.stderr.strip())
        return None
    return out.stdout.strip()


def get_active_window_pid() -> int | None:
    out = _run([KDOTOOL, "getactivewindow", "getwindowpid"])
    if not out:
        return None
    line = out.splitlines()[-1].strip()
    try:
        return int(line)
    except ValueError:
        log.debug("unexpected getwindowpid output: %r", out)
        return None


def get_active_window_title() -> str | None:
    out = _run([KDOTOOL, "getactivewindow", "getwindowname"])
    return out.splitlines()[-1].strip() if out else None


def get_active_window_class() -> str | None:
    out = _run([KDOTOOL, "getactivewindow", "getwindowclassname"])
    return out.splitlines()[-1].strip() if out else None


def sanitize_name(name: str, max_len: int = 48) -> str:
    cleaned = _NAME_SANITIZE.sub("-", name).strip("-")
    cleaned = cleaned[:max_len].strip("-")
    return cleaned or "Game"


def _steam_library_paths() -> list[Path]:
    libs: list[Path] = []
    for base in steam_gate.STEAM_DIRS:
        steamapps = base / "steamapps"
        if steamapps.is_dir():
            libs.append(steamapps)
        vdf = steamapps / "libraryfolders.vdf"
        if vdf.exists():
            try:
                text = vdf.read_text(errors="replace")
            except OSError:
                continue
            for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                p = Path(m.group(1)) / "steamapps"
                if p.is_dir():
                    libs.append(p)
    # de-dup preserving order
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in libs:
        s = str(p)
        if s not in seen:
            seen.add(s)
            uniq.append(p)
    return uniq


def steam_name_for_appid(appid: str) -> str | None:
    """Read the game's display name from its appmanifest_<appid>.acf."""
    for steamapps in _steam_library_paths():
        manifest = steamapps / f"appmanifest_{appid}.acf"
        if manifest.exists():
            try:
                text = manifest.read_text(errors="replace")
            except OSError:
                continue
            m = re.search(r'"name"\s+"([^"]+)"', text)
            if m:
                return m.group(1)
    return None


def name_for_appid(appid: str | None) -> str | None:
    """The game's name as its launcher knows it, from the id in SteamAppId.

    Covers Steam games (app manifest), non-Steam games added to Steam (the
    shortcut's name) and Faugus Launcher games (the title set there). None when
    no launcher knows the id.
    """
    if not appid:
        return None
    m = _FAUGUS_APPID.match(appid)
    if m:
        return _faugus_title(m.group(1))
    if appid.isdigit():
        return steam_name_for_appid(appid) or _steam_shortcut_name(int(appid))
    return None


def _steam_shortcut_name(appid: int) -> str | None:
    seen: set[str] = set()
    for base in steam_gate.STEAM_DIRS:
        for vdf in sorted(base.glob("userdata/*/config/shortcuts.vdf")):
            real = os.path.realpath(vdf)
            if real in seen:
                continue
            seen.add(real)
            try:
                shortcuts = _read_binary_vdf(vdf.read_bytes()).get("shortcuts", {})
            except (OSError, ValueError, IndexError):
                log.debug("unreadable %s", vdf, exc_info=True)
                continue
            for entry in shortcuts.values() if isinstance(shortcuts, dict) else []:
                fields = {str(k).lower(): v for k, v in entry.items()} if isinstance(entry, dict) else {}
                if fields.get("appid") == appid and fields.get("appname"):
                    return str(fields["appname"])
    return None


def _read_binary_vdf(data: bytes) -> dict:
    """Parse Steam's binary KeyValues (shortcuts.vdf) into nested dicts."""
    pos = 0

    def text() -> str:
        nonlocal pos
        end = data.index(b"\x00", pos)
        value = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        return value

    def number(size: int) -> int:
        nonlocal pos
        value = int.from_bytes(data[pos:pos + size], "little")
        pos += size
        return value

    def table() -> dict:
        nonlocal pos
        out: dict = {}
        while pos < len(data):
            kind = data[pos]
            pos += 1
            if kind in (0x08, 0x0B):
                return out
            key = text()
            if kind == 0x00:
                out[key] = table()
            elif kind == 0x01:
                out[key] = text()
            elif kind in (0x02, 0x03, 0x04, 0x06):
                out[key] = number(4)
            elif kind in (0x07, 0x0A):
                out[key] = number(8)
            else:
                raise ValueError(f"unknown binary VDF type {kind:#x}")
        return out

    return table()


def _faugus_title(crc: str) -> str | None:
    for path in FAUGUS_GAME_LISTS:
        try:
            games = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for game in games if isinstance(games, list) else []:
            gameid = game.get("gameid") if isinstance(game, dict) else None
            if isinstance(gameid, str) and f"{zlib.crc32(gameid.encode()):08x}" == crc:
                return game.get("title") or gameid
    return None


def resolve_game_name(pid: int | None, appid: str | None) -> str:
    """Best-effort game name: launcher's name for the app id > window title > class > comm."""
    name = name_for_appid(appid)
    if name:
        return sanitize_name(name)
    title = get_active_window_title()
    if title:
        return sanitize_name(title)
    cls = get_active_window_class()
    if cls:
        return sanitize_name(cls)
    if pid is not None:
        comm = steam_gate.read_comm(pid)
        if comm:
            return sanitize_name(comm)
    return "Game"
