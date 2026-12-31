# Changelog

Versions follow [semantic versioning](https://semver.org): MAJOR when an upgrade needs you to do
something (a new required setting, a manual database step), MINOR for new features, PATCH for fixes.
Hall Pass updates its own database tables on start, so upgrading is normally: pull the new image
and restart.

## [1.4.0] - 2026-12-31

- Who's out shows a small picture of each student who is out; click it for the full-size picture.
  Staff and view-only accounts only get pictures of students who are out right now. It has its own
  switch under Setup → Rules.
- Destinations can be removed (Setup → Destinations). One that was never used is deleted; one with
  past passes is hidden but kept so reports still show it, and can be brought back. Removal waits
  until no student is there.
- Database: a new column, `destinations.removed`, is added automatically on start.

## [1.3.0] - 2026-12-31

- Student pictures on the kiosk: when a student taps their name or enters their ID, the confirm
  screen shows their newest Aeries picture. The nightly sync copies pictures from the optional
  `PIC` table (SQL) or the API's Student Pictures, and only new or changed ones are written. A
  kiosk only gets pictures of its own room's students, or of a student who just entered their ID
  there. They can be turned off under Setup → Rules.
- Database: a new table, `student_photos`, is added automatically on start.

## [1.2.0] - 2026-12-31

- Google Chat: every-pass messages and overdue alerts can go to different spaces. Each school has
  two webhook boxes in **Setup → Notifications**; paste the same URL in both to keep one space, and
  leave a box empty to turn that kind off. Settings from 1.1 carry over automatically.

## [1.1.0] - 2026-12-31

- Google Chat notifications for each school (**Setup → Notifications**). Each school's space gets a
  message for every pass, threaded by period, plus a separate alert when a pass runs over its time
  limit, with a reply when the student is back. Messages use first name and last initial, and end
  with a link to that school's Who's out page.
- New `pass_overdue` and `chat_failed` events for the log server.
- Database: a new column, `passes.overdue_alerted`, is added automatically on start.

## [1.0.0] - 2026-12-30

First release.

- Classroom kiosks (Chromebook, Android tablet, Raspberry Pi) paired to a room by QR code; they show
  the current period's roster, and students tap their name, pick a destination and confirm with their
  student ID (keypad, USB barcode scanner, or the device camera).
- Passes start right away or wait for a teacher's OK (per destination or room); teachers approve,
  deny, end and write passes from their phone or laptop; Who's out school-wide; view-only staff role.
- Rules: no-pass minutes at the start and end of a period, daily limit per student, students out at
  once per room and per destination (per school), students who may not be out together.
- Staff sign-in with Google, limited to a domain and (optionally) Google org units.
- Aeries sync, nightly or on demand: students, teachers, sections, rooms, rosters, school names, and
  bell schedules and school days from the Aeries calendar. From a local SQL copy of the Aeries tables
  or from the Aeries API.
- Hall Pass's own database on SQL Server or PostgreSQL.
- Reports: pass history as CSV and PDF, per student and school-wide.
- Optional event log to a log server (syslog or GELF): passes, wrong IDs, sign-ins, admin changes.
- Demo room for testing a kiosk any time.
