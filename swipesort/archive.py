"""讀取壓縮檔裡的圖片和影片,只能看,不改原檔。

安全:不讓解壓工具寫檔。內容一律從 stdout 讀出來,存成我們自己取的檔名(編號),
所以壓縮檔裡的 ../ 路徑和符號連結都沒有作用。外部工具在 bwrap 沙箱裡執行(有的話),
並限制記憶體、CPU 時間和輸出大小。

速度:ZIP 和非固實的檔案只取要看的那一張。固實壓縮檔不能跳著讀,只從頭解一次,
邊解邊給,放進快取。影片很大,有人要看才解。

密碼:照清單一個一個試,最近成功過的先試。密碼從 stdin 交給工具,不放在命令列上,
其他使用者用 ps 才看不到。
"""

from __future__ import annotations

import functools
import hashlib
import json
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

from . import sandbox
from .auth import _write_json
from .core import SwipeError, archive_kind, media_kind
from .jobs import Cancelled

GB = 1 << 30
MAX_ENTRIES = 50_000
MAX_LISTING = 64 << 20          # 工具列出的文字
MAX_IMAGE = 256 << 20           # 單張圖片解開後的大小
MAX_SOLID = int(float(os.environ.get("SWIPE_ARCHIVE_MAX_GB", 8)) * GB)      # 固實壓縮檔要從頭解開多少
MAX_CACHE = int(float(os.environ.get("SWIPE_ARCHIVE_CACHE_GB", 8)) * GB)
LIST_SECONDS, EXTRACT_SECONDS = 60, 900
TRY_SECONDS = 60                # 試完整份密碼清單的時間上限
MAX_PASSWORDS, MAX_PASSWORD_LEN = 200, 127
CHUNK = 1 << 20
CLEAN_AT = 32 << 20             # 要取出這麼大的檔案時,一定先檢查快取上限
# 7-Zip 會看內容猜格式。限定 7z,改名成 .7z 的其他格式就不會交給別的解析器
TYPE_ARGS = {"7z": ["-t7z"], "zip": ["-tzip"]}

_tools = threading.Semaphore(int(os.environ.get("SWIPE_ARCHIVE_JOBS", 2)))


def _never() -> bool:
    return False


class ArchiveError(SwipeError):
    pass


class NeedPassword(ArchiveError):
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
    media: tuple[Item, ...]   # 圖片和影片,照檔名排序,網頁用這裡的位置當編號
    solid: bool
    password: str | None = None
    python_zip: bool = False  # 用 Python 內建的 zipfile 讀

    def locked(self, f: Item) -> bool:
        return f.encrypted and self.password is None


# ---------- 執行外部工具 ----------

def _command(tool: str, args: list[str], src: Path, names: list[str], seconds: int) -> list[str]:
    exe = sandbox.which(tool)
    if not exe:
        raise ArchiveError(f"伺服器沒有安裝 {tool}，不能開啟這種壓縮檔")
    cmd = sandbox.limits(**{"as": 4 * GB, "cpu": seconds, "fsize": 0})
    target = str(src)
    if sandbox.usable(exe):
        # 整個資料夾都給它讀,因為分卷檔要讀旁邊的檔案
        cmd += sandbox.wrap([("--ro-bind", str(src.parent), "/archive")])
        target = f"/archive/{src.name}"
    return cmd + [exe, *args, "--", target, *names]


class _Tool:
    """執行工具並從 stdout 讀資料。逾時或提早離開都會停掉它。"""

    def __init__(self, tool: str, args: list[str], src: Path, names: list[str], seconds: int,
                 password: str | None = None, stderr: int = subprocess.DEVNULL):
        cmd = _command(tool, args, src, names, seconds)
        _tools.acquire()
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                         env={**os.environ, "LC_ALL": "C.UTF-8"})
        except OSError as e:
            _tools.release()
            raise ArchiveError(f"無法執行 {tool}") from e
        self.timer = threading.Timer(seconds, self.proc.kill)
        self.timer.daemon = True
        self.timer.start()
        try:
            with self.proc.stdin as f:
                if password is not None:
                    f.write(password.encode() + b"\n")
        except OSError:
            pass  # 工具沒讀密碼就結束了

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


