"""
Pull students, teachers, sections (with room and period) and rosters from the
local SQL copy of the Aeries tables into Hall Pass. It never
connects to hosted production Aeries (*.aeries.net).

Read-only on the Aeries side: it only runs SELECTs. Needs a SQL login with
SELECT on STU, STF, MST, SSE, SEC and CRS in the Aeries database.

What it changes in Hall Pass:
  * students         - added/updated by Aeries ID; Aeries students who disappear are deactivated
  * staff            - teachers added (role 'teacher') by email; admins are never demoted;
                       view-only accounts that now teach become teachers
  * rooms            - one per distinct MST.RM (named "Room <RM>"); names you change are kept
  * schools          - names from LOC (if the table is missing, stored names are kept)
  * bell schedules   - only for a school with none yet: built from its flex periods (FTF),
                       grouped by the weekdays in each period's description (see prefill_schedules)
  * sections         - by school + MST.SE; room overrides set in the admin area are kept
  * section_teachers / enrollments for Aeries sections - replaced each sync
  * student_photos   - each student's newest picture (Aeries PIC table, or the API's
                       StudentPictures); only new or changed pictures are copied
Manual rooms, sections and rosters are never touched.
"""
import os
import re
import time

import pyodbc

AERIES_SERVER = os.environ.get("AERIES_SERVER", "")
AERIES_DATABASE = os.environ.get("AERIES_DATABASE", "")   # the local copy, e.g. "LocalAeries"
AERIES_USER = os.environ.get("AERIES_USER", "")
AERIES_PASSWORD = os.environ.get("AERIES_PASSWORD", "")
# Where the Aeries data comes from: "sql" (the Aeries tables, default) or "api" (the Aeries REST
# API, see aeries_api.py: AERIES_API_URL + AERIES_API_CERT).
AERIES_SOURCE = os.environ.get("AERIES_SOURCE", "sql").strip().lower() or "sql"
# School codes (STU.SC / MST.SC) to include, comma-separated, e.g. "1,2,3".
AERIES_SCHOOLS = [s.strip() for s in os.environ.get("AERIES_SCHOOLS", "").split(",") if s.strip()]
# Extra filter on MST. Default "auto": this semester's sections plus year-long ones
# (SM 'Y' and 'F' from July to December, 'Y' and 'S' from January to June). "none" = no filter.
AERIES_MST_FILTER = os.environ.get("AERIES_MST_FILTER", "auto").strip()


def mst_filter():
    if AERIES_MST_FILTER.lower() == "auto":
        from datetime import date
        return "AND m.SM IN ('Y','F')" if date.today().month >= 7 else "AND m.SM IN ('Y','S')"
    if AERIES_MST_FILTER.lower() in ("", "none"):
        return ""
    return AERIES_MST_FILTER
# Daily sync time (24-hour HH:MM) or empty to sync only by hand.
SYNC_TIME = os.environ.get("AERIES_SYNC_TIME", "05:00").strip()


def configured():
    if AERIES_SOURCE == "api":
        import aeries_api
        return bool(aeries_api.configured() and AERIES_SCHOOLS)
    return bool(AERIES_SERVER and AERIES_DATABASE and AERIES_SCHOOLS)


def describe():
    if AERIES_SOURCE == "api":
        import aeries_api
        return {**aeries_api.describe(), "schools": ", ".join(AERIES_SCHOOLS) or "(not set)",
                "mst_filter": "this semester + year-long (Semester)"}
    return {"server": AERIES_SERVER or "(not set)", "database": AERIES_DATABASE or "(not set)",
            "schools": ", ".join(AERIES_SCHOOLS) or "(not set)",
            "mst_filter": mst_filter() or "(none)"}


def _schools_sql(col):
    return f"{col} IN ({','.join('?' * len(AERIES_SCHOOLS))})"


# --- Queries against Aeries. Column names follow the standard Aeries SIS schema.
# Periods: this district uses flex periods, so MST.PD is 0 and the period is FTF.STI
# (e.g. 'P1', 'Acad'), found through MST.FSQ -> FTF.SQ. Falls back to MST.PD. ---
STUDENTS_SQL = f"""
SELECT CAST(s.ID AS varchar(20)) AS stu_id, s.FN AS first_name, s.LN AS last_name,
       CAST(s.GR AS varchar(5)) AS grade, CAST(s.SC AS varchar(10)) AS school
FROM STU s
WHERE s.DEL = 0 AND s.TG = '' AND {_schools_sql('s.SC')}"""

