-- Hall Pass: the local copy of Aeries that the SQL sync reads (AERIES_SOURCE=sql, the default).
--
-- Run once in SSMS (or sqlcmd) on your SQL Server, then point your nightly copy job at these
-- tables. Hall Pass only ever SELECTs from them. The database name is up to you: set it as
-- AERIES_DATABASE (examples here use "LocalAeries").
--
-- These are only the columns Hall Pass reads, with Aeries' own types. Copying whole tables
-- (every column) works just as well. Copy every row: deleted rows (DEL = 1) and inactive
-- students (TG <> '') are skipped by Hall Pass itself.
--
-- Required:  STU, STF, SSE, MST, SEC, CRS, FTF
-- Optional:  LOC             school names (without it schools show as "School <code>")
--            DAY, BSD, FTT   school calendar + bell schedules (all three, or schedules are
--                            guessed from FTF period times and set up by hand)
--            PIC             student pictures for the kiosk confirm screen (~30 KB each)

CREATE DATABASE LocalAeries;
GO
USE LocalAeries;
GO

-- Students. ID = permanent student ID (what students type or scan); SN = number at the school.
CREATE TABLE dbo.STU (
  SC  smallint      NOT NULL,    -- school code
  SN  int           NOT NULL,    -- student number (joins to SEC.SN)
  ID  int           NOT NULL,    -- permanent ID
  FN  nvarchar(100) NOT NULL,    -- first name
  LN  nvarchar(100) NOT NULL,    -- last name
  GR  smallint      NOT NULL,    -- grade
  TG  varchar(1)    NOT NULL,    -- inactive tag ('' = active)
  DEL bit           NOT NULL
);
CREATE INDEX ix_stu ON dbo.STU (SC, SN);

-- Staff. EM = the email staff sign in with (Google), matched lower-case.
CREATE TABLE dbo.STF (
  ID  int          NOT NULL,
  FN  varchar(20)  NOT NULL,
  LN  varchar(50)  NOT NULL,
  EM  varchar(255) NOT NULL,
  DEL bit          NOT NULL
);
CREATE INDEX ix_stf ON dbo.STF (ID);

-- Section staff: which staff teach each section (co-teachers included).
CREATE TABLE dbo.SSE (
  SC  smallint NOT NULL,
  SE  smallint NOT NULL,
  ID  int      NOT NULL,           -- STF.ID
  DEL bit      NOT NULL
);
CREATE INDEX ix_sse ON dbo.SSE (SC, SE);

-- Master schedule: one row per section.
CREATE TABLE dbo.MST (
  SC  smallint   NOT NULL,
  SE  smallint   NOT NULL,         -- section number
  PD  smallint   NOT NULL,         -- period (used when FSQ doesn't point to a flex period)
  RM  varchar(6) NOT NULL,         -- room number -> Hall Pass rooms
  CN  varchar(6) NOT NULL,         -- course number -> CRS
  FSQ int        NOT NULL,         -- flex period -> FTF.SQ
  SM  varchar(1) NOT NULL,         -- term: Y (year), F (fall), S (spring)
  DEL bit        NOT NULL
);
CREATE INDEX ix_mst ON dbo.MST (SC, SE);

-- Student classes (rosters).
CREATE TABLE dbo.SEC (
  SC  smallint NOT NULL,
  SN  int      NOT NULL,           -- STU.SN
  SE  smallint NOT NULL,           -- MST.SE
  DEL bit      NOT NULL
);
CREATE INDEX ix_sec ON dbo.SEC (SC, SN);

-- Courses (titles shown on rosters).
CREATE TABLE dbo.CRS (
  CN  varchar(6)   NOT NULL,
  CO  nvarchar(30) NOT NULL,       -- course title
  DEL bit          NOT NULL
);
CREATE INDEX ix_crs ON dbo.CRS (CN);

-- Flex periods: code (STI, e.g. 'P1'), name and normal times, per school year.
CREATE TABLE dbo.FTF (
  SQ  smallint    NOT NULL,
  SC  smallint    NOT NULL,
  STI varchar(6)  NOT NULL,        -- period code
  DE  varchar(50) NOT NULL,        -- description
  ST  datetime    NULL,            -- start time (date part ignored)
  ET  datetime    NULL,            -- end time
  YR  varchar(9)  NOT NULL,        -- school year, e.g. '2026-2027'
  DEL bit         NOT NULL
);
CREATE INDEX ix_ftf ON dbo.FTF (SQ);

-- Optional: school names.
CREATE TABLE dbo.LOC (
  CD  smallint     NOT NULL,       -- school code
  NM  nvarchar(60) NOT NULL,       -- school name
  DEL bit          NOT NULL
);

-- Optional (with BSD and FTT): the school calendar, one row per school date.
CREATE TABLE dbo.DAY (
  SC  smallint   NOT NULL,
  DT  datetime   NULL,             -- the date
  HO  varchar(1) NOT NULL,         -- holiday code ('' = school day)
  BS  int        NOT NULL,         -- bell schedule key (BSD.KY; 0 = all periods at normal times)
  DEL bit        NOT NULL
);
CREATE INDEX ix_day ON dbo.DAY (SC, DT);

-- Optional: bell schedule names.
CREATE TABLE dbo.BSD (
  SC  smallint    NOT NULL,
  KY  smallint    NOT NULL,        -- bell schedule key
  TI  varchar(50) NOT NULL,        -- name, e.g. 'Minimum Day'
  DEL bit         NOT NULL
);

-- Optional: a flex period's times on a bell schedule (00:00-00:00 = doesn't meet that day;
-- no row = the period's normal FTF time).
CREATE TABLE dbo.FTT (
  SQ  smallint NOT NULL,
  KY  smallint NOT NULL,           -- BSD.KY
  FSQ smallint NOT NULL,           -- FTF.SQ
  ST  datetime NULL,
  ET  datetime NULL,
  DEL bit      NOT NULL
);
CREATE INDEX ix_ftt ON dbo.FTT (FSQ);
GO

-- Optional: student pictures, one row per student per school year (Hall Pass uses the newest).
-- Aeries' PIC also has TH, SM, MD, LG, XL (smaller copies); Hall Pass doesn't need them.
CREATE TABLE dbo.PIC (
  ID  int            NOT NULL,     -- STU.ID
  YR  smallint       NOT NULL,     -- school year
  RB  varbinary(max) NULL,         -- the picture (JPEG)
  XT  varchar(255)   NOT NULL,     -- file extension
  SZ  int            NOT NULL,     -- size in bytes
  DEL bit            NOT NULL,
  DTS datetime       NULL          -- last changed
);
CREATE INDEX ix_pic ON dbo.PIC (ID, YR);
GO

-- Example nightly refresh of one table from a linked server pointing at your Aeries database
-- (repeat per table, or use your own SSIS / replication job):
--   TRUNCATE TABLE dbo.STU;
--   INSERT dbo.STU (SC, SN, ID, FN, LN, GR, TG, DEL)
--   SELECT SC, SN, ID, FN, LN, GR, TG, DEL FROM [AERIES-LINK].[DST26000YourDistrict].dbo.STU;
