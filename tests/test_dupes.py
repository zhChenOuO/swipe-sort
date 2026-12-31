import os
import tempfile
import time
import unittest
from pathlib import Path

from swipesort.core import KEEP, Library, SwipeError
from swipesort.dupes import EDGE, Finder
from tests.util import drain


class DupesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "m"
        self.big = os.urandom(EDGE * 3)
        middle = bytearray(self.big)
        middle[len(middle) // 2] ^= 1  # 大小和頭尾相同,只有中間不同
        for name, data, at in (("a/x.jpg", b"same", 200), ("b/x.jpg", b"same", 100), ("b/y.jpg", b"diff", 1),
                               ("a/v.mp4", self.big, 5), ("a/v (1).mp4", self.big, 1), ("b/w.mp4", bytes(middle), 1),
                               ("a/e1.jpg", b"", 1), ("a/e2.jpg", b"", 1), ("a/n1.txt", b"same", 1)):
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            os.utime(p, (at, at))
        self.lib = Library(self.root, self.base / "swipe.db")
        self.addCleanup(lambda: self.lib._db.close())
        self.f = Finder(self.lib, self.base)
        self.addCleanup(lambda: self.f._db.close())

    def find(self, folder=""):
        self.f.start(folder)
        end = time.time() + 10
        while self.f.result(False)["running"] and time.time() < end:
            time.sleep(0.01)
        r = self.f.result()
        self.assertEqual((r["running"], r["error"]), (False, ""))
        return r

    def names(self, r):
        return [[i["path"] for i in g] for g in r["groups"]]

    def test_only_identical_content_and_best_one_first(self):
        self.assertEqual(self.names(self.find()), [["a/v.mp4", "a/v (1).mp4"], ["b/x.jpg", "a/x.jpg"]])
        self.lib.decide("a/x.jpg", KEEP)
        self.assertEqual(self.names(self.find())[1], ["a/x.jpg", "b/x.jpg"])
        self.assertEqual(self.names(self.find("a")), [["a/v.mp4", "a/v (1).mp4"]])

    def test_links_are_not_duplicates(self):
        os.link(self.root / "b/y.jpg", self.root / "b/hard.jpg")
        os.symlink(self.root / "b/y.jpg", self.root / "b/soft.jpg")
        self.lib.scan()
        self.assertEqual(len(self.find()["groups"]), 2)

    def test_remove_and_undo(self):
        r = self.find()
        ids = [i["id"] for g in r["groups"] for i in g[1:]]
        self.assertEqual(drain(self.f.remove(r["run"], ids)), {"done": 2, "count": 2, "freed": 0, "failed": []})
        self.assertFalse((self.root / "a/x.jpg").exists())
        self.assertTrue((self.root / "b/x.jpg").exists())
        self.assertEqual(self.f.result()["groups"], [])
        self.assertEqual(self.lib.undo()["batch"], 2)
        self.assertEqual((self.root / "a/x.jpg").read_bytes(), b"same")
        self.assertEqual(len(self.f.result()["groups"]), 2)

    def test_never_removes_the_last_copy(self):
        r = self.find()
        every = [i["id"] for g in r["groups"] for i in g]
        out = drain(self.f.remove(r["run"], every))
        self.assertEqual((out["count"], len(out["failed"])), (0, 4))
        (self.root / "b/x.jpg").write_bytes(b"edit")  # 要留下的那個改過了,就不能刪另一個
        (self.root / "a/v.mp4").unlink()
        out = drain(self.f.remove(r["run"], [i["id"] for g in r["groups"] for i in g[1:]]))
        self.assertEqual((out["count"], len(out["failed"])), (0, 2))
        self.assertTrue((self.root / "a/x.jpg").exists() and (self.root / "a/v (1).mp4").exists())

    def test_changed_file_is_not_removed_and_old_list_is_refused(self):
        r = self.find()
        (self.root / "a/x.jpg").write_bytes(b"new!")
        out = drain(self.f.remove(r["run"], [r["groups"][1][1]["id"]]))
        self.assertEqual((out["count"], len(out["failed"])), (0, 1))
        self.lib.scan()
        self.assertEqual(len(self.find()["groups"]), 1)  # 快取沒有用到舊的雜湊
        for run, ids in ((r["run"], [0]), (r["run"] + 1, "x"), (r["run"] + 1, [True])):
            with self.assertRaises(SwipeError):
                self.f.remove(run, ids)


if __name__ == "__main__":
    unittest.main()
