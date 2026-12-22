"""
Tests for the HTTP layer, against a real server on a real socket.

The service logic is covered elsewhere; these cover what only shows up on the
wire — status codes, cookie flags, keep-alive framing, the login flow — which
is where the bugs that reached a browser actually lived.
"""

import http.client
import json
import os
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

from video_sorter import auth, organizer, server

PASSWORD = "terramaster-99"


class LiveServerCase(unittest.TestCase):
    """Starts a real server on an ephemeral port for each test."""

    with_login = True

    @classmethod
    def setUpClass(cls):
        # Hashing is deliberately slow; do it once for the whole class.
        cls.credentials = auth.Credentials("kory", auth.hash_password(PASSWORD))

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)
        self.root = self.tmp / "library"
        self.root.mkdir()
        for name in ("alpha.mp4", "beta.mkv"):
            (self.root / name).write_bytes(b"\0" * 64)

        patcher = unittest.mock.patch.object(organizer, "JOURNAL_DIR", self.tmp / "journals")
        patcher.start()
        self.addCleanup(patcher.stop)

        self.httpd = server.build_server(
            self.root, port=0, use_cache=False,
            credentials=self.credentials if self.with_login else None,
        )
        self.port = self.httpd.server_address[1]
        thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    # -- helpers ----------------------------------------------------------

    def connect(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        return connection

    def request(self, method, path, body=None, headers=None, connection=None):
        connection = connection or self.connect()
        payload = json.dumps(body).encode() if body is not None else None
        merged = {"Content-Type": "application/json", **(headers or {})}
        connection.request(method, path, body=payload, headers=merged)
        response = connection.getresponse()
        raw = response.read()
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw.decode("utf-8", "replace")
        return response, data

    def login(self, username="kory", password=PASSWORD):
        response, data = self.request(
            "POST", "/api/login", {"username": username, "password": password}
        )
        return response, data

    def signed_in_headers(self):
        """Log in and return headers carrying both the cookie and CSRF token."""
        response, _ = self.login()
        self.assertEqual(response.status, 200)
        cookie = response.getheader("Set-Cookie").split(";")[0]
        _, page = self.request("GET", "/", headers={"Cookie": cookie})
        token = page.split('data-token="')[1].split('"')[0]
        self.assertTrue(token)
        return {"Cookie": cookie, auth.CSRF_HEADER: token}


class TestLoginFlow(LiveServerCase):
    def test_an_anonymous_visitor_gets_the_airlock_not_the_app(self):
        response, page = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn("Airlock", page)
        self.assertNotIn('data-token="', page)

    def test_the_api_refuses_an_anonymous_caller(self):
        for method, path in (("GET", "/api/health"), ("POST", "/api/scan"),
                             ("POST", "/api/plan"), ("POST", "/api/apply"),
                             ("GET", "/api/browse")):
            response, _ = self.request(method, path, {} if method == "POST" else None)
            self.assertEqual(response.status, 401, f"{method} {path}")

    def test_wrong_username_and_wrong_password_are_indistinguishable(self):
        bad_password, first = self.login(password="nope")
        bad_username, second = self.login(username="eve")
        self.assertEqual((bad_password.status, bad_username.status), (401, 401))
        self.assertEqual(first, second)

    def test_a_non_ascii_login_attempt_is_a_clean_refusal(self):
        # Regression: this raised inside hmac.compare_digest and killed the
        # connection instead of answering.
        response, data = self.login(username="José", password="contraseña")
        self.assertEqual(response.status, 401)
        self.assertIn("error", data)

    def test_the_session_cookie_is_locked_down(self):
        response, _ = self.login()
        cookie = response.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/", cookie)
        self.assertNotIn("Secure", cookie)  # plain HTTP here; TLS adds it

    def test_a_cookie_without_the_csrf_token_is_not_enough(self):
        headers = self.signed_in_headers()
        response, _ = self.request("GET", "/api/health", headers={"Cookie": headers["Cookie"]})
        self.assertEqual(response.status, 403)
        wrong = {**headers, auth.CSRF_HEADER: "guess"}
        response, _ = self.request("GET", "/api/health", headers=wrong)
        self.assertEqual(response.status, 403)

    def test_a_cross_origin_request_is_refused_even_with_both_secrets(self):
        headers = {**self.signed_in_headers(), "Origin": "https://evil.example"}
        response, _ = self.request("GET", "/api/health", headers=headers)
        self.assertEqual(response.status, 403)

    def test_signing_in_opens_the_api(self):
        response, data = self.request("GET", "/api/health", headers=self.signed_in_headers())
        self.assertEqual(response.status, 200)
        self.assertTrue(data["auth_enabled"])
        self.assertEqual(data["root"], str(self.root))

    def test_signing_out_ends_the_session(self):
        headers = self.signed_in_headers()
        response, _ = self.request("POST", "/api/logout", {}, headers)
        self.assertEqual(response.status, 200)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
        response, _ = self.request("GET", "/api/health", headers=headers)
        self.assertEqual(response.status, 401)

    def test_repeated_failures_lock_the_client_out(self):
        for _ in range(auth.MAX_FAILURES):
            self.assertEqual(self.login(password="guess")[0].status, 401)
        self.assertEqual(self.login(password="guess")[0].status, 429)
        # Even the right password waits out the lockout.
        self.assertEqual(self.login()[0].status, 429)


class TestWireBehaviour(LiveServerCase):
    def test_a_rejected_post_does_not_poison_the_connection(self):
        # Regression: a refused POST left its body unread, so on a keep-alive
        # connection the next request was parsed starting from those bytes and
        # arrived as the method "{}GET" — answered with 501.
        connection = self.connect()
        response, _ = self.request("POST", "/api/scan", {"path": "x"}, connection=connection)
        self.assertEqual(response.status, 401)
        response, page = self.request("GET", "/", connection=connection)
        self.assertEqual(response.status, 200)
        self.assertIn("Airlock", page)

    def test_logout_then_reload_works_on_one_connection(self):
        headers = self.signed_in_headers()
        connection = self.connect()
        response, _ = self.request("POST", "/api/logout", {}, headers, connection)
        self.assertEqual(response.status, 200)
        response, page = self.request("GET", "/", connection=connection)
        self.assertEqual(response.status, 200)
        self.assertIn("Airlock", page)

    def test_pages_forbid_inline_script(self):
        response, _ = self.request("GET", "/")
        policy = response.getheader("Content-Security-Policy")
        self.assertIn("script-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")

    def test_served_pages_contain_no_inline_script_or_style(self):
        headers = self.signed_in_headers()
        for cookie in (None, headers["Cookie"]):
            _, page = self.request("GET", "/", headers={"Cookie": cookie} if cookie else None)
            self.assertNotIn("<script>", page)
            self.assertNotIn("<style", page)
            self.assertNotIn(' style="', page)

    def test_static_files_cannot_be_used_to_read_outside_the_static_folder(self):
        for path in ("/static/../server.py", "/static/%2e%2e/auth.py", "/static/../../README.md"):
            response, _ = self.request("GET", path)
            self.assertEqual(response.status, 404, path)

    def test_malformed_json_is_a_400_not_a_crash(self):
        connection = self.connect()
        connection.request("POST", "/api/login", body=b"{not json",
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        response.read()
        self.assertEqual(response.status, 400)

    def test_scan_plan_and_apply_through_the_api(self):
        headers = self.signed_in_headers()
        response, scanned = self.request(
            "POST", "/api/scan", {"path": str(self.root), "probe": False}, headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(scanned["summary"]["count"], 2)

        body = {"paths": [f["path"] for f in scanned["files"]],
                "destination": str(self.root / "Sorted"), "rule": "extension", "action": "move"}
        response, plan = self.request("POST", "/api/plan", body, headers)
        self.assertEqual(plan["buckets"], {"MKV": 1, "MP4": 1})
        self.assertTrue((self.root / "alpha.mp4").exists())  # planning moved nothing

        response, result = self.request("POST", "/api/apply", body, headers)
        self.assertEqual(len(result["succeeded"]), 2)
        self.assertTrue((self.root / "Sorted" / "MP4" / "alpha.mp4").exists())
        self.assertTrue(Path(result["journal"]).is_file())

    def test_the_api_cannot_be_pointed_outside_the_root(self):
        headers = self.signed_in_headers()
        outside = self.tmp / "outside"
        outside.mkdir()
        response, _ = self.request("POST", "/api/scan", {"path": str(outside)}, headers)
        self.assertEqual(response.status, 403)
        body = {"paths": [str(self.root / "alpha.mp4")], "destination": str(outside),
                "rule": "flat", "action": "move"}
        response, _ = self.request("POST", "/api/apply", body, headers)
        self.assertEqual(response.status, 403)
        self.assertTrue((self.root / "alpha.mp4").exists())

    def test_a_sort_is_refused_when_it_could_not_be_journalled(self):
        # Without a journal the sort could never be undone, so it must not start.
        blocker = self.tmp / "not-a-directory"
        blocker.write_text("")
        headers = self.signed_in_headers()
        body = {"paths": [str(self.root / "alpha.mp4")],
                "destination": str(self.root / "Sorted"), "rule": "flat", "action": "move"}
        with unittest.mock.patch.object(organizer, "JOURNAL_DIR", blocker / "journals"):
            response, data = self.request("POST", "/api/apply", body, headers)
        self.assertEqual(response.status, 500)
        self.assertIn("undo journal", data["error"])
        self.assertIn("nothing was moved", data["error"])
        self.assertTrue((self.root / "alpha.mp4").exists())
        self.assertFalse((self.root / "Sorted" / "alpha.mp4").exists())


class TestWithoutLogin(LiveServerCase):
    with_login = False

    def test_loopback_without_a_login_serves_the_app_directly(self):
        response, page = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn('data-token="', page)
        self.assertNotIn("Airlock", page)

    def test_the_csrf_token_is_still_required(self):
        response, _ = self.request("GET", "/")
        cookie = response.getheader("Set-Cookie").split(";")[0]
        response, _ = self.request("GET", "/api/health", headers={"Cookie": cookie})
        self.assertEqual(response.status, 403)


class TestStartupGuards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_a_network_bind_without_a_login_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            server.build_server(self._tmp.name, host="0.0.0.0", port=0)
        self.assertIn("without a login", str(caught.exception))

    def test_no_auth_must_be_asked_for_explicitly(self):
        httpd = server.build_server(self._tmp.name, host="0.0.0.0", port=0, allow_no_auth=True)
        httpd.server_close()

    def test_a_certificate_without_its_key_is_refused(self):
        with self.assertRaises(ValueError):
            server.build_server(self._tmp.name, port=0, tls_cert="cert.pem")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                     "root ignores directory permissions")
    def test_an_unwritable_journal_folder_is_reported(self):
        locked = Path(self._tmp.name) / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        with unittest.mock.patch.object(server, "JOURNAL_DIR", locked / "journals"):
            self.assertIsNotNone(server.journal_dir_problem())

    def test_a_writable_journal_folder_reports_no_problem(self):
        with unittest.mock.patch.object(server, "JOURNAL_DIR", Path(self._tmp.name) / "j"):
            self.assertIsNone(server.journal_dir_problem())


if __name__ == "__main__":
    unittest.main()
