"""產生預覽和轉檔的排隊。

最新的先做,因為那才是使用者正在看的。等的人都離開(例如已經翻過去)就取消,
排隊超過上限就丟掉最舊的。同一個檔案有好幾個人要,只做一次。
"""

from __future__ import annotations

import threading
import time
from typing import Callable


class Gone(Exception):
    """等的人已經離開,不用回應了。"""


class Full(Exception):
    """排隊滿了,這個被比較新的擠掉。"""


class Cancelled(Exception):
    """做到一半沒有人要了。"""


class _Job:
    def __init__(self, key, fn):
        self.key, self.fn = key, fn
        self.state = "waiting"  # waiting → running → done;或 waiting → dropped
        self.waiters = 0
        self.idle_since = 0.0
        self.dead = False
        self.result = None
        self.error: BaseException | None = None


class Queue:
    def __init__(self, slots: int, limit: int, grace: float = 0):
        """slots:同時做幾個。limit:最多排幾個。grace:沒有人等之後,正在做的再做幾秒才取消。"""
        self.slots, self.limit, self.grace = max(1, slots), max(1, limit), grace
        self._cond = threading.Condition()
        self._jobs: dict = {}
        self._waiting: list[_Job] = []  # 舊的在前面
        self._running = 0

    def run(self, key, fn: Callable, alive: Callable[[], bool] = lambda: True):
        """排隊執行 fn(cancelled),等到做完才回傳。cancelled() 變成 True 時 fn 應該丟出 Cancelled。"""
        with self._cond:
            job = self._jobs.get(key)
            if job is None or job.dead:
                job = self._jobs[key] = _Job(key, fn)
                self._waiting.append(job)
            elif job.state == "waiting":  # 又有人要,排到最前面
                self._waiting.remove(job)
                self._waiting.append(job)
            job.waiters += 1
            self._start()
            while len(self._waiting) > self.limit:
                self._drop(self._waiting[0])
            try:
                while job.state in ("waiting", "running"):
                    self._cond.wait(0.5)
                    if job.state in ("waiting", "running") and not alive():
                        raise Gone
            finally:
                job.waiters -= 1
                if not job.waiters:
                    job.idle_since = time.monotonic()
                    if job.state == "waiting":
                        self._drop(job)
            if job.state == "dropped":
                raise Full
            if job.error:
                raise job.error
            return job.result

    def _drop(self, job: _Job) -> None:
        self._waiting.remove(job)
        job.state = "dropped"
        self._forget(job)
        self._cond.notify_all()

    def _forget(self, job: _Job) -> None:
        if self._jobs.get(job.key) is job:
            del self._jobs[job.key]

    def _start(self) -> None:
        while self._waiting and self._running < self.slots:
            job = self._waiting.pop()
            job.state = "running"
            self._running += 1
            threading.Thread(target=self._work, args=(job,), daemon=True).start()

    def _work(self, job: _Job) -> None:
        def cancelled() -> bool:
            with self._cond:
                if not job.waiters and time.monotonic() - job.idle_since >= self.grace:
                    job.dead = True  # 之後再有人要,就重新排一個
                return job.dead
        try:
            job.result = job.fn(cancelled)
        except BaseException as e:
            job.error = e
        with self._cond:
            job.state = "done"
            self._running -= 1
            self._forget(job)
            self._start()
            self._cond.notify_all()

    def status(self) -> dict:
        with self._cond:
            return {"running": self._running, "waiting": len(self._waiting), "limit": self.limit}

    def ahead(self, key) -> int | None:
        """前面還有幾個。正在做是 0,不在排隊裡是 None。"""
        with self._cond:
            job = self._jobs.get(key)
            if job is None:
                return None
            if job.state != "waiting":
                return 0
            return len(self._waiting) - self._waiting.index(job)