# Teachers on any section at these schools. STF.EM is the staff email in Aeries.
TEACHERS_SQL = f"""
SELECT DISTINCT CAST(f.ID AS varchar(20)) AS aeries_id, f.FN AS first_name, f.LN AS last_name,
       LOWER(LTRIM(RTRIM(f.EM))) AS email
FROM STF f
JOIN SSE t ON t.ID = f.ID AND t.DEL = 0
WHERE f.DEL = 0 AND f.EM <> '' AND {_schools_sql('t.SC')}"""

SECTIONS_SQL = """
SELECT CAST(m.SC AS varchar(10)) AS school, CAST(m.SE AS varchar(20)) AS se,
       COALESCE(NULLIF(LTRIM(RTRIM(f.STI)), ''), LTRIM(RTRIM(CAST(m.PD AS varchar(10))))) AS period,
       LTRIM(RTRIM(m.RM)) AS room, c.CO AS course
FROM MST m
LEFT JOIN CRS c ON c.CN = m.CN AND c.DEL = 0
LEFT JOIN FTF f ON f.SQ = m.FSQ AND f.DEL = 0
WHERE m.DEL = 0 AND {schools} {extra}"""

SECTION_TEACHERS_SQL = f"""
SELECT CAST(t.SC AS varchar(10)) AS school, CAST(t.SE AS varchar(20)) AS se,
       CAST(t.ID AS varchar(20)) AS aeries_id
FROM SSE t
JOIN STF f ON f.ID = t.ID AND f.DEL = 0
WHERE t.DEL = 0 AND {_schools_sql('t.SC')}"""

ENROLLMENTS_SQL = f"""
SELECT CAST(s.ID AS varchar(20)) AS stu_id, CAST(c.SC AS varchar(10)) AS school,
       CAST(c.SE AS varchar(20)) AS se
FROM STU s
JOIN SEC c ON c.SN = s.SN AND c.SC = s.SC AND c.DEL = 0
WHERE s.DEL = 0 AND s.TG = '' AND {_schools_sql('s.SC')}"""


SCHOOLS_SQL = f"""
SELECT CAST(l.CD AS varchar(10)) AS code, l.NM AS name FROM LOC l
WHERE l.DEL = 0 AND {_schools_sql('l.CD')}"""

# The flex periods this term's sections use, with their times.
PERIODS_SQL = """
SELECT CAST(f.SC AS varchar(10)) AS school, LTRIM(RTRIM(f.STI)) AS code, f.DE AS label,
       DATEPART(hour, f.ST) * 60 + DATEPART(minute, f.ST) AS start_min,
       DATEPART(hour, f.ET) * 60 + DATEPART(minute, f.ET) AS end_min
FROM FTF f
WHERE f.DEL = 0 AND f.SQ IN (SELECT m.FSQ FROM MST m WHERE m.DEL = 0 AND {schools} {extra})"""


# Student pictures (optional table PIC): each active student's newest picture. Listed first
# without the image, so only new or changed pictures are downloaded.
PHOTO_LIST_SQL = f"""
SELECT CAST(p.ID AS varchar(20)) AS stu_id, p.YR AS yr, p.SZ AS sz, p.DTS AS dts
FROM PIC p
WHERE p.DEL = 0 AND p.RB IS NOT NULL
  AND p.YR = (SELECT MAX(q.YR) FROM PIC q WHERE q.ID = p.ID AND q.DEL = 0 AND q.RB IS NOT NULL)
  AND p.ID IN (SELECT s.ID FROM STU s WHERE s.DEL = 0 AND s.TG = '' AND {_schools_sql('s.SC')})"""
PHOTO_DATA_SQL = "SELECT CAST(p.ID AS varchar(20)) AS stu_id, p.RB AS rb FROM PIC p " \
                 "WHERE p.DEL = 0 AND p.YR = ? AND p.ID IN ({ids})"


# Aeries school calendar (optional tables; used when DAY, BSD and FTT are all present):
# DAY = each school date with its bell schedule key (BS) and holiday code (HO, '' = school day);
# BSD = bell schedule names; FTT = a flex period's times on a given bell schedule
# (00:00-00:00 = doesn't meet; no row = the period's normal FTF time).
CAL_DAYS_SQL = f"""
SELECT CAST(y.SC AS varchar(10)) AS school, CAST(y.DT AS date) AS day, LTRIM(RTRIM(y.HO)) AS ho, y.BS AS bs
FROM DAY y WHERE {_schools_sql('y.SC')}"""

CAL_DEFS_SQL = f"""
SELECT CAST(b.SC AS varchar(10)) AS school, b.KY AS bs, LTRIM(RTRIM(b.TI)) AS title
FROM BSD b WHERE b.DEL = 0 AND {_schools_sql('b.SC')}"""

