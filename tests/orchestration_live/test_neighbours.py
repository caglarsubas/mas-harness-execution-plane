"""The same step over HTTP, against made servers on 127.0.0.1, and what only a wire can do: be silent, slow or cut off."""

import http.server
import json
import socket
import threading
import time
import unittest
from unittest import mock

import pg  # noqa: F401  (puts the other folders on the path)
import test_answer
from stand_in import ONE, StandIn, confirms, matches, says
from planeon_execution.orchestration import answer
from planeon_execution.orchestration.answer import Neighbour, NoReply


class Wire:
    """A stand-in behind a port."""

    def __init__(self, stand_in, tls=None):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, raw = stand_in.reply(self.path, dict(self.headers), body)
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.address = "http%s://127.0.0.1:%d" % ("s" if tls else "", self.server.server_port)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class WireTest(test_answer.AnswerTest):
    def neighbour(self, stand_in, token):
        wire = Wire(stand_in)
        self.addCleanup(wire.close)
        return Neighbour(wire.address, token)

    def test_a_neighbour_that_is_silent(self):
        def slow():
            time.sleep(1.5)
            return matches(ONE)
        for reason, knowledge, model in (("INDEX_UNAVAILABLE", StandIn(slow), StandIn(says("x [1]"))),
                                         ("MODEL_UNAVAILABLE", StandIn(matches(ONE)), StandIn(slow))):
            begun = time.monotonic()
            self.none(reason, True, knowledge, model, knowledge_seconds=0.4, model_seconds=0.4)
            self.assertLess(time.monotonic() - begun, 1.2)

    def test_the_model_is_cut_off_before_the_task_is_over(self):
        def slow():
            time.sleep(1.5)
            return says("x [1]")
        begun = time.monotonic()
        with mock.patch.object(answer, "_LEAST_MODEL_SECONDS", 0):
            self.none("MODEL_UNAVAILABLE", True, StandIn(matches(ONE)), StandIn(slow), 1, context=self.ending_in(0.9),
                      model_seconds=5, check_seconds=0.4)
        self.assertLess(time.monotonic() - begun, 0.9)

    def test_the_whole_call_has_one_time_limit(self):
        whole = b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"a": 1}'
        for name, first, again in (
                ("header", b"HTTP/1.1 200 OK\r\nX-A: ", b"a"), ("continue", b"", b"HTTP/1.1 100 Continue\r\n\r\n"),
                ("chunk size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n", b"0"),
                ("body", b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\n", b" "),
                ("closing body", b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n", b" "), ("never closed", whole, b"")):
            with self.subTest(name), socket.create_server(("127.0.0.1", 0)) as listener:
                def drip():
                    connection, _ = listener.accept()
                    with connection:
                        connection.recv(65536)
                        try:
                            connection.sendall(first)
                            for _ in range(30):
                                time.sleep(0.1)
                                connection.sendall(again)
                        except OSError:
                            pass
                thread = threading.Thread(target=drip, daemon=True)
                thread.start()
                begun = time.monotonic()
                with self.assertRaises(NoReply):
                    Neighbour("http://127.0.0.1:%d" % listener.getsockname()[1], "t" * 32).ask("/x", {}, {}, 0.5)
                self.assertLess(time.monotonic() - begun, 0.9)
                thread.join(5)

    def test_a_last_check_that_is_silent(self):
        def slow():
            time.sleep(1.5)
            return confirms(ONE)
        begun = time.monotonic()
        self.none("LAST_CHECK_UNAVAILABLE", True, StandIn(matches(ONE), check=slow), StandIn(says("x [1]")), check_seconds=0.4)
        self.assertLess(time.monotonic() - begun, 1.2)


if __name__ == "__main__":
    unittest.main()
