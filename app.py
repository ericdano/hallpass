"""
Hall Pass: a kiosk in each classroom (Chromebook, Android tablet or Pi) shows
the current period's roster. A student taps their name, picks where they're
going, and confirms with their student ID. Teachers approve, create and end
passes from their own phone or laptop; admins see who's out school-wide.

Data is stored in Microsoft SQL Server or PostgreSQL (DB_ENGINE; the "hallpass" schema of its own
database). Rooms, sections and rosters come from Aeries (see aeries_sync.py)
and/or are entered by hand in the admin area.

Run:  python app.py                (staff sign in with Google)
      python app.py check-db       (tests the database connection and exits)
      python app.py sync-aeries    (pulls students, sections and rosters from Aeries)
      python app.py demo-data      (fills an empty database with sample data to try it out)
      python app.py add-admin EMAIL / remove-admin EMAIL / list-admins
"""
import csv
import functools
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sys
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps

import pyodbc
import segno

import chat
import eventlog
from flask import (Flask, Response, abort, flash, g, got_request_exception, has_request_context, jsonify,
                   redirect, render_template, request, session, url_for)
from authlib.integrations.flask_client import OAuth, OAuthError

# --------------------------------------------------------------------------
# Config: environment variables, with defaults from an optional shared settings file (JSON)
# --------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Several apps can share one JSON settings file (SETTINGS_FILE, mounted read-only) instead of
# repeating logins in each app's environment. Environment variable <- settings file key; an
# environment variable that is set always wins. Without the file, use environment variables.
SETTINGS_KEYS = {
    "MSSQL_SERVER": "LocalAERIES_DBServer",       # Hall Pass's own database lives here
    "MSSQL_USER": "LocalAERIES_Username",
    "MSSQL_PASSWORD": "LocalAERIES_Password",
    # Aeries data comes from the local SQL copy on the same server, never from hosted
    # production Aeries. Read-only.
    "AERIES_SERVER": "LocalAERIES_DBServer",
    "AERIES_USER": "LocalAERIES_Username",
    "AERIES_PASSWORD": "LocalAERIES_Password",
    "GOOGLE_CLIENT_ID": "GoogleClientID",
    "GOOGLE_CLIENT_SECRET": "GoogleClientSecret",
    # Sign-in restriction: the account's Google org unit must be allowed.
    "STAFF_OUS": "AllowedOUs",                       # e.g. ['/Staff', '/Admin']
    "GOOGLE_SERVICE_ACCOUNT_FILE": "ServiceAccountFile",
    "GOOGLE_ADMIN_SUBJECT": "AdminEmail",            # the service account acts as this admin
    "LOG_SERVER": "logserveraddress",                # district log server (Graylog), syslog UDP 514
}


def _load_settings_file():
    """Fill unset settings from the shared settings file (SETTINGS_FILE), if there is one."""
    import json
    path = os.environ.get("SETTINGS_FILE") or "/config/settings.json"
    if not os.path.isfile(path):
        return
    with open(path) as f:
        cfg = json.load(f)
    for env, key in SETTINGS_KEYS.items():
        raw = cfg.get(key)
        if isinstance(raw, list):
            raw = ",".join(str(x) for x in raw)
        val = str(raw or "").strip()
        if not val or os.environ.get(env):
            continue
        if env in ("MSSQL_SERVER", "AERIES_SERVER"):
            val = val.replace(":", ",")           # host:port -> ODBC's host,port
        elif env == "GOOGLE_SERVICE_ACCOUNT_FILE" and not os.path.isfile(val):
            # The path in the settings file is where other apps mount it; here it sits next to it.
            val = os.path.join(os.path.dirname(path), os.path.basename(val))
        os.environ[env] = val


_load_settings_file()
eventlog.setup()   # optional log server (LOG_SERVER); see eventlog.py

MSSQL_SERVER = os.environ.get("MSSQL_SERVER", "")             # host,port (ODBC style)
MSSQL_DATABASE = os.environ.get("MSSQL_DATABASE", "HallPass")
MSSQL_USER = os.environ.get("MSSQL_USER", "")
MSSQL_PASSWORD = os.environ.get("MSSQL_PASSWORD", "")
MSSQL_DRIVER = os.environ.get("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server")
MSSQL_ENCRYPT = os.environ.get("MSSQL_ENCRYPT", "yes")
MSSQL_TRUST_CERT = os.environ.get("MSSQL_TRUST_SERVER_CERTIFICATE", "yes")
AUTO_CREATE_SCHEMA = os.environ.get("AUTO_CREATE_SCHEMA", "1") not in ("0", "no", "false")
# Hall Pass's own database: "mssql" (SQL Server, default) or "postgres" (PostgreSQL 13+).
DB_ENGINE = "postgres" if os.environ.get("DB_ENGINE", "mssql").strip().lower() in (
    "postgres", "postgresql", "pg") else "mssql"
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "postgres")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.environ.get("POSTGRES_DB", "hallpass")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "hallpass")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
POSTGRES_SSLMODE = os.environ.get("POSTGRES_SSLMODE", "prefer")

COOKIE_YEARS = 5
PAIR_CODE_MINUTES = 60          # a pairing code on screen is replaced after this
PAIR_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I/L
PENDING_MINUTES = 10            # an unapproved request is cancelled after this
ID_FAIL_LIMIT = 5               # wrong student IDs on one kiosk before it pauses
ID_FAIL_WINDOW = 120            # ...within this many seconds
ID_LOCK_SECONDS = 60

PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
ORG_NAME = os.environ.get("ORG_NAME", "Hall Pass")
APP_VERSION = os.environ.get("HALLPASS_VERSION", "dev")   # set by the release image

# Staff sign-in with Google. Redirect URI to register in Google Cloud Console:
#   https://<your hostname>/auth/callback
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
STAFF_DOMAIN = os.environ.get("STAFF_DOMAIN", os.environ.get("ADMIN_DOMAIN", "")).strip().lower()
ADMIN_EMAILS = [e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()]
# For testing only: sign in as any staff email without Google at /login/dev.
DEV_LOGIN = os.environ.get("DEV_LOGIN") == "1"
# Only accounts in these Google org units (or below them) may sign in. Empty = no OU check.
# Anyone in an allowed org unit who isn't on the staff list may sign in as view-only
# (sees "Who's out", nothing else). Needs STAFF_OUS. Set VIEW_ONLY_STAFF=0 to turn off.
VIEW_ONLY_STAFF = os.environ.get("VIEW_ONLY_STAFF", "1") != "0"
STAFF_OUS = [o.strip().rstrip("/") for o in os.environ.get("STAFF_OUS", "").split(",") if o.strip()]
GOOGLE_SERVICE_ACCOUNT_FILE = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "")
GOOGLE_ADMIN_SUBJECT = os.environ.get("GOOGLE_ADMIN_SUBJECT", "")

# Settings admins can change on the Rules page, with their defaults.
SETTING_DEFAULTS = {
    "max_passes_per_day": "0",    # per student, 0 = no limit
    "blackout_start": "10",       # no kiosk passes in the first N minutes of a period
    "blackout_end": "10",         # ...or the last N minutes
    "camera_scan": "0",           # 1 = kiosks offer "scan my ID with the camera"
    "kiosk_photos": "1",          # 1 = kiosks show the student's Aeries picture on the confirm screen
    "staff_photos": "1",          # 1 = Who's out shows a small picture of each student (click for full size)
}

def _build_id():
    """Changes whenever the kiosk page, its styles or the app change, so kiosks reload after an update."""
    h = hashlib.sha256()
    for rel in ("app.py", "templates/device.html", "static/style.css"):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), rel), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:12]


BUILD_ID = _build_id()

app = Flask(__name__)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(hours=12))
if os.environ.get("TRUST_PROXY"):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


# --------------------------------------------------------------------------
# Database: SQL Server via pyodbc, or PostgreSQL via psycopg (DB_ENGINE)
# --------------------------------------------------------------------------
# Queries are written for SQL Server with ? parameters. For PostgreSQL, pg_sql() rewrites the few
# differences: SELECT TOP n -> LIMIT n, OUTPUT INSERTED.x -> RETURNING x, LIKE -> ILIKE (SQL
# Server compares text case-insensitively), and ? -> %s.
_TOP_RE = re.compile(r"^(\s*SELECT)\s+TOP\s+\(?(\d+)\)?\s", re.I)
_OUTPUT_RE = re.compile(r"\s+OUTPUT\s+INSERTED\.(\w+)", re.I)


@functools.lru_cache(maxsize=2048)
def pg_sql(sql, with_params=True):
    limit = returning = ""
    m = _TOP_RE.match(sql)
    if m:
        sql, limit = m.group(1) + " " + sql[m.end():], f" LIMIT {m.group(2)}"
    m = _OUTPUT_RE.search(sql)
    if m:
        sql, returning = sql[:m.start()] + sql[m.end():], f" RETURNING {m.group(1)}"
    sql = re.sub(r"\bLIKE\b", "ILIKE", sql).rstrip().rstrip(";") + limit + returning
    return sql.replace("%", "%%").replace("?", "%s") if with_params else sql


if DB_ENGINE == "postgres":
    import psycopg
    from psycopg.types.numeric import FloatLoader
    DB_ERRORS = (psycopg.Error,)
else:
    DB_ERRORS = (pyodbc.Error,)


def _odbc_value(v):
    # Brace-quote values so passwords with ; or = work. A } inside is doubled.
    return "{" + v.replace("}", "}}") + "}"


def connection_string():
    parts = [f"DRIVER={_odbc_value(MSSQL_DRIVER)}", f"SERVER={MSSQL_SERVER}",
             f"DATABASE={_odbc_value(MSSQL_DATABASE)}", f"Encrypt={MSSQL_ENCRYPT}",
             f"TrustServerCertificate={MSSQL_TRUST_CERT}", "APP=HallPass"]
    if MSSQL_USER:
        parts += [f"UID={_odbc_value(MSSQL_USER)}", f"PWD={_odbc_value(MSSQL_PASSWORD)}"]
    else:
        parts.append("Trusted_Connection=yes")
    return ";".join(parts) + ";"


