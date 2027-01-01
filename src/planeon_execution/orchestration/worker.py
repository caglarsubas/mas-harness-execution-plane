"""The worker: takes a task, carries out its steps one after the other, and goes on where another worker was lost."""

import sys
import threading
import uuid
from dataclasses import dataclass, field

from . import terms


class StepFailed(Exception):
    """A step that came to a clear no. The task ends FAILED."""


@dataclass(frozen=True)
class Output:
    text: str


@dataclass(frozen=True)
class Ending:
    """What ends a task as COMPLETED before its last step: an answer with its sources, no answer, or a withheld one."""
    word: str
    text: str = None
    references: list = None
    show_for_seconds: int = None
    checked_at: object = None
    reason: str = None
    retryable: bool = False
    operation_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def __post_init__(self):
        if self.word == "ANSWERED":
            right = bool(self.text) and bool(self.references) and self.checked_at is not None and self.reason is None \
                and isinstance(self.show_for_seconds, int) and 1 <= self.show_for_seconds <= 30
        else:
            right = self.text is None and self.references is None and self.show_for_seconds is None \
                and (self.word == "NOT_ANSWERED") == (self.reason is not None)
        if not right:
            raise StepFailed("an ending of a wrong form")


@dataclass(frozen=True)
class Context:
    """What a step may know beside its inputs. `lost` is set when the task is no longer this worker's; `ends` is the
    task's deadline by time.monotonic()."""
    task_id: str
    asked_by: str
    correlation_id: str
    ends: float = float("inf")
    lost: threading.Event = field(default_factory=threading.Event)


def pass_on(step, inputs, context):
    return Output(inputs[0])


KINDS = {"FIXED": pass_on}


def log(line):
    print(line, file=sys.stderr, flush=True)


class Worker:
    def __init__(self, work, workflows, kinds=None, lease_seconds=60, loss_limit=5, stop=None):
        self.work, self.kinds = work, kinds or KINDS
        self.workflows = {w.digest: w for w in workflows}
        self.lease_seconds, self.loss_limit = lease_seconds, loss_limit
        self.stop = stop or threading.Event()
        self.worker_id = str(uuid.uuid4())
        self._sound = set()

    def alive(self):
        """True while both loops run and the last round of each came to no fault of ours."""
        return self._sound == {"TASKS", "TIME"}

    def run_forever(self, idle_seconds=0.25):
        """One loop for the tasks, one for time. No fault stops either; a database that is away is said once. The stop ends the first
        one after its step, which can take minutes, and only then the second."""
        import signal
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGINT):
                signal.signal(number, lambda *_: self.stop.set())
        over = threading.Event()
        timer = threading.Thread(target=self._loop, args=("TIME", lambda: self.work.sweep(), 1, over), daemon=True)
        timer.start()
        self._loop("TASKS", self.run_once, idle_seconds, self.stop)
        over.set()
        timer.join(10)

    def _loop(self, name, work, idle_seconds, stop):
        away = False
        self._sound.add(name)
        try:
            while not stop.is_set():
                wait = 1
                try:
                    busy = work()
                    if away:
                        log("DATABASE_BACK")
                    away, wait = False, idle_seconds
                    self._sound.add(name)
                except Exception as fault:  # its kind alone, never its text
                    busy = False
                    if not self.work.away(fault):
                        log("LOOP_FAULT %s %s" % (name, type(fault).__name__))
                        self._sound.discard(name)
                    elif not away:
                        log("DATABASE_NOT_REACHABLE")
                        away = True
                if not busy:
                    stop.wait(wait)
        finally:
            self._sound.discard(name)

    def run_once(self):
        """Carry one task as far as it goes. False if no task was free."""
        taken = self.work.take(self.worker_id, self.lease_seconds, self.loss_limit,
                               lambda task_id: log("TASK_PARKED %s" % task_id))
        if taken is None:
            return False
        try:
            self._carry(taken)
        except terms.Lost:
            log("TASK_LOST %s" % taken.task_id)
        except terms.Over:
            log("TASK_ENDED %s" % taken.task_id)
        return True

    def _carry(self, taken):
        workflow = self.workflows.get(taken.workflow_digest)
        if workflow is None:
            self.work.end(taken, "TASK_STATE_FAILED", "WORKFLOW_GONE")
            return
        for place in range(taken.checkpoint + 1, len(workflow.steps) + 1):
            if self.stop.is_set():
                self.work.release(taken)
                return
            step = workflow.steps[place - 1]
            step_id = self.work.begin_step(taken, place, step, self.lease_seconds)
            try:
                result = self._run(taken, step)
                if isinstance(result, Ending):
                    self.work.finish_with_ending(taken, place, step_id, result)
                    return
                self.work.finish_step(taken, place, step_id, result, place == len(workflow.steps))
            except terms.Lost:
                raise
            except Exception as fault:  # a fault of the step, or a value that cannot be stored, ends the task and never the worker
                if self.work.may_pass(fault):
                    raise  # the database's own fault may pass: the lease runs out and the step is tried again
                log("STEP_FAILED %s %s %s" % (taken.task_id, step["name"], type(fault).__name__))
                self.work.fail_step(taken, step_id)
                return

    def _run(self, taken, step):
        """Run one step while a second thread keeps the lease."""
        inputs = self.work.read_inputs(taken, step["from"])
        context = Context(taken.task_id, taken.asked_by, taken.correlation_id, taken.ends)
        done = threading.Event()

        def keep():
            while not done.wait(self.lease_seconds / 4):
                try:
                    self.work.renew(taken, self.lease_seconds)
                except terms.Lost:
                    context.lost.set()
                    return
                except Exception as fault:
                    if not self.work.away(fault):
                        log("LEASE_FAULT %s %s" % (taken.task_id, type(fault).__name__))

        keeper = threading.Thread(target=keep, daemon=True)
        keeper.start()
        try:
            return self.kinds[step["kind"]](step, inputs, context)
        finally:
            done.set()
            keeper.join()
