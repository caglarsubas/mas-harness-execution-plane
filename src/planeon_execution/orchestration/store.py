"""The store of tasks over PostgreSQL.

Every change of a task is one transaction, and the database's clock judges every time. A worker holds a task by a
lease and a fence number; each of its later writes names the fence and changes nothing if a newer one was given.
"""

import hashlib
import hmac
import json
import time
import uuid
from contextlib import contextmanager

import psycopg

from .program import read_password
from .terms import KeyConflict, Lost, Over, Submitted, Taken
from .workflows import Refused

ENDED = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")
_ENDED = "('" + "', '".join(ENDED) + "')"


class Database:
    """Opens connections. TLS 1.3, the CA and the name are checked wherever `authorityFile` is given; the settings are refused
    without it unless the host is this machine's own socket or 127.0.0.1. A server that is gone without a word is noticed after
    about 11 seconds: 5 of silence and three questions 2 apart, or 10 for what was sent and never confirmed (Linux alone)."""

    def __init__(self, settings):
        self.settings = dict(settings)

    def connect(self):
        s = self.settings
        more = {}
        if s.get("passwordFile"):
            more["password"] = read_password(s["passwordFile"])
        if s.get("authorityFile"):
            more.update(sslmode="verify-full", sslrootcert=s["authorityFile"], ssl_min_protocol_version="TLSv1.3",
                        gssencmode="disable")  # else libpq would take a Kerberos connection in place of TLS
        elif not (s["host"].startswith("/") or s["host"] == "127.0.0.1"):
            raise ValueError("DATABASE_NEEDS_TLS")
        return psycopg.connect(host=s["host"], port=s["port"], dbname=s["name"], user=s["user"], connect_timeout=3,
                               keepalives=1, keepalives_idle=5, keepalives_interval=2, keepalives_count=3, tcp_user_timeout=10000,
                               autocommit=True, application_name="planeon-orchestration",
                               options="-c statement_timeout=5000 -c idle_in_transaction_session_timeout=10000", **more)


class _Store:
    role = None

    def __init__(self, database, organization, digest_key):
        self.database, self.organization, self._key = database, organization, digest_key

    @contextmanager
    def _transaction(self, connection=None):
        """One transaction with this program's role and the one organization, both for this transaction alone."""
        if connection is None:
            with self.database.connect() as own, self._transaction(own) as c:
                yield c
            return
        with connection.transaction():
            connection.execute("SET LOCAL ROLE " + self.role)
            connection.execute("SELECT set_config('planeon.organization_id', %s, true)", (self.organization,))
            yield connection

    @staticmethod
    def away(fault):
        """True if the fault says that the database cannot be reached or cannot work now."""
        return isinstance(fault, psycopg.OperationalError)

    @staticmethod
    def may_pass(fault):
        """True for the database's own fault, unless it says that it will never take this value, however often it is tried."""
        return isinstance(fault, psycopg.Error) and not isinstance(fault, (psycopg.DataError, psycopg.IntegrityError))

    def ready(self):
        """True if the database answers and this login may take its role there. False also if the login's own files are gone."""
        try:
            with self._transaction() as c:
                c.execute("SELECT 1 FROM orchestration.task LIMIT 0")
            return True
        except (psycopg.Error, OSError, ValueError, Refused):
            return False

    def _digest(self, *parts):
        """A keyed digest; the lengths keep two different lists of parts apart."""
        mac = hmac.new(self._key, digestmod=hashlib.sha256)
        for part in parts:
            raw = part.encode("utf-8")
            mac.update(len(raw).to_bytes(8, "big") + raw)
        return "hmac-sha256:" + mac.hexdigest()

    def _put_text(self, c, task_id, kind, body, references=None, show_until=None):
        text_id = uuid.uuid4()
        c.execute("INSERT INTO orchestration.task_text VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())",
                  (self.organization, task_id, text_id, kind, body, self._digest(body),
                   None if references is None else json.dumps(references), show_until))
        return text_id