class DB:
    """Small wrapper: rows come back as dicts; nothing is saved until commit()."""

    def __init__(self):
        self.pg = DB_ENGINE == "postgres"
        if self.pg:
            self.conn = psycopg.connect(
                host=POSTGRES_HOST, port=POSTGRES_PORT, dbname=POSTGRES_DB, user=POSTGRES_USER,
                password=POSTGRES_PASSWORD, sslmode=POSTGRES_SSLMODE, connect_timeout=10,
                application_name="HallPass", autocommit=False, cursor_factory=psycopg.ClientCursor)
            self.conn.adapters.register_loader("numeric", FloatLoader)   # floats, as with SQL Server
        else:
            self.conn = pyodbc.connect(connection_string(), timeout=10, autocommit=False)

    def run(self, sql, *args):
        cur = self.conn.cursor()
        if self.pg:
            args = tuple(int(a) if isinstance(a, bool) else a for a in args)   # flags are INT columns
            if args:
                cur.execute(pg_sql(sql), args)
            else:
                cur.execute(pg_sql(sql, False))
        else:
            cur.execute(sql, args)
        return cur

    def many(self, sql, rows):
        if not rows:
            return
        cur = self.conn.cursor()
        if self.pg:
            cur.executemany(pg_sql(sql), [tuple(int(a) if isinstance(a, bool) else a for a in r) for r in rows])
            return
        cur.fast_executemany = True
        cur.executemany(sql, rows)

    def script(self, path):
        """Run a .sql file: PostgreSQL in one go, SQL Server batch by batch (split on GO)."""
        with open(path) as f:
            text = f.read()
        if self.pg:
            self.conn.cursor().execute(text)
        else:
            for batch in re.split(r"^\s*GO\s*$", text, flags=re.M | re.I):
                if batch.strip():
                    self.conn.cursor().execute(batch)
        self.commit()

    def all(self, sql, *args):
        cur = self.run(sql, *args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def one(self, sql, *args):
        rows = self.all(sql, *args)
        return rows[0] if rows else None

    def scalar(self, sql, *args):
        row = self.run(sql, *args).fetchone()
        return row[0] if row else None

    def insert(self, sql, *args):
        """For INSERT ... OUTPUT INSERTED.id VALUES(...): returns the new id."""
        return self.run(sql, *args).fetchone()[0]

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()

    def close(self):
        self.conn.close()   # anything not committed is rolled back


def db():
    if "db" not in g:
        g.db = DB()
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


# Re-run schema.sql (it is idempotent) when tables or columns from a newer version are missing.
SCHEMA_CHECK = """SELECT CASE WHEN OBJECT_ID('hallpass.v_passes') IS NULL
    OR OBJECT_ID('hallpass.schools') IS NULL
    OR COL_LENGTH('hallpass.calendar', 'school') IS NULL
    OR COL_LENGTH('hallpass.bell_schedules', 'days') IS NULL
    OR COL_LENGTH('hallpass.rooms', 'demo_period') IS NULL
    OR COL_LENGTH('hallpass.passes', 'overdue_alerted') IS NULL
    OR OBJECT_ID('hallpass.student_photos') IS NULL
    OR COL_LENGTH('hallpass.destinations', 'removed') IS NULL
    OR OBJECT_ID('hallpass.aeries_days') IS NULL THEN 1 ELSE 0 END"""


# PostgreSQL: schema_postgres.sql is idempotent (IF NOT EXISTS) and runs on every start.
SCHEMA_FILE = "schema_postgres.sql" if DB_ENGINE == "postgres" else "schema.sql"


def run_sql_script(d, path):
    d.script(path)


def init_db():
    """Create the hallpass tables if needed, seed admins, load the signing secret."""
    d = DB()
    try:
        if AUTO_CREATE_SCHEMA and (DB_ENGINE == "postgres" or d.scalar(SCHEMA_CHECK) == 1):
            run_sql_script(d, os.path.join(BASE_DIR, SCHEMA_FILE))
            print("Created/updated hall pass tables in schema 'hallpass'.", flush=True)
        if ADMIN_EMAILS and not d.scalar("SELECT COUNT(*) FROM hallpass.staff WHERE role='admin'"):
            for email in ADMIN_EMAILS:
                if d.scalar("SELECT COUNT(*) FROM hallpass.staff WHERE email=?", email):
                    d.run("UPDATE hallpass.staff SET role='admin', active=1 WHERE email=?", email)
                else:
                    d.run("INSERT INTO hallpass.staff(email,role,added,added_by) "
                          "VALUES(?,'admin',?,'ADMIN_EMAILS')", email, now())
            d.commit()
            print(f"Added first admin(s): {', '.join(ADMIN_EMAILS)}", flush=True)
        migrate_chat_settings(d)
        secret = os.environ.get("SECRET_KEY") or d.scalar(
            "SELECT value FROM hallpass.settings WHERE name='secret_key'")
        if not secret:
            secret = secrets.token_hex(32)
            d.run("INSERT INTO hallpass.settings(name,value) VALUES('secret_key',?)", secret)
            d.commit()
        app.secret_key = secret
    finally:
        d.close()


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def now():
    return int(time.time())


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def get_setting(key):
    v = db().one("SELECT value FROM hallpass.settings WHERE name=?", key)
    return v["value"] if v else SETTING_DEFAULTS.get(key)


def int_setting(key):
    try:
        return int(get_setting(key) or 0)
    except ValueError:
        return int(SETTING_DEFAULTS.get(key, 0))


def set_setting(key, value, d=None):
    d = d or db()
    if d.run("UPDATE hallpass.settings SET value=? WHERE name=?", value, key).rowcount == 0:
        d.run("INSERT INTO hallpass.settings(name,value) VALUES(?,?)", key, value)


def audit(action, detail="", actor=None, forward=True):
    """Record a staff action in hallpass.audit and (forward=True) send it to the log server."""
    if actor is None and has_request_context():
        actor = session.get("staff_email")
    db().run("INSERT INTO hallpass.audit(at,action,detail,actor) VALUES(?,?,?,?)",
             now(), action[:100], (detail or "")[:1000], (actor or "")[:200] or None)
    if forward:
        name = re.sub(r"[^a-z0-9]+", "_", action.lower()).strip("_")
        refused = "refused" in action or "failed" in action
        log_event(name, action, logging.WARNING if refused else logging.INFO, actor=actor or None,
                  detail=detail or None, category="signin" if "sign" in action else "admin")


def log_event(name, message, level=logging.INFO, **fields):
    """An event for the log server (eventlog.py), with who/where filled in from the request."""
    ctx = {}
    if has_request_context():
        ctx["ip"] = request.remote_addr
        if session.get("staff_email"):
            ctx.update(actor=session["staff_email"], role=session.get("staff_role"))
    eventlog.event(name, message, level, **{**ctx, **{k: v for k, v in fields.items() if v is not None}})


def pass_log_fields(pid):
    """Fields describing a pass (student, room, destination, minutes out) for log events."""
    p = db().one(
        "SELECT p.id, p.status, p.period_code, p.started_at, p.ended_at, p.max_minutes, "
        "st.stu_id, st.first_name, st.last_name, st.grade, COALESCE(r.school, st.school) AS school, "
        "r.name AS room, d.name AS destination FROM hallpass.passes p "
        "JOIN hallpass.students st ON st.sid=p.sid "
        "JOIN hallpass.destinations d ON d.id=p.destination_id "
        "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id WHERE p.id=?", pid)
    if not p:
        return {"pass_id": pid}
    f = {"pass_id": pid, **eventlog.student_fields(p), "school": p["school"], "room": p["room"],
         "destination": p["destination"], "period": p["period_code"], "status": p["status"]}
    if p["started_at"] and p["ended_at"]:
        mins = round((p["ended_at"] - p["started_at"]) / 60, 1)
        f.update(minutes_out=mins, over_limit=int(mins > p["max_minutes"]))
    return f


def _log_request_error(sender, exception, **_):
    log_event("server_error", f"{type(exception).__name__} on {request.method} {request.path}",
              logging.ERROR, path=request.path, error=f"{type(exception).__name__}: {exception}"[:300])


got_request_exception.connect(_log_request_error, app)


def base_url():
    return PUBLIC_URL or request.host_url.rstrip("/")


def qr_svg(data, scale=8, fluid=False):
    if fluid:
        return segno.make(data, error="m").svg_inline(scale=scale, border=2, omitsize=True,
                                                      dark="#111", light="#fff")
    return segno.make(data, error="m").svg_inline(scale=scale, dark="#111", light="#fff")


def day_start(d=None):
    return int(datetime.combine(d or date.today(), datetime.min.time()).timestamp())


def hhmm(minutes):
    """Minutes after midnight -> '9:05 AM'."""
    h, m = divmod(int(minutes), 60)
    return datetime(2000, 1, 1, h % 24, m).strftime("%-I:%M %p")


def parse_hhmm(s):
    """'09:05' or '9:05' (24-hour, from <input type=time>) -> minutes after midnight."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", s or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def short_name(first, last):
    return f"{first} {last[:1]}." if last else first


@app.template_filter("t")
def fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%-I:%M %p") if ts else ""


@app.template_filter("d")
def fmt_date(ts):
    return datetime.fromtimestamp(ts).strftime("%a %b %-d, %Y") if ts else ""


@app.template_filter("dt")
def fmt_dt(ts):
    return datetime.fromtimestamp(ts).strftime("%b %-d, %-I:%M %p") if ts else ""


@app.template_filter("hhmm")
def _hhmm_filter(minutes):
    return hhmm(minutes) if minutes is not None else ""


@app.template_filter("hhmm24")
def _hhmm24(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}" if minutes is not None else ""


@app.template_filter("mins")
def fmt_mins(seconds):
    if seconds is None:
        return ""
    m = max(0, int(seconds) // 60)
    return f"{m} min" if m < 60 else f"{m // 60}h {m % 60:02d}m"


@app.context_processor
def _ctx():
    return {"org_name": ORG_NAME, "csrf_token": csrf_token, "now_ts": now(), "app_version": APP_VERSION,
            "is_admin": session.get("staff_role") == "admin",
            "is_viewer": session.get("staff_role") == "viewer",
            "school_name": school_name, "room_label": room_label, "day_names": DAY_NAMES,
            "day_letters": DAY_LETTERS}


def set_long_cookie(resp, name, value):
    resp.set_cookie(name, value, max_age=COOKIE_YEARS * 365 * 86400, httponly=True,
                    samesite="Lax", secure=request.is_secure)


# --------------------------------------------------------------------------
# Schools and bell schedules: which period is it right now, at which school?
# --------------------------------------------------------------------------
DAY_LETTERS = "MTWRFSU"           # date.weekday() 0..6 -> Mon..Sun (Thu = R, Sun = U)
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def schools():
    """{code: name} for the schools Hall Pass knows (filled by the Aeries sync)."""
    if "schools" not in g:
        g.schools = {r["code"]: r["name"] for r in
                     db().all("SELECT code, name FROM hallpass.schools ORDER BY code")}
    return g.schools


def school_name(code, short=False):
    if not code:
        return ""
    name = schools().get(code) or f"School {code}"
    return name.replace(" High School", "") if short else name


def room_label(room):
    """'Las Lomas · Room 410' when there is more than one school, else just the room name."""
    name = room.get("name") or room.get("room") or ""
    sch = room.get("school")
    return f"{school_name(sch, short=True)} · {name}" if sch and len(schools()) > 1 else name


def aeries_calendar_range(school):
    """(first, last) date of the Aeries school calendar for a school, or (None, None)."""
    if "aeries_ranges" not in g:
        g.aeries_ranges = {r["school"]: (r["a"], r["b"]) for r in db().all(
            "SELECT school, MIN(day) AS a, MAX(day) AS b FROM hallpass.aeries_days GROUP BY school")}
    return g.aeries_ranges.get(school, (None, None))


def schedule_for(day, school=None):
    """(schedule id or None, why) for a school on a date.

    why: 'calendar' (a Hall Pass calendar entry decided it; None = no school), 'aeries' (the Aeries
    school calendar decided it; None = holiday or not a school day), 'default' (the weekday default),
    or 'unset' (a weekday with no default schedule). Weekends with nothing set: 'weekend'."""
    rows = db().all("SELECT school, schedule_id FROM hallpass.calendar WHERE day=? AND school IN (?, '')",
                    day, school or "")
    row = next((r for r in rows if r["school"] == (school or "")), None) or (rows[0] if rows else None)
    if row:
        return row["schedule_id"], "calendar"
    if school:
        a = db().one("SELECT schedule_id FROM hallpass.aeries_days WHERE school=? AND day=?", school, day)
        if a:
            return a["schedule_id"], "aeries"
        if aeries_calendar_range(school)[0]:
            return None, "aeries"            # the school uses the Aeries calendar, and this isn't a school day
    letter = DAY_LETTERS[day.weekday()]
    sid = None
    if school:
        sid = db().scalar("SELECT TOP 1 id FROM hallpass.bell_schedules WHERE school=? AND days LIKE ? "
                          "ORDER BY id", school, f"%{letter}%")
        own = sid or db().scalar("SELECT COUNT(*) FROM hallpass.bell_schedules WHERE school=?", school)
    if not sid and not (school and own):   # schools without their own schedules use the shared ones
        sid = db().scalar("SELECT TOP 1 id FROM hallpass.bell_schedules WHERE school IS NULL AND days LIKE ? "
                          "ORDER BY id", f"%{letter}%")
    if sid:
        return sid, "default"
    return None, ("weekend" if day.weekday() >= 5 else "unset")


def clock_now(school=None):
    """Everything about the current moment at a school: schedule, period, whether kiosk passes are open.

    Returns a dict with keys: school_day, schedule_id, period (dict or None), next_period,
    minute, open (bool), status (text to show when closed)."""
    cache = g.setdefault("clocks", {})
    if school in cache:
        return cache[school]
    dt = datetime.now()
    minute = dt.hour * 60 + dt.minute
    sched, why = schedule_for(dt.date(), school)
    info = {"school": school, "school_day": False, "schedule_id": None, "period": None,
            "next_period": None, "minute": minute, "open": False,
            "status": "No bell schedule is set for today" if why == "unset" else "No school today"}
    if sched:
        info.update(school_day=True, schedule_id=sched,
                    schedule_name=db().scalar("SELECT name FROM hallpass.bell_schedules WHERE id=?", sched))
        periods = db().all("SELECT * FROM hallpass.periods WHERE schedule_id=? ORDER BY start_min",
                           sched)
        cur = next((p for p in periods if p["start_min"] <= minute < p["end_min"]), None)
        nxt = next((p for p in periods if p["start_min"] > minute), None)
        info.update(period=cur, next_period=nxt)
        if cur:
            b_start, b_end = int_setting("blackout_start"), int_setting("blackout_end")
            if minute < cur["start_min"] + b_start:
                info["status"] = f"Passes open at {hhmm(cur['start_min'] + b_start)}"
            elif minute >= cur["end_min"] - b_end:
                info["status"] = "Passes are closed for the rest of this period"
            else:
                info.update(open=True, status="")
        elif nxt and any(p["end_min"] <= minute for p in periods):
            info["status"] = "Passing period"
        elif nxt:
            info["status"] = "School hasn't started yet"
        else:
            info["status"] = "School's out for the day"
    cache[school] = info
    return info


SECTION_SQL = ("SELECT s.*, COALESCE(s.room_override_id, s.room_id) AS eff_room, "
               "COALESCE(s.school, r.school) AS sch, r.demo_period AS room_demo FROM hallpass.sections s "
               "LEFT JOIN hallpass.rooms r ON r.id=COALESCE(s.room_override_id, s.room_id) "
               "WHERE s.active=1")


def current_sections(room_id=None, teacher=None):
    """Active sections meeting right now (by each section's own school's bell schedule),
    in a room or taught by a teacher."""
    sql, args = SECTION_SQL, []
    if room_id is not None:
        sql += " AND COALESCE(s.room_override_id, s.room_id)=?"
        args.append(room_id)
    if teacher is not None:
        sql += " AND s.id IN (SELECT section_id FROM hallpass.section_teachers WHERE staff_email=?)"
        args.append(teacher)
    out = []
    for sec in db().all(sql, *args):
        if sec["room_demo"]:   # demo room: its chosen period is always the one meeting
            if sec["room_demo"] == sec["period_code"]:
                out.append(sec)
            continue
        p = clock_now(sec["sch"])["period"]
        if p and p["code"] == sec["period_code"]:
            out.append(sec)
    return out


def room_clock(room):
    """clock_now for a room's school, except a demo room, which is always in its demo period
    with passes open (no bell schedule, calendar or blackout)."""
    if not room or not room.get("demo_period"):
        return clock_now(room["school"] if room else None)
    code = room["demo_period"]
    label = db().scalar("SELECT TOP 1 p.label FROM hallpass.periods p JOIN hallpass.bell_schedules b "
                        "ON b.id=p.schedule_id WHERE p.code=? AND (b.school=? OR b.school IS NULL) "
                        "ORDER BY CASE WHEN b.school IS NULL THEN 1 ELSE 0 END", code, room["school"])
    return {"school": room["school"], "school_day": True, "schedule_id": None, "demo": True,
            "period": {"code": code, "label": f"{label or code} (demo)", "end_min": None,
                       "start_min": None},
            "next_period": None, "minute": None, "open": True, "status": ""}


def dest_busy(school):
    """{destination id: active passes} at one school (destination limits are per school)."""
    return {r["destination_id"]: r["n"] for r in db().all(
        "SELECT p.destination_id, COUNT(*) AS n FROM hallpass.passes p "
        "JOIN hallpass.students st ON st.sid=p.sid "
        "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id "
        "WHERE p.status='active' AND COALESCE(r.school, st.school, '')=? "
        "GROUP BY p.destination_id", school or "")}


def home_school(email):
    """The school where this staff member teaches most classes (None if none / unknown)."""
    sch = db().scalar(
        "SELECT TOP 1 COALESCE(s.school, r.school) FROM hallpass.section_teachers t "
        "JOIN hallpass.sections s ON s.id=t.section_id AND s.active=1 "
        "LEFT JOIN hallpass.rooms r ON r.id=COALESCE(s.room_override_id, s.room_id) "
        "WHERE t.staff_email=? GROUP BY COALESCE(s.school, r.school) ORDER BY COUNT(*) DESC", email)
    if sch:
        return sch
    return next(iter(schools()), None) if len(schools()) == 1 else None


def roster(section_ids):
    if not section_ids:
        return []
    marks = ",".join("?" * len(section_ids))
    return db().all(
        f"SELECT DISTINCT st.sid, st.first_name, st.last_name, st.grade FROM hallpass.enrollments e "
        f"JOIN hallpass.students st ON st.sid=e.sid AND st.active=1 "
        f"WHERE e.section_id IN ({marks}) ORDER BY st.first_name, st.last_name", *section_ids)


# --------------------------------------------------------------------------
# Passes: rules and state changes
# --------------------------------------------------------------------------
_last_cleanup = [0]
_cleanup_lock = threading.Lock()


def cleanup_passes():
    """Cancel stale requests and close passes left open from an earlier day (at most every 30 s)."""
    with _cleanup_lock:
        if now() - _last_cleanup[0] < 30:
            return
        _last_cleanup[0] = now()
    t = now()
    expired = [r["id"] for r in db().all("SELECT id FROM hallpass.passes WHERE status='pending' AND requested_at<?",
                                         t - PENDING_MINUTES * 60)]
    stale = [r["id"] for r in db().all("SELECT id FROM hallpass.passes WHERE status='active' AND started_at<?",
                                       day_start())]
    if not expired and not stale:
        return
    db().run("UPDATE hallpass.passes SET status='cancelled', ended_at=?, ended_by='auto', "
             "note=COALESCE(note, 'No teacher answered in time') "
             "WHERE status='pending' AND requested_at<?", t, t - PENDING_MINUTES * 60)
    db().run("UPDATE hallpass.passes SET status='ended', ended_at=started_at + max_minutes*60, "
             "ended_by='auto', note=COALESCE(note, 'Never marked as back') "
             "WHERE status='active' AND started_at<?", day_start())
    db().commit()
    for pid in expired:
        eventlog.event("pass_expired", "pass request expired (no teacher answered)", actor="auto",
                       **pass_log_fields(pid))
    for pid in stale:
        eventlog.event("pass_auto_closed", "pass closed automatically (never marked as back)",
                       logging.WARNING, actor="auto", **pass_log_fields(pid))
        chat_pass_closed(pid)


OPEN_PASS_SQL = """
SELECT p.*, st.first_name, st.last_name, st.stu_id, st.grade, d.name AS dest, r.name AS room,
       COALESCE(r.school, st.school) AS school, s.course
FROM hallpass.passes p
JOIN hallpass.students st ON st.sid=p.sid
JOIN hallpass.destinations d ON d.id=p.destination_id
LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id
LEFT JOIN hallpass.sections s ON s.id=p.section_id
WHERE p.status IN ('pending','active')"""


def open_passes(where="", *args):
    rows = db().all(OPEN_PASS_SQL + (" AND " + where if where else "") +
                    " ORDER BY COALESCE(p.started_at, p.requested_at)", *args)
    t = now()
    for p in rows:
        p["out_secs"] = t - (p["started_at"] or p["requested_at"])
        p["overdue"] = p["status"] == "active" and p["out_secs"] > p["max_minutes"] * 60
    return rows


def pass_check(stu, room, dest, staff=False):
    """Reasons this pass can't start. Staff passes skip timing and capacity limits,
    but still see a no-meet conflict (and can override it)."""
    problems = []
    if db().scalar("SELECT COUNT(*) FROM hallpass.passes WHERE sid=? AND status IN ('pending','active')",
                   stu["sid"]):
        return [f"{stu['first_name']} already has a pass open."]
    others = db().all(
        "SELECT st.first_name, st.last_name FROM hallpass.no_meet n "
        "JOIN hallpass.passes p ON p.status IN ('pending','active') "
        "  AND p.sid = CASE WHEN n.sid_a=? THEN n.sid_b ELSE n.sid_a END "
        "JOIN hallpass.students st ON st.sid=p.sid "
        "WHERE n.sid_a=? OR n.sid_b=?", stu["sid"], stu["sid"], stu["sid"])
    if others:
        problems.append("Someone this student can't be out with is out right now" +
                        (f" ({', '.join(o['first_name'] + ' ' + o['last_name'] for o in others)})."
                         if staff else ". Please wait a few minutes."))
    if staff:
        return problems
    c = room_clock(room) if room else clock_now(stu["school"])
    if not c["open"]:
        problems.append(c["status"] or "Passes are closed right now.")
    limit = int_setting("max_passes_per_day")
    if limit and db().scalar(
            "SELECT COUNT(*) FROM hallpass.passes WHERE sid=? AND requested_at>=? "
            "AND status IN ('active','ended')", stu["sid"], day_start()) >= limit:
        problems.append(f"You've used all {limit} of today's passes. Ask your teacher.")
    if room and room["max_out"] and db().scalar(
            "SELECT COUNT(*) FROM hallpass.passes WHERE origin_room_id=? "
            "AND status IN ('pending','active')", room["id"]) >= room["max_out"]:
        problems.append("Too many students are out of this room right now. Please wait.")
    if dest["max_out"] and dest_busy(room["school"] if room else stu["school"]).get(
            dest["id"], 0) >= dest["max_out"]:
        problems.append(f"{dest['name']} is full right now. Please wait.")
    return problems


def start_pass(stu, room, dest, created_by, staff=False, note=None, override=False):
    """Create a pass (pending if it needs approval). Returns the new pass id."""
    c = room_clock(room) if room else clock_now(stu["school"])
    sections = [s for s in current_sections(room_id=room["id"]) if db().scalar(
        "SELECT COUNT(*) FROM hallpass.enrollments WHERE section_id=? AND sid=?",
        s["id"], stu["sid"])] if room else []
    needs_ok = not staff and (dest["needs_approval"] or (room and room["requires_approval"]))
    t = now()
    pid = db().insert(
        "INSERT INTO hallpass.passes(sid,origin_room_id,destination_id,section_id,period_code,status,"
        "requested_at,started_at,max_minutes,created_by,approved_by,note) OUTPUT INSERTED.id "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        stu["sid"], room["id"] if room else None, dest["id"],
        sections[0]["id"] if sections else None,
        c["period"]["code"] if c["period"] else None,
        "pending" if needs_ok else "active", t, None if needs_ok else t,
        dest["max_minutes"], created_by[:200], created_by[:200] if staff else None,
        (note or "")[:300] or None)
    log_event("pass_requested" if needs_ok else "pass_started",
              ("pass requested (waiting for a teacher)" if needs_ok else "pass started")
              + (" by staff" if staff else " at kiosk"),
              actor=created_by, source="staff" if staff else "kiosk", override=int(override) if override else None,
              max_minutes=dest["max_minutes"], note=note or None, **pass_log_fields(pid))
    if not needs_ok:
        chat_pass_started(pid)
    return pid


def end_pass(p, by, status="ended", note=None):
    cur = db().run("UPDATE hallpass.passes SET status=?, ended_at=?, ended_by=?, "
                   "note=COALESCE(?, note) WHERE id=? AND status IN ('pending','active')",
                   status, now(), by[:200], note, p["id"])
    if cur.rowcount:
        words = {"ended": "student back", "cancelled": "pass cancelled", "denied": "pass denied"}
        log_event({"ended": "pass_returned"}.get(status, "pass_" + status),
                  words.get(status, "pass " + status) + (" (kiosk)" if by.startswith("kiosk:") else ""),
                  actor=by, ended_by=by, **pass_log_fields(p["id"]))
        chat_pass_closed(p["id"])


# --------------------------------------------------------------------------
# Google Chat notifications (chat.py): per school, a threaded message for every pass that
# starts (one thread per period) and an alert when a pass runs over its time limit.
# --------------------------------------------------------------------------
_chat_base = [""]
_chat_threads = set()        # thread keys this process has already started (header sent)
_chat_lock = threading.Lock()

CHAT_PASS_SQL = (
    "SELECT p.*, st.first_name, st.last_name, d.name AS dest, r.name AS room, "
    "COALESCE(r.school, st.school) AS school FROM hallpass.passes p "
    "JOIN hallpass.students st ON st.sid=p.sid "
    "JOIN hallpass.destinations d ON d.id=p.destination_id "
    "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id WHERE p.id=?")


def chat_base():
    """The address for links in Chat: PUBLIC_URL, else the last address staff used."""
    if PUBLIC_URL:
        return PUBLIC_URL
    if has_request_context():
        _chat_base[0] = request.host_url.rstrip("/")
    return _chat_base[0]


CHAT_KINDS = {"passes": "Every pass", "overdue": "Overdue alerts"}
CHAT_WHAT = {"passes": "every-pass messages", "overdue": "overdue alerts"}


def chat_config(school):
    """{'passes': webhook or None, 'overdue': webhook or None} for a school (each kind can have its
    own Chat space, or share one)."""
    out = {k: None for k in CHAT_KINDS}
    if school:
        for r in db().all("SELECT name, value FROM hallpass.settings WHERE name IN (?,?)",
                          *(f"chat_{k}_webhook:{school}" for k in CHAT_KINDS)):
            out[r["name"].split("_")[1]] = r["value"] or None
    return out


def migrate_chat_settings(d):
    """1.1 had one webhook per school with on/off switches; 1.2 has a webhook per kind."""
    for r in d.all("SELECT name, value FROM hallpass.settings WHERE name LIKE 'chat_webhook:%'"):
        sc = r["name"].split(":", 1)[1]
        for kind in CHAT_KINDS:
            if d.scalar("SELECT value FROM hallpass.settings WHERE name=?", f"chat_{kind}:{sc}") != "0":
                set_setting(f"chat_{kind}_webhook:{sc}", r["value"], d)
        d.run("DELETE FROM hallpass.settings WHERE name IN (?,?,?)",
              r["name"], f"chat_passes:{sc}", f"chat_overdue:{sc}")
    d.commit()


def _chat_link(school):
    base = chat_base()
    return f"\n<{base}/out?school={school}|Who's out at {school_name(school, short=True)} →>" if base else ""


def _period_label(school, code):
    if not code:
        return "Outside class periods"
    label = db().scalar("SELECT TOP 1 p.label FROM hallpass.periods p JOIN hallpass.bell_schedules b "
                        "ON b.id=p.schedule_id WHERE p.code=? AND (b.school=? OR b.school IS NULL) "
                        "ORDER BY CASE WHEN b.school IS NULL THEN 1 ELSE 0 END", code, school)
    return label or code


def _staff_name(email):
    return db().scalar("SELECT COALESCE(name, email) FROM hallpass.staff WHERE email=?", email) or email


def _chat_from(p):
    """'Room 104 – Smith', plus who wrote it if a staff member did."""
    if p["origin_room_id"]:
        teacher = room_teacher(p["origin_room_id"], [p["section_id"]] if p["section_id"] else [])
        where = f"{p['room']} – {teacher}" if teacher else p["room"]
    else:
        where = "No room"
    if not p["created_by"].startswith("kiosk:"):
        where += f" · written by {_staff_name(p['created_by'])}"
    return where


def _chat_safe(fn):
    """A notification problem must never break a pass."""
    @wraps(fn)
    def run(*a, **kw):
        try:
            fn(*a, **kw)
        except Exception as e:   # noqa: BLE001
            print(f"Chat notification error ({fn.__name__}): {type(e).__name__}: {e}", flush=True)
    return run


@_chat_safe
def chat_pass_started(pid):
    """Post 'student signed out' into the period's thread in the school's Chat space."""
    p = db().one(CHAT_PASS_SQL, pid)
    url = chat_config(p and p["school"])["passes"]
    if not url or p["status"] != "active":
        return
    started = datetime.fromtimestamp(p["started_at"])
    key = f"hallpass-{p['school']}-{started:%Y%m%d}-{p['period_code'] or 'none'}"
    label = _period_label(p["school"], p["period_code"])
    link = _chat_link(p["school"])
    with _chat_lock:
        first = key not in _chat_threads
        if len(_chat_threads) > 1000:
            _chat_threads.clear()
        _chat_threads.add(key)
    if first and not db().scalar(   # after a restart: did an earlier pass already start this thread?
            "SELECT COUNT(*) FROM hallpass.passes p JOIN hallpass.students st ON st.sid=p.sid "
            "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id "
            "WHERE COALESCE(r.school, st.school)=? AND COALESCE(p.period_code, '')=? AND p.started_at>=? "
            "AND (p.started_at<? OR (p.started_at=? AND p.id<?))",
            p["school"], p["period_code"] or "", day_start(started.date()), p["started_at"],
            p["started_at"], pid):
        chat.send(url, f"*{label} · {started:%a %b %-d}* · {school_name(p['school'], short=True)} "
                              f"hall passes{link}", key, event="chat_thread", school=p["school"])
    chat.send(url,
              f"🚶 *{short_name(p['first_name'], p['last_name'])}* → {p['dest']} · {fmt_time(p['started_at'])}\n"
              f"{_chat_from(p)} · {p['max_minutes']} min limit{link}",
              key, event="pass_started", pass_id=pid, school=p["school"])


@_chat_safe
def chat_pass_overdue(pid):
    p = db().one(CHAT_PASS_SQL, pid)
    if not p:
        return
    mins = (now() - p["started_at"]) // 60
    eventlog.event("pass_overdue", f"pass over its time limit ({mins} of {p['max_minutes']} min)",
                   logging.WARNING, actor="auto", minutes_out=mins, max_minutes=p["max_minutes"],
                   **pass_log_fields(pid))
    url = chat_config(p["school"])["overdue"]
    if not url:
        return
    chat.send(url,
              f"⚠️ *{short_name(p['first_name'], p['last_name'])}* is overdue: out {mins} min "
              f"(limit {p['max_minutes']}) · {p['dest']}\n{_chat_from(p)} · "
              f"{_period_label(p['school'], p['period_code'])} · left {fmt_time(p['started_at'])}"
              f"{_chat_link(p['school'])}",
              f"hallpass-overdue-{pid}", event="pass_overdue", pass_id=pid, school=p["school"])


@_chat_safe
def chat_pass_closed(pid):
    """Reply in an overdue alert's thread when that student is back."""
    p = db().one(CHAT_PASS_SQL, pid)
    if not p or not p["overdue_alerted"]:
        return
    url = chat_config(p["school"])["overdue"]
    if not url:
        return
    name = short_name(p["first_name"], p["last_name"])
    mins = fmt_mins((p["ended_at"] or now()) - p["started_at"])
    by = p["ended_by"] or ""
    if by == "auto":
        text = f"Pass for *{name}* closed automatically (never marked as back)."
    elif by.startswith("kiosk:"):
        text = f"✅ *{name}* is back after {mins} (checked in at the kiosk)."
    else:
        text = f"✅ *{name}* marked back after {mins} by {_staff_name(by)}."
    chat.send(url, text, f"hallpass-overdue-{pid}", event="pass_back", pass_id=pid, school=p["school"])


def check_overdue():
    """Alert (once) for active passes that have run past their limit today."""
    t = now()
    for r in db().all("SELECT id FROM hallpass.passes WHERE status='active' AND overdue_alerted IS NULL "
                      "AND started_at>=? AND started_at + max_minutes*60 < ?", day_start(), t):
        if db().run("UPDATE hallpass.passes SET overdue_alerted=? WHERE id=? AND overdue_alerted IS NULL",
                    t, r["id"]).rowcount:
            db().commit()
            chat_pass_overdue(r["id"])


def _overdue_watcher():
    while True:
        time.sleep(30)
        try:
            with app.app_context():
                check_overdue()
        except Exception as e:   # noqa: BLE001 - keep the watcher alive
            print(f"Overdue watcher error: {e}", flush=True)


# --------------------------------------------------------------------------
# Staff sign-in (Google) and roles
# --------------------------------------------------------------------------
oauth = OAuth(app)
if GOOGLE_CLIENT_ID:
    oauth.register(
        "google", client_id=GOOGLE_CLIENT_ID, client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"})

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@app.before_request
def _csrf_check():
    if request.method != "POST":
        return
    if request.path.startswith("/device/"):
        # Kiosk calls are JSON with a custom header, which other sites can't send.
        if request.headers.get("X-Hallpass") != "1":
            abort(400)
        return
    sent = request.form.get("csrf", "")
    if not sent or not hmac.compare_digest(sent, session.get("csrf", "")):
        abort(400, "Form expired - go back, reload the page, and try again.")


def find_staff(email):
    return db().one("SELECT * FROM hallpass.staff WHERE email=? AND active=1",
                    (email or "").strip().lower())


def staff_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        email = session.get("staff_email")
        if not email:
            return redirect(url_for("login", next=request.full_path.rstrip("?")))
        me = find_staff(email)
        if not me:   # removed or deactivated: sign out right away
            session.clear()
            flash("Your account no longer has access.", "error")
            return redirect(url_for("login"))
        session["staff_role"] = me["role"]
        g.me = me
        if me["role"] == "viewer" and not getattr(fn, "viewer_ok", False):
            if request.method == "GET" and request.endpoint == "staff_home":
                return redirect(url_for("whos_out"))
            abort(403, "Your Hall Pass account is view-only.")
        return fn(*a, **kw)
    return wrapper


def viewer_ok(fn):
    """Let view-only staff use this page (put it under @staff_required)."""
    fn.viewer_ok = True
    return fn


def admin_required(fn):
    @wraps(fn)
    @staff_required
    def wrapper(*a, **kw):
        if g.me["role"] != "admin":
            abort(403, "This page is for admins.")
        return fn(*a, **kw)
    return wrapper


def _safe_next(nxt):
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else ""


@app.route("/login")
def login():
    nxt = _safe_next(request.args.get("next", ""))
    if nxt:
        session["next"] = nxt
    return render_template("login.html", configured=bool(GOOGLE_CLIENT_ID), domain=STAFF_DOMAIN,
                           dev_login=DEV_LOGIN)


@app.route("/login/google")
def login_google():
    if not GOOGLE_CLIENT_ID:
        abort(403, "Google sign-in isn't configured on the server (GOOGLE_CLIENT_ID).")
    extra = {"prompt": "select_account"}
    if STAFF_DOMAIN:
        extra["hd"] = STAFF_DOMAIN
    return oauth.google.authorize_redirect(base_url() + url_for("auth_callback"), **extra)


@app.route("/auth/callback")
def auth_callback():
    if not GOOGLE_CLIENT_ID:
        abort(403)
    try:
        token = oauth.google.authorize_access_token()
    except OAuthError as e:
        flash(f"Google sign-in didn't complete ({e.error}). Please try again.", "error")
        return redirect(url_for("login"))
    return finish_login(token.get("userinfo") or {})


@app.route("/login/dev", methods=["POST"])
def login_dev():
    if not DEV_LOGIN:
        abort(404)
    email = (request.form.get("email") or "").strip().lower()
    return finish_login({"email": email, "email_verified": True, "hd": email.split("@")[-1],
                         "name": email.split("@")[0]})


_directory = {}
_directory_lock = threading.Lock()


def _directory_session():
    """An authorized session for the Google Admin Directory API (service account with
    domain-wide delegation, acting as GOOGLE_ADMIN_SUBJECT). Tokens refresh automatically."""
    with _directory_lock:
        if "session" not in _directory:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account
            creds = service_account.Credentials.from_service_account_file(
                GOOGLE_SERVICE_ACCOUNT_FILE,
                scopes=["https://www.googleapis.com/auth/admin.directory.user.readonly"],
            ).with_subject(GOOGLE_ADMIN_SUBJECT)
            _directory["session"] = AuthorizedSession(creds)
        return _directory["session"]


def ou_allowed(ou):
    """'/Staff/LLHS' is inside '/Staff'; '/StaffOld' is not."""
    return any(ou == a or ou.startswith(a + "/") for a in STAFF_OUS)


def staff_ou_check(email):
    """(allowed, org unit or error) for an account, from the Google Directory.
    allowed is None when the lookup itself failed."""
    if not STAFF_OUS:
        return True, ""
    try:
        r = _directory_session().get(
            f"https://admin.googleapis.com/admin/directory/v1/users/{email}",
            params={"fields": "orgUnitPath,suspended,archived"}, timeout=10)
        if r.status_code == 404:
            return False, "not in the Google directory"
        r.raise_for_status()
        user = r.json()
    except Exception as e:   # noqa: BLE001 - any failure here means "couldn't check"
        return None, f"directory lookup failed: {type(e).__name__}: {str(e)[:150]}"
    ou = user.get("orgUnitPath", "")
    if user.get("suspended") or user.get("archived"):
        return False, f"{ou} (suspended)"
    return ou_allowed(ou), ou


def finish_login(info):
    email = (info.get("email") or "").strip().lower()
    if not email or not info.get("email_verified"):
        abort(403, "Google didn't confirm an email address for this account.")
    if STAFF_DOMAIN and info.get("hd", "").lower() != STAFF_DOMAIN:
        audit("sign-in refused", f"{email} (wrong domain)", actor=email)
        db().commit()
        abort(403, f"Please sign in with your {STAFF_DOMAIN} account.")
    me = find_staff(email)
    can_view = VIEW_ONLY_STAFF and bool(STAFF_OUS)
    if not me:
        if not can_view or db().scalar("SELECT COUNT(*) FROM hallpass.staff WHERE email=?", email):
            # Not set up, or an admin turned this account off.
            audit("sign-in refused", f"{email} (not on staff list)", actor=email)
            db().commit()
            abort(403, f"{email} isn't set up in Hall Pass. Ask an admin to add you.")
    ok, ou = staff_ou_check(email)
    if not me:
        if not ok:
            audit("sign-in refused", f"{email} (not on staff list; org unit {ou or 'unknown'})", actor=email)
            db().commit()
            if ok is None:
                abort(503, "Hall Pass couldn't confirm your account with Google. Try again in a minute.")
            abort(403, "Hall Pass is only for staff accounts.")
        # Staff in an allowed org unit: let them in as view-only.
        db().run("INSERT INTO hallpass.staff(email,name,role,source,added,added_by) "
                 "VALUES(?,?,'viewer','auto',?,'google')",
                 email, (info.get("name") or "")[:100] or None, now())
        audit("view-only staff added", f"{email} ({ou})", actor=email)
        me = find_staff(email)
    elif ok is None:
        # Couldn't reach Google: let admins in (so someone can always sign in), not teachers.
        audit("sign-in OU check failed", f"{email}: {ou}", actor=email)
        db().commit()
        if me["role"] != "admin":
            abort(503, "Hall Pass couldn't confirm your account with Google. Try again in a minute.")
    elif not ok:
        audit("sign-in refused", f"{email} (org unit {ou or 'unknown'})", actor=email)
        db().commit()
        abort(403, "Hall Pass is only for staff accounts.")
    nxt = session.get("next", "")
    session.clear()
    session.permanent = True
    session.update(staff_email=email, staff_name=info.get("name") or me["name"] or email,
                   staff_role=me["role"])
    db().run("UPDATE hallpass.staff SET last_login=?, name=COALESCE(name, ?) WHERE email=?",
             now(), (info.get("name") or "")[:100] or None, email)
    audit("signed in", f"{email}" + (f" ({ou})" if ou and ok else ""))
    db().commit()
    return redirect(_safe_next(nxt) or url_for("whos_out" if me["role"] == "viewer" else "staff_home"))


@app.route("/logout", methods=["POST"])
def logout():
    if session.get("staff_email"):
        log_event("signed_out", "signed out", category="signin")
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    if request.cookies.get("device"):
        return redirect(url_for("device"))
    return redirect(url_for("staff_home"))


@app.route("/health")
def health():
    db().scalar("SELECT 1")
    return "ok"


# --------------------------------------------------------------------------
# Kiosk device: pairing, roster, starting and ending passes
# --------------------------------------------------------------------------
def current_device():
    token = request.cookies.get("device")
    if not token:
        return None
    return db().one("SELECT d.*, r.name AS room_name FROM hallpass.devices d "
                    "LEFT JOIN hallpass.rooms r ON r.id=d.room_id "
                    "WHERE d.token_hash=? AND d.revoked=0", sha(token))


def new_pair_code():
    for _ in range(20):
        code = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(6))
        if not db().scalar("SELECT COUNT(*) FROM hallpass.devices WHERE pair_code=?", code):
            return code
    raise RuntimeError("couldn't find a free pairing code")


def refresh_pair_code(dev):
    if dev["room_id"] or (dev["pair_code"] and (dev["pair_expires"] or 0) > now()):
        return dev
    dev["pair_code"], dev["pair_expires"] = new_pair_code(), now() + PAIR_CODE_MINUTES * 60
    db().run("UPDATE hallpass.devices SET pair_code=?, pair_expires=? WHERE id=?",
             dev["pair_code"], dev["pair_expires"], dev["id"])
    db().commit()
    return dev


@app.route("/kiosk-client/install.sh")
def kiosk_client_script():
    """Setup script that turns a Raspberry Pi / Debian / Ubuntu box into a kiosk (no secrets)."""
    with open(os.path.join(BASE_DIR, "kiosk-client", "install.sh")) as f:
        body = f.read()
    return Response(body, mimetype="text/plain",
                    headers={"Content-Disposition": 'inline; filename="install.sh"'})


@app.route("/device")
def device():
    dev = current_device()
    resp = None
    if not dev:
        token = secrets.token_urlsafe(32)
        db().run("INSERT INTO hallpass.devices(token_hash,label,created,last_seen) VALUES(?,?,?,?)",
                 sha(token), (request.headers.get("User-Agent") or "")[:200], now(), now())
        db().commit()
        log_event("kiosk_new", "new kiosk screen (waiting to be paired)",
                  user_agent=(request.headers.get("User-Agent") or "")[:200])
        resp = redirect(url_for("device"))
        set_long_cookie(resp, "device", token)
        return resp
    return render_template("device.html")


_photo_ok = {}   # device id -> {sid: until}: students who proved their ID there (any room)
_photo_lock = threading.Lock()


def photo_versions(sids, setting="kiosk_photos"):
    """{sid: short version} for students with an Aeries picture (empty if that setting is off)."""
    sids = [s for s in sids if s]
    if not sids or int_setting(setting) != 1:
        return {}
    out = {}
    for i in range(0, len(sids), 500):
        chunk = sids[i:i + 500]
        for r in db().all(f"SELECT st.sid, ph.version FROM hallpass.students st "
                          f"JOIN hallpass.student_photos ph ON ph.stu_id=st.stu_id "
                          f"WHERE st.sid IN ({','.join('?' * len(chunk))})", *chunk):
            out[r["sid"]] = sha(r["version"])[:10]
    return out


def _allow_photo(dev_id, sid):
    with _photo_lock:
        t = now()
        mine = {k: v for k, v in _photo_ok.get(dev_id, {}).items() if v > t}
        mine[sid] = t + 300
        _photo_ok[dev_id] = mine


def _kiosk_may_see(dev, sid):
    """A kiosk sees pictures of its room's students, students out from its room, and students who
    just proved their ID on it."""
    if _photo_ok.get(dev["id"], {}).get(sid, 0) > now():
        return True
    return bool(db().scalar(
        "SELECT COUNT(*) FROM hallpass.enrollments e JOIN hallpass.sections s ON s.id=e.section_id "
        "WHERE e.sid=? AND s.active=1 AND COALESCE(s.room_override_id, s.room_id)=?", sid, dev["room_id"])
        or db().scalar("SELECT COUNT(*) FROM hallpass.passes WHERE sid=? AND origin_room_id=? "
                       "AND status IN ('pending','active')", sid, dev["room_id"]))


@app.route("/device/photo/<int:sid>")
def device_photo(sid):
    dev = current_device()
    if not dev or not dev["room_id"] or int_setting("kiosk_photos") != 1 or not _kiosk_may_see(dev, sid):
        abort(404)
    return _photo_response(sid)


@app.route("/photo/<int:sid>")
@staff_required
@viewer_ok
def staff_photo(sid):
    """For Who's out: a student who is out (or waiting) right now; admins can see any student."""
    if int_setting("staff_photos") != 1:
        abort(404)
    if g.me["role"] != "admin" and not db().scalar(
            "SELECT COUNT(*) FROM hallpass.passes WHERE sid=? AND status IN ('pending','active')", sid):
        abort(404)
    return _photo_response(sid)


def _photo_response(sid):
    ph = db().one("SELECT ph.photo, ph.content_type FROM hallpass.student_photos ph "
                  "JOIN hallpass.students st ON st.stu_id=ph.stu_id WHERE st.sid=?", sid)
    if not ph:
        abort(404)
    resp = Response(bytes(ph["photo"]), mimetype=ph["content_type"])
    resp.headers["Cache-Control"] = "private, max-age=86400"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def _stu_out(p, photos=None):
    return {"pass_id": p["id"], "sid": p["sid"], "photo": (photos or {}).get(p["sid"]),
            "name": short_name(p["first_name"], p["last_name"]),
            "dest": p["dest"], "status": p["status"], "minutes": p["out_secs"] // 60,
            "overdue": p["overdue"], "since": fmt_time(p["started_at"] or p["requested_at"])}


@app.route("/device/state")
def device_state():
    dev = current_device()
    if not dev:
        return jsonify(error="not a device"), 403
    db().run("UPDATE hallpass.devices SET last_seen=? WHERE id=?", now(), dev["id"])
    db().commit()
    if not dev["room_id"]:
        dev = refresh_pair_code(dev)
        url = f"{base_url()}/pair/{dev['pair_code']}"
        return jsonify(paired=False, code=dev["pair_code"], url=url,
                       svg=qr_svg(url, scale=10, fluid=True))
    cleanup_passes()
    room = db().one("SELECT * FROM hallpass.rooms WHERE id=?", dev["room_id"])
    c = room_clock(room)
    secs = current_sections(room_id=room["id"])
    names = roster([s["id"] for s in secs])
    # Use the full last name where two students would show the same short name.
    counts = {}
    for s in names:
        k = short_name(s["first_name"], s["last_name"])
        counts[k] = counts.get(k, 0) + 1
    dests = db().all("SELECT * FROM hallpass.destinations WHERE active=1 ORDER BY sort, name")
    busy = dest_busy(room["school"])
    teacher = room_teacher(room["id"], [s["id"] for s in secs])
    out = open_passes("p.origin_room_id=?", room["id"])
    photos = photo_versions([s["sid"] for s in names] + [p["sid"] for p in out])
    return jsonify(
        paired=True, build=BUILD_ID, room=room["name"], teacher=teacher, camera=int_setting("camera_scan") == 1,
        period=c["period"]["label"] if c["period"] else None,
        period_ends=hhmm(c["period"]["end_min"]) if c["period"] and c["period"]["end_min"] else None,
        demo=bool(room["demo_period"]),
        course=", ".join(sorted({s["course"] for s in secs if s["course"]})),
        open=c["open"], status=c["status"],
        needs_approval=bool(room["requires_approval"]),
        room_full=bool(room["max_out"]) and len(out) >= room["max_out"],
        roster=[{"sid": s["sid"], "photo": photos.get(s["sid"]), "name": (short_name(s["first_name"], s["last_name"])
                 if counts[short_name(s["first_name"], s["last_name"])] == 1
                 else f"{s['first_name']} {s['last_name']}")} for s in names],
        destinations=[{"id": d["id"], "name": d["name"], "approval": bool(d["needs_approval"]),
                       "full": bool(d["max_out"]) and busy.get(d["id"], 0) >= d["max_out"]}
                      for d in dests],
        out=[_stu_out(p, photos) for p in out])


def room_teacher(room_id, section_ids):
    """Who to show on the kiosk: the teacher(s) of the class meeting now, else the teacher
    with the most classes in the room."""
    if section_ids:
        names = [r["n"] for r in db().all(
            f"SELECT DISTINCT COALESCE(st.name, st.email) AS n FROM hallpass.section_teachers t "
            f"JOIN hallpass.staff st ON st.email=t.staff_email "
            f"WHERE t.section_id IN ({','.join('?' * len(section_ids))}) ORDER BY 1", *section_ids)]
        if names:
            return " & ".join(names)
    return db().scalar(
        "SELECT TOP 1 COALESCE(st.name, st.email) FROM hallpass.sections s "
        "JOIN hallpass.section_teachers t ON t.section_id=s.id "
        "JOIN hallpass.staff st ON st.email=t.staff_email "
        "WHERE s.active=1 AND COALESCE(s.room_override_id, s.room_id)=? "
        "GROUP BY COALESCE(st.name, st.email) ORDER BY COUNT(*) DESC, 1", room_id)


_id_fails = {}   # device id -> list of failure times
_id_lock = threading.Lock()


def _id_locked(dev_id):
    with _id_lock:
        fails = [t for t in _id_fails.get(dev_id, []) if t > now() - ID_FAIL_WINDOW]
        _id_fails[dev_id] = fails
        return len(fails) >= ID_FAIL_LIMIT and fails[-1] > now() - ID_LOCK_SECONDS


def _id_failed(dev_id):
    with _id_lock:
        _id_fails.setdefault(dev_id, []).append(now())
    return _id_locked(dev_id)


def _norm_id(s):
    return re.sub(r"\s+", "", str(s or ""))[:20]


def _device_or_403():
    dev = current_device()
    if not dev or not dev["room_id"]:
        abort(403)
    return dev


def _check_student_id(dev, stu_id, sid=None):
    """The student whose ID was typed/scanned (matching the tapped name, if given), or an error."""
    if _id_locked(dev["id"]):
        return None, "Too many wrong IDs. Wait a minute and try again."
    stu_id = _norm_id(stu_id)
    stu = db().one("SELECT * FROM hallpass.students WHERE stu_id=? AND active=1", stu_id) if stu_id else None
    if not stu or (sid is not None and stu["sid"] != sid):
        locked = _id_failed(dev["id"])
        tapped = db().one("SELECT * FROM hallpass.students WHERE sid=?", sid) if sid is not None else None
        log_event("student_id_rejected", "wrong student ID at kiosk", logging.WARNING,
                  actor=f"kiosk:{dev['id']}", room=dev.get("room_name"), typed_id=stu_id or None,
                  **{"tapped_" + k: v for k, v in eventlog.student_fields(tapped).items()})
        if locked:
            log_event("kiosk_id_locked", f"kiosk paused ID entry after {ID_FAIL_LIMIT} wrong IDs",
                      logging.WARNING, actor=f"kiosk:{dev['id']}", room=dev.get("room_name"))
        return None, "That ID doesn't match. Try again, or ask your teacher."
    return stu, None


@app.route("/device/scan", methods=["POST"])
def device_scan():
    """A student ID typed or scanned on the main screen: end their pass, or start one."""
    dev = _device_or_403()
    data = request.get_json(silent=True) or {}
    stu, err = _check_student_id(dev, data.get("stu_id"))
    if err:
        return jsonify(ok=False, error=err)
    p = db().one("SELECT * FROM hallpass.passes WHERE sid=? AND status IN ('pending','active')",
                 stu["sid"])
    if p and p["origin_room_id"] == dev["room_id"]:
        end_pass(p, f"kiosk:{dev['id']}", "ended" if p["status"] == "active" else "cancelled")
        db().commit()
        return jsonify(ok=True, action="returned", name=stu["first_name"])
    if p:
        log_event("pass_refused", "pass refused at kiosk", actor=f"kiosk:{dev['id']}", room=dev.get("room_name"),
                  reason="already has a pass open from another room", **eventlog.student_fields(stu))
        return jsonify(ok=False, error=f"{stu['first_name']}, you have a pass open from another room.")
    _allow_photo(dev["id"], stu["sid"])
    return jsonify(ok=True, action="choose", sid=stu["sid"], name=stu["first_name"],
                   photo=photo_versions([stu["sid"]]).get(stu["sid"]))


@app.route("/device/pass", methods=["POST"])
def device_pass():
    dev = _device_or_403()
    data = request.get_json(silent=True) or {}
    try:
        sid = int(data["sid"]) if data.get("sid") is not None else None
        dest_id = int(data.get("destination_id"))
    except (TypeError, ValueError, KeyError):
        return jsonify(ok=False, error="Pick where you're going."), 400
    stu, err = _check_student_id(dev, data.get("stu_id"), sid)
    if err:
        return jsonify(ok=False, error=err, retry_id=True)
    room = db().one("SELECT * FROM hallpass.rooms WHERE id=?", dev["room_id"])
    dest = db().one("SELECT * FROM hallpass.destinations WHERE id=? AND active=1", dest_id)
    if not dest:
        return jsonify(ok=False, error="Pick where you're going."), 400
    problems = pass_check(stu, room, dest)
    if problems:
        log_event("pass_refused", "pass refused at kiosk", actor=f"kiosk:{dev['id']}", room=room["name"],
                  school=room["school"], destination=dest["name"], reason=" ".join(problems),
                  **eventlog.student_fields(stu))
        return jsonify(ok=False, error=" ".join(problems))
    pid = start_pass(stu, room, dest, f"kiosk:{dev['id']}")
    db().commit()
    status = db().scalar("SELECT status FROM hallpass.passes WHERE id=?", pid)
    return jsonify(ok=True, status=status, name=stu["first_name"], dest=dest["name"],
                   minutes=dest["max_minutes"])


@app.route("/device/return", methods=["POST"])
def device_return():
    dev = _device_or_403()
    data = request.get_json(silent=True) or {}
    try:
        pass_id = int(data.get("pass_id"))
    except (TypeError, ValueError):
        abort(400)
    p = db().one("SELECT * FROM hallpass.passes WHERE id=? AND origin_room_id=? "
                 "AND status IN ('pending','active')", pass_id, dev["room_id"])
    if not p:
        return jsonify(ok=False, error="That pass is already closed.")
    stu, err = _check_student_id(dev, data.get("stu_id"), p["sid"])
    if err:
        return jsonify(ok=False, error=err, retry_id=True)
    end_pass(p, f"kiosk:{dev['id']}", "ended" if p["status"] == "active" else "cancelled")
    db().commit()
    return jsonify(ok=True, name=stu["first_name"])


@app.route("/pair/<code>", methods=["GET", "POST"])
@admin_required
def pair(code):
    code = code.strip().upper()
    dev = db().one("SELECT * FROM hallpass.devices WHERE pair_code=? AND revoked=0 "
                   "AND room_id IS NULL AND pair_expires>?", code, now())
    if not dev:
        flash("That pairing code isn't valid any more. Check the code on the screen.", "error")
        return redirect(url_for("admin_devices"))
    if request.method == "POST":
        room = db().one("SELECT * FROM hallpass.rooms WHERE id=? AND active=1",
                        request.form.get("room_id", type=int))
        if not room:
            flash("Pick a room.", "error")
        else:
            db().run("UPDATE hallpass.devices SET room_id=?, pair_code=NULL, pair_expires=NULL, "
                     "paired_at=?, paired_by=? WHERE id=?", room["id"], now(), g.me["email"], dev["id"])
            audit("device paired", f"device {dev['id']} -> {room['name']}")
            db().commit()
            flash(f"Paired. The screen will switch to {room['name']} in a few seconds.", "ok")
            return redirect(url_for("admin_devices"))
    groups = {}
    for r in db().all("SELECT * FROM hallpass.rooms WHERE active=1 ORDER BY school, name"):
        groups.setdefault(r["school"] or "", []).append(r)
    return render_template("pair.html", dev=dev, groups=groups, code=code)


# --------------------------------------------------------------------------
# Staff: dashboard, who's out, approve / deny / end / create passes
# --------------------------------------------------------------------------
def my_room_ids(email):
    """Rooms where this teacher has any active section."""
    return [r["rid"] for r in db().all(
        "SELECT DISTINCT COALESCE(s.room_override_id, s.room_id) AS rid FROM hallpass.sections s "
        "JOIN hallpass.section_teachers t ON t.section_id=s.id "
        "WHERE t.staff_email=? AND s.active=1 AND COALESCE(s.room_override_id, s.room_id) IS NOT NULL",
        email)]


def can_manage(p):
    if g.me["role"] == "admin":
        return True
    if p["section_id"] and db().scalar(
            "SELECT COUNT(*) FROM hallpass.section_teachers WHERE section_id=? AND staff_email=?",
            p["section_id"], g.me["email"]):
        return True
    return p["origin_room_id"] in my_room_ids(g.me["email"])


def _visible_passes():
    """Open passes this staff member looks after (all of them for admins)."""
    if g.me["role"] == "admin":
        return open_passes()
    rooms = my_room_ids(g.me["email"])
    if not rooms:
        return []
    return open_passes(f"p.origin_room_id IN ({','.join('?' * len(rooms))})", *rooms)


def _staff_context():
    cleanup_passes()
    sch = home_school(g.me["email"])
    c = clock_now(sch) if sch or not schools() else None
    secs = current_sections(teacher=g.me["email"])
    passes = _visible_passes()
    return dict(clock=c, sections=secs, pending=[p for p in passes if p["status"] == "pending"],
                out=[p for p in passes if p["status"] == "active"])


@app.route("/staff")
@staff_required
def staff_home():
    ctx = _staff_context()
    rooms_now = {}
    for s in ctx["sections"]:
        rooms_now.setdefault(s["eff_room"], []).append(s)
    students = roster([s["id"] for s in ctx["sections"]])
    dests = db().all("SELECT * FROM hallpass.destinations WHERE active=1 ORDER BY sort, name")
    rooms = (db().all("SELECT * FROM hallpass.rooms WHERE active=1 ORDER BY school, name")
             if g.me["role"] == "admin" else
             db().all(f"SELECT * FROM hallpass.rooms WHERE id IN "
                      f"({','.join(str(int(r)) for r in my_room_ids(g.me['email'])) or 'NULL'}) "
                      f"ORDER BY school, name"))
    today = db().all(
        "SELECT TOP 100 p.*, st.first_name, st.last_name, d.name AS dest, r.name AS room "
        "FROM hallpass.passes p JOIN hallpass.students st ON st.sid=p.sid "
        "JOIN hallpass.destinations d ON d.id=p.destination_id "
        "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id "
        "WHERE p.requested_at>=? AND p.status NOT IN ('pending','active')" +
        ("" if g.me["role"] == "admin" else
         f" AND (p.created_by=? OR p.origin_room_id IN "
         f"({','.join(str(int(r)) for r in my_room_ids(g.me['email'])) or 'NULL'}))") +
        " ORDER BY p.requested_at DESC", day_start(),
        *([] if g.me["role"] == "admin" else [g.me["email"]]))
    current_room = next(iter(rooms_now), None)
    return render_template("staff_home.html", students=students, dests=dests, rooms=rooms,
                           today=today, current_room=current_room, **ctx)


@app.route("/staff/live")
@staff_required
def staff_live():
    return render_template("_staff_live.html", **_staff_context())


@app.route("/staff/pass/<int:pid>", methods=["POST"])
@staff_required
def staff_pass_action(pid):
    p = db().one("SELECT * FROM hallpass.passes WHERE id=?", pid)
    if not p or not can_manage(p):
        abort(404)
    op = request.form.get("op")
    me = g.me["email"]
    if op == "approve" and p["status"] == "pending":
        db().run("UPDATE hallpass.passes SET status='active', started_at=?, approved_by=? "
                 "WHERE id=? AND status='pending'", now(), me, pid)
        audit("pass approved", f"pass {pid}", forward=False)
        log_event("pass_approved", "pass approved by staff", **pass_log_fields(pid))
        chat_pass_started(pid)
    elif op == "deny" and p["status"] == "pending":
        end_pass(p, me, "denied")
        audit("pass denied", f"pass {pid}", forward=False)
    elif op == "end" and p["status"] in ("pending", "active"):
        end_pass(p, me, "ended" if p["status"] == "active" else "cancelled")
        audit("pass ended by staff", f"pass {pid}", forward=False)
    db().commit()
    return redirect(_safe_next(request.form.get("next")) or url_for("staff_home"))


@app.route("/staff/pass/new", methods=["POST"])
@staff_required
def staff_pass_new():
    f = request.form
    stu = None
    if f.get("sid"):
        stu = db().one("SELECT * FROM hallpass.students WHERE sid=? AND active=1", f.get("sid", type=int))
    elif f.get("stu_id"):
        stu = db().one("SELECT * FROM hallpass.students WHERE stu_id=? AND active=1", _norm_id(f["stu_id"]))
    dest = db().one("SELECT * FROM hallpass.destinations WHERE id=? AND active=1",
                    f.get("destination_id", type=int))
    room = db().one("SELECT * FROM hallpass.rooms WHERE id=?", f.get("room_id", type=int)) \
        if f.get("room_id") else None
    if room and g.me["role"] != "admin" and room["id"] not in my_room_ids(g.me["email"]):
        room = None
    if not stu or not dest:
        flash("Pick a student and a destination.", "error")
        return redirect(url_for("staff_home"))
    problems = pass_check(stu, room, dest, staff=True)
    already_out = problems and "already has a pass" in problems[0]
    if problems and (already_out or not f.get("force")):
        flash(" ".join(problems) + ("" if already_out else
              " To create it anyway, tick “Override” and try again."), "error")
        return redirect(url_for("staff_home"))
    start_pass(stu, room, dest, g.me["email"], staff=True, note=f.get("note"), override=bool(problems))
    audit("pass created by staff", f"{stu['first_name']} {stu['last_name']} -> {dest['name']}"
          + (" (override)" if problems else ""), forward=False)
    db().commit()
    flash(f"Pass started: {stu['first_name']} {stu['last_name']} to {dest['name']}.", "ok")
    return redirect(url_for("staff_home"))


@app.route("/out")
@staff_required
@viewer_ok
def whos_out():
    cleanup_passes()
    if "school" in request.args:   # remembered, so supervisors land on their school
        session["out_school"] = request.args["school"] if request.args["school"] in schools() else ""
    sch = session.get("out_school", "")
    passes = open_passes("COALESCE(r.school, st.school)=?", sch) if sch else open_passes()
    groups = {}
    for p in passes:
        groups.setdefault(p["dest"], []).append(p)
    photos = photo_versions([p["sid"] for p in passes], "staff_photos")
    return render_template("out.html", groups=groups, total=len(passes), school=sch, photos=photos,
                           show_photos=int_setting("staff_photos") == 1,
                           schools_list=list(schools()), generated=now())


# --------------------------------------------------------------------------
# Admin: overview
# --------------------------------------------------------------------------
@app.route("/admin")
@admin_required
def admin_home():
    cleanup_passes()
    t0 = day_start()
    stats = db().one(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN status='denied' THEN 1 ELSE 0 END) AS denied, "
        "AVG(CASE WHEN status='ended' AND ended_by<>'auto' THEN (ended_at-started_at)/60.0 END) AS avg_min "
        "FROM hallpass.passes WHERE requested_at>=?", t0)
    devices = db().all("SELECT d.*, r.name AS room FROM hallpass.devices d "
                       "JOIN hallpass.rooms r ON r.id=d.room_id WHERE d.revoked=0 "
                       "ORDER BY r.name")
    offline = [d for d in devices if (d["last_seen"] or 0) < now() - 120]
    top = db().all(
        "SELECT TOP 10 st.sid, st.first_name, st.last_name, st.grade, COUNT(*) AS n "
        "FROM hallpass.passes p JOIN hallpass.students st ON st.sid=p.sid "
        "WHERE p.requested_at>=? AND p.status IN ('active','ended') "
        "GROUP BY st.sid, st.first_name, st.last_name, st.grade ORDER BY COUNT(*) DESC",
        t0 - 6 * 86400)
    setup = {
        "rooms": db().scalar("SELECT COUNT(*) FROM hallpass.rooms WHERE active=1"),
        "schedules": db().scalar("SELECT COUNT(*) FROM hallpass.bell_schedules"),
        "default": db().scalar("SELECT COUNT(*) FROM hallpass.bell_schedules WHERE days IS NOT NULL "
                               "AND days<>''"),
        "destinations": db().scalar("SELECT COUNT(*) FROM hallpass.destinations WHERE active=1"),
        "students": db().scalar("SELECT COUNT(*) FROM hallpass.students WHERE active=1"),
        "sections": db().scalar("SELECT COUNT(*) FROM hallpass.sections WHERE active=1"),
    }
    return render_template("admin_home.html", stats=stats, devices=devices, offline=offline,
                           top=top, setup=setup, out=open_passes(),
                           clocks=[clock_now(code) for code in schools()] or [clock_now()])


