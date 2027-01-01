"""What both programs do at their start: read the settings, refuse what does not fit, listen. No value is ever printed."""

import http.client
import io
import ipaddress
import json
import os
import re
import socket
import socketserver
import ssl
import sys
import threading
import time
import wsgiref.simple_server
from contextlib import contextmanager

from .workflows import Refused, is_id, load

VARIABLE, HERE = "PLANEON_SETTINGS_DIR", "127.0.0.1"
SETTING_REFUSED, LISTENER_REFUSED = 64, 65
_COMMON = {"organizationId", "database", "workflowsFile", "digestKeyFile", "healthPort"}
_DATABASE = {"host", "port", "name", "user"}
_TLS = {"tlsCertificateFile", "tlsKeyFile"}
_PORT = (1024, 65535)
_CONNECTIONS = 64  # for each port
TOKEN = re.compile(r"[\x21-\x7e]{32,512}")
HEAD_MOST = 65536  # the first line and all others together; the library limits only each line and their number
_HEALTH_PAUSE = 1  # seconds in which the health port repeats its last word
_HEALTH_LATE = 10  # seconds after which a question without an answer is a no
BODY_MOST = 32768  # 2,000 code points can take twelve bytes each in JSON


@contextmanager
def starting():
    """Whatever is wrong at the start ends the program with 64 and the name of the rule or the kind of the fault."""
    try:
        yield
        return
    except Refused as no:
        said = str(no)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as fault:
        said = type(fault).__name__
    print("SETTING_REFUSED %s" % said, file=sys.stderr, flush=True)
    raise SystemExit(SETTING_REFUSED)


def read_secret(path):
    """The bytes of a file with a secret; every such file is read here. Its owner and its group may read it, the group may not write
    it, and others may do nothing."""
    with open(path, "rb") as raw:
        _need(not os.fstat(raw.fileno()).st_mode & 0o037, "SECRET_OPEN_TO_OTHERS")
        return raw.read()


def read_password(path):
    return read_secret(path).decode("utf-8").rstrip("\n")


def read_token(path):
    token = read_password(path)
    _need(TOKEN.fullmatch(token), "TOKEN_FORM")
    return token


