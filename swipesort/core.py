"""掃描媒體、記錄決定、搬進/搬出垃圾桶。不碰 HTTP。"""

from __future__ import annotations

import bisect
import heapq
import itertools
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator

IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".avif",
}
VIDEO_EXT = {
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".mts", ".m2ts", ".wmv",
}
ARCHIVE_EXT = {".zip": "zip", ".cbz": "zip", ".rar": "rar", ".cbr": "rar", ".7z": "7z", ".cb7": "7z"}
TRASH_DIR = ".swipe-trash"
KEEP, TRASH, MOVE = "keep", "trash", "move"


def media_kind(name: str) -> str | None:
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


def archive_kind(name: str) -> str | None:
    if re.search(r"\.part0*([2-9]|[1-9]\d+)\.rar$", name, re.I):
        return None  # 分卷的第 2 卷以後,從第 1 卷打開就好
    return ARCHIVE_EXT.get(os.path.splitext(name)[1].lower())


def skipped(name: str) -> bool:
    # . 開頭:隱藏檔、macOS 的 ._xxx、我們自己的垃圾桶
    # @ / # 開頭:Synology 的 @eaDir、#recycle、#snapshot
    return name[:1] in (".", "@", "#")


# 刪除很多檔案時,每一批最多做幾個、最多做幾秒,就放開鎖讓其他操作進來
BATCH = 50
BATCH_SECONDS = 0.5


class SwipeError(Exception):
    pass


@dataclass(frozen=True)
class Entry:
    path: str  # 相對於根目錄,一律用 /
    kind: str
    size: int
    mtime: float

    def as_dict(self) -> dict:
        return {"path": self.path, "kind": self.kind, "size": self.size, "mtime": self.mtime}


def folder_of(rel: str) -> str:
    parent = str(PurePosixPath(rel).parent)
    return "" if parent == "." else parent


def in_folder(rel: str, folder: str) -> bool:
    return not folder or rel.startswith(folder + "/")


