"""讀取壓縮檔裡的圖片,只能看,不改原檔。

安全:不讓解壓工具寫檔。內容一律從 stdout 讀出來,存成我們自己取的檔名(編號),
所以壓縮檔裡的 ../ 路徑和符號連結都沒有作用。外部工具在 bwrap 沙箱裡執行(有的話),
並限制記憶體、CPU 時間和輸出大小。

速度:ZIP 和非固實的檔案只取要看的那一張。固實壓縮檔不能跳著讀,只從頭解一次,
邊解邊給,全部放進快取。
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .core import SwipeError, archive_kind, media_kind

GB = 1 << 30
MAX_ENTRIES = 50_000
MAX_LISTING = 64 << 20          # 工具列出的文字
MAX_IMAGE = 256 << 20           # 單張圖片解開後的大小
MAX_SOLID = int(float(os.environ.get("SWIPE_ARCHIVE_MAX_GB", 4)) * GB)      # 固實壓縮檔解開後的總大小
MAX_CACHE = int(float(os.environ.get("SWIPE_ARCHIVE_CACHE_GB", 8)) * GB)
LIST_SECONDS, EXTRACT_SECONDS = 60, 900
CHUNK = 1 << 20
# 7-Zip 會看內容猜格式。限定 7z,改名成 .7z 的其他格式就不會交給別的解析器
ONLY_7Z = ["-t7z"]

_tools = threading.Semaphore(int(os.environ.get("SWIPE_ARCHIVE_JOBS", 2)))


class ArchiveError(SwipeError):
    pass


@dataclass(frozen=True)
class Item:
    name: str
    size: int
    crc: int | None
    encrypted: bool
    ref: int  # ZIP:infolist 的位置;其他:在 Listing.files 裡的位置


@dataclass(frozen=True)
class Listing:
    key: str
    mtime: float
    files: tuple[Item, ...]   # 所有檔案,照壓縮檔裡的順序
    images: tuple[Item, ...]  # 圖片,照檔名排序,網頁用這裡的位置當編號
    solid: bool


# ---------- 執行外部工具 ----------

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin"


def _which(name: str) -> str | None:
    return shutil.which(name, path=SYSTEM_PATH) or shutil.which(name)


def _sandbox(parent: str) -> list[str]:
    """看不到家目錄和網路,只能讀系統程式和壓縮檔所在的資料夾(分卷檔要讀旁邊的檔案)。"""
    cmd = [_which("bwrap") or "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
           "--setenv", "LC_ALL", "C.UTF-8", "--setenv", "PATH", SYSTEM_PATH, "--ro-bind", "/usr", "/usr"]
    for d in ("/bin", "/lib", "/lib64"):
        cmd += ["--ro-bind-try", d, d]
    return cmd + ["--dev", "/dev", "--ro-bind", parent, "/archive", "--chdir", "/"]


@functools.cache
def sandboxed() -> bool:
    if not _which("bwrap"):
        return False
    try:
        return subprocess.run(_sandbox("/usr") + ["/usr/bin/true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False  # 例如在沒有權限的容器裡


def _command(tool: str, args: list[str], src: Path, names: list[str], seconds: int) -> list[str]:
    exe = _which(tool)
    if not exe:
        raise ArchiveError(f"伺服器沒有安裝 {tool}，不能開啟這種壓縮檔")
    cmd = []
    if limit := _which("prlimit"):
        cmd += [limit, f"--as={4 * GB}", f"--cpu={seconds}", "--fsize=0", "--core=0", "--"]
    target = str(src)
    if sandboxed() and os.path.realpath(exe).startswith("/usr/"):
        cmd += _sandbox(str(src.parent))
        target = f"/archive/{src.name}"
    return cmd + [exe, *args, "--", target, *names]


class _Tool:
    """執行工具並從 stdout 讀資料。逾時或提早離開都會停掉它。"""

    def __init__(self, tool: str, args: list[str], src: Path, names: list[str], seconds: int):
        cmd = _command(tool, args, src, names, seconds)
        _tools.acquire()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, env={**os.environ, "LC_ALL": "C.UTF-8"})
        except OSError as e:
            _tools.release()
            raise ArchiveError(f"無法執行 {tool}") from e
        self.timer = threading.Timer(seconds, self.proc.kill)
        self.timer.daemon = True
        self.timer.start()

    def __enter__(self):
        return self.proc

    def __exit__(self, *_):
        self.timer.cancel()
        self.proc.kill()
        self.proc.stdout.close()
        self.proc.wait()
        _tools.release()


def _tool_for(src: Path) -> str:
    return "unrar" if archive_kind(src.name) == "rar" else "7z"


# ---------- 列出內容 ----------

def _zip_name(info: zipfile.ZipInfo) -> str:
    if info.flag_bits & 0x800:
        return info.filename
    # 沒有標 UTF-8 的舊檔,zipfile 會當成 cp437。檔名只用來顯示,猜錯不影響看圖
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("utf-8", "big5", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return info.filename


def _list_zip(src: Path) -> tuple[list[Item], bool]:
    try:
        with zipfile.ZipFile(src) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as e:
        raise ArchiveError("這個壓縮檔打不開，檔案可能壞了") from e
    return [Item(_zip_name(i), i.file_size, i.CRC, bool(i.flag_bits & 1), n)
            for n, i in enumerate(infos) if not i.is_dir()], False


def _int(text: str | None, base: int = 10) -> int | None:
    try:
        return int(text or "", base)
    except ValueError:
        return None


def _blocks(text: str, sep: str):
    """把「欄位 = 值」的輸出分成一段一段,空行分隔。"""
    cur: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if cur:
                yield cur
            cur = {}
            continue
        k, found, v = line.partition(sep)
        if found:
            cur[k.strip()] = v
    if cur:
        yield cur


def _parse_7z(text: str) -> tuple[list[Item], bool]:
    head, _, body = text.partition("\n----------\n")
    files = []
    for b in _blocks(body, " = "):
        attr = b.get("Attributes", "")
        if "Path" not in b or attr.startswith("D") or b.get("Folder") == "+":
            continue
        files.append(Item(b["Path"], _int(b.get("Size")) or 0, _int(b.get("CRC"), 16),
                          b.get("Encrypted") == "+", len(files)))
    return files, "\nSolid = +" in head


def _parse_rar(text: str) -> tuple[list[Item], bool]:
    files: list[Item] = []
    solid = False
    for b in _blocks(text, ": "):
        if "Details" in b:
            solid = solid or "solid" in b["Details"]
        if b.get("Type") != "File":
            continue
        it = Item(b["Name"], _int(b.get("Size")) or 0, _int(b.get("CRC32"), 16),
                  "encrypted" in b.get("Flags", ""), len(files))
        if files and files[-1].name == it.name:  # 跨分卷的檔案每一卷都會列一次,最後一次的 CRC 才是整個檔案的
            files[-1] = Item(it.name, it.size, it.crc, it.encrypted, len(files) - 1)
        else:
            files.append(it)
    return files, solid


def _list_tool(src: Path) -> tuple[list[Item], bool]:
    tool = _tool_for(src)
    args = ["lt", "-v", "-p-", "-c-"] if tool == "unrar" else ["l", *ONLY_7Z, "-slt", "-sccUTF-8", "-p"]
    with _Tool(tool, args, src, [], LIST_SECONDS) as p:
        raw = p.stdout.read(MAX_LISTING + 1)
        if len(raw) > MAX_LISTING:
            raise ArchiveError("壓縮檔裡的檔案太多")
        code = p.wait()
    files, solid = (_parse_rar if tool == "unrar" else _parse_7z)(raw.decode("utf-8", "replace"))
    if not files and code:
        raise ArchiveError("這個壓縮檔打不開：需要密碼，或檔案壞了")
    return files, solid


def _natural(name: str):
    return [(0, int(s), "") if s.isdecimal() else (1, 0, s) for s in re.split(r"(\d{1,18})", name.lower()) if s]


@functools.lru_cache(maxsize=64)
def _listing(src: Path, size: int, mtime_ns: int) -> Listing:
    files, solid = (_list_zip if archive_kind(src.name) == "zip" else _list_tool)(src)
    if len(files) > MAX_ENTRIES:
        raise ArchiveError("壓縮檔裡的檔案太多")
    images = [f for f in files if media_kind(f.name) == "image"
              and not any(p.startswith((".", "__MACOSX")) for p in PurePosixPath(f.name).parts)]
    images.sort(key=lambda f: _natural(f.name))
    key = hashlib.sha1(f"{src}|{size}|{mtime_ns}".encode()).hexdigest()
    return Listing(key, mtime_ns / 1e9, tuple(files), tuple(images), solid)


def listing(src: Path) -> Listing:
    st = src.stat()
    return _listing(src, st.st_size, st.st_mtime_ns)


# ---------- 取出圖片 ----------

def _save(read, size: int, crc: int | None, out: Path, mtime: float) -> bool:
    """從 read 讀剛好 size 個位元組存檔,大小或 CRC 不對就不留。"""
    tmp = out.with_name(f"{out.name}.{threading.get_ident()}.tmp")
    left, actual = size, 0
    try:
        with tmp.open("wb") as f:
            while left > 0:
                buf = read(min(CHUNK, left))
                if not buf:
                    return False
                actual = zlib.crc32(buf, actual)
                f.write(buf)
                left -= len(buf)
        if crc is not None and crc != actual:
            return False
        os.utime(tmp, (mtime, mtime))  # 清掉快取後重解,預覽圖的快取仍然有效
        tmp.replace(out)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _discard(read, size: int) -> bool:
    while size > 0:
        buf = read(min(CHUNK, size))
        if not buf:
            return False
        size -= len(buf)
    return True


def _extract_zip(src: Path, it: Item, out: Path, mtime: float) -> bool:
    try:
        with zipfile.ZipFile(src) as z, z.open(z.infolist()[it.ref]) as f:
            return _save(f.read, it.size, it.crc, out, mtime)
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, ValueError,
            RuntimeError, NotImplementedError, IndexError):
        return False


def _stream(src: Path, files: list[Item], names: list[str], paths: dict[int, Path], mtime: float, ready=None) -> None:
    """工具把檔案內容依序接在一起輸出,照列出的大小切開。"""
    tool = _tool_for(src)
    args = ["p", "-inul", "-p-"] if tool == "unrar" else ["x", *ONLY_7Z, "-so", "-bso0", "-bsp0", "-spd", "-sccUTF-8", "-p"]
    left = len(paths)
    with _Tool(tool, args, src, names, EXTRACT_SECONDS) as p:
        for f in files:
            if f.encrypted:
                continue
            if out := paths.get(f.ref):
                _save(p.stdout.read, f.size, f.crc, out, mtime)
                left -= 1
                if ready:
                    ready(f.ref)
                if not left:
                    return
            elif not _discard(p.stdout.read, f.size):
                return


class Archives:
    def __init__(self, cache_dir: Path):
        self.dir = cache_dir / "archive"
        self._cond = threading.Condition()
        self._busy: set[tuple[str, int]] = set()        # 正在單張取出
        self._failed: set[tuple[str, int]] = set()      # 解不開的,不要每次都整個重解
        self._solid: dict[str, set[int]] = {}           # 正在整個解開 → 已經處理過的編號

    def _path(self, ls: Listing, it: Item) -> Path:
        return self.dir / ls.key / f"{it.ref}{PurePosixPath(it.name).suffix.lower()}"

    def items(self, src: Path) -> dict:
        ls = listing(src)
        return {
            "items": [{"index": i, "name": f.name, "size": f.size, "encrypted": f.encrypted}
                      for i, f in enumerate(ls.images)],
            "mtime": ls.mtime, "files": len(ls.files),
        }

    def image(self, src: Path, index: int) -> Path:
        ls = listing(src)
        if not 0 <= index < len(ls.images):
            raise ArchiveError("壓縮檔裡沒有這張圖片")
        it = ls.images[index]
        if it.encrypted:
            raise ArchiveError("這張圖片需要密碼")
        if it.size > MAX_IMAGE:
            raise ArchiveError("這張圖片太大")
        out = self._path(ls, it)
        if not out.exists() and (ls.key, it.ref) not in self._failed:
            self._prepare(ls)
            (self._from_solid if ls.solid else self._single)(src, ls, it, out)
        if not out.exists():
            raise ArchiveError("這張圖片解不開")
        os.utime(out.parent)  # 記下最近用過,清快取時先清別的
        return out

    def _single(self, src: Path, ls: Listing, it: Item, out: Path) -> None:
        job = (ls.key, it.ref)
        with self._cond:
            while job in self._busy:
                self._cond.wait()
            if out.exists():
                return
            self._busy.add(job)
        try:
            if archive_kind(src.name) == "zip":
                _extract_zip(src, it, out, ls.mtime)
                return
            # unrar 對沒有資料夾的檔名會連子資料夾裡的同名檔案一起給,所以照順序一起算
            same = [f for f in ls.files if f.name == it.name
                    or ("/" not in it.name and PurePosixPath(f.name).name == it.name and _tool_for(src) == "unrar")]
            _stream(src, same, [it.name], {it.ref: out}, ls.mtime)
        finally:
            with self._cond:
                self._busy.discard(job)
                self._cond.notify_all()

    def _from_solid(self, src: Path, ls: Listing, it: Item, out: Path) -> None:
        with self._cond:
            if ls.key not in self._solid and not out.exists():
                wanted = {f.ref: self._path(ls, f) for f in ls.images if not f.encrypted and f.size <= MAX_IMAGE}
                last = max(wanted)
                if sum(f.size for f in ls.files[: last + 1]) > MAX_SOLID:
                    raise ArchiveError("這個固實壓縮檔解開後太大，不能線上查看")
                self._solid[ls.key] = set()
                threading.Thread(target=self._run_solid, args=(src, ls, wanted), daemon=True).start()
            self._cond.wait_for(lambda: ls.key not in self._solid or it.ref in self._solid[ls.key], EXTRACT_SECONDS)

    def _run_solid(self, src: Path, ls: Listing, wanted: dict[int, Path]) -> None:
        def ready(ref: int) -> None:
            with self._cond:
                self._solid[ls.key].add(ref)
                self._cond.notify_all()
        try:
            _stream(src, list(ls.files), [], wanted, ls.mtime, ready)
        except (OSError, ArchiveError):
            pass
        finally:
            with self._cond:
                self._failed.update((ls.key, r) for r, p in wanted.items() if not p.exists())
                del self._solid[ls.key]
                self._cond.notify_all()

    def _prepare(self, ls: Listing) -> None:
        """建立這個壓縮檔的快取資料夾。每次有新的進來,就把最久沒用的清到上限以下。"""
        d = self.dir / ls.key
        if d.is_dir():
            return
        d.mkdir(parents=True, exist_ok=True)
        with self._cond:
            busy = {ls.key, *self._solid, *(k for k, _ in self._busy)}
        total, old = 0, []
        for p in self.dir.iterdir():
            try:
                size = sum(f.stat().st_size for f in p.iterdir())
                old.append((p.stat().st_mtime, size, p))
            except OSError:
                continue
            total += size
        for used, size, p in sorted(old, key=lambda x: x[0]):
            if total <= MAX_CACHE:
                break
            if p.name not in busy and time.time() - used > 60:
                shutil.rmtree(p, ignore_errors=True)
                total -= size
