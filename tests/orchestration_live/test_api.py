"""The two routes, as a caller sees them. The database is real, the way in is a call of the WSGI application."""

import time
import unittest
import uuid

import pg
import test_requests
from helpers import OTHER, three_steps
from test_requests import CALLERS, SECOND
from planeon_execution.orchestration.api import LocalIdentity, make_application
from planeon_execution.orchestration.worker import Ending, Worker


class ApiTest(unittest.TestCase):
    call = test_requests.RequestTest.call

    def setUp(self):
        pg.server()
        self.api, self.work = pg.stores(pg.new_organization())
        self.workflow = three_steps()
        self.app = make_application(self.api, {"route.three": self.workflow}, LocalIdentity(CALLERS), 300)

    def submit(self, **more):
        return self.call("POST", "/runtime/v1/tasks", {"routeId": "route.three", "text": "What is it?"}, **more)

    def test_submit_then_read_then_done(self):
        status, body, _ = self.submit()
        self.assertEqual((status, set(body), body["state"]), (202, {"taskId", "state"}, "TASK_STATE_SUBMITTED"))
        path = "/runtime/v1/tasks/" + body["taskId"]
        status, seen, headers = self.call("GET", path)
        self.assertEqual((status, set(seen)), (200, {"taskId", "state", "version", "snapshotAt", "cancelRequested"}))
        self.assertEqual(headers["ETag"], '"1"')
        self.assertEqual(self.call("GET", path, HTTP_IF_NONE_MATCH='"1"')[:2], (304, None))
        Worker(self.work, [self.workflow]).run_once()
        status, seen, _ = self.call("GET", path, HTTP_IF_NONE_MATCH='"1"')
        self.assertEqual((status, seen["state"], seen["version"]), (200, "TASK_STATE_COMPLETED", 3))

    def test_an_answer_never_gets_not_modified(self):
        path = "/runtime/v1/tasks/" + self.submit()[1]["taskId"]
        Worker(self.work, [self.workflow], {"FIXED": lambda step, inputs, context: Ending(
            "ANSWERED", text="t", references=[{"a": 1}], show_for_seconds=2, checked_at=self.work.clock())}).run_once()
        status, seen, headers = self.call("GET", path)
        self.assertEqual((status, seen["ending"]["text"], headers["ETag"]), (200, "t", '"3"'))
        for seconds, there in ((0, True), (1.3, False)):
            time.sleep(seconds)
            status, seen, _ = self.call("GET", path, HTTP_IF_NONE_MATCH=headers["ETag"])
            self.assertEqual((status, "text" in seen["ending"]), (200, there))

    def test_the_same_key(self):
        first = self.submit()[1]
        self.assertEqual(self.submit()[1], first)
        status, body, _ = self.call("POST", "/runtime/v1/tasks", {"routeId": "route.three", "text": "Another?"})
        self.assertEqual((status, body["code"], body["retryable"]), (409, "IDEMPOTENCY_CONFLICT", False))

    def test_not_found_is_the_same_for_all(self):
        path = "/runtime/v1/tasks/" + self.submit()[1]["taskId"]
        answers = [self.call("GET", path, person=OTHER), self.call("GET", path, token=SECOND),
                   self.call("GET", "/runtime/v1/tasks/task." + uuid.uuid4().hex),
                   self.call("GET", "/runtime/v1/tasks/x y"), self.call("GET", "/runtime/v1/workflows"),
                   self.call("DELETE", path)]
        for got in answers:
            self.assertEqual(got[:2], answers[0][:2])
        self.assertEqual((answers[0][0], answers[0][1]["code"]), (404, "NOT_FOUND"))

    def test_a_database_that_is_away_is_503(self):
        self.api.database.settings["port"] = 5999
        status, body, _ = self.submit()
        self.assertEqual((status, body["code"], body["retryable"]), (503, "BACKEND_UNAVAILABLE", True))


if __name__ == "__main__":
    unittest.main()
