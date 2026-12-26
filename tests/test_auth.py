import json
import tempfile
import unittest
from pathlib import Path

from swipesort.auth import Auth, AuthError


class AuthTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_first_start_and_restart(self):
        a = Auth(self.dir)
        pw = a.ensure_admin()
        a.create("小明", "password-1")
        token = a.login("小明", "password-1", "c")
        for f in (a.users_file, a.sessions_file):
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(pw, a.users_file.read_text())
        self.assertNotIn(token, a.sessions_file.read_text())
        b = Auth(self.dir)
        self.assertIsNone(b.ensure_admin())  # 重新啟動不會再產生密碼
        self.assertTrue(b.login("admin", pw, "c"))
        self.assertEqual(b.user_for(token), {"username": "小明", "admin": False})

    def test_initial_password_from_env(self):
        a = Auth(self.dir)
        self.assertIsNone(a.ensure_admin("pw"))
        self.assertTrue(a.login("admin", "pw", "c"))

    def test_reset_admin_keeps_users(self):
        a = Auth(self.dir)
        old = a.ensure_admin()
        a.create("bob", "password-1")
        token = a.login("admin", old, "c")
        new = a.reset_admin()
        self.assertIsNone(a.user_for(token))
        with self.assertRaises(AuthError):
            a.login("admin", old, "c")
        self.assertTrue(a.login("admin", new, "c"))
        self.assertEqual([u["username"] for u in a.users()], ["admin", "bob"])

    def test_expired_session(self):
        a = Auth(self.dir)
        token = a.login("admin", a.ensure_admin(), "c")
        for s in a._sessions.values():
            s["expires"] = 0
        self.assertIsNone(a.user_for(token))

    def test_broken_users_file_stops(self):
        for text in ("{", "[]", json.dumps({"users": {"admin": {}}})):
            (self.dir / "users.json").write_text(text)
            with self.assertRaises(AuthError):
                Auth(self.dir)


if __name__ == "__main__":
    unittest.main()