CAL_FLEX_SQL = f"""
SELECT f.SQ AS sq, CAST(f.SC AS varchar(10)) AS school, LTRIM(RTRIM(f.YR)) AS yr, LTRIM(RTRIM(f.STI)) AS code,
       f.DE AS label, DATEPART(hour, f.ST) * 60 + DATEPART(minute, f.ST) AS start_min,
       DATEPART(hour, f.ET) * 60 + DATEPART(minute, f.ET) AS end_min
FROM FTF f WHERE f.DEL = 0 AND {_schools_sql('f.SC')}"""

CAL_TIMES_SQL = f"""
SELECT t.KY AS bs, t.FSQ AS fsq, DATEPART(hour, t.ST) * 60 + DATEPART(minute, t.ST) AS start_min,
       DATEPART(hour, t.ET) * 60 + DATEPART(minute, t.ET) AS end_min
FROM FTT t JOIN FTF f ON f.SQ = t.FSQ
WHERE t.DEL = 0 AND f.DEL = 0 AND {_schools_sql('f.SC')}"""


def _q(v):
    return "{" + v.replace("}", "}}") + "}"


def _aeries_conn():
    # Never the hosted production Aeries database: only a local copy of its tables.
    if "aeries.net" in AERIES_SERVER.lower() and os.environ.get("AERIES_ALLOW_HOSTED") != "1":
        raise RuntimeError(f"AERIES_SERVER is hosted Aeries ({AERIES_SERVER.split(',')[0]}); "
                           "Hall Pass reads a local copy of the Aeries tables instead (or set AERIES_SOURCE=api).")
    parts = [f"DRIVER={_q(os.environ.get('MSSQL_DRIVER', 'ODBC Driver 18 for SQL Server'))}",
             f"SERVER={AERIES_SERVER}", f"DATABASE={_q(AERIES_DATABASE)}",
             f"Encrypt={os.environ.get('MSSQL_ENCRYPT', 'yes')}",
             f"TrustServerCertificate={os.environ.get('MSSQL_TRUST_SERVER_CERTIFICATE', 'yes')}",
             "APP=HallPassSync"]
    if AERIES_USER:
        parts += [f"UID={_q(AERIES_USER)}", f"PWD={_q(AERIES_PASSWORD)}"]
    else:
        parts.append("Trusted_Connection=yes")
    return pyodbc.connect(";".join(parts) + ";", timeout=30, readonly=True)


def _fetch(conn, sql, *args):
    cur = conn.cursor()
    cur.execute(sql, args)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, [v.strip() if isinstance(v, str) else v for v in row]))
            for row in cur.fetchall()]


def fetch_aeries():
    conn = _aeries_conn()
    try:
        sc = AERIES_SCHOOLS
        return {
            "students": _fetch(conn, STUDENTS_SQL, *sc),
            "teachers": _fetch(conn, TEACHERS_SQL, *sc),
            "sections": _fetch(conn, SECTIONS_SQL.format(schools=_schools_sql("m.SC"),
                                                         extra=mst_filter()), *sc),
            "section_teachers": _fetch(conn, SECTION_TEACHERS_SQL, *sc),
            "enrollments": _fetch(conn, ENROLLMENTS_SQL, *sc),
            # If a copy of Aeries has no LOC table, school names stay as they are.
            "schools": (_fetch(conn, SCHOOLS_SQL, *sc)
                        if _fetch(conn, "SELECT OBJECT_ID('LOC') AS t")[0]["t"] else []),
            "periods": _fetch(conn, PERIODS_SQL.format(schools=_schools_sql("m.SC"),
                                                       extra=mst_filter()), *sc),
            **_fetch_calendar(conn, sc),
        }
    finally:
        conn.close()


def _fetch_calendar(conn, sc):
    """The Aeries school calendar, if this copy of Aeries has DAY, BSD and FTT (else {})."""
    have = _fetch(conn, "SELECT OBJECT_ID('DAY') AS a, OBJECT_ID('BSD') AS b, OBJECT_ID('FTT') AS c")[0]
    if not all(have.values()):
        return {}
    return {"cal_days": _fetch(conn, CAL_DAYS_SQL, *sc), "cal_defs": _fetch(conn, CAL_DEFS_SQL, *sc),
            "cal_flex": _fetch(conn, CAL_FLEX_SQL, *sc), "cal_times": _fetch(conn, CAL_TIMES_SQL, *sc)}


