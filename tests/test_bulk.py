import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from swipesort import core
from swipesort.bulk import MAX_ERRORS, Bulk
from swipesort.core import KEEP, MOVE, TRASH, Library, SwipeError


class BulkTest(unittest.TestCase):
    N = 230

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "m"
        (self.root / "d/in").mkdir(parents=True)
        for i in range(self.N):
            (self.root / f"d/{'in/' if i % 2 else ''}{i:03}.jpg").write_bytes(b"xy")
        for n in ("a.jpg", "b.jpg"):
            (self.root / n).write_bytes(b"1")
        self.lib = Library(self.root, base / "swipe.db")
        self.addCleanup(lambda: self.lib._db.close())
        self.bulk = Bulk()

    def wait(self, until=lambda s: not s["running"]):
        end = time.time() + 10
        while not until(s := self.bulk.status()):
            self.assertLess(time.time(), end)
            time.sleep(0.002)
        return s

    def held(self, job, after=1):
        """做完 after 批之後停住,等 go 才繼續。"""
        total, steps = job
        at, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow():
            try:
                for i, r in enumerate(steps, 1):
                    if i == after + 1:
                        at.set()
                        go.wait(10)
                    yield r
            finally:
                steps.close()
        return (total, slow()), at, go

    def test_runs_in_batches(self):
        seen = [r["done"] for r in self.lib.trash_all("d")[1]]
        self.assertEqual(seen, [50, 50, 50, 50, 30])
        self.assertEqual(self.lib.undo()["batch"], self.N)
        with mock.patch.object(core, "BATCH_SECONDS", -1):  # 很慢的磁碟,做一個就讓出來
            self.assertEqual({r["done"] for r in self.lib.trash_all("d")[1]}, {1})
        self.assertEqual(self.lib.stats()["trashed"], self.N)

    def test_progress_and_only_one_at_a_time(self):
        job, at, go = self.held(self.lib.trash_folder("d", self.N))
        first = self.bulk.start("folder", "d", job)
        self.assertEqual((first["running"], first["done"], first["total"]), (True, 0, self.N))
        self.assertTrue(at.wait(5))
        self.assertEqual(self.wait(lambda s: s["done"])["done"], 50)
        for fn in (self.bulk.check_idle, lambda: self.bulk.start("purge", "", self.lib.purge())):
            with self.assertRaises(SwipeError):
                fn()
        go.set()
        s = self.wait()
        self.assertEqual([s[k] for k in ("id", "done", "count", "failed", "left", "stopped", "error")],
                         [first["id"], self.N, self.N, 0, False, False, ""])
        self.assertFalse((self.root / "d").exists())
        self.assertEqual(self.lib.undo()["batch"], self.N)

    def test_other_work_between_batches(self):
        job, at, go = self.held(self.lib.trash_all("d"))
        self.lib.decide("a.jpg", KEEP)
        self.bulk.start("trash", "d", job)
        self.assertTrue(at.wait(5))
        with self.assertRaises(SwipeError):  # 不能撤回還沒做完的這一批,也不能跳過它
            self.lib.undo()
        last = self.lib.queue("d", limit=1000)[-1]["path"]
        self.lib.decide(last, KEEP)
        self.lib.decide("b.jpg", TRASH)
        self.assertEqual(self.lib.undo()["path"], "b.jpg")
        go.set()
        s = self.wait()
        self.assertEqual((s["done"], s["count"], s["failed"]), (self.N, self.N - 1, 1))
        self.assertTrue((self.root / last).exists())
        self.assertEqual(self.lib.undo()["path"], last)
        self.assertEqual(self.lib.undo()["batch"], self.N - 1)
        self.assertEqual(self.lib.undo()["path"], "a.jpg")
        self.assertEqual(self.lib.stats()["pending"], self.N + 2)

    def test_undo_before_first_batch(self):
        """第一批還沒寫進資料庫時,別的決定不能拿到同一個 seq。"""
        steps = self.lib.trash_all("d")[1]
        with mock.patch.object(core, "BATCH", 1):
            next(steps)
            self.lib._db.execute("DELETE FROM decisions")
            self.lib.decide("a.jpg", KEEP)
            self.assertEqual(self.lib._db.execute("SELECT seq FROM decisions").fetchall(), [(2,)])
            steps.close()

    def test_stop(self):
        job, at, go = self.held(self.lib.trash_folder("d", self.N))
        self.bulk.start("folder", "d", job)
        self.assertTrue(at.wait(5))
        self.bulk.stop()
        self.assertTrue(self.bulk.status()["stopping"])
        go.set()
        s = self.wait()
        self.assertEqual((s["stopped"], s["count"], s["stopping"]), (True, 100, False))
        self.assertEqual(self.lib.stats()["pending"], self.N + 2 - 100)
        self.assertEqual(self.lib.undo()["batch"], 100)
        self.assertEqual(sum(1 for p in self.root.rglob("*.jpg")), self.N + 2)
        self.bulk.stop()  # 沒有在執行時按停止,不影響下一次
        self.bulk.start("trash", "d", self.lib.trash_all("d"))
        self.assertEqual(self.wait()["count"], self.N)

    def test_errors_are_reported(self):
        total, steps = self.lib.trash_all("d")
        for p in list((self.root / "d/in").iterdir()):
            p.unlink()
        self.bulk.start("trash", "d", (total, steps))
        s = self.wait()
        self.assertEqual((s["count"], s["failed"], len(s["errors"])), (self.N - self.N // 2, self.N // 2, MAX_ERRORS))

        def broken():
            yield {"done": 1, "count": 1}
            raise RuntimeError("壞了")
        self.bulk.start("trash", "", (2, broken()))
        self.assertEqual(self.wait()["error"], "壞了")
        self.bulk.start("trash", "", (0, iter_nothing()))
        self.assertEqual(self.wait()["error"], "")

    def test_purge_skips_restored_and_new(self):
        self.lib.decide("a.jpg", MOVE, "d")
        self.lib.trash("d/a.jpg")
        for _ in self.lib.trash_all("d")[1]:
            pass
        total, steps = self.lib.purge()
        self.assertEqual(total, self.N + 1)
        self.lib.restore("d/000.jpg")
        self.lib.decide("b.jpg", TRASH)  # 按下永久刪除之後才進垃圾桶的,不能一起刪掉
        self.bulk.start("purge", "", (total, steps))
        s = self.wait()
        self.assertEqual((s["count"], s["failed"], s["freed"]), (self.N, 1, (self.N - 1) * 2 + 1))
        self.assertEqual([i["path"] for i in self.lib.trash_items()], ["b.jpg"])
        self.assertEqual([e["path"] for e in self.lib.listing()], ["d/000.jpg"])
        self.assertEqual(self.lib.undo()["path"], "b.jpg")
        self.assertIsNone(self.lib.undo())


def iter_nothing():
    yield from ()


if __name__ == "__main__":
    unittest.main()
