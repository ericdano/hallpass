"""
Hall Pass events to a log server (Graylog, rsyslog, Splunk, ...). Optional: with no LOG_SERVER,
events only go to the container log (docker logs).

    LOG_SERVER     host or host:port of the log server ("" = off). or logserveraddress in the settings file.
    LOG_PROTOCOL   syslog-udp (default), syslog-tcp, gelf-udp or gelf-tcp (Graylog's GELF input)
    LOG_PORT       default 514 for syslog, 12201 for GELF
    LOG_STUDENT_NAMES  1 (default) = include student names; 0 = student IDs only
    LOG_STDOUT     1 (default) = also print events to the container log

Every event has a name (pass_started, staff_signin, ...) and fields. Syslog lines look like
    hallpass: INFO pass started | event=pass_started student_id=100001 student="Ana Lopez" room="Room 104" ...
(key=value, easy to split with a Graylog key=value extractor). GELF messages carry the fields as
_event, _student_id, ... Sending happens on a background thread, so a slow or missing log server
never holds up a kiosk.
"""
import atexit
import json
import logging
import logging.handlers
import os
import queue
import socket
import sys
import time

logger = logging.getLogger("hallpass.events")
logger.setLevel(logging.INFO)
logger.propagate = False

_state = {"listener": None, "server": "", "protocol": "", "names": True}

SYSLOG_FACILITIES = logging.handlers.SysLogHandler.facility_names


def _quote(v):
    s = str(v).replace("\n", " ").replace("\r", " ")
    if s == "" or any(c in s for c in ' "=|'):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def _kv(fields):
    return " ".join(f"{k}={_quote(v)}" for k, v in fields.items() if v is not None and v != "")


class _KVFormatter(logging.Formatter):
    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    def format(self, record):
        fields = getattr(record, "fields", {})
        return f"{self.prefix}{record.levelname} {record.getMessage()} | {_kv(fields)}"


class _NetHandler(logging.Handler):
    """Sends events over UDP or TCP from the background thread. Never blocks a request: if the
    server can't be reached it retries a minute later (events in between are dropped) and says
    so on stderr once a minute instead of a traceback per event."""
    RETRY_SECONDS = 60
    _last_report = 0

    def __init__(self, host, port, tcp, sep=b""):
        super().__init__()
        self.addr, self.tcp, self.sep, self.sock, self.down_until = (host, port), tcp, sep, None, 0

    def payload(self, record):
        raise NotImplementedError

    def emit(self, record):
        if time.time() < self.down_until:
            return
        try:
            data = self.payload(record)
            if not self.tcp:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.sendto(data, self.addr)
                return
            if self.sock is None:
                self.sock = socket.create_connection(self.addr, timeout=5)
            self.sock.sendall(data + self.sep)
        except Exception as e:   # noqa: BLE001 - logging must never break the app
            if self.sock:
                self.sock.close()
            self.sock = None
            self.down_until = time.time() + self.RETRY_SECONDS
            if time.time() - _NetHandler._last_report > 60:
                _NetHandler._last_report = time.time()
                print(f"Log server {_state['server']} ({_state['protocol']}): couldn't send "
                      f"({type(e).__name__}: {e}); trying again in a minute.", file=sys.stderr, flush=True)

    def close(self):
        if self.sock:
            self.sock.close()
        super().close()


class _SyslogHandler(_NetHandler):
    """Syslog (BSD style, like Python's SysLogHandler): '<14>hallpass: INFO ...'. Over TCP,
    one event per line, which Graylog's and rsyslog's syslog TCP inputs expect."""
    SEVERITY = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}

    def __init__(self, host, port, tcp, facility):
        super().__init__(host, port, tcp, b"\n")
        self.facility = facility
        self.setFormatter(_KVFormatter("hallpass: "))

    def payload(self, record):
        pri = (self.facility << 3) | self.SEVERITY.get(record.levelno, 6)
        return f"<{pri}>{self.format(record)}".encode()