# --------------------------------------------------------------------------
# Admin: rooms and devices
# --------------------------------------------------------------------------
@app.route("/admin/rooms", methods=["GET", "POST"])
@admin_required
def admin_rooms():
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        if op == "add":
            name = (f.get("name") or "").strip()[:60]
            if not name:
                flash("Give the room a name.", "error")
            else:
                db().run("INSERT INTO hallpass.rooms(name,school,created) VALUES(?,?,?)",
                         name, (f.get("school") or "").strip()[:10] or None, now())
                audit("room added", name)
                flash(f"Added {name}.", "ok")
        elif op == "save":
            rid = f.get("room_id", type=int)
            name = (f.get("name") or "").strip()[:60]
            if name:
                db().run("UPDATE hallpass.rooms SET name=?, requires_approval=?, max_out=?, active=? "
                         "WHERE id=?", name, 1 if f.get("requires_approval") else 0,
                         max(0, f.get("max_out", type=int) or 0), 1 if f.get("active") else 0, rid)
                audit("room changed", name)
                flash(f"Saved {name}.", "ok")
        db().commit()
        return redirect(url_for("admin_rooms", show=request.args.get("show", ""),
                                school=request.args.get("school", "")))
    show_all = request.args.get("show") == "all"
    school = request.args.get("school")
    if school is None:
        school = next(iter(schools()), "")
    where, args = [], []
    if not show_all:
        where.append("r.active=1")
    if school == "none":
        where.append("r.school IS NULL")
    elif school:
        where.append("r.school=?")
        args.append(school)
    rooms = db().all(
        "SELECT r.*, (SELECT COUNT(*) FROM hallpass.devices d WHERE d.room_id=r.id AND d.revoked=0) AS devices, "
        "(SELECT COUNT(*) FROM hallpass.sections s WHERE s.active=1 AND "
        " COALESCE(s.room_override_id, s.room_id)=r.id) AS sections "
        "FROM hallpass.rooms r" + (" WHERE " + " AND ".join(where) if where else "") +
        " ORDER BY r.school, r.name", *args)
    return render_template("admin_rooms.html", rooms=rooms, show_all=show_all, school=school,
                           school_list=schools())


