"""
Read Hall Pass's Aeries data from the Aeries REST API (v5) instead of the Aeries SQL tables.

For districts without SQL access to Aeries. Set AERIES_SOURCE=api, AERIES_API_URL (the
district's Aeries address, e.g. https://district.aeries.net/admin) and AERIES_API_CERT (the
32-character certificate the district issues for this app). Read-only: GET requests only.

fetch() returns the same records as aeries_sync.fetch_aeries() (the SQL source), so the rest
of the sync is shared:
  students          GET /api/v5/schools/{sc}/students      (paged; active = blank InactiveStatusCode)
  sections          GET /api/v5/schools/{sc}/sections      (+ GET /api/v5/courses for titles)
  section_teachers  the sections' SectionStaffMembers
  teachers          GET /api/v5/staff                      (EmailAddress)
  enrollments       GET /api/v5/schools/{sc}/classes        (classes active today)
  schools           GET /api/v5/schools
  photos            GET /api/v5/schools/{sc}/StudentPictures (paged; newest picture per student)
  calendar          GET /api/v5/schools/{sc}/calendar      (school days, holidays)
                    GET /api/v5/schools/{sc}/BellSchedule  (each date's period times)
The API doesn't say which named bell schedule a date uses, so dates with the same periods and
times become one Hall Pass schedule, named by the weekdays it runs on ("Tue/Thu") or, for a
day or two, by date ("Special: Dec 15").
"""
import os
import re
import time
from datetime import date, datetime

AERIES_API_URL = os.environ.get("AERIES_API_URL", "").strip().rstrip("/")
AERIES_API_CERT = os.environ.get("AERIES_API_CERT", "").strip()
PAGE = 1000            # students per request (Student Information supports paging)
PHOTO_PAGE = 100       # students per StudentPictures request (pictures are ~30 KB each)
DAY_LABEL = {"M": "Mon", "T": "Tue", "W": "Wed", "R": "Thu", "F": "Fri", "S": "Sat", "U": "Sun"}


def configured():
    return bool(AERIES_API_URL and AERIES_API_CERT)


def describe():
    return {"server": AERIES_API_URL or "(AERIES_API_URL not set)",
            "database": "Aeries API" + ("" if AERIES_API_CERT else " (AERIES_API_CERT not set)")}


# --- HTTP ---------------------------------------------------------------------------------
def _http_get():
    """A get(path, params) -> JSON function for the district's API, with retries."""
    import requests
    s = requests.Session()
    s.headers.update({"AERIES-CERT": AERIES_API_CERT, "Accept": "application/json",
                      "User-Agent": "HallPass-AeriesSync"})

    def get(path, params=None):
        last = None
        for attempt in range(4):
            try:
                r = s.get(AERIES_API_URL + path, params=params, timeout=120)
                if r.status_code == 404:
                    return []
                if r.status_code in (401, 403):
                    raise RuntimeError(f"Aeries API refused {path} ({r.status_code}): check AERIES_API_CERT "
                                       "and that the certificate has access to this area.")
                if r.status_code >= 500 or r.status_code == 429:
                    last = RuntimeError(f"Aeries API {path}: HTTP {r.status_code}")
                else:
                    r.raise_for_status()
                    return r.json() if r.content else []
            except (requests.ConnectionError, requests.Timeout) as e:
                last = e
            time.sleep(2 ** attempt)
        raise RuntimeError(f"Aeries API {path} failed: {last}")
    return get


def _picture_bytes(raw):
    """RawBinary as bytes: the API serializes it as base64 text (or, in some versions, a byte list)."""
    import base64
    if isinstance(raw, str):
        try:
            return base64.b64decode(raw, validate=False)
        except ValueError:
            return b""
    if isinstance(raw, list):
        try:
            return bytes(raw)
        except (TypeError, ValueError):
            return b""
    return b""


def fetch_photos(schools, have, get=None):
    """Like aeries_sync._sql_photos: (stu_id -> version, iterator of (stu_id, version, bytes)).
    The dict fills in as the iterator runs. The API sends every picture each time (no way to ask
    only for changes), but unchanged ones aren't written again. StartingRecord/EndingRecord count
    students, not pictures, so paging goes by the number of student records at the school."""
    get = get or _http_get()
    current = {}

    def pictures():
        for sc in schools:
            n, start, active = 0, 1, set()
            while True:   # how many student records the school has, and which are active
                page = get(f"/api/v5/schools/{sc}/students",
                           {"StartingRecord": start, "EndingRecord": start + PAGE - 1}) or []
                n += len(page)
                active |= {_s(st.get("StudentID")) for st in page if _active(st)}
                if len(page) < PAGE:
                    break
                start += PAGE
            for start in range(1, n + 1, PHOTO_PAGE):
                for rec in get(f"/api/v5/schools/{sc}/StudentPictures",
                               {"StartingRecord": start, "EndingRecord": start + PHOTO_PAGE - 1}) or []:
                    sid = _s(rec.get("StudentID"))
                    if not sid or sid not in active or sid in current:
                        continue
                    pics = [p for p in rec.get("Pictures") or [] if p.get("RawBinary")]
                    if not pics:
                        continue
                    p = max(pics, key=lambda p: int(p.get("SchoolYear") or 0))
                    data = _picture_bytes(p["RawBinary"])
                    if not data:
                        continue
                    version = f"{p.get('SchoolYear')}:{p.get('FileSize') or len(data)}"
                    current[sid] = version
                    if have.get(sid) != version:
                        yield sid, version, data
    return current, pictures()


