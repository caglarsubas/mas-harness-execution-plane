"""orchestration-api: takes tasks in and shows them. Its settings: settings.json in the folder that PLANEON_SETTINGS_DIR names."""

import os
import signal
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src"))

from planeon_execution.orchestration import program, store
from planeon_execution.orchestration.api import LocalIdentity, make_application


def main():
    with program.starting():
        s = program.settings({"callers", "maxTaskSeconds"}, {"maxTaskSeconds": (1, 86400)}, calls=True)
        identity = LocalIdentity({caller: program.read_token(path) for caller, path in s["callers"].items()})
        api = store.ApiStore(store.Database(s["database"]), s["organizationId"], s["digestKey"])
    program.serve(program.listen(s, "healthPort", program.health(lambda: None if api.ready() else "DATABASE_UNAVAILABLE")))
    calls = program.listen(s, "callPort", make_application(api, s["routes"], identity, s["maxTaskSeconds"]), s["tls"])
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: threading.Thread(target=calls.shutdown).start())
    print("STARTED orchestration-api, calls %s, identity provisional" % ("with TLS" if s["tls"] else "without TLS on this machine alone"),
          file=sys.stderr, flush=True)
    calls.serve_forever()


main()
