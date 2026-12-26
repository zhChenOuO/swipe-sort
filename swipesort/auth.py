"""使用者、密碼雜湊和登入工作階段。資料存在 JSON 檔案,不碰 HTTP。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from http import HTTPStatus
from pathlib import Path

ADMIN = "admin"
MIN_PASSWORD = 8
SESSION_SECONDS = 30 * 86400
# OWASP 建議的 scrypt 參數之一,每次計算約用 32 MiB,NAS 也負擔得起
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 3
MAX_ATTEMPTS, ATTEMPT_WINDOW = 5, 60
USERNAME = re.compile(r"[\w.@-]{1,32}")

# 限制同時計算的數量,避免大量登入請求吃光記憶體
_hashing = threading.BoundedSemaphore(2)


class AuthError(Exception):
    def __init__(self, msg: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST):
        super().__init__(msg)
        self.status = status


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _hashing:
        return hashlib.scrypt(password.encode("utf-8", "surrogatepass"), salt=salt, n=n, r=r, p=p,
                              maxmem=256 * n * r, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    _, n, r, p, salt, digest = stored.split("$")
    got = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
    return hmac.compare_digest(got, base64.b64decode(digest))


def _write_json(path: Path, obj) -> None:
    """先寫暫存檔再換名,中途斷電也不會留下寫到一半的檔案。權限 600。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


