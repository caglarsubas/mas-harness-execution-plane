"""A request as the api takes or refuses it, before any store is asked. No port and no database here."""

import io
import json
import unittest

from helpers import PERSON, three_steps
from planeon_execution.orchestration import terms
from planeon_execution.orchestration.api import LocalIdentity, make_application

TOKEN = "local-caller-token-0001-of-the-test"
SECOND = "local-caller-token-0002-of-the-test"
CALLERS = {"gateway.runtime": TOKEN, "gateway.other": SECOND}


class Api:
    """In place of the store: keeps what it is given, or has the fault that the test gives it."""

    def __init__(self):
        self.given, self.fault = [], None

    def submit(self, new):
        if self.fault:
            raise self.fault
        self.given.append(new)
        return terms.Submitted("task." + "0" * 32, "TASK_STATE_SUBMITTED")

    def away(self, fault):
        return isinstance(fault, ConnectionError)


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.api, self.workflow = Api(), three_steps()
        self.app = make_application(self.api, {"route.three": self.workflow}, LocalIdentity(CALLERS), 300)

    def call(self, method, path, body=None, person=PERSON, token=TOKEN, key="k" * 16, raw=None, **more):
        raw = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
        environ = {"REQUEST_METHOD": method, "PATH_INFO": path, "CONTENT_LENGTH": str(len(raw)),
                   "wsgi.input": io.BytesIO(raw), "HTTP_X_CORRELATION_ID": "0b8e8d62-0f5b-4d0e-9d5a-2f1f6a4f7c11"}
        for name, value in (("HTTP_PLANEON_WORKLOAD_TOKEN", token), ("HTTP_PLANEON_ASKED_BY", person),
                            ("HTTP_IDEMPOTENCY_KEY", key if method == "POST" else None), *more.items()):
            environ.pop(name, None)
            if value is not None:
                environ[name] = value
        got = {}
        answer = b"".join(self.app(environ, lambda status, headers: got.update(status=int(status[:3]), headers=dict(headers))))
        return got["status"], json.loads(answer) if answer else None, got["headers"]

    def test_what_the_store_is_given(self):
        status, body, headers = self.call("POST", "/runtime/v1/tasks", {"routeId": "route.three", "text": " What is it? "})
        self.assertEqual((status, body), (202, {"taskId": "task." + "0" * 32, "state": "TASK_STATE_SUBMITTED"}))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.api.given, [terms.NewTask("route.three", self.workflow, PERSON, "gateway.runtime",
                                                        "0b8e8d62-0f5b-4d0e-9d5a-2f1f6a4f7c11", " What is it? ", "k" * 16, 300)])

    def test_the_length_counts_code_points(self):
        for sign in ("a", "\u0131", "\u4e2d", "\U0001f600"):
            for ascii_alone in (True, False):
                with self.subTest(ascii(sign) + str(ascii_alone)):
                    raw = json.dumps({"routeId": "route.three", "text": sign * 2000}, ensure_ascii=ascii_alone).encode("utf-8")
                    self.assertEqual(self.call("POST", "/runtime/v1/tasks", raw=raw)[0], 202)
                    self.assertEqual(self.api.given[-1].text, sign * 2000)

    def test_a_fault_of_the_store_is_told_without_its_text(self):
        for fault, status, code in ((ConnectionError("planted"), 503, "BACKEND_UNAVAILABLE"), (KeyError("planted"), 500, "INTERNAL_ERROR"),
                                    (terms.KeyConflict("planted"), 409, "IDEMPOTENCY_CONFLICT")):
            with self.subTest(code):
                self.api.fault = fault
                got, body, _ = self.call("POST", "/runtime/v1/tasks", {"routeId": "route.three", "text": "t"})
                self.assertEqual((got, body["code"], body["retryable"]), (status, code, status != 409))
                self.assertNotIn("planted", json.dumps(body))

    def test_refusals(self):
        good = {"routeId": "route.three", "text": "t"}
        path = "/runtime/v1/tasks"
        cases = [
            (401, "UNAUTHENTICATED", dict(body=good, token=None)),
            (401, "UNAUTHENTICATED", dict(body=good, token="wrong")),
            (401, "UNAUTHENTICATED", dict(body=good, person=None)),
            (401, "UNAUTHENTICATED", dict(body=good, person="somebody")),
            (400, "INVALID_REQUEST", dict(body=good, key=None)),
            (400, "INVALID_REQUEST", dict(body=good, key="short")),
            (400, "INVALID_REQUEST", dict(body=good, HTTP_X_CORRELATION_ID="x")),
            (400, "INVALID_REQUEST", dict(body=good, HTTP_X_CORRELATION_ID=None)),
            (400, "INVALID_REQUEST", dict(body=dict(good, agentId="agent.x"))),
            (400, "INVALID_REQUEST", dict(body={"text": "t"})),
            (400, "INVALID_REQUEST", dict(body=dict(good, text=""))),
            (400, "INVALID_REQUEST", dict(body=dict(good, text="a" * 2001))),
            (400, "INVALID_REQUEST", dict(body=dict(good, text="\U0001f600" * 2001))),
            (400, "INVALID_REQUEST", dict(body=dict(good, text="a\0b"))),
            (400, "INVALID_REQUEST", dict(body=dict(good, text="\ud800"))),
            (400, "INVALID_REQUEST", dict(body=dict(good, text=5))),
            (400, "INVALID_REQUEST", dict(raw=b'{"routeId":"route.three","text":"a","text":"b"}')),
            (400, "INVALID_REQUEST", dict(raw=b"{")),
            (400, "INVALID_REQUEST", dict(raw=b"\xff")),
            (400, "INVALID_REQUEST", dict(raw=b"[" * 16000)),
            (400, "INVALID_REQUEST", dict(raw=b" " * 32769)),
            (403, "FORBIDDEN", dict(body=dict(good, routeId="route.none"))),
        ]
        for status, code, more in cases:
            with self.subTest(str(more)[:90]):
                got = self.call("POST", path, **more)
                self.assertEqual((got[0], got[1]["code"], got[1]["retryable"]), (status, code, False))
                self.assertEqual(set(got[1]), {"code", "retryable", "correlationId"})
        self.assertEqual(self.api.given, [])

    def test_without_a_caller_no_start(self):
        for callers in ({}, {"gateway.runtime": ""}, {"gateway.runtime": "t" * 31}, {"gateway.runtime": "t" * 513}, {"gateway.runtime": "t" * 32 + " "}):
            with self.subTest(callers), self.assertRaises(ValueError):
                LocalIdentity(callers)


if __name__ == "__main__":
    unittest.main()
