import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from swipesort import sandbox, transcode
from swipesort.jobs import Cancelled
from swipesort.preview import preview


@unittest.skipUnless(transcode.FFMPEG and transcode.FFPROBE, "需要 ffmpeg")
class TranscodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, name, *codec):
        p = self.base / name
        subprocess.run(
            [transcode.FFMPEG, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2",
             "-f", "lavfi", "-i", "sine=duration=2", *codec, str(p)],
            check=True,
        )
        return p

    def codecs(self, p):
        r = subprocess.run([transcode.FFPROBE, "-v", "error", "-show_entries", "stream=codec_name",
                            "-of", "json", str(p)], capture_output=True, check=True)
        return [s["codec_name"] for s in json.loads(r.stdout)["streams"]]

    def test_divx_avi_is_reencoded(self):
        src = self.make("a.avi", "-c:v", "mpeg4", "-c:a", "libmp3lame")
        out = transcode.video(src, self.base / "cache")
        self.assertIsNotNone(out)
        self.assertEqual(sorted(self.codecs(out)), ["aac", "h264"])
        self.assertEqual(transcode.video(src, self.base / "cache"), out)

    def test_h264_mkv_is_remuxed(self):
        src = self.make("b.mkv", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac")
        out = transcode.video(src, self.base / "cache")
        self.assertEqual(sorted(self.codecs(out)), ["aac", "h264"])

    def test_broken_file_fails_once(self):
        src = self.base / "c.avi"
        src.write_bytes(b"not a video")
        self.assertIsNone(transcode.video(src, self.base / "cache"))
        self.assertTrue(list((self.base / "cache").rglob("*.fail")))

    def test_playlist_named_avi_cannot_read_other_files(self):
        other = self.make("secret.mp4", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an")
        for name, text in {"x.avi": f"ffconcat version 1.0\nfile '{other}'\n",
                           "y.avi": f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\n{other}\n#EXT-X-ENDLIST\n"}.items():
            (self.base / name).write_text(text)
            self.assertIsNone(transcode.video(self.base / name, self.base / "cache"))

    def test_without_sandbox(self):
        src = self.make("e.avi", "-c:v", "mpeg4", "-an")
        with mock.patch.object(sandbox, "usable", return_value=False):
            self.assertIsNotNone(transcode.video(src, self.base / "cache"))

    @unittest.skipUnless(transcode.FFMPEG and sandbox.usable(transcode.FFMPEG), "需要 bwrap")
    def test_sandbox_hides_files(self):
        src = self.make("f.avi", "-c:v", "mpeg4", "-an")
        r = transcode._run("/usr/bin/ls", [str(self.base), "/home"], src, 10)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(transcode._run("/usr/bin/ls", ["/in"], src, 10).stdout, b"media.avi\n")
        transcode.video(src, self.base / "cache")
        self.assertEqual(list((self.base / "cache").rglob(".ffmpeg-*")), [])

    def test_cancel_stops_ffmpeg_and_can_retry(self):
        src = self.make("g.avi", "-c:v", "mpeg4", "-an")
        t = time.monotonic()
        with self.assertRaises(Cancelled):
            transcode._exec(["sleep", "30"], 60, lambda: True)
        self.assertLess(time.monotonic() - t, 3)
        with mock.patch.object(transcode, "_exec", side_effect=Cancelled), \
                mock.patch.object(transcode, "_cuda_cache", return_value=None), self.assertRaises(Cancelled):
            transcode.video(src, self.base / "cache")
        self.assertEqual(list((self.base / "cache").rglob("*.fail")), [])
        self.assertIsNotNone(transcode.video(src, self.base / "cache"))

    def test_rotated_video_stays_upright(self):
        src = self.make("r0.mkv", "-c:v", "mpeg4", "-an")
        turned = self.base / "r.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-display_rotation", "90", "-i", str(src), "-c", "copy", str(turned)],
                       check=True)

        def shape(p):
            out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                  "stream=width,height", "-of", "csv=p=0", str(p)], capture_output=True, text=True)
            return [int(n) for n in out.stdout.strip().strip(",").split(",")[:2]]
        w, h = shape(turned)
        self.assertNotEqual(w, h)
        ow, oh = shape(transcode.video(turned, self.base / "cache"))
        self.assertEqual(ow > oh, h > w)
        self.assertFalse(any("scale_cuda" in " ".join(c) for c in transcode._commands(transcode._probe(turned))))
        self.assertTrue(any("scale_cuda" in " ".join(c) for c in transcode._commands(transcode._probe(src))))

    @unittest.skipUnless(Path("/proc/driver/nvidia/version").exists() and transcode.sandbox.available(), "需要 NVIDIA 顯卡和 bwrap")
    def test_gpu_scaling_does_not_recompile_every_time(self):
        cache = self.base / "cache"
        src = self.make("g.avi", "-c:v", "mpeg4", "-an")
        used, real = [], transcode._run

        def spy(exe, args, *a, **k):
            if exe == transcode.FFMPEG:
                used.append("scale_cuda" in " ".join(args))
            return real(exe, args, *a, **k)
        with mock.patch.object(transcode, "_run", spy):
            self.assertIsNotNone(transcode.video(src, cache))  # 還沒準備好,先在 CPU 縮小
            self.assertEqual(used, [False])
            end = time.monotonic() + 60
            while not transcode._cuda_cache(cache) and time.monotonic() < end:
                time.sleep(0.1)
            os.utime(src, (1, 1))
            t = time.monotonic()
            self.assertIsNotNone(transcode.video(src, cache))
            self.assertLess(time.monotonic() - t, 5)
        self.assertEqual(used, [False, True])
        self.assertEqual(list(cache.rglob(".ffmpeg-*")), [])

    def test_poster(self):
        src = self.make("d.avi", "-c:v", "mpeg4", "-an")
        out = preview(src, self.base / "cache", 200)
        self.assertIsNotNone(out)
        self.assertGreater(out.stat().st_size, 0)

    def test_native_formats_skip_transcode(self):
        self.assertFalse(transcode.needs_transcode(Path("x.MP4")))
        self.assertTrue(transcode.needs_transcode(Path("x.avi")))


if __name__ == "__main__":
    unittest.main()
