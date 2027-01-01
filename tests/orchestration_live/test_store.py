"""The store on a real PostgreSQL: one end, one row for each change, and nothing from a worker that was passed over."""

import datetime
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import psycopg

import pg
from helpers import CALLER, OTHER, PERSON, order, three_steps
from planeon_execution.orchestration import store
from planeon_execution.orchestration.worker import Ending, Output, StepFailed, Worker


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.server = pg.server()
        self.organization = pg.new_organization()
        self.api, self.work = pg.stores(self.organization)
        self.workflow = three_steps()

    def worker(self, execute=None, **more):
        more.setdefault("lease_seconds", 5)
        return Worker(self.work, [self.workflow], {"FIXED": execute} if execute else None, **more)

    def rows(self, text):
        return self.server.sql("planeon", text % {"o": "organization_id = '%s'" % self.organization})

    def events(self):
        return self.rows("SELECT string_agg(to_state || ' ' || reason_code, ',' ORDER BY sequence) "
                         "FROM orchestration.task_event WHERE %(o)s").replace("TASK_STATE_", "")

    def test_a_task_goes_from_submitted_to_completed(self):
        task = self.api.submit(order(self.workflow))
        self.assertEqual(task.state, "TASK_STATE_SUBMITTED")
        self.assertTrue(self.worker().run_once())
        seen = self.api.snapshot(task.task_id, PERSON, CALLER)
        self.assertEqual((seen["state"], seen["version"]), ("TASK_STATE_COMPLETED", 3))
        self.assertNotIn("ending", seen)
        self.assertEqual(self.events(), "SUBMITTED ACCEPTED,WORKING TAKEN,COMPLETED FINISHED")
        self.assertFalse(self.worker().run_once())

    def test_each_step_gets_the_output_of_the_one_before(self):
        seen = []

        def execute(step, inputs, context):
            seen.append((step["name"], inputs))
            return Output(inputs[0] + "+" + step["name"])

        self.api.submit(order(self.workflow, text="t"))
        self.worker(execute).run_once()
        self.assertEqual(seen, [("one", ["t"]), ("two", ["t+one"]), ("three", ["t+one+two"])])

    def test_the_same_key_gives_the_same_task_and_another_body_is_a_conflict(self):
        first = self.api.submit(order(self.workflow, key="k" * 16))
        self.assertEqual(self.api.submit(order(self.workflow, key="k" * 16)), first)
        with self.assertRaises(store.KeyConflict):
            self.api.submit(order(self.workflow, key="k" * 16, text="another"))
        self.assertNotEqual(self.api.submit(order(self.workflow, key="k" * 16, person=OTHER)).task_id, first.task_id)
        self.assertNotEqual(self.api.submit(order(self.workflow, key="k" * 16, caller="gateway.other")).task_id, first.task_id)
        self.worker().run_once()
        self.assertEqual(self.api.submit(order(self.workflow, key="k" * 16)), first)

    def test_the_same_key_at_the_same_moment_makes_one_task(self):
        found, gate = [], threading.Barrier(6)

        def submit():
            api, _ = pg.stores(self.organization)
            gate.wait()
            found.append(api.submit(order(self.workflow, key="z" * 16)).task_id)

        threads = [threading.Thread(target=submit) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len(found), len(set(found))), (6, 1))
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task WHERE %(o)s"), "1")

    def test_another_person_and_another_organization_see_nothing(self):
        task = self.api.submit(order(self.workflow))
        self.assertIsNone(self.api.snapshot(task.task_id, OTHER, CALLER))
        self.assertIsNone(self.api.snapshot(task.task_id, PERSON, "gateway.other"))
        foreign_api, foreign_work = pg.stores(pg.new_organization())
        self.assertIsNone(foreign_api.snapshot(task.task_id, PERSON, CALLER))
        self.assertFalse(Worker(foreign_work, [self.workflow]).run_once())
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_SUBMITTED")

    def test_a_worker_that_was_passed_over_writes_nothing_more(self):
        self.api.submit(order(self.workflow))
        old = self.work.take("11111111-1111-4111-8111-111111111111", 1, 5)
        step = self.work.begin_step(old, 1, self.workflow.steps[0], 1)
        time.sleep(1.2)
        new = self.work.take("22222222-2222-4222-8222-222222222222", 30, 5)
        self.assertEqual((new.task_id, new.fence), (old.task_id, old.fence + 1))
        for late in (lambda: self.work.finish_step(old, 1, step, Output("late"), False),
                     lambda: self.work.begin_step(old, 1, self.workflow.steps[0], 1),
                     lambda: self.work.end(old, "TASK_STATE_FAILED", "STEP_FAILED"),
                     lambda: self.work.release(old), lambda: self.work.renew(old, 5)):
            with self.assertRaises(store.Lost):
                late()
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE kind = 'OUTPUT' AND %(o)s"), "0")

    def test_the_same_worker_with_an_older_fence_writes_nothing_more(self):
        self.api.submit(order(self.workflow))
        one = "11111111-1111-4111-8111-111111111111"
        old = self.work.take(one, 0, 5)
        time.sleep(0.05)
        new = self.work.take(one, 30, 5)
        self.assertEqual((new.worker, new.fence), (old.worker, old.fence + 1))
        for late in (lambda: self.work.begin_step(old, 1, self.workflow.steps[0], 1), lambda: self.work.release(old),
                     lambda: self.work.renew(old, 5)):
            with self.assertRaises(store.Lost):
                late()
        self.work.renew(new, 5)

    def ended_meanwhile(self):
        """What a statement sees whose snapshot is older than the end of the task: the ended task still looks open."""
        return mock.patch.object(store, "_ENDED", "('NONE')")

    def test_a_task_that_ended_meanwhile_is_not_taken(self):
        self.api.submit(order(self.workflow))
        self.worker().run_once()
        before = self.rows("SELECT * FROM orchestration.task_work WHERE %(o)s")
        with self.ended_meanwhile():
            self.assertIsNone(self.work.take("11111111-1111-4111-8111-111111111111", 30, 5))
        self.assertEqual(self.rows("SELECT * FROM orchestration.task_work WHERE %(o)s"), before)

    def test_the_sweep_passes_over_a_task_that_ended_meanwhile(self):
        self.api.submit(order(self.workflow, seconds=1))
        self.worker().run_once()
        late = self.api.submit(order(self.workflow, seconds=1))
        time.sleep(1.1)
        with self.ended_meanwhile():
            self.work.sweep()
        self.assertEqual(self.events().count("COMPLETED"), 1)
        self.assertEqual(self.api.snapshot(late.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")

    def test_no_step_begins_in_a_task_that_has_ended(self):
        self.api.submit(order(self.workflow))
        taken = self.work.take("11111111-1111-4111-8111-111111111111", 30, 5)
        self.rows("UPDATE orchestration.task SET state = 'TASK_STATE_CANCELED', version = version + 1 WHERE %(o)s")
        with self.assertRaises(store.Over):
            self.work.begin_step(taken, 1, self.workflow.steps[0], 5)
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_step WHERE %(o)s"), "0")

    def test_a_fault_while_storing_fails_the_step_and_the_worker_goes_on(self):
        good = {"word": "ANSWERED", "text": "t", "show_for_seconds": 9}
        for result in (lambda: Output("a\0b"), lambda: Output("\ud800"),
                       lambda: Ending(checked_at=self.work.clock(), **{**good, "text": "a\0b"}, references=[{"a": "b"}]),
                       lambda: Ending(checked_at=self.work.clock(), **good, references=[{"a": "\0"}])):
            task = self.api.submit(order(self.workflow))
            self.assertTrue(self.worker(lambda step, inputs, context: result()).run_once())
            self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")
        task = self.api.submit(order(self.workflow))
        self.worker().run_once()
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_COMPLETED")

    def test_a_passing_fault_of_the_database_is_tried_again(self):
        task = self.api.submit(order(self.workflow))
        worker = self.worker(lease_seconds=1)
        for fault in (psycopg.errors.IdleInTransactionSessionTimeout, psycopg.InterfaceError, psycopg.errors.ReadOnlySqlTransaction):
            with self.subTest(fault.__name__):
                with mock.patch.object(self.work, "finish_step", side_effect=fault("passing")), self.assertRaises(fault):
                    worker.run_once()
                self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_WORKING")
                time.sleep(1.1)
        self.assertTrue(worker.run_once())
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_COMPLETED")

    def test_a_login_whose_file_is_gone_is_not_ready(self):
        self.assertTrue(self.work.ready())
        self.work.database.settings["passwordFile"] = "/nowhere/password"
        self.assertFalse(self.work.ready())
        with tempfile.NamedTemporaryFile() as password:
            self.work.database.settings["passwordFile"] = password.name
            self.assertTrue(self.work.ready())
            os.chmod(password.name, 0o644)
            self.assertFalse(self.work.ready())

    def test_a_step_knows_the_deadline_of_its_task_also_at_the_second_worker(self):
        left = []

        def execute(step, inputs, context):
            left.append(context.ends - time.monotonic())
            return Output("x")
        self.api.submit(order(self.workflow, seconds=60))
        self.assertIsNotNone(self.work.take("11111111-1111-4111-8111-111111111111", 0, 5))
        time.sleep(1)
        self.worker(execute).run_once()
        self.assertEqual(len(left), 3)
        for seconds in left:
            self.assertTrue(50 < seconds <= 59, seconds)

    def test_two_workers_never_hold_one_task(self):
        self.api.submit(order(self.workflow))
        self.assertIsNotNone(self.work.take("11111111-1111-4111-8111-111111111111", 30, 5))
        self.assertIsNone(self.work.take("22222222-2222-4222-8222-222222222222", 30, 5))

    def test_a_long_step_keeps_its_lease(self):
        ran = []

        def slow(step, inputs, context):
            ran.append(step["name"])
            if step["name"] == "one":
                time.sleep(2.5)
                self.assertIsNone(pg.stores(self.organization)[1].take("22222222-2222-4222-8222-222222222222", 30, 5))
            return Output("x")

        self.api.submit(order(self.workflow))
        self.worker(slow, lease_seconds=1).run_once()
        self.assertEqual(ran, ["one", "two", "three"])
        self.assertEqual(self.events().count("COMPLETED"), 1)

    def test_at_the_loss_limit_the_task_is_parked(self):
        self.api.submit(order(self.workflow))
        for _ in range(2):
            self.assertIsNotNone(self.work.take("11111111-1111-4111-8111-111111111111", 0, 2))
            time.sleep(0.05)
        self.assertIsNone(self.work.take("11111111-1111-4111-8111-111111111111", 0, 2))
        self.assertEqual(self.rows("SELECT losses, parked_at IS NOT NULL FROM orchestration.task_work WHERE %(o)s"), "2|t")

    def test_a_clean_stop_counts_no_loss_and_goes_on(self):
        ran, stop = [], threading.Event()

        def execute(step, inputs, context):
            ran.append(step["name"])
            if step["name"] == "one":
                stop.set()
            return Output("x")

        task = self.api.submit(order(self.workflow))
        self.worker(execute, stop=stop).run_once()
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_WORKING")
        self.assertEqual(self.rows("SELECT losses, checkpoint, worker IS NULL FROM orchestration.task_work WHERE %(o)s"), "0|1|t")
        stop.clear()
        self.worker(execute, stop=stop).run_once()
        self.assertEqual(ran, ["one", "two", "three"])

    def test_a_step_that_fails_ends_the_task(self):
        for fault in (StepFailed("no"), ValueError("secret text")):
            def execute(step, inputs, context):
                raise fault
            task = self.api.submit(order(self.workflow))
            self.worker(execute).run_once()
            self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")
        self.assertIn("FAILED STEP_FAILED", self.events())

    def test_the_deadline_ends_a_task_that_nobody_holds(self):
        task = self.api.submit(order(self.workflow, seconds=1))
        time.sleep(1.1)
        self.work.sweep()
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")
        self.assertIn("FAILED TIME_OVER", self.events())

    def test_no_step_begins_after_the_deadline(self):
        ran = []

        def slow(step, inputs, context):
            ran.append(step["name"])
            time.sleep(1.2)
            return Output("x")

        task = self.api.submit(order(self.workflow, seconds=1))
        self.worker(slow).run_once()
        self.assertEqual(ran, ["one"])
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")

    def test_an_unknown_workflow_ends_the_task(self):
        self.api.submit(order(self.workflow))
        Worker(self.work, []).run_once()
        self.assertIn("FAILED WORKFLOW_GONE", self.events())

    def answer(self, **more):
        task = self.api.submit(order(self.workflow))
        parts = dict(word="ANSWERED", text="Thirty days.", references=[{"documentId": "document.one", "page": 4}],
                     show_for_seconds=2)
        parts.update(more)
        ago = parts.pop("ago", 0)
        ran = []

        def execute(step, inputs, context):
            ran.append(step["name"])
            return Ending(checked_at=self.work.clock() - datetime.timedelta(seconds=ago), **parts)

        self.worker(execute).run_once()
        self.assertEqual(ran, ["one"])
        return task

    def test_an_answer_is_shown_with_its_source_for_its_time_alone(self):
        task = self.answer()
        ending = self.api.snapshot(task.task_id, PERSON, CALLER)["ending"]
        self.assertEqual((ending["word"], ending["text"], ending["showForSeconds"]), ("ANSWERED", "Thirty days.", 2))
        self.assertEqual(ending["references"], [{"documentId": "document.one", "page": 4}])
        time.sleep(1.2)
        ending = self.api.snapshot(task.task_id, PERSON, CALLER)["ending"]
        self.assertEqual((ending["word"], "text" in ending, "references" in ending), ("ANSWERED", False, False))
        time.sleep(1)
        self.work.sweep()
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")

    def test_an_answer_whose_show_time_is_over_is_never_stored(self):
        task = self.answer(ago=3)
        ending = self.api.snapshot(task.task_id, PERSON, CALLER)["ending"]
        self.assertEqual((ending["word"], ending["reason"], ending["retryable"]), ("NOT_ANSWERED", "LAST_CHECK_UNAVAILABLE", True))
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")

    def test_a_clock_that_was_set_back_before_the_store_leaves_no_answer(self):
        task = self.answer(ago=-60)
        ending = self.api.snapshot(task.task_id, PERSON, CALLER)["ending"]
        self.assertEqual((ending["word"], ending["reason"], ending["retryable"]), ("NOT_ANSWERED", "LAST_CHECK_UNAVAILABLE", True))
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")

    def test_a_clock_before_the_last_check_shows_no_text(self):
        task = self.answer(ago=-10)
        ending = self.api.snapshot(task.task_id, PERSON, CALLER)["ending"]
        self.assertEqual((ending["word"], "text" in ending, "references" in ending), ("ANSWERED", False, False))

    def test_a_clock_that_was_set_back_brings_no_text_up_again(self):
        self.answer(show_for_seconds=30)
        self.work.sweep()
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "1")
        # As if the clock had gone back an hour: what was written stands an hour ahead of it.
        self.rows("UPDATE orchestration.task_text SET show_until = show_until + interval '1 hour' WHERE %(o)s")
        self.rows("UPDATE orchestration.task_ending SET last_check_requested_at = last_check_requested_at + interval '1 hour' WHERE %(o)s")
        self.work.sweep()
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")

    def test_no_answer_and_a_withheld_one(self):
        for word, reason in (("NOT_ANSWERED", "NOTHING_FOUND"), ("WITHHELD_AT_LAST_CHECK", None)):
            task = self.answer(word=word, reason=reason, text=None, references=None, show_for_seconds=None)
            seen = self.api.snapshot(task.task_id, PERSON, CALLER)
            self.assertEqual((seen["state"], seen["ending"]["word"], seen["ending"].get("reason")),
                             ("TASK_STATE_COMPLETED", word, reason))
            self.assertNotIn("text", seen["ending"])

    def test_an_answer_without_a_source_is_no_answer(self):
        with self.assertRaises(StepFailed):  # the form itself says no, before the database does
            Ending("ANSWERED", text="t", references=[], show_for_seconds=2, checked_at="now")
        task = self.answer(references=[])
        self.assertEqual(self.api.snapshot(task.task_id, PERSON, CALLER)["state"], "TASK_STATE_FAILED")

    def test_all_texts_are_gone_at_the_end(self):
        self.api.submit(order(self.workflow, text="planted-question"))
        self.worker().run_once()
        self.assertEqual(self.rows("SELECT count(*) FROM orchestration.task_text WHERE %(o)s"), "0")
        for table in ("task", "task_event", "task_order", "task_key", "task_work", "task_step"):
            self.assertNotIn("planted", self.rows("SELECT * FROM orchestration." + table + " WHERE %(o)s"))

    def test_each_program_reads_and_writes_its_own_kinds_of_text(self):
        task = self.api.submit(order(self.workflow))

        def as_role(database, role, text, *values):
            with database.connect() as c, c.transaction():
                c.execute("SET LOCAL ROLE planeon_ex_orchestration_" + role)
                c.execute("SELECT set_config('planeon.organization_id', %s, true)", (self.organization,))
                return c.execute(text, values).fetchall() if text.startswith("SELECT") else c.execute(text, values)
        count = "SELECT count(*) FROM orchestration.task_text"
        self.assertEqual(as_role(self.work.database, "worker", count), [(1,)])
        self.assertEqual(as_role(self.api.database, "api", count), [(0,)])
        put = ("INSERT INTO orchestration.task_text VALUES (%s, %s, gen_random_uuid(), %s, 'x', 'hmac-sha256:' || repeat('0', 64), "
               "%s, %s, now())")
        answer = '[{"a": 1}]', "2100-01-01"
        for database, role, kind, more in ((self.api.database, "api", "OUTPUT", (None, None)), (self.api.database, "api", "ANSWER", answer),
                                           (self.work.database, "worker", "ASKED", (None, None))):
            with self.subTest(role + " " + kind), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                as_role(database, role, put, self.organization, task.task_id, kind, *more)
        as_role(self.work.database, "worker", put, self.organization, task.task_id, "OUTPUT", None, None)

    def test_a_named_server_that_is_missing_is_a_failure(self):
        for place in ("/nowhere", ""):
            with self.subTest(place), mock.patch.dict(os.environ, {"PLANEON_TEST_PG_BIN": place}), \
                    self.assertRaises((RuntimeError, unittest.SkipTest)) as no:
                pg._bin()
            self.assertIsInstance(no.exception, RuntimeError)

    def test_every_function_names_its_whole_search_path(self):
        """For every function of the schema, also those that come later."""
        found = self.server.sql("planeon", "SELECT proname, proconfig FROM pg_proc WHERE pronamespace = 'orchestration'::regnamespace")
        self.assertIn("delete_task_texts|", found)
        for line in found.splitlines():
            with self.subTest(line):
                self.assertTrue(line.endswith('|{"search_path=pg_catalog, pg_temp"}'))

    def test_nobody_makes_temporary_objects_here(self):
        for who in ("public", "api_login", "worker_login", "planeon_ex_orchestration_api", "planeon_ex_orchestration_worker"):
            with self.subTest(who):
                self.assertEqual(self.server.sql("planeon", "SELECT has_database_privilege('%s', 'planeon', 'TEMPORARY')" % who), "f")

    def test_the_set_up_ends_if_it_cannot_close_the_database_for_temporary_objects(self):
        self.server.sql("postgres", "CREATE DATABASE foreign_owner")
        self.addCleanup(self.server.sql, "postgres", "DROP DATABASE foreign_owner")
        self.server.sql("postgres", "GRANT CREATE ON DATABASE foreign_owner TO setup_login WITH GRANT OPTION")
        for before, said in (("SELECT 1", "REVOKE TEMPORARY ON DATABASE foreign_owner FROM PUBLIC"),
                             ("REVOKE TEMPORARY ON DATABASE foreign_owner FROM PUBLIC", "already exists")):  # it goes on to the roles
            self.server.sql("postgres", before)
            with self.subTest(before), self.assertRaisesRegex(RuntimeError, said):
                self.server.set_up("foreign_owner")

    def test_the_database_itself_refuses(self):
        self.api.submit(order(self.workflow))
        self.worker().run_once()
        for database, role, text in (
                (self.work.database, "worker", "UPDATE orchestration.task SET state = 'TASK_STATE_WORKING', version = version + 1"),
                (self.work.database, "worker", "DELETE FROM orchestration.task_event"),
                (self.work.database, "worker", "UPDATE orchestration.task_step SET outcome = 'FAILED'"),
                (self.api.database, "api", "UPDATE orchestration.task SET version = version + 1"),
                (self.api.database, "api", "SELECT * FROM orchestration.task_step"),
                (self.api.database, "worker", "SELECT 1"),
                (self.api.database, "api", "INSERT INTO orchestration.task VALUES "
                 "('tenant.other', 'task.x', 'TASK_STATE_SUBMITTED', 1, now(), now())")):
            with self.subTest(text), self.assertRaises(psycopg.Error):
                with database.connect() as c, c.transaction():
                    c.execute("SET LOCAL ROLE planeon_ex_orchestration_" + role)
                    c.execute("SELECT set_config('planeon.organization_id', %s, true)", (self.organization,))
                    c.execute(text)


if __name__ == "__main__":
    unittest.main()
