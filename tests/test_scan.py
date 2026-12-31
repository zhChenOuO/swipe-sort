"""在外部搬走檔案之後重新掃描,以及自動掃描。"""
import errno
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from swipesort.auth import Auth
from swipesort.core import KEEP, MOVE, TRASH, Library, SwipeError
from swipesort.server import App
from tests.util import drain


class FollowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "media"
        self.n = 0
        for rel in ("a/1.jpg", "a/2.jpg", "b/3.jpg"):
            self.put(rel)
        self.open()

    def open(self):
        self.lib = Library(self.root, Path(self.tmp.name) / "swipe.db")
        self.addCleanup(self.lib._db.close)

    def put(self, rel, data=b"x"):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        self.n += 1
        os.utime(p, (1e9 + self.n, 1e9 + self.n + 0.123456789))

    def mv(self, a, b):
        (self.root / b).parent.mkdir(parents=True, exist_ok=True)
        os.rename(self.root / a, self.root / b)

    def pending(self):
        return [i["path"] for i in self.lib.queue(limit=100)]

    def rows(self):
        return sorted(self.lib._db.execute("SELECT path, decision, trash_path FROM decisions"))

    def test_kept_file_moved_outside_stays_kept(self):
        self.lib.decide("a/1.jpg", KEEP)
        self.mv("a/1.jpg", "c/1.jpg")
        self.lib.scan()
        self.assertEqual(self.lib.followed, 1)
        self.assertEqual(self.pending(), ["a/2.jpg", "b/3.jpg"])
        self.assertEqual(self.rows(), [("c/1.jpg", KEEP, None)])
        self.assertEqual(self.lib.undo()["path"], "c/1.jpg")
        self.assertIn("c/1.jpg", self.pending())

    def test_renamed_folder_and_restart(self):
        self.lib.keep_all("a")
        self.mv("a", "z")
        self.open()
        self.assertEqual(self.lib.followed, 2)
        self.assertEqual(self.pending(), ["b/3.jpg"])

    def test_pending_file_stays_pending(self):
        self.mv("a/1.jpg", "c/1.jpg")
        self.lib.scan()
        self.assertEqual(self.lib.followed, 0)
        self.assertIn("c/1.jpg", self.pending())

    def test_ambiguous_or_different_files_are_not_followed(self):
        self.lib.keep_all("")
        for d in ("c", "d"):  # 出現兩個一樣的
            (self.root / d).mkdir()
            shutil.copy2(self.root / "a/1.jpg", self.root / d / "1.jpg")
        (self.root / "a/1.jpg").unlink()
        self.mv("a/2.jpg", "c/2.jpg")
        os.utime(self.root / "c/2.jpg", (5, 5))  # 時間不同
        self.mv("b/3.jpg", "c/4.jpg")  # 檔名不同
        self.lib.scan()
        self.assertEqual(self.lib.followed, 0)
        self.assertEqual(self.pending(), ["c/1.jpg", "c/2.jpg", "c/4.jpg", "d/1.jpg"])

    def test_copy_that_was_already_there_is_not_marked(self):
        (self.root / "c").mkdir()
        shutil.copy2(self.root / "a/1.jpg", self.root / "c/1.jpg")
        self.lib.scan()
        self.lib.decide("a/1.jpg", KEEP)
        (self.root / "a/1.jpg").unlink()
        self.lib.scan()
        self.assertIn("c/1.jpg", self.pending())

    def test_two_files_of_the_same_kind_gone(self):
        (self.root / "c").mkdir()
        shutil.copy2(self.root / "a/1.jpg", self.root / "c/1.jpg")
        self.lib.scan()
        self.lib.decide("a/1.jpg", KEEP)  # c/1.jpg 還沒處理
        (self.root / "a/1.jpg").unlink()
        self.mv("c/1.jpg", "d/1.jpg")
        self.lib.scan()
        self.assertIn("d/1.jpg", self.pending())

    def test_chain_of_renames(self):
        self.put("b/1.jpg")
        self.lib.scan()
        self.lib.decide("a/1.jpg", KEEP)
        self.mv("b/1.jpg", "c/1.jpg")  # 還沒處理
        self.mv("a/1.jpg", "b/1.jpg")
        self.lib.scan()
        self.assertEqual(self.rows(), [("b/1.jpg", KEEP, None)])
        self.lib.decide("c/1.jpg", KEEP)
        self.mv("c/1.jpg", "d/1.jpg")
        self.mv("b/1.jpg", "c/1.jpg")
        self.lib.scan()
        self.assertEqual(self.rows(), [("c/1.jpg", KEEP, None), ("d/1.jpg", KEEP, None)])

    def test_trash_record_at_the_new_place_is_not_overwritten(self):
        self.put("c/1.jpg")
        self.lib.scan()
        self.lib.decide("c/1.jpg", TRASH)
        self.lib.decide("a/1.jpg", KEEP)
        self.mv("a/1.jpg", "c/1.jpg")
        self.lib.scan()
        self.assertEqual(self.lib.followed, 0)
        self.assertEqual([r[1] for r in self.rows()], [KEEP, TRASH])

    def test_file_moved_by_the_app_first(self):
        self.lib.decide("a/1.jpg", MOVE, "m")
        self.lib.scan()
        self.lib.decide("a/2.jpg", KEEP)
        self.lib.move_many(["a/2.jpg"], [], "k")
        self.lib.move_many([], ["k"], "q")
        self.mv("m/1.jpg", "n/1.jpg")
        self.mv("q/k/2.jpg", "n/2.jpg")
        self.lib.scan()
        self.assertEqual(self.rows(), [("a/1.jpg", MOVE, "n/1.jpg"), ("n/2.jpg", KEEP, None)])
        self.assertEqual(self.pending(), ["b/3.jpg"])

    def test_missing_for_a_while(self):
        self.lib.decide("a/1.jpg", KEEP)
        os.rename(self.root / "a/1.jpg", Path(self.tmp.name) / "1.jpg")
        self.lib.scan()
        self.lib.scan()
        (self.root / "c").mkdir()
        os.rename(Path(self.tmp.name) / "1.jpg", self.root / "c/1.jpg")
        self.lib.scan()
        self.assertEqual(self.lib.followed, 1)

    def test_moved_while_scanning(self):
        self.lib.decide("a/1.jpg", KEEP)
        walk = os.walk

        def slow(top, **kw):
            for i, d in enumerate(walk(top, **kw)):
                yield d
                if d[0].endswith("/a"):
                    self.mv("a/1.jpg", "b/1.jpg")  # a 已經掃過,b 還沒
        with mock.patch("swipesort.core.os.walk", slow):
            self.lib.scan()
        self.assertEqual(self.rows(), [("b/1.jpg", KEEP, None)])
        self.assertNotIn("a/1.jpg", self.lib._entries)

    def test_nas_offline_keeps_the_list(self):
        self.lib.keep_all("")
        rows, paths = self.rows(), list(self.lib._paths)
        os.rename(self.root, Path(self.tmp.name) / "away")
        self.assertRaises(SwipeError, self.lib.scan)
        self.root.mkdir()
        self.assertRaises(SwipeError, self.lib.scan)
        self.root.rmdir()
        os.rename(Path(self.tmp.name) / "away", self.root)
        scandir = os.scandir

        def broken(p):
            if str(p).endswith("/b"):
                raise OSError(errno.EHOSTDOWN, "Host is down")
            return scandir(p)
        with mock.patch("os.scandir", broken):
            self.assertRaises(SwipeError, self.lib.scan)
        self.assertEqual((self.rows(), self.lib._paths), (rows, paths))
        self.lib.scan()
        self.assertEqual(self.pending(), [])

    def test_rev_changes_only_when_files_change_outside(self):
        rev = self.lib.rev
        self.lib.decide("a/1.jpg", TRASH)
        self.lib.decide("a/2.jpg", MOVE, "m")
        self.lib.scan()
        self.assertEqual(self.lib.rev, rev)
        self.put("new.jpg")
        self.lib.scan()
        self.assertGreater(self.lib.rev, rev)

    def test_restore_or_purge_while_scanning(self):
        self.lib.decide("a/1.jpg", TRASH)
        self.lib.decide("a/2.jpg", TRASH)
        walk, todo = os.walk, [lambda: self.lib.restore("a/1.jpg"), lambda: drain(self.lib.purge())]

        def busy(top, **kw):
            yield from walk(top, **kw)
            if todo:
                todo.pop(0)()
        with mock.patch("swipesort.core.os.walk", busy):
            self.assertIsNone(self.lib.scan(retry=False))
            self.lib.scan()
        self.assertEqual(self.pending(), ["a/1.jpg", "b/3.jpg"])


class AutoScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root = base / "media"
        self.root.mkdir()
        (self.root / "a.jpg").write_bytes(b"x")
        self.lib = Library(self.root, base / "swipe.db")
        self.addCleanup(self.lib._db.close)
        self.app = App(self.lib, base, Auth(base))

    def soon(self):
        self.app.scan_soon()
        with self.app.scanning:
            pass

    def test_scans_at_most_once_per_interval(self):
        with mock.patch.object(self.lib, "scan", wraps=self.lib.scan) as scan:
            self.soon()
            self.soon()
            self.assertEqual(scan.call_count, 1)
            self.app.scan_after = time.monotonic() - 1
            self.soon()
            self.assertEqual(scan.call_count, 2)

    def test_off_or_deleting(self):
        with mock.patch.object(self.lib, "scan") as scan:
            with mock.patch.object(self.app.bulk, "status", return_value={"running": True}):
                self.soon()
            self.app.scan_every = 0
            self.soon()
            scan.assert_not_called()

    def test_offline_is_retried_and_printed_once(self):
        os.rename(self.root, str(self.root) + "x")
        with mock.patch("builtins.print") as out:
            for _ in range(2):
                self.app.scan_after = 0
                self.soon()
            self.assertEqual(out.call_count, 1)
        self.assertLess(self.app.scan_after - time.monotonic(), 31)
        self.assertEqual(self.lib._paths, ["a.jpg"])


if __name__ == "__main__":
    unittest.main()
