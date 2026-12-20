# Observation Scheduling Tool (OST)

Open **Schedule** in the authenticated WEB console. OST works while TM and OET
are stopped. The **Executions** view displays TM's execution queue.
TM pulls executable observations directly from the SQLite database. WEB does not
need to remain running after bookings are saved, and no injector process is needed.

## Booking time

Choose a dish and a week, or select **All dishes** to see every dish together.
The combined calendar labels each slot with its dish, and the reservation list
includes a Dish column. Selecting an available slot preselects that dish in the
booking form. The calendar displays all 24 hours of each day in UTC;
the date and time fields also represent UTC, independently of your computer's
timezone. Select an available hour or choose **New booking**. Set a title and
start/end times on whole UTC hour boundaries. Longer reservations occupy
consecutive hourly blocks. New reservations must start in the future and end
within six calendar months of the current time.

Operators and administrators can create, edit and cancel any future reservation.
Viewers can inspect the calendar and booking details. The signed-in username is
recorded as the owner when creating a booking; subsequent changes retain that
owner and record the editing user in the history. Cancellation retains the
booking and its history while releasing its allocation. Select **Show cancelled**
to include cancelled entries in the weekly reservation list.

Choose **Maintenance** to make a dish unavailable during an interval. Both
maintenance and observation bookings reserve the dish and its configured
digitiser. Dishes sharing a digitiser cannot be booked concurrently. Other shared
capacity constraints, such as SDP throughput, are not modelled yet. Availability
is computed from the hourly grid and saved reservations; no job needs to generate
empty blocks as the six-month window advances.

## Observation definitions

A booking can be made before its observation is ready. Attach a JSON definition
in the reservation form when ready. The accepted wrappers are a single
`ObsModel`, an `ObsList` containing one observation, or a one-element observation
array. Use a separate booking for each observation.

OST uses the existing observation designer's supported target modes and validation.
The definition's dish must match the booking (or be unassigned). OST recalculates
planned integration time and includes the designer's setup allowance of five
minutes per expanded target. The resulting duration must fit within the booking.
This is a planning estimate, not a guarantee of visibility, weather, hardware
availability, or exact execution duration.

The database retains the uploaded definition and a validated, normalized snapshot.
Relative times and NOW tokens are interpreted against the booked start time.
The snapshot receives a unique `OST-<booking-id>` observation ID, fresh execution
state, and the booked interval. Rescheduling regenerates the snapshot against the
new interval. Editing the source file later does not change a saved booking.
The details form can download the normalized snapshot or remove its assignment.
Maintenance reservations cannot have attached observations.

## Storage and environments

By default the SQLite database is:

```text
~/.local/share/dmd2000/ost/ost.sqlite
```

The default namespace is `observatory-live`. Bookings are independent of the
selected configuration profile. The active profile supplies the dish list and
digitiser assignments used for new or edited reservations. Stored reservations
retain their dish and digitiser IDs. Changing profiles does not remove bookings;
reservations for dishes absent from the selected profile remain in storage and
are visible again when that dish is selected in a profile that contains it.

Set an explicit database path and environment for testing:

```bash
PYTHONPATH=src python -m web.web_server --profile rotation \
  --ost_database /tmp/dmd2000-ost-test/ost.sqlite \
  --ost_environment scheduling-test
```

Use the normal WEB launch arguments for entity IDs, ports and authentication as
required by your installation. `WEBHOOK_SECRET` and console accounts follow the
existing WEB setup. Equivalent environment variables are `DMD_OST_DB` and
`DMD_OST_ENV`. A separate namespace isolates reservations within one database;
a separate database additionally isolates backups and file lifecycle. Keep these
settings stable across restarts and explicitly configure them in each environment's
WEB launch definition. Switching the console's Config Profile does not switch the
OST environment. The current OST environment is shown above the calendar.

SQLite transactions serialize conflict checks and writes across threads and local
processes. Each update or cancellation requires the latest booking revision,
preventing an older browser session from overwriting another user's changes.
Shared storage code lives in `obs/ost.py`; TM's reader and reconciliation
logic live in `obs/schedule.py`. The database includes `ost_reservations` and `ost_history`; booking rows retain
definitions and immutable history entries retain the previous revisions' content.
Keep the database on a local writable filesystem. Back it up using SQLite's backup
API or copy it while both WEB and TM are stopped. No database contents are committed to Git.

Expired reservations are retained as booked/cancelled records. The UI labels a
past booking **Window ended · execution unconfirmed**; it does not invent an OET
execution outcome. TM records missed or interrupted observations in their normal
observation metadata files. The Schedule view continues to show reservations;
the Executions/Results views show execution information. Notifications and
temporary reservation holds remain future work.

## TM execution integration

TM reads a rolling **48-hour window** on startup, on **RESYNC**, and every
**60 seconds** through its existing timer/event system. Polling discovers edits
and cancellations within one minute and advances the window even when no
bookings change. Only confirmed Observation bookings with an assigned definition
enter the execution queue. Maintenance and unassigned bookings reserve resources
without creating executable observations.

TM and WEB must select the same existing database and operational environment.
Both accept `--ost_database` and `--ost_environment`, or `DMD_OST_DB` and
`DMD_OST_ENV`; their defaults match. For example, add the following arguments to
the TM launch definition alongside its normal profile, entity and endpoint settings:

