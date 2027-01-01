"""Certificates for one test run, made with the machine's own openssl (3.0 or newer) and removed with their folder."""

import os
import shutil
import subprocess
import tempfile
import unittest


class Certificates:
    """A CA, and certificates from it: for this machine and one name, or for another name alone. And a CA that nobody trusts."""

    def __init__(self, case):
        self.openssl = shutil.which("openssl")
        if self.openssl is None:
            raise unittest.SkipTest("NOT RUN: no openssl here")
        self.folder = tempfile.mkdtemp()
        case.addClassCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        with open(self.path("cnf"), "w") as out:
            out.write("[req]\ndistinguished_name = dn\n[dn]\n")
        for name in ("ca", "foreign"):
            self._make(name, "basicConstraints=critical,CA:TRUE", "keyUsage=critical,keyCertSign")
        self._make("own", "subjectAltName=DNS:planeon-program,IP:127.0.0.1", issuer="ca")
        self._make("other", "subjectAltName=DNS:planeon-other", issuer="ca")
        self._make("bare", issuer="ca", common="planeon-program")  # the name in the old place alone, where nobody looks any more

    def path(self, name):
        return os.path.join(self.folder, name)

    def pair(self, name):
        return self.path(name + ".crt"), self.path(name + ".key")

    def _make(self, name, *extensions, issuer=None, common="test"):
        certificate, key = self.pair(name)
        command = [self.openssl, "req", "-x509", "-config", self.path("cnf"), "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                   "-nodes", "-days", "1", "-subj", "/CN=" + common, "-keyout", key, "-out", certificate]
        for extension in extensions:
            command += ["-addext", extension]
        if issuer:
            command += ["-CA", self.path(issuer + ".crt"), "-CAkey", self.path(issuer + ".key")]
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
        if done.returncode:
            raise RuntimeError("openssl: " + done.stdout[-600:])
        os.chmod(key, 0o600)
