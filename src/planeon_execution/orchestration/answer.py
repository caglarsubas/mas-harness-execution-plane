"""The step that answers: search, model, last check. It asks two neighbours and stores nothing itself.

One run of the step is one operation: the search and the last check carry the same id. The knowledge service withholds an
operation for ever once it has withheld it, so a new run has a new id.
"""

import hashlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
import uuid

from . import prompt, terms
from .program import HERE, TOKEN, shut
from .worker import Ending, StepFailed, log

_RETRYABLE = {"NO_MATCH": False, "INDEX_UNAVAILABLE": True, "INDEX_STALE": True, "PERMISSION_UNAVAILABLE": True,
              "SEARCH_NOT_PERMITTED": False, "MODEL_UNAVAILABLE": True, "BUDGET_EXHAUSTED": False, "LAST_CHECK_UNAVAILABLE": True,
              "PASSAGE_SUPERSEDED": True, "ANSWER_SOURCES_UNREADABLE": False}
_REFUSALS = {403: {"SEARCH_NOT_PERMITTED"}, 503: {"PERMISSION_UNAVAILABLE", "INDEX_UNAVAILABLE", "INDEX_STALE"}}
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_ADDRESS = re.compile(r"(?:http://(127\.0\.0\.1)|https://(%s(?:\.%s){0,8})):([1-9][0-9]{0,4})" % (_LABEL, _LABEL))
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_MOST_BYTES = 4 * 1024 * 1024
_LEAST_MODEL_SECONDS = 10  # an ordinary answer takes 6 to 10; with less the model is not asked at all
_WITHHELD = {"ending": "WITHHELD_AT_LAST_CHECK", "retryable": True}
_SUPERSEDED = {"ending": "NOT_ANSWERED", "reason": "PASSAGE_SUPERSEDED", "retryable": True}


class NotKnown(StepFailed):
    """The neighbour answers and refuses the call itself: a wrong token, form or name. That is our fault, not its absence."""


class NoReply(Exception):
    """The neighbour is away, too slow, or said something that is no reply."""


class _No(Exception):
    """The search's own closed word for a no."""


def _cut(sock, over):
    over.set()
    shut(sock)


def _look_up(name, port, end):
    """The name's addresses. The system's question to its name service cannot be cut off, so it runs beside and is left there."""
    found = []

    def look():
        try:
            found.extend([row[4][:2] for row in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)])
        except (OSError, UnicodeError):
            pass
    beside = threading.Thread(target=look, daemon=True)
    beside.start()
    beside.join(max(end - time.monotonic(), 0))
    return list(found)


def _storable(text):
    """PostgreSQL takes neither a NUL nor half of a surrogate pair."""
    return isinstance(text, str) and "\0" not in text and not any("\ud800" <= sign <= "\udfff" for sign in text)


class Neighbour:
    """One service of ours, asked with a token that belongs to it alone. Without TLS on this machine alone; with it, the service
    shows a certificate for the name in its address, from the CA that `trust` holds."""

    def __init__(self, address, token, trust=None):
        found = _ADDRESS.fullmatch(address)
        if found is None or int(found.group(3)) > 65535 or not TOKEN.fullmatch(token) or found.group(2) and trust is None:
            raise ValueError("NEIGHBOUR_REFUSED")
        self.host, self.port, self.token = found.group(1) or found.group(2), int(found.group(3)), token
        self.trust = trust if found.group(2) else None

    def _reach(self, end):
        """A socket to the first of the name's addresses that takes it."""
        for place in [(self.host, self.port)] if self.host == HERE else _look_up(self.host, self.port, end):
            try:
                sock = socket.create_connection(place, max(end - time.monotonic(), 0.001))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return sock
            except OSError:
                pass
        raise NoReply()

    def ask(self, path, headers, body, seconds):
        """Status and JSON body. The whole call has one time limit: at its end a timer shuts the socket, whatever is being read."""
        end = time.monotonic() + seconds
        connection = http.client.HTTPConnection(self.host, self.port)
        connection.auto_open = 0  # it gets its socket from here; one that the library opened would be without TLS
        cut, over = None, threading.Event()
        try:
            sock = connection.sock = self._reach(end)
            if self.trust:
                sock = connection.sock = self.trust.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False,
                                                                suppress_ragged_eofs=False)
            cut = threading.Timer(max(end - time.monotonic(), 0), _cut, (sock, over))
            cut.daemon = True
            cut.start()
            if self.trust:
                sock.do_handshake()
            connection.request("POST", path, json.dumps(body).encode("utf-8"), {"Content-Type": "application/json", **headers})
            reply = connection.getresponse()
            raw = b""
            while part := reply.read1(65536):
                raw += part
                if len(raw) > _MOST_BYTES:
                    raise NoReply()
            if over.is_set():  # a socket that was shut reads like the end of a reply
                raise NoReply()
            return reply.status, json.loads(raw) if raw else None
        except (OSError, http.client.HTTPException, ValueError, RecursionError) as fault:
            if isinstance(fault, ssl.SSLCertVerificationError):
                log("NEIGHBOUR_NOT_TRUSTED")
            raise NoReply() from fault
        finally:
            if cut is not None:
                cut.cancel()
            connection.close()


