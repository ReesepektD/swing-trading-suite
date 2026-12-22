"""
Tests for the login layer.

These cover the parts that decide whether the sorter is safe to put on a LAN:
password hashing, credential loading and file permissions, session and CSRF
validation, and login throttling.
"""

import os
import tempfile
import time
import unittest
from pathlib import Path

from video_sorter import auth


class TestPasswordHashing(unittest.TestCase):
    def test_a_password_verifies_against_its_own_hash(self):
        encoded = auth.hash_password("nebula drift 99")
        self.assertTrue(auth.verify_password("nebula drift 99", encoded))

    def test_a_wrong_password_does_not_verify(self):
        encoded = auth.hash_password("nebula drift 99")
        self.assertFalse(auth.verify_password("nebula drift 98", encoded))
        self.assertFalse(auth.verify_password("Nebula drift 99", encoded))
        self.assertFalse(auth.verify_password("", encoded))

    def test_the_same_password_hashes_differently_every_time(self):
        # A per-password salt means identical passwords are not identifiable
        # from the stored hashes, and one rainbow table cannot serve both.
        first = auth.hash_password("same")
        second = auth.hash_password("same")
        self.assertNotEqual(first, second)
        self.assertTrue(auth.verify_password("same", first))
        self.assertTrue(auth.verify_password("same", second))

    def test_the_hash_records_its_own_parameters(self):
        encoded = auth.hash_password("x")
        scheme, n, r, p = encoded.split(auth.SEPARATOR)[:4]
        self.assertEqual(scheme, "scrypt")
        self.assertEqual((int(n), int(r), int(p)),
                         (auth.SCRYPT_N, auth.SCRYPT_R, auth.SCRYPT_P))

    def test_a_hash_made_with_older_parameters_still_verifies(self):
        # Raising the cost later must not lock existing users out, because
        # each hash carries the parameters it was made with.
        import hashlib
        salt = b"0123456789abcdef"
        derived = hashlib.scrypt(b"cheap", salt=salt, n=16384, r=8, p=1, dklen=32)
        weaker = auth.SEPARATOR.join(
            ["scrypt", "16384", "8", "1", auth._b64encode(salt), auth._b64encode(derived)]
        )
        self.assertLess(16384, auth.SCRYPT_N)
        self.assertTrue(auth.verify_password("cheap", weaker))

    def test_a_hash_survives_a_shell_dotenv_and_docker_compose(self):
        # Regression: the hash used '$' as its separator and standard base64.
        # Docker Compose interpolates '$' in environment values, so a hash
        # like "scrypt$32768$8$..." reached the container as "scrypt2768..."
        # and every login failed with nothing in the logs to explain it.
        encoded = auth.hash_password("terramaster-99")
        self.assertRegex(encoded, r"^[A-Za-z0-9_:-]+$")
        for hostile in "$+/= \\'\"`":
            self.assertNotIn(hostile, encoded, f"{hostile!r} is unsafe to paste")

    def test_a_hash_written_with_the_old_separator_still_verifies(self):
        # Anyone who generated a hash before the format changed keeps working.
        import base64, hashlib
        salt = b"0123456789abcdef"
        derived = hashlib.scrypt(b"legacy", salt=salt, n=16384, r=8, p=1, dklen=32)
        legacy = "$".join(["scrypt", "16384", "8", "1",
                           base64.b64encode(salt).decode(),
                           base64.b64encode(derived).decode()])
        self.assertTrue(auth.verify_password("legacy", legacy))
        self.assertFalse(auth.verify_password("wrong", legacy))

    def test_a_malformed_hash_is_rejected_rather_than_crashing(self):
        for broken in ("", "not-a-hash", "scrypt$x$y$z$a$b",
                       "bcrypt$1$2$3$aaaa$bbbb", "scrypt$16384$8$1$!!!$!!!"):
            self.assertFalse(auth.verify_password("x", broken), broken)

    def test_an_empty_password_cannot_be_hashed(self):
        with self.assertRaises(ValueError):
            auth.hash_password("")