# Day suffixes in a period code ('P1 TT', 'P2 M', 'P0 M-F'): the weekdays (M T W R F) it meets.
CODE_DAYS = {"M": "M", "T": "T", "W": "W", "TH": "R", "R": "R", "F": "F", "TT": "TR", "TR": "TR",
             "TTH": "TR", "MW": "MW", "WF": "WF", "MWF": "MWF", "MF": "MF", "M-F": "MTWRF", "M-TH": "MTWR"}


def code_days(code):
    """Weekday letters a period code is limited to ('P1 TT' -> 'TR'), or None if it names no days."""
    parts = (code or "").upper().split()
    return CODE_DAYS.get(parts[-1]) if len(parts) > 1 else None


def school_year_of(days):
    """'2026-2027' for a list of dates (by the middle one; the year starts in July)."""
    mid = sorted(days)[len(days) // 2]
    y = mid.year if mid.month >= 7 else mid.year - 1
    return f"{y}-{y + 1}"


def apply_calendar(d, data, school_names, say):
    """Bell schedules and school days from the Aeries calendar. For each school in DAY: one Hall
    Pass schedule per Aeries bell schedule in use (marked with aeries_key; rebuilt every sync),
    and hallpass.aeries_days = which schedule runs on each date (NULL = holiday).
    Returns (schools done, warnings). Manual calendar entries in Hall Pass still win."""
    warnings, done = [], set()
    days_by = {}
    for r in data.get("cal_days") or []:
        days_by.setdefault(r["school"], []).append(r)
    titles = {(r["school"], r["bs"]): r["title"] for r in data.get("cal_defs") or []}
    times = {(r["bs"], r["fsq"]): r for r in data.get("cal_times") or []}
    for school, days in sorted(days_by.items()):
        name = (school_names.get(school) or f"School {school}").replace(" High School", "")
        yr = school_year_of([r["day"] for r in days])
        flex = [f for f in data.get("cal_flex") or [] if f["school"] == school and f["yr"] == yr]
        if not flex:
            warnings.append(f"{name}: no {yr} flex periods in FTF, so its calendar wasn't used")
            continue
        existing = {(r["aeries_key"], r["name"]): r["id"] for r in d.all(
            "SELECT id, name, aeries_key FROM hallpass.bell_schedules WHERE school=? AND aeries_key IS NOT NULL",
            school)}

        def periods_for(bs):
            out = []
            for f in flex:
                t = times.get((bs, f["sq"])) if bs else None
                start, end = (f["start_min"], f["end_min"]) if t is None else (t["start_min"], t["end_min"])
                if start is None or end is None or end <= start:
                    continue                  # 00:00-00:00: this period doesn't meet that day
                out.append({"code": f["code"][:10], "label": (f["label"] or f["code"])[:40],
                            "start_min": start, "end_min": end})
            return out

        # A period whose code names its days ('P1 TT', 'P2 M') only meets on those weekdays, so
        # one Aeries schedule can become several (e.g. 'All periods (Tue/Thu)').
        variants = {}                         # (bs, codes) -> {"periods", "dates"}
        for r in days:
            if r["ho"]:
                continue
            letter = "MTWRFSU"[r["day"].weekday()]
            ps = [p for p in periods_for(r["bs"]) if letter in (code_days(p["code"]) or letter)]
            v = variants.setdefault((r["bs"], tuple(p["code"] for p in ps)), {"periods": ps, "dates": []})
            v["dates"].append(r["day"])
        per_bs = {}
        for bs, _ in variants:
            per_bs[bs] = per_bs.get(bs, 0) + 1
        ids, keep = {}, set()
        for (bs, codes), v in sorted(variants.items(), key=lambda kv: (kv[0][0], min(kv[1]["dates"]))):
            title = (titles.get((school, bs)) or ("All periods" if bs == 0 else f"Aeries schedule {bs}"))
            if per_bs[bs] > 1:
                wd = sorted({"MTWRFSU"[x.weekday()] for x in v["dates"]}, key="MTWRFSU".index)
                title = f"{title} ({'/'.join(DAY_LABEL.get(c, c) for c in wd)})"
            title = title[:60]
            sid = existing.get((bs, title))
            if sid:
                d.run("UPDATE hallpass.bell_schedules SET days=NULL WHERE id=?", sid)
                d.run("DELETE FROM hallpass.periods WHERE schedule_id=?", sid)
            else:
                sid = d.insert("INSERT INTO hallpass.bell_schedules(name,school,aeries_key) OUTPUT INSERTED.id "
                               "VALUES(?,?,?)", title, school, bs)
            d.many("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) VALUES(?,?,?,?,?)",
                   [(sid, p["code"], p["label"], p["start_min"], p["end_min"]) for p in v["periods"]])
            keep.add(sid)
            for day in v["dates"]:
                ids[day] = sid
            warnings += [f"{name} {title}: {w}" for w in check_periods(v["periods"]) if "overlap" not in w]
        d.run("DELETE FROM hallpass.aeries_days WHERE school=?", school)
        d.many("INSERT INTO hallpass.aeries_days(school,day,schedule_id,note) VALUES(?,?,?,?)",
               [(school, r["day"], None if r["ho"] else ids.get(r["day"]), "Holiday" if r["ho"] else None)
                for r in days])
        # Aeries schedules no longer used (unless a manual calendar entry still points at one).
        for sid in set(existing.values()) - keep:
            if not d.scalar("SELECT COUNT(*) FROM hallpass.calendar WHERE schedule_id=?", sid):
                d.run("DELETE FROM hallpass.bell_schedules WHERE id=?", sid)
        done.add(school)
        n_school = sum(1 for r in days if not r["ho"])
        say(f"Calendar for {name} ({yr}): {n_school} school days, {len(keep)} bell schedules.")
    return done, warnings


# --- Bell schedules from flex periods -------------------------------------------------
DAY_WORDS = {"M": "M", "MON": "M", "MONDAY": "M", "T": "T", "TU": "T", "TUE": "T", "TUES": "T",
             "TUESDAY": "T", "W": "W", "WED": "W", "WEDNESDAY": "W", "TH": "R", "R": "R", "THU": "R",
             "THUR": "R", "THURS": "R", "THURSDAY": "R", "F": "F", "FRI": "F", "FRIDAY": "F"}
DAY_LABEL = {"M": "Mon", "T": "Tue", "W": "Wed", "R": "Thu", "F": "Fri"}


def day_hints(label):
    """Weekdays named in a period description: 'Period 1 M/T/TH' -> {'M','T','R'};
    'Per 0 M-F' -> all five; 'Academy' -> none."""
    text = (label or "").upper()
    if re.search(r"\bM\s*-\s*F\b", text):
        return set("MTWRF")
    return {DAY_WORDS[w] for w in re.split(r"[^A-Z]+", text) if w in DAY_WORDS}


def plan_schedules(periods):
    """Group a school's periods into one schedule per set of weekdays that share the same periods.

    Returns [(days, [period, ...]), ...] ordered Monday first, plus the periods with no day hint."""
    by_day = {}
    loose = []
    for p in periods:
        days = day_hints(p["label"])
        if not days:
            loose.append(p)
        for ch in days:
            by_day.setdefault(ch, {})[p["code"]] = p
    groups = {}
    for ch in "MTWRF":
        if ch in by_day:
            key = tuple(sorted(by_day[ch]))
            groups.setdefault(key, ["", by_day[ch]])[0] += ch
    plans = sorted(((days, sorted(ps.values(), key=lambda p: p["start_min"]))
                    for days, ps in groups.values()), key=lambda x: "MTWRF".index(x[0][0]))
    return plans, loose


def check_periods(periods):
    """Warnings about periods that look wrong: very short, or overlapping the next one."""
    warn = []
    ps = sorted(periods, key=lambda p: p["start_min"])
    for p in ps:
        if p["end_min"] - p["start_min"] < 20:
            warn.append(f"{p['code']} is only {p['end_min'] - p['start_min']} min")
    for a, b in zip(ps, ps[1:]):
        if b["start_min"] < a["end_min"]:
            warn.append(f"{a['code']} and {b['code']} overlap")
    return warn


def prefill_schedules(d, periods, school_names, say, skip=()):
    """Create bell schedules for each school that has none yet. Returns warnings.

    The Monday group (all periods) becomes the Monday default: in Aeries its times are the real
    all-periods day. Other weekday groups are created with the same times but NOT switched on,
    named '... (check times)', because block-day periods are usually longer."""
    warnings = []
    by_school = {}
    for p in periods:
        by_school.setdefault(p["school"], {})[p["code"]] = p   # one row per code
    for school, ps in sorted(by_school.items()):
        name = (school_names.get(school) or f"School {school}").replace(" High School", "")
        if school in skip:
            continue
        if d.scalar("SELECT COUNT(*) FROM hallpass.bell_schedules WHERE school=?", school):
            continue
        plans, loose = plan_schedules(list(ps.values()))
        for days, group in plans:
            label = "/".join(DAY_LABEL[ch] for ch in days)
            first = days.startswith("M")
            sid = d.insert("INSERT INTO hallpass.bell_schedules(name,school,days) OUTPUT INSERTED.id "
                           "VALUES(?,?,?)", (label if first else f"{label} (check times)")[:60],
                           school, days if first else None)
            d.many("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) VALUES(?,?,?,?,?)",
                   [(sid, p["code"][:10], (p["label"] or p["code"])[:40], p["start_min"], p["end_min"])
                    for p in group])
            for w in check_periods(group):
                warnings.append(f"{name} {label}: {w}")
        say(f"Bell schedules for {name}: " + ", ".join("/".join(DAY_LABEL[c] for c in days)
                                                       for days, _ in plans) +
            (f" (not placed, no weekday in description: {', '.join(p['code'] for p in loose)})" if loose else ""))
        if loose:
            warnings.append(f"{name}: add {', '.join(p['code'] for p in loose)} to the right day's schedule by hand")
    return warnings


def photo_type(b):
    """Content type of a picture, from its first bytes (only JPEG and PNG are served)."""
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def _sql_photos(have):
    """(stu_id -> version for every current picture, iterator of (stu_id, version, bytes) to store)."""
    conn = _aeries_conn()
    if not _fetch(conn, "SELECT OBJECT_ID('PIC') AS t")[0]["t"]:
        conn.close()
        return None, iter(())
    rows = _fetch(conn, PHOTO_LIST_SQL, *AERIES_SCHOOLS)
    current = {r["stu_id"]: f"{r['yr']}:{r['sz']}:{r['dts']:%Y%m%d%H%M%S}" if r["dts"] else f"{r['yr']}:{r['sz']}"
               for r in rows}
    changed = [r for r in rows if have.get(r["stu_id"]) != current[r["stu_id"]]]

    def pictures():
        try:
            by_year = {}
            for r in changed:
                by_year.setdefault(r["yr"], []).append(int(r["stu_id"]))
            for yr, ids in by_year.items():
                for i in range(0, len(ids), 200):
                    chunk = ids[i:i + 200]
                    for r in _fetch(conn, PHOTO_DATA_SQL.format(ids=",".join("?" * len(chunk))), yr, *chunk):
                        if r["rb"]:
                            yield r["stu_id"], current[r["stu_id"]], bytes(r["rb"])
        finally:
            conn.close()
    return current, pictures()


def sync_photos(d, say=lambda *a: None):
    """Copy each active student's newest Aeries picture into hallpass.student_photos.
    Returns a short summary, or None if this Aeries has no pictures."""
    have = {r["stu_id"]: r["version"] for r in d.all("SELECT stu_id, version FROM hallpass.student_photos")}
    if AERIES_SOURCE == "api":
        import aeries_api
        current, pictures = aeries_api.fetch_photos(AERIES_SCHOOLS, have)
    else:
        current, pictures = _sql_photos(have)
    if current is None:
        return None
    t = int(time.time())
    saved = skipped = 0
    for stu_id, version, data in pictures:
        ctype = photo_type(data)
        if not ctype:
            skipped += 1
            continue
        d.run("DELETE FROM hallpass.student_photos WHERE stu_id=?", stu_id)
        d.run("INSERT INTO hallpass.student_photos(stu_id,version,content_type,photo,updated) VALUES(?,?,?,?,?)",
              stu_id, version, ctype, data, t)
        saved += 1
        if saved % 200 == 0:
            d.commit()
    # An empty list (e.g. PIC being reloaded right now) never wipes the pictures already copied.
    gone = [(k,) for k in have if k not in current] if current else []
    d.many("DELETE FROM hallpass.student_photos WHERE stu_id=?", gone)
    d.commit()
    stored = d.scalar("SELECT COUNT(*) FROM hallpass.student_photos")
    if not current:
        msg = f"no pictures found in Aeries, kept the {stored} already copied"
    else:
        msg = f"{stored} photos ({saved} new or changed, {len(gone)} removed" + \
              (f", {skipped} not JPEG/PNG" if skipped else "") + ")"
    say("Photos: " + msg)
    return msg


def sync(d, verbose=False, data=None):
    """Apply Aeries data to Hall Pass in one transaction. Returns a one-line summary.

    `d` is an app.DB. `data` (for tests) replaces the Aeries fetch."""
    fetched = data is None
    if data is None:
        if not configured():
            raise RuntimeError("Aeries isn't configured: set AERIES_SCHOOLS and either AERIES_SERVER + "
                               "AERIES_DATABASE, or AERIES_SOURCE=api + AERIES_API_URL + AERIES_API_CERT.")
        if AERIES_SOURCE == "api":
            import aeries_api
            data = aeries_api.fetch(AERIES_SCHOOLS)
        else:
            data = fetch_aeries()
    say = print if verbose else (lambda *a: None)
    t = int(time.time())
    warnings = []
    say(f"From Aeries: {len(data['students'])} students, {len(data['teachers'])} teachers, "
        f"{len(data['sections'])} sections, {len(data['enrollments'])} enrollments.")
    if not data["students"] or not data["sections"]:
        raise RuntimeError("Aeries returned no students or no sections; nothing changed "
                           "(check AERIES_SCHOOLS).")

    # Students: a student enrolled at two schools appears twice; keep the first.
    students = {}
    for s in data["students"]:
        students.setdefault(s["stu_id"], s)
    existing = {r["stu_id"]: r for r in d.all("SELECT sid, stu_id, first_name, last_name, grade, "
                                              "school, active, source FROM hallpass.students")}
    new_rows, upd_rows = [], []
    for sid, s in students.items():
        row = (s["first_name"][:60], s["last_name"][:60], (s["grade"] or "")[:5] or None,
               s["school"][:10], t)
        if sid in existing:
            e = existing[sid]
            if (e["first_name"], e["last_name"], e["grade"], e["school"], e["active"], e["source"]) != \
                    (row[0], row[1], row[2], row[3], 1, "aeries"):
                upd_rows.append(row + (sid,))
        else:
            new_rows.append((sid,) + row)
    d.many("INSERT INTO hallpass.students(stu_id,first_name,last_name,grade,school,updated,source) "
           "VALUES(?,?,?,?,?,?,'aeries')", new_rows)
    d.many("UPDATE hallpass.students SET first_name=?, last_name=?, grade=?, school=?, updated=?, "
           "active=1, source='aeries' WHERE stu_id=?", upd_rows)
    gone = [(t, sid) for sid, e in existing.items()
            if e["source"] == "aeries" and e["active"] and sid not in students]
    d.many("UPDATE hallpass.students SET active=0, updated=? WHERE stu_id=?", gone)
    sid_of = {r["stu_id"]: r["sid"] for r in d.all("SELECT sid, stu_id FROM hallpass.students")}
    say(f"Students: {len(new_rows)} added, {len(upd_rows)} updated, {len(gone)} deactivated.")

    # Teachers -> staff (by email).
    email_of = {}
    staff = {r["email"]: r for r in d.all("SELECT email, role, aeries_id, source, active, name "
                                          "FROM hallpass.staff")}
    added_staff = 0
    for tch in data["teachers"]:
        email = tch["email"]
        if not email or "@" not in email:
            continue
        email_of[tch["aeries_id"]] = email
        name = f"{tch['first_name']} {tch['last_name']}".strip()[:100] or None
        if email not in staff:
            d.run("INSERT INTO hallpass.staff(email,name,role,aeries_id,source,added,added_by) "
                  "VALUES(?,?,'teacher',?,'aeries',?,'aeries sync')", email, name, tch["aeries_id"], t)
            staff[email] = {"email": email, "role": "teacher", "source": "aeries", "active": 1}
            added_staff += 1
        else:
            # A view-only account that now teaches in Aeries becomes a teacher.
            d.run("UPDATE hallpass.staff SET aeries_id=?, name=COALESCE(name, ?), "
                  "role=CASE WHEN role='viewer' AND source='auto' THEN 'teacher' ELSE role END, "
                  "source=CASE WHEN source='auto' THEN 'aeries' ELSE source END, "
                  "active=CASE WHEN source IN ('aeries','auto') THEN 1 ELSE active END WHERE email=?",
                  tch["aeries_id"], name, email)
    seen = set(email_of.values())
    left = [(e,) for e, r in staff.items()
            if r["source"] == "aeries" and r["role"] == "teacher" and r["active"] and e not in seen]
    d.many("UPDATE hallpass.staff SET active=0 WHERE email=?", left)
    say(f"Teachers: {added_staff} added, {len(left)} deactivated.")

    # Schools and (for schools that have none yet) bell schedules.
    names = {}
    for sch in data.get("schools", []):
        names[sch["code"]] = sch["name"]
        if d.run("UPDATE hallpass.schools SET name=? WHERE code=?", sch["name"][:100], sch["code"]).rowcount == 0:
            d.run("INSERT INTO hallpass.schools(code,name) VALUES(?,?)", sch["code"][:10], sch["name"][:100])
    # Without LOC, keep the names already stored and add any new school as "School <code>".
    known = {r["code"]: r["name"] for r in d.all("SELECT code, name FROM hallpass.schools")}
    for code in sorted({str(r["school"]) for r in data.get("sections", []) + data.get("students", [])
                        if r.get("school")} - set(known)):
        d.run("INSERT INTO hallpass.schools(code,name) VALUES(?,?)", code[:10], f"School {code}")
        say(f"School {code}: no name in Aeries data (no LOC table); rename it in hallpass.schools.")
    names = {**known, **names}
    cal_done, cal_warn = apply_calendar(d, data, names, say)
    warnings += cal_warn
    if data.get("periods"):
        warnings += prefill_schedules(d, data["periods"], names, say, skip=cal_done)

    # Rooms: one per distinct (school, MST.RM). Room numbers match case-insensitively, like
    # SQL Server does ('Gym' and 'GYM' are the same room).
    rooms = {(r["school"], r["aeries_rm"].upper()): r["id"] for r in d.all(
        "SELECT id, school, aeries_rm FROM hallpass.rooms WHERE aeries_rm IS NOT NULL")}
    added_rooms = 0
    for sec in data["sections"]:
        key = (sec["school"], (sec["room"] or "").upper())
        if sec["room"] and key not in rooms:
            rooms[key] = d.insert(
                "INSERT INTO hallpass.rooms(name,aeries_rm,school,source,created) OUTPUT INSERTED.id "
                "VALUES(?,?,?,'aeries',?)", f"Room {sec['room']}"[:60], sec["room"][:20],
                sec["school"][:10], t)
            added_rooms += 1
    say(f"Rooms: {added_rooms} added.")

    # Sections.
    existing = {(r["school"], r["aeries_se"]): r for r in d.all(
        "SELECT id, school, aeries_se, period_code, course, room_id, active FROM hallpass.sections "
        "WHERE aeries_se IS NOT NULL")}
    sec_id = {}
    added_secs = 0
    for sec in data["sections"]:
        key = (sec["school"], sec["se"])
        room_id = rooms.get((sec["school"], sec["room"].upper())) if sec["room"] else None
        period = (sec["period"] or "")[:10]
        course = (sec["course"] or "")[:100] or None
        if key in existing:
            e = existing[key]
            sec_id[key] = e["id"]
            if (e["period_code"], e["course"], e["room_id"], e["active"]) != (period, course, room_id, 1):
                d.run("UPDATE hallpass.sections SET period_code=?, course=?, room_id=?, active=1, "
                      "updated=? WHERE id=?", period, course, room_id, t, e["id"])
        else:
            sec_id[key] = d.insert(
                "INSERT INTO hallpass.sections(school,aeries_se,period_code,course,room_id,source,updated) "
                "OUTPUT INSERTED.id VALUES(?,?,?,?,?,'aeries',?)",
                sec["school"][:10], sec["se"][:20], period, course, room_id, t)
            added_secs += 1
    gone_secs = [(t, e["id"]) for k, e in existing.items() if e["active"] and k not in sec_id]
    d.many("UPDATE hallpass.sections SET active=0, updated=? WHERE id=?", gone_secs)
    say(f"Sections: {added_secs} added, {len(gone_secs)} deactivated.")

    # Teachers and rosters of Aeries sections: replace.
    d.run("DELETE FROM hallpass.section_teachers WHERE section_id IN "
          "(SELECT id FROM hallpass.sections WHERE source='aeries')")
    pairs = {(sec_id[(r["school"], r["se"])], email_of[r["aeries_id"]])
             for r in data["section_teachers"]
             if (r["school"], r["se"]) in sec_id and r["aeries_id"] in email_of}
    d.many("INSERT INTO hallpass.section_teachers(section_id,staff_email) VALUES(?,?)", sorted(pairs))
    d.run("DELETE FROM hallpass.enrollments WHERE section_id IN "
          "(SELECT id FROM hallpass.sections WHERE source='aeries')")
    enr = {(sec_id[(r["school"], r["se"])], sid_of[r["stu_id"]])
           for r in data["enrollments"]
           if (r["school"], r["se"]) in sec_id and r["stu_id"] in sid_of}
    d.many("INSERT INTO hallpass.enrollments(section_id,sid) VALUES(?,?)", sorted(enr))
    say(f"Linked {len(pairs)} teacher assignments and {len(enr)} enrollments.")
    for w in warnings:
        say("CHECK: " + w)
    d.commit()
    photos = None
    if fetched:   # pictures are optional: a problem here doesn't undo the rest of the sync
        try:
            photos = sync_photos(d, say)
        except Exception as e:   # noqa: BLE001
            d.rollback()
            warnings.append(f"photos not updated ({type(e).__name__}: {e})"[:200])
            say("CHECK: " + warnings[-1])
    return (f"{len(students)} students ({len(new_rows)} new), {len(data['sections'])} sections, "
            f"{added_rooms} new rooms, {len(pairs)} teacher links, {len(enr)} enrollments"
            + (f", {photos}" if photos else "") + "."
            + (" Check: " + "; ".join(warnings) if warnings else ""))