@app.route("/admin/rooms/<int:rid>", methods=["GET", "POST"])
@admin_required
def admin_room(rid):
    room = db().one("SELECT * FROM hallpass.rooms WHERE id=?", rid) or abort(404)
    if request.method == "POST" and request.form.get("op") == "demo":
        code = (request.form.get("demo_period") or "").strip()[:10] or None
        db().run("UPDATE hallpass.rooms SET demo_period=? WHERE id=?", code, rid)
        audit("room demo " + ("on" if code else "off"), f"{room['name']}" + (f" -> {code}" if code else ""))
        db().commit()
        flash(f"{room['name']} is now a demo room: its kiosk always acts as {code}." if code
              else f"{room['name']} follows the bell schedule again.", "ok")
        return redirect(url_for("admin_room", rid=rid))
    sections = db().all(
        "SELECT s.*, (SELECT COUNT(*) FROM hallpass.enrollments e WHERE e.section_id=s.id) AS students, "
        "(SELECT STRING_AGG(COALESCE(st.name, st.email), ', ') FROM hallpass.section_teachers t "
        " JOIN hallpass.staff st ON st.email=t.staff_email WHERE t.section_id=s.id) AS teachers "
        "FROM hallpass.sections s WHERE s.active=1 AND COALESCE(s.room_override_id, s.room_id)=? "
        "ORDER BY s.period_code", rid)
    devices = db().all("SELECT * FROM hallpass.devices WHERE room_id=? AND revoked=0", rid)
    return render_template("admin_room.html", room=room, sections=sections, devices=devices)


