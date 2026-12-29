import threading
import time
import unittest

from swipesort.jobs import Cancelled, Full, Gone, Queue


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        self.order, self.out, self.gone = [], {}, set()

    def start(self, q, key, fn=None):
        def job(cancelled):
            self.order.append(key)
            self.gate.wait(5)
            return key

        def run():
            try:
                self.out[key] = q.run(key, fn or job, lambda: key not in self.gone)
            except Exception as e:
                self.out[key] = type(e)
        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.03)
        return t

    def test_newest_first_and_limit(self):
        q = Queue(1, 2)
        ts = [self.start(q, k) for k in "abcd"]
        self.assertEqual(q.status(), {"running": 1, "waiting": 2, "limit": 2})
        self.assertEqual([q.ahead(k) for k in "abcd"], [0, None, 2, 1])
        self.gate.set()
        [t.join(5) for t in ts]
        self.assertEqual(self.order, ["a", "d", "c"])
        self.assertEqual(self.out, {"a": "a", "b": Full, "c": "c", "d": "d"})
        self.assertEqual(q.status()["running"], 0)

    def test_leaving_removes_waiting_job(self):
        q = Queue(1, 9)
        ts = [self.start(q, k) for k in "ab"]
        self.gone.add("b")
        ts[1].join(5)
        self.assertEqual(self.out, {"b": Gone})
        self.assertEqual(q.status()["waiting"], 0)
        self.gate.set()
        ts[0].join(5)
        self.assertEqual(self.order, ["a"])

    def test_leaving_cancels_running_job_and_it_can_be_requested_again(self):
        q, stopped = Queue(1, 9), threading.Event()

        def work(cancelled):
            while not cancelled():
                time.sleep(0.01)
            stopped.set()
            raise Cancelled
        t = self.start(q, "a", work)
        self.gone.add("a")
        t.join(5)
        self.assertTrue(stopped.wait(5))
        self.gone.clear()
        self.gate.set()
        self.start(q, "a").join(5)
        self.assertEqual(self.out["a"], "a")

    def test_same_key_runs_once_and_errors_reach_everyone(self):
        q, calls, got = Queue(2, 9), [], []

        def bad(cancelled):
            calls.append(1)
            self.gate.wait(5)
            raise ValueError("x")

        def run():
            with self.assertRaises(ValueError):
                q.run("k", bad)
            got.append(1)
        ts = [threading.Thread(target=run) for _ in range(3)]
        [t.start() for t in ts]
        time.sleep(0.05)
        self.gate.set()
        [t.join(5) for t in ts]
        self.assertEqual((len(calls), len(got)), (1, 3))


if __name__ == "__main__":
    unittest.main()