# --- Parsing helpers ----------------------------------------------------------------------
def _s(v):
    return "" if v is None else str(v).strip()


def _date(v):
    """'2027-01-05T00:00:00' / '2027-01-05' / '01/05/2027' -> date, or None."""
    v = _s(v)
    if not v:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if m:
        return date(int(m[3]), int(m[1]), int(m[2]))
    return None


def _minutes(v):
    """A time as minutes after midnight: '1900-01-01T08:30:00', '08:30:00', '8:30 AM' -> 510."""
    v = _s(v)
    m = re.search(r"(?:T|^|\s)(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp][Mm])?", v)
    if not m:
        return None
    h, mi, ap = int(m[1]), int(m[2]), (m[3] or "").upper()
    if ap == "PM" and h < 12:
        h += 12
    elif ap == "AM" and h == 12:
        h = 0
    return h * 60 + mi


def _active(rec):
    return not _s(rec.get("InactiveStatusCode"))


def _semesters(today):
    """Which MST semester codes count, like the SQL source's 'auto' filter."""
    from aeries_sync import AERIES_MST_FILTER
    if AERIES_MST_FILTER.lower() in ("", "none"):
        return None
    # 'auto', or a custom SQL filter (which can't apply to the API): this semester + year-long.
    return {"Y", "F"} if today.month >= 7 else {"Y", "S"}


# --- Fetch --------------------------------------------------------------------------------
def fetch(schools, get=None, today=None):
    """Everything the sync needs for these school codes. `get` (for tests) replaces HTTP."""
    get = get or _http_get()
    today = today or date.today()
    out = {k: [] for k in ("students", "teachers", "sections", "section_teachers", "enrollments",
                           "schools", "periods", "cal_days", "cal_defs", "cal_flex", "cal_times")}
    wanted = set(schools)

    for s in get("/api/v5/schools") or []:
        code = _s(s.get("SchoolCode"))
        if code in wanted:
            out["schools"].append({"code": code, "name": _s(s.get("Name")) or f"School {code}"})

    courses = {_s(c.get("ID")): _s(c.get("Title")) for c in get("/api/v5/courses") or []}
    staff = {_s(f.get("ID")): f for f in get("/api/v5/staff") or []}
    semesters = _semesters(today)
    staff_seen = set()
    bs_key = 0
    for sc in schools:
        # Students (paged).
        stu_ids = set()
        start = 1
        while True:
            page = get(f"/api/v5/schools/{sc}/students", {"StartingRecord": start, "EndingRecord": start + PAGE - 1}) or []
            for st in page:
                if _active(st) and _s(st.get("StudentID")):
                    stu_ids.add(_s(st["StudentID"]))
                    out["students"].append({"stu_id": _s(st["StudentID"]), "first_name": _s(st.get("FirstName")),
                                            "last_name": _s(st.get("LastName")), "grade": _s(st.get("Grade")),
                                            "school": _s(st.get("SchoolCode")) or sc})
            if len(page) < PAGE:
                break
            start += PAGE

        # Sections and their teachers.
        sections = set()
        for m in get(f"/api/v5/schools/{sc}/sections") or []:
            if not _active(m) or (semesters and _s(m.get("Semester")) not in semesters):
                continue
            se = _s(m.get("SectionNumber"))
            sections.add(se)
            out["sections"].append({"school": sc, "se": se, "period": _s(m.get("Period")),
                                    "room": _s(m.get("Room")), "course": courses.get(_s(m.get("CourseID"))) or None})
            for t in m.get("SectionStaffMembers") or []:
                sid = _s(t.get("StaffID"))
                end = _date(t.get("EndDate"))
                if sid and _active(t) and (not end or end >= today):
                    out["section_teachers"].append({"school": sc, "se": se, "aeries_id": sid})
                    staff_seen.add(sid)

        # Rosters: class history, so keep classes active today in this term's sections.
        for c in get(f"/api/v5/schools/{sc}/classes") or []:
            se, stu = _s(c.get("SectionNumber")), _s(c.get("StudentID"))
            began, ended = _date(c.get("DateStarted")), _date(c.get("DateEnded"))
            if se in sections and stu in stu_ids and (not began or began <= today) and (not ended or ended >= today):
                out["enrollments"].append({"stu_id": stu, "school": sc, "se": se})

        # Calendar and bell schedules.
        bs_key = _calendar(get, sc, out, bs_key)

    for sid in sorted(staff_seen):
        f = staff.get(sid)
        email = _s(f.get("EmailAddress")).lower() if f else ""
        if f and email:
            out["teachers"].append({"aeries_id": sid, "first_name": _s(f.get("FirstName")),
                                    "last_name": _s(f.get("LastName")), "email": email})
    return out


