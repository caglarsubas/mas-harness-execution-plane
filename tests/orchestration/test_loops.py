"""The worker's two loops: a fault stops neither, and the program is not ready while one is broken. No database here."""

import contextlib
import io
import threading
import time
import unittest

import place  # noqa: F401  (puts src on the path)
from planeon_execution.orchestration.worker import Worker


class Work:
    """A store that does nothing, but for the faults that the test gives it."""

    def __init__(self, take=(), sweep=()):
        self.faults, self.calls = {"take": list(take), "sweep": list(sweep)}, {"take": 0, "sweep": 0}

    def away(self, fault):
        return isinstance(fault, ConnectionError)

    def _call(self, name):
        self.calls[name] += 1
        if self.faults[name]:
            raise self.faults[name].pop(0)

    def take(self, *_):
        self._call("take")

    def sweep(self):
        self._call("sweep")


class LoopsTest(unittest.TestCase):
    def run_with(self, work):
        self.worker, self.said = Worker(work, []), io.StringIO()
        self.assertFalse(self.worker.alive())
        self.thread = thread = threading.Thread(target=self.worker.run_forever, args=(0.02,), daemon=True)

        def end():
            self.worker.stop.set()
            thread.join(12)
        self.addCleanup(end)
        redirect = contextlib.redirect_stderr(self.said)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        thread.start()

    def wait_for(self, what, seconds=5):
        end = time.monotonic() + seconds
        while not what():
            self.assertLess(time.monotonic(), end, "waited in vain")
            time.sleep(0.01)

    def test_a_fault_stops_neither_loop(self):
        for name in ("take", "sweep"):
            with self.subTest(name):
                work = Work(**{name: [ValueError("secret text")]})
                self.run_with(work)
                self.wait_for(lambda: work.calls[name] == 1)
                self.wait_for(lambda: not self.worker.alive())
                self.wait_for(lambda: work.calls[name] >= 2 and self.worker.alive())
                self.assertRegex(self.said.getvalue(), r"^LOOP_FAULT (TASKS|TIME) ValueError\n$")
                self.worker.stop.set()
                self.wait_for(lambda: not self.worker.alive())

    def test_a_database_that_is_away_is_said_once_and_is_no_fault_of_the_loop(self):
        work = Work(sweep=[ConnectionError("secret text"), ConnectionError()])
        self.run_with(work)
        self.wait_for(lambda: work.calls["sweep"] >= 3)
        self.wait_for(lambda: "BACK" in self.said.getvalue())
        self.assertEqual(self.said.getvalue(), "DATABASE_NOT_REACHABLE\nDATABASE_BACK\n")
        self.assertTrue(self.worker.alive())

    def test_a_stop_within_a_step_leaves_the_look_at_the_time(self):
        begun, go, work = threading.Event(), threading.Event(), Work()

        def take(*_):
            begun.set()
            go.wait(10)
        work.take = take
        self.run_with(work)
        self.addCleanup(go.set)
        self.assertTrue(begun.wait(5))
        self.worker.stop.set()
        before = work.calls["sweep"]
        self.wait_for(lambda: work.calls["sweep"] >= before + 2)
        self.assertTrue(self.worker.alive())
        go.set()
        self.wait_for(lambda: not self.thread.is_alive())
        self.assertFalse(self.worker.alive())

    def test_a_dead_loop_is_not_ready(self):
        work = Work(sweep=[SystemExit()])
        self.run_with(work)
        self.wait_for(lambda: work.calls["sweep"] == 1 and work.calls["take"] > 3)
        self.wait_for(lambda: not self.worker.alive())
        time.sleep(0.2)
        self.assertFalse(self.worker.alive())
        self.assertEqual(work.calls["sweep"], 1)


if __name__ == "__main__":
    unittest.main()
