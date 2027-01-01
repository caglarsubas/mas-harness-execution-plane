"""The workflow's file: what is not exactly right is refused at the start."""

import hashlib
import json
import os
import tempfile
import unittest

import place
from planeon_execution.orchestration import workflows


class WorkflowTest(unittest.TestCase):
    def load(self, change=lambda w: None, digest=None, rows=1):
        with open(os.path.join(place.FIXTURES, "pass-on.json")) as text:
            workflow = json.load(text)
        change(workflow)
        with tempfile.TemporaryDirectory() as folder:
            raw = json.dumps(workflow).encode()
            with open(os.path.join(folder, "w.json"), "wb") as out:
                out.write(raw)
            row = {"file": "w.json", "routeIds": ["route.pass-on"], "sha256": digest or "sha256:" + hashlib.sha256(raw).hexdigest()}
            with open(os.path.join(folder, "list.json"), "w") as out:
                json.dump({"workflows": [row] * rows}, out)
            return workflows.load(os.path.join(folder, "list.json"), {"FIXED"})

    def test_the_shipped_list(self):
        loaded, routes = workflows.load(os.path.join(place.FIXTURES, "workflows.json"), {"FIXED", "ANSWER"})
        self.assertEqual({route: w.workflow_id for route, w in routes.items()},
                         {"answer.general": "workflow.answer", "route.pass-on": "workflow.pass-on"})
        self.assertEqual(len(loaded), 2)

    def test_refusals(self):
        def step(**more):
            return lambda w: w["steps"][0].update(more)
        cases = {
            "unknown kind": step(kind="SEARCH"), "a kind not carried here": lambda w: w["steps"].__setitem__(0, {
                "name": "a", "kind": "ANSWER", "from": ["task.text"], "onFailure": "FAIL"}),
            "unknown operation": step(operation="MAKE_ENDING"),
            "a later step": step(**{"from": ["later"]}), "itself": step(**{"from": ["pass-on"]}),
            "a name twice": lambda w: w["steps"].append(dict(w["steps"][0])),
            "no step": lambda w: w.update(steps=[]), "65 steps": lambda w: w.update(steps=[
                dict(w["steps"][0], name="s%d" % i) for i in range(65)]),
            "one member more": lambda w: w.update(more=1), "one member less": lambda w: w.pop("agentId"),
            "an id of a wrong form": lambda w: w.update(agentId="Agent"), "a step's member more": step(more=1),
        }
        for name, change in cases.items():
            with self.subTest(name), self.assertRaises(workflows.Refused):
                self.load(change)
        with self.assertRaises(workflows.Refused):
            self.load(digest="sha256:" + "0" * 64)
        with self.assertRaises(workflows.Refused):
            self.load(rows=2)
        self.load()


if __name__ == "__main__":
    unittest.main()