@app.route("/admin/devices", methods=["GET", "POST"])
@admin_required
def admin_devices():
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        if op == "code":
            code = re.sub(r"[^A-Za-z0-9]", "", f.get("code") or "").upper()
            return redirect(url_for("pair", code=code or "-"))
        dev = db().one("SELECT * FROM hallpass.devices WHERE id=? AND revoked=0",
                       f.get("device_id", type=int))
        if dev and op == "unpair":
            db().run("UPDATE hallpass.devices SET room_id=NULL, pair_code=NULL, pair_expires=NULL "
                     "WHERE id=?", dev["id"])
            audit("device unpaired", f"device {dev['id']}")
            flash("Unpaired. The screen will show a new pairing code.", "ok")
        elif dev and op == "remove":
            db().run("UPDATE hallpass.devices SET revoked=1, room_id=NULL, pair_code=NULL WHERE id=?",
                     dev["id"])
            audit("device removed", f"device {dev['id']}")
            flash("Removed. If that screen is still on, it will start over as a new device.", "ok")
        db().commit()
        return redirect(url_for("admin_devices"))
    # Unpaired screens that haven't checked in for a day are just clutter.
    db().run("UPDATE hallpass.devices SET revoked=1, pair_code=NULL WHERE room_id IS NULL "
             "AND revoked=0 AND COALESCE(last_seen, created)<?", now() - 86400)
    db().commit()
    devices = db().all("SELECT d.*, r.name AS room FROM hallpass.devices d "
                       "LEFT JOIN hallpass.rooms r ON r.id=d.room_id WHERE d.revoked=0 "
                       "ORDER BY CASE WHEN d.room_id IS NULL THEN 0 ELSE 1 END, r.name")
    return render_template("admin_devices.html", devices=devices, device_url=base_url() + "/device",
                           install_cmd=f"curl -fsSL {base_url()}/kiosk-client/install.sh | "
                                       f"sudo bash -s -- {base_url()}")