def _once(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise Refused("SETTING_TWICE")
    return found


def _need(good, rule):
    if not good:
        raise Refused(rule)


def _file(folder, value):
    _need(isinstance(value, str) and value and "\0" not in value, "FILE_NAME")
    return os.path.join(folder, value)


def _address(value):
    """An address in numbers. A name would first have to be looked up, and could lead elsewhere."""
    try:
        return isinstance(value, str) and "%" not in value and str(ipaddress.ip_address(value)) == value
    except ValueError:
        return False


def _database(folder, found):
    may = {"passwordFile", "authorityFile"}
    _need(isinstance(found, dict) and _DATABASE <= set(found) <= _DATABASE | may, "DATABASE_MEMBERS")
    _need(all(isinstance(found[name], str) and found[name] for name in ("host", "name", "user")), "DATABASE_FORM")
    # One host alone: libpq takes a list, and the rule for this machine would then speak of the first one only.
    _need(type(found["port"]) is int and 1 <= found["port"] <= 65535 and "," not in found["host"], "DATABASE_FORM")
    _need(found["host"] == HERE or found["host"].startswith("/") or "authorityFile" in found, "DATABASE_NEEDS_TLS")
    found = {**found, **{name: _file(folder, found[name]) for name in may & set(found)}}
    if "passwordFile" in found:
        read_password(found["passwordFile"])
    if "authorityFile" in found:
        trust(found["authorityFile"])
    return found


def settings(more, bounds, calls=False):
    """The one object in settings.json, in the folder that PLANEON_SETTINGS_DIR names. Its files are looked for from there."""
    _need(len(sys.argv) == 1, "NO_ARGUMENTS")
    _need(not any(name.startswith("PG") for name in os.environ), "ENVIRONMENT_REFUSED")
    folder = os.environ.get(VARIABLE)
    _need(folder, "SETTINGS_FOLDER")
    with open(os.path.join(folder, "settings.json"), encoding="utf-8") as text:
        found = json.load(text, object_pairs_hook=_once)
    must = _COMMON | more | ({"callPort"} if calls else set())
    may = {"listenAddress"} | (_TLS if calls else {"trustedCaFile"})
    _need(isinstance(found, dict) and must <= set(found) <= must | may, "SETTINGS_MEMBERS")
    _need(is_id(found["organizationId"]), "ORGANIZATION_FORM")
    for name, (least, most) in {"healthPort": _PORT, **({"callPort": _PORT} if calls else {}), **bounds}.items():
        _need(type(found[name]) is int and least <= found[name] <= most, "SETTING_OUT_OF_RANGE " + name)
    found.setdefault("listenAddress", HERE)
    _need(_address(found["listenAddress"]), "ADDRESS_FORM")
    for name in {"workflowsFile", "digestKeyFile", "trustedCaFile", *_TLS} & set(found):
        found[name] = _file(folder, found[name])
    for name, members in {"knowledge": {"address", "tokenFile"}, "model": {"address", "tokenFile", "name"}}.items():
        if name not in found:
            continue
        _need(isinstance(found[name], dict) and set(found[name]) == members, "SERVICE_MEMBERS")
        found[name] = {**found[name], "tokenFile": _file(folder, found[name]["tokenFile"])}
    if "callers" in found:
        _need(isinstance(found["callers"], dict) and all(is_id(caller) for caller in found["callers"]), "CALLER_FORM")
        found["callers"] = {caller: _file(folder, path) for caller, path in found["callers"].items()}
    found["database"] = _database(folder, found["database"])
    found["digestKey"] = read_secret(found["digestKeyFile"])
    _need(len(found["digestKey"]) >= 32, "DIGEST_KEY_TOO_SHORT")
    found["workflows"], found["routes"] = load(found["workflowsFile"], {"FIXED", "ANSWER"})
    if calls:
        there = _TLS & set(found)
        _need(len(there) != 1, "TLS_NEEDS_BOTH_FILES")
        _need(there or found["listenAddress"] == HERE, "ADDRESS_NEEDS_TLS")
        found["tls"] = _own(found["tlsCertificateFile"], found["tlsKeyFile"]) if there else None
    return found


def _own(certificate, key):
    """TLS 1.3 and nothing older for calls that come in. The files are read once, now."""
    read_secret(key)  # for its mode; the library opens the file by itself
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.num_tickets = 0  # each call has a connection of its own, and none takes up an earlier one
    context.set_alpn_protocols(["http/1.1"])
    context.load_cert_chain(certificate, key, password=lambda: "")  # a key with a password is refused, not asked for
    return context


def trust(file):
    """TLS 1.3 for calls that go out: the other side's certificate comes from this CA and carries the name that was asked for."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.hostname_checks_common_name = False
    context.set_alpn_protocols(["http/1.1"])
    context.load_verify_locations(cafile=file)
    _need(context.get_ca_certs(), "NO_CA_IN_FILE")
    return context


def _seldom(ask):
    """`ask`, once a second at most and by one caller at a time; all others get its last word, or a no if the question hangs. The
    health port asks for no token, and each question takes a connection to the database."""
    lock, begun, last = threading.Lock(), None, None

    def answer():
        nonlocal begun, last
        if lock.acquire(timeout=_HEALTH_LATE if last is None else 0):
            try:
                if last is None or time.monotonic() - last[0] >= _HEALTH_PAUSE:
                    begun = time.monotonic()
                    word = ask()
                    last = time.monotonic(), word
            finally:
                begun = None
                lock.release()
        else:
            since = begun
            if last is None or since is not None and time.monotonic() - since > _HEALTH_LATE:
                return "DATABASE_UNAVAILABLE"
        return last[1]
    return answer


def health(why_not):
    """The health port's two paths, GET alone. `why_not` gives None, or the one closed word for what is missing."""
    why_not = _seldom(why_not)

    def application(environ, start_response):
        path, status, raw = environ.get("PATH_INFO", ""), "200 OK", b""
        if path not in ("/health/live", "/health/ready"):
            status = "404 Not Found"
        elif environ.get("REQUEST_METHOD") != "GET":
            status = "405 Method Not Allowed"
        elif path == "/health/live":
            raw = b'{"status":"alive"}'
        else:
            word = why_not()
            status = "503 Service Unavailable" if word else status
            raw = json.dumps({"status": "not_ready", "reasonCode": word} if word else {"status": "ready"}).encode("ascii")
        start_response(status, [("Content-Type", "application/json"), ("Cache-Control", "no-store"), ("Content-Length", str(len(raw)))])
        return [raw]
    return application


class _Server(socketserver.ThreadingMixIn, wsgiref.simple_server.WSGIServer):
    daemon_threads, request_queue_size = True, 64

    def __init__(self, address, port, application, tls):
        self.tls, self.places = tls, threading.BoundedSemaphore(_CONNECTIONS)
        self.address_family = socket.AF_INET6 if ":" in address else socket.AF_INET
        super().__init__((address, port), _Handler)
        self.set_app(application)

    def server_bind(self):  # without the library's question to a name service
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
        self.setup_environ()

    def process_request(self, request, address):
        if self.places.acquire(blocking=False):
            try:
                super().process_request(request, address)
            except BaseException:  # no thread was to be had, so none will give the place back
                self.places.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, address):
        try:
            if self.tls:
                try:
                    request = self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                except (OSError, ValueError):  # the caller has left already
                    return self.shutdown_request(request)
            super().process_request_thread(request, address)
        finally:
            self.places.release()

    def handle_error(self, request, address):
        print("REQUEST_BROKEN", file=sys.stderr, flush=True)


