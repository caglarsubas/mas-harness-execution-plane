"""A throw-away PostgreSQL for the tests: made, used and removed by the test run. It listens on a Unix socket, and on 127.0.0.1
with TLS if a test asks for that."""

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "orchestration"))
from place import FIXTURES, ROOT  # noqa: E402,F401

MIGRATION = os.path.join(ROOT, "migrations", "orchestration", "001_tasks.sql")
_PLACES = ("/opt/homebrew/opt/postgresql@16/bin", "/usr/lib/postgresql/16/bin", "/usr/lib/postgresql/18/bin")
_shared = None


def _bin():
    """The folder of the server's programs. A folder that was named and is wrong is a failure, never a skip or another place."""
    named = os.environ.get("PLANEON_TEST_PG_BIN")
    for place in _PLACES if named is None else (named,):
        if os.path.exists(os.path.join(place, "initdb")):
            return place
    if named is not None:
        raise RuntimeError("PLANEON_TEST_PG_BIN names a folder without PostgreSQL")
    raise unittest.SkipTest("NOT RUN: no PostgreSQL 16 or newer here (PLANEON_TEST_PG_BIN)")


class Server:
    def __init__(self, port=5432, tls=None):
        self.bin, self.port = _bin(), port
        self.folder = tempfile.mkdtemp(prefix="pg")
        self.data = os.path.join(self.folder, "d")
        atexit.register(self.remove)
        self._run("initdb", "-D", self.data, "-U", "admin", "-A", "trust", "-E", "UTF8", "--locale=C", "--no-sync")
        with open(os.path.join(self.data, "postgresql.conf"), "a") as conf:
            conf.write("listen_addresses = '%s'\nport = %d\nunix_socket_directories = '%s'\nfsync = off\n"
                       % ("127.0.0.1" if tls else "", port, self.folder))
            if tls:
                conf.write("ssl = on\nssl_cert_file = '%s'\nssl_key_file = '%s'\n" % tls)
        if tls:
            with open(os.path.join(self.data, "pg_hba.conf"), "w") as rules:
                rules.write("local all all trust\nhostssl all all 127.0.0.1/32 trust\n")
        self.start()
        self.sql("postgres", "CREATE ROLE setup_login LOGIN CREATEROLE")
        self.sql("postgres", "CREATE DATABASE planeon OWNER setup_login")
        self.sql("planeon", "REVOKE CONNECT ON DATABASE planeon FROM PUBLIC;")
        self.set_up("planeon")
        for name in ("api", "worker"):
            self.sql("planeon", "CREATE ROLE %s_login LOGIN; GRANT CONNECT ON DATABASE planeon TO %s_login; "
                     "GRANT planeon_ex_orchestration_%s TO %s_login WITH INHERIT FALSE, SET TRUE;" % ((name,) * 4))

    def set_up(self, database):
        self._run("psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-h", self.folder, "-p", str(self.port), "-U",
                  "setup_login", "-d", database, "-f", MIGRATION)

    def _run(self, name, *arguments):
        done = subprocess.run([os.path.join(self.bin, name), *arguments], stdin=subprocess.DEVNULL, env={"LC_ALL": "C"},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        if done.returncode:
            raise RuntimeError("%s: %s" % (name, done.stdout[-1500:]))
        return done.stdout

    def start(self):
        self._run("pg_ctl", "-D", self.data, "-w", "-l", os.path.join(self.folder, "log"), "start")

    def stop(self):
        self._run("pg_ctl", "-D", self.data, "-w", "-m", "immediate", "stop")

    def remove(self):
        try:
            self.stop()
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(self.folder, ignore_errors=True)

    def sql(self, database, text):
        """As the server's administrator, who goes round the row rule."""
        return self._run("psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-h", self.folder,
                         "-p", str(self.port), "-U", "admin", "-d", database, "-c", text).strip()

    def settings(self, user):
        return {"host": self.folder, "port": self.port, "name": "planeon", "user": user}


def server():
    global _shared
    if _shared is None:
        try:
            _shared = Server()
        except RuntimeError as fault:
            _shared = fault
    if isinstance(_shared, RuntimeError):
        raise _shared
    return _shared


def new_organization():
    return "tenant." + uuid.uuid4().hex


def stores(organization):
    """The two stores of one organization, each with its own login."""
    from helpers import KEY
    from planeon_execution.orchestration import store
    return (store.ApiStore(store.Database(server().settings("api_login")), organization, KEY),
            store.WorkerStore(store.Database(server().settings("worker_login")), organization, KEY))
