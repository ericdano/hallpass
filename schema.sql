-- Hall Pass: tables for its own database (SQL Server 2016 or newer).
--
-- The app runs this automatically on startup if its tables are missing.
-- It is safe to run again: every step checks first.
-- If the app's login isn't allowed to create tables, a DBA can run this
-- script once instead (in SSMS: open it, choose the HallPass database, Execute).
--
-- Everything lives in the "hallpass" schema. Times are Unix epoch seconds (UTC);
-- the view hallpass.v_passes shows readable Pacific times.

IF SCHEMA_ID('hallpass') IS NULL EXEC('CREATE SCHEMA hallpass');
GO

IF OBJECT_ID('hallpass.settings') IS NULL
CREATE TABLE hallpass.settings (
  name  NVARCHAR(100) NOT NULL PRIMARY KEY,
  value NVARCHAR(400) NULL
);
GO

IF OBJECT_ID('hallpass.audit') IS NULL
CREATE TABLE hallpass.audit (
  id     INT IDENTITY(1,1) PRIMARY KEY,
  at     BIGINT         NOT NULL,
  action NVARCHAR(100)  NOT NULL,
  detail NVARCHAR(1000) NULL,
  actor  NVARCHAR(200)  NULL
);
GO

-- Staff who may sign in with Google. role: 'admin' (everything), 'teacher', or 'viewer'
-- (view-only: Who's out). source: 'aeries', 'manual', or 'auto' (view-only, added at first sign-in)
-- (their own rooms). Teachers are added by the Aeries sync or by an admin.
IF OBJECT_ID('hallpass.staff') IS NULL
CREATE TABLE hallpass.staff (
  email      NVARCHAR(200) NOT NULL PRIMARY KEY,   -- stored lower-case
  name       NVARCHAR(100) NULL,
  role       NVARCHAR(20)  NOT NULL DEFAULT 'teacher',
  aeries_id  NVARCHAR(20)  NULL,                   -- STF.ID
  active     INT           NOT NULL DEFAULT 1,
  source     NVARCHAR(20)  NOT NULL DEFAULT 'manual',   -- 'manual' or 'aeries'
  added      BIGINT        NOT NULL,
  added_by   NVARCHAR(200) NULL,
  last_login BIGINT        NULL
);
GO

IF OBJECT_ID('hallpass.rooms') IS NULL
CREATE TABLE hallpass.rooms (
  id                INT IDENTITY(1,1) PRIMARY KEY,
  name              NVARCHAR(60)  NOT NULL,
  aeries_rm         NVARCHAR(20)  NULL,        -- MST.RM this room matches
  school            NVARCHAR(10)  NULL,        -- Aeries school code
  requires_approval INT           NOT NULL DEFAULT 0,  -- every pass from here needs a teacher OK
  max_out           INT           NOT NULL DEFAULT 1,  -- students out at once from this room (0 = no limit)
  active            INT           NOT NULL DEFAULT 1,
  source            NVARCHAR(20)  NOT NULL DEFAULT 'manual',
  created           BIGINT        NOT NULL
);
GO
-- Demo room: its kiosk always acts as this period, open, whatever the bell schedule says.
IF COL_LENGTH('hallpass.rooms', 'demo_period') IS NULL
  ALTER TABLE hallpass.rooms ADD demo_period NVARCHAR(10) NULL;
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ux_rooms_aeries')
  CREATE UNIQUE INDEX ux_rooms_aeries ON hallpass.rooms(school, aeries_rm) WHERE aeries_rm IS NOT NULL;
GO

-- A kiosk screen (Chromebook, Android tablet, Pi). It gets its cookie on first
-- visit, shows a pairing code, and an admin assigns it to a room.
IF OBJECT_ID('hallpass.devices') IS NULL
CREATE TABLE hallpass.devices (
  id           INT IDENTITY(1,1) PRIMARY KEY,
  token_hash   CHAR(64)      NOT NULL UNIQUE,   -- SHA-256 of the device cookie
  pair_code    CHAR(6)       NULL,              -- shown on screen until paired
  pair_expires BIGINT        NULL,
  room_id      INT           NULL REFERENCES hallpass.rooms(id),
  label        NVARCHAR(200) NULL,              -- browser description
  created      BIGINT        NOT NULL,
  paired_at    BIGINT        NULL,
  paired_by    NVARCHAR(200) NULL,
  last_seen    BIGINT        NULL,
  revoked      INT           NOT NULL DEFAULT 0
);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ux_devices_pair')
  CREATE UNIQUE INDEX ux_devices_pair ON hallpass.devices(pair_code) WHERE pair_code IS NOT NULL;
GO

-- Schools (Aeries LOC), filled by the sync. Used for names and per-school schedules.
IF OBJECT_ID('hallpass.schools') IS NULL
CREATE TABLE hallpass.schools (
  code NVARCHAR(10)  NOT NULL PRIMARY KEY,     -- Aeries school code (LOC.CD)
  name NVARCHAR(100) NOT NULL
);
GO

-- Bell schedules ("Monday", "Tue/Thu", "Minimum day") and their periods, per school.
-- school NULL = applies to every school that has no schedule of its own.
-- days = the weekdays it runs on by default, as letters M T W R F S U (Thu = R, Sun = U).
-- periods.code must match the Aeries period (FTF.STI, e.g. 'P1', or MST.PD).
IF OBJECT_ID('hallpass.bell_schedules') IS NULL
CREATE TABLE hallpass.bell_schedules (
  id     INT IDENTITY(1,1) PRIMARY KEY,
  name   NVARCHAR(60) NOT NULL,
  school NVARCHAR(10) NULL,
  days   NVARCHAR(7)  NULL
);
GO
-- Upgrade from the first version (one district-wide default schedule).
IF COL_LENGTH('hallpass.bell_schedules', 'school') IS NULL
  ALTER TABLE hallpass.bell_schedules ADD school NVARCHAR(10) NULL;
GO
IF COL_LENGTH('hallpass.bell_schedules', 'days') IS NULL
BEGIN
  ALTER TABLE hallpass.bell_schedules ADD days NVARCHAR(7) NULL;
  IF COL_LENGTH('hallpass.bell_schedules', 'is_default') IS NOT NULL
    EXEC('UPDATE hallpass.bell_schedules SET days = ''MTWRF'' WHERE is_default = 1');
END
GO

IF OBJECT_ID('hallpass.periods') IS NULL
CREATE TABLE hallpass.periods (
  id          INT IDENTITY(1,1) PRIMARY KEY,
  schedule_id INT          NOT NULL REFERENCES hallpass.bell_schedules(id) ON DELETE CASCADE,
  code        NVARCHAR(10) NOT NULL,           -- matches FTF.STI / MST.PD
  label       NVARCHAR(40) NOT NULL,           -- "Period 1", "Lunch", ...
  start_min   INT          NOT NULL,           -- minutes after midnight
  end_min     INT          NOT NULL
);
GO

-- Bell schedules made from the Aeries calendar carry the Aeries key (BSD.KY / DAY.BS; 0 = the
-- default all-periods day). The sync rebuilds them, so they aren't edited in Hall Pass.
IF COL_LENGTH('hallpass.bell_schedules', 'aeries_key') IS NULL
  ALTER TABLE hallpass.bell_schedules ADD aeries_key INT NULL;
GO

-- The Aeries school calendar: which bell schedule runs at a school on each date (from DAY;
-- NULL = holiday). Replaced every sync. A hallpass.calendar entry for the date still wins.
IF OBJECT_ID('hallpass.aeries_days') IS NULL
CREATE TABLE hallpass.aeries_days (
  school      NVARCHAR(10)  NOT NULL,
  day         DATE          NOT NULL,
  schedule_id INT           NULL REFERENCES hallpass.bell_schedules(id),
  note        NVARCHAR(100) NULL,
  PRIMARY KEY (school, day)
);
GO

-- Which schedule runs on a date, overriding the weekday default.
-- school '' = every school; schedule_id NULL = no school that day.
-- A row for a school wins over the '' row for the same day.
IF OBJECT_ID('hallpass.calendar') IS NOT NULL AND COL_LENGTH('hallpass.calendar', 'school') IS NULL
  EXEC sp_rename 'hallpass.calendar', 'calendar_v1';   -- upgrade: the key used to be the day alone
GO
IF OBJECT_ID('hallpass.calendar') IS NULL
CREATE TABLE hallpass.calendar (
  day         DATE          NOT NULL,
  school      NVARCHAR(10)  NOT NULL DEFAULT '',
  schedule_id INT           NULL REFERENCES hallpass.bell_schedules(id),
  note        NVARCHAR(100) NULL,
  CONSTRAINT pk_calendar PRIMARY KEY (day, school)
);
GO
IF OBJECT_ID('hallpass.calendar_v1') IS NOT NULL
BEGIN
  EXEC('INSERT INTO hallpass.calendar(day, school, schedule_id, note)
        SELECT day, '''', schedule_id, note FROM hallpass.calendar_v1');
  EXEC('DROP TABLE hallpass.calendar_v1');
END
GO

IF OBJECT_ID('hallpass.destinations') IS NULL
CREATE TABLE hallpass.destinations (
  id             INT IDENTITY(1,1) PRIMARY KEY,
  name           NVARCHAR(60) NOT NULL,
  needs_approval INT          NOT NULL DEFAULT 0,
  max_out        INT          NOT NULL DEFAULT 0,   -- school-wide at once (0 = no limit)
  max_minutes    INT          NOT NULL DEFAULT 10,  -- overdue after this
  sort           INT          NOT NULL DEFAULT 0,
  active         INT          NOT NULL DEFAULT 1
);
GO
-- removed = 1: taken off the admin list (kept only because old passes point at it).
IF COL_LENGTH('hallpass.destinations', 'removed') IS NULL
  ALTER TABLE hallpass.destinations ADD removed INT NOT NULL DEFAULT 0;
GO

-- Students. sid is our internal key (sent to kiosks); stu_id is the Aeries
-- permanent ID the student types or scans to prove who they are.
IF OBJECT_ID('hallpass.students') IS NULL
CREATE TABLE hallpass.students (
  sid        INT IDENTITY(1,1) PRIMARY KEY,
  stu_id     NVARCHAR(20) NOT NULL UNIQUE,
  first_name NVARCHAR(60) NOT NULL,
  last_name  NVARCHAR(60) NOT NULL,
  grade      NVARCHAR(5)  NULL,
  school     NVARCHAR(10) NULL,
  active     INT          NOT NULL DEFAULT 1,
  source     NVARCHAR(20) NOT NULL DEFAULT 'manual',
  updated    BIGINT       NOT NULL
);
GO

-- Each student's newest picture from Aeries (PIC.RB, unchanged), shown on the kiosk's confirm
-- screen. version = what it was copied from (year, size, change time), to skip unchanged ones.
IF OBJECT_ID('hallpass.student_photos') IS NULL
CREATE TABLE hallpass.student_photos (
  stu_id       NVARCHAR(20)   NOT NULL PRIMARY KEY,
  version      NVARCHAR(60)   NOT NULL,
  content_type NVARCHAR(30)   NOT NULL,
  photo        VARBINARY(MAX) NOT NULL,
  updated      BIGINT         NOT NULL
);
GO

-- Class sections: a room + period, with teachers and a roster.
-- room_override_id (set in the admin portal) wins over the Aeries room.
IF OBJECT_ID('hallpass.sections') IS NULL
CREATE TABLE hallpass.sections (
  id               INT IDENTITY(1,1) PRIMARY KEY,
  school           NVARCHAR(10)  NULL,
  aeries_se        NVARCHAR(20)  NULL,          -- MST.SE
  period_code      NVARCHAR(10)  NOT NULL,      -- MST.PD
  course           NVARCHAR(100) NULL,
  room_id          INT           NULL REFERENCES hallpass.rooms(id),
  room_override_id INT           NULL REFERENCES hallpass.rooms(id),
  active           INT           NOT NULL DEFAULT 1,
  source           NVARCHAR(20)  NOT NULL DEFAULT 'manual',
  updated          BIGINT        NOT NULL
);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ux_sections_aeries')
  CREATE UNIQUE INDEX ux_sections_aeries ON hallpass.sections(school, aeries_se) WHERE aeries_se IS NOT NULL;
GO

IF OBJECT_ID('hallpass.section_teachers') IS NULL
CREATE TABLE hallpass.section_teachers (
  section_id  INT           NOT NULL REFERENCES hallpass.sections(id) ON DELETE CASCADE,
  staff_email NVARCHAR(200) NOT NULL REFERENCES hallpass.staff(email) ON UPDATE CASCADE,
  PRIMARY KEY (section_id, staff_email)
);
GO

IF OBJECT_ID('hallpass.enrollments') IS NULL
CREATE TABLE hallpass.enrollments (
  section_id INT NOT NULL REFERENCES hallpass.sections(id) ON DELETE CASCADE,
  sid        INT NOT NULL REFERENCES hallpass.students(sid),
  PRIMARY KEY (section_id, sid)
);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_enrollments_sid')
  CREATE INDEX ix_enrollments_sid ON hallpass.enrollments(sid);
GO

-- Two students who may not be out at the same time.
IF OBJECT_ID('hallpass.no_meet') IS NULL
CREATE TABLE hallpass.no_meet (
  sid_a   INT            NOT NULL REFERENCES hallpass.students(sid),
  sid_b   INT            NOT NULL REFERENCES hallpass.students(sid),
  note    NVARCHAR(200)  NULL,
  added   BIGINT         NOT NULL,
  added_by NVARCHAR(200) NULL,
  PRIMARY KEY (sid_a, sid_b)        -- stored with sid_a < sid_b
);
GO

-- status: pending (waiting for a teacher) -> active -> ended; or denied / cancelled.
IF OBJECT_ID('hallpass.passes') IS NULL
CREATE TABLE hallpass.passes (
  id             INT IDENTITY(1,1) PRIMARY KEY,
  sid            INT           NOT NULL REFERENCES hallpass.students(sid),
  origin_room_id INT           NULL REFERENCES hallpass.rooms(id),
  destination_id INT           NOT NULL REFERENCES hallpass.destinations(id),
  section_id     INT           NULL REFERENCES hallpass.sections(id),
  period_code    NVARCHAR(10)  NULL,
  status         NVARCHAR(12)  NOT NULL,
  requested_at   BIGINT        NOT NULL,
  started_at     BIGINT        NULL,
  ended_at       BIGINT        NULL,
  max_minutes    INT           NOT NULL,
  created_by     NVARCHAR(200) NOT NULL,      -- 'kiosk:<device id>' or staff email
  approved_by    NVARCHAR(200) NULL,
  ended_by       NVARCHAR(200) NULL,          -- 'kiosk:<id>', staff email, or 'auto'
  note           NVARCHAR(300) NULL
);
GO
-- When the Google Chat "overdue" alert went out for this pass (NULL = not yet).
IF COL_LENGTH('hallpass.passes', 'overdue_alerted') IS NULL
  ALTER TABLE hallpass.passes ADD overdue_alerted BIGINT NULL;
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_passes_open')
  CREATE INDEX ix_passes_open ON hallpass.passes(status) WHERE status IN ('pending', 'active');
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_passes_sid')
  CREATE INDEX ix_passes_sid ON hallpass.passes(sid, requested_at);
GO
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'ix_passes_time')
  CREATE INDEX ix_passes_time ON hallpass.passes(requested_at);
GO

-- Readable passes for reports (Pacific time).
CREATE OR ALTER VIEW hallpass.v_passes AS
SELECT
  p.id AS pass_id, s.stu_id, s.last_name, s.first_name, s.grade,
  r.name AS from_room, d.name AS destination, p.period_code, p.status,
  CAST(CAST(DATEADD(SECOND, p.started_at % 60, DATEADD(MINUTE, p.started_at / 60, CAST('1970-01-01' AS datetime2(0))))
       AS datetimeoffset(0)) AT TIME ZONE 'Pacific Standard Time' AS datetime2(0)) AS out_local,
  CAST(CAST(DATEADD(SECOND, p.ended_at % 60, DATEADD(MINUTE, p.ended_at / 60, CAST('1970-01-01' AS datetime2(0))))
       AS datetimeoffset(0)) AT TIME ZONE 'Pacific Standard Time' AS datetime2(0)) AS back_local,
  CAST((p.ended_at - p.started_at) / 60.0 AS decimal(6,1)) AS minutes,
  p.created_by, p.approved_by, p.ended_by, p.note
FROM hallpass.passes p
JOIN hallpass.students s ON s.sid = p.sid
JOIN hallpass.destinations d ON d.id = p.destination_id
LEFT JOIN hallpass.rooms r ON r.id = p.origin_room_id;
GO
