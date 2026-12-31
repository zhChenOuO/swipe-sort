"""HTTP 伺服器:只用標準函式庫。"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import select
import socket
import sys
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .auth import ADMIN, SESSION_SECONDS, Auth, AuthError
from .core import KEEP, TRASH, Library, SwipeError, media_kind
from . import transcode
from .archive import Archives, Passwords
from .bulk import Bulk
from .dupes import Finder
from .jobs import Cancelled, Full, Gone, Queue
from .preview import preview, ready

STATIC = Path(__file__).parent / "static"
CHUNK = 1 << 20
MAX_BODY = 1 << 20
COOKIE = "swipe_session"
for ext, mime in {".heic": "image/heic", ".heif": "image/heif", ".mkv": "video/x-matroska",
                  ".mts": "video/mp2t", ".m2ts": "video/mp2t", ".webp": "image/webp",
                  ".avif": "image/avif", ".m4v": "video/mp4"}.items():
    mimetypes.add_type(mime, ext)


class App:
    def __init__(self, lib: Library, data_dir: Path, auth: Auth):
        self.lib = lib
        self.cache_dir = data_dir / "cache"
        self.passwords = Passwords(data_dir)
        self.archives = Archives(self.cache_dir, self.passwords)
        self.auth = auth
        self.dupes = Finder(lib, data_dir)
        self.bulk = Bulk()
        self.scanning = threading.Lock()
        env = lambda name, default: int(os.environ.get(name, default))
        self.scan_every = env("SWIPE_SCAN_MINUTES", 5) * 60
        self.scan_after = 0.0  # 這個時間之前不自動掃描
        self.scan_error = ""
        self.queues = {
            "video": Queue(env("SWIPE_TRANSCODE_JOBS", 3), env("SWIPE_TRANSCODE_QUEUE", 5), grace=10),
            "preview": Queue(env("SWIPE_PREVIEW_JOBS", 4), env("SWIPE_PREVIEW_QUEUE", 100)),
            "archive": Queue(env("SWIPE_PREVIEW_JOBS", 4), env("SWIPE_PREVIEW_QUEUE", 100)),
        }


    def scan(self, retry: bool = True) -> int | None:
        """重新掃描。拿到 scanning 之後才能呼叫。"""
        wait = min(self.scan_every, 30)  # 沒掃完的,早一點再試
        try:
            n = self.lib.scan(retry)
            if n is not None:
                wait = self.scan_every
            self.scan_error = ""
            return n
        except (OSError, SwipeError) as e:
            if str(e) != self.scan_error:  # NAS 斷線時會一直重試,同樣的錯誤只印一次
                print(f"swipe-sort: {e}", flush=True)
            self.scan_error = str(e)
            raise
        finally:
            self.scan_after = time.monotonic() + wait

    def scan_soon(self) -> None:
        """有人開著網頁,而且離上次掃描夠久,就在背景重新掃描。沒有人看的時候不讀 NAS。"""
        if (not self.scan_every or time.monotonic() < self.scan_after or self.bulk.status()["running"]
                or not self.scanning.acquire(blocking=False)):
            return

        def work():
            try:
                self.scan(retry=False)
            except (OSError, SwipeError):
                pass  # 已經印出來了
            finally:
                self.scanning.release()
        threading.Thread(target=work, daemon=True).start()


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "swipe-sort"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            if os.environ.get("SWIPE_LOG"):
                super().log_message(fmt, *args)

        # ---------- 回應 ----------

        def _json(self, obj, status=HTTPStatus.OK, cookie: str | None = None):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def _error(self, msg, status=HTTPStatus.BAD_REQUEST):
            self._json({"error": msg}, status)

        def _send_file(self, path: Path, ctype: str | None = None, cache: str = "no-cache"):
            size = path.stat().st_size
            ctype = ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            start, end = 0, size - 1
            rng = self.headers.get("Range")
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip()) if rng else None
            if m and (m[1] or m[2]):
                if m[1]:
                    start = int(m[1])
                    end = min(int(m[2]), size - 1) if m[2] else size - 1
                else:
                    start = max(size - int(m[2]), 0)
                if start > end or start >= size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(HTTPStatus.OK)
            length = end - start + 1
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", cache)
            self.end_headers()
            if self.command == "HEAD":
                return
            with path.open("rb") as f:
                f.seek(start)
                while length > 0:
                    buf = f.read(min(CHUNK, length))
                    if not buf:
                        break
                    try:
                        self.wfile.write(buf)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    length -= len(buf)

        def _alive(self) -> bool:
            """瀏覽器還在等嗎。翻到別張時它會關掉連線。"""
            try:
                if not select.select([self.connection], [], [], 0)[0]:
                    return True
                return self.connection.recv(1, socket.MSG_PEEK) != b""
            except (OSError, ValueError):
                return False

        def _queued(self, name: str, key, fn):
            return app.queues[name].run(key, fn, self._alive)

        # ---------- 認證 ----------

        def _token(self) -> str | None:
            try:
                c = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            except CookieError:
                return None
            return c.value if c else None

        def _cookie(self, token: str, max_age: int) -> str:
            # SameSite=Lax:其他網站送來的 POST 不會帶上 cookie
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            return f"{COOKIE}={token}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

        def _unauthorized(self):
            self._error("請先登入", HTTPStatus.UNAUTHORIZED)

        def _body(self) -> dict | None:
            """讀取 JSON 內容。格式錯誤時直接回應,並回傳 None。"""
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if not 0 <= n <= MAX_BODY:
                self.close_connection = True  # 沒讀完的內容會弄亂下一個請求
                self._error("內容長度錯誤", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return None
            raw = self.rfile.read(n)
            # 其他來源的網頁要送 JSON 得先通過 CORS 預檢,藉此擋掉 CSRF
            if self.headers.get_content_type() != "application/json":
                self._error("Content-Type 必須是 application/json", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                return None
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._error("JSON 格式錯誤")
                return None
            return body

        def _auth_post(self, path: str, body: dict, user: dict):
            """處理帳號的 POST。不是帳號的路徑時回傳 False。"""
            auth, client = app.auth, self.client_address[0]
            if path == "/api/logout":
                auth.logout(self._token())
                self._json({"ok": True}, cookie=self._cookie("", 0))
                return True
            if path == "/api/password":
                auth.change_password(user["username"], body.get("old"), body.get("new"), self._token(), client)
            elif path in ("/api/users", "/api/users/delete", "/api/users/password"):
                if not user["admin"]:
                    raise AuthError("只有管理員可以管理使用者", HTTPStatus.FORBIDDEN)
                name = body.get("username")
                if path == "/api/users":
                    auth.create(name, body.get("password"))
                elif path == "/api/users/delete":
                    auth.delete(name)
                else:
                    auth.set_password(name, body.get("password"), keep=self._token())
            else:
                return False
            self._json({"ok": True})
            return True

        # ---------- 路由 ----------

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            url = urlparse(self.path)
            user = app.auth.user_for(self._token())
            # 靜態檔案是公開的程式碼,登入頁也要用
            if not user and url.path not in ("/", "/index.html") and not url.path.startswith("/static/"):
                return self._unauthorized()
            q = {k: v[-1] for k, v in parse_qs(url.query).items()}
            try:
                if url.path in ("/", "/index.html"):
                    return self._send_file(STATIC / ("index.html" if user else "login.html"),
                                           "text/html; charset=utf-8", "no-store")
                if url.path.startswith("/static/"):
                    p = (STATIC / url.path[len("/static/"):]).resolve()
                    if STATIC.resolve() not in p.parents or not p.is_file():
                        return self._error("not found", HTTPStatus.NOT_FOUND)
                    return self._send_file(p)
                if url.path == "/api/me":
                    return self._json(user)
                if url.path == "/api/users":
                    if not user["admin"]:
                        return self._error("只有管理員可以管理使用者", HTTPStatus.FORBIDDEN)
                    return self._json({"users": app.auth.users()})
                if url.path == "/api/archive-passwords":
                    if not user["admin"]:
                        return self._error("只有管理員可以管理密碼清單", HTTPStatus.FORBIDDEN)
                    return self._json({"passwords": app.passwords.items})
                if url.path == "/api/jobs":
                    jobs = {name: queue.status() for name, queue in app.queues.items()}
                    if q.get("i"):
                        jobs["ahead"] = app.queues["video"].ahead((str(app.lib.archive_path(q.get("path", ""))), int(q["i"])))
                    elif q.get("path"):
                        jobs["ahead"] = app.queues["video"].ahead(str(app.lib.file_path(q["path"])))
                    return self._json(jobs)
                if url.path == "/api/bulk":
                    return self._json(app.bulk.status())
                if url.path == "/api/changes":
                    app.scan_soon()
                    return self._json({"rev": app.lib.rev, "scanning": app.scanning.locked()})
                if url.path == "/api/folders":
                    return self._json({"folders": app.lib.folders(), "stats": app.lib.stats()})
                if url.path == "/api/folder-info":
                    return self._json(app.lib.folder_info(q.get("path", "")))
                if url.path == "/api/duplicates":
                    return self._json(app.dupes.result(groups=q.get("groups") != "0"))
                if url.path == "/api/queue":
                    limit = max(1, min(int(q.get("limit", 30)), 200))
                    return self._json({"items": app.lib.queue(
                        q.get("folder", ""), q.get("after", ""), limit, q.get("sort", "path"), q.get("key", ""))})
                if url.path == "/api/list":
                    limit = max(1, min(int(q.get("limit", 100)), 500))
                    return self._json({"items": app.lib.listing(
                        q.get("folder", ""), q.get("after", ""), limit, q.get("sort", "path"), q.get("key", ""))})
                if url.path == "/api/trash":
                    return self._json({"items": app.lib.trash_items(), "stats": app.lib.stats()})
                if url.path == "/api/archive":
                    return self._json(app.archives.items(app.lib.archive_path(q.get("path", ""))))
                if url.path == "/api/archive/preview":
                    arc, i = app.lib.archive_path(q.get("path", "")), int(q.get("i", -1))
                    size = max(64, min(int(q.get("size", 1600)), 4096))
                    src = app.archives.ready(arc, i)
                    if src and ready(src, app.cache_dir, size):
                        out = preview(src, app.cache_dir, size)
                    else:
                        def make(cancelled):
                            image = app.archives.image(arc, i, cancelled)
                            return image, preview(image, app.cache_dir, size)
                        src, out = self._queued("archive", (str(arc), i, size), make)
                    return self._send_file(out or src, "image/jpeg" if out else None, "private, max-age=86400")
                if url.path == "/api/archive/video":
                    arc, i = app.lib.archive_path(q.get("path", "")), int(q.get("i", -1))

                    def playable(cancelled):
                        src = app.archives.video(arc, i, cancelled)
                        return transcode.video(src, app.cache_dir, cancelled) if transcode.needs_transcode(src) else src
                    out = app.archives.ready(arc, i, "video")
                    if out and transcode.needs_transcode(out):
                        out = transcode.cached(out, app.cache_dir)
                    out = out or self._queued("video", (str(arc), i), playable)
                    if not out:
                        return self._error("這個影片轉不了檔", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return self._send_file(out, None, "private, max-age=86400")
                if url.path in ("/api/file", "/api/preview", "/api/video"):
                    trash = q.get("trash") == "1"
                    src = app.lib.file_path(q.get("path", ""), trash=trash)
                    if url.path == "/api/video" and transcode.needs_transcode(src):
                        out = transcode.cached(src, app.cache_dir) or self._queued(
                            "video", str(src), lambda cancelled: transcode.video(src, app.cache_dir, cancelled))
                        if not out:
                            return self._error("這個影片轉不了檔", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                        return self._send_file(out, "video/mp4", "private, max-age=86400")
                    if url.path == "/api/preview":
                        size = max(64, min(int(q.get("size", 1600)), 4096))
                        if ready(src, app.cache_dir, size):
                            out = preview(src, app.cache_dir, size)
                        else:
                            out = self._queued("preview", (str(src), size),
                                               lambda cancelled: preview(src, app.cache_dir, size, cancelled))
                        if out:
                            return self._send_file(out, "image/jpeg", "private, max-age=86400")
                        if media_kind(src.name) == "video":
                            return self._error("無法產生影片縮圖", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return self._send_file(src)
                return self._error("not found", HTTPStatus.NOT_FOUND)
            except (Gone, Cancelled):
                self.close_connection = True  # 沒有人在等,不用回應
            except Full:
                return self._error("排隊已滿，請稍後再試", HTTPStatus.SERVICE_UNAVAILABLE)
            except SwipeError as e:
                return self._error(str(e), HTTPStatus.NOT_FOUND)
            except ValueError as e:
                return self._error(str(e))

        def do_POST(self):
            url = urlparse(self.path)
            body = self._body()
            if body is None:
                return
            try:
                if url.path == "/api/login":
                    token = app.auth.login(body.get("username"), body.get("password"), self.client_address[0])
                    return self._json({"ok": True}, cookie=self._cookie(token, SESSION_SECONDS))
                user = app.auth.user_for(self._token())
                if not user:
                    return self._unauthorized()
                if self._auth_post(url.path, body, user):
                    return
            except AuthError as e:
                return self._error(str(e), e.status)
            lib = app.lib
            try:
                if url.path == "/api/archive-passwords":
                    if not user["admin"]:
                        return self._error("只有管理員可以管理密碼清單", HTTPStatus.FORBIDDEN)
                    app.passwords.set(body.get("passwords"))
                    return self._json({"count": len(app.passwords.items)})
                if url.path == "/api/decide":
                    return self._json(lib.decide(body.get("path", ""), body.get("decision", ""), body.get("target")))
                if url.path == "/api/trash-item":
                    return self._json(lib.trash(body.get("path", "")))
                if url.path == "/api/move":
                    files, folders = body.get("files") or [], body.get("folders") or []
                    if not all(isinstance(x, list) and all(isinstance(p, str) for p in x) for x in (files, folders)):
                        return self._error("files 和 folders 必須是路徑清單")
                    if not isinstance(body.get("target"), str):
                        return self._error("需要 target")
                    if folders:  # 刪到一半時資料夾換了位置,剩下的會找不到
                        app.bulk.check_idle()
                    return self._json(lib.move_many(files, folders, body["target"], body.get("settle") is True))
                if url.path == "/api/trash-folder":
                    app.bulk.check_idle()
                    folder = body.get("path", "")
                    return self._json(app.bulk.start("folder", folder, lib.trash_folder(folder, body.get("files"))))
                if url.path == "/api/bulk/stop":
                    app.bulk.stop()
                    return self._json({"ok": True})
                if url.path == "/api/duplicates/start":
                    app.dupes.start(body.get("folder", ""))
                    return self._json({"ok": True})
                if url.path == "/api/duplicates/stop":
                    app.dupes.stop()
                    return self._json({"ok": True})
                if url.path == "/api/duplicates/trash":
                    job = app.dupes.remove(body.get("run"), body.get("ids"))
                    return self._json(app.bulk.start("duplicates", app.dupes.result(False)["folder"], job))
                if url.path == "/api/decide-all":
                    folder, decision = body.get("folder", ""), body.get("decision")
                    if decision == KEEP:
                        return self._json({"count": lib.keep_all(folder)})
                    if decision != TRASH:
                        return self._error(f"未知的決定: {decision!r}")
                    return self._json(app.bulk.start("trash", folder, lib.trash_all(folder)))
                if url.path == "/api/undo":
                    return self._json({"item": lib.undo()})
                if url.path == "/api/restore":
                    if body.get("all"):
                        app.bulk.check_idle()
                        return self._json(lib.restore_all())
                    return self._json(lib.restore(body.get("path", "")))
                if url.path == "/api/purge":
                    if body.get("confirm") != "DELETE":
                        return self._error("需要 confirm=DELETE")
                    return self._json(app.bulk.start("purge", "", lib.purge()))
                if url.path == "/api/reset-kept":
                    return self._json({"reset": lib.reset_kept(body.get("folder", ""))})
                if url.path == "/api/rescan":
                    app.bulk.check_idle()  # 刪除中掃描的結果一直是舊的,會重來很多次
                    if not app.scanning.acquire(timeout=60):  # 可能剛好在自動掃描
                        return self._error("正在掃描中", HTTPStatus.CONFLICT)
                    try:
                        n = app.scan()
                        return self._json({"total": n, "followed": lib.followed, "rev": lib.rev})
                    finally:
                        app.scanning.release()
                return self._error("not found", HTTPStatus.NOT_FOUND)
            except SwipeError as e:
                return self._error(str(e), HTTPStatus.CONFLICT)

    return Handler


def show_admin(password: str) -> None:
    print(f"swipe-sort: 管理員帳號: {ADMIN}\n"
          f"swipe-sort: 管理員密碼: {password}\n"
          "swipe-sort: 密碼只會顯示這一次,登入後請更改", flush=True)


def main(argv: list[str] | None = None) -> None:
    env = os.environ
    ap = argparse.ArgumentParser(prog="swipe-sort", description="左滑刪除、右滑保留,整理資料夾裡的圖片和影片")
    ap.add_argument("--root", default=env.get("SWIPE_ROOT"), help="要整理的父資料夾(會掃描所有子資料夾)")
    ap.add_argument("--data", default=env.get("SWIPE_DATA", "./data"), help="存放資料庫和預覽快取的資料夾")
    ap.add_argument("--host", default=env.get("SWIPE_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(env.get("SWIPE_PORT", 8080)))
    ap.add_argument("--reset-admin", action="store_true", help="重設 admin 的密碼,輸出新密碼後結束")
    args = ap.parse_args(argv)
    if args.reset_admin:
        data = Path(args.data).resolve()
        if not data.is_dir():
            ap.error(f"資料夾不存在: {data}")
        try:
            show_admin(Auth(data).reset_admin())
        except AuthError as e:
            sys.exit(str(e))
        return
    if not args.root:
        ap.error("請用 --root 或 SWIPE_ROOT 指定要整理的資料夾")

    data = Path(args.data).resolve()
    data.mkdir(parents=True, exist_ok=True)
    try:
        lib = Library(args.root, data / "swipe.db", scan=False)
        auth = Auth(data)
        password = auth.ensure_admin(env.get("SWIPE_PASSWORD") or None)
    except (SwipeError, AuthError) as e:
        sys.exit(str(e))
    if password:
        show_admin(password)
    app = App(lib, data, auth)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    srv.daemon_threads = True

    def first_scan():
        with app.scanning:
            try:
                n = app.scan()
            except (OSError, SwipeError):
                return  # 已經印出來了,打開網頁時會再試
        print(f"swipe-sort: 掃描完成,共 {n} 個檔案", flush=True)

    threading.Thread(target=first_scan, daemon=True).start()
    print(f"swipe-sort: {lib.root} 掃描中, http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
