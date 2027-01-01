"""The answering step against stand-ins for the knowledge service and the model. No port here; tests/orchestration_live asks over HTTP."""

import inspect
import json
import time
import unittest
import uuid

from helpers import PERSON
from stand_in import ONE, QUESTION, TWO, StandIn, confirms, matches, passage, says
from planeon_execution.orchestration import terms
from planeon_execution.orchestration.answer import Answerer, Neighbour
from planeon_execution.orchestration.worker import Context, StepFailed

STEP = {"name": "answer", "kind": "ANSWER", "from": ["task.text"], "onFailure": "FAIL"}


class AnswerTest(unittest.TestCase):
    def neighbour(self, stand_in, token):
        stand_in.token = token
        return stand_in

    def ask(self, knowledge, model, context=None, **limits):
        self.context = context or Context("task." + uuid.uuid4().hex, PERSON, str(uuid.uuid4()))
        limits = {"knowledge_seconds": 1, "model_seconds": 1, "check_seconds": 1, "clock": lambda: "now", **limits}
        answerer = Answerer(self.neighbour(knowledge, "knowledge-token-0001-of-the-test"), self.neighbour(model, "model-key-0000000001-of-the-test"),
                            "model.default", **limits)
        return answerer(STEP, [QUESTION], self.context)

    def test_an_answer_with_its_source(self):
        knowledge, model = StandIn(matches(ONE, TWO), check=confirms(ONE, TWO)), StandIn(says("No fee at the end [2]."))
        ending = self.ask(knowledge, model)
        self.assertEqual((ending.word, ending.text, ending.checked_at), ("ANSWERED", "No fee at the end [2].", "now"))
        self.assertEqual(ending.references, [{"reference": TWO["reference"], "text": TWO["text"]}])
        path, headers, body = knowledge.asked[0]
        self.assertEqual((path, body), ("/knowledge/v1/retrieve", {
            "schemaVersion": "harness.planeon.ai/retrieve-request/v1alpha1", "question": QUESTION, "topK": 5}))
        self.assertEqual((headers["Planeon-Workload-Token"], headers["Planeon-Asked-By"], headers["x-correlation-id"]),
                         ("knowledge-token-0001-of-the-test", PERSON, self.context.correlation_id))
        self.assertEqual(ending.operation_id, knowledge.asked[0][1]["Planeon-Operation-Id"])
        user = model.asked[0][2]["messages"][1]["content"]
        self.assertTrue(user.startswith("Passages:\n\n[1]\nThe fee is 1 percent.\n\n[2]\n") and user.endswith(QUESTION))
        path, headers, body = model.asked[0]
        self.assertEqual((path, set(body), body["model"], body["temperature"]), (
            "/v1/chat/completions", {"model", "messages", "max_completion_tokens", "temperature"}, "model.default", 0))
        self.assertEqual(headers["Planeon-Workload-Token"], "model-key-0000000001-of-the-test")
        self.assertEqual(headers["Planeon-Request-Id"], "call." + ending.operation_id)
        self.assertEqual(headers["Planeon-Time-Left-Ms"], "1000")
        self.assertNotIn(PERSON, json.dumps(model.asked[0][2]) + json.dumps(model.asked[0][1]))

    def none(self, reason, retryable, knowledge, model, asked_model=None, **more):
        ending = self.ask(knowledge, model, **more)
        self.assertEqual((ending.word, ending.reason, ending.retryable, ending.text), ("NOT_ANSWERED", reason, retryable, None))
        if asked_model is not None:
            self.assertEqual(len(model.asked), asked_model)

    def test_nothing_found_never_asks_the_model(self):
        self.none("NO_MATCH", False, StandIn(matches()), StandIn(says("x [1]")), 0)

    def test_refusals_of_the_search(self):
        for status, reason, retryable in ((403, "SEARCH_NOT_PERMITTED", False), (503, "PERMISSION_UNAVAILABLE", True),
                                          (503, "INDEX_UNAVAILABLE", True), (503, "INDEX_STALE", True)):
            with self.subTest(reason):
                self.none(reason, retryable, StandIn((status, {"reasonCode": reason, "retryable": retryable})),
                          StandIn(says("x [1]")), 0)

    def test_a_search_that_is_no_reply(self):
        broken = passage("The fee is 1 percent.")
        broken["text"] = "The fee is 9 percent."
        for reply in ((500, b"secret"), (200, b"{"), (200, {"outcome": "MATCHES", "passages": []}), (200, [1]),
                      (403, {"reasonCode": "OTHER"}), matches(broken), matches(ONE, ONE, ONE, ONE, ONE, ONE)):
            with self.subTest(str(reply)[:60]):
                self.none("INDEX_UNAVAILABLE", True, StandIn(reply), StandIn(says("x [1]")), 0)

    def test_a_model_without_a_good_answer(self):
        for reply, reason, retryable in (
                ((503, b""), "MODEL_UNAVAILABLE", True), ((200, b"{"), "MODEL_UNAVAILABLE", True),
                ((200, {"choices": []}), "MODEL_UNAVAILABLE", True), (says("cut [1]", "length"), "MODEL_UNAVAILABLE", True),
                (says(None), "MODEL_UNAVAILABLE", True), (says("x [7]"), "ANSWER_SOURCES_UNREADABLE", False),
                (says("The passages do not say."), "NO_MATCH", False)):
            with self.subTest(str(reply)[:60]):
                self.none(reason, retryable, StandIn(matches(ONE)), StandIn(reply), 1)

    def test_a_neighbour_that_does_not_know_us_is_a_fault_and_no_ending(self):
        for status in (400, 401, 404):
            with self.subTest(status), self.assertRaises(StepFailed):
                self.ask(StandIn((status, b"")), StandIn(says("x [1]")))
        for status in (400, 401, 404, 422):
            with self.subTest(status), self.assertRaises(StepFailed):
                self.ask(StandIn(matches(ONE)), StandIn((status, {"error": {"code": "INVALID_REQUEST"}})))

    def test_passages_that_do_not_fit_are_left_out_whole(self):
        long = passage("b" * 20000), passage("c" * 20000, 20000)
        model = StandIn(says("x [1]"))
        self.assertEqual(self.ask(StandIn(matches(*long), check=confirms(long[0])), model).word, "ANSWERED")
        self.assertNotIn("ccc", model.asked[0][2]["messages"][1]["content"])
        self.none("BUDGET_EXHAUSTED", False, StandIn(matches(passage("d" * 40000))), StandIn(says("x [1]")), 0)

    def test_the_last_check_asks_for_every_passage_that_the_model_was_given(self):
        knowledge = StandIn(matches(ONE, TWO), check=confirms(ONE, TWO, seconds=7))
        ending = self.ask(knowledge, StandIn(says("a [2]")))
        self.assertEqual((ending.word, ending.show_for_seconds), ("ANSWERED", 7))
        self.assertEqual(ending.references, [{"reference": TWO["reference"], "text": TWO["text"]}])
        (_, first, _), (path, headers, body) = knowledge.asked
        self.assertEqual(path, "/knowledge/v1/answers:check")
        self.assertEqual(body, {"schemaVersion": "harness.planeon.ai/resolve-request/v1alpha1",
                                "references": [ONE["reference"], TWO["reference"]]})
        for name in ("Planeon-Workload-Token", "Planeon-Asked-By", "Planeon-Operation-Id", "x-correlation-id"):
            self.assertEqual(headers[name], first[name])

    def test_the_show_time_counts_from_before_the_check(self):
        times, asked = iter(("before", "after")), []

        def check():
            asked.append(next(times))
            return confirms(ONE)
        knowledge = StandIn(matches(ONE), check=check)
        ending = self.ask(knowledge, StandIn(says("x [1]")), clock=lambda: next(times))
        self.assertEqual((ending.checked_at, asked), ("before", ["after"]))

    def test_the_last_check_holds_the_text_back(self):
        good = confirms(ONE, TWO)[1]
        away = ("NOT_ANSWERED", "LAST_CHECK_UNAVAILABLE")
        for check, (word, reason) in (
                ((200, {"ending": "WITHHELD_AT_LAST_CHECK", "retryable": True}), ("WITHHELD_AT_LAST_CHECK", None)),
                ((200, {"ending": "NOT_ANSWERED", "reason": "PASSAGE_SUPERSEDED", "retryable": True}),
                 ("NOT_ANSWERED", "PASSAGE_SUPERSEDED")),
                ((200, {"ending": "NOT_ANSWERED", "reason": "OTHER", "retryable": True}), away),
                ((200, {"ending": "WITHHELD_AT_LAST_CHECK", "retryable": True, "why": "x"}), away),
                ((200, {**good, "more": 1}), away), ((200, {**good, "retryable": True}), away), ((200, {**good, "retryable": 0}), away),
                ((200, {**good, "showForSeconds": 0}), away), ((200, {**good, "showForSeconds": 31}), away),
                ((200, {**good, "showForSeconds": True}), away), ((200, {**good, "showForSeconds": 5.0}), away),
                ((200, {**good, "references": []}), away), (confirms(ONE), away), (confirms(TWO, ONE), away),
                ((503, good), away), ((200, [good]), away), ((200, b""), away), ((200, b"{"), away),
                ((500, b""), away), ((400, b""), away), ((401, b""), away)):
            with self.subTest(str(check)[:120]):
                ending = self.ask(StandIn(matches(ONE, TWO), check=check), StandIn(says("x [1]")))
                self.assertEqual((ending.word, ending.reason, ending.retryable, ending.text, ending.references),
                                 (word, reason, True, None, None))

    def test_an_answer_with_a_form_that_cannot_be_read_does_not_go_out(self):
        for text in ("a [1] b [2-3]", "a [1; 2]", "a [1] b [passage 2]", "a [1] b [1 and 2]", "a [1] b [2", "a [1] b [1, [2]]",
                     "a [1] b [1\n]", "a [1] b \u30102\u3011", "a [1] b [\u00b2]", "a [1] b [\u0662]",
                     "a [1] within [14 days]"):
            with self.subTest(text):
                knowledge = StandIn(matches(ONE, TWO), check=confirms(ONE, TWO))
                self.none("ANSWER_SOURCES_UNREADABLE", False, knowledge, StandIn(says(text)), 1)
                self.assertEqual(len(knowledge.asked), 1)
        for text in ("a [note] [1]", "a [[1]]", "a [1], 14 days", "a [1] (2) {2} <2> source 2"):
            with self.subTest(text):
                self.assertEqual(self.ask(StandIn(matches(ONE, TWO), check=confirms(ONE, TWO)), StandIn(says(text))).word, "ANSWERED")

    def test_what_cannot_be_stored_is_refused_at_the_edge(self):
        def with_reference(**more):
            row = passage("The fee is 1 percent.")
            row["reference"].update(more)
            return row
        half = {**ONE, "text": "\ud800"}
        for row in (passage("a\0b"), half, with_reference(sourceId="a\0"), with_reference(sourceId="\ud800"), with_reference(sourceId=""),
                    with_reference(sourceId=5), with_reference(sourceId="a" * 201), with_reference(passage={"start": 0, "end": 21, "more": 1}),
                    with_reference(passage={"start": 0.0, "end": 21.0}), with_reference(passage={"start": -1, "end": 20})):
            with self.subTest(ascii(row)[:200]):
                self.none("INDEX_UNAVAILABLE", True, StandIn(matches(row)), StandIn(says("x [1]")), 0)
        for text in ("a\0b [1]", "\ud800 [1]"):
            with self.subTest(ascii(text)):
                self.none("MODEL_UNAVAILABLE", True, StandIn(matches(ONE), check=confirms(ONE)), StandIn(says(text)), 1)

    def test_the_last_check_waits_for_a_withheld_reply(self):
        self.assertGreaterEqual(inspect.signature(Answerer).parameters["check_seconds"].default, 5)

    def ending_in(self, left):
        return Context("task." + uuid.uuid4().hex, PERSON, str(uuid.uuid4()), time.monotonic() + left)

    def test_the_model_gets_what_the_task_has_left(self):
        self.assertEqual(inspect.signature(Answerer).parameters["model_seconds"].default, 180)
        for left, expected in ((300, 180), (100, 94), (17, 11)):
            with self.subTest(left):
                model = StandIn(says("x [1]"))
                ending = self.ask(StandIn(matches(ONE), check=confirms(ONE)), model, self.ending_in(left), model_seconds=180, check_seconds=6)
                self.assertEqual(ending.word, "ANSWERED")
                told = int(model.asked[0][1]["Planeon-Time-Left-Ms"])
                self.assertTrue(expected * 1000 - 900 < told <= expected * 1000, told)

    def test_with_too_little_time_left_the_model_is_not_asked(self):
        def slow():
            time.sleep(0.6)
            return matches(ONE)
        for left, searches in ((-1, 0), (15.9, 0), (16.5, 1)):
            with self.subTest(left):
                knowledge = StandIn(slow)
                self.none("MODEL_UNAVAILABLE", True, knowledge, StandIn(says("x [1]")), 0, context=self.ending_in(left), check_seconds=6)
                self.assertEqual(len(knowledge.asked), searches)

    def test_a_task_lost_before_the_last_check_goes_no_further(self):
        context = Context("task." + uuid.uuid4().hex, PERSON, str(uuid.uuid4()))

        def model():
            context.lost.set()
            return says("x [1]")
        knowledge = StandIn(matches(ONE), check=confirms(ONE))
        with self.assertRaises(terms.Lost):
            self.ask(knowledge, StandIn(model), context)
        self.assertEqual(len(knowledge.asked), 1)

    def test_a_task_that_was_lost_goes_no_further(self):
        context = Context("task." + uuid.uuid4().hex, PERSON, str(uuid.uuid4()))
        context.lost.set()
        knowledge = StandIn(matches(ONE))
        with self.assertRaises(terms.Lost):
            self.ask(knowledge, StandIn(says("x [1]")), context)
        self.assertEqual(knowledge.asked, [])

    def test_a_neighbour_without_tls_is_on_this_machine_alone(self):
        trust = object()
        for address in ("http://example.test:80", "http://127.0.0.1", "http://127.0.0.1:1/x", "http://localhost:1", "http://127.0.0.1:0",
                        "http://127.0.0.1:1" + "@example.test", "https://planeon-program", "https://planeon-program:65536",
                        "https://planeon-program:1/x", "https://a@planeon-program:1", "https://planeon-program.:1", "https://Planeon:1",
                        "https://[::1]:1", "ftp://127.0.0.1:1"):
            with self.subTest(address), self.assertRaises(ValueError):
                Neighbour(address, "t" * 32, trust)
        for address in ("https://127.0.0.1:1", "https://planeon-program:8443"):
            with self.subTest(address), self.assertRaises(ValueError):
                Neighbour(address, "t" * 32)
            Neighbour(address, "t" * 32, trust)
        for token in ("", "t" * 31, "t" * 513, "t" * 32 + "\n", "\u0131" * 32):
            with self.subTest(ascii(token)[:40]), self.assertRaises(ValueError):
                Neighbour("http://127.0.0.1:1", token)


if __name__ == "__main__":
    unittest.main()
