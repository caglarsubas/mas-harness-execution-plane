"""Stand-ins for the knowledge service and the model: prepared replies, and what they were asked."""

import hashlib
import json

import place  # noqa: F401
from planeon_execution.orchestration.answer import NoReply

QUESTION = "What is the fee for early repayment of a loan?"


def passage(text, start=0):
    raw = text.encode()
    return {"reference": {"sourceId": "5f0c2a7e-6d1b-4c3a-9e48-0b7d52c1a901", "documentVersion": "sha256:" + "d" * 64,
                          "passage": {"start": start, "end": start + len(raw)},
                          "passageDigest": "sha256:" + hashlib.sha256(raw).hexdigest()},
            "text": text, "newerVersionAccepted": False}


ONE, TWO = passage("The fee is 1 percent."), passage("There is no fee in the last six months.", 100)


def matches(*passages):
    return 200, {"outcome": "MATCHES" if passages else "NO_MATCH", "generationId": "g", "indexedThrough": "x",
                 "requestDigest": "r", "outputDigest": "o", "passages": list(passages)}


def confirms(*passages, seconds=30):
    return 200, {"ending": "ANSWERED", "references": [p["reference"] for p in passages], "retryable": False, "showForSeconds": seconds}


def says(text, finish="stop"):
    return 200, {"choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": text}}]}


class StandIn:
    """Gives the prepared replies one after the other, the last one again, and keeps what it was asked. The last check has its own.
    It takes the place of a Neighbour, without a port."""

    token = None

    def __init__(self, *replies, check=(500, b"")):
        self.replies, self.check, self.asked = list(replies), check, []

    def reply(self, path, headers, body):
        """Status and raw bytes."""
        self.asked.append((path, headers, body))
        if path == "/knowledge/v1/answers:check":
            reply = self.check
        else:
            reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        reply = reply() if callable(reply) else reply
        return reply[0], reply[1] if isinstance(reply[1], bytes) else json.dumps(reply[1]).encode()

    def ask(self, path, headers, body, seconds):
        status, raw = self.reply(path, dict(headers), json.loads(json.dumps(body)))
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            raise NoReply() from None
