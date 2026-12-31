"""在背景分批執行刪除,一次只有一個。不碰 HTTP。

每一批之間會放開檔案庫的鎖,所以刪除很多檔案時,其他操作不用等。
"""

from __future__ import annotations

import threading
import time

from .core import SwipeError

PAUSE = 0.005  # 立刻再拿鎖的話,其他等鎖的執行緒輪不到
MAX_ERRORS = 20


class Bulk:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._state = {"id": 0, "running": False}

    def start(self, kind: str, folder: str, job) -> dict:
        """job 是 (總數, 每做完一批就 yield 一次結果的 generator)。"""
        total, steps = job
        with self._lock:
            self._refuse_if_running()
            self._stop.clear()
            # 用時間當編號,伺服器重新啟動後,網頁才分得出不是同一次
            self._state = {"id": time.time_ns() // 1_000_000, "running": True, "kind": kind, "folder": folder,
                           "total": total, "done": 0, "count": 0, "failed": 0, "errors": [], "freed": 0,
                           "left": False, "stopping": False, "stopped": False, "error": ""}
            state = dict(self._state)
        threading.Thread(target=self._work, args=(steps,), daemon=True).start()
        return state

    def stop(self) -> None:
        with self._lock:
            if self._state["running"]:
                self._state["stopping"] = True
                self._stop.set()

    def status(self) -> dict:
        with self._lock:
            return dict(self._state)

    def check_idle(self) -> None:
        with self._lock:
            self._refuse_if_running()

    def _refuse_if_running(self) -> None:
        if self._state["running"]:
            raise SwipeError("正在刪除檔案，請等它完成，或先按停止")

    def _work(self, steps) -> None:
        end = {}
        try:
            for r in steps:
                with self._lock:
                    s = self._state
                    for k in ("done", "count", "freed"):
                        s[k] += r.get(k, 0)
                    failed = r.get("failed", [])
                    s["failed"] += len(failed)
                    s["errors"] = [*s["errors"], *failed][:MAX_ERRORS]
                    s["left"] = r.get("left", s["left"])
                    more = s["done"] < s["total"]
                if more and self._stop.is_set():
                    end = {"stopped": True}
                    break
                time.sleep(PAUSE)
        except Exception as e:  # 背景執行緒的錯誤要讓網頁看得到
            end = {"error": str(e) or type(e).__name__}
        finally:
            steps.close()
            with self._lock:
                self._state.update(running=False, stopping=False, **end)
