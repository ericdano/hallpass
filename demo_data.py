"""Sample data for trying Hall Pass out: `python app.py demo-data` (only on an empty database).

Creates a few rooms, made-up students and teachers, a regular bell schedule, and an
"All day (demo)" schedule on today's date so the kiosk works whenever you test it.
"""
import os
import random
import time
from datetime import date

FIRST = ["Ava", "Ben", "Carlos", "Dana", "Eli", "Fatima", "Gabe", "Hana", "Isaac", "Jada", "Kai",
         "Lena", "Mateo", "Nora", "Omar", "Priya", "Quinn", "Rosa", "Sam", "Tara", "Uma", "Victor",
         "Wes", "Ximena", "Yusuf", "Zoe", "Leo", "Maya", "Noah", "Ivy"]
LAST = ["Alvarez", "Brooks", "Chen", "Diaz", "Evans", "Fischer", "Garcia", "Huang", "Ito", "Jones",
        "Khan", "Lopez", "Morales", "Nguyen", "Okafor", "Patel", "Reyes", "Singh", "Tanaka", "Walker"]


def load(d):
    if d.scalar("SELECT COUNT(*) FROM hallpass.students") or d.scalar("SELECT COUNT(*) FROM hallpass.rooms"):
        return "The database already has students or rooms; demo data not loaded."
    rnd = random.Random(42)
    t = int(time.time())
    domain = (os.environ.get("STAFF_DOMAIN") or os.environ.get("ADMIN_DOMAIN") or "example.org").lower()

    # Bell schedules.
    regular = d.insert("INSERT INTO hallpass.bell_schedules(name,days) OUTPUT INSERTED.id "
                       "VALUES('Regular','MTWRF')")
    for code, (h1, m1, h2, m2) in zip("123456", [(8, 0, 8, 55), (9, 0, 9, 55), (10, 10, 11, 5),
                                                  (11, 10, 12, 5), (12, 45, 13, 40), (13, 45, 14, 40)]):
        d.run("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) VALUES(?,?,?,?,?)",
              regular, code, f"Period {code}", h1 * 60 + m1, h2 * 60 + m2)
    demo = d.insert("INSERT INTO hallpass.bell_schedules(name) OUTPUT INSERTED.id VALUES('All day (demo)')")
    for i, code in enumerate("123456"):
        d.run("INSERT INTO hallpass.periods(schedule_id,code,label,start_min,end_min) VALUES(?,?,?,?,?)",
              demo, code, f"Period {code}", i * 240, min(1440, (i + 1) * 240))
    d.run("INSERT INTO hallpass.calendar(day,school,schedule_id,note) VALUES(?,'',?,'Demo: passes work all day')",
          date.today(), demo)

    for name, appr, max_out, mins, sort in [("Restroom", 0, 4, 8, 1), ("Water", 0, 0, 5, 2),
                                            ("Nurse", 1, 0, 20, 3), ("Office", 0, 0, 10, 4),
                                            ("Library", 1, 6, 15, 5), ("Counselor", 1, 0, 20, 6)]:
        d.run("INSERT INTO hallpass.destinations(name,needs_approval,max_out,max_minutes,sort) "
              "VALUES(?,?,?,?,?)", name, appr, max_out, mins, sort)

    rooms = [d.insert("INSERT INTO hallpass.rooms(name,created) OUTPUT INSERTED.id VALUES(?,?)", n, t)
             for n in ("Room 101", "Room 102", "Room 214")]
    teachers = [f"demo.teacher{i}@{domain}" for i in (1, 2, 3)]
    for i, email in enumerate(teachers):
        d.run("INSERT INTO hallpass.staff(email,name,role,added,added_by) VALUES(?,?,'teacher',?,'demo')",
              email, f"Demo Teacher {i + 1}", t)

    sids = []
    used = set()
    while len(sids) < 75:
        fn, ln = rnd.choice(FIRST), rnd.choice(LAST)
        if (fn, ln) in used:
            continue
        used.add((fn, ln))
        stu_id = str(100000 + len(sids) * 37)
        sids.append(d.insert("INSERT INTO hallpass.students(stu_id,first_name,last_name,grade,updated) "
                             "OUTPUT INSERTED.sid VALUES(?,?,?,?,?)", stu_id, fn, ln,
                             str(rnd.choice([9, 10, 11, 12])), t))
    for r, room in enumerate(rooms):
        for code in "123456":
            sec = d.insert("INSERT INTO hallpass.sections(period_code,course,room_id,updated) "
                           "OUTPUT INSERTED.id VALUES(?,?,?,?)", code,
                           ["English 10", "Biology", "US History"][r], room, t)
            d.run("INSERT INTO hallpass.section_teachers(section_id,staff_email) VALUES(?,?)",
                  sec, teachers[r])
            for sid in rnd.sample(sids, 25):
                d.run("INSERT INTO hallpass.enrollments(section_id,sid) VALUES(?,?)", sec, sid)
    d.commit()
    return (f"Loaded demo data: 3 rooms, 75 students (IDs 100000, 100037, 100074, …), teachers "
            f"{', '.join(teachers)}. Today uses the 'All day (demo)' schedule.")