class ApiStore(_Store):
    role = "planeon_ex_orchestration_api"

    def submit(self, new):
        """Write a new task down whole, or give back what the same key made before."""
        key = self._digest(new.caller, new.asked_by, "NEW", new.key)
        body = self._digest(new.route_id, new.text)
        with self.database.connect() as connection:
            try:
                with self._transaction(connection) as c:
                    return self._known(c, key, body) or self._submit(c, new, key, body)
            except psycopg.errors.UniqueViolation:
                with self._transaction(connection) as c:
                    known = self._known(c, key, body)
                    if known is None:
                        raise
                    return known

    def _known(self, c, key, body):
        row = c.execute("SELECT body_digest, task_id, reply_state FROM orchestration.task_key WHERE key_digest = %s",
                        (key,)).fetchone()
        if row is None:
            return None
        if row[0] != body:
            raise KeyConflict()
        return Submitted(row[1], row[2])

    def _submit(self, c, new, key, body):
        task_id, o, w = "task." + uuid.uuid4().hex, self.organization, new.workflow
        state = "TASK_STATE_SUBMITTED"
        c.execute("INSERT INTO orchestration.task VALUES (%s, %s, %s, 1, now(), now())", (o, task_id, state))
        c.execute("INSERT INTO orchestration.task_event VALUES (%s, %s, 1, NULL, %s, 'ACCEPTED', now())", (o, task_id, state))
        c.execute("INSERT INTO orchestration.task_order VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), "
                  "now() + make_interval(secs => %s))",
                  (o, task_id, new.route_id, w.workflow_id, w.version, w.digest, w.agent_id, new.asked_by, new.caller,
                   new.correlation_id, new.seconds))
        self._put_text(c, task_id, "ASKED", new.text)
        c.execute("INSERT INTO orchestration.task_key VALUES (%s, %s, 'NEW', %s, %s, 202, %s, now())",
                  (o, key, body, task_id, state))
        return Submitted(task_id, state)

    def snapshot(self, task_id, person, caller):
        """What this person may see through this caller of this task now, or None for a task that is not there or not theirs.

        A text is shown between its last check and one second before its end. A clock that is set back can add 30 seconds at most
        while a worker runs: see `sweep`.
        """
        with self._transaction() as c:
            row = c.execute(
                "SELECT t.state, t.version, (extract(epoch FROM clock_timestamp()) * 1000)::bigint, e.word, "
                "e.operation_id::text, e.retryable, e.reason, "
                "(extract(epoch FROM e.last_check_requested_at) * 1000)::bigint, e.show_for_seconds, x.body, x.reference_list "
                "FROM orchestration.task t JOIN orchestration.task_order o USING (organization_id, task_id) "
                "LEFT JOIN orchestration.task_ending e USING (organization_id, task_id) "
                "LEFT JOIN orchestration.task_text x ON x.organization_id = e.organization_id AND x.task_id = e.task_id "
                "AND x.text_id = e.answer_text_id AND x.show_until >= clock_timestamp() + interval '1 second' "
                "AND e.last_check_requested_at <= clock_timestamp() "
                "WHERE t.task_id = %s AND o.asked_by = %s AND o.caller = %s", (task_id, person, caller)).fetchone()
        if row is None:
            return None
        seen = {"taskId": task_id, "state": row[0], "version": row[1], "snapshotAt": row[2], "cancelRequested": False}
        if row[3] is not None:
            ending = {"word": row[3], "operationId": row[4], "retryable": row[5]}
            if row[6] is not None:
                ending["reason"] = row[6]
            if row[3] == "ANSWERED":
                ending.update(lastCheckRequestedAt=row[7], showForSeconds=row[8])
                if row[9] is not None:
                    ending.update(text=row[9], references=row[10])
            seen["ending"] = ending
        return seen


