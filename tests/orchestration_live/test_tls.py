"""TLS in both directions, on 127.0.0.1: who is refused, and that a slow one holds up nobody."""

import contextlib
import gc
import io
import os
import socket
import ssl
import threading
import time
import unittest
import warnings
from unittest import mock

import psycopg

import pg
from certs import Certificates
from planeon_execution.orchestration import program, store
from planeon_execution.orchestration.answer import Neighbour, NoReply

TOKEN = "token-of-the-test-with-its-length"


def wait_for(what, seconds=5):
    end = time.monotonic() + seconds
    while not what():
        if time.monotonic() > end:
            raise AssertionError("waited in vain")
        time.sleep(0.01)


class TlsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.certificates = Certificates(cls)

    def setUp(self):
        self.said, self.seen = io.StringIO(), []
        redirect = contextlib.redirect_stderr(self.said)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.trust = program.trust(self.certificates.path("ca.crt"))

    def application(self, environ, start_response):
        self.seen.append(environ["PATH_INFO"])
        environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"] or 0))
        start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", "2")])
        return [b"{}"]

    def serve(self, pair="own", application=None):
        tls = program._own(*self.certificates.pair(pair)) if pair else None
        server = program.serve(program.listen({"listenAddress": "127.0.0.1", "callPort": 0}, "callPort", application or self.application, tls))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def ask(self, port, name="127.0.0.1", trust=None, seconds=2):
        return Neighbour("https://%s:%d" % (name, port), TOKEN, trust or self.trust).ask("/x", {"Planeon-Workload-Token": TOKEN}, {}, seconds)

    def refused(self, port, said="", **more):
        with self.assertRaises(NoReply):
            self.ask(port, **more)
        self.assertEqual(self.seen, [])
        self.assertIn(said, self.said.getvalue())

    def test_the_right_certificate(self):
        port = self.serve()
        self.assertEqual(self.ask(port), (200, {}))
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", port))]) as asked:
            self.assertEqual(self.ask(port, "planeon-program"), (200, {}))
        self.assertEqual(asked.call_args_list[0].args[0], "planeon-program")

    def test_a_foreign_ca(self):
        self.refused(self.serve(), "NEIGHBOUR_NOT_TRUSTED", trust=program.trust(self.certificates.path("foreign.crt")))

    def test_a_wrong_name(self):
        self.refused(self.serve("other"), "NEIGHBOUR_NOT_TRUSTED")
        port = self.serve("bare")
        self.said.truncate(0)
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", port))]):
            self.refused(port, "NEIGHBOUR_NOT_TRUSTED", name="planeon-program")

    def test_a_neighbour_with_plain_http_or_an_older_tls(self):
        self.refused(self.serve(None))
        old = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        old.maximum_version = ssl.TLSVersion.TLSv1_2
        old.load_cert_chain(*self.certificates.pair("own"))
        with mock.patch.object(program, "_own", return_value=old):
            self.refused(self.serve())

    def test_callers_with_plain_http_or_an_older_tls(self):
        port = self.serve()
        with socket.create_connection(("127.0.0.1", port), 5) as plain:
            plain.sendall(b"GET /x HTTP/1.1\r\nHost: a\r\n\r\n")
            got = b""
            with contextlib.suppress(OSError):
                while part := plain.recv(4096):
                    got += part
        self.assertNotIn(b"HTTP/", got)
        old = ssl.create_default_context(cafile=self.certificates.path("ca.crt"))
        old.maximum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection(("127.0.0.1", port), 5) as raw, self.assertRaises(ssl.SSLError):
            old.wrap_socket(raw, server_hostname="127.0.0.1")
        self.assertEqual(self.seen, [])
        self.assertEqual(self.ask(port), (200, {}))

    def test_a_slow_handshake_holds_up_nobody_and_has_an_end(self):
        port = self.serve()
        with mock.patch.object(program._Handler, "arrival", 0.6), socket.create_connection(("127.0.0.1", port), 5) as silent:
            begun = time.monotonic()
            silent.sendall(b"\x16")
            self.assertEqual(self.ask(port), (200, {}))
            self.assertLess(time.monotonic() - begun, 0.5)
            with contextlib.suppress(ConnectionResetError):
                self.assertEqual(silent.recv(1), b"")
            self.assertLess(time.monotonic() - begun, 3)

    def test_a_caller_that_drips_after_its_handshake_has_the_same_limit(self):
        port = self.serve()
        for name, first in (("head", b"POST /x HTTP/1.1\r\nX-A: "), ("body", b"POST /x HTTP/1.1\r\nContent-Length: 1000\r\n\r\n")):
            with self.subTest(name), mock.patch.object(program._Handler, "arrival", 0.6), \
                    socket.create_connection(("127.0.0.1", port), 5) as raw, self.trust.wrap_socket(raw, server_hostname="127.0.0.1") as slow:
                begun = time.monotonic()
                with self.assertRaises(OSError):
                    slow.sendall(first)
                    while time.monotonic() - begun < 4:
                        slow.sendall(b"a")
                        time.sleep(0.1)
                self.assertLess(time.monotonic() - begun, 2.5)
        self.assertEqual(self.seen, [])

    def test_the_work_has_a_longer_limit_than_the_way_in(self):
        def slow(environ, start_response):
            time.sleep(0.8)
            return self.application(environ, start_response)
        with mock.patch.object(program._Handler, "arrival", 0.4):
            self.assertEqual(self.ask(self.serve(application=slow)), (200, {}))
            with mock.patch.object(program._Handler, "work", 0.4), self.assertRaises(NoReply):
                self.ask(self.serve(application=slow))

    def test_a_body_arrives_whole_or_not_at_all(self):
        got = []

        def keeps(environ, start_response):
            got.append((environ["CONTENT_LENGTH"], environ["wsgi.input"].read()))
            return self.application({**environ, "CONTENT_LENGTH": ""}, start_response)
        port = self.serve(None, keeps)
        for length, sent, expected in (("5", b"hello", b"hello"), ("5", b"hello and more", b"hello"), ("32768", b"a" * 32768, b"a" * 32768),
                                       ("32769", b"a" * 32769, b""), ("-1", b"a", b""), ("+1", b"a", b"")):
            with self.subTest(length), socket.create_connection(("127.0.0.1", port), 5) as sock:
                sock.sendall(b"POST /x HTTP/1.1\r\nContent-Length: %s\r\n\r\n%s" % (length.encode(), sent))
                self.assertIn(b"200", sock.recv(4096))
                self.assertEqual(got.pop(), (length, expected))

    def test_a_body_that_ends_too_early(self):
        with socket.create_connection(("127.0.0.1", self.serve(None)), 5) as sock:
            sock.sendall(b"POST /x HTTP/1.1\r\nContent-Length: 5\r\n\r\nhel")
            sock.shutdown(socket.SHUT_WR)
            self.assertIn(b" 400 ", sock.recv(4096))
        self.assertEqual(self.seen, [])

    def test_connections_have_a_limit(self):
        with mock.patch.object(program, "_CONNECTIONS", 1), mock.patch.object(program._Handler, "arrival", 0.6):
            port = self.serve()
            with socket.create_connection(("127.0.0.1", port), 5):
                time.sleep(0.1)
                self.refused(port)

            def again():
                with contextlib.suppress(NoReply):
                    return self.ask(port) == (200, {})
            wait_for(again)

    def test_a_refused_handshake_leaves_no_open_socket(self):
        port = self.serve()
        gc.collect()
        gc.disable()  # nothing else closes what was left open
        self.addCleanup(gc.enable)
        with warnings.catch_warnings(record=True) as left:
            warnings.simplefilter("always")
            with socket.create_connection(("127.0.0.1", port), 5) as sock:
                sock.sendall(b"GET /x HTTP/1.1\r\n\r\n")
                with contextlib.suppress(OSError):
                    while sock.recv(4096):
                        pass
            wait_for(lambda: "REQUEST_BROKEN" in self.said.getvalue())
            time.sleep(0.1)
            gc.collect()
        self.assertEqual([str(one.message) for one in left], [])

    def test_a_place_comes_back_when_no_thread_is_to_be_had(self):
        with mock.patch.object(program, "_CONNECTIONS", 1):
            port = self.serve()
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("can't start new thread")), \
                socket.create_connection(("127.0.0.1", port), 5) as sock:
            self.assertEqual(sock.recv(1), b"")
        self.assertEqual(self.said.getvalue(), "REQUEST_BROKEN\n")
        self.assertEqual(self.ask(port), (200, {}))

    def test_a_neighbour_that_drips_its_handshake_or_whose_name_is_not_found(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            def drip():
                connection, _ = listener.accept()
                with connection, contextlib.suppress(OSError):
                    connection.recv(65536)
                    connection.sendall(b"\x16\x03\x03\x40\x00")
                    for _ in range(30):
                        time.sleep(0.1)
                        connection.sendall(b"\0")
            threading.Thread(target=drip, daemon=True).start()
            begun = time.monotonic()
            self.refused(listener.getsockname()[1], seconds=0.5)
            self.assertLess(time.monotonic() - begun, 0.9)
        for late in (lambda *_, **__: time.sleep(1.5) or [], mock.Mock(side_effect=socket.gaierror())):
            begun = time.monotonic()
            with mock.patch("socket.getaddrinfo", late):
                self.refused(1, name="planeon-program", seconds=0.4)
            self.assertLess(time.monotonic() - begun, 0.8)

    def test_a_socket_that_was_shut_never_goes_on_in_the_clear(self):
        port = self.serve()
        with socket.create_connection(("127.0.0.1", port), 5) as raw, self.trust.wrap_socket(raw, server_hostname="127.0.0.1") as sock:
            program.shut(sock)
            self.assertEqual(sock.version(), "TLSv1.3")
            with self.assertRaises(OSError):
                sock.sendall(b"x")

    def test_the_health_port_is_plain_and_names_no_program(self):
        port = self.serve(None, program.health(lambda: None))
        for line, status in ((b"GET /health/ready HTTP/1.1", b"200"), (b"GET /health HTTP/1.1", b"404"), (b"PUT /health/live HTTP/1.1", b"405"),
                             (b"planted nonsense line of four", b"400"), (b"GET /" + b"a" * 65600 + b" HTTP/1.1", b"414")):
            with self.subTest(line[:40]), socket.create_connection(("127.0.0.1", port), 5) as sock:
                with contextlib.suppress(OSError):
                    sock.sendall(line + b"\r\n\r\n")
                got = b""
                with contextlib.suppress(ConnectionResetError):
                    while part := sock.recv(4096):
                        got += part
                self.assertEqual(got.split(b" ")[1], status)
                for word in (b"Server:", b"Python", b"WSGI", b"planted", b"execution"):
                    self.assertNotIn(word, got)

    def test_a_head_has_a_limit_as_a_whole(self):
        for port, line in ((self.serve(None), b"POST /x"), (self.serve(None, program.health(lambda: None)), b"GET /health/ready")):
            head = line + b" HTTP/1.1\r\n" + (b"X-A: " + b"a" * 993 + b"\r\n") * 64
            head += b"X-B: " + b"a" * (65536 - len(head) - 9) + b"\r\n\r\n"
            # The second has one byte too many and no end: the answer comes without waiting for more.
            for sent, status in ((head, b"200"), (head[:-2] + b"X: ", b"431")):
                with self.subTest((line, status)), socket.create_connection(("127.0.0.1", port), 5) as sock:
                    sock.sendall(sent)
                    self.assertEqual(sock.recv(4096).split(b" ")[1], status)
        self.assertEqual(self.seen, ["/x"])

    def test_a_port_that_is_taken(self):
        with socket.create_server(("127.0.0.1", 0)) as listener, self.assertRaises(SystemExit) as end:
            program.listen({"listenAddress": "127.0.0.1", "callPort": listener.getsockname()[1]}, "callPort", self.application)
        self.assertEqual((end.exception.code, self.said.getvalue()), (65, "LISTENER_REFUSED callPort\n"))


class DatabaseTest(unittest.TestCase):
    def test_a_database_behind_tls(self):
        certificates = Certificates(type(self))
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        server = pg.Server(port=port, tls=certificates.pair("own"))
        self.addCleanup(server.remove)
        good = {**server.settings("api_login"), "host": "127.0.0.1", "authorityFile": certificates.path("ca.crt")}
        with store.Database(good).connect() as c:
            self.assertEqual(c.execute("SELECT version FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone(), ("TLSv1.3",))
            # What the system was told for a server that goes silent. That it is kept to cannot be shown on one machine.
            with socket.socket(fileno=os.dup(c.fileno())) as sock:
                self.assertTrue(sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE))
                idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE  # macOS has the second name
                self.assertEqual([sock.getsockopt(socket.IPPROTO_TCP, name) for name in (idle, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT)], [5, 2, 3])
                if hasattr(socket, "TCP_USER_TIMEOUT"):
                    self.assertEqual(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT), 10000)
            self.assertEqual(c.info.get_parameters()["tcp_user_timeout"], "10000")
        self.assertTrue(store.ApiStore(store.Database(good), pg.new_organization(), b"k" * 32).ready())
        with self.assertRaises(psycopg.OperationalError):
            store.Database({**good, "authorityFile": certificates.path("foreign.crt")}).connect()
        for name in ("other.crt", "other.key"):
            os.replace(certificates.path(name), certificates.path(name.replace("other", "own")))
        server.sql("postgres", "SELECT pg_reload_conf()")

        def wrong_name():
            try:
                store.Database(good).connect().close()
            except psycopg.OperationalError:
                return True
        wait_for(wrong_name)
        with self.assertRaises(ValueError):
            store.Database({**good, "host": "planeon-database", "authorityFile": None}).connect()


if __name__ == "__main__":
    unittest.main()