# --------------------------------------------------------------------------
# Admin: bell schedules and calendar
# --------------------------------------------------------------------------
def _school_arg(value):
    """A school code from a form/query ('' or 'all' = the shared, all-schools schedules)."""
    value = (value or "").strip()
    return value if value in schools() else None


def _coverage(school):
    """For a school: per weekday Mon-Fri, the default schedule names (to spot gaps and clashes)."""
    rows = db().all("SELECT id, name, days FROM hallpass.bell_schedules WHERE "
                    + ("school=?" if school else "school IS NULL") + " ORDER BY id",
                    *([school] if school else []))
    cov = []
    for i, letter in enumerate(DAY_LETTERS[:5]):
        names = [r["name"] for r in rows if letter in (r["days"] or "")]
        cov.append({"day": DAY_NAMES[i], "names": names})
    return cov


@app.route("/admin/schedules", methods=["GET", "POST"])
@admin_required
def admin_schedules():
    school = _school_arg(request.values.get("school"))
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        sid = f.get("schedule_id", type=int)
        if sid and not db().scalar("SELECT COUNT(*) FROM hallpass.bell_schedules WHERE id=? AND "
                                   + ("school=?" if school else "school IS NULL"),
                                   sid, *([school] if school else [])):
            abort(404)
        if sid and op != "add_schedule" and db().scalar(
                "SELECT aeries_key FROM hallpass.bell_schedules WHERE id=?", sid) is not None:
            flash("That schedule comes from Aeries and is rebuilt every night, so change it in Aeries. "
                  "To run something different on a day, add your own schedule (you can copy this one) "
                  "and pick it on the Calendar.", "error")
            return redirect(url_for("admin_schedules", school=school or "", s=sid))
        if op == "add_schedule":
            name = (f.get("name") or "").strip()[:60]
            if name:
                new_id = db().insert("INSERT INTO hallpass.bell_schedules(name,school) "
                                     "OUTPUT INSERTED.id VALUES(?,?)", name, school)
                copy = f.get("copy_from", type=int)
                if copy:
                    db().run("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) "
                             "SELECT ?, code, label, start_min, end_min FROM hallpass.periods "
                             "WHERE schedule_id=?", new_id, copy)
                audit("bell schedule added", f"{school_name(school) or 'all schools'}: {name}")
                sid = new_id
        elif op == "days":
            days = "".join(ch for ch in DAY_LETTERS if f.get("day_" + ch))
            clash = db().all("SELECT name, days FROM hallpass.bell_schedules WHERE id<>? AND "
                             + ("school=?" if school else "school IS NULL"),
                             sid, *([school] if school else []))
            taken = sorted({DAY_NAMES[DAY_LETTERS.index(ch)] for r in clash for ch in (r["days"] or "")
                            if ch in days}, key=lambda d: DAY_NAMES.index(d))
            if taken:
                flash(f"Another schedule is already the default on {', '.join(taken)}. "
                      "Untick it there first.", "error")
            else:
                db().run("UPDATE hallpass.bell_schedules SET days=? WHERE id=?", days or None, sid)
                audit("bell schedule days", f"{sid}: {days or 'none'}")
        elif op == "rename":
            name = (f.get("name") or "").strip()[:60]
            if name:
                db().run("UPDATE hallpass.bell_schedules SET name=? WHERE id=?", name, sid)
        elif op == "delete_schedule":
            if db().scalar("SELECT COUNT(*) FROM hallpass.calendar WHERE schedule_id=?", sid):
                flash("That schedule is used on the calendar. Change those days first.", "error")
            else:
                db().run("DELETE FROM hallpass.bell_schedules WHERE id=?", sid)
                audit("bell schedule deleted", str(sid))
                sid = None
        elif op == "add_period":
            start, end = parse_hhmm(f.get("start")), parse_hhmm(f.get("end"))
            code, label = (f.get("code") or "").strip()[:10], (f.get("label") or "").strip()[:40]
            if not code or start is None or end is None or end <= start:
                flash("A period needs a code (matching Aeries), a start, and a later end time.", "error")
            else:
                db().run("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) "
                         "VALUES(?,?,?,?,?)", sid, code, label or code, start, end)
        elif op == "save_periods":
            # Edit every period's times at once (e.g. fixing a schedule copied from another day).
            for p in db().all("SELECT * FROM hallpass.periods WHERE schedule_id=?", sid):
                start = parse_hhmm(f.get(f"start_{p['id']}"))
                end = parse_hhmm(f.get(f"end_{p['id']}"))
                if start is not None and end is not None and end > start:
                    db().run("UPDATE hallpass.periods SET start_min=?, end_min=? WHERE id=?",
                             start, end, p["id"])
                else:
                    flash(f"{p['label']}: the end must be after the start. Not changed.", "error")
            audit("bell schedule times", str(sid))
            flash("Times saved.", "ok")
        elif op == "delete_period":
            db().run("DELETE FROM hallpass.periods WHERE id=? AND schedule_id=?",
                     f.get("period_id", type=int), sid)
        db().commit()
        return redirect(url_for("admin_schedules", school=school or "", s=sid or ""))
    where = "school=?" if school else "school IS NULL"
    args = [school] if school else []
    schedules = db().all(f"SELECT * FROM hallpass.bell_schedules WHERE {where} "
                         f"ORDER BY CASE WHEN aeries_key IS NULL THEN 1 ELSE 0 END, aeries_key, name", *args)
    sel = request.args.get("s", type=int)
    if sel not in {x["id"] for x in schedules}:
        sel = schedules[0]["id"] if schedules else None
    periods = db().all("SELECT * FROM hallpass.periods WHERE schedule_id=? ORDER BY start_min", sel) \
        if sel else []
    codes = [r["period_code"] for r in db().all(
        "SELECT DISTINCT s.period_code FROM hallpass.sections s "
        "LEFT JOIN hallpass.rooms r ON r.id=COALESCE(s.room_override_id, s.room_id) WHERE s.active=1"
        + (" AND COALESCE(s.school, r.school)=?" if school else "") + " ORDER BY s.period_code", *args)]
    copyable = db().all("SELECT id, name, school FROM hallpass.bell_schedules ORDER BY school, name")
    first, last = aeries_calendar_range(school) if school else (None, None)
    aeries_days = db().scalar("SELECT COUNT(*) FROM hallpass.aeries_days WHERE school=? AND schedule_id IS NOT NULL",
                              school) if first else 0
    return render_template("admin_schedules.html", schedules=schedules, sel=sel, periods=periods,
                           codes=codes, school=school, school_list=schools(), copyable=copyable,
                           coverage=_coverage(school), aeries_first=first, aeries_last=last,
                           aeries_days=aeries_days)


@app.route("/admin/calendar", methods=["GET", "POST"])
@admin_required
def admin_calendar():
    school = _school_arg(request.values.get("school")) or next(iter(schools()), None)
    if request.method == "POST":
        f = request.form
        try:
            d1 = date.fromisoformat(f.get("from", ""))
            d2 = date.fromisoformat(f.get("to") or f.get("from", ""))
        except ValueError:
            flash("Pick a date.", "error")
            return redirect(url_for("admin_calendar", school=school or ""))
        if d2 < d1 or (d2 - d1).days > 400:
            flash("Check the dates.", "error")
            return redirect(url_for("admin_calendar", school=school or ""))
        everyone = bool(f.get("all_schools")) or not school
        choice = f.get("schedule") or ""
        note = (f.get("note") or "").strip()[:100] or None
        targets = list(schools()) if everyone and schools() else [school or ""]
        missing = set()
        d = d1
        while d <= d2:
            if choice == "none" and everyone:
                db().run("DELETE FROM hallpass.calendar WHERE day=?", d)
                db().run("INSERT INTO hallpass.calendar(day,school,schedule_id,note) VALUES(?,'',NULL,?)",
                         d, note)
            elif choice == "normal":
                if everyone:
                    db().run("DELETE FROM hallpass.calendar WHERE day=?", d)
                else:
                    db().run("DELETE FROM hallpass.calendar WHERE day=? AND school=?", d, school)
            else:
                for sch in targets:
                    sid = None
                    if choice.startswith("name:"):
                        # Same-named schedule at each school, or a shared one.
                        sid = db().scalar(
                            "SELECT TOP 1 id FROM hallpass.bell_schedules WHERE name=? AND "
                            "(school=? OR school IS NULL) ORDER BY CASE WHEN school IS NULL THEN 1 ELSE 0 END",
                            choice[5:], sch or None)
                        if not sid:
                            missing.add(school_name(sch) or "shared")
                            continue
                    db().run("DELETE FROM hallpass.calendar WHERE day=? AND school=?", d, sch)
                    db().run("INSERT INTO hallpass.calendar(day,school,schedule_id,note) VALUES(?,?,?,?)",
                             d, sch, sid, note)
            d += timedelta(days=1)
        audit("calendar changed", f"{d1} to {d2}: {choice} "
              f"({'all schools' if everyone else school_name(school)})")
        db().commit()
        if missing:
            flash(f"Saved, except at {', '.join(sorted(missing))}: no schedule named "
                  f"“{choice[5:]}” there.", "error")
        else:
            flash("Calendar updated.", "ok")
        return redirect(url_for("admin_calendar", school=school or ""))
    start = date.today() - timedelta(days=date.today().weekday())
    names = {r["id"]: r["name"] for r in db().all("SELECT id, name FROM hallpass.bell_schedules")}
    weeks = []
    for w in range(6):
        week = []
        for i in range(7):
            d = start + timedelta(days=w * 7 + i)
            sid, why = schedule_for(d, school)
            row = db().one("SELECT note FROM hallpass.calendar WHERE day=? AND school IN (?, '') "
                           "ORDER BY CASE WHEN school='' THEN 1 ELSE 0 END", d, school or "") \
                if why == "calendar" else \
                db().one("SELECT note FROM hallpass.aeries_days WHERE school=? AND day=?", school, d) \
                if why == "aeries" else None
            week.append({"day": d, "label": names.get(sid, "") if sid else
                         ("No school" if why == "calendar" or (why == "aeries" and row) else
                          "No schedule set" if why == "unset" else ""),
                         "note": row["note"] if row else None, "special": why == "calendar",
                         "aeries": why == "aeries", "school": bool(sid), "unset": why == "unset"})
        weeks.append(week)
    later = db().all("SELECT * FROM hallpass.calendar WHERE day>? AND school IN (?, '') ORDER BY day",
                     start + timedelta(days=41), school or "")
    own = db().all("SELECT DISTINCT name FROM hallpass.bell_schedules WHERE school=? OR school IS NULL "
                   "ORDER BY name", school)
    every = db().all("SELECT DISTINCT name FROM hallpass.bell_schedules ORDER BY name")
    first, last = aeries_calendar_range(school) if school else (None, None)
    return render_template("admin_calendar.html", weeks=weeks, later=later, names=names,
                           aeries_first=first, aeries_last=last,
                           today=date.today(), school=school, school_list=schools(),
                           own_names=[r["name"] for r in own], all_names=[r["name"] for r in every])