```text
--ost_database /path/to/ost.sqlite --ost_environment observatory-live
```

The database must be locally accessible to both applications. Remote database
replication is not implemented. TM never creates a replacement database when a
path is missing. It reports the error and retries every minute. Use a separate
environment/database for tests. `--no_ost` explicitly disables schedule polling
and database admission checks, restoring standalone manual-injection operation.

Pending observations are reconciled by booking ID, revision and unique `obs_id`.
Executions displays the booking name first and, when different, the assigned
definition title underneath. The calendar icon at the end of each scheduled row
(**View in Schedule**) selects the booking's dish and
date and opens its details. The Schedule details also show the assigned observation
ID. Booking identity/name are carried as `booking_id` and `booking_title` in
observation metadata; `title` remains the original definition title. Existing
saved definitions are enriched with this context when TM reads the schedule.
An update replaces only work that has not been admitted for execution. Cancelled
pending observations are removed; executing and historical observations are
preserved. Manual injection merges observations by ID and never removes entries
missing from an incoming list. It cannot replace OST-managed, admitted or already
executing observations. Cancel scheduled reservations in OST; the Executions
delete operation is for manually submitted work.

Immediately before START, TM requires ready dish-manager, digitiser and SDP
connections, a successful database transaction, the latest booking revision and
resource assignments, and no competing active reservation. It inserts a permanent
admission receipt into `ost_claims`. The table records `obs_id`, booking ID/revision,
TM-instance owner, resource IDs, admission time and deadline. Its unique keys
prevent two TM instances or repeated polls from admitting the same observation.
It does **not** contain observation progress, scan results or execution outcomes.

Observation metadata (`*-obs.json`) remains authoritative for execution progress
and outcome. TM writes initial metadata before issuing execution actions and
persists workflow progress. On startup it uses the profile LaunchConfig's
`scan_store_dir` until SDP reports its live archive directory; if neither is
known, admission/recovery waits rather than guessing an archive location. Keep
the archive directory consistent for an operational environment across restarts.

Completed metadata prevents replay. Claims without a confirmed completed outcome
are treated conservatively: interrupted scheduled work is restored for abort and
cleanup when services are ready, with an explanatory metadata error. A missing or
invalid metadata file never authorizes automatic replay. Unresolved manual claims
are reported for operator review. A previous TM's claims also fence the associated
resources until their admitted deadlines. This is restart protection, not a
multi-coordinator hardware control system; run one live TM per observatory.

A late start is allowed while usable allocated time remains, even if the complete
plan no longer fits. TM establishes a hard software deadline **five seconds before**
the booking end or the next competing reservation, whichever is earlier. Change
the margin with `--ost_guard_seconds`. At the deadline OET aborts unfinished work,
requests acquisition stop and promptly releases resources. A different dish's
booking matters only when it shares the relevant digitiser. New reservations
discovered while manual work is running can shorten its deadline; deadlines are
never extended automatically. Actual hardware stop latency is not guaranteed by
the software margin and should be checked during observatory commissioning.

Expired, unclaimed observations are recorded once as **ABORTED** in metadata with
a `MISSED` reason. Their bookings remain intact. Operator restarts during the same
TM process require a fresh database check and the original admission deadline;
there is no automatic restart after a process failure. Use a new booking/observation
after reviewing an interrupted execution when necessary; do not delete claim rows
to make a past observation look new.

If SQLite becomes unavailable, an admitted observation can continue to its
established deadline and persist its metadata. Stop/release actions do not depend
on SQLite. New observations and explicit restarts require database access to
recover. The **Executions** view reports TM's schedule environment, last successful
refresh and errors through the normal telescope snapshot. Bookings remain editable
while TM is stopped; starting TM begins schedule consumption automatically unless
`--no_ost` was supplied.

## API

The WEB token-authenticated listener hosts these endpoints. The private console
proxies them under `/api/web/ost/`, enforcing sessions, operator write permissions
and CSRF protection. Direct API clients use WEB's existing token/HMAC authentication.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/ost/settings` | Environment, UTC horizon, selected profile and dish summaries |
| GET | `/api/ost/calendar?start=…&end=…&dsh_id=…` | Hourly availability and reservations; maximum range 42 days |
| POST | `/api/ost/bookings` | Create an observation booking or maintenance exclusion |
| GET | `/api/ost/bookings/<id>` | Details, original definition, snapshot, and change history |
| PATCH | `/api/ost/bookings/<id>` | Edit future reservations; requires integer `revision` |
| POST | `/api/ost/bookings/<id>/cancel` | Cancel using `{"revision": 1}` |

Creation accepts `title`, `dsh_id`, `start`, `end`, optional `type` (`BOOKING` or
`MAINTENANCE`), and optional `observation`. Times must include a timezone and are
normalized to UTC. PATCH accepts the same fields plus `revision`; omit
`observation` to retain it or pass `null` to remove it. The console sends
`X-Config-Profile` to detect a profile change during editing. Direct clients can
do the same and can identify their audit actor with `X-OST-Actor` (default `api`).
The private console sets that actor from the authenticated session, replacing any
browser-supplied value.

Responses follow WEB's `status`, `message`, `payload`/`code` JSON convention.
Conflicts and stale revisions return 409; a missing update revision returns 428;
invalid input returns 400. A cancelled or already-started reservation cannot be
edited or cancelled again. Such records remain available for inspection.
