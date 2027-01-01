"""orchestration-worker: carries tasks out; it listens for health alone. Its settings: as those of orchestration-api."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src"))

from planeon_execution.orchestration import program, store
from planeon_execution.orchestration.answer import Answerer, Neighbour
from planeon_execution.orchestration.worker import KINDS, Worker


def main():
    with program.starting():
        s = program.settings({"leaseSeconds", "lossLimit", "knowledge", "model"}, {"leaseSeconds": (2, 600), "lossLimit": (2, 20)})
        work = store.WorkerStore(store.Database(s["database"]), s["organizationId"], s["digestKey"])
        trust = program.trust(s["trustedCaFile"]) if "trustedCaFile" in s else None
        knowledge, model = (Neighbour(s[name]["address"], program.read_token(s[name]["tokenFile"]), trust) for name in ("knowledge", "model"))
        kinds = {**KINDS, "ANSWER": Answerer(knowledge, model, s["model"]["name"], work.clock)}
        worker = Worker(work, s["workflows"], kinds, lease_seconds=s["leaseSeconds"], loss_limit=s["lossLimit"])
    program.serve(program.listen(s, "healthPort", program.health(
        lambda: "DATABASE_UNAVAILABLE" if not work.ready() else None if worker.alive() else "LOOP_FAULT")))
    print("STARTED orchestration-worker", file=sys.stderr, flush=True)
    worker.run_forever()


main()