# --------------------------------------------------------------------------
# Admin: destinations and rules
# --------------------------------------------------------------------------
@app.route("/admin/destinations", methods=["GET", "POST"])
@admin_required
def admin_destinations():
    if request.method == "POST":
        f = request.form
        name = (f.get("name") or "").strip()[:60]
        vals = (1 if f.get("needs_approval") else 0, max(0, f.get("max_out", type=int) or 0),
                min(240, max(1, f.get("max_minutes", type=int) or 10)), f.get("sort", type=int) or 0)
        dest = db().one("SELECT * FROM hallpass.destinations WHERE id=?", f.get("dest_id", type=int)) \
            if f.get("dest_id") else None
        if f.get("op") in ("remove", "restore"):
            if not dest:
                abort(404)
            if f["op"] == "restore":
                db().run("UPDATE hallpass.destinations SET removed=0, active=1 WHERE id=?", dest["id"])
                audit("destination restored", dest["name"])
                flash(f"{dest['name']} is back.", "ok")
            elif db().scalar("SELECT COUNT(*) FROM hallpass.passes WHERE destination_id=? "
                             "AND status IN ('pending','active')", dest["id"]):
                flash(f"Students are at {dest['name']} right now. Remove it once they're back.", "error")
            elif db().scalar("SELECT COUNT(*) FROM hallpass.passes WHERE destination_id=?", dest["id"]):
                # Old passes point at it: keep the row (reports still show the name), hide it everywhere.
                db().run("UPDATE hallpass.destinations SET removed=1, active=0 WHERE id=?", dest["id"])
                audit("destination removed", f"{dest['name']} (kept for pass history)")
                flash(f"Removed {dest['name']}. Old passes still show it in reports.", "ok")
            else:
                db().run("DELETE FROM hallpass.destinations WHERE id=?", dest["id"])
                audit("destination deleted", dest["name"])
                flash(f"Deleted {dest['name']}.", "ok")
        elif not name:
            flash("Give it a name.", "error")
        elif f.get("op") == "add":
            db().run("INSERT INTO hallpass.destinations(name,needs_approval,max_out,max_minutes,sort) "
                     "VALUES(?,?,?,?,?)", name, *vals)
            audit("destination added", name)
        else:
            db().run("UPDATE hallpass.destinations SET name=?, needs_approval=?, max_out=?, "
                     "max_minutes=?, sort=?, active=? WHERE id=?", name, *vals,
                     1 if f.get("active") else 0, f.get("dest_id", type=int))
            audit("destination changed", name)
        db().commit()
        return redirect(url_for("admin_destinations"))
    dests = db().all("SELECT * FROM hallpass.destinations WHERE removed=0 ORDER BY active DESC, sort, name")
    removed = db().all("SELECT id, name FROM hallpass.destinations WHERE removed=1 ORDER BY name")
    return render_template("admin_destinations.html", dests=dests, removed=removed)


@app.route("/admin/rules", methods=["GET", "POST"])
@admin_required
def admin_rules():
    if request.method == "POST":
        f = request.form
        if f.get("op") == "settings":
            for key in SETTING_DEFAULTS:
                set_setting(key, str(max(0, min(240, f.get(key, type=int) or 0))))
            audit("rules changed", ", ".join(f"{k}={f.get(k)}" for k in SETTING_DEFAULTS))
            flash("Saved.", "ok")
        elif f.get("op") == "no_meet_add":
            a = db().one("SELECT * FROM hallpass.students WHERE stu_id=?", _norm_id(f.get("a")))
            b = db().one("SELECT * FROM hallpass.students WHERE stu_id=?", _norm_id(f.get("b")))
            if not a or not b or a["sid"] == b["sid"]:
                flash("Enter two different student IDs.", "error")
            else:
                lo, hi = sorted([a["sid"], b["sid"]])
                if not db().scalar("SELECT COUNT(*) FROM hallpass.no_meet WHERE sid_a=? AND sid_b=?", lo, hi):
                    db().run("INSERT INTO hallpass.no_meet(sid_a,sid_b,note,added,added_by) VALUES(?,?,?,?,?)",
                             lo, hi, (f.get("note") or "").strip()[:200] or None, now(), g.me["email"])
                    audit("no-meet added", f"{a['stu_id']} / {b['stu_id']}")
                flash("Saved. Those two can't be out at the same time.", "ok")
        elif f.get("op") == "no_meet_remove":
            db().run("DELETE FROM hallpass.no_meet WHERE sid_a=? AND sid_b=?",
                     f.get("a", type=int), f.get("b", type=int))
            audit("no-meet removed", f"{f.get('a')} / {f.get('b')}")
        db().commit()
        return redirect(url_for("admin_rules"))
    settings = {k: int_setting(k) for k in SETTING_DEFAULTS}
    pairs = db().all(
        "SELECT n.*, a.first_name AS a_first, a.last_name AS a_last, a.stu_id AS a_id, "
        "b.first_name AS b_first, b.last_name AS b_last, b.stu_id AS b_id FROM hallpass.no_meet n "
        "JOIN hallpass.students a ON a.sid=n.sid_a JOIN hallpass.students b ON b.sid=n.sid_b "
        "ORDER BY a.last_name")
    return render_template("admin_rules.html", settings=settings, pairs=pairs)


@app.route("/admin/notifications", methods=["GET", "POST"])
@admin_required
def admin_notifications():
    if request.method == "POST":
        f = request.form
        sc, kind = f.get("school", ""), f.get("kind", "")
        if sc not in schools() or kind not in CHAT_KINDS:
            abort(400)
        name, what = school_name(sc, short=True), CHAT_WHAT[kind]
        key = f"chat_{kind}_webhook:{sc}"
        url = chat_config(sc)[kind]
        if f.get("op") == "save":
            new = (f.get("webhook") or "").strip()
            if not chat.valid_webhook(new):
                flash("That isn't a Google Chat webhook URL. In the Chat space: Apps & integrations → "
                      "Webhooks → Add webhook, then copy the URL it shows.", "error")
                return redirect(url_for("admin_notifications"))
            set_setting(key, new)
            audit("chat notifications changed", f"{name} {what}: space {chat.space_of(new)}")
            flash(f"Saved: {name} {what} go to space {chat.space_of(new)}.", "ok")
        elif f.get("op") == "remove" and url:
            db().run("DELETE FROM hallpass.settings WHERE name=?", key)
            audit("chat notifications removed", f"{name} {what}: space {chat.space_of(url)}")
            flash(f"{name} {what} are off.", "ok")
        elif f.get("op") == "test" and url:
            ok, err = chat.send_now(url, f"✅ Hall Pass test: {name} {what} will show up in this "
                                         f"space.{_chat_link(sc)}")
            flash(f"Test message sent to the {name} {what} space." if ok else f"Google Chat said: {err}",
                  "ok" if ok else "error")
        db().commit()
        return redirect(url_for("admin_notifications"))
    rows = []
    for sc, nm in schools().items():
        cfg = chat_config(sc)
        rows.append({"code": sc, "name": nm, "kinds": [
            {"key": k, "label": lbl, "on": bool(cfg[k]), "space": chat.space_of(cfg[k])} for k, lbl in CHAT_KINDS.items()]})
    return render_template("admin_notifications.html", rows=rows, base=chat_base())


# --------------------------------------------------------------------------
# Admin: students, sections, passes
# --------------------------------------------------------------------------
@app.route("/admin/students", methods=["GET", "POST"])
@admin_required
def admin_students():
    if request.method == "POST":
        # Paste: one student per line, "ID, First, Last, Grade" (tabs work too, e.g. from Excel).
        added = updated = 0
        bad = []
        for line in (request.form.get("paste") or "").splitlines():
            if not line.strip():
                continue
            parts = [p.strip() for p in re.split(r"\t|,", line)]
            if len(parts) < 3 or not parts[0] or not parts[1]:
                bad.append(line.strip())
                continue
            stu_id = _norm_id(parts[0])
            if not stu_id.isalnum() or not any(ch.isdigit() for ch in stu_id):   # header row
                bad.append(line.strip())
                continue
            grade = parts[3][:5] if len(parts) > 3 else None
            if db().run("UPDATE hallpass.students SET first_name=?, last_name=?, grade=COALESCE(?, grade), "
                        "active=1, updated=? WHERE stu_id=?", parts[1][:60], parts[2][:60], grade,
                        now(), stu_id).rowcount:
                updated += 1
            else:
                db().run("INSERT INTO hallpass.students(stu_id,first_name,last_name,grade,updated) "
                         "VALUES(?,?,?,?,?)", stu_id, parts[1][:60], parts[2][:60], grade, now())
                added += 1
        audit("students imported", f"{added} added, {updated} updated")
        db().commit()
        flash(f"{added} added, {updated} updated." +
              (f" Skipped {len(bad)} line(s): {'; '.join(bad[:3])}" if bad else ""),
              "error" if bad and not (added or updated) else "ok")
        return redirect(url_for("admin_students"))
    q = (request.args.get("q") or "").strip()
    students = []
    if q:
        like = f"%{q}%"
        students = db().all(
            "SELECT TOP 100 * FROM hallpass.students WHERE stu_id=? OR last_name LIKE ? OR first_name LIKE ? "
            "OR CONCAT(first_name, ' ', last_name) LIKE ? ORDER BY active DESC, last_name, first_name",
            q, like, like, like)
    total = db().scalar("SELECT COUNT(*) FROM hallpass.students WHERE active=1")
    return render_template("admin_students.html", students=students, q=q, total=total)


@app.route("/admin/students/<int:sid>")
@admin_required
def admin_student(sid):
    stu = db().one("SELECT * FROM hallpass.students WHERE sid=?", sid) or abort(404)
    passes = db().all(
        "SELECT TOP 200 p.*, d.name AS dest, r.name AS room FROM hallpass.passes p "
        "JOIN hallpass.destinations d ON d.id=p.destination_id "
        "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id WHERE p.sid=? ORDER BY p.requested_at DESC", sid)
    schedule = db().all(
        "SELECT s.*, r.name AS room FROM hallpass.enrollments e JOIN hallpass.sections s ON s.id=e.section_id "
        "LEFT JOIN hallpass.rooms r ON r.id=COALESCE(s.room_override_id, s.room_id) "
        "WHERE e.sid=? AND s.active=1 ORDER BY s.period_code", sid)
    return render_template("admin_student.html", stu=stu, passes=passes, schedule=schedule,
                           year_start=school_year_start(), today=date.today())


@app.route("/admin/sections", methods=["GET", "POST"])
@admin_required
def admin_sections():
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        if op == "add":
            code = (f.get("period_code") or "").strip()[:10]
            room_id = f.get("room_id", type=int)
            if not code or not room_id:
                flash("A section needs a room and a period.", "error")
                return redirect(url_for("admin_sections"))
            sec_id = db().insert("INSERT INTO hallpass.sections(period_code,course,room_id,updated) "
                                 "OUTPUT INSERTED.id VALUES(?,?,?,?)", code,
                                 (f.get("course") or "").strip()[:100] or None, room_id, now())
            audit("section added", f"{sec_id}")
            db().commit()
            return redirect(url_for("admin_section", sec_id=sec_id))
    room_id = request.args.get("room", type=int)
    school = request.args.get("school")
    if school is None:
        school = next(iter(schools()), "")
    sql = ("SELECT s.*, r.name AS room, o.name AS override_room, "
           "(SELECT COUNT(*) FROM hallpass.enrollments e WHERE e.section_id=s.id) AS students, "
           "(SELECT STRING_AGG(COALESCE(st.name, st.email), ', ') FROM hallpass.section_teachers t "
           " JOIN hallpass.staff st ON st.email=t.staff_email WHERE t.section_id=s.id) AS teachers "
           "FROM hallpass.sections s LEFT JOIN hallpass.rooms r ON r.id=s.room_id "
           "LEFT JOIN hallpass.rooms o ON o.id=s.room_override_id WHERE s.active=1")
    args = []
    if room_id:
        sql += " AND COALESCE(s.room_override_id, s.room_id)=?"
        args.append(room_id)
    elif school:
        sql += " AND COALESCE(s.school, o.school, r.school)=?"
        args.append(school)
    sql += " ORDER BY COALESCE(o.name, r.name), s.period_code"
    sections = db().all(sql, *args)
    rooms = db().all("SELECT * FROM hallpass.rooms WHERE active=1"
                     + (" AND school=?" if school else "") + " ORDER BY name", *([school] if school else []))
    return render_template("admin_sections.html", sections=sections, rooms=rooms, room_id=room_id,
                           school=school, school_list=schools())


@app.route("/admin/sections/<int:sec_id>", methods=["GET", "POST"])
@admin_required
def admin_section(sec_id):
    sec = db().one("SELECT * FROM hallpass.sections WHERE id=?", sec_id) or abort(404)
    manual = sec["source"] == "manual"
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        if op == "room":
            rid = f.get("room_id", type=int)
            if manual:
                db().run("UPDATE hallpass.sections SET room_id=?, period_code=?, course=? WHERE id=?",
                         rid, (f.get("period_code") or sec["period_code"]).strip()[:10],
                         (f.get("course") or "").strip()[:100] or None, sec_id)
            else:   # Aeries section: keep the Aeries room, store the override
                db().run("UPDATE hallpass.sections SET room_override_id=? WHERE id=?",
                         None if not rid or rid == sec["room_id"] else rid, sec_id)
            audit("section room changed", f"{sec_id} -> room {rid}")
        elif op == "teacher_add":
            email = (f.get("email") or "").strip().lower()
            if not find_staff(email):
                flash(f"{email} isn't on the staff list. Add them on the Staff page first.", "error")
            elif not db().scalar("SELECT COUNT(*) FROM hallpass.section_teachers WHERE section_id=? "
                                 "AND staff_email=?", sec_id, email):
                db().run("INSERT INTO hallpass.section_teachers(section_id,staff_email) VALUES(?,?)",
                         sec_id, email)
        elif op == "teacher_remove":
            db().run("DELETE FROM hallpass.section_teachers WHERE section_id=? AND staff_email=?",
                     sec_id, f.get("email"))
        elif op == "roster_add" and manual:
            missing = []
            for raw in re.split(r"[\s,]+", f.get("ids") or ""):
                if not raw:
                    continue
                stu = db().one("SELECT sid FROM hallpass.students WHERE stu_id=?", _norm_id(raw))
                if not stu:
                    missing.append(raw)
                elif not db().scalar("SELECT COUNT(*) FROM hallpass.enrollments WHERE section_id=? "
                                     "AND sid=?", sec_id, stu["sid"]):
                    db().run("INSERT INTO hallpass.enrollments(section_id,sid) VALUES(?,?)",
                             sec_id, stu["sid"])
            if missing:
                flash(f"Not found (add them on the Students page first): {', '.join(missing[:10])}", "error")
        elif op == "roster_remove" and manual:
            db().run("DELETE FROM hallpass.enrollments WHERE section_id=? AND sid=?",
                     sec_id, f.get("sid", type=int))
        elif op == "delete" and manual:
            if db().scalar("SELECT COUNT(*) FROM hallpass.passes WHERE section_id=?", sec_id):
                db().run("UPDATE hallpass.sections SET active=0 WHERE id=?", sec_id)
            else:
                db().run("DELETE FROM hallpass.sections WHERE id=?", sec_id)
            audit("section deleted", str(sec_id))
            db().commit()
            return redirect(url_for("admin_sections"))
        db().commit()
        return redirect(url_for("admin_section", sec_id=sec_id))
    teachers = db().all("SELECT st.* FROM hallpass.section_teachers t JOIN hallpass.staff st "
                        "ON st.email=t.staff_email WHERE t.section_id=? ORDER BY st.name", sec_id)
    students = db().all("SELECT st.* FROM hallpass.enrollments e JOIN hallpass.students st ON st.sid=e.sid "
                        "WHERE e.section_id=? ORDER BY st.last_name, st.first_name", sec_id)
    rooms = db().all("SELECT * FROM hallpass.rooms WHERE active=1 ORDER BY name")
    staff = db().all("SELECT email, name FROM hallpass.staff WHERE active=1 ORDER BY name, email")
    return render_template("admin_section.html", sec=sec, manual=manual, teachers=teachers,
                           students=students, rooms=rooms, staff=staff)


def _pass_filters():
    try:
        d1 = date.fromisoformat(request.args.get("from") or date.today().isoformat())
        d2 = date.fromisoformat(request.args.get("to") or d1.isoformat())
    except ValueError:
        d1 = d2 = date.today()
    sql = (" FROM hallpass.passes p JOIN hallpass.students st ON st.sid=p.sid "
           "JOIN hallpass.destinations d ON d.id=p.destination_id "
           "LEFT JOIN hallpass.rooms r ON r.id=p.origin_room_id "
           "WHERE p.requested_at>=? AND p.requested_at<?")
    args = [day_start(d1), day_start(d2 + timedelta(days=1))]
    if request.args.get("room", type=int):
        sql += " AND p.origin_room_id=?"
        args.append(request.args.get("room", type=int))
    if request.args.get("dest", type=int):
        sql += " AND p.destination_id=?"
        args.append(request.args.get("dest", type=int))
    if request.args.get("school"):
        sql += " AND COALESCE(r.school, st.school)=?"
        args.append(request.args["school"])
    if request.args.get("sid", type=int):
        sql += " AND p.sid=?"
        args.append(request.args.get("sid", type=int))
    return d1, d2, sql, args