class _GelfHandler(_NetHandler):
    """GELF 1.1 to Graylog: UDP (one datagram per event) or TCP (null-terminated)."""
    LEVELS = {logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}

    def __init__(self, host, port, tcp):
        super().__init__(host, port, tcp, b"\0")
        self.source = os.environ.get("LOG_SOURCE") or socket.gethostname()

    def payload(self, record):
        msg = {"version": "1.1", "host": self.source, "short_message": record.getMessage(),
               "timestamp": round(record.created, 3), "level": self.LEVELS.get(record.levelno, 6),
               "_app": "hallpass"}
        for k, v in getattr(record, "fields", {}).items():
            if v is not None and v != "" and k != "id":
                msg["_" + k] = v if isinstance(v, (int, float)) else str(v)
        return json.dumps(msg, default=str).encode()


class _DropWhenFull(logging.handlers.QueueHandler):
    """If the log server is down for long, drop events rather than fill memory or slow requests."""

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


class _StdoutHandler(logging.StreamHandler):
    def __init__(self):
        super().__init__(sys.stdout)
        self.setFormatter(_KVFormatter("EVENT "))


def setup():
    """Read LOG_* settings and start the background sender. Safe to call more than once."""
    if _state["listener"]:
        return
    server = os.environ.get("LOG_SERVER", "").strip()
    protocol = (os.environ.get("LOG_PROTOCOL", "syslog-udp").strip().lower() or "syslog-udp")
    if protocol in ("udp", "syslog"):
        protocol = "syslog-udp"
    elif protocol == "tcp":
        protocol = "syslog-tcp"
    elif protocol == "gelf":
        protocol = "gelf-udp"
    _state.update(server=server, protocol=protocol,
                  names=os.environ.get("LOG_STUDENT_NAMES", "1") != "0")
    handlers = []
    if os.environ.get("LOG_STDOUT", "1") != "0":
        handlers.append(_StdoutHandler())
    if server:
        host, _, port = server.rpartition(":") if server.count(":") == 1 else (server, "", "")
        host = host or server
        default_port = 12201 if protocol.startswith("gelf") else 514
        try:
            port = int(os.environ.get("LOG_PORT") or port or default_port)
        except ValueError:
            print(f"LOG_PORT/LOG_SERVER port isn't a number; using {default_port}.", file=sys.stderr, flush=True)
            port = default_port
        facility = SYSLOG_FACILITIES.get(os.environ.get("LOG_FACILITY", "user").lower(), 1)
        if protocol in ("syslog-udp", "syslog-tcp"):
            handlers.append(_SyslogHandler(host, port, protocol == "syslog-tcp", facility))
        elif protocol in ("gelf-udp", "gelf-tcp"):
            handlers.append(_GelfHandler(host, port, protocol == "gelf-tcp"))
        else:
            _state["server"] = ""
            print(f"LOG_PROTOCOL {protocol!r} isn't one of syslog-udp, syslog-tcp, gelf-udp, gelf-tcp: "
                  "events aren't sent to the log server.", file=sys.stderr, flush=True)
        if len(handlers) and isinstance(handlers[-1], _NetHandler):
            _state["server"] = f"{host}:{port}"
            print(f"Events go to log server {host}:{port} ({protocol}).", flush=True)
    if not handlers:
        return
    q = queue.Queue(maxsize=10000)
    logger.handlers = [_DropWhenFull(q)]
    listener = logging.handlers.QueueListener(q, *handlers, respect_handler_level=False)
    listener.start()
    _state["listener"] = listener
    atexit.register(listener.stop)   # send what's queued before a command-line run exits


def student_fields(stu):
    """student_id (+ name and grade unless LOG_STUDENT_NAMES=0) for a students row."""
    if not stu:
        return {}
    f = {"student_id": stu.get("stu_id")}
    if _state["names"]:
        name = f"{stu.get('first_name') or ''} {stu.get('last_name') or ''}".strip()
        f.update(student=name or None, grade=stu.get("grade"))
    return f


def event(name, message, level=logging.INFO, **fields):
    """Log one event. Never raises."""
    try:
        if not logger.handlers:
            return
        logger.log(level, message, extra={"fields": {"event": name, **fields}})
    except Exception:   # noqa: BLE001
        pass


def status():
    return {"server": _state["server"], "protocol": _state["protocol"] if _state["server"] else ""}
