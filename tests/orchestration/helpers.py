"""What several sets need: made orders, made steps."""

import uuid

import place  # noqa: F401
from planeon_execution.orchestration import terms, workflows

PERSON = "person." + "a" * 64
OTHER = "person." + "b" * 64
CALLER = "gateway.runtime"
KEY = b"k" * 32


def three_steps():
    names = ("one", "two", "three")
    steps = [{"name": n, "kind": "FIXED", "operation": "PASS_ON", "onFailure": "FAIL",
              "from": ["task.text"] if i == 0 else [names[i - 1]]} for i, n in enumerate(names)]
    return workflows.Workflow("workflow.three", "1.0.0", "agent.path", "sha256:" + "3" * 64, steps)


def order(workflow, person=PERSON, text="What is the notice period?", key=None, seconds=300, caller=CALLER):
    return terms.NewTask(route_id="route.three", workflow=workflow, asked_by=person, caller=caller,
                         correlation_id=str(uuid.uuid4()), text=text, key=key or uuid.uuid4().hex, seconds=seconds)