def school_year_start(d=None):
    """July 1 of the current school year."""
    d = d or date.today()
    return date(d.year if d.month >= 7 else d.year - 1, 7, 1)


PASS_COLS = ("SELECT p.*, st.stu_id, st.first_name, st.last_name, st.grade, d.name AS dest, "
             "r.name AS room, r.school AS room_school")


@app.route("/admin/passes")
@admin_required
def admin_passes():
    d1, d2, sql, args = _pass_filters()
    passes = db().all("SELECT TOP 1000" + PASS_COLS[6:] + sql + " ORDER BY p.requested_at DESC", *args)
    rooms = db().all("SELECT * FROM hallpass.rooms ORDER BY school, name")
    dests = db().all("SELECT * FROM hallpass.destinations ORDER BY name")
    stu = db().one("SELECT * FROM hallpass.students WHERE sid=?", request.args.get("sid", type=int)) \
        if request.args.get("sid", type=int) else None
    return render_template("admin_passes.html", passes=passes, d1=d1, d2=d2, rooms=rooms, dests=dests,
                           schools_list=list(schools()), stu=stu,
                           all_args={k: v for k, v in request.args.items() if k != "sid"})


@app.route("/admin/passes.pdf")
@admin_required
def admin_passes_pdf():
    import reports
    d1, d2, sql, args = _pass_filters()
    rows = db().all(PASS_COLS + sql + " ORDER BY p.requested_at", *args)
    filters = [("Dates", f"{d1:%b %-d, %Y}" + (f" – {d2:%b %-d, %Y}" if d2 != d1 else ""))]
    title = "Hall pass report"
    stu = None
    if request.args.get("sid", type=int):
        stu = db().one("SELECT * FROM hallpass.students WHERE sid=?", request.args.get("sid", type=int))
        if stu:
            title = f"Hall passes: {stu['first_name']} {stu['last_name']}"
            filters.append(("Student", f"{stu['last_name']}, {stu['first_name']} · ID {stu['stu_id']}"
                            + (f" · grade {stu['grade']}" if stu["grade"] else "")
                            + (f" · {school_name(stu['school'])}" if stu["school"] else "")))
    if request.args.get("school"):
        filters.append(("School", school_name(request.args["school"])))
    if request.args.get("room", type=int):
        r = db().one("SELECT * FROM hallpass.rooms WHERE id=?", request.args.get("room", type=int))
        if r:
            filters.append(("Room", room_label(r)))
    if request.args.get("dest", type=int):
        filters.append(("Destination", db().scalar("SELECT name FROM hallpass.destinations WHERE id=?",
                                                   request.args.get("dest", type=int)) or "?"))
    pdf = reports.passes_pdf(
        ORG_NAME, title, filters, rows,
        lambda p: room_label({"name": p["room"], "school": p["room_school"]}) if p["room"] else "",
        generated_by=g.me["email"], student=bool(stu))
    audit("passes PDF", f"{d1} to {d2}" + (f" (student {stu['stu_id']})" if stu else ""))
    db().commit()
    name = f"passes-{stu['stu_id']}-" if stu else "passes-"
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}{d1}-to-{d2}.pdf"'})


@app.route("/admin/passes.csv")
@admin_required
def admin_passes_csv():
    d1, d2, sql, args = _pass_filters()
    rows = db().all(PASS_COLS + sql + " ORDER BY p.requested_at", *args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Pass", "Student ID", "Last", "First", "Grade", "From room", "Period", "Destination",
                "Status", "Requested", "Out", "Back", "Minutes", "Created by", "Approved by",
                "Ended by", "Note"])
    for p in rows:
        mins = round((p["ended_at"] - p["started_at"]) / 60, 1) if p["ended_at"] and p["started_at"] else ""
        w.writerow([p["id"], p["stu_id"], p["last_name"], p["first_name"], p["grade"], p["room"],
                    p["period_code"], p["dest"], p["status"], fmt_dt(p["requested_at"]),
                    fmt_dt(p["started_at"]), fmt_dt(p["ended_at"]), mins, p["created_by"],
                    p["approved_by"] or "", p["ended_by"] or "", p["note"] or ""])
    audit("passes exported", f"{d1} to {d2}")
    db().commit()
    return Response(buf.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="passes-{d1}-to-{d2}.csv"'})


# --------------------------------------------------------------------------
# Admin: staff, Aeries sync, log
# --------------------------------------------------------------------------
@app.route("/admin/staff", methods=["GET", "POST"])
@admin_required
def admin_staff():
    me = g.me["email"]
    if request.method == "POST":
        f = request.form
        op = f.get("op")
        email = (f.get("email") or "").strip().lower()
        if op == "add":
            role = f.get("role") if f.get("role") in ("admin", "viewer") else "teacher"
            name = (f.get("name") or "").strip()[:100] or None
            if not EMAIL_RE.match(email) or len(email) > 200:
                flash("That doesn't look like an email address.", "error")
            elif STAFF_DOMAIN and not email.endswith("@" + STAFF_DOMAIN):
                flash(f"Staff must have an @{STAFF_DOMAIN} address.", "error")
            elif db().scalar("SELECT COUNT(*) FROM hallpass.staff WHERE email=?", email):
                db().run("UPDATE hallpass.staff SET active=1, role=?, name=COALESCE(?, name) WHERE email=?",
                         role, name, email)
                audit("staff changed", f"{email} ({role})")
                flash(f"Updated {email}.", "ok")
            else:
                db().run("INSERT INTO hallpass.staff(email,name,role,added,added_by) VALUES(?,?,?,?,?)",
                         email, name, role, now(), me)
                audit("staff added", f"{email} ({role})")
                flash(f"Added {email}. They can now sign in with Google.", "ok")
        elif op in ("make_admin", "make_teacher", "make_viewer", "deactivate", "activate"):
            admins = db().scalar("SELECT COUNT(*) FROM hallpass.staff WHERE role='admin' AND active=1")
            target = db().one("SELECT * FROM hallpass.staff WHERE email=?", email)
            losing_admin = target and target["role"] == "admin" and op in ("make_teacher", "make_viewer", "deactivate")
            if not target:
                pass
            elif email == me and op in ("make_teacher", "make_viewer", "deactivate"):
                flash("You can't remove your own admin access. Ask another admin.", "error")
            elif losing_admin and admins <= 1:
                flash("There must be at least one admin.", "error")
            else:
                if op == "make_admin":
                    db().run("UPDATE hallpass.staff SET role='admin' WHERE email=?", email)
                elif op in ("make_teacher", "make_viewer"):
                    db().run("UPDATE hallpass.staff SET role=? WHERE email=?", op[5:], email)
                else:
                    db().run("UPDATE hallpass.staff SET active=? WHERE email=?",
                             1 if op == "activate" else 0, email)
                audit(f"staff {op.replace('_', ' ')}", email)
        db().commit()
        return redirect(url_for("admin_staff", q=request.args.get("q", "")))
    q = (request.args.get("q") or "").strip()
    sql = ("SELECT s.*, (SELECT COUNT(*) FROM hallpass.section_teachers t JOIN hallpass.sections x "
           "ON x.id=t.section_id AND x.active=1 WHERE t.staff_email=s.email) AS sections "
           "FROM hallpass.staff s")
    args = []
    if q:
        sql += " WHERE s.email LIKE ? OR s.name LIKE ?"
        args = [f"%{q}%", f"%{q}%"]
    else:
        sql += " WHERE s.role IN ('admin','viewer') OR s.source<>'aeries'"
    staff = db().all(sql + " ORDER BY CASE s.role WHEN 'admin' THEN 0 WHEN 'teacher' THEN 1 ELSE 2 END, "
                           "s.active DESC, s.name, s.email",
                     *args)
    counts = db().one("SELECT SUM(CASE WHEN role='admin' THEN 1 ELSE 0 END) AS admins, "
                      "SUM(CASE WHEN role='teacher' THEN 1 ELSE 0 END) AS teachers, "
                      "SUM(CASE WHEN role='viewer' THEN 1 ELSE 0 END) AS viewers "
                      "FROM hallpass.staff WHERE active=1")
    return render_template("admin_staff.html", staff=staff, me=me, domain=STAFF_DOMAIN, q=q,
                           counts=counts, auto_viewers=VIEW_ONLY_STAFF and bool(STAFF_OUS),
                           ous=", ".join(STAFF_OUS))


_sync_lock = threading.Lock()


def run_aeries_sync(actor):
    """Run the Aeries sync (in a background thread). Result is kept in settings."""
    import aeries_sync
    if not _sync_lock.acquire(blocking=False):
        return False

    def work():
        d = DB()
        try:
            set_setting("sync_status", "running", d)
            set_setting("sync_started", str(now()), d)
            d.commit()
            try:
                summary = aeries_sync.sync(d)
                set_setting("sync_status", "ok", d)
                set_setting("sync_result", summary[:400], d)
            except Exception as e:   # noqa: BLE001 - report any failure to the admin page
                d.rollback()
                set_setting("sync_status", "failed", d)
                set_setting("sync_result", f"{type(e).__name__}: {e}"[:400], d)
            set_setting("sync_finished", str(now()), d)
            result = d.scalar("SELECT value FROM hallpass.settings WHERE name='sync_result'")
            d.run("INSERT INTO hallpass.audit(at,action,detail,actor) VALUES(?,?,?,?)",
                  now(), "aeries sync", result, actor)
            d.commit()
            ok = d.scalar("SELECT value FROM hallpass.settings WHERE name='sync_status'") == "ok"
            eventlog.event("aeries_sync", "Aeries sync " + ("finished" if ok else "FAILED"),
                           logging.INFO if ok else logging.ERROR, actor=actor, result=result)
        finally:
            d.close()
            _sync_lock.release()

    threading.Thread(target=work, daemon=True).start()
    return True


@app.route("/admin/sync", methods=["GET", "POST"])
@admin_required
def admin_sync():
    import aeries_sync
    if request.method == "POST":
        if not aeries_sync.configured():
            flash("Aeries isn't configured (AERIES_* settings, see README).", "error")
        elif run_aeries_sync(g.me["email"]):
            flash("Sync started. This page updates when it's done.", "ok")
        else:
            flash("A sync is already running.", "error")
        return redirect(url_for("admin_sync"))
    info = {k: get_setting(k) for k in ("sync_status", "sync_started", "sync_finished", "sync_result")}
    for k in ("sync_started", "sync_finished"):
        info[k] = int(info[k]) if info[k] else None
    return render_template("admin_sync.html", info=info, configured=aeries_sync.configured(),
                           cfg=aeries_sync.describe(), sync_time=aeries_sync.SYNC_TIME)


@app.route("/admin/log")
@admin_required
def admin_log():
    rows = db().all("SELECT TOP 500 * FROM hallpass.audit ORDER BY id DESC")
    return render_template("admin_log.html", rows=rows)


# --------------------------------------------------------------------------
# Nightly Aeries sync (in-process; runs once a day at AERIES_SYNC_TIME)
# --------------------------------------------------------------------------
def _sync_scheduler():
    import aeries_sync
    last_day = None
    while True:
        time.sleep(30)
        try:
            dt = datetime.now()
            if dt.strftime("%H:%M") == aeries_sync.SYNC_TIME and last_day != dt.date():
                last_day = dt.date()
                run_aeries_sync("nightly")
        except Exception as e:   # noqa: BLE001 - keep the scheduler alive
            print(f"Sync scheduler error: {e}", flush=True)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------
def _init_with_retry(attempts):
    for i in range(attempts):
        try:
            init_db()
            return
        except DB_ERRORS as e:
            if i == attempts - 1:
                where = (f"PostgreSQL {POSTGRES_HOST}:{POSTGRES_PORT} / {POSTGRES_DB}" if DB_ENGINE == "postgres"
                         else f"SQL Server {MSSQL_SERVER} / {MSSQL_DATABASE}")
                sys.exit(f"Can't connect to {where}: {e}")
            print(f"Waiting for the database ({e.args[0] if e.args else e})…", flush=True)
            time.sleep(5)


def _cli_admins(cmd, args):
    d = DB()
    try:
        if cmd == "list-admins":
            for r in d.all("SELECT * FROM hallpass.staff WHERE role='admin' ORDER BY email"):
                print(r["email"], "" if r["active"] else "(inactive)")
            return
        if not args:
            sys.exit(f"Usage: python app.py {cmd} EMAIL")
        email = args[0].strip().lower()
        if cmd == "add-admin":
            if d.scalar("SELECT COUNT(*) FROM hallpass.staff WHERE email=?", email):
                d.run("UPDATE hallpass.staff SET role='admin', active=1 WHERE email=?", email)
            else:
                d.run("INSERT INTO hallpass.staff(email,role,added,added_by) VALUES(?,'admin',?,'cli')",
                      email, now())
            print(f"{email} is an admin.")
        else:
            d.run("UPDATE hallpass.staff SET role='teacher' WHERE email=?", email)
            print(f"{email} is no longer an admin.")
        d.run("INSERT INTO hallpass.audit(at,action,detail,actor) VALUES(?,?,?,'cli')",
              now(), cmd, email)
        d.commit()
        eventlog.event(cmd.replace("-", "_"), cmd, actor="cli", detail=email, category="admin")
    finally:
        d.close()


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", 5000))
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    _init_with_retry(attempts=1 if cmd else 12)
    if cmd == "check-db":
        print("Database OK.")
        sys.exit(0)
    if cmd in ("add-admin", "remove-admin", "list-admins"):
        _cli_admins(cmd, sys.argv[2:])
        sys.exit(0)
    if cmd == "sync-aeries":
        import aeries_sync
        d = DB()
        try:
            print(aeries_sync.sync(d, verbose=True))
        finally:
            d.close()
        sys.exit(0)
    if cmd == "demo-data":
        import demo_data
        d = DB()
        try:
            print(demo_data.load(d))
        finally:
            d.close()
        sys.exit(0)
    if cmd:
        sys.exit("Commands: check-db, sync-aeries, demo-data, add-admin EMAIL, remove-admin EMAIL, "
                 "list-admins")
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        print("WARNING: GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET aren't set, so staff can't sign in.",
              flush=True)
    if DEV_LOGIN:
        print("WARNING: DEV_LOGIN=1 lets anyone sign in as any staff member. Testing only!", flush=True)
    if STAFF_OUS:
        print(f"Sign-in limited to Google org units: {', '.join(STAFF_OUS)}"
              + ("; staff not on the list get view-only access" if VIEW_ONLY_STAFF else ""), flush=True)
        if not os.path.isfile(GOOGLE_SERVICE_ACCOUNT_FILE) or not GOOGLE_ADMIN_SUBJECT:
            print("WARNING: STAFF_OUS is set but the service account file or GOOGLE_ADMIN_SUBJECT "
                  "is missing, so only admins can sign in.", flush=True)
    threading.Thread(target=_overdue_watcher, name="overdue-watcher", daemon=True).start()
    import aeries_sync
    if aeries_sync.configured() and aeries_sync.SYNC_TIME:
        threading.Thread(target=_sync_scheduler, daemon=True).start()
        print(f"Aeries sync runs daily at {aeries_sync.SYNC_TIME}.", flush=True)
    if os.environ.get("FLASK_DEBUG"):
        app.run(host=host, port=port, debug=True)
    else:
        from waitress import serve
        print(f"Hall Pass {APP_VERSION}: serving on http://{host}:{port}", flush=True)
        serve(app, host=host, port=port, threads=8,
              clear_untrusted_proxy_headers=not os.environ.get("TRUST_PROXY"))