class _Reply(wsgiref.simple_server.ServerHandler):
    server_software = None  # the library's own word would name its version

    def log_exception(self, exc_info):
        print("REQUEST_BROKEN", file=sys.stderr, flush=True)


class _Head:
    """The lines of a head for the library's reader, which answers this fault with 431."""

    def __init__(self, raw, left):
        self.raw, self.left = raw, left

    def readline(self, most):
        line = self.raw.readline(min(most, self.left + 1))
        self.left -= len(line)
        if self.left < 0:
            raise http.client.LineTooLong("head")
        return line


class _Handler(wsgiref.simple_server.WSGIRequestHandler):
    timeout = 10  # seconds for each wait
    arrival = 10  # seconds for handshake, head and body together
    work = 30  # seconds from then on, to the last byte of the reply

    def _limit(self, seconds):
        def end():
            self.over = True
            shut(self.connection)
        self.over, self.limit = False, threading.Timer(seconds, end)
        self.limit.daemon = True
        self.limit.start()

    def setup(self):
        super().setup()
        self._limit(self.arrival)
        if self.server.tls:
            try:
                self.connection.do_handshake()  # here, in the call's own thread, so that a slow one holds up nobody
            except BaseException:
                self.limit.cancel()
                self.rfile.close()  # nobody calls `finish` now, and the socket would stay open as long as this file
                raise

    def handle(self):
        self.raw_requestline = self.rfile.readline(HEAD_MOST + 1)
        if len(self.raw_requestline) > HEAD_MOST:
            self.send_error(414)
        elif self._head():
            environ = self.get_environ()
            length = environ["CONTENT_LENGTH"]
            # The whole body before any work. One of a wrong size is not read; whoever wants a body refuses it by its length.
            length = int(length) if re.fullmatch("[0-9]{1,8}", length) and int(length) <= BODY_MOST else 0
            body = self.rfile.read(length)
            self.limit.cancel()
            if self.over:  # the library takes a head that was cut off for a whole one
                return
            if len(body) != length:
                return self.send_error(400)
            self._limit(self.work)
            reply = _Reply(io.BytesIO(body), self.wfile, None, environ, multithread=True)
            reply.request_handler = self
            reply.run(self.server.get_app())

    def _head(self):
        whole, self.rfile = self.rfile, _Head(self.rfile, HEAD_MOST - len(self.raw_requestline))
        try:
            return self.parse_request()
        finally:
            self.rfile = whole

    def finish(self):
        """Closing with unread bytes could destroy the reply on its way, so they are thrown away, for two seconds at most."""
        try:
            super().finish()
            socket.socket.shutdown(self.connection, socket.SHUT_WR)
            end = time.monotonic() + 2
            while (left := end - time.monotonic()) > 0:
                self.connection.settimeout(left)
                if not socket.socket.recv(self.connection, 65536):
                    break
        except OSError:
            pass
        finally:
            self.limit.cancel()

    def send_error(self, code, *_):  # the library's own refusals repeat the request
        self.request_version = "HTTP/1.0"
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


def shut(sock):
    """Ends whatever is being read or written there. Not by the method of a socket with TLS: that one takes its TLS off first, and
    what another thread writes in that moment would go out in the clear."""
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:  # it is closed already
        pass


def listen(found, name, application, tls=None):
    try:
        return _Server(found["listenAddress"], found[name], application, tls)
    except OSError:
        print("LISTENER_REFUSED %s" % name, file=sys.stderr, flush=True)
        raise SystemExit(LISTENER_REFUSED) from None


def serve(server):
    """In a thread of its own."""
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