class Auth:
    def __init__(self, data_dir: Path):
        self.users_file = data_dir / "users.json"
        self.sessions_file = data_dir / "sessions.json"
        self._lock = threading.RLock()
        self._attempts: dict[str, list[float]] = {}
        self._users: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}
        if self.users_file.exists():
            # 檔案壞掉時要停下來,不能當成第一次啟動而重建 admin
            try:
                self._users = json.loads(self.users_file.read_text("utf-8"))["users"]
                for u in self._users.values():
                    if len(u["password"].split("$")) != 6:
                        raise ValueError("password")
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                raise AuthError(f"使用者檔案格式錯誤: {self.users_file}") from e
        try:
            self._sessions = {k: {"user": str(v["user"]), "expires": float(v["expires"])}
                              for k, v in json.loads(self.sessions_file.read_text("utf-8")).items()}
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            self._sessions = {}  # 壞掉只需要重新登入
        # 不存在的帳號也做一次雜湊,回應時間才不會洩漏帳號是否存在
        self._dummy = hash_password(secrets.token_hex(8))

    # ---------- 存檔(呼叫前要先拿鎖) ----------

    def _set_users(self, users: dict[str, dict]) -> None:
        _write_json(self.users_file, {"users": users})
        self._users = users

    def _set_sessions(self, sessions: dict[str, dict]) -> None:
        now = time.time()
        sessions = {k: s for k, s in sessions.items() if s["expires"] > now}
        _write_json(self.sessions_file, sessions)
        self._sessions = sessions

    def _drop_sessions(self, user: str, keep: str | None = None) -> None:
        keep_id = _token_id(keep) if keep else None
        self._set_sessions({k: s for k, s in self._sessions.items() if s["user"] != user or k == keep_id})

    # ---------- 預設 admin ----------

    def ensure_admin(self, password: str | None = None) -> str | None:
        """還沒有使用者檔案時建立 admin。回傳隨機產生的密碼,不需要顯示時回傳 None。"""
        if self.users_file.exists():
            return None
        return self.reset_admin(password)

    def reset_admin(self, password: str | None = None) -> str | None:
        generated = None if password else secrets.token_urlsafe(12)
        hashed = hash_password(password or generated)
        with self._lock:
            self._drop_sessions(ADMIN)
            self._set_users({**self._users, ADMIN: {"password": hashed, "admin": True}})
        return generated

    # ---------- 登入 ----------

    def _count_attempt(self, client: str) -> None:
        # 先計次再驗證,同時送很多請求也繞不過上限
        now = time.monotonic()
        with self._lock:
            self._attempts = {k: r for k, v in self._attempts.items()
                              if (r := [t for t in v if now - t < ATTEMPT_WINDOW])}
            tries = self._attempts.setdefault(client, [])
            if len(tries) >= MAX_ATTEMPTS:
                raise AuthError("嘗試次數太多，請 1 分鐘後再試", HTTPStatus.TOO_MANY_REQUESTS)
            tries.append(now)

    def _check(self, name: str, password: str, client: str) -> str | None:
        """密碼正確時回傳當時的雜湊值。"""
        self._count_attempt(client)
        with self._lock:
            user = self._users.get(name)
        ok = verify_password(password, user["password"] if user else self._dummy)
        if not (ok and user):
            return None
        with self._lock:
            self._attempts.pop(client, None)
        return user["password"]

    def login(self, name, password, client: str) -> str:
        """回傳 session token。檔案裡只存 token 的 SHA-256。"""
        failed = AuthError("帳號或密碼錯誤", HTTPStatus.UNAUTHORIZED)
        if not isinstance(name, str) or not isinstance(password, str):
            raise failed
        hashed = self._check(name, password, client)
        token = secrets.token_urlsafe(32)
        with self._lock:
            # 驗證期間帳號可能剛好遭到刪除或改了密碼
            if not hashed or self._users.get(name, {}).get("password") != hashed:
                raise failed
            session = {"user": name, "expires": time.time() + SESSION_SECONDS}
            self._set_sessions({**self._sessions, _token_id(token): session})
        return token

    def user_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        with self._lock:
            s = self._sessions.get(_token_id(token))
            if not s or s["expires"] <= time.time() or s["user"] not in self._users:
                return None
            return {"username": s["user"], "admin": bool(self._users[s["user"]].get("admin"))}

    def logout(self, token: str | None) -> None:
        with self._lock:
            if token and _token_id(token) in self._sessions:
                self._set_sessions({k: s for k, s in self._sessions.items() if k != _token_id(token)})

    # ---------- 使用者管理 ----------

    def users(self) -> list[dict]:
        with self._lock:
            return [{"username": n, "admin": bool(u.get("admin"))} for n, u in sorted(self._users.items())]

    @staticmethod
    def _valid_password(password) -> str:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise AuthError(f"密碼至少要 {MIN_PASSWORD} 個字元")
        return password

    def create(self, name, password) -> None:
        if not isinstance(name, str) or not USERNAME.fullmatch(name):
            raise AuthError("帳號只能用文字、數字和 . _ @ -，最多 32 個字元")
        hashed = hash_password(self._valid_password(password))
        with self._lock:
            if name in self._users:
                raise AuthError("這個帳號已經存在", HTTPStatus.CONFLICT)
            self._set_users({**self._users, name: {"password": hashed, "admin": False}})

    def _existing(self, name) -> dict:
        user = self._users.get(name) if isinstance(name, str) else None
        if not user:
            raise AuthError("沒有這個帳號", HTTPStatus.NOT_FOUND)
        return user

    def delete(self, name) -> None:
        with self._lock:
            if self._existing(name).get("admin"):
                raise AuthError("不能刪除管理員", HTTPStatus.CONFLICT)
            self._set_users({n: u for n, u in self._users.items() if n != name})
            self._drop_sessions(name)

    def set_password(self, name, password, keep: str | None = None) -> None:
        """改密碼,並登出這個帳號的其他裝置(keep 是要保留的 token)。"""
        hashed = hash_password(self._valid_password(password))
        with self._lock:
            user = self._existing(name)
            self._set_users({**self._users, name: {**user, "password": hashed}})
            self._drop_sessions(name, keep)

    def change_password(self, name: str, old, new, token: str, client: str) -> None:
        self._valid_password(new)
        if not isinstance(old, str) or not self._check(name, old, client):
            raise AuthError("目前的密碼錯誤", HTTPStatus.FORBIDDEN)
        self.set_password(name, new, keep=token)
