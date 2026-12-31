import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from swipesort.auth import Auth
from swipesort.core import Library
from swipesort.jobs import Cancelled, Queue
from swipesort.server import App, make_handler


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        root = base / "media"
        (root / "sub").mkdir(parents=True)
        (root / "sub/v.mp4").write_bytes(bytes(range(256)) * 4)
        (root / "x.gif").write_bytes(b"GIF89a")
        self.lib = Library(root, base / "swipe.db")
        self.cookie = None
        self.app = App(self.lib, base, Auth(base))
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.admin_password = self.app.auth.ensure_admin()
        self.cookie = self.login("admin", self.admin_password)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.lib._db.close()
        self.tmp.cleanup()

    def bulk(self, path, body):
        """開始背景刪除,等它做完。"""
        t = self.get_json(path, body)
        for _ in range(500):
            r = self.get_json("/api/bulk")
            self.assertEqual(r["id"], t["id"])
            if not r["running"]:
                return r
            time.sleep(0.01)
        self.fail("沒有做完")

    def req(self, path, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        if self.cookie:
            r.add_header("Cookie", self.cookie)
        if data is not None and not r.has_header("Content-type"):
            r.add_header("Content-Type", "application/json")
        return urllib.request.urlopen(r)

    def get_json(self, path, body=None):
        with self.req(path, body) as r:
            return json.loads(r.read())

    def login(self, username, password):
        with self.req("/api/login", {"username": username, "password": password}) as r:
            cookie = r.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        return cookie.split(";")[0]

    def assert_status(self, status, *args, **kw):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.req(*args, **kw)
        self.assertEqual(cm.exception.code, status)

    def test_index_and_static(self):
        with self.req("/") as r:
            self.assertIn(b"swipe-sort", r.read().lower().replace(b"swipe sort", b"swipe-sort"))
        with self.req("/static/app.js") as r:
            self.assertEqual(r.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.req("/static/../core.py")
        self.assertEqual(cm.exception.code, 404)

    def test_flow(self):
        items = self.get_json("/api/queue")["items"]
        self.assertEqual([i["path"] for i in items], ["sub/v.mp4", "x.gif"])
        self.get_json("/api/decide", {"path": "sub/v.mp4", "decision": "trash"})
        trash = self.get_json("/api/trash")["items"]
        self.assertEqual(trash[0]["path"], "sub/v.mp4")
        with self.req("/api/file?path=sub/v.mp4&trash=1") as r:
            self.assertEqual(len(r.read()), 1024)
        self.assertEqual(self.get_json("/api/undo", {})["item"]["path"], "sub/v.mp4")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.req("/api/purge", {})
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual(self.get_json("/api/decide-all", {"folder": "sub", "decision": "keep"}), {"count": 1})
        self.assert_status(400, "/api/decide-all", {"folder": "", "decision": "maybe"})
        self.assertEqual(self.bulk("/api/decide-all", {"folder": "", "decision": "trash"})["count"], 1)
        r = self.bulk("/api/purge", {"confirm": "DELETE"})
        self.assertEqual((r["kind"], r["count"], r["freed"]), ("purge", 1, 6))
        self.cookie = None
        self.assert_status(401, "/api/bulk")
        self.assert_status(401, "/api/bulk/stop", {})

    def test_archive_passwords(self):
        self.get_json("/api/archive-passwords", {"passwords": ["a", "b"]})
        self.assertEqual(self.get_json("/api/archive-passwords"), {"passwords": ["a", "b"]})
        self.assert_status(409, "/api/archive-passwords", {"passwords": "a"})
        self.assert_status(400, "/api/queue?sort=size&after=x")

    def test_trash_item(self):
        self.get_json("/api/decide", {"path": "x.gif", "decision": "keep"})
        self.assertFalse(self.get_json("/api/trash-item", {"path": "x.gif"})["pending"])
        self.assertEqual(self.get_json("/api/trash")["items"][0]["path"], "x.gif")
        self.cookie = None
        self.assert_status(401, "/api/trash-item", {"path": "sub/v.mp4"})

    def test_leaving_cancels_transcode(self):
        """瀏覽器關掉連線後,排隊的要拿掉,做到一半的要停。"""
        (self.app.lib.root / "a.avi").write_bytes(b"x")
        (self.app.lib.root / "b.avi").write_bytes(b"x")
        q = self.app.queues["video"] = Queue(1, 5)
        started, stopped = [], threading.Event()

        def fake(src, cache, cancelled):
            started.append(src.name)
            while not cancelled():
                time.sleep(0.01)
            stopped.set()
            raise Cancelled

        def ask(name):
            c = socket.create_connection(self.srv.server_address)
            c.sendall(f"GET /api/video?path={name} HTTP/1.1\r\nHost: x\r\nCookie: {self.cookie}\r\n\r\n".encode())
            time.sleep(0.2)
            return c
        with mock.patch("swipesort.transcode.video", fake):
            a, b = ask("a.avi"), ask("b.avi")
            self.assertEqual(self.get_json("/api/jobs?path=b.avi")["ahead"], 1)
            self.assertEqual(self.get_json("/api/jobs")["video"], {"running": 1, "waiting": 1, "limit": 5})
            b.close()
            time.sleep(0.8)
            self.assertEqual(q.status()["waiting"], 0)
            a.close()
            self.assertTrue(stopped.wait(3))
        self.assertEqual(started, ["a.avi"])

    def test_duplicates_and_folder(self):
        for n in ("sub/x2.gif", "sub/x3.gif"):
            (self.lib.root / n).write_bytes(b"GIF89a")
        self.lib.scan()
        self.get_json("/api/duplicates/start", {"folder": ""})
        for _ in range(200):
            r = self.get_json("/api/duplicates")
            if not r["running"]:
                break
            time.sleep(0.02)
        self.assertEqual([len(g) for g in r["groups"]], [3])
        out = self.bulk("/api/duplicates/trash", {"run": r["run"], "ids": [i["id"] for i in r["groups"][0][1:]]})
        self.assertEqual(out["count"], 2)
        info = self.get_json("/api/folder-info?path=sub")
        self.assertEqual(self.bulk("/api/trash-folder", {"path": "sub", "files": info["files"]})["failed"], 0)
        self.assertFalse((self.lib.root / "sub").exists())
        self.cookie = None
        for path, body in (("/api/duplicates", None), ("/api/folder-info?path=sub", None),
                           ("/api/duplicates/trash", {}), ("/api/trash-folder", {}), ("/api/move", {})):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.req(path, body)
            self.assertEqual(e.exception.code, 401)

    def test_video_in_archive(self):
        import zipfile
        clip = bytes(range(256)) * 8
        with zipfile.ZipFile(self.lib.root / "a.zip", "w") as z:
            z.writestr("c.mp4", clip)
            z.writestr("d.jpg", b"x")
        self.lib.scan()
        self.assertEqual(self.get_json("/api/archive?path=a.zip")["items"][0]["kind"], "video")
        for _ in range(2):
            with self.req("/api/archive/video?path=a.zip&i=0", headers={"Range": "bytes=10-19"}) as r:
                self.assertEqual((r.status, r.headers["Content-Type"]), (206, "video/mp4"))
                self.assertEqual(r.read(), clip[10:20])
        self.assertIsNone(self.get_json("/api/jobs?path=a.zip&i=0")["ahead"])
        self.assert_status(404, "/api/archive/video?path=a.zip&i=1")
        self.assert_status(404, "/api/archive/preview?path=a.zip&i=0")
        self.cookie = None
        self.assert_status(401, "/api/archive/video?path=a.zip&i=0")

    def test_move_many(self):
        out = self.get_json("/api/move", {"files": ["sub/v.mp4"], "target": "new"})
        self.assertEqual((out["files"], out["failed"]), ([["sub/v.mp4", "new/v.mp4"]], []))
        self.assertIn("new/v.mp4", [i["path"] for i in self.get_json("/api/queue")["items"]])
        out = self.get_json("/api/move", {"folders": ["new"], "target": "sub"})
        self.assertEqual(out["folders"], [["new", "sub/new"]])
        self.assertEqual(self.get_json("/api/undo", {})["item"]["moved"], [["sub/new", "new"]])
        self.assertEqual(self.get_json("/api/undo", {})["item"]["batch"], 1)
        self.assert_status(400, "/api/move", {"files": "sub/v.mp4", "target": ""})
        self.assert_status(400, "/api/move", {"files": [1], "target": ""})
        self.assert_status(400, "/api/move", {"files": ["sub/v.mp4"]})

    def test_range(self):
        with self.req("/api/file?path=sub/v.mp4", headers={"Range": "bytes=10-19"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 10-19/1024")
            self.assertEqual(r.read(), bytes(range(10, 20)))
        with self.req("/api/file?path=sub/v.mp4", headers={"Range": "bytes=-4"}) as r:
            self.assertEqual(r.read(), bytes(range(252, 256)))

    def test_login_required(self):
        self.cookie = None
        for path in ("/api/me", "/api/queue", "/api/file?path=x.gif", "/api/preview?path=x.gif", "/api/users"):
            self.assert_status(401, path)
        self.assert_status(401, "/api/decide", {"path": "x.gif", "decision": "trash"})
        self.assert_status(401, "/api/users", {"username": "bob", "password": "bob-password"})
        with self.req("/") as r:
            self.assertIn(b"login-form", r.read())
        self.cookie = "swipe_session=wrong"
        self.assert_status(401, "/api/queue")

    def test_users(self):
        self.assertEqual(self.get_json("/api/me"), {"username": "admin", "admin": True})
        self.get_json("/api/users", {"username": "bob", "password": "bob-password"})
        self.assert_status(409, "/api/users", {"username": "bob", "password": "bob-password"})
        self.assert_status(400, "/api/users", {"username": "../x", "password": "bob-password"})
        self.assert_status(400, "/api/users", {"username": "eve", "password": "short"})
        self.assert_status(409, "/api/users/delete", {"username": "admin"})
        admin = self.cookie
        self.cookie = bob = self.login("bob", "bob-password")
        self.get_json("/api/queue")
        self.assert_status(403, "/api/users")
        self.assert_status(403, "/api/archive-passwords")
        self.assert_status(403, "/api/archive-passwords", {"passwords": []})
        for path in ("/api/users", "/api/users/delete", "/api/users/password"):
            self.assert_status(403, path, {"username": "admin", "password": "new-password"})
        self.cookie = admin
        self.get_json("/api/users/delete", {"username": "bob"})
        self.cookie = bob
        self.assert_status(401, "/api/queue")

    def test_change_password_and_logout(self):
        other = self.login("admin", self.admin_password)
        self.assert_status(403, "/api/password", {"old": "wrong", "new": "new-password"})
        self.get_json("/api/password", {"old": self.admin_password, "new": "new-password"})
        self.get_json("/api/queue")  # 目前的裝置維持登入
        mine, self.cookie = self.cookie, other
        self.assert_status(401, "/api/queue")
        self.assert_status(401, "/api/login", {"username": "admin", "password": self.admin_password})
        self.cookie = mine
        self.get_json("/api/logout", {})
        self.assert_status(401, "/api/queue")

    def test_login_throttle(self):
        for _ in range(5):
            self.assert_status(401, "/api/login", {"username": "nobody", "password": "x"})
        self.assert_status(429, "/api/login", {"username": "admin", "password": self.admin_password})

    def test_post_requires_json(self):
        self.assert_status(415, "/api/undo", {}, headers={"Content-type": "text/plain"})
        self.assert_status(400, "/api/undo", [])


if __name__ == "__main__":
    unittest.main()
