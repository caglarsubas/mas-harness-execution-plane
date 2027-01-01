"""The heart: a worker process is killed with SIGKILL in the middle of a step, and another one brings the task to its end."""

import atexit
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

import pg
from certs import Certificates
from helpers import CALLER, PERSON, order, three_steps
from stand_in import ONE, QUESTION, StandIn, confirms, matches, says
from test_neighbours import Wire

HERE = os.path.dirname(os.path.abspath(__file__))


def wait_for(what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = what()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("waited %s seconds in vain" % seconds)


class CrashTest(unittest.TestCase):
    def setUp(self):
        self.server = pg.server()
        self.organization = pg.new_organization()
        self.api, self.work = pg.stores(self.organization)
        self.folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.folder, ignore_errors=True))

    def start(self, *command, **environ):
        log = open(os.path.join(self.folder, "log"), "ab")
        self.addCleanup(log.close)
        process = subprocess.Popen([sys.executable, "-B", *command], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   env={**os.environ, **environ})
        atexit.register(process.kill)  # an interrupted test runs no clean-ups
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def held(self, hold_at):
        settings = {"database": self.server.settings("worker_login"), "organization": self.organization}
        return self.start(os.path.join(HERE, "held_worker.py"), json.dumps(settings), self.journal, hold_at)

    def lines(self):
        try:
            with open(self.journal) as text:
                return text.read().splitlines()
        except FileNotFoundError:
            return []

    def test_killed_in_each_step_and_brought_to_its_end(self):
        for number, name in enumerate(("one", "two", "three")):
            with self.subTest(name):
                self.journal = os.path.join(self.folder, "journal-" + name)
                task = self.api.submit(order(three_steps(), text="t"))
                first = self.held(name)
                wait_for(lambda: len(self.lines()) == number + 1)
                first.send_signal(signal.SIGKILL)
                first.wait()
                self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_WORKING")
                second = self.held("none")
                wait_for(lambda: self.api.snapshot(task.task_id, PERSON, CALLER)["state"] == "TASK_STATE_COMPLETED")
                second.terminate()
                self.assertEqual(second.wait(10), 0)
                expected = ["one t", "two t+one", "three t+one+two"]
                expected.insert(number, expected[number])
                self.assertEqual(self.lines(), expected)
                where = "WHERE organization_id = '%s' AND task_id = '%s'" % (self.organization, task.task_id)
                self.assertEqual(self.server.sql("planeon", "SELECT string_agg(place || '.' || try || ' ' || outcome, ',' "
                                 "ORDER BY place, try) FROM orchestration.task_step " + where),
                                 ",".join("%d.1 OUTCOME_UNKNOWN,%d.2 SUCCEEDED" % (p, p) if p == number + 1 else
                                          "%d.1 SUCCEEDED" % p for p in (1, 2, 3)))
                self.assertEqual(self.server.sql("planeon", "SELECT string_agg(sequence || ' ' || reason_code, ',' ORDER BY "
                                 "sequence) FROM orchestration.task_event " + where), "1 ACCEPTED,2 TAKEN,3 FINISHED")

    def programs(self, certificates=None):
        """Both programs, started as they are, with stand-ins for the two services. Gives the processes, the three ports and a call."""
        ports = []
        for _ in range(3):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                ports.append(s.getsockname()[1])
        with open(os.path.join(self.folder, "key"), "wb") as out:
            out.write(b"k" * 32)
        with open(os.path.join(self.folder, "token"), "w") as out:
            out.write("token-of-the-test-with-its-length\n")
        for name in ("key", "token"):
            os.chmod(os.path.join(self.folder, name), 0o440)
        tls = trust = None
        if certificates:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(*certificates.pair("own"))
            trust = ssl.create_default_context(cafile=certificates.path("ca.crt"))
        knowledge, model = Wire(StandIn(matches(ONE), check=confirms(ONE)), tls), Wire(StandIn(says("One percent [1].")), tls)
        self.addCleanup(knowledge.close)
        self.addCleanup(model.close)
        token = os.path.join(self.folder, "token")
        programs = {}
        for name, user, port in (("api", "api_login", ports[1]), ("worker", "worker_login", ports[2])):
            path = os.path.join(self.folder, name)
            os.mkdir(path)
            with open(os.path.join(path, "settings.json"), "w") as out:
                json.dump({"organizationId": self.organization, "database": self.server.settings(user),
                           "workflowsFile": os.path.join(pg.FIXTURES, "workflows.json"),
                           "digestKeyFile": "../key", "healthPort": port,
                           **({"callPort": ports[0], "callers": {"gateway.runtime": "../token"}, "maxTaskSeconds": 60,
                               **(dict(zip(("tlsCertificateFile", "tlsKeyFile"), certificates.pair("own"))) if tls else {})}
                              if name == "api" else {
                                  "leaseSeconds": 2, "lossLimit": 5, "knowledge": {"address": knowledge.address, "tokenFile": token},
                                  "model": {"address": model.address, "tokenFile": token, "name": "model.default"},
                                  **({"trustedCaFile": certificates.path("ca.crt")} if tls else {})})}, out)
            programs[name] = self.start(os.path.join(pg.ROOT, "services", "orchestration-" + name, "app.py"), PLANEON_SETTINGS_DIR=path)

        def call(port, path, body=None, key=None):
            headers = {"Planeon-Workload-Token": "token-of-the-test-with-its-length", "Planeon-Asked-By": PERSON,
                       "X-Correlation-Id": "0b8e8d62-0f5b-4d0e-9d5a-2f1f6a4f7c11"}
            if key:
                headers["Idempotency-Key"] = key
            secure = trust if port == ports[0] else None
            request = urllib.request.Request("http%s://127.0.0.1:%d%s" % ("s" if secure else "", port, path), headers=headers,
                                             data=json.dumps(body).encode() if body else None)
            try:
                with urllib.request.urlopen(request, timeout=10, context=secure) as answer:
                    return answer.status, json.load(answer)
            except urllib.error.HTTPError as answer:
                return answer.code, json.load(answer)
            except OSError:
                return None, None

        for port in ports[1:]:
            wait_for(lambda: call(port, "/health/ready")[0] == 200)
        done = lambda task: call(ports[0], "/runtime/v1/tasks/" + task["taskId"])[1].get("state") == "TASK_STATE_COMPLETED"
        status, asked = call(ports[0], "/runtime/v1/tasks", {"routeId": "answer.general", "text": QUESTION}, "c" * 16)
        self.assertEqual(status, 202)
        wait_for(lambda: done(asked))
        ending = call(ports[0], "/runtime/v1/tasks/" + asked["taskId"])[1]["ending"]
        self.assertEqual((ending["word"], ending["text"], ending["references"]),
                         ("ANSWERED", "One percent [1].", [{"reference": ONE["reference"], "text": ONE["text"]}]))
        return programs, ports, call, done

    def end(self, programs):
        for process in programs.values():
            self.assertIsNone(process.poll())
            process.terminate()
            self.assertEqual(process.wait(10), 0)
        with open(os.path.join(self.folder, "log")) as log:
            text = log.read()
        self.assertIn("provisional", text)
        self.assertNotIn("planted", text)
        self.assertNotIn("token-of-the-test-with-its-length", text)
        return text

    def test_the_two_programs_with_tls(self):
        programs, ports, call, _ = self.programs(Certificates(type(self)))
        self.assertEqual(call(ports[0], "/health/ready")[0], 404)
        self.assertEqual(call(ports[1], "/health/ready"), (200, {"status": "ready"}))
        self.assertIn("calls with TLS", self.end(programs))

    def test_the_two_programs_and_a_database_that_falls_down(self):
        programs, ports, call, done = self.programs()
        body = {"routeId": "route.pass-on", "text": "planted-question"}
        status, first = call(ports[0], "/runtime/v1/tasks", body, "a" * 16)
        self.assertEqual(status, 202)
        wait_for(lambda: done(first))
        self.server.stop()
        self.assertEqual(call(ports[0], "/runtime/v1/tasks", body, "b" * 16)[0], 503)
        ready, away, fault = (200, {"status": "ready"}), *((503, {"status": "not_ready", "reasonCode": word})
                                                           for word in ("DATABASE_UNAVAILABLE", "LOOP_FAULT"))
        for port in ports[1:]:  # each may repeat its last word for a second
            wait_for(lambda: call(port, "/health/ready") == away, 5)
            self.assertEqual(call(port, "/health/live")[0], 200)
        self.server.start()
        status, second = call(ports[0], "/runtime/v1/tasks", body, "b" * 16)
        self.assertEqual(status, 202)
        wait_for(lambda: done(second))
        for port in ports[1:]:
            wait_for(lambda: call(port, "/health/ready") == ready, 5)
        for word, expected in (("REVOKE INSERT ON orchestration.task_work FROM", fault), ("GRANT INSERT ON orchestration.task_work TO", ready)):
            self.server.sql("planeon", word + " planeon_ex_orchestration_worker")  # what both loops need, and the store's `ready` not
            wait_for(lambda: call(ports[2], "/health/ready") == expected)
            self.assertEqual((call(ports[1], "/health/ready")[0], call(ports[2], "/health/live")[0]), (200, 200))
        self.end(programs)


if __name__ == "__main__":
    unittest.main()