def _args(src: Path, action: str, password: str | None) -> list[str]:
    """有密碼時讓工具從 stdin 讀;沒有時明確說沒有,工具才不會停下來等。"""
    if _tool_for(src) == "unrar":
        return {"list": ["lt", "-v", "-c-"], "read": ["p", "-inul"], "test": ["t", "-inul"]}[action] + [
            "-p-" if password is None else "-p"]
    quiet = ["-bso0", "-bsp0", "-spd", "-sccUTF-8"]
    return {"list": ["l", "-slt", "-sccUTF-8"], "read": ["x", "-so", *quiet], "test": ["t", *quiet]}[action] + [
        *TYPE_ARGS[archive_kind(src.name)], *(["-p"] if password is None else [])]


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


def _list_tool(src: Path, password: str | None = None) -> tuple[list[Item], bool]:
    tool = _tool_for(src)
    with _Tool(tool, _args(src, "list", password), src, [], LIST_SECONDS, password, subprocess.STDOUT) as p:
        raw = p.stdout.read(MAX_LISTING + 1)
        if len(raw) > MAX_LISTING:
            raise ArchiveError("壓縮檔裡的檔案太多")
        code = p.wait()
    text = raw.decode("utf-8", "replace")
    files, solid = (_parse_rar if tool == "unrar" else _parse_7z)(text)
    if not files and code:
        if "Incorrect password for" in text or "Cannot open encrypted archive" in text:
            raise NeedPassword("這個壓縮檔需要密碼，密碼清單裡沒有符合的")
        raise ArchiveError("這個壓縮檔打不開，檔案可能壞了")
    return files, solid


# ---------- 密碼 ----------

_recent: list[str] = []  # 最近成功的密碼,同一批壓縮檔常常用同一個


def _order(passwords: tuple[str, ...]) -> list[str]:
    first = [p for p in _recent if p in passwords]
    return first + [p for p in passwords if p not in first]


def _worked(password: str) -> None:
    _recent[:] = [password, *(p for p in _recent if p != password)][:20]


def _find_password(src: Path, files: list[Item], solid: bool, passwords: tuple[str, ...]) -> str | None:
    """拿一個加密的檔案來試。固實的要從頭解,所以挑最前面的;其他的挑最小的。"""
    locked = [f for f in files if f.encrypted and f.size > 0]
    if not locked:
        return None
    probe = locked[0] if solid else min(locked, key=lambda f: f.size)
    end = time.monotonic() + TRY_SECONDS
    for pw in _order(passwords):
        left = int(end - time.monotonic())
        if left <= 0:
            break
        with _Tool(_tool_for(src), _args(src, "test", pw), src, [probe.name], left, pw) as p:
            p.stdout.read(MAX_LISTING)
            if p.wait() == 0:
                _worked(pw)
                return pw
    return None


def _open(src: Path, passwords: tuple[str, ...]) -> tuple[list[Item], bool, str | None, bool]:
    if archive_kind(src.name) == "zip":
        files, solid = _list_zip(src)
        # 內建的 zipfile 解密很慢,也不支援 AES,有加密的改用 7z
        if not passwords or not any(f.encrypted for f in files) or not sandbox.which("7z"):
            return files, solid, None, True
    try:
        files, solid = _list_tool(src)
    except NeedPassword:
        end = time.monotonic() + TRY_SECONDS
        for pw in _order(passwords):
            if time.monotonic() > end:
                break
            try:
                files, solid = _list_tool(src, pw)
            except ArchiveError:
                continue
            _worked(pw)
            return files, solid, pw, False
        raise
    return files, solid, _find_password(src, files, solid, passwords), False