class TestCredentials(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.credentials = auth.Credentials("kory", auth.hash_password("orbital"))

    def test_correct_login_is_accepted(self):
        self.assertTrue(self.credentials.check("kory", "orbital"))

    def test_wrong_username_or_password_is_rejected(self):
        self.assertFalse(self.credentials.check("eve", "orbital"))
        self.assertFalse(self.credentials.check("kory", "wrong"))
        self.assertFalse(self.credentials.check("", ""))

    def test_non_ascii_input_is_rejected_not_crashed(self):
        # Regression: hmac.compare_digest raises on non-ASCII str, so typing
        # an accented character into the login form crashed the request.
        self.assertFalse(self.credentials.check("José", "orbital"))
        self.assertFalse(self.credentials.check("kory", "pässwörd"))

    def test_a_non_ascii_username_and_password_can_log_in(self):
        credentials = auth.Credentials("José", auth.hash_password("contraseña ✦"))
        self.assertTrue(credentials.check("José", "contraseña ✦"))
        self.assertFalse(credentials.check("Jose", "contraseña ✦"))

    def test_saved_credentials_round_trip(self):
        path = self.credentials.save(self.tmp / "auth.json")
        loaded = auth.Credentials.from_file(path)
        self.assertEqual(loaded.username, "kory")
        self.assertTrue(loaded.check("kory", "orbital"))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_credentials_file_is_not_readable_by_others(self):
        path = self.credentials.save(self.tmp / "auth.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_overwriting_an_existing_file_keeps_it_private(self):
        path = self.tmp / "auth.json"
        path.write_text("{}")
        path.chmod(0o644)  # Start world-readable.
        self.credentials.save(path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_missing_or_incomplete_file_is_reported_clearly(self):
        with self.assertRaises(auth.CredentialsMissing):
            auth.Credentials.from_file(self.tmp / "absent.json")
        (self.tmp / "partial.json").write_text('{"username": "kory"}')
        with self.assertRaises(auth.CredentialsMissing):
            auth.Credentials.from_file(self.tmp / "partial.json")
        (self.tmp / "broken.json").write_text("{not json")
        with self.assertRaises(auth.CredentialsMissing):
            auth.Credentials.from_file(self.tmp / "broken.json")

    def test_environment_credentials_prefer_a_hash(self):
        encoded = auth.hash_password("from-env")
        loaded = auth.Credentials.from_env({
            auth.ENV_USERNAME: "kory",
            auth.ENV_PASSWORD_HASH: encoded,
            auth.ENV_PASSWORD: "ignored",
        })
        self.assertTrue(loaded.check("kory", "from-env"))
        self.assertFalse(loaded.check("kory", "ignored"))

    def test_a_plaintext_environment_password_is_hashed_not_stored(self):
        loaded = auth.Credentials.from_env({
            auth.ENV_USERNAME: "kory", auth.ENV_PASSWORD: "plain",
        })
        self.assertTrue(loaded.check("kory", "plain"))
        self.assertNotIn("plain", loaded.password_hash)

    def test_no_environment_credentials_returns_none(self):
        self.assertIsNone(auth.Credentials.from_env({}))
        self.assertIsNone(auth.Credentials.from_env({auth.ENV_USERNAME: "kory"}))


class TestSessions(unittest.TestCase):
    def setUp(self):
        self.store = auth.SessionStore()

    def test_a_created_session_resolves(self):
        session_id, csrf = self.store.create("kory")
        self.assertEqual(self.store.get(session_id).username, "kory")
        self.assertTrue(self.store.validate_csrf(session_id, csrf))

    def test_an_unknown_or_missing_session_resolves_to_nothing(self):
        self.assertIsNone(self.store.get("made-up"))
        self.assertIsNone(self.store.get(None))
        self.assertIsNone(self.store.get(""))

    def test_the_csrf_token_of_another_session_is_refused(self):
        first, _ = self.store.create("kory")
        _, other_csrf = self.store.create("kory")
        self.assertFalse(self.store.validate_csrf(first, other_csrf))
        self.assertFalse(self.store.validate_csrf(first, None))

    def test_a_non_ascii_csrf_token_is_refused_not_crashed(self):
        session_id, _ = self.store.create("kory")
        self.assertFalse(self.store.validate_csrf(session_id, "tökén"))

    def test_revoking_ends_the_session(self):
        session_id, _ = self.store.create("kory")
        self.store.revoke(session_id)
        self.assertIsNone(self.store.get(session_id))

    def test_an_expired_session_stops_resolving(self):
        store = auth.SessionStore(ttl_seconds=-1)
        session_id, csrf = store.create("kory")
        self.assertIsNone(store.get(session_id))
        self.assertFalse(store.validate_csrf(session_id, csrf))

    def test_the_store_does_not_grow_without_bound(self):
        store = auth.SessionStore(max_sessions=4)
        ids = [store.create("kory")[0] for _ in range(10)]
        live = [i for i in ids if store.get(i) is not None]
        self.assertLessEqual(len(live), 4)
        # The most recent login always survives.
        self.assertIsNotNone(store.get(ids[-1]))


class TestThrottle(unittest.TestCase):
    def test_a_client_locks_out_after_repeated_failures(self):
        throttle = auth.LoginThrottle(max_failures=3, lockout=60)
        self.assertEqual(throttle.locked_for("10.0.0.5"), 0.0)
        for _ in range(3):
            throttle.record_failure("10.0.0.5")
        self.assertGreater(throttle.locked_for("10.0.0.5"), 0)

    def test_one_client_locking_out_does_not_affect_another(self):
        throttle = auth.LoginThrottle(max_failures=2, lockout=60)
        for _ in range(2):
            throttle.record_failure("10.0.0.5")
        self.assertGreater(throttle.locked_for("10.0.0.5"), 0)
        self.assertEqual(throttle.locked_for("10.0.0.6"), 0.0)

    def test_a_successful_login_clears_the_record(self):
        throttle = auth.LoginThrottle(max_failures=3, lockout=60)
        throttle.record_failure("10.0.0.5")
        throttle.record_failure("10.0.0.5")
        throttle.record_success("10.0.0.5")
        throttle.record_failure("10.0.0.5")
        self.assertEqual(throttle.locked_for("10.0.0.5"), 0.0)

    def test_clients_with_no_recent_failures_are_forgotten(self):
        throttle = auth.LoginThrottle(max_failures=3, lockout=60)
        for index in range(50):
            throttle.locked_for(f"10.0.0.{index}")
        self.assertEqual(throttle._failures, {})

    def test_failures_age_out_of_the_window(self):
        throttle = auth.LoginThrottle(max_failures=2, lockout=0.05)
        throttle.record_failure("10.0.0.5")
        throttle.record_failure("10.0.0.5")
        self.assertGreater(throttle.locked_for("10.0.0.5"), 0)
        time.sleep(0.08)
        self.assertEqual(throttle.locked_for("10.0.0.5"), 0.0)


class TestCookieParsing(unittest.TestCase):
    def test_cookies_are_split_on_semicolons(self):
        parsed = auth.parse_cookies("a=1; sorter_session=abc; b=2")
        self.assertEqual(parsed["sorter_session"], "abc")

    def test_an_absent_or_malformed_header_yields_nothing(self):
        self.assertEqual(auth.parse_cookies(None), {})
        self.assertEqual(auth.parse_cookies(""), {})
        self.assertEqual(auth.parse_cookies("novalue"), {})

    def test_a_value_containing_an_equals_sign_survives(self):
        self.assertEqual(auth.parse_cookies("t=ab=cd")["t"], "ab=cd")


if __name__ == "__main__":
    unittest.main()
