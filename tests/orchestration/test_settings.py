"""The settings: what is not exactly right ends the program with 64 before it listens, and no value is ever printed. No port here."""

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import place
from planeon_execution.orchestration import program

SECRET = "planted-value"


class SettingsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        for name in ("key", "token", "tls.crt", "tls.key", "ca.crt"):
            self.write(name, "k" * 32)
        self.api = {"organizationId": "tenant.a", "database": {"host": "127.0.0.1", "port": 1, "name": "n", "user": "u"},
                    "workflowsFile": os.path.join(place.FIXTURES, "workflows.json"), "digestKeyFile": "key", "healthPort": 8484,
                    "callPort": 8464, "callers": {"gateway.runtime": "token"}, "maxTaskSeconds": 60}

    def write(self, name, text, mode=0o600):
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(self.folder, name))
        with open(os.path.join(self.folder, name), "w") as out:
            out.write(text)
        os.chmod(os.path.join(self.folder, name), mode)

    def read(self, found, calls=True, arguments=(), **environ):
        """The settings, or what the program printed at its end."""
        self.write("settings.json", found if isinstance(found, str) else json.dumps(found))
        said = io.StringIO()
        more = {"callers", "maxTaskSeconds"} if calls else {"knowledge", "model"}
        with mock.patch.dict(os.environ, {"PLANEON_SETTINGS_DIR": self.folder, **environ}), \
                mock.patch("sys.argv", ["app.py", *arguments]), contextlib.redirect_stderr(said):
            try:
                with program.starting():
                    return program.settings(more, {"maxTaskSeconds": (1, 86400)} if calls else {}, calls=calls)
            except SystemExit as end:
                self.assertEqual(end.code, 64)
        self.assertNotIn(SECRET, said.getvalue())
        self.assertNotIn(self.folder, said.getvalue())
        return said.getvalue().removeprefix("SETTING_REFUSED ").rstrip("\n")

    def test_the_least_that_is_needed(self):
        found = self.read(self.api)
        self.assertEqual((found["listenAddress"], found["tls"]), ("127.0.0.1", None))
        self.assertEqual(found["callers"], {"gateway.runtime": os.path.join(self.folder, "token")})
        self.assertEqual(found["digestKey"], b"k" * 32)

    def test_refusals_of_a_program_that_takes_calls(self):
        database = self.api["database"]
        both = {"tlsCertificateFile": "tls.crt", "tlsKeyFile": "tls.key"}
        for rule, more in (
                ("ADDRESS_NEEDS_TLS", {"listenAddress": "0.0.0.0"}), ("ADDRESS_NEEDS_TLS", {"listenAddress": "::"}),
                ("ADDRESS_NEEDS_TLS", {"listenAddress": "127.0.0.2"}), ("ADDRESS_FORM", {"listenAddress": "localhost"}),
                ("ADDRESS_FORM", {"listenAddress": ""}), ("ADDRESS_FORM", {"listenAddress": 0}),
                ("TLS_NEEDS_BOTH_FILES", {"listenAddress": "0.0.0.0", "tlsKeyFile": "tls.key"}),
                ("TLS_NEEDS_BOTH_FILES", {"tlsCertificateFile": "tls.crt"}),
                ("SSLError", both), ("FileNotFoundError", {**both, "tlsKeyFile": SECRET}), ("FILE_NAME", {**both, "tlsKeyFile": ""}),
                ("SETTINGS_MEMBERS", {SECRET: 1}), ("SETTINGS_MEMBERS", {"trustedCaFile": "ca.crt"}), ("SETTINGS_MEMBERS", {"port": 8464}),
                ("SETTING_OUT_OF_RANGE callPort", {"callPort": 443}), ("SETTING_OUT_OF_RANGE healthPort", {"healthPort": True}),
                ("DATABASE_NEEDS_TLS", {"database": {**database, "host": "planeon-database"}}),
                ("DATABASE_FORM", {"database": {**database, "host": "/run,planeon-database"}}),
                ("DATABASE_MEMBERS", {"database": {**database, "sslmode": "disable"}}),
                ("SSLError", {"database": {**database, "authorityFile": "ca.crt"}}),
                ("CALLER_FORM", {"callers": {SECRET + "!": "token"}}), ("CALLER_FORM", {"callers": ["token"]}),
                ("DIGEST_KEY_TOO_SHORT", {"digestKeyFile": "short"}), ("ORGANIZATION_FORM", {"organizationId": SECRET + "!"})):
            self.write("short", "k" * 31)
            with self.subTest(rule + str(more)):
                self.assertEqual(self.read({**self.api, **more}), rule)

    def test_files_with_a_secret(self):
        more = {"tlsCertificateFile": "tls.crt", "tlsKeyFile": "tls.key", "database": {**self.api["database"], "passwordFile": "password"}}
        self.write("password", "p")
        for name in ("key", "password", "tls.key"):
            for mode, good in ((0o400, True), (0o440, True), (0o600, True), (0o640, True),
                               (0o644, False), (0o604, False), (0o601, False), (0o660, False), (0o650, False)):
                with self.subTest("%s %o" % (name, mode)):
                    os.chmod(os.path.join(self.folder, name), mode)
                    # The certificate is none, and that is what is said once every secret is closed.
                    self.assertEqual(self.read({**self.api, **more}), "SSLError" if good else "SECRET_OPEN_TO_OTHERS")
            os.chmod(os.path.join(self.folder, name), 0o600)
        token = os.path.join(self.folder, "token")
        for text, mode, good in (("t" * 32 + "\n", 0o440, True), ("t" * 512, 0o600, True), ("t" * 32, 0o644, False), ("t" * 31, 0o600, False),
                                 ("t" * 513, 0o600, False), ("t" * 32 + " ", 0o600, False), ("t" * 40 + "\u0131", 0o600, False)):
            with self.subTest("%d %o" % (len(text), mode)):
                self.write("token", text, mode)
                if good:
                    self.assertEqual(program.read_token(token), text.rstrip("\n"))
                else:
                    self.assertRaises(program.Refused, program.read_token, token)

    def test_refusals_before_the_file(self):
        self.assertEqual(self.read(self.api, arguments=["settings.json"]), "NO_ARGUMENTS")
        self.assertEqual(self.read(self.api, PGHOST=SECRET), "ENVIRONMENT_REFUSED")
        self.assertEqual(self.read(self.api, PLANEON_SETTINGS_DIR=""), "SETTINGS_FOLDER")
        self.assertEqual(self.read(self.api, PLANEON_SETTINGS_DIR=self.folder + "/none"), "FileNotFoundError")
        self.assertEqual(self.read('{"a": 1, "a": 2}'), "SETTING_TWICE")
        self.assertEqual(self.read("{" + SECRET), "JSONDecodeError")
        self.assertEqual(self.read("[]"), "SETTINGS_MEMBERS")

    def test_a_program_with_health_alone(self):
        one = {name: value for name, value in self.api.items() if name not in ("callPort", "callers", "maxTaskSeconds")}
        one.update(knowledge={"address": "a", "tokenFile": "token"}, model={"address": "a", "tokenFile": "token", "name": "m"})
        found = self.read({**one, "listenAddress": "0.0.0.0", "trustedCaFile": "ca.crt"}, calls=False)
        self.assertEqual(found["trustedCaFile"], os.path.join(self.folder, "ca.crt"))
        self.assertEqual(found["model"]["tokenFile"], os.path.join(self.folder, "token"))
        for more in ({"knowledge": {**one["knowledge"], "checkCertificate": False}}, {"model": {**one["model"], "trustedCaFile": "none"}},
                     {"model": {"address": "a", "tokenFile": "token"}}, {"knowledge": "a"}):
            with self.subTest(str(more)):
                self.assertEqual(self.read({**one, **more}, calls=False), "SERVICE_MEMBERS")
        for more in ({"callPort": 8464}, {"tlsCertificateFile": "tls.crt", "tlsKeyFile": "tls.key"}):
            with self.subTest(str(more)):
                self.assertEqual(self.read({**one, **more}, calls=False), "SETTINGS_MEMBERS")


