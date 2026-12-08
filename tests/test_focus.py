from __future__ import annotations

import json
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from gsr_clip import focus, steam_gate


def binary_vdf(table: dict) -> bytes:
    out = b""
    for key, value in table.items():
        k = key.encode() + b"\x00"
        if isinstance(value, dict):
            out += b"\x00" + k + binary_vdf(value) + b"\x08"
        elif isinstance(value, int):
            out += b"\x02" + k + value.to_bytes(4, "little")
        else:
            out += b"\x01" + k + str(value).encode() + b"\x00"
    return out


class LauncherNameTests(unittest.TestCase):
    """Games are named as their launcher knows them, not by a window title."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        steam = root / "Steam"
        (steam / "steamapps").mkdir(parents=True)
        (steam / "steamapps" / "appmanifest_606160.acf").write_text('"AppState"\n{\n\t"appid"\t"606160"\n\t"name"\t"ROUTINE"\n}\n')
        config = steam / "userdata" / "41944701" / "config"
        config.mkdir(parents=True)
        shortcuts = {"shortcuts": {
            "0": {"appid": 3052212104, "AppName": "ersc_launcher.exe", "Exe": "/x.exe", "tags": {}},
            "1": {"appid": 3055475161, "AppName": "Longshot", "Exe": "/longshot.appimage", "tags": {"0": "fav"}},
        }}
        (config / "shortcuts.vdf").write_bytes(binary_vdf(shortcuts) + b"\x08")
        games = root / "games.json"
        games.write_text(json.dumps([
            {"gameid": "other-game", "title": "Other"},
            {"gameid": "gta-vi-larp", "title": "GTA VI (larp)", "path": "/run-larp.bat"},
        ]))
        for target, value in ((steam_gate, "STEAM_DIRS"), (focus, "FAUGUS_GAME_LISTS")):
            p = patch.object(target, value, [steam] if value == "STEAM_DIRS" else [games])
            p.start()
            self.addCleanup(p.stop)

    def test_steam_game_uses_its_manifest(self) -> None:
        self.assertEqual(focus.name_for_appid("606160"), "ROUTINE")

    def test_non_steam_shortcut_uses_its_name_in_steam(self) -> None:
        self.assertEqual(focus.name_for_appid("3055475161"), "Longshot")

    def test_faugus_game_uses_its_title(self) -> None:
        crc = f"{zlib.crc32(b'gta-vi-larp'):08x}"
        self.assertEqual(focus.name_for_appid(f"faugus{crc}"), "GTA VI (larp)")
        self.assertEqual(focus.name_for_appid(f"umu-faugus{crc}"), "GTA VI (larp)")

    def test_unknown_ids_have_no_name(self) -> None:
        for appid in (None, "", "999", "faugus00000000", "umu-something"):
            self.assertIsNone(focus.name_for_appid(appid), appid)

    def test_session_name_prefers_the_launcher_over_the_window(self) -> None:
        with patch.object(focus, "get_active_window_title", return_value="Longshot Launcher"):
            self.assertEqual(focus.resolve_game_name(1, "3055475161"), "Longshot")
            self.assertEqual(focus.resolve_game_name(1, None), "Longshot-Launcher")
