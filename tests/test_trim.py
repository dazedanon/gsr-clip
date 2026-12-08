from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gsr_clip.trim import export_clip
from test_viewer import HAVE_FFMPEG, make_video


def container(path: Path) -> str:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class ExportClipTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="gsr-clip-trim-"))
        self.src = self.tmp / "src.mp4"
        make_video(self.src, 3.0)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_container_follows_the_clip_extension(self) -> None:
        # `gsr-clip trim --output` may name any type; a .mkv must be Matroska.
        for name, kind in (("a.mkv", "matroska"), ("a.mp4", "mp4"), ("a.mov", "mov"), ("a.ts", "mpegts")):
            for target_mb in (None, 1):
                out = self.tmp / f"{target_mb}-{name}"
                ok, msg = export_clip(self.src, 0.5, 1.5, out, target_mb)
                self.assertTrue(ok, (name, target_mb, msg))
                self.assertIn(kind, container(out), (name, target_mb))

    def test_unknown_extension_is_refused_before_writing(self) -> None:
        ok, msg = export_clip(self.src, 0.5, 1.5, self.tmp / "out" / "a.xyz")
        self.assertFalse(ok)
        self.assertIn(".mkv", msg)
        self.assertFalse((self.tmp / "out").exists())


if __name__ == "__main__":
    unittest.main()