class HealthTest(unittest.TestCase):
    def test_what_the_health_port_says(self):
        for word, method, path, status, body in (
                (None, "GET", "/health/live", "200 OK", {"status": "alive"}), ("GONE", "GET", "/health/live", "200 OK", {"status": "alive"}),
                (None, "GET", "/health/ready", "200 OK", {"status": "ready"}),
                ("GONE", "GET", "/health/ready", "503 Service Unavailable", {"status": "not_ready", "reasonCode": "GONE"}),
                (None, "POST", "/health/ready", "405 Method Not Allowed", None), (None, "HEAD", "/health/live", "405 Method Not Allowed", None),
                (None, "GET", "/health", "404 Not Found", None), (None, "GET", "/runtime/v1/tasks", "404 Not Found", None),
                (None, "GET", "/health/ready/", "404 Not Found", None)):
            with self.subTest(method + path + str(word)):
                got = []
                raw = b"".join(program.health(lambda: word)({"REQUEST_METHOD": method, "PATH_INFO": path},
                                                             lambda status, headers: got.append(status)))
                self.assertEqual((got, json.loads(raw) if raw else None), ([status], body))

    def test_ready_is_asked_seldom_and_by_one_alone(self):
        asked, inside, go = [], threading.Event(), threading.Event()

        def why_not():
            asked.append(1)
            if len(asked) == 3:
                inside.set()
                go.wait(5)
            return "WORD_%d" % len(asked)
        application = program.health(why_not)

        def ready():
            return json.loads(b"".join(application({"REQUEST_METHOD": "GET", "PATH_INFO": "/health/ready"}, lambda *_: None)))["reasonCode"]
        with mock.patch.object(program, "_HEALTH_PAUSE", 0.5):
            self.assertEqual([ready() for _ in range(5)], ["WORD_1"] * 5)
            time.sleep(0.6)
            self.assertEqual([ready() for _ in range(5)], ["WORD_2"] * 5)
            time.sleep(0.6)
            slow = threading.Thread(target=ready, daemon=True)
            slow.start()
            self.assertTrue(inside.wait(5))
            begun = time.monotonic()
            self.assertEqual(ready(), "WORD_2")
            self.assertLess(time.monotonic() - begun, 1)
            go.set()
            slow.join(5)
            self.assertEqual((ready(), len(asked)), ("WORD_3", 3))

    def test_a_question_that_hangs_is_a_no(self):
        inside, go = threading.Event(), threading.Event()

        def why_not():
            inside.set()
            go.wait(5)

        def ready():
            return json.loads(b"".join(application({"REQUEST_METHOD": "GET", "PATH_INFO": "/health/ready"}, lambda *_: None)))

        def hang():
            inside.clear()
            go.clear()
            slow = threading.Thread(target=ready, daemon=True)
            slow.start()
            self.assertTrue(inside.wait(5))
            return slow
        good, no = {"status": "ready"}, {"status": "not_ready", "reasonCode": "DATABASE_UNAVAILABLE"}
        with mock.patch.object(program, "_HEALTH_PAUSE", 0), mock.patch.object(program, "_HEALTH_LATE", 0.5, create=True):
            application = program.health(why_not)
            slow, begun = hang(), time.monotonic()
            self.assertEqual(ready(), no)  # nobody has a word yet, and nobody waits for it without an end
            self.assertLess(time.monotonic() - begun, 3)
            go.set()
            slow.join(5)
            self.assertEqual(ready(), good)
            slow = hang()
            self.assertEqual(ready(), good)
            time.sleep(0.6)
            self.assertEqual(ready(), no)
            go.set()
            slow.join(5)
            self.assertEqual(ready(), good)


if __name__ == "__main__":
    unittest.main()
