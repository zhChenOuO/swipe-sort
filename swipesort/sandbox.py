"""在 bwrap 沙箱裡執行外部工具:看不到家目錄和網路,只看得到指定的檔案。
沒有 bwrap,或環境不允許(例如沒有權限的容器)時,直接執行。"""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path

SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin"


def which(name: str) -> str | None:
    """優先用系統套件的版本,只有放在 /usr 的程式能在沙箱裡執行。"""
    return shutil.which(name, path=SYSTEM_PATH) or shutil.which(name)


def wrap(binds: list[tuple[str, str, str]], gpu: bool = False) -> list[str]:
    """binds:(bwrap 的選項, 外面的路徑, 沙箱裡的路徑)"""
    cmd = [which("bwrap") or "bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
           "--setenv", "LC_ALL", "C.UTF-8", "--setenv", "PATH", SYSTEM_PATH, "--ro-bind", "/usr", "/usr"]
    # 後兩個是找函式庫要用的,ffmpeg 少了會啟動失敗
    for d in ("/bin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/alternatives"):
        cmd += ["--ro-bind-try", d, d]
    cmd += ["--dev", "/dev"]
    if gpu:  # NVIDIA 驅動程式要讀 /proc 和 /sys 才找得到顯示卡
        cmd += ["--proc", "/proc", "--ro-bind", "/sys", "/sys"]
        for d in sorted(Path("/dev").glob("nvidia*")):
            cmd += ["--dev-bind", str(d), str(d)]
    for option, outside, inside in binds:
        cmd += [option, outside, inside]
    return cmd + ["--chdir", "/"]


@functools.cache
def available() -> bool:
    if not which("bwrap"):
        return False
    try:
        return subprocess.run(wrap([]) + ["/usr/bin/true"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def usable(exe: str) -> bool:
    return available() and os.path.realpath(exe).startswith("/usr/")


def limits(**kw: int) -> list[str]:
    exe = which("prlimit")
    return [exe, *(f"--{k}={v}" for k, v in kw.items()), "--core=0", "--"] if exe else []