class Passwords:
    """密碼清單。要拿來解壓,所以只能存原文;檔案權限是 600。"""

    def __init__(self, data_dir: Path):
        self.path = data_dir / "archive-passwords.json"
        try:
            self.items = tuple(json.loads(self.path.read_text("utf-8")))
        except FileNotFoundError:
            self.items = ()

    def set(self, items) -> None:
        if not isinstance(items, list) or not all(isinstance(p, str) for p in items):
            raise ArchiveError("密碼清單的格式不對")
        items = list(dict.fromkeys(p for p in items if p))
        if len(items) > MAX_PASSWORDS:
            raise ArchiveError(f"密碼最多 {MAX_PASSWORDS} 個")
        if any(len(p) > MAX_PASSWORD_LEN or not p.isprintable() for p in items):
            raise ArchiveError(f"每個密碼最多 {MAX_PASSWORD_LEN} 個字元，不能有控制字元")
        _write_json(self.path, items)
        self.items = tuple(items)


def _natural(name: str):
    return [(0, int(s), "") if s.isdecimal() else (1, 0, s) for s in re.split(r"(\d{1,18})", name.lower()) if s]


@functools.lru_cache(maxsize=64)
def _listing(src: Path, size: int, mtime_ns: int, passwords: tuple[str, ...]) -> Listing:
    files, solid, password, python_zip = _open(src, passwords)
    if len(files) > MAX_ENTRIES:
        raise ArchiveError("壓縮檔裡的檔案太多")
    media = [f for f in files if media_kind(f.name)
             and not any(p.startswith((".", "__MACOSX")) for p in PurePosixPath(f.name).parts)]
    media.sort(key=lambda f: _natural(f.name))
    key = hashlib.sha1(f"{src}|{size}|{mtime_ns}".encode()).hexdigest()
    return Listing(key, mtime_ns / 1e9, tuple(files), tuple(media), solid, password, python_zip)


_listing_locks = [threading.Lock() for _ in range(16)]


def listing(src: Path, passwords: tuple[str, ...] = ()) -> Listing:
    st = src.stat()
    with _listing_locks[hash(src) % 16]:  # 很多縮圖同時要的時候,只列一次、只試一次密碼
        return _listing(src, st.st_size, st.st_mtime_ns, passwords)


# ---------- 取出檔案 ----------

def _save(read, size: int, crc: int | None, out: Path, mtime: float, cancelled=_never) -> bool:
    """從 read 讀剛好 size 個位元組存檔,大小或 CRC 不對就不留。"""
    tmp = out.with_name(f"{out.name}.{threading.get_ident()}.tmp")
    left, actual = size, 0
    try:
        with tmp.open("wb") as f:
            while left > 0:
                if cancelled():
                    raise Cancelled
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


def _extract_zip(src: Path, it: Item, out: Path, mtime: float, cancelled=_never) -> bool:
    try:
        with zipfile.ZipFile(src) as z, z.open(z.infolist()[it.ref]) as f:
            return _save(f.read, it.size, it.crc, out, mtime, cancelled)
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, ValueError,
            RuntimeError, NotImplementedError, IndexError):
        return False


def _stream(src: Path, files: list[Item], names: list[str], paths: dict[int, Path], mtime: float,
            password: str | None = None, ready=None, cancelled=_never) -> None:
    """工具把檔案內容依序接在一起輸出,照列出的大小切開。"""
    tool = _tool_for(src)
    left = len(paths)
    with _Tool(tool, _args(src, "read", password), src, names, EXTRACT_SECONDS, password) as p:
        for f in files:
            if f.encrypted and password is None:
                continue
            if out := paths.get(f.ref):
                _save(p.stdout.read, f.size, f.crc, out, mtime, cancelled)
                left -= 1
                if ready:
                    ready(f.ref)
                if not left:
                    return
            elif not _discard(p.stdout.read, f.size):
                return