class WorkerStore(_Store):
    role = "planeon_ex_orchestration_worker"

    def clock(self):
        with self._transaction() as c:
            return c.execute("SELECT clock_timestamp()").fetchone()[0]

    def _add_work(self, c):
        c.execute("INSERT INTO orchestration.task_work SELECT t.organization_id, t.task_id, NULL, 0, NULL, 0, 0, t.created_at, "
                  "NULL FROM orchestration.task t WHERE t.state = 'TASK_STATE_SUBMITTED' AND NOT EXISTS (SELECT 1 FROM "
                  "orchestration.task_work w WHERE w.organization_id = t.organization_id AND w.task_id = t.task_id) "
                  "ON CONFLICT DO NOTHING")

    def take(self, worker, lease_seconds, loss_limit, parked=lambda task_id: None):
        """Take the oldest free task, or None. A lease that ran out is a loss; at the limit the task is parked.

        None also if the task that was found has ended in the meantime: the next call finds another one.
        """
        while True:
            with self._transaction() as c:
                self._add_work(c)
                now = time.monotonic()
                row = c.execute(
                    "SELECT w.task_id, w.worker IS NOT NULL, w.losses, w.checkpoint, o.workflow_digest, o.asked_by, "
                    "o.correlation_id::text, extract(epoch FROM o.deadline_at - clock_timestamp())::float8 "
                    "FROM orchestration.task_work w "
                    "JOIN orchestration.task t USING (organization_id, task_id) "
                    "JOIN orchestration.task_order o USING (organization_id, task_id) "
                    "WHERE t.state NOT IN " + _ENDED + " AND w.parked_at IS NULL AND w.next_at <= clock_timestamp() "
                    "AND (w.worker IS NULL OR w.lease_until <= clock_timestamp()) "
                    "ORDER BY w.next_at, w.task_id LIMIT 1 FOR UPDATE OF w SKIP LOCKED").fetchone()
                if row is None:
                    return None
                task_id, lost, losses, checkpoint, digest, person, correlation, left = row
                if self._state(c, task_id) in ENDED:
                    return None
                losses += lost
                if lost and losses >= loss_limit:
                    c.execute("UPDATE orchestration.task_work SET worker = NULL, lease_until = NULL, fence = fence + 1, "
                              "losses = %s, parked_at = clock_timestamp() WHERE task_id = %s", (losses, task_id))
                else:
                    fence = c.execute(
                        "UPDATE orchestration.task_work SET worker = %s, fence = fence + 1, losses = %s, "
                        "lease_until = clock_timestamp() + make_interval(secs => %s) WHERE task_id = %s RETURNING fence",
                        (worker, losses, lease_seconds, task_id)).fetchone()[0]
                    return Taken(task_id, worker, fence, checkpoint, digest, person, correlation, now + left)
            parked(task_id)

    @staticmethod
    def _state(c, task_id):
        """The state as it is now. Whoever changes it holds the lock on the task's work row, so ask this after that lock:
        the statement that took the lock may have seen an older state."""
        return c.execute("SELECT state FROM orchestration.task WHERE task_id = %s", (task_id,)).fetchone()[0]

    def _hold(self, c, taken):
        """Lock the task's row, if it is still this worker's. Every write of a worker goes through here first."""
        row = c.execute("SELECT 1 FROM orchestration.task_work WHERE task_id = %s AND worker = %s AND fence = %s FOR UPDATE",
                        (taken.task_id, taken.worker, taken.fence)).fetchone()
        if row is None:
            raise Lost()

    def renew(self, taken, lease_seconds):
        with self._transaction() as c:
            self._hold(c, taken)
            c.execute("UPDATE orchestration.task_work SET lease_until = clock_timestamp() + make_interval(secs => %s) "
                      "WHERE task_id = %s", (lease_seconds, taken.task_id))

    def release(self, taken):
        """A clean stop: the task is free at once, and that is no loss."""
        with self._transaction() as c:
            self._hold(c, taken)
            self._let_go(c, taken.task_id)

    def _let_go(self, c, task_id):
        c.execute("UPDATE orchestration.task_work SET worker = NULL, lease_until = NULL WHERE task_id = %s", (task_id,))

    def _change(self, c, task_id, state, reason):
        before = self._state(c, task_id)
        version = c.execute("UPDATE orchestration.task SET state = %s, version = version + 1, updated_at = clock_timestamp() "
                            "WHERE task_id = %s RETURNING version", (state, task_id)).fetchone()[0]
        c.execute("INSERT INTO orchestration.task_event VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp())",
                  (self.organization, task_id, version, before, state, reason))

    def _end(self, c, task_id, state, reason):
        self._change(c, task_id, state, reason)
        self._let_go(c, task_id)
        c.execute("SELECT orchestration.delete_task_texts(%s)", (task_id,))

    def end(self, taken, state, reason):
        with self._transaction() as c:
            self._hold(c, taken)
            self._end(c, taken.task_id, state, reason)

    def begin_step(self, taken, place, step, lease_seconds):
        """The one way to begin a step: ask everything and write the step down in one transaction, before it runs."""
        over = False
        with self._transaction() as c:
            self._hold(c, taken)
            state, late = c.execute(
                "SELECT t.state, o.deadline_at <= clock_timestamp() FROM orchestration.task t "
                "JOIN orchestration.task_order o USING (organization_id, task_id) WHERE t.task_id = %s",
                (taken.task_id,)).fetchone()
            if state in ENDED:
                self._let_go(c, taken.task_id)
                over = True
            elif late:
                self._end(c, taken.task_id, "TASK_STATE_FAILED", "TIME_OVER")
                over = True
            else:
                if state == "TASK_STATE_SUBMITTED":
                    self._change(c, taken.task_id, "TASK_STATE_WORKING", "TAKEN")
                c.execute("UPDATE orchestration.task_step SET outcome = 'OUTCOME_UNKNOWN', ended_at = clock_timestamp() "
                          "WHERE task_id = %s AND outcome IS NULL", (taken.task_id,))
                step_id = "step." + uuid.uuid4().hex
                c.execute("INSERT INTO orchestration.task_step SELECT %s, %s, %s, %s, %s, coalesce(max(try), 0) + 1, %s, %s, "
                          "clock_timestamp() FROM orchestration.task_step WHERE task_id = %s AND place = %s",
                          (self.organization, taken.task_id, step_id, step["name"], place, step["kind"], taken.fence,
                           taken.task_id, place))
                c.execute("UPDATE orchestration.task_work SET lease_until = clock_timestamp() + make_interval(secs => %s) "
                          "WHERE task_id = %s", (lease_seconds, taken.task_id))
        if over:
            raise Over()
        return step_id

    def read_inputs(self, taken, sources):
        """The texts that a step works on: the person's own words, or the output of an earlier step."""
        found = []
        with self._transaction() as c:
            self._hold(c, taken)
            for source in sources:
                if source == "task.text":
                    row = c.execute("SELECT body FROM orchestration.task_text WHERE task_id = %s AND kind = 'ASKED'",
                                    (taken.task_id,)).fetchone()
                else:
                    row = c.execute("SELECT x.body FROM orchestration.task_step s JOIN orchestration.task_text x ON "
                                    "x.organization_id = s.organization_id AND x.task_id = s.task_id AND x.text_id = "
                                    "s.output_text_id WHERE s.task_id = %s AND s.step_name = %s AND s.outcome = 'SUCCEEDED'",
                                    (taken.task_id, source)).fetchone()
                found.append(row[0])
        return found

    def finish_step(self, taken, place, step_id, output, last):
        """Output, outcome and checkpoint in one transaction; with the last step the end of the task too."""
        with self._transaction() as c:
            self._hold(c, taken)
            text_id = self._put_text(c, taken.task_id, "OUTPUT", output.text)
            self._outcome(c, taken, step_id, "SUCCEEDED", text_id)
            c.execute("UPDATE orchestration.task_work SET checkpoint = %s, losses = 0 WHERE task_id = %s", (place, taken.task_id))
            if last:
                self._end(c, taken.task_id, "TASK_STATE_COMPLETED", "FINISHED")

    def finish_with_ending(self, taken, place, step_id, ending):
        """Text, ending and state in one transaction. An answer whose show time is over is stored as no answer; so is one with more
        than 30 seconds left, since the clock was set back after its check."""
        with self._transaction() as c:
            self._hold(c, taken)
            word, reason, retryable = ending.word, ending.reason, ending.retryable
            text_id, checked, show = None, None, None
            if word == "ANSWERED":
                until, wrong_time = c.execute(
                    "SELECT until, until <= clock_timestamp() OR until > clock_timestamp() + interval '30 seconds' "
                    "FROM (SELECT %s + make_interval(secs => %s) AS until) x", (ending.checked_at, ending.show_for_seconds)).fetchone()
                if wrong_time:
                    word, reason, retryable = "NOT_ANSWERED", "LAST_CHECK_UNAVAILABLE", True
                else:
                    text_id = self._put_text(c, taken.task_id, "ANSWER", ending.text, ending.references, until)
                    checked, show = ending.checked_at, ending.show_for_seconds
            c.execute("INSERT INTO orchestration.task_ending VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())",
                      (self.organization, taken.task_id, word, ending.operation_id, retryable, reason, checked, show, text_id))
            self._outcome(c, taken, step_id, "SUCCEEDED", None)
            c.execute("UPDATE orchestration.task_work SET checkpoint = %s, losses = 0 WHERE task_id = %s", (place, taken.task_id))
            self._end(c, taken.task_id, "TASK_STATE_COMPLETED", "FINISHED")

    def fail_step(self, taken, step_id):
        with self._transaction() as c:
            self._hold(c, taken)
            self._outcome(c, taken, step_id, "FAILED", None)
            self._end(c, taken.task_id, "TASK_STATE_FAILED", "STEP_FAILED")

    def _outcome(self, c, taken, step_id, outcome, text_id):
        c.execute("UPDATE orchestration.task_step SET outcome = %s, output_text_id = %s, ended_at = clock_timestamp() "
                  "WHERE task_id = %s AND step_id = %s", (outcome, text_id, taken.task_id, step_id))

    def sweep(self):
        """End what is past its deadline, whoever holds it, and delete the answers whose time is over. More than 30 seconds
        left, which no answer gets, mean a clock that was set back: those go too."""
        with self._transaction() as c:
            self._add_work(c)
            late = c.execute("SELECT w.task_id FROM orchestration.task_work w JOIN orchestration.task t USING "
                             "(organization_id, task_id) JOIN orchestration.task_order o USING (organization_id, task_id) "
                             "WHERE t.state NOT IN " + _ENDED + " AND o.deadline_at <= clock_timestamp() "
                             "LIMIT 100 FOR UPDATE OF w SKIP LOCKED").fetchall()
            for (task_id,) in late:
                if self._state(c, task_id) in ENDED:
                    continue
                c.execute("UPDATE orchestration.task_work SET fence = fence + 1 WHERE task_id = %s", (task_id,))
                self._end(c, task_id, "TASK_STATE_FAILED", "TIME_OVER")
            shown = c.execute("SELECT DISTINCT x.task_id FROM orchestration.task_text x WHERE x.kind = 'ANSWER' "
                              "AND (x.show_until <= clock_timestamp() OR x.show_until > clock_timestamp() + interval '30 seconds') "
                              "LIMIT 100").fetchall()
            for (task_id,) in shown:
                c.execute("SELECT orchestration.delete_task_texts(%s)", (task_id,))
