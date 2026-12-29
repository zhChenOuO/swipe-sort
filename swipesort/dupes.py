"""找出內容完全相同的圖片和影片。不碰 HTTP。

先比大小,再比頭尾,最後比整個檔案的 SHA-256,全部相同才算重複。
讀過的結果存在 hashes.db,檔案沒有改過就不用再讀一次。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .core import KEEP, Entry, Library, SwipeError

EDGE = 64 << 10
CHUNK = 1 << 20
COPY_NAME = re.compile(r"(\(\d+\)|[ _-]copy( ?\d+)?|複製|副本|拷貝|复制)\s*$", re.I)


class Stopped(Exception):
    pass


class Finder:
    def __init__(self, lib: Library, data_dir: Path):
        self.lib = lib
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(data_dir / "hashes.db"), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS hashes ("
                         " path TEXT PRIMARY KEY, size INTEGER, mtime REAL, edge TEXT, sha TEXT)")
        self._db.commit()
        self._stop = threading.Event()
        self._groups: list[list[Entry]] = []
        self._run = 0
        self._saved = 0.0
        self._state = {"running": False, "stage": "", "folder": "", "done": 0, "total": 0,
                       "finished_at": 0.0, "unreadable": 0, "error": ""}

    # ---------- 尋找 ----------

    def start(self, folder: str = "") -> None:
        folder = folder.strip("/")
        with self._lock:
            if self._state["running"]:
                raise SwipeError("正在尋找重複檔案")
            if self.lib.scanning:
                raise SwipeError("正在掃描資料夾，請稍後再試")
            self._stop.clear()
            self._groups = []
            self._run += 1
            self._state.update(running=True, stage="edge", folder=folder, done=0, total=0,
                               finished_at=0.0, unreadable=0, error="")
        threading.Thread(target=self._work, args=(folder,), daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _work(self, folder: str) -> None:
        groups, error = [], ""
        try:
            groups = self._find(folder)
        except Stopped:
            error = "已停止"
        except Exception as e:  # 背景執行緒的錯誤要讓網頁看得到
            error = str(e) or type(e).__name__
        with self._lock:
            self._groups = groups
            self._state.update(running=False, stage="", error=error, finished_at=time.time())

    def _find(self, folder: str) -> list[list[Entry]]:
        by_size = defaultdict(list)
        for e in self.lib.media(folder):
            if e.size:
                by_size[e.size].append(e)
        groups = [g for g in by_size.values() if len(g) > 1]
        groups = self._split(groups, "edge", lambda e: 1, 6)
        # 頭尾已經涵蓋整個檔案的,不用再讀
        groups = self._split(groups, "sha", lambda e: e.size, 2)
        out = []
        for g in groups:
            seen, unique = set(), []
            for e in sorted(g, key=self._preference):
                try:
                    st = (self.lib.root / e.path).stat()
                except OSError:
                    continue
                if (st.st_dev, st.st_ino) not in seen:  # 硬連結是同一個檔案,刪掉也不會多出空間
                    seen.add((st.st_dev, st.st_ino))
                    unique.append(e)
            if len(unique) > 1:
                out.append(unique)
        return sorted(out, key=lambda g: (-g[0].size * (len(g) - 1), g[0].path))

    def _split(self, groups, kind: str, weight, workers: int):
        """用 kind 指定的雜湊把每一組再分細,只留下還有兩個以上的組。"""
        entries = [e for g in groups for e in g]
        with self._lock:
            self._state.update(stage=kind, done=0, total=sum(map(weight, entries)))

        def one(e: Entry):
            try:
                h = self._hash(e, kind)
            except OSError:
                h = None
            with self._lock:
                self._state["done"] += weight(e)
                self._state["unreadable"] += h is None
                now = time.monotonic()
                if now - self._saved > 10:  # 中途重新啟動時,讀過的不用重來
                    self._saved = now
                    self._db.commit()
            return h
        with ThreadPoolExecutor(workers) as pool:
            hashes = dict(zip((e.path for e in entries), pool.map(one, entries)))
        with self._lock:
            self._db.commit()
        if self._stop.is_set():
            raise Stopped
        out = []
        for g in groups:
            by_hash = defaultdict(list)
            for e in g:
                if hashes[e.path]:
                    by_hash[hashes[e.path]].append(e)
            out += [x for x in by_hash.values() if len(x) > 1]
        return out

    def _hash(self, e: Entry, kind: str) -> str | None:
        if self._stop.is_set():
            return None
        p = self.lib.root / e.path
        if not self._same(p, e):
            return None
        with self._lock:
            row = self._db.execute("SELECT edge, sha FROM hashes WHERE path = ? AND size = ? AND mtime = ?",
                                   (e.path, e.size, e.mtime)).fetchone()
        edge, sha = row or (None, None)
        if (sha if kind == "sha" else edge):
            return sha if kind == "sha" else edge
        h = hashlib.sha256()
        with open(p, "rb") as f:
            if e.size <= 2 * EDGE:
                h.update(f.read())
                edge = sha = h.hexdigest()
            elif kind == "edge":
                h.update(f.read(EDGE))
                f.seek(-EDGE, 2)
                h.update(f.read(EDGE))
                edge = h.hexdigest()
            else:
                while chunk := f.read(CHUNK):
                    if self._stop.is_set():
                        return None
                    h.update(chunk)
                sha = h.hexdigest()
        if not self._same(p, e):  # 讀的時候被改了
            return None
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO hashes VALUES (?, ?, ?, ?, ?)", (e.path, e.size, e.mtime, edge, sha))
        return sha if kind == "sha" else edge

    @staticmethod
    def _same(p: Path, e: Entry) -> bool:
        """還是當初那個檔案,而且不是(也不經過)符號連結。"""
        try:
            st = p.stat()
            return st.st_size == e.size and st.st_mtime == e.mtime and p.resolve() == p
        except OSError:
            return False

    def _preference(self, e: Entry):
        """排在最前面的預設留下:已保留的、檔名不像複製品的、最舊的、路徑最短的。"""
        stem = e.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        return (self.lib.decision(e.path) != KEEP, bool(COPY_NAME.search(stem)), e.mtime, len(e.path), e.path)

    # ---------- 結果 ----------

    def result(self, groups: bool = True) -> dict:
        with self._lock:
            state, run, found = dict(self._state), self._run, self._groups
        state["run"] = run
        if groups and not state["running"]:
            state["groups"] = []
            n = 0
            for g in found:
                items = [{**e.as_dict(), "id": n + i, "decision": self.lib.decision(e.path)}
                         for i, e in enumerate(g) if self.lib.present(e.path)]
                n += len(g)
                if len(items) > 1:
                    state["groups"].append(items)
        return state

    def remove(self, run, ids) -> dict:
        """把 ids 移到垃圾桶。每一組都要有一個沒有改過的檔案留下來,不然整組都不動。"""
        if not isinstance(ids, list) or not all(type(i) is int for i in ids):
            raise SwipeError("ids 格式錯誤")
        with self._lock:
            if self._state["running"] or run != self._run:
                raise SwipeError("重複檔案的清單已經更新，請重新整理")
            found = self._groups
        ids = set(ids)
        failed, paths, n = [], [], 0
        with self.lib.lock:  # 檢查完到搬走之間,不讓別的操作動到檔案
            for g in found:
                chosen = [e for i, e in enumerate(g) if n + i in ids]
                rest = [e for i, e in enumerate(g) if n + i not in ids]
                n += len(g)
                if not chosen:
                    continue
                ok = lambda e: self.lib.present(e.path) and self._same(self.lib.root / e.path, e)
                if not any(map(ok, rest)):
                    failed += [f"{e.path}: 沒有留下相同的檔案,沒有刪除" for e in chosen]
                    continue
                for e in chosen:
                    if ok(e):
                        paths.append(e.path)
                    else:
                        failed.append(f"{e.path}: 檔案已經改過或不在了")
            r = self.lib.trash_many(paths)
        return {**r, "failed": failed + r["failed"]}
