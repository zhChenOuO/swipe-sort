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
        self._db.commit()
        self._moved = 0  # 掃描到一半有東西搬走時,掃描結果是舊的,要重來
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

    def _entry(self, rel: str, p: Path) -> Entry | None:
        kind = media_kind(p.name) or ("archive" if archive_kind(p.name) else None)
        if kind is None:
            return None
        try:
            st = p.stat()
        except OSError:
            return None
        return Entry(rel, kind, st.st_size, st.st_mtime)

    def scan(self) -> int:
        self.scanning = True
        try:
            return self._scan()
        finally:
            self.scanning = False

    def _scan(self) -> int:
        while (n := self._scan_once()) is None:
            pass
        return n

    def _scan_once(self) -> int | None:
        moved = self._moved
        entries: dict[str, Entry] = {}
        archives: dict[str, Entry] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not skipped(d))
            reldir = os.path.relpath(dirpath, self.root)
            for name in filenames:
                if skipped(name):
                    continue
                rel = name if reldir == "." else f"{reldir}/{name}".replace(os.sep, "/")
                e = self._entry(rel, Path(dirpath) / name)
                if e:
                    (archives if e.kind == "archive" else entries)[rel] = e
        with self._lock:
            if moved != self._moved:
                return None
            self._entries = entries
            self._paths = sorted(entries)
            self._archives = archives
            self._archive_paths = sorted(archives)
            self.scanned_at = time.time()
        return len(entries)

    def _add(self, rel: str) -> None:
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
            }

    # ---------- 決定 / 還原 ----------

    def _next_seq(self) -> int:
        return self._db.execute("SELECT MAX((SELECT COALESCE(MAX(seq), 0) FROM decisions),"
                                " (SELECT COALESCE(MAX(seq), 0) FROM moves)) + 1").fetchone()[0]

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

    def trash_many(self, rels: list[str]) -> dict:
        """一次移走很多檔案,不管有沒有處理過,也不限圖片和影片。同一批共用一個 seq,undo 會整批撤回。"""
        with self._lock:
            seq, now, done, failed = self._next_seq(), time.time(), set(), []
            try:
                for rel in rels:
                    try:
                        src = self._abs(rel)
                        if src != self.root / rel or not src.is_file():
                            raise SwipeError("不是一般檔案,或是符號連結")
                        row = self._db.execute("SELECT decision, seq FROM decisions WHERE path = ?", (rel,)).fetchone()
                        if row and row[0] != KEEP:
                            raise SwipeError("同一個位置還有刪除或搬移的紀錄")
                        size = src.stat().st_size
                        trash_rel = self._move_to_trash(rel, src)
                    except (OSError, SwipeError) as e:
                        failed.append(f"{rel}: {e}")
                        continue
                    self._db.execute(
                        "INSERT OR REPLACE INTO decisions (path, decision, trash_path, size, seq, at, kept_seq)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (rel, TRASH, trash_rel, size, seq, now, row[1] if row else None))
                    done.add(rel)
                    if len(done) % 100 == 0:  # 中途當機時,最多只有一小批沒有記到
                        self._db.commit()
            finally:
                self._db.commit()
                self._decided |= done
                for rel in done:
                    self._entries.pop(rel, None)
                    self._archives.pop(rel, None)
                self._paths = sorted(self._entries)
                self._archive_paths = sorted(self._archives)
            return {"count": len(done), "failed": failed}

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
        if src in self._decided:
            self._decided.remove(src)
            self._decided.add(dst)
        if self._entries.pop(src, None):
            self._paths.pop(bisect.bisect_left(self._paths, src))
        self._add(dst)
        self._moved += 1

    def _rename_folder(self, src: str, dst: str) -> None:
        """資料夾已經從 src 搬到 dst,把記憶體和資料庫裡的路徑一起改掉。"""
        def new(p: str) -> str | None:
            return dst + p[len(src):] if p.startswith(src + "/") else None
        for col, where in (("path", ""), ("trash_path", f" WHERE decision = '{MOVE}'")):
            rows = [(new(p), p) for (p,) in self._db.execute(f"SELECT {col} FROM decisions{where}") if new(p)]
            self._db.executemany(f"UPDATE decisions SET {col} = ?{where or ' WHERE 1'} AND {col} = ?", rows)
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

    def trash_folder(self, folder: str, expect: int) -> dict:
        """整個資料夾(含子資料夾)移到垃圾桶。expect 是使用者確認時看到的檔案數。"""
        with self._lock:
            folder, files = self._folder_files(folder)
            if len(files) != expect:
                raise SwipeError("資料夾的內容已經改變，請再確認一次")
            r = self.trash_many(files)
            for dirpath, _, _ in os.walk(self.root / folder, topdown=False):
                try:
                    os.rmdir(dirpath)  # 只會移除空的資料夾
                except OSError:
                    pass
            return {**r, "left": (self.root / folder).exists()}

    def _move_to_trash(self, rel: str, src: Path) -> str:
        trash_rel = self._free_name(self.trash_root, rel)
        dst = self.trash_root / trash_rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return trash_rel

    def decide_all(self, folder: str, decision: str) -> dict:
        """folder(含子資料夾)裡還沒決定的檔案全部保留或全部刪除。
        同一批共用一個 seq,undo 會整批撤回。"""
        if decision not in (KEEP, TRASH):
            raise SwipeError(f"未知的決定: {decision!r}")
        folder = folder.strip("/")
        with self._lock:
            start = bisect.bisect_left(self._paths, folder + "/") if folder else 0
            pending = []
            for rel in self._paths[start:]:
                if not in_folder(rel, folder):
                    break
                if rel not in self._decided:
                    pending.append(rel)
            seq, now = self._next_seq(), time.time()
            done, failed = [], []
            try:
                for rel in pending:
                    trash_rel = None
                    if decision == TRASH:
                        try:
                            trash_rel = self._move_to_trash(rel, self.file_path(rel))
                        except (OSError, SwipeError) as e:
                            failed.append(f"{rel}: {e}")
                            continue
                    done.append((rel, decision, trash_rel, self._entries[rel].size, seq, now))
            finally:
                # 搬到一半出錯也要把已經搬走的記下來,不然 undo 找不回來
                self._db.executemany(
                    "INSERT INTO decisions (path, decision, trash_path, size, seq, at) VALUES (?, ?, ?, ?, ?, ?)",
                    done,
                )
                self._db.commit()
                self._decided.update(r[0] for r in done)
            return {"count": len(done), "failed": failed}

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
            e = self._entries.get(rel)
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

    def purge(self) -> dict:
        """永久刪除垃圾桶裡的檔案。這一步不能還原。"""
        with self._lock:
            deleted, freed, failed = 0, 0, []
            for item in self.trash_items():
                try:
                    p = self._abs(item["trash_path"], trash=True)
                    if p.exists():
                        freed += p.stat().st_size
                        p.unlink()
                    self._prune_trash_dirs(p.parent)
                except (OSError, SwipeError) as e:
                    failed.append(f"{item['path']}: {e}")
                    continue
                self._db.execute("DELETE FROM decisions WHERE path = ?", (item["path"],))
                self._decided.discard(item["path"])
                self._entries.pop(item["path"], None)
                # 搬過來之後又刪掉的:檔案已經不在,那次搬移也不能再撤回,不然還原會一直卡在它
                for (old,) in self._db.execute("SELECT path FROM decisions WHERE decision = ? AND trash_path = ?",
                                               (MOVE, item["path"])).fetchall():
                    self._db.execute("DELETE FROM decisions WHERE path = ?", (old,))
                    self._decided.discard(old)
                    self._entries.pop(old, None)
                deleted += 1
            self._db.commit()
            self._paths = sorted(self._entries)
            return {"deleted": deleted, "freed": freed, "failed": failed}

    def _prune_trash_dirs(self, d: Path) -> None:
        while d != self.trash_root and self.trash_root in d.parents:
            try:
                d.rmdir()
            except OSError:
                return
            d = d.parent