class Library:
    def __init__(self, root: Path | str, db_path: Path | str, scan: bool = True):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise SwipeError(f"根目錄不存在: {self.root}")
        self.trash_root = self.root / TRASH_DIR
        self._lock = self.lock = threading.RLock()
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS decisions ("
            " path TEXT PRIMARY KEY, decision TEXT NOT NULL,"
            " trash_path TEXT, size INTEGER, seq INTEGER NOT NULL, at REAL NOT NULL)"
            # trash_path:刪除時是垃圾桶裡的相對路徑,搬移時是搬過去的新路徑
        )
        # 刪除「已保留」的檔案時,記下原本保留的 seq,還原後才會回到已保留
        if "kept_seq" not in [c[1] for c in self._db.execute("PRAGMA table_info(decisions)")]:
            self._db.execute("ALTER TABLE decisions ADD COLUMN kept_seq INTEGER")
        # 拖拉搬移的紀錄。檔案或整個資料夾從 src 搬到 dst,同一批共用一個 seq。
        # decisions 裡的路徑會跟著改成新的,所以待處理、已保留的狀態不變
        self._db.execute("CREATE TABLE IF NOT EXISTS moves (seq INTEGER NOT NULL, src TEXT NOT NULL, dst TEXT NOT NULL)")
        # 上次掃描看到的檔案,用來認出在外部搬走的檔案。已保留的檔案不見時,紀錄會留著等它出現
        self._db.execute("CREATE TABLE IF NOT EXISTS seen (path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime REAL NOT NULL)")
        self._db.commit()
        self._bulk_seq: int | None = None  # 正在分批刪除的那一批
        self._moved = 0  # 掃描到一半有東西搬走或還原時,掃描結果是舊的,要重來
        self.rev = 0  # 掃描發現檔案有變更時會變大,網頁用它判斷要不要更新
        self.followed = 0  # 上次掃描認出幾個在外部搬走的檔案
        self._paths: list[str] = []
        self._entries: dict[str, Entry] = {}
        # 壓縮檔只能在瀏覽模式打開來看,不參與保留、刪除和計數
        self._archives: dict[str, Entry] = {}
        self._archive_paths: list[str] = []
        # 搬過去的新路徑也算處理過,不然掃描時會在目標資料夾再出現一次
        self._decided: set[str] = set()
        for path, decision, dest in self._db.execute("SELECT path, decision, trash_path FROM decisions"):
            self._decided.add(path)
            if decision == MOVE:
                self._decided.add(dest)
        self.scanned_at = 0.0
        self.scanning = False
        if scan:
            self.scan()

    # ---------- 路徑 ----------

    def _abs(self, rel: str, trash: bool = False) -> Path:
        """把相對路徑轉成絕對路徑,擋掉 .. 或跳出根目錄的路徑。"""
        if not rel or rel.startswith("/") or "\\" in rel:
            raise SwipeError(f"不合法的路徑: {rel!r}")
        parts = PurePosixPath(rel).parts
        if any(p in ("", ".", "..") for p in parts):
            raise SwipeError(f"不合法的路徑: {rel!r}")
        base = self.trash_root if trash else self.root
        p = (base / Path(*parts)).resolve()
        if base.resolve() not in p.parents:
            raise SwipeError(f"路徑跳出根目錄: {rel!r}")
        if not trash and p.relative_to(self.root).parts[0] == TRASH_DIR:
            raise SwipeError(f"不合法的路徑: {rel!r}")
        return p

    def file_path(self, rel: str, trash: bool = False) -> Path:
        p = self._abs(rel, trash)
        if not p.is_file() or media_kind(p.name) is None:
            raise SwipeError(f"找不到檔案: {rel}")
        return p

    def archive_path(self, rel: str) -> Path:
        p = self._abs(rel)
        if not p.is_file() or archive_kind(p.name) is None:
            raise SwipeError(f"找不到壓縮檔: {rel}")
        return p

    # ---------- 掃描 ----------

    def _entry(self, rel: str, p: Path, strict: bool = False) -> Entry | None:
        kind = media_kind(p.name) or ("archive" if archive_kind(p.name) else None)
        if kind is None:
            return None
        try:
            st = p.stat()
        except OSError as e:
            if strict:
                self._check_gone(e)
            return None
        return Entry(rel, kind, st.st_size, st.st_mtime)

    @staticmethod
    def _check_gone(e: OSError) -> None:
        """掃描時檔案剛好不見或沒有權限可以略過。其他錯誤(例如 NAS 斷線)要停下來,
        不然會把整個清單當成不見了。"""
        if not isinstance(e, (FileNotFoundError, NotADirectoryError, PermissionError)):
            raise SwipeError(f"掃描中斷,保留原本的清單: {e}")

    def scan(self, retry: bool = True) -> int | None:
        """重新掃描,回傳檔案數。掃描到一半有東西搬走時要重來;retry=False 就放棄這一次,回傳 None。"""
        self.scanning = not self.scanned_at  # 已經有清單可以看時,不用讓網頁等
        try:
            while (n := self._scan_once()) is None and retry:
                pass
            return n
        finally:
            self.scanning = False

    def _scan_once(self) -> int | None:
        moved = self._moved
        with self._lock:
            old = {p: (size, mtime) for p, size, mtime in self._db.execute("SELECT * FROM seen")}
        try:
            empty = not os.listdir(self.root)
        except OSError as e:
            raise SwipeError(f"讀不到根目錄,保留原本的清單: {e}") from e
        if empty and old:
            raise SwipeError("根目錄是空的,可能沒有掛載,保留原本的清單")
        entries: dict[str, Entry] = {}
        archives: dict[str, Entry] = {}
        for dirpath, dirnames, filenames in os.walk(self.root, onerror=self._check_gone):
            dirnames[:] = sorted(d for d in dirnames if not skipped(d))
            reldir = os.path.relpath(dirpath, self.root)
            for name in filenames:
                if skipped(name):
                    continue
                rel = name if reldir == "." else f"{reldir}/{name}".replace(os.sep, "/")
                e = self._entry(rel, Path(dirpath) / name, strict=True)
                if e:
                    (archives if e.kind == "archive" else entries)[rel] = e
        self._drop_moved_away(old, entries)
        with self._lock:
            if moved != self._moved:
                return None
            self.followed = self._follow(old, entries)
            hidden = {p for p, d in self._db.execute("SELECT path, decision FROM decisions") if d in (TRASH, MOVE)}
            before = {p: e for p, e in self._entries.items() if p not in hidden}
            if (not self.rev or archives != self._archives
                    or before != {p: e for p, e in entries.items() if p not in hidden}):
                self.rev = max(self.rev + 1, time.time_ns() // 1_000_000)  # 用時間,重新啟動後才不會重複
            self._entries = entries
            self._paths = sorted(entries)
            self._archives = archives
            self._archive_paths = sorted(archives)
            self.scanned_at = time.time()
        return len(entries)

    def _drop_moved_away(self, old: dict[str, tuple], entries: dict[str, Entry]) -> None:
        """檔案在掃描途中搬走時,新舊兩個位置可能都掃到。再看一次舊的位置還在不在。"""
        at: dict[tuple, list[str]] = {}
        for p, e in entries.items():
            if old.get(p) == (e.size, e.mtime):
                at.setdefault(self._sig(p, e.size, e.mtime), []).append(p)
        for p, e in list(entries.items()):
            if old and p not in old:
                for q in at.get(self._sig(p, e.size, e.mtime), ()):
                    if q in entries and self._entry(q, self.root / q, strict=True) is None:
                        del entries[q]

    @staticmethod
    def _sig(path: str, size: int, mtime: float) -> tuple:
        return PurePosixPath(path).name, size, mtime

    def _follow(self, old: dict[str, tuple], entries: dict[str, Entry]) -> int:
        """認出在外部搬走的檔案,把決定轉到新路徑,並記下這次看到的檔案。
        檔名、大小、修改時間都相同,而且不見的和新出現的都只有一個,才算同一個檔案。"""
        now = {p: (e.size, e.mtime) for p, e in entries.items()}
        rows = self._db.execute("SELECT path, decision, trash_path FROM decisions").fetchall()
        dests = {t for _, d, t in rows if d == MOVE}
        held = ({p for p, d, _ in rows if d == KEEP} | dests) - {p for p, d, _ in rows if d != KEEP}
        gone: dict[tuple, list[str]] = {}
        fresh: dict[tuple, list[str]] = {}
        for a, b, out in ((old, now, gone), (now, old, fresh)):
            for p, s in a.items():
                if b.get(p) != s:
                    out.setdefault(self._sig(p, *s), []).append(p)
        pairs = {g[0]: fresh[k][0] for k, g in gone.items()
                 if len(g) == 1 and g[0] in held and len(fresh.get(k, ())) == 1}
        # 新位置已經有別的決定時不能蓋掉,除非那個決定也要跟著搬走
        while bad := [g for g, f in pairs.items() if f in self._decided and f not in pairs]:
            for g in bad:
                del pairs[g]
        # 可能有 A→B、B→C 這種連續的,先加上 / 避免撞到還沒改的路徑
        self._db.executemany("UPDATE decisions SET path = '/' || ? WHERE path = ? AND decision = ?",
                             [(f, g, KEEP) for g, f in pairs.items()])
        self._db.executemany("UPDATE decisions SET trash_path = '/' || ? WHERE trash_path = ? AND decision = ?",
                             [(f, g, MOVE) for g, f in pairs.items() if g in dests])
        self._db.execute("UPDATE decisions SET path = substr(path, 2) WHERE substr(path, 1, 1) = '/'")
        self._db.execute("UPDATE decisions SET trash_path = substr(trash_path, 2) WHERE substr(trash_path, 1, 1) = '/'")
        self._decided = (self._decided - pairs.keys()) | set(pairs.values())
        self._db.executemany("DELETE FROM seen WHERE path = ?",
                             [(p,) for p in old if p not in now and (p in pairs or p not in held)])
        self._db.executemany("INSERT OR REPLACE INTO seen VALUES (?, ?, ?)",
                             [(p, *s) for p, s in now.items() if old.get(p) != s])
        self._db.commit()
        return len(pairs)

    def _add(self, rel: str) -> None:
        self._moved += 1
        e = self._entry(rel, self.root / rel)
        if e is None:
            return
        paths, entries = ((self._archive_paths, self._archives) if e.kind == "archive"
                          else (self._paths, self._entries))
        if rel not in entries:
            bisect.insort(paths, rel)
        entries[rel] = e

    # ---------- 查詢 ----------

    def folders(self) -> list[dict]:
        """每個資料夾(含子資料夾)的總數與待處理數。"""
        with self._lock:
            total: dict[str, int] = {}
            pending: dict[str, int] = {}
            archives: dict[str, int] = {}

            def chain(rel: str) -> list[str]:
                folder = folder_of(rel)
                parts = folder.split("/") if folder else []
                return [""] + ["/".join(parts[: i + 1]) for i in range(len(parts))]

            for rel in self._archive_paths:
                for f in chain(rel):
                    archives[f] = archives.get(f, 0) + 1
                    total.setdefault(f, 0)
            for rel in self._paths:
                undecided = rel not in self._decided
                for f in chain(rel):
                    total[f] = total.get(f, 0) + 1
                    if undecided:
                        pending[f] = pending.get(f, 0) + 1
            return [{"path": f, "total": total[f], "pending": pending.get(f, 0), "archives": archives.get(f, 0)}
                    for f in sorted(total)]

    def _start(self, folder: str, after: str, paths: list[str] | None = None) -> int:
        paths = self._paths if paths is None else paths
        start = bisect.bisect_right(paths, after) if after else 0
        if folder:
            start = max(start, bisect.bisect_left(paths, folder + "/"))
        return start

    def _in_folder(self, folder: str, paths: list[str]):
        for rel in itertools.islice(paths, self._start(folder, "", paths), None):
            if not in_folder(rel, folder):
                break
            yield rel

    def _page(self, entries, after: str, limit: int, sort: str, key: str) -> list[Entry]:
        """依 sort 排好,取 after 之後的一頁。sort 是 path、size、mtime,前面加 - 表示由大到小。
        key 是 after 那個檔案的大小或時間;由網頁帶過來,檔案已經刪掉也接得下去。"""
        field, down = sort.lstrip("-"), sort.startswith("-")
        if field not in ("path", "size", "mtime"):
            raise SwipeError(f"不支援的排序: {sort!r}")

        def order(e: Entry):
            return (e.path,) if field == "path" else (getattr(e, field), e.path)
        if after:
            last = (after,) if field == "path" else (float(key), after)
            entries = (e for e in entries if (order(e) < last if down else order(e) > last))
        return (heapq.nlargest if down else heapq.nsmallest)(limit, entries, key=order)

    def queue(self, folder: str = "", after: str = "", limit: int = 30, sort: str = "path", key: str = "") -> list[dict]:
        """folder 底下(含子資料夾)還沒決定的檔案,從 after 之後開始。"""
        folder = folder.strip("/")
        with self._lock:
            entries = (self._entries[r] for r in self._in_folder(folder, self._paths) if r not in self._decided)
            return [e.as_dict() for e in self._page(entries, after, limit, sort, key)]

    def listing(self, folder: str = "", after: str = "", limit: int = 100, sort: str = "path", key: str = "") -> list[dict]:
        """瀏覽模式用:folder 底下所有還在原位的檔案,不管處理過沒有,附上決定。壓縮檔也列在裡面。"""
        folder = folder.strip("/")
        with self._lock:
            decisions = dict(self._db.execute("SELECT path, decision FROM decisions"))
            entries = itertools.chain(
                # 刪除和搬走的已經不在這裡了
                (self._entries[r] for r in self._in_folder(folder, self._paths) if decisions.get(r) not in (TRASH, MOVE)),
                (self._archives[r] for r in self._in_folder(folder, self._archive_paths)),
            )
            return [{**e.as_dict(), "decision": decisions.get(e.path)}
                    for e in self._page(entries, after, limit, sort, key)]

    def media(self, folder: str = "") -> list[Entry]:
        """folder 底下所有還在原位的圖片和影片。"""
        with self._lock:
            return [self._entries[r] for r in self._in_folder(folder.strip("/"), self._paths) if self.present(r)]

    def decision(self, rel: str) -> str | None:
        with self._lock:
            row = self._db.execute("SELECT decision FROM decisions WHERE path = ?", (rel,)).fetchone()
            return row[0] if row else None

    def present(self, rel: str) -> bool:
        """掃描到而且沒有刪除或搬走。"""
        with self._lock:
            return rel in self._entries and self.decision(rel) not in (TRASH, MOVE)

    def stats(self) -> dict:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM decisions WHERE decision = ?", (TRASH,)
            ).fetchone()
            keep = self._db.execute(
                "SELECT COUNT(*) FROM decisions WHERE decision = ?", (KEEP,)
            ).fetchone()[0]
            return {
                "total": len(self._paths),
                "pending": sum(1 for r in self._paths if r not in self._decided),
                "kept": keep,
                "trashed": row[0],
                "trash_bytes": row[1],
                "scanned_at": self.scanned_at,
                "scanning": self.scanning,
                "rev": self.rev,
            }

    # ---------- 決定 / 還原 ----------

    def _last_seq(self) -> int:
        return self._db.execute("SELECT MAX((SELECT COALESCE(MAX(seq), 0) FROM decisions),"
                                " (SELECT COALESCE(MAX(seq), 0) FROM moves))").fetchone()[0]

    def _next_seq(self) -> int:
        return max(self._last_seq(), self._bulk_seq or 0) + 1

    def _folder(self, folder: str) -> str:
        """檢查搬移的目標資料夾,回傳正規化後的相對路徑。"""
        folder = folder.strip().strip("/")
        parts = PurePosixPath(folder).parts if folder else ()
        if "\\" in folder or any(p in (".", "..") or skipped(p) for p in parts):
            raise SwipeError(f"不合法的資料夾: {folder!r}")
        if folder:
            p = (self.root / Path(*parts)).resolve()
            if self.root not in p.parents:
                raise SwipeError(f"資料夾跳出根目錄: {folder!r}")
            if p.exists() and not p.is_dir():
                raise SwipeError(f"不是資料夾: {folder}")
        return "/".join(parts)

    def _free_name(self, base: Path, rel: str) -> str:
        cand = rel
        stem, ext = os.path.splitext(rel)
        n = 1
        while (base / cand).exists():
            cand = f"{stem} ({n}){ext}"
            n += 1
        return cand

    def decide(self, rel: str, decision: str, target: str | None = None) -> dict:
        if decision not in (KEEP, TRASH, MOVE):
            raise SwipeError(f"未知的決定: {decision!r}")
        with self._lock:
            src = self.file_path(rel)
            if rel in self._decided:
                raise SwipeError(f"已經處理過: {rel}")
            size = src.stat().st_size
            trash_rel = None
            if decision == TRASH:
                trash_rel = self._move_to_trash(rel, src)
            elif decision == MOVE:
                folder = self._folder(target or "")
                if folder == folder_of(rel):
                    raise SwipeError("已經在這個資料夾裡了")
                name = PurePosixPath(rel).name
                trash_rel = self._free_path(f"{folder}/{name}" if folder else name)
                dst = self.root / trash_rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                self._decided.add(trash_rel)
                self._add(trash_rel)
            self._db.execute(
                "INSERT INTO decisions (path, decision, trash_path, size, seq, at) VALUES (?, ?, ?, ?, ?, ?)",
                (rel, decision, trash_rel, size, self._next_seq(), time.time()),
            )
            self._db.commit()
            self._decided.add(rel)
            return {"path": rel, "decision": decision, "trash_path": trash_rel}

    def trash(self, rel: str) -> dict:
        """瀏覽模式用:不管有沒有處理過都移到垃圾桶。decide 遇到處理過的會拒絕,
        避免另一個裝置的舊畫面誤刪已保留的檔案。"""
        if archive_kind(rel):
            return self.trash_archive(rel)
        with self._lock:
            src = self.file_path(rel)
            row = self._db.execute("SELECT decision, seq FROM decisions WHERE path = ?", (rel,)).fetchone()
            if row and row[0] != KEEP:
                raise SwipeError(f"已經處理過: {rel}")
            pending = rel not in self._decided
            size = src.stat().st_size
            trash_rel = self._move_to_trash(rel, src)
            self._db.execute(
                "INSERT OR REPLACE INTO decisions (path, decision, trash_path, size, seq, at, kept_seq)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rel, TRASH, trash_rel, size, self._next_seq(), time.time(), row[1] if row else None),
            )
            self._db.commit()
            self._decided.add(rel)
            return {"path": rel, "decision": TRASH, "trash_path": trash_rel, "pending": pending}

    def _volumes(self, rel: str) -> list[str]:
        """壓縮檔的所有分卷。清單上只看得到第 1 卷,只刪它的話,其他卷會留下來又看不到。"""
        folder, name = folder_of(rel), PurePosixPath(rel).name
        stem, ext = os.path.splitext(name)
        if m := re.fullmatch(r"(.+\.part)0*1\.rar", name, re.I):
            others = re.escape(m[1]) + r"\d+\.rar"
        elif ext.lower() == ".rar":
            others = re.escape(stem) + r"\.[r-z]\d\d"
        elif ext.lower() == ".zip":
            others = re.escape(stem) + r"\.z\d\d"
        else:
            return [rel]
        names = sorted(n for n in os.listdir(self.root / folder) if n != name and re.fullmatch(others, n, re.I))
        return [rel, *(f"{folder}/{n}" if folder else n for n in names)]

    def trash_archive(self, rel: str) -> dict:
        """壓縮檔和它的所有分卷移到垃圾桶,共用一個 seq,undo 會一起撤回。"""
        with self._lock:
            if self.archive_path(rel) != self.root / rel:
                raise SwipeError(f"是符號連結,沒有刪除: {rel}")
            rels, seq, first, size = self._volumes(rel), self._next_seq(), None, 0
            for r in rels:  # 先全部檢查過才開始搬,不要只搬走一部分
                if self._abs(r) != self.root / r or not (self.root / r).is_file():
                    raise SwipeError(f"不是一般檔案,沒有刪除: {r}")
                if self._db.execute("SELECT 1 FROM decisions WHERE path = ?", (r,)).fetchone():
                    raise SwipeError(f"同一個位置還有刪除或搬移的紀錄: {r}")
            for n, r in enumerate(rels):
                try:
                    size = (self.root / r).stat().st_size
                    trash_rel = self._move_to_trash(r, self.root / r)
                except OSError as e:
                    raise SwipeError(f"只移走了 {n} 個分卷: {e}" if n else str(e)) from e
                self._db.execute("INSERT INTO decisions (path, decision, trash_path, size, seq, at)"
                                 " VALUES (?, ?, ?, ?, ?, ?)", (r, TRASH, trash_rel, size, seq, time.time()))
                self._db.commit()
                self._decided.add(r)
                self._forget({r})
                first = first or trash_rel
            return {"path": rel, "decision": TRASH, "trash_path": first, "pending": False, "count": len(rels)}

    def _batches(self, rels: list[str], one: Callable[[str], int], finish: Callable[[], None]) -> Iterator[dict]:
        """拿著鎖一次做一批,每做完一批 yield 一次結果。one 處理一個,回傳釋放的位元組;
        finish 在每一批的最後把做完的記下來,中途當機時,最多只有一批沒有記到。"""
        i = 0
        while i < len(rels):
            r = {"done": 0, "count": 0, "freed": 0, "failed": []}
            end = time.monotonic() + BATCH_SECONDS
            with self._lock:
                try:
                    for rel in rels[i:i + BATCH]:
                        r["done"] += 1
                        try:
                            r["freed"] += one(rel)
                            r["count"] += 1
                        except (OSError, SwipeError) as e:
                            r["failed"].append(f"{rel}: {e}")
                        if time.monotonic() > end:
                            break
                finally:
                    finish()
            i += r["done"]
            yield r

    def trash_many(self, rels: list[str], check: Callable[[str], None] | None = None) -> Iterator[dict]:
        """分批移走很多檔案,不管有沒有處理過,也不限圖片和影片。同一批共用一個 seq,undo 會整批撤回。
        check 在搬走每個檔案之前呼叫,不能刪就丟出 SwipeError。"""
        with self._lock:
            seq = self._bulk_seq = self._next_seq()
        gone: set[str] = set()

        def one(rel: str) -> int:
            src = self._abs(rel)
            if src != self.root / rel or not src.is_file():
                raise SwipeError("不是一般檔案,或是符號連結")
            if check:
                check(rel)
            row = self._db.execute("SELECT decision, seq FROM decisions WHERE path = ?", (rel,)).fetchone()
            if row and row[0] != KEEP:
                raise SwipeError("同一個位置還有刪除或搬移的紀錄")
            size = src.stat().st_size
            trash_rel = self._move_to_trash(rel, src)
            self._db.execute(
                "INSERT OR REPLACE INTO decisions (path, decision, trash_path, size, seq, at, kept_seq)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rel, TRASH, trash_rel, size, seq, time.time(), row[1] if row else None))
            gone.add(rel)
            return 0

        def finish() -> None:
            self._db.commit()
            self._decided |= gone
            self._forget(gone)
            gone.clear()
        try:
            yield from self._batches(rels, one, finish)
        finally:
            with self._lock:
                self._bulk_seq = None

    def _forget(self, gone: set[str]) -> None:
        """檔案已經不在原位,從清單拿掉。"""
        self._moved += 1
        for name, paths in (("_entries", "_paths"), ("_archives", "_archive_paths")):
            entries = getattr(self, name)
            if any([entries.pop(rel, None) for rel in gone]):
                setattr(self, paths, [p for p in getattr(self, paths) if p in entries])

    # ---------- 拖拉搬移 ----------

    def _free_path(self, rel: str, is_dir: bool = False) -> str:
        """在根目錄裡找一個能用的名字。已經有檔案,或還有刪除、搬移紀錄的位置都不能用,
        不然垃圾桶裡的檔案會回不來。"""
        stem, ext = (rel, "") if is_dir else os.path.splitext(rel)
        cand, n = rel, 1

        def recorded() -> bool:
            if self._db.execute("SELECT 1 FROM decisions WHERE path = ?", (cand,)).fetchone():
                return True
            return is_dir and self._db.execute("SELECT 1 FROM decisions WHERE substr(path, 1, ?) = ?",
                                               (len(cand) + 1, cand + "/")).fetchone() is not None
        while os.path.lexists(self.root / cand) or recorded():
            cand, n = f"{stem} ({n}){ext}", n + 1
        return cand

    def _rename_file(self, src: str, dst: str) -> None:
        self._db.execute("UPDATE decisions SET path = ? WHERE path = ?", (dst, src))
        self._db.execute("UPDATE decisions SET trash_path = ? WHERE trash_path = ? AND decision = ?", (dst, src, MOVE))
        self._db.execute("UPDATE OR REPLACE seen SET path = ? WHERE path = ?", (dst, src))
        if src in self._decided:
            self._decided.remove(src)
            self._decided.add(dst)
        if self._entries.pop(src, None):
            self._paths.pop(bisect.bisect_left(self._paths, src))
        self._add(dst)

    def _rename_folder(self, src: str, dst: str) -> None:
        """資料夾已經從 src 搬到 dst,把記憶體和資料庫裡的路徑一起改掉。"""
        def new(p: str) -> str | None:
            return dst + p[len(src):] if p.startswith(src + "/") else None
        for col, where in (("path", ""), ("trash_path", f" WHERE decision = '{MOVE}'")):
            rows = [(new(p), p) for (p,) in self._db.execute(f"SELECT {col} FROM decisions{where}") if new(p)]
            self._db.executemany(f"UPDATE decisions SET {col} = ?{where or ' WHERE 1'} AND {col} = ?", rows)
        self._db.executemany("UPDATE OR REPLACE seen SET path = ? WHERE path = ?",
                             [(new(p), p) for (p,) in self._db.execute("SELECT path FROM seen").fetchall() if new(p)])
        self._decided = {new(p) or p for p in self._decided}
        for name, paths in (("_entries", "_paths"), ("_archives", "_archive_paths")):
            old = getattr(self, name)
            entries = {}
            for p, e in old.items():
                q = new(p)
                entries[q or p] = replace(e, path=q) if q else e
            setattr(self, name, entries)
            setattr(self, paths, sorted(entries))
        self._moved += 1

    def move_many(self, files: list[str], folders: list[str], target: str, settle: bool = False) -> dict:
        """把圖片、影片和整個資料夾搬到 target。settle:搬走的檔案算處理完(整理模式),
        標成保留;不然維持原本的狀態。資料夾裡的檔案一律維持原本的狀態。undo 會整批撤回。"""
        with self._lock:
            target = self._folder(target)
            if (self.root / target).resolve() != self.root / target:
                raise SwipeError("目標資料夾是符號連結")
            folders = sorted(set(folders))
            # 上層資料夾也有選到的,會跟著一起走
            folders = [f for f in folders if not any(in_folder(f, g) for g in folders if g and g != f)]
            files = [f for f in dict.fromkeys(files) if not any(in_folder(f, g) for g in folders if g)]
            seq, moved, failed = self._next_seq(), {"files": [], "folders": []}, []
            for kind, rel in [*(("folders", f) for f in folders), *(("files", f) for f in files)]:
                try:
                    dst = self._move_one(rel, target, seq, kind == "folders", settle)
                    if dst:
                        moved[kind].append([rel, dst])
                except (OSError, SwipeError) as e:
                    failed.append(f"{rel}: {e}")
            return {**moved, "failed": failed}

    def _move_one(self, rel: str, target: str, seq: int, is_dir: bool, settle: bool) -> str | None:
        src = self._abs(rel)
        if src != self.root / rel:
            raise SwipeError("是符號連結")
        if is_dir:
            if not src.is_dir() or skipped(src.name):
                raise SwipeError("找不到資料夾")
            if target == rel or in_folder(target, rel):
                raise SwipeError("不能搬到自己裡面")
        elif not src.is_file() or not self.present(rel):
            raise SwipeError("找不到圖片或影片")
        if folder_of(rel) == target:
            return None
        dst = self._free_path(f"{target}/{src.name}" if target else src.name, is_dir)
        (self.root / dst).parent.mkdir(parents=True, exist_ok=True)
        if is_dir:
            os.rename(src, self.root / dst)  # 只改路徑,不複製;不同磁碟區會失敗,不會搬到一半
        else:
            shutil.move(str(src), str(self.root / dst))
        (self._rename_folder if is_dir else self._rename_file)(rel, dst)
        self._db.execute("INSERT INTO moves VALUES (?, ?, ?)", (seq, rel, dst))
        if settle and not is_dir and dst not in self._decided:
            self._db.execute("INSERT INTO decisions (path, decision, size, seq, at) VALUES (?, ?, ?, ?, ?)",
                             (dst, KEEP, self._entries[dst].size, seq, time.time()))
            self._decided.add(dst)
        self._db.commit()
        return dst

    def _undo_moves(self, seq: int) -> dict:
        rows = self._db.execute("SELECT rowid, src, dst FROM moves WHERE seq = ? ORDER BY rowid DESC", (seq,)).fetchall()
        back, failed = [], []
        for rowid, src, dst in rows:
            try:
                a, b = self._abs(dst), self._abs(src)
                if not a.exists():  # 永遠撤不回來了,留著紀錄會擋住更早的還原
                    self._db.execute("DELETE FROM moves WHERE rowid = ?", (rowid,))
                    self._db.commit()
                    raise SwipeError(f"搬過去的檔案不見了: {dst}")
                if os.path.lexists(b):
                    raise SwipeError(f"原位置已經有檔案,沒有覆蓋: {src}")
                b.parent.mkdir(parents=True, exist_ok=True)
                is_dir = a.is_dir()
                if is_dir:
                    os.rename(a, b)
                else:
                    shutil.move(str(a), str(b))
                if self._db.execute("DELETE FROM decisions WHERE path = ? AND seq = ? AND decision = ?",
                                    (dst, seq, KEEP)).rowcount:  # 搬移時才標成保留的
                    self._decided.discard(dst)
                (self._rename_folder if is_dir else self._rename_file)(dst, src)
                self._db.execute("DELETE FROM moves WHERE rowid = ?", (rowid,))
                self._db.commit()
                back.append([dst, src])
            except (OSError, SwipeError) as e:
                failed.append(str(e))
        return {"undone": MOVE, "batch": len(back), "failed": failed, "moved": back}

    def _folder_files(self, folder: str) -> tuple[str, list[str]]:
        """folder 裡所有看得到的檔案,包含圖片、影片以外的。隱藏檔和系統檔不算。"""
        folder = self._folder(folder)
        p = self.root / folder
        if not folder:
            raise SwipeError("不能移除最上層的資料夾")
        if not p.is_dir() or p.resolve() != p:
            raise SwipeError(f"找不到資料夾: {folder}")
        files = []
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = sorted(d for d in dirnames if not skipped(d))
            base = Path(dirpath).relative_to(self.root).as_posix()
            files += [f"{base}/{n}" for n in sorted(filenames) if not skipped(n)]
        return folder, files

    def folder_info(self, folder: str) -> dict:
        """移除資料夾之前,讓使用者知道裡面有什麼。"""
        folder, files = self._folder_files(folder)
        info = {"path": folder, "files": len(files), "image": 0, "video": 0, "archive": 0, "other": 0,
                "kept": 0, "bytes": 0}
        with self._lock:
            kept = {r[0] for r in self._db.execute("SELECT path FROM decisions WHERE decision = ?", (KEEP,))}
            for rel in files:
                e = self._entries.get(rel) or self._archives.get(rel)
                kind = media_kind(rel) or ("archive" if archive_kind(rel) else "other")
                info[kind] += 1
                info["kept"] += rel in kept
                try:
                    info["bytes"] += e.size if e else (self.root / rel).lstat().st_size
                except OSError:
                    pass
        return info

    def trash_folder(self, folder: str, expect: int) -> tuple[int, Iterator[dict]]:
        """整個資料夾(含子資料夾)移到垃圾桶。expect 是使用者確認時看到的檔案數。回傳總數和分批的步驟。"""
        folder, files = self._folder_files(folder)
        if len(files) != expect:
            raise SwipeError("資料夾的內容已經改變，請再確認一次")

        def steps() -> Iterator[dict]:
            yield from self.trash_many(files)
            with self._lock:
                for dirpath, _, _ in os.walk(self.root / folder, topdown=False):
                    try:
                        os.rmdir(dirpath)  # 只會移除空的資料夾
                    except OSError:
                        pass
                left = (self.root / folder).exists()
            yield {"left": left}
        return len(files), steps()

    def _move_to_trash(self, rel: str, src: Path) -> str:
        trash_rel = self._free_name(self.trash_root, rel)
        dst = self.trash_root / trash_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return trash_rel

    def _pending(self, folder: str) -> list[str]:
        return [r for r in self._in_folder(folder.strip("/"), self._paths) if r not in self._decided]

    def keep_all(self, folder: str) -> int:
        """folder(含子資料夾)裡還沒決定的檔案全部保留。同一批共用一個 seq,undo 會整批撤回。"""
        with self._lock:
            pending, seq, now = self._pending(folder), self._next_seq(), time.time()
            self._db.executemany("INSERT INTO decisions (path, decision, size, seq, at) VALUES (?, ?, ?, ?, ?)",
                                 [(r, KEEP, self._entries[r].size, seq, now) for r in pending])
            self._db.commit()
            self._decided.update(pending)
            return len(pending)

    def trash_all(self, folder: str) -> tuple[int, Iterator[dict]]:
        """folder(含子資料夾)裡還沒決定的檔案全部刪除。回傳總數和分批的步驟。"""
        with self._lock:
            pending = self._pending(folder)

        def check(rel: str) -> None:
            if rel in self._decided:  # 刪到一半時,有人先標成保留
                raise SwipeError("已經處理過,沒有刪除")
        return len(pending), self.trash_many(pending, check)

    def _revert(self, rel: str, decision: str, trash_rel: str | None) -> None:
        if decision == TRASH:
            src = self._abs(trash_rel, trash=True)
            dst = self._abs(rel)
            if not src.is_file():
                raise SwipeError(f"垃圾桶裡找不到: {trash_rel}")
            if dst.exists():
                raise SwipeError(f"原位置已經有檔案,沒有覆蓋: {rel}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            self._prune_trash_dirs(src.parent)
        elif decision == MOVE:
            src = self._abs(trash_rel)
            dst = self._abs(rel)
            if not src.is_file():
                raise SwipeError(f"搬過去的檔案不見了: {trash_rel}")
            if dst.exists():
                raise SwipeError(f"原位置已經有檔案,沒有覆蓋: {rel}")
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            self._decided.discard(trash_rel)
            if self._entries.pop(trash_rel, None):
                self._paths.remove(trash_rel)
        kept = self._db.execute("SELECT kept_seq FROM decisions WHERE path = ?", (rel,)).fetchone()
        if decision == TRASH and kept and kept[0] is not None:
            self._db.execute("UPDATE decisions SET decision = ?, trash_path = NULL, seq = ?, kept_seq = NULL"
                             " WHERE path = ?", (KEEP, kept[0], rel))
        else:
            self._db.execute("DELETE FROM decisions WHERE path = ?", (rel,))
            # 從別處搬來的檔案,還原後仍然算處理過
            if not self._db.execute("SELECT 1 FROM decisions WHERE decision = ? AND trash_path = ?",
                                    (MOVE, rel)).fetchone():
                self._decided.discard(rel)
        self._db.commit()
        self._add(rel)

    def undo(self) -> dict | None:
        """撤回最後一個決定(保留或刪除都算),回傳那個檔案;整批的會整批撤回。"""
        with self._lock:
            if self._bulk_seq is not None and self._last_seq() <= self._bulk_seq:
                raise SwipeError("正在刪除檔案，請等它完成，或先按停止")
            seq = self._db.execute("SELECT MAX(seq) FROM moves").fetchone()[0]
            if seq is not None and seq == self._next_seq() - 1:
                return self._undo_moves(seq)
            rows = self._db.execute(
                "SELECT path, decision, trash_path FROM decisions"
                " WHERE seq = (SELECT MAX(seq) FROM decisions)"
            ).fetchall()
            if not rows:
                return None
            if len(rows) > 1:
                failed = []
                for rel, decision, trash_rel in rows:
                    try:
                        self._revert(rel, decision, trash_rel)
                    except SwipeError as e:
                        failed.append(str(e))
                return {"undone": rows[0][1], "batch": len(rows) - len(failed), "failed": failed}
            rel, decision, trash_rel = rows[0]
            self._revert(rel, decision, trash_rel)
            e = self._entries.get(rel) or self._archives.get(rel)
            now = self._db.execute("SELECT decision FROM decisions WHERE path = ?", (rel,)).fetchone()
            return {"undone": decision, **(e.as_dict() if e else {"path": rel}),
                    "decision": now[0] if now else None, "pending": rel not in self._decided}

    def trash_items(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT path, trash_path, size, at FROM decisions WHERE decision = ? ORDER BY seq DESC",
                (TRASH,),
            ).fetchall()
            return [
                {"path": p, "trash_path": t, "size": s, "at": at,
                 "kind": media_kind(p) or ("archive" if archive_kind(p) else None)}
                for p, t, s, at in rows
            ]

    def restore(self, rel: str) -> dict:
        with self._lock:
            row = self._db.execute(
                "SELECT trash_path FROM decisions WHERE path = ? AND decision = ?", (rel, TRASH)
            ).fetchone()
            if row is None:
                raise SwipeError(f"不在垃圾桶裡: {rel}")
            self._revert(rel, TRASH, row[0])
            return {"path": rel}

    def restore_all(self) -> dict:
        restored, failed = 0, []
        for item in self.trash_items():
            try:
                self.restore(item["path"])
                restored += 1
            except SwipeError as e:
                failed.append(str(e))
        return {"restored": restored, "failed": failed}

    def reset_kept(self, folder: str = "") -> int:
        """把「保留」清掉,讓那些檔案重新出現在佇列裡。"""
        folder = folder.strip("/")
        with self._lock:
            rows = [r[0] for r in self._db.execute(
                "SELECT path FROM decisions WHERE decision = ?", (KEEP,)
            ) if in_folder(r[0], folder)]
            self._db.executemany("DELETE FROM decisions WHERE path = ?", [(r,) for r in rows])
            self._db.commit()
            self._decided.difference_update(rows)
            return len(rows)

    def purge(self) -> tuple[int, Iterator[dict]]:
        """永久刪除現在垃圾桶裡的檔案。這一步不能還原。回傳總數和分批的步驟。"""
        with self._lock:
            items = {p: (t, seq) for p, t, seq in self._db.execute(
                "SELECT path, trash_path, seq FROM decisions WHERE decision = ? ORDER BY seq DESC", (TRASH,))}
        gone: set[str] = set()

        def one(rel: str) -> int:
            if self._db.execute("SELECT trash_path, seq FROM decisions WHERE path = ? AND decision = ?",
                                (rel, TRASH)).fetchone() != items[rel]:
                raise SwipeError("已經還原,沒有刪除")
            p = self._abs(items[rel][0], trash=True)
            size = 0
            if p.exists():
                size = p.stat().st_size
                p.unlink()
            self._prune_trash_dirs(p.parent)
            self._db.execute("DELETE FROM decisions WHERE path = ?", (rel,))
            gone.add(rel)
            # 搬過來之後又刪掉的:檔案已經不在,那次搬移也不能再撤回,不然還原會一直卡在它
            for (old,) in self._db.execute("SELECT path FROM decisions WHERE decision = ? AND trash_path = ?",
                                           (MOVE, rel)).fetchall():
                self._db.execute("DELETE FROM decisions WHERE path = ?", (old,))
                gone.add(old)
            return size

        def finish() -> None:
            self._db.commit()
            self._decided -= gone
            self._forget(gone)
            gone.clear()
        return len(items), self._batches(list(items), one, finish)

    def _prune_trash_dirs(self, d: Path) -> None:
        while d != self.trash_root and self.trash_root in d.parents:
            try:
                d.rmdir()
            except OSError:
                return
            d = d.parent
