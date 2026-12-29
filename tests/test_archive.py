import random
import subprocess
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from swipesort import archive, sandbox
from swipesort.archive import ArchiveError, Archives, Passwords, _parse_rar, listing
from swipesort.core import Library, SwipeError, archive_kind

SEVEN = sandbox.which("7z")
DATA = {f"p{n}.jpg": random.Random(n).randbytes(3000 + n) for n in (1, 2, 10)}
DATA["sub/p1.jpg"] = b"other"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "root"
        self.root.mkdir()
        self.arc = Archives(self.base / "cache")

    def zip(self, data, name="a.zip"):
        p = self.root / name
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
            for n, b in data.items():
                z.writestr(n, b)
        return p

    def seven(self, *args, name="a.7z"):
        src = self.base / "src"
        for n, b in {**DATA, "note.txt": b"x" * 5000}.items():
            (src / n).parent.mkdir(parents=True, exist_ok=True)
            (src / n).write_bytes(b)
        subprocess.run([SEVEN, "a", *args, str(self.root / name), "."], cwd=src, check=True, capture_output=True)
        return self.root / name

    def check_all(self, p):
        items = self.arc.items(p)["items"]
        self.assertEqual([i["name"] for i in items], ["p1.jpg", "p2.jpg", "p10.jpg", "sub/p1.jpg"])
        for i in reversed(items):
            self.assertEqual(self.arc.image(p, i["index"]).read_bytes(), DATA[i["name"]])
        with self.assertRaises(ArchiveError):
            self.arc.image(p, len(items))
        with self.assertRaises(ArchiveError):
            self.arc.image(p, -1)

    def test_zip(self):
        self.check_all(self.zip({**DATA, "note.txt": b"x", "__MACOSX/._p1.jpg": b"x"}))

    def test_paths_never_escape(self):
        p = self.zip({"../../evil.jpg": b"evil", "/abs.jpg": b"abs"})
        for i in self.arc.items(p)["items"]:
            out = self.arc.image(p, i["index"])
            self.assertEqual(out.parent.parent, self.arc.dir)
        self.assertEqual([f for f in self.base.rglob("*evil*")], [])

    def test_broken_zip(self):
        p = self.root / "bad.zip"
        p.write_bytes(b"PK nope")
        with self.assertRaises(ArchiveError):
            listing(p)

    def test_lying_size_is_rejected(self):
        p = self.zip({"a.jpg": b"A" * 1000})
        raw = p.read_bytes()
        p.write_bytes(raw.replace((1000).to_bytes(4, "little"), (10).to_bytes(4, "little")))
        with self.assertRaises(ArchiveError):
            self.arc.image(p, 0)
        with mock.patch.object(archive, "MAX_IMAGE", 5), self.assertRaises(ArchiveError):
            self.arc.image(self.zip(DATA, "b.zip"), 0)

    def test_cache_limit(self):
        a, b = self.zip(DATA, "a.zip"), self.zip(DATA, "b.zip")
        first = self.arc.image(a, 0)
        with mock.patch.object(archive, "MAX_CACHE", 1), mock.patch.object(archive.time, "time", lambda: 9e9):
            second = self.arc.image(b, 0)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue(self.arc.image(a, 0).exists())

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_7z(self):
        self.check_all(self.seven("-ms=off", name="a.7z"))

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_7z_solid_runs_once(self):
        p = self.seven("-ms=on")
        self.assertTrue(listing(p).solid)
        with mock.patch.object(archive, "_stream", wraps=archive._stream) as s:
            got = {}
            ts = [threading.Thread(target=lambda i=i: got.update({i: self.arc.image(p, i).read_bytes()})) for i in range(4)]
            [t.start() for t in ts]
            [t.join(30) for t in ts]
            self.assertEqual(s.call_count, 1)
        self.assertEqual(got[2], DATA["p10.jpg"])
        self.assertEqual(len(got), 4)

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_other_formats_named_7z_are_rejected(self):
        with self.assertRaises(ArchiveError):
            listing(self.zip(DATA, "fake.7z"))

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_password(self):
        p = self.seven("-psecret")
        self.assertTrue(all(i["encrypted"] for i in self.arc.items(p)["items"]))
        with self.assertRaises(ArchiveError):
            self.arc.image(p, 0)
        with self.assertRaises(ArchiveError):
            listing(self.seven("-psecret", "-mhe=on", name="h.7z"))
        self.assertTrue(self.arc.items(self.seven("-psecret", name="p.zip"))["items"][0]["encrypted"])

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_password_list(self):
        pws = Passwords(self.base)
        arc = self.arc = Archives(self.base / "cache", pws)
        cases = {"a.7z": ["-ms=on"], "b.7z": ["-ms=off"], "h.7z": ["-mhe=on"], "c.zip": [], "d.zip": ["-mem=AES256"]}
        files = [self.seven("-ppass 1" if n.endswith("zip") else "-ppässword 1", *a, name=n) for n, a in cases.items()]
        with self.assertRaises(ArchiveError):
            arc.items(files[2])
        pws.set(["wrong", "-x", "pässword 1", "pass 1", "wrong", ""])
        self.assertEqual(pws.items, ("wrong", "-x", "pässword 1", "pass 1"))
        self.assertEqual(Passwords(self.base).items, pws.items)
        self.assertEqual(pws.path.stat().st_mode & 0o777, 0o600)
        for f in files:
            with self.subTest(f.name):
                self.check_all(f)
        self.assertEqual(arc.dir.stat().st_mode & 0o777, 0o700)
        pws.set([])  # 拿掉密碼後就不能再看,快取裡有也一樣
        with self.assertRaises(ArchiveError):
            arc.image(files[0], 0)
        for bad in ("x", [1], ["a\nb"], ["x" * 200], [str(i) for i in range(300)]):
            with self.assertRaises(ArchiveError):
                pws.set(bad)

    @unittest.skipUnless(SEVEN, "需要 7z")
    def test_password_is_not_on_command_line(self):
        p = self.seven("-ptopsecret")
        pws = Passwords(self.base)
        pws.set(["topsecret"])
        with mock.patch.object(archive.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            Archives(self.base / "cache", pws).image(p, 0)
        self.assertGreater(popen.call_count, 1)
        self.assertNotIn("topsecret", str(popen.call_args_list))

    def test_parse_rar(self):
        files, solid = _parse_rar(
            "Archive: a.rar\nDetails: RAR 5, solid\n\n        Name: x: y.jpg\n        Type: File\n        Size: 7\n"
            "       CRC32: 0000000A\n       Flags: encrypted \n\n        Name: d\n        Type: Directory\n\n"
            "        Name: s.jpg\n        Type: File\n        Size: 9\n       CRC32: 00000001\n\n"
            "        Name: s.jpg\n        Type: File\n        Size: 9\n       CRC32: 00000002\n")
        self.assertTrue(solid)
        self.assertEqual([(f.name, f.size, f.crc, f.encrypted, f.ref) for f in files],
                         [("x: y.jpg", 7, 10, True, 0), ("s.jpg", 9, 2, False, 1)])

    def test_kinds(self):
        self.assertEqual(archive_kind("a.CBZ"), "zip")
        self.assertEqual(archive_kind("a.part01.rar"), "rar")
        self.assertIsNone(archive_kind("a.part02.rar"))
        self.assertIsNone(archive_kind("a.part10.rar"))

    def test_library_lists_but_never_decides(self):
        (self.root / "only").mkdir()
        self.zip(DATA, "only/a.zip")
        (self.root / "b.jpg").write_bytes(b"x")
        lib = Library(self.root, self.base / "db")
        self.addCleanup(lib._db.close)
        self.assertEqual([(i["path"], i["kind"]) for i in lib.listing()], [("b.jpg", "image"), ("only/a.zip", "archive")])
        self.assertEqual([i["path"] for i in lib.listing(after="b.jpg")], ["only/a.zip"])
        self.assertEqual([i["path"] for i in lib.queue()], ["b.jpg"])
        self.assertEqual({f["path"]: (f["total"], f["archives"]) for f in lib.folders()}, {"": (1, 1), "only": (0, 1)})
        for d in ("trash", "keep"):
            with self.assertRaises(SwipeError):
                lib.decide("only/a.zip", d)
        self.assertEqual(lib.decide_all("", "trash")["count"], 1)
        self.assertTrue((self.root / "only/a.zip").exists())
        with self.assertRaises(SwipeError):
            lib.archive_path("../x.zip")


if __name__ == "__main__":
    unittest.main()
