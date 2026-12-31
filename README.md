# Hall Pass

Each classroom has a screen (a Chromebook, an Android tablet, or a Raspberry Pi with a monitor) that shows
the roster of the class meeting in that room right now. A student:

1. **taps their name**,
2. **picks where they're going** (restroom, nurse, office…),
3. **confirms with their student ID**, either typed on the on-screen keypad or scanned from their ID card.

The pass starts right away, or waits for a teacher's OK if the destination or room requires one. When the student is back,
they tap their name under **Out now** (and enter their ID again) or just scan their ID card.

Teachers sign in with Google on their phone or laptop to approve requests, write passes, and mark students back.
Admins see **Who's out** school-wide (useful for drills and lockdowns), pass history, and reports.

Rooms, classes, rosters and teachers come from **Aeries** (nightly sync). Anything Aeries doesn't have, such as the library,
counseling, or a corrected room, is added in the admin area.

## Where the data lives

Hall Pass has **its own database** (SQL Server, or PostgreSQL), with every table in the `hallpass` schema.
It reads Aeries from a **local SQL copy of the Aeries tables**, or from the **Aeries API**, and never writes to Aeries.
See [Setting it up](#setting-it-up) for both setups.

Logins and the Google client come from environment variables (`.env`, see `.env.example`). Several apps on one
server can instead share **one JSON settings file**, mounted read-only at `/config/settings.json` (`SETTINGS_FILE`).
Hall Pass reads these keys from it; an environment variable that is set always wins:

| Setting | Settings file key |
|---|---|
| Hall Pass database server / login | `LocalAERIES_DBServer`, `LocalAERIES_Username`, `LocalAERIES_Password` |
| Aeries copy server / login | the same keys (set `AERIES_DATABASE` to the copy's database) |
| Google sign-in | `GoogleClientID`, `GoogleClientSecret` |
| Org-unit check | `AllowedOUs`, `ServiceAccountFile`, `AdminEmail` |
| Log server | `logserveraddress` |

Hall Pass never connects to hosted production Aeries (`*.aeries.net`) over SQL; the sync refuses to.

Reports: **Passes** (admin) filters by dates, school, room and destination and downloads the result as **CSV**
or **PDF**. The PDF has a summary (totals, minutes out, passes over the time limit, by destination, top rooms,
students with the most passes) and then the passes, up to 3,000 (the CSV has them all). Each student's page has a
**PDF (this school year)** link for their own pass history.

For your own reports, query the view `hallpass.v_passes` (Pacific times, minutes out):

```sql
SELECT last_name, first_name, from_room, destination, out_local, back_local, minutes
FROM HallPass.hallpass.v_passes
WHERE out_local >= '2027-01-01' ORDER BY out_local;
```

Requires SQL Server **2017 or newer**.

The kiosk for a room uses **that room's school's** bell schedule and calendar.

### Database login

The app creates (and later upgrades) its tables on start, so its login needs to be able to create tables in its
database (`sql/mssql/2_hallpass_database.sql` gives it `db_ddladmin`). For a tighter setup, a DBA runs `schema.sql`
once, gives the login only `SELECT, INSERT, UPDATE, DELETE ON SCHEMA::hallpass`, and sets `AUTO_CREATE_SCHEMA=0`;
after an upgrade, re-run `schema.sql`.

## Run it (Docker)

```bash
cp .env.example .env                                   # fill in: database, Aeries, Google, AERIES_SCHOOLS, ADMIN_EMAILS
docker compose run --rm hallpass python app.py check-db      # tests the connection, creates/upgrades tables
docker compose run --rm hallpass python app.py sync-aeries   # first Aeries import (prints what it did)
docker compose up -d
```

`docker-compose.yml` runs the released image (`ghcr.io/ericdano/hallpass`, see [Releases](#releases)). Put your own
site-specific settings in `docker-compose.override.yml`, which Docker Compose merges in automatically and git ignores.
For example, to join a reverse proxy's network, mount a shared settings file, or build from this folder instead:

```yaml
services:
  hallpass:
    build: .                     # build from source instead of pulling the release
    image: hallpass-local
    ports: !reset []             # no published port: the proxy reaches http://hallpass:5000
    networks: [proxy-network]
    volumes:
      - /path/to/settings.json:/config/settings.json:ro
      - /path/to/service-account.json:/config/service-account.json:ro
networks:
  proxy-network:
    external: true
```

Behind Nginx Proxy Manager: add a proxy host `hallpass.<domain>` → `http` / `hallpass` / `5000`, request an SSL
certificate, turn on **Force SSL**, and set `TRUST_PROXY=1` and `PUBLIC_URL`. Don't put an access list or auth proxy
in front of it: kiosks reach `/device` without signing in.

### Staff sign-in (Google)

1. In **Google Cloud Console → APIs & Services → Credentials**, create (or reuse) an OAuth client of type
   *Web application* and add the redirect URI `https://<your host>/auth/callback`.
2. Put its client ID and secret in `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (or the settings file).
   The first admin is `ADMIN_EMAILS`.
3. `STAFF_DOMAIN` (e.g. `yourdistrict.org`) blocks accounts from other domains.
4. Optional, and recommended: each sign-in is checked against the Google directory. The account must sit in one of the
   org units in `STAFF_OUS` (e.g. `/Staff`, or anything below it) and must not be suspended or archived.
   The lookup uses a service account with domain-wide delegation (scope `admin.directory.user.readonly`, mounted
   read-only at `/config/service-account.json`) acting as the Workspace admin in `GOOGLE_ADMIN_SUBJECT`.
   Students' accounts are refused even if one ends up on the staff list. If Google can't be reached,
   admins can still sign in and everyone else gets "try again in a minute". Every refusal is written to **Setup → Log**.

To sign in, a person must be on the staff list (teachers come from Aeries, admins are added by hand) **and** be in an allowed org unit.

**Teachers** are added automatically by the Aeries sync, so they can sign in right away and see their own rooms.
**Admins** (and office staff who should see every pass) are set on **Setup → Staff**. From the command line:
```bash
docker compose exec hallpass python app.py add-admin someone@yourdistrict.org
docker compose exec hallpass python app.py list-admins
```

## First-time setup

1. **Aeries sync** (Setup → Aeries sync): creates the schools, rooms (`MST.RM`), classes with their period, teachers, rosters,
   and a first set of bell schedules for each school (below).
2. **Bell schedules** come from the **Aeries school calendar** when your copy of Aeries has the `DAY`, `BSD` and `FTT`
   tables: every school day gets the bell schedule Aeries has for it (Tues/Thurs, Academy, finals...), holidays close the
   kiosks, and the nightly sync keeps it all current. These schedules are marked *Aeries* and can't be edited in Hall Pass.
   - `DAY`: each date's bell schedule (`DAY.BS`; 0 = the default all-periods day) and holiday code (`DAY.HO`). Dates Aeries
     doesn't list (weekends, summer) are not school days.
   - `BSD`: the schedule names. `FTT`: each flex period's times on a schedule (00:00–00:00 = doesn't meet; no row = the
     period's normal `FTF` time).
   - The sync's result lists anything that looks wrong (e.g. a 5-minute period).

   **Without those tables**, the sync builds a first set of schedules from the flex periods (`FTF`), grouped by the days in
   their description ("Period 1 M/T/TH"): **Mon** (the Monday default) and **Tue/Thu / Wed / Fri (check times)**, which need
   their times fixed and days ticked. Period **codes must match Aeries** (`FTF.STI`: `P1`, `Acad`…).
3. **Calendar** (per school): your own entries win over Aeries for that day: a rally or assembly (add your own schedule,
   copied from an Aeries one, and pick it), or *No school*. *Back to normal* returns the day to Aeries. Applied to all
   schools, a schedule is matched by name.
4. **Destinations**: e.g. Restroom (max 4 out school-wide, 8 minutes), Nurse (teacher approves), Library (teacher approves).
5. **Rules**: passes per day, no passes in the first/last N minutes, students who can't be out together.
6. **Rooms**: rename Aeries rooms if you like ("Room 214" → "Science Lab", which is safe across syncs), set how many can be out at
   once, and add non-class rooms by hand.
7. **Kiosk devices**: set up each screen (below), then pair it.

### Setting up and pairing a screen

Every screen opens `https://hallpass.<domain>/device`. The first time, it shows a **6-letter code and a QR code**.
An admin scans the QR code with their phone (signed in to Hall Pass) and picks the room, or types the code under
**Setup → Kiosk devices**. The screen switches to the room within a few seconds. To move a screen to another room: **Unpair**,
then pair it again.

| Device | How |
|---|---|
| **Chromebook** | Google Admin console → Devices → Chrome → Apps & extensions → **Kiosks** → add by URL `https://hallpass.<domain>/device`, set it to auto-launch, and put the Chromebooks in that OU. |
| **Android tablet** | Fully Kiosk Browser (or your MDM's dedicated-device mode), start URL `https://hallpass.<domain>/device`. |
| **Raspberry Pi / Linux** | `curl -fsSL https://hallpass.<domain>/kiosk-client/install.sh \| sudo bash -s -- https://hallpass.<domain>`. See [kiosk-client/README.md](kiosk-client/README.md). |

A USB barcode scanner works on any of them: it types the ID and presses Enter, which the kiosk picks up on the main screen
(scan to return, or scan to start a pass without finding your name).

### Scanning ID cards with the kiosk camera

Turn on **Setup → Rules → Kiosks can scan ID cards with their camera**. Kiosks with a camera then show
**📷 Scan my ID card** (and a camera button on the ID screen). The student holds the barcode up to the front camera;
if nothing is read in 10 seconds the kiosk goes back to the main screen and the camera turns off.

- The barcode is decoded on the device (Chrome's built-in detector on ChromeOS/Android, otherwise the bundled
  ZXing library in `static/vendor/`, Apache-2.0). No picture is sent or saved; only the ID number, as if typed.
- **Managed Chromebooks / Chrome tablets:** Admin console → Devices → Chrome → Settings → *Video input allowed URLs*:
  add your Hall Pass address (e.g. `https://hallpass.yourdistrict.org`) so the kiosk never shows a permission prompt.
- **Android (Fully Kiosk):** turn on *Web Content Settings → Enable Webcam Access* and allow Android's camera permission.
- A USB barcode scanner still works too and is faster; the camera saves buying scanners.

The kiosk header shows the room and teacher ("Room 104 – Jane Smith"): the teacher of the class meeting now, or the
teacher with the most classes in the room between periods.

### Student pictures (kiosk and Who's out)

When a student taps their name (or enters their ID), the kiosk shows their newest Aeries picture next to the confirm
step, so the teacher can see at a glance who's leaving. The nightly sync copies the pictures into Hall Pass's database
(from the `PIC` table, or the API's Student Pictures), unchanged. A kiosk only gets pictures of its own room's
students, students out from its room, and a student who just entered their ID on it. Pictures never go to Google Chat
or the log server. Turn them off under **Setup → Rules**.

**Who's out** shows a small picture next to each student who is out. Click it to see the full-size picture. Staff,
including view-only accounts, only get pictures of students who are out right now; admins can see any student's.
This has its own switch under **Setup → Rules**.

### Demo room (testing a kiosk any time)

On **Setup → Rooms**, open a room and pick a period under **Demo**. That room's kiosk then always acts as that
period, with passes open: it shows that class's roster and ignores the bell schedule, the calendar and the no-pass
minutes. The room's teacher sees that class as current on **My room**. Passes made there are real passes for real
students. Set it back to *off* when you're done.

## How the Aeries sync works

`aeries_sync.py` reads the local SQL copy of Aeries (read-only), or the Aeries API, daily at `AERIES_SYNC_TIME` (default 05:00), with **Sync now** on the admin page, or `python app.py sync-aeries`.

| Aeries | Hall Pass |
|---|---|
| `LOC` | school names (if a database has no LOC, stored names are kept and new schools show as "School <code>") |
| `STU` (`DEL=0`, `TG=''`) | students, matched on `STU.ID`, the ID students type or scan |
| `STF` + `SSE` | teachers (staff role `teacher`), matched on `STF.EM` email |
| `MST` + `CRS` + `FTF` | classes: room `RM`, course name, period `FTF.STI` (via `MST.FSQ`; flex periods, so `MST.PD` is 0) |
| `DAY` + `BSD` + `FTT` + `FTF` | bell schedules and school days from the Aeries calendar (see above) |
| `FTF` alone | first bell schedules for a school that has none, if the calendar tables aren't there |
| `MST.RM` | rooms, one per distinct room number per school, named "Room &lt;RM&gt;" |
| `SEC` (`DEL=0`) | rosters |
| `PIC` (optional) | each active student's newest picture (`PIC.RB`, highest `YR`), shown on the kiosk confirm screen |

On every run it **keeps** room names you changed, room overrides on classes, and everything you added by hand.
Students and Aeries teachers who are gone are deactivated (not deleted, so pass history stays).
If Aeries returns no students or sections, nothing changes.

Only this semester's sections are used: `MST.SM` `Y` and `F` from July to December, `Y` and `S` from January to June
(`AERIES_MST_FILTER`). Several sections in the same room and period (combined classes) show one combined roster.

## Setting it up

Hall Pass needs two things: **its own database**, where it keeps rooms, passes, rosters and settings, and
**a way to read Aeries**. Pick one of each. They're independent, but these are the two usual setups:

| | A. SQL Server + local Aeries copy | B. PostgreSQL + Aeries API |
|---|---|---|
| Hall Pass's database | SQL Server 2017+ (`DB_ENGINE=mssql`, default) | PostgreSQL 13+ in Docker (`DB_ENGINE=postgres`) |
| Aeries data | SQL copy of Aeries tables, refreshed nightly by your own job (`AERIES_SOURCE=sql`, default) | Aeries REST API with a read-only certificate (`AERIES_SOURCE=api`) |
| Files | `sql/mssql/1_aeries_local_copy.sql`, `sql/mssql/2_hallpass_database.sql`, `docker-compose.yml` | `docker-compose.postgres.yml`, `.env.postgres.example`, `schema_postgres.sql` |

Either way the Aeries sync runs every night at `AERIES_SYNC_TIME`, and the rest of Hall Pass works the same.

### A. SQL Server and a local copy of Aeries

1. **Aeries copy.** Run [`sql/mssql/1_aeries_local_copy.sql`](sql/mssql/1_aeries_local_copy.sql) on your SQL Server.
   It creates a database (`LocalAeries`; name it what you like) with the tables below, using Aeries' own column types.
   Then set up a nightly job that copies these tables from Aeries into it (SSIS, a linked server, replication, …).
   Copy every row. Hall Pass skips deleted rows and inactive students itself. Copying whole tables (all columns) is fine too.
2. **Hall Pass database and login.** Change the password in [`sql/mssql/2_hallpass_database.sql`](sql/mssql/2_hallpass_database.sql),
   then run it. It creates the `Hallpass` database and a `hallpass_app` login. That login can create and update Hall Pass's
   own tables and can **only read** the Aeries copy. The app creates its tables (`schema.sql`, schema `hallpass`) on first start.
3. **Settings.** In `docker-compose.yml` or `.env`, set `MSSQL_SERVER`, `MSSQL_DATABASE=Hallpass`, `MSSQL_USER` and `MSSQL_PASSWORD`.
   Set `AERIES_SERVER`, `AERIES_DATABASE` (the copy), `AERIES_USER` and `AERIES_PASSWORD` (the same login), and `AERIES_SCHOOLS`.
   Then follow [Run it (Docker)](#run-it-docker).

**Aeries tables to copy** (only these columns are read):

| Table | Needed? | Columns Hall Pass reads | Used for |
|---|---|---|---|
| `STU` | required | `SC, SN, ID, FN, LN, GR, TG, DEL` | students; `ID` is what they type or scan |
| `STF` | required | `ID, FN, LN, EM, DEL` | teachers, matched on email `EM` |
| `SSE` | required | `SC, SE, ID, DEL` | which teachers teach each section |
| `MST` | required | `SC, SE, PD, RM, CN, FSQ, SM, DEL` | sections: room, period, term |
| `SEC` | required | `SC, SN, SE, DEL` | rosters |
| `CRS` | required | `CN, CO, DEL` | course titles |
| `FTF` | required | `SQ, SC, STI, DE, ST, ET, YR, DEL` | period codes, names and normal times |
| `LOC` | optional | `CD, NM, DEL` | school names (otherwise "School &lt;code&gt;") |
| `DAY` | optional\* | `SC, DT, HO, BS, DEL` | school days and holidays, and each day's bell schedule |
| `BSD` | optional\* | `SC, KY, TI, DEL` | bell schedule names |
| `FTT` | optional\* | `SQ, KY, FSQ, ST, ET, DEL` | period times on each bell schedule |
| `PIC` | optional | `ID, YR, RB, SZ, DTS, DEL` | student pictures for the kiosk confirm screen (about 30 KB each; Hall Pass copies only each student's newest, and only when it changes) |

\* `DAY`, `BSD` and `FTT` go together. With all three, bell schedules and the school calendar come from Aeries.
Without them, Hall Pass makes first bell schedules from the `FTF` times, and admins set up the calendar by hand.

### B. PostgreSQL and the Aeries API

For a district without a SQL copy of Aeries. [`docker-compose.postgres.yml`](docker-compose.postgres.yml) runs two containers:
`postgres` (PostgreSQL 17, data in the `hallpass-pgdata` volume, not reachable from outside) and `hallpass`.

1. **Aeries API certificate.** In Aeries, go to **Security → API Security** and add a certificate for Hall Pass with
   **read access only** to the areas below.
2. **Settings.** `cp .env.postgres.example .env` and fill it in. Use a long random database password, your Aeries
   address (e.g. `https://yourdistrict.aeries.net/admin`), the certificate, the school codes, and a Google OAuth client
   (redirect URI `https://<your host>/auth/callback`). Keep `.env` private; it's in `.gitignore`.
3. **Start it.**
   ```bash
   docker compose -f docker-compose.postgres.yml up -d
   docker compose -f docker-compose.postgres.yml exec hallpass python app.py sync-aeries   # first import
   ```
   On first start PostgreSQL creates the tables from [`schema_postgres.sql`](schema_postgres.sql), and the app checks
   them on every start. After that the sync runs nightly. Put it behind your reverse proxy, as in [Run it (Docker)](#run-it-docker).
   Backup: `docker compose -f docker-compose.postgres.yml exec postgres pg_dump -U hallpass hallpass > hallpass.sql`.

**Read access the API certificate needs** (Hall Pass only sends GET requests):

| Aeries data | API (v5) | Used for |
|---|---|---|
| Schools | `/schools` | school names |
| Students | `/schools/{sc}/students` (pages of 1,000) | active students (blank `InactiveStatusCode`), matched on `StudentID` |
| Staff | `/staff` | teachers' names and `EmailAddress` (the Google sign-in) |
| Sections (master schedule), with section staff | `/schools/{sc}/sections` | classes: `Room`, `Period`, `Semester`; teachers from `SectionStaffMembers` (active, `EndDate` not past) |
| Student classes | `/schools/{sc}/classes` | rosters: classes active today (`DateStarted` / `DateEnded`) |
| Courses | `/courses` | course titles |
| School calendar | `/schools/{sc}/calendar` | school days and holidays |
| Bell schedules | `/schools/{sc}/BellSchedule` | period times, by date |
| Student Pictures (optional) | `/schools/{sc}/StudentPictures` (pages of 100 students) | each student's newest picture, for the kiosk confirm screen. Without this access the rest of the sync still works. The API sends every picture each night (about 30 KB each); only changed ones are saved |

Only this semester's sections are used (`Semester` `Y`+`F` from July, `Y`+`S` from January). Busy servers (HTTP 429/5xx)
are retried. A refused certificate (401/403) stops the sync and changes nothing.

The API's bell schedule has times per date but no schedule names. Days with the same periods and times become one
Hall Pass schedule, named after its weekdays: "Regular" (every weekday), "Mon/Fri", "Wed". One-off days are named by
date: "Special: Dec 16". Like calendar schedules from SQL, they're read-only in Hall Pass.

**What the PostgreSQL database holds** (schema `hallpass`; the same tables as on SQL Server):

| Filled by the nightly Aeries sync | Kept by Hall Pass |
|---|---|
| `schools`, `students`, `staff` (teachers), `sections`, `section_teachers`, `enrollments`, `rooms` (one per Aeries room), `bell_schedules` + `periods` + `aeries_days` (calendar) | `passes`, `devices` (paired kiosks), `destinations`, `no_meet`, `calendar` (manual days), `settings`, `audit`, plus anything admins add or rename |

It stores no Aeries copy. The sync reads the API and writes straight into these tables, keeping what admins changed.
Reports work the same; for your own queries use `SELECT … FROM hallpass.v_passes`.

## Google Chat notifications

Each school can post into its own Google Chat space. To set it up, an admin goes to **Setup → Notifications**:

1. In Google Chat, open the school's space (for example "Lincoln High Hall Passes"). Go to **Apps & integrations → Webhooks → Add webhook**, give it a name such as "Hall Pass", and copy the URL.
2. In Hall Pass, paste the URL into that school's **Every pass** box, its **Overdue alerts** box, or both. Click **Save**, then **Send a test message**.

Each kind of message can go to its own space. Every-pass messages are busy and work best as a record people scroll back through, for example for the office. Overdue alerts are rare and need someone to act, for example campus supervisors, who can then keep notifications on without the every-pass messages. To use one space for both, paste the same URL in both boxes. An empty box turns that kind off.

| Message | When |
|---|---|
| Every pass | A student leaves, either from a kiosk or on a pass a teacher wrote. A pass that needs a teacher's OK is posted once it's approved. Each period gets one thread ("Period 3 · Thu Dec 31"), so the space shows one line per period. |
| Overdue alert | A pass runs past its time limit. The alert is its own message, not in a thread, and Hall Pass replies to it in the overdue space when the student is back. |

Messages show the student's first name and last initial, the destination, the room and teacher, and the time. Each one ends with a link to that school's **Who's out** page (`/out?school=1`), which needs a staff sign-in. Set `PUBLIC_URL` so the link has the right address.

Each school's webhook URL is stored in Hall Pass's database. It never appears in pages or logs: they show only the space ID. Anyone who has a webhook URL can post into that space, so treat it like a password. If it leaks, delete the webhook in Chat and paste in a new one.

Google accepts about one message per second per space. Hall Pass sends from a background queue, spaces its messages out, and retries busy answers. A message that still fails is logged as `chat_failed`. Hall Pass only ever connects to `chat.googleapis.com`.

## Logging to a log server (Graylog, syslog)

Hall Pass can send every event to a log server. This is optional: with no `LOG_SERVER`, events only go to the
container log (`docker logs hallpass`). The default is syslog over UDP port 514 (Graylog's syslog input,
rsyslog, …); `LOG_SERVER` can also come from `logserveraddress` in the settings file. Sending runs on a background thread. If the log server is down,
kiosks and pages don't slow down: Hall Pass prints one warning a minute and tries again.

| Event | When |
|---|---|
| `pass_started`, `pass_requested` | a pass starts, or waits for a teacher (kiosk or staff; `source`, `override`) |
| `pass_approved`, `pass_denied` | a teacher answers a request |
| `pass_returned`, `pass_cancelled` | the student is back (kiosk or staff), or a pending request is withdrawn |
| `pass_refused` | a kiosk said no, with the `reason` (room full, blackout, no-meet, daily limit, …) |
| `pass_overdue` | a pass ran past its time limit (once per pass) |
| `pass_expired`, `pass_auto_closed` | no teacher answered in time; a pass was never closed and was ended overnight |
| `student_id_rejected`, `kiosk_id_locked` | a wrong ID was typed or scanned (`typed_id`, the tapped student); a kiosk paused after 5 |
| `kiosk_new`, `device_paired`, `device_unpaired`, `device_removed` | kiosk screens |
| `signed_in`, `sign_in_refused`, `signed_out`, `view_only_staff_added`, `sign_in_ou_check_failed` | staff sign-in (`ip`, org unit) |
| `room_changed`, `rules_changed`, `staff_added`, `calendar_changed`, `passes_exported`, `passes_pdf`, … | every admin change and report download (the same list as **Log** in the admin menu) |
| `aeries_sync` | each sync, with its result (`ERROR` if it failed) |
| `chat_failed` | a Google Chat notification couldn't be delivered (`space`, `error`) |
| `server_error` | an unexpected error on a page (path and error) |

Pass events carry `pass_id`, `student_id`, `student` and `grade` (leave names out with `LOG_STUDENT_NAMES=0`),
`school`, `room`, `destination`, `period`, `status`, and, once back, `minutes_out` and `over_limit`. Every event
has `event`, `actor` (staff email, `kiosk:<id>`, or `auto`) and, from a browser, `ip`. A syslog line looks like this:

```
hallpass: INFO pass started at kiosk | event=pass_started actor=kiosk:12 pass_id=5521 student_id=100185 student="Ava Chen" grade=10 room="Room 104" destination=Restroom period=P3
```

In Graylog, add a **Key=value pairs** extractor on the syslog input to make each `key=value` a searchable field
(for example `event:pass_refused AND room:"Room 104"`). With `LOG_PROTOCOL=gelf-udp` (a GELF input, port 12201),
the fields arrive already split, as `_event`, `_student_id`, …

| Variable | What it does |
|---|---|
| `LOG_SERVER` | log server host or `host:port`; empty = off (settings file: `logserveraddress`) |
| `LOG_PROTOCOL` | `syslog-udp` (default), `syslog-tcp`, `gelf-udp` or `gelf-tcp` |
| `LOG_PORT` | default 514 (syslog) or 12201 (GELF) |
| `LOG_FACILITY` | syslog facility, default `user` (e.g. `local0`) |
| `LOG_STUDENT_NAMES` | `0` sends student IDs only, no names or grades |
| `LOG_STDOUT` | `0` stops printing events to the container log |

## Releases

Release images are published to GitHub Container Registry for `linux/amd64` and `linux/arm64`:

| Image tag | What it is |
|---|---|
| `ghcr.io/ericdano/hallpass:1.2.3` | exactly that release |
| `ghcr.io/ericdano/hallpass:1.2` / `:1` | the newest 1.2.x / 1.x (fixes and features, nothing that needs action) |
| `ghcr.io/ericdano/hallpass:latest` | the newest release |

**Using a release.** Set `HALLPASS_VERSION` in `.env` (e.g. `1.2` for fixes but no surprises), then
`docker compose pull && docker compose up -d`. Hall Pass updates its database tables on start. Read
[CHANGELOG.md](CHANGELOG.md) before a new MAJOR version. To go back, set the previous version and run the same
commands. Staff pages show the running version at the bottom, and the container log prints it at start.

**Making a release** (maintainers):

1. Add a `## [1.2.0] - <date>` section to `CHANGELOG.md` and commit it to `main`, then push.
2. Run `scripts/release.sh 1.2.0`. It tags `v1.2.0`, pushes the tag, and, with `GITEA_TOKEN` set, creates the
   Gitea release page with those notes.
3. The Gitea push mirror copies the tag to GitHub, where `.github/workflows/release.yml` builds the image and
   creates the GitHub release. Every push to `main` also runs a build check (`.github/workflows/build.yml`).

## Settings (environment variables)

| Variable | What it does |
|---|---|
| `SETTINGS_FILE` | optional shared JSON settings file in the container (default `/config/settings.json`) |
| `MSSQL_SERVER` / `MSSQL_DATABASE` | Hall Pass's SQL Server (`host,port`) and database (default `Hallpass`) |
| `MSSQL_USER` / `MSSQL_PASSWORD` | its SQL login |
| `MSSQL_ENCRYPT` / `MSSQL_TRUST_SERVER_CERTIFICATE` | connection encryption (defaults `yes` / `yes`) |
| `AUTO_CREATE_SCHEMA` | `0` stops the app from creating its tables |
| `DB_ENGINE` | Hall Pass's database: `mssql` (default) or `postgres` |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` | PostgreSQL server, port and database (defaults `postgres` / `5432` / `hallpass`) |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_SSLMODE` | its login (default user `hallpass`) and SSL mode (default `prefer`) |
| `AERIES_SOURCE` | where Aeries data comes from: `sql` (default, the tables) or `api` |
| `AERIES_API_URL` / `AERIES_API_CERT` | Aeries address and read-only API certificate (for `api`) |
| `AERIES_SERVER` / `AERIES_DATABASE` | where the local copy of the Aeries tables is read (`host,port` / database) |
| `AERIES_USER` / `AERIES_PASSWORD` | read-only login for that database |
| `AERIES_SCHOOLS` | school code(s) to import, comma-separated |
| `AERIES_SYNC_TIME` | daily sync time, 24-hour `HH:MM`; empty = only by hand |
| `AERIES_MST_FILTER` | `auto` (default: this semester), `none`, or your own SQL on `MST m`, e.g. `AND m.SM IN ('Y','S')` |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth client |
| `STAFF_DOMAIN` | only Google accounts from this domain can sign in |
| `STAFF_OUS` | Google org units allowed to sign in, comma-separated; empty = no directory check |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | service account with domain-wide delegation (default `/config/service-account.json`) |
| `GOOGLE_ADMIN_SUBJECT` | Workspace admin the service account acts as |
| `ADMIN_EMAILS` | first admin(s); used only while there are no admins |
| `TZ` | time zone, e.g. `America/Los_Angeles` |
| `ORG_NAME` | name shown in the header |
| `PUBLIC_URL` | the address kiosks and phones use, if the server sees a different hostname |
| `TRUST_PROXY` | `1` behind Nginx Proxy Manager |
| `LOG_SERVER`, `LOG_PROTOCOL`, … | optional log server, see [Logging to a log server](#logging-to-a-log-server-graylog-syslog) |
| `DEV_LOGIN` | **testing only**: `1` allows signing in as any staff email without Google |

## Things to know

- Destination limits ("4 in the restroom at once") count each school separately.

- **Kiosks only allow passes during a period**, outside the first/last N minutes (Rules). Teachers can write a pass any time.
- **Pending requests** expire after 10 minutes. **Passes left open** overnight are closed automatically and marked *auto*.
- **Wrong IDs**: after 5 wrong IDs in 2 minutes, a kiosk pauses ID entry for a minute.
- **Teachers** see passes from rooms where they teach any class. Admins see everything.
- **Privacy**: kiosks show first name + last initial (full last name only if two students would look the same).

## Try it without Aeries

```bash
docker compose run --rm hallpass python app.py demo-data
```
This loads three rooms, 75 made-up students (IDs 100000, 100037, 100074, …), three demo teachers, and an
*All day (demo)* schedule on today's date so the kiosk works whenever you test. Only use it on an empty database.

## License

[MIT](LICENSE). Bundled: ZXing barcode library (`static/vendor/`), Apache-2.0.