def _calendar(get, sc, out, bs_key):
    """Turn the school calendar and the dated bell schedule into the cal_* records the sync's
    apply_calendar() reads (the same shape as Aeries DAY/BSD/FTF/FTT). Returns the next key."""
    cal = get(f"/api/v5/schools/{sc}/calendar") or []
    bells = get(f"/api/v5/schools/{sc}/BellSchedule") or []
    default, by_date = [], {}
    for b in bells:
        start, end = _minutes(b.get("StartTime")), _minutes(b.get("EndTime"))
        code = _s(b.get("Period"))
        if not code or start is None or end is None or end <= start:
            continue
        day = _date(b.get("CalendarDate"))
        (by_date.setdefault(day, []) if day else default).append((code, start, end))
    days = []
    for c in cal:
        day = _date(c.get("CalendarDate"))
        if day:
            days.append((day, _s(c.get("HolidayCode"))))
    if not days or not (default or by_date):
        # No calendar: offer the default bell schedule as first schedules (like FTF in SQL).
        out["periods"] += [{"school": sc, "code": c, "label": c, "start_min": s, "end_min": e}
                           for c, s, e in sorted(set(default), key=lambda p: p[1])]
        return bs_key
    # One schedule per distinct set of periods and times.
    sets, keys = {}, {}
    for day, ho in days:
        if ho:
            continue
        periods = tuple(sorted(set(by_date.get(day) or default), key=lambda p: (p[1], p[0])))
        if periods:
            sets.setdefault(periods, []).append(day)
    codes = {}
    for periods in sets:
        for code, start, end in periods:
            codes.setdefault(code, (start, end))
    year = None
    if days:
        from aeries_sync import school_year_of
        year = school_year_of([d for d, _ in days])
    sq = {}
    for code, (start, end) in sorted(codes.items()):
        sq[code] = f"{sc}:{code}"
        out["cal_flex"].append({"sq": sq[code], "school": sc, "yr": year, "code": code[:10],
                                "label": code, "start_min": start, "end_min": end})
    names = {}
    for periods, dates in sorted(sets.items(), key=lambda kv: (-len(kv[1]), min(kv[1]))):
        bs_key += 1
        keys[periods] = bs_key
        per_wd = {}
        for d in dates:
            per_wd["MTWRFSU"[d.weekday()]] = per_wd.get("MTWRFSU"[d.weekday()], 0) + 1
        # A weekly pattern: at least 3 dates and every weekday in it recurs. Scattered one-off days
        # (minimum days, finals) stay "Special".
        if len(dates) >= 3 and min(per_wd.values()) >= 2:
            wd = sorted(per_wd, key="MTWRFSU".index)
            name = "Regular" if "".join(wd) == "MTWRF" else "/".join(DAY_LABEL[c] for c in wd)
        else:
            name = "Special: " + ", ".join(d.strftime("%b %-d") for d in sorted(dates)[:3]) + \
                   ("…" if len(dates) > 3 else "")
        n, base = 2, name
        while name in names.values():
            name, n = f"{base} ({n})", n + 1
        names[bs_key] = name
        out["cal_defs"].append({"school": sc, "bs": bs_key, "title": name})
        meets = {code: (start, end) for code, start, end in periods}
        for code in codes:
            start, end = meets.get(code, (0, 0))      # 0-0 = this period doesn't meet
            out["cal_times"].append({"bs": bs_key, "fsq": sq[code], "start_min": start, "end_min": end})
    for day, ho in days:
        periods = None if ho else tuple(sorted(set(by_date.get(day) or default), key=lambda p: (p[1], p[0])))
        out["cal_days"].append({"school": sc, "day": day, "ho": ho or ("" if periods else "-"),
                                "bs": keys.get(periods, 0) if periods else 0})
    out["periods"] += [{"school": sc, "code": c, "label": c, "start_min": s, "end_min": e}
                       for c, (s, e) in sorted(codes.items())]
    return bs_key
