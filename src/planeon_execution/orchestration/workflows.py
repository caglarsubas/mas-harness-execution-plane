"""The workflow's file and the installation's list of workflows. What is not exactly right is refused at the start."""

import hashlib
import json
import os
import re
from dataclasses import dataclass

_ID = re.compile(r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)+")
_NAME = re.compile(r"[a-z][a-z0-9-]{0,62}")
_MEMBERS = {"schemaVersion", "workflowId", "version", "agentId", "questions", "steps"}
_STEP = {"name", "kind", "onFailure", "from"}
_OF_KIND = {"FIXED": {"operation"}, "ANSWER": set()}  # ANSWER is provisional: search, model and last check in one step


class Refused(Exception):
    """A file that this program does not take. The text names the rule and never a value."""


@dataclass(frozen=True)
class Workflow:
    workflow_id: str
    version: str
    agent_id: str
    digest: str
    steps: list


def is_id(value):
    return isinstance(value, str) and len(value) <= 128 and _ID.fullmatch(value) is not None


def _need(right, rule):
    if not right:
        raise Refused(rule)


def _read(path):
    try:
        with open(path, "rb") as data:
            raw = data.read(262145)
        _need(len(raw) <= 262144, "FILE_TOO_LARGE")
        return raw, json.loads(raw)
    except (OSError, ValueError, RecursionError) as fault:
        raise Refused("FILE_NOT_READABLE") from fault


def _workflow(path, digest, kinds):
    raw, body = _read(path)
    _need("sha256:" + hashlib.sha256(raw).hexdigest() == digest, "DIGEST_DIFFERS")
    _need(isinstance(body, dict) and set(body) == _MEMBERS, "MEMBERS")
    _need(body["schemaVersion"] == "harness.planeon.ai/workflow/v1alpha1", "SCHEMA_VERSION")
    _need(is_id(body["workflowId"]) and is_id(body["agentId"]), "ID_FORM")
    _need(isinstance(body["version"], str) and re.fullmatch(r"\d+\.\d+\.\d+", body["version"], re.ASCII), "VERSION_FORM")
    _need(body["questions"] == [], "QUESTIONS_NOT_CARRIED")
    steps = body["steps"]
    _need(isinstance(steps, list) and 1 <= len(steps) <= 64, "NUMBER_OF_STEPS")
    earlier = {"task.text"}
    for step in steps:
        _need(isinstance(step, dict) and step.get("kind") in _OF_KIND and step["kind"] in kinds, "KIND_NOT_CARRIED")
        _need(set(step) == _STEP | _OF_KIND[step["kind"]], "STEP_MEMBERS")
        _need(isinstance(step["name"], str) and _NAME.fullmatch(step["name"]) and step["name"] not in earlier, "STEP_NAME")
        _need(step["onFailure"] == "FAIL", "ON_FAILURE_NOT_CARRIED")
        _need(step.get("operation", "PASS_ON") == "PASS_ON", "OPERATION_NOT_CARRIED")
        source = step["from"]
        _need(isinstance(source, list) and len(source) == 1 and source[0] in earlier, "FROM")
        earlier.add(step["name"])
    return Workflow(body["workflowId"], body["version"], body["agentId"], digest, steps)


def load(list_path, kinds):
    """Give back every workflow of the list, and for each route the one that a new task gets."""
    _, body = _read(list_path)
    _need(isinstance(body, dict) and set(body) == {"workflows"} and isinstance(body["workflows"], list), "LIST_MEMBERS")
    found, routes = [], {}
    for row in body["workflows"]:
        _need(isinstance(row, dict) and set(row) == {"file", "sha256", "routeIds"}, "ROW_MEMBERS")
        _need(isinstance(row["file"], str) and os.path.basename(row["file"]) == row["file"], "FILE_NAME")
        workflow = _workflow(os.path.join(os.path.dirname(list_path), row["file"]), row["sha256"], kinds)
        found.append(workflow)
        _need(isinstance(row["routeIds"], list), "ROUTES")
        for route in row["routeIds"]:
            _need(is_id(route) and route not in routes, "ROUTES")
            routes[route] = workflow
    return found, routes
