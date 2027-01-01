"""The two routes of the first build: put a task in, read its snapshot. Their forms follow a draft of the task contract."""

import hashlib
import hmac
import json
import re

from . import terms
from .program import BODY_MOST, TOKEN
from .workflows import is_id

_TASKS = "/runtime/v1/tasks"
_TASK = re.compile(r"/runtime/v1/tasks/(task\.[0-9a-f]{32})")
_KEY = re.compile(r"[\x21-\x7e]{16,128}")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_PERSON = re.compile(r"person\.[0-9a-f]{64}")
_STATUS = {200: "200 OK", 202: "202 Accepted", 304: "304 Not Modified", 400: "400 Bad Request", 401: "401 Unauthorized",
           403: "403 Forbidden", 404: "404 Not Found", 409: "409 Conflict", 500: "500 Internal Server Error",
           503: "503 Service Unavailable"}
_TEXT_MOST = 2000  # Unicode code points as sent, and so 8,000 bytes of UTF-8 at the most


class Refusal(Exception):
    def __init__(self, status, code, retryable=False):
        self.status, self.code, self.retryable = status, code, retryable


class LocalIdentity:
    """PROVISIONAL: a compared caller token, and the person as that caller states them. No proof of either by a certificate."""

    def __init__(self, callers):
        """callers: for each caller its id and its token. No caller, no start."""
        if not callers or not all(TOKEN.fullmatch(token) for token in callers.values()):
            raise ValueError("CALLERS_REFUSED")
        self._callers = {caller: self._digest(token) for caller, token in callers.items()}

    @staticmethod
    def _digest(token):
        return hashlib.sha256(token.encode("utf-8", "surrogateescape")).digest()

    def __call__(self, environ):
        token = environ.get("HTTP_PLANEON_WORKLOAD_TOKEN", "")
        digest = self._digest(token)
        found = [caller for caller, expected in self._callers.items() if hmac.compare_digest(digest, expected)]
        person = environ.get("HTTP_PLANEON_ASKED_BY", "")
        if not token or not found or not _PERSON.fullmatch(person):
            raise Refusal(401, "UNAUTHENTICATED")
        return found[0], person


def _once(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a member twice")
    return found


def _new_task(environ):
    """The body of a new task: routeId and text, closed."""
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
        if not 0 < length <= BODY_MOST:
            raise ValueError("size")
        raw = environ["wsgi.input"].read(length)
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_once)
        if not isinstance(body, dict) or set(body) != {"routeId", "text"} or not is_id(body["routeId"]):
            raise ValueError("members")
        text = body["text"]
        if not isinstance(text, str) or not 1 <= len(text) <= _TEXT_MOST or "\0" in text:
            raise ValueError("text")
        text.encode("utf-8")  # half of a surrogate pair is no text
        return body["routeId"], text
    except (ValueError, RecursionError) as fault:
        raise Refusal(400, "INVALID_REQUEST") from fault


def make_application(api, routes, identify, max_task_seconds):
    def answer(environ, correlation):
        path, method = environ.get("PATH_INFO", ""), environ.get("REQUEST_METHOD", "")
        one = _TASK.fullmatch(path)
        if not (path == _TASKS and method == "POST" or one and method == "GET"):
            raise Refusal(404, "NOT_FOUND")
        caller, person = identify(environ)
        if correlation is None:
            raise Refusal(400, "INVALID_REQUEST")
        if one:
            seen = api.snapshot(one.group(1), person, caller)
            if seen is None:
                raise Refusal(404, "NOT_FOUND")
            tag = '"%d"' % seen["version"]
            # An answer loses its text without a new version, so "not modified" would not be true of it.
            if environ.get("HTTP_IF_NONE_MATCH") == tag and seen.get("ending", {}).get("word") != "ANSWERED":
                return 304, None, [("ETag", tag)]
            return 200, seen, [("ETag", tag)]
        key = environ.get("HTTP_IDEMPOTENCY_KEY", "")
        if not _KEY.fullmatch(key):
            raise Refusal(400, "INVALID_REQUEST")
        route, text = _new_task(environ)
        if route not in routes:
            raise Refusal(403, "FORBIDDEN")
        try:
            made = api.submit(terms.NewTask(route, routes[route], person, caller, correlation, text, key, max_task_seconds))
        except terms.KeyConflict:
            raise Refusal(409, "IDEMPOTENCY_CONFLICT") from None
        return 202, {"taskId": made.task_id, "state": made.state}, []

    def application(environ, start_response):
        given = environ.get("HTTP_X_CORRELATION_ID", "")
        correlation = given if _UUID.fullmatch(given) else None
        try:
            status, body, headers = answer(environ, correlation)
        except Refusal as no:
            status, headers = no.status, []
            body = {"code": no.code, "retryable": no.retryable, "correlationId": correlation}
        except Exception as fault:  # never the fault's own text
            status, code = (503, "BACKEND_UNAVAILABLE") if api.away(fault) else (500, "INTERNAL_ERROR")
            headers, body = [], {"code": code, "retryable": True, "correlationId": correlation}
        raw = b"" if body is None else json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        headers.append(("Cache-Control", "no-store"))
        if body is not None:
            headers += [("Content-Type", "application/json"), ("Content-Length", str(len(raw)))]
        start_response(_STATUS[status], headers)
        return [raw]

    return application
