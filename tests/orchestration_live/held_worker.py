"""The real worker with a step that stops in the middle, so that the test can kill the process there.

usage: held_worker.py SETTINGS JOURNAL HOLD_AT
Each start of a step adds a line to JOURNAL. The step named HOLD_AT then never returns.
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pg  # noqa: F401  (puts the other folders on the path)
from helpers import KEY, three_steps
from planeon_execution.orchestration import store
from planeon_execution.orchestration.worker import Output, Worker

settings, journal, hold_at = json.loads(sys.argv[1]), sys.argv[2], sys.argv[3]


def execute(step, inputs, context):
    with open(journal, "a") as out:
        out.write("%s %s\n" % (step["name"], inputs[0]))
    while step["name"] == hold_at:
        time.sleep(0.05)
    return Output(inputs[0] + "+" + step["name"])


work = store.WorkerStore(store.Database(settings["database"]), settings["organization"], KEY)
Worker(work, [three_steps()], {"FIXED": execute}, lease_seconds=2).run_forever()
