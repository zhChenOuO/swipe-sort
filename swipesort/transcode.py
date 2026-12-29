"""用 ffmpeg 把瀏覽器不能播的影片轉成 H.264 MP4 預覽,放在快取裡。原檔不動。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import sandbox
from .jobs import Cancelled

# 瀏覽器可以直接播的外殼,其他的一律轉
NATIVE = {".mp4", ".m4v", ".mov", ".webm"}
FFMPEG = sandbox.which("ffmpeg")
FFPROBE = sandbox.which("ffprobe")
# ffmpeg 會看內容猜格式。只開放影片檔,改名成影片的播放清單就不能叫它去讀別的檔案或網址
SAFE_INPUT = ["-protocol_whitelist", "file,pipe", "-format_whitelist",
              "avi,mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,asf,mpegts,mpeg,mpegvideo,h264,hevc,flv,rm,ogg,ivf,dv,mxf"]
MAX_OUTPUT = 16 << 30
# 預覽只轉前面這幾秒,整部電影轉完太久
MAX_SECONDS = int(os.environ.get("SWIPE_VIDEO_SECONDS", 600))

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def needs_transcode(src: Path) -> bool:
    return src.suffix.lower() not in NATIVE


def _never() -> bool:
    return False


def _exec(cmd: list[str], timeout: int, cancelled=_never) -> subprocess.CompletedProcess:
    """跟 subprocess.run 一樣,但是沒有人要的時候會停掉。"""
    end = time.monotonic() + timeout
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        while True:
            try:
                out, err = p.communicate(timeout=0.5)
                return subprocess.CompletedProcess(cmd, p.returncode, out, err)
            except subprocess.TimeoutExpired:
                stop = cancelled()
                if stop or time.monotonic() > end:
                    p.kill()
                    p.communicate()
                    if stop:
                        raise Cancelled from None
                    raise


_cuda_lock = threading.Lock()
_cuda_busy: set[Path] = set()  # 正在準備,或準備失敗不用再試的


def _cuda_cache(cache_dir: Path) -> Path | None:
    """在 GPU 縮小畫面的程式第一次用要編譯 8 秒。先在背景編好放著,每次轉檔複製一份進沙箱。
    還沒準備好時回傳 None,這時改在 CPU 縮小。"""
    try:
        version = Path("/proc/driver/nvidia/version").read_bytes()  # 換驅動程式或 ffmpeg 就要重新編譯
        version += str(os.stat(FFMPEG).st_mtime_ns).encode()
    except OSError:
        return None
    ready = cache_dir / "cuda" / hashlib.sha1(version).hexdigest()
    if ready.is_dir():
        return ready
    with _cuda_lock:
        if ready not in _cuda_busy:
            _cuda_busy.add(ready)
            threading.Thread(target=_build_cuda_cache, args=(ready,), daemon=True).start()
    return None


def _build_cuda_cache(ready: Path) -> None:
    try:
        ready.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ready.parent, prefix=".new-") as d:
            made = Path(d) / "c"
            made.mkdir()
            r = _exec(sandbox.wrap([("--bind", str(made), "/cuda"), ("--setenv", "CUDA_CACHE_PATH", "/cuda")], gpu=True)
                      + [FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x480:d=0.1", "-vf",
                         "format=yuv420p,hwupload_cuda,scale_cuda=-2:240:format=yuv420p", "-f", "null", "-"], 120)
            if r.returncode == 0 and any(made.rglob("*.bin")):
                made.rename(ready)
    except (OSError, subprocess.TimeoutExpired):
        pass  # 準備不了就一直在 CPU 縮小


def _run(exe: str, args: list[str], src: Path, timeout: int, out: Path | None = None,
         gpu: bool = False, cancelled=_never, cuda: Path | None = None) -> subprocess.CompletedProcess:
    """args 裡的 {in} 和 {out} 會換成檔案路徑。在沙箱裡只讀得到 src,只寫得到一個暫存資料夾。"""
    def fill(source: str, target: str) -> list[str]:
        return [{"{in}": source, "{out}": target}.get(a, a) for a in args]

    if not sandbox.usable(exe):
        return _exec([exe, *fill(str(src), str(out))], timeout, cancelled)
    inside = f"/in/media{src.suffix.lower()}"
    binds = [("--ro-bind", str(src), inside)]
    if out is None:
        return _exec(sandbox.limits(fsize=0) + sandbox.wrap(binds) + [exe, *fill(inside, "")], timeout, cancelled)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".ffmpeg-") as d:
        binds.append(("--bind", d, "/out"))
        if cuda:
            shutil.copytree(cuda, Path(d) / "cuda")
            binds.append(("--setenv", "CUDA_CACHE_PATH", "/out/cuda"))
        r = _exec(sandbox.limits(fsize=MAX_OUTPUT) + sandbox.wrap(binds, gpu)
                  + [exe, *fill(inside, f"/out/{out.name}")], timeout, cancelled)
        made = Path(d) / out.name
        if r.returncode == 0 and made.is_file() and not made.is_symlink():
            made.replace(out)
        return r


def _probe(src: Path) -> dict:
    if not FFPROBE:
        return {}
    try:
        r = _run(FFPROBE, ["-v", "error", *SAFE_INPUT, "-show_entries", "stream=codec_type,codec_name,pix_fmt:stream_side_data=rotation",
                           "-of", "json", "{in}"], src, 60)
        streams = json.loads(r.stdout or b"{}").get("streams", [])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    info: dict = {}
    for s in streams:
        kind = s.get("codec_type")
        if kind in ("video", "audio") and kind not in info:
            info[kind] = s
    return info


def _commands(info: dict, gpu_scale: bool = True) -> list[list[str]]:
    v = info.get("video", {})
    a = info.get("audio", {})
    head = ["-hide_banner", "-loglevel", "error", "-y"]
    base = [*SAFE_INPUT, "-i", "{in}", "-t", str(MAX_SECONDS),
            "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
    if not a:
        audio = ["-an"]
    elif a.get("codec_name") == "aac":
        audio = ["-c:a", "copy"]
    else:
        audio = ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    tail = ["-movflags", "+faststart", "-f", "mp4", "{out}"]
    cmds = []
    # 已經是一般的 H.264,只換外殼,幾乎不花時間
    if v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p"):
        cmds.append(head + base + ["-c:v", "copy"] + audio + tail)
    size = "-2:'min(720,trunc(ih/2)*2)'"
    vf = ["-vf", f"scale={size},format=yuv420p"]
    nvenc = ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "28", "-b:v", "0"]
    # NVIDIA 顯卡:解碼、縮小、編碼都在 GPU,畫面不用搬到 CPU 再搬回來
    # 要旋轉的不能這樣做:FFmpeg 不會報錯,但是畫面會是橫的
    if gpu_scale and not any(d.get("rotation") for d in v.get("side_data_list", [])):
        cmds.append(head + ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"] + base
                    + ["-vf", f"scale_cuda={size}:format=yuv420p"] + nvenc + audio + tail)
    # GPU 不能解碼這個格式時,上一行會失敗,改在 CPU 縮小;沒有 GPU 就用最後一行
    cmds.append(head + ["-hwaccel", "cuda"] + base + vf + nvenc + audio + tail)
    cmds.append(head + base + vf + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26"] + audio + tail)
    return cmds


def _target(src: Path, cache_dir: Path) -> Path:
    st = src.stat()
    key = hashlib.sha1(f"{src}|{st.st_size}|{st.st_mtime_ns}|{MAX_SECONDS}".encode()).hexdigest()
    return cache_dir / "video" / key[:2] / f"{key}.mp4"


def cached(src: Path, cache_dir: Path) -> Path | None:
    out = _target(src, cache_dir)
    return out if out.exists() else None


def video(src: Path, cache_dir: Path, cancelled=_never) -> Path | None:
    """回傳可以給瀏覽器播的 MP4;轉不了就回傳 None。第一次會等轉檔完成。"""
    if not FFMPEG:
        return None
    out = _target(src, cache_dir)
    failed = out.with_suffix(".fail")
    if out.exists():
        return out
    if failed.exists():
        return None
    with _lock_for(out.name):
        if out.exists():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".part.mp4")
        err = b""
        sandboxed = sandbox.usable(FFMPEG)
        cuda = _cuda_cache(cache_dir) if sandboxed else None  # 不在沙箱裡時,驅動程式自己會快取
        for cmd in _commands(_probe(src), not sandboxed or cuda is not None):
            try:
                r = _run(FFMPEG, cmd, src, 1800, tmp, "cuda" in cmd, cancelled,
                         cuda if "-hwaccel_output_format" in cmd else None)
            except (OSError, subprocess.TimeoutExpired) as e:
                err = str(e).encode()
                continue
            except Cancelled:
                tmp.unlink(missing_ok=True)
                raise
            if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                tmp.replace(out)
                return out
            err = r.stderr
        tmp.unlink(missing_ok=True)
        failed.write_bytes(err[-4000:])
        return None


def poster(src: Path, out: Path, size: int, cancelled=_never) -> bool:
    """從影片抓一張畫面當縮圖。"""
    if not FFMPEG:
        return False
    tmp = out.with_suffix(".tmp.jpg")
    vf = f"scale={size}:{size}:force_original_aspect_ratio=decrease"
    for ss in ("1", "0"):
        try:
            r = _run(FFMPEG, ["-hide_banner", "-loglevel", "error", "-y", *SAFE_INPUT, "-ss", ss, "-i", "{in}",
                              "-frames:v", "1", "-vf", vf, "-q:v", "4", "{out}"], src, 120, tmp, cancelled=cancelled)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(out)
            return True
    tmp.unlink(missing_ok=True)
    return False