def _passage(row):
    """A passage as it came, if its text is the one that its reference names."""
    reference, text = row["reference"], row["text"]
    place, source = reference["passage"], reference["sourceId"]
    if not text or not _storable(text) or not source or not _storable(source) or len(source) > 200:
        raise NoReply()
    raw = text.encode("utf-8")
    if set(reference) != {"sourceId", "documentVersion", "passage", "passageDigest"} or set(place) != {"start", "end"} \
            or not _DIGEST.fullmatch(reference["documentVersion"]) \
            or type(place["start"]) is not int or type(place["end"]) is not int or place["start"] < 0 \
            or place["end"] - place["start"] != len(raw) \
            or reference["passageDigest"] != "sha256:" + hashlib.sha256(raw).hexdigest():
        raise NoReply()
    return {"reference": reference, "text": text}


class Answerer:
    def __init__(self, knowledge, model, model_name, clock, knowledge_seconds=9, model_seconds=180, check_seconds=6,
                 most_tokens=512):
        self.knowledge, self.model, self.model_name, self.clock = knowledge, model, model_name, clock
        self.knowledge_seconds, self.model_seconds, self.check_seconds = knowledge_seconds, model_seconds, check_seconds
        self.most_tokens = most_tokens

    def _ask_knowledge(self, route, body, context, operation_id, seconds):
        if context.lost.is_set():
            raise terms.Lost()
        return self.knowledge.ask("/knowledge/v1/" + route, {
            "Planeon-Workload-Token": self.knowledge.token, "Planeon-Asked-By": context.asked_by,
            "Planeon-Operation-Id": operation_id, "x-correlation-id": context.correlation_id}, body, seconds)

    def _search(self, question, context, operation_id):
        status, body = self._ask_knowledge("retrieve", {
            "schemaVersion": "harness.planeon.ai/retrieve-request/v1alpha1", "question": question,
            "topK": prompt.MOST_PASSAGES}, context, operation_id, self.knowledge_seconds)
        if status in (400, 401, 404):
            raise NotKnown()
        try:
            if status in _REFUSALS and body["reasonCode"] in _REFUSALS[status]:
                raise _No(body["reasonCode"])
            if status != 200 or (body["outcome"], bool(body["passages"])) not in (("MATCHES", True), ("NO_MATCH", False)) \
                    or len(body["passages"]) > prompt.MOST_PASSAGES:
                raise NoReply()
            return [_passage(row) for row in body["passages"]]
        except (KeyError, TypeError, AttributeError, UnicodeEncodeError) as fault:
            raise NoReply() from fault

    def _last_check(self, references, context, operation_id):
        """The seconds that the answer may be shown, counted from before this call; or the ending that takes its place."""
        status, body = self._ask_knowledge("answers:check", {
            "schemaVersion": "harness.planeon.ai/resolve-request/v1alpha1", "references": references},
            context, operation_id, self.check_seconds)
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("retryable"), bool):
            raise NoReply()
        if body in (_WITHHELD, _SUPERSEDED):
            return body
        seconds = body.get("showForSeconds")
        if type(seconds) is not int or not 1 <= seconds <= 30 \
                or body != {"ending": "ANSWERED", "references": references, "retryable": False, "showForSeconds": seconds}:
            raise NoReply()
        return seconds

    def _model_time(self, context):
        """The seconds that the model may take, so that the last check still fits before the task's deadline. None if they are too few."""
        left = context.ends - time.monotonic() - self.check_seconds
        return min(self.model_seconds, left) if left >= _LEAST_MODEL_SECONDS else None

    def _ask_model(self, messages, context, operation_id, seconds):
        if context.lost.is_set():
            raise terms.Lost()
        status, body = self.model.ask("/v1/chat/completions", {
            "Planeon-Workload-Token": self.model.token, "Planeon-Request-Id": "call." + operation_id,
            "Planeon-Time-Left-Ms": str(int(seconds * 1000)),
        }, {
            "model": self.model_name, "messages": messages, "max_completion_tokens": self.most_tokens,
            "temperature": 0}, seconds)
        if status in (400, 401, 404, 422):
            raise NotKnown()
        try:
            choice = body["choices"][0]
            text = choice["message"]["content"]
            if status != 200 or choice["finish_reason"] != "stop" or not _storable(text):
                raise NoReply()
            return text
        except (KeyError, TypeError, IndexError) as fault:
            raise NoReply() from fault

    @staticmethod
    def _messages(question, passages):
        """As many of the passages, from the first on, as fit whole; none is ever cut."""
        for count in range(len(passages), 0, -1):
            try:
                return passages[:count], prompt.messages(question, [(str(n), p["text"]) for n, p in enumerate(passages[:count])])
            except prompt.Refused as no:
                if str(no) != "TOO_LONG":
                    raise
        return [], None

    def __call__(self, step, inputs, context):
        question, operation_id = inputs[0], str(uuid.uuid4())

        def no_answer(reason):
            return Ending("NOT_ANSWERED", reason=reason, retryable=_RETRYABLE[reason], operation_id=operation_id)

        if self._model_time(context) is None:
            return no_answer("MODEL_UNAVAILABLE")
        try:
            found = self._search(question, context, operation_id)
        except _No as no:
            return no_answer(str(no))
        except NoReply:
            return no_answer("INDEX_UNAVAILABLE")
        if not found:
            return no_answer("NO_MATCH")
        used, messages = self._messages(question, found)
        if not used:
            return no_answer("BUDGET_EXHAUSTED")
        seconds = self._model_time(context)
        if seconds is None:
            return no_answer("MODEL_UNAVAILABLE")
        try:
            text = self._ask_model(messages, context, operation_id, seconds)
            if prompt.unreadable(text):
                return no_answer("ANSWER_SOURCES_UNREADABLE")
            named = [used[int(n)] for n in prompt.cited(text, [str(n) for n in range(len(used))])]
        except NoReply:
            return no_answer("MODEL_UNAVAILABLE")
        except prompt.Refused as no:
            return no_answer("NO_MATCH" if str(no) == "NO_SOURCE" else "ANSWER_SOURCES_UNREADABLE")
        checked_at = self.clock()
        try:
            # All that the model was given, not only what it names: the answer can hold a passage that it leaves out.
            said = self._last_check([passage["reference"] for passage in used], context, operation_id)
        except NoReply:
            return no_answer("LAST_CHECK_UNAVAILABLE")
        if said == _WITHHELD:
            return Ending("WITHHELD_AT_LAST_CHECK", retryable=True, operation_id=operation_id)
        if said == _SUPERSEDED:
            return no_answer("PASSAGE_SUPERSEDED")
        return Ending("ANSWERED", text=text, references=named, show_for_seconds=said, checked_at=checked_at,
                      operation_id=operation_id)