class _Pass:
    """把固實壓縮檔從頭解一次。"""

    def __init__(self, wanted: dict[int, Path]):
        self.wanted, self.done = wanted, set()


class Archives:
    def __init__(self, cache_dir: Path, passwords: Passwords | None = None):
        self.dir = cache_dir / "archive"
        self.passwords = passwords
        self._cond = threading.Condition()
        self._busy: set[tuple[str, int]] = set()        # 正在單獨取出
        self._failed: set[tuple[str, int]] = set()      # 解不開的,不要每次都整個重解
        self._solid: dict[str, _Pass] = {}              # 正在從頭解開的

    def _path(self, ls: Listing, it: Item) -> Path:
        return self.dir / ls.key / f"{it.ref}{PurePosixPath(it.name).suffix.lower()}"

    def _open(self, src: Path) -> Listing:
        return listing(src, self.passwords.items if self.passwords else ())

    def items(self, src: Path) -> dict:
        ls = self._open(src)
        return {
            "items": [{"index": i, "name": f.name, "kind": media_kind(f.name), "size": f.size, "encrypted": ls.locked(f)}
                      for i, f in enumerate(ls.media)],
            "mtime": ls.mtime, "files": len(ls.files),
        }

    def ready(self, src: Path, index: int, kind: str = "image") -> Path | None:
        """已經取出來的檔案,還沒有就是 None。"""
        ls = self._open(src)
        if 0 <= index < len(ls.media):
            it = ls.media[index]
            out = self._path(ls, it)
            if media_kind(it.name) == kind and not ls.locked(it) and self._used(out, ls.mtime):
                return out
        return None

    @staticmethod
    def _used(out: Path, mtime: float) -> bool:
        """檔案還在的話,更新 ctime。清快取時用它判斷多久沒看;mtime 不變,預覽圖的快取才仍然有效。"""
        try:
            os.utime(out, (mtime, mtime))
            return True
        except FileNotFoundError:
            return False

    def image(self, src: Path, index: int, cancelled=_never) -> Path:
        return self._get(src, index, "image", cancelled)

    def video(self, src: Path, index: int, cancelled=_never) -> Path:
        return self._get(src, index, "video", cancelled)

    def _get(self, src: Path, index: int, kind: str, cancelled) -> Path:
        what = "這張圖片" if kind == "image" else "這個影片"
        ls = self._open(src)
        if not 0 <= index < len(ls.media) or media_kind(ls.media[index].name) != kind:
            raise ArchiveError(f"壓縮檔裡沒有{what}")
        it = ls.media[index]
        if ls.locked(it):
            raise ArchiveError(f"{what}需要密碼")
        if it.size > (MAX_IMAGE if kind == "image" else MAX_CACHE):
            raise ArchiveError(f"{what}太大（{it.size / GB:.1f} GB），不能線上查看")
        out = self._path(ls, it)
        if not out.exists() and (ls.key, it.ref) not in self._failed:
            (self._from_solid if ls.solid else self._single)(src, ls, it, out, cancelled)
        if not self._used(out, ls.mtime):
            raise ArchiveError(f"{what}解不開")
        return out

    def _single(self, src: Path, ls: Listing, it: Item, out: Path, cancelled) -> None:
        job = (ls.key, it.ref)
        with self._cond:
            while job in self._busy:
                self._cond.wait()
            if out.exists():
                return
            self._busy.add(job)
        try:
            self._prepare(ls, it.size)
            if ls.python_zip:
                _extract_zip(src, it, out, ls.mtime, cancelled)
                return
            # unrar 對沒有資料夾的檔名會連子資料夾裡的同名檔案一起給,所以照順序一起算
            same = [f for f in ls.files if f.name == it.name
                    or ("/" not in it.name and PurePosixPath(f.name).name == it.name and _tool_for(src) == "unrar")]
            _stream(src, same, [it.name], {it.ref: out}, ls.mtime, ls.password, cancelled=cancelled)
        finally:
            with self._cond:
                self._busy.discard(job)
                self._cond.notify_all()

    def _wanted(self, ls: Listing, it: Item) -> dict[int, Path]:
        """從頭解一次時要存哪些。看圖片時只存圖片;看影片時全部存,下一支就不用再從頭解。
        全部太大時,只解到要看的那一個。"""
        video = media_kind(it.name) == "video"
        files = [f for f in ls.media if not ls.locked(f)
                 and (video and f.size <= MAX_CACHE or media_kind(f.name) == "image" and f.size <= MAX_IMAGE)]

        def fits(files: list[Item]) -> bool:
            last = max(f.ref for f in files)
            return sum(f.size for f in ls.files[: last + 1]) <= MAX_SOLID and sum(f.size for f in files) <= MAX_CACHE
        if not fits(files):
            files = [f for f in files if f.ref <= it.ref and (not video or f is it or media_kind(f.name) == "image")]
            if not fits(files):
                raise ArchiveError("這個固實壓縮檔解開後太大，不能線上查看")
        wanted = {f.ref: self._path(ls, f) for f in files}
        return {ref: p for ref, p in wanted.items() if not p.exists()}

    def _from_solid(self, src: Path, ls: Listing, it: Item, out: Path, cancelled) -> None:
        end = time.monotonic() + EXTRACT_SECONDS
        with self._cond:
            while not out.exists() and (ls.key, it.ref) not in self._failed and time.monotonic() < end:
                run = self._solid.get(ls.key)
                if run is None:
                    wanted = self._wanted(ls, it)
                    sizes = {f.ref: f.size for f in ls.media}
                    self._prepare(ls, sum(sizes[ref] for ref in wanted), locked=True)
                    self._solid[ls.key] = run = _Pass(wanted)
                    threading.Thread(target=self._run_solid, args=(src, ls, run), daemon=True).start()
                elif it.ref in run.done:
                    return
                if cancelled():
                    raise Cancelled  # 已經開始的會在背景解完,其他檔案也用得到
                self._cond.wait(0.5)

    def _run_solid(self, src: Path, ls: Listing, run: _Pass) -> None:
        def ready(ref: int) -> None:
            with self._cond:
                run.done.add(ref)
                self._cond.notify_all()
        try:
            _stream(src, list(ls.files), [], run.wanted, ls.mtime, ls.password, ready)
        except (OSError, ArchiveError):
            pass
        finally:
            with self._cond:
                self._failed.update((ls.key, ref) for ref, p in run.wanted.items() if not p.exists())
                del self._solid[ls.key]
                self._cond.notify_all()

    def _prepare(self, ls: Listing, need: int, locked: bool = False) -> None:
        """建立這個壓縮檔的快取資料夾,並把最久沒看的檔案清掉,放得下 need 個位元組。
        同一個壓縮檔裡接著看的小檔案不用每次都算。"""
        d = self.dir / ls.key
        if d.is_dir() and need < CLEAN_AT:
            return
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dir.chmod(0o700)  # 加密壓縮檔解開後的檔案也在這裡
        d.mkdir(exist_ok=True)
        if need >= CLEAN_AT and shutil.disk_usage(d).free < need + GB:
            raise ArchiveError("伺服器的磁碟空間不夠，解不開")
        if locked:
            busy = set(self._solid)
        else:
            with self._cond:
                busy = set(self._solid)
        total, old = need, []
        for p in self.dir.glob("*/*"):
            try:
                st = p.stat()
            except OSError:
                continue
            total += st.st_size
            old.append((st.st_ctime, st.st_size, p))
        for used, size, p in sorted(old, key=lambda x: x[0]):
            if total <= MAX_CACHE:
                break
            if p.parent.name not in busy and time.time() - used > 60:  # 剛寫好或正在看的不清
                p.unlink(missing_ok=True)
                total -= size
                if p.parent != d:
                    try:
                        p.parent.rmdir()
                    except OSError:
                        pass  # 還有別的檔案
