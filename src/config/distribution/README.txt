JODRELL BANK – 60-SECOND GALACTIC SKY SURVEY
============================================
Valid UTC dates: 17–27 December 2026 inclusive.
Site: Jodrell Bank Moonhut (53.234090 N, 2.305533 W).
Survey grid: l=0,5,...,355 deg; b=-85,-80,...,85 deg; each Galactic pole counted once.
The 20-degree geometric transit limit gives 1608 unique accessible grid positions.
This package schedules 1600 in 36 hourly definitions, plus two in separate short
supplemental definitions: 1602/1608 (99.63%). Six marginal points excluded;
see unobserved_grid_points.csv. This is a near-complete grid sampling of the
geometrically accessible sky, not of all 4pi steradians.

HOW TO USE
----------
hourly_json contains 36 independent hourly ObsModel JSONs.
Coverage numbers 01–24 form a first chronological pass (one file per UTC hour).
Coverage 25–36 are further sky regions to be executed at their filename's UTC hour
on subsequent days. Files may be run in any order provided the UTC time is correct.
Coverage 37–38 are SHORT supplemental edge scans; launch at the specified HHMM UTC
minute, not simply at the beginning of the hour. The narrow timing windows make
them sensitive to delays. These are optional, and each contains one LOAD and one sky scan.
Example: obs_sky_survey_0000_utc_coverage_01.json is scheduled for 00:00 UTC.
All relative scheduling fields use start +00:00:10 after submission; the UTC time
is in the filename/title/manifest, NOT encoded as an absolute launch time.
Clock times are UTC (also GMT in December). Do not execute outside the date window
without rechecking visibility.

Each JSON uses the supplied schema and instrument settings:
* LO = 1420405000 Hz, bandwidth = 1000000 Hz, sample rate = 6000000 samples/s.
* Gain 35, spectral_resolution 4096, dsh_id dish003, sidereal tracking.
* One LOAD (target index 0), 60 s, sharing first H3T_1420 science coordinates.
* Every later target is 60 s, H3T_1420 and SIDEREAL_TRACK.
* Airspy device selection is external; supplied JSON has no SDR selection property.
* total_integration_time is science-only, following the supplied file's convention.
* estimated_slewing_time is the conservative sum of in-file slew estimates,
  excluding the initial slew during LOAD and settling allowances.
* Regular estimated_observation_duration = 01:00:00; edge scan = 00:03:00.
  Template relative end = 01:00:10 / 00:03:10.
* The remaining original instrument and metadata fields are retained.

TIMING AND SAFETY
------------------
Every regular file contains 36–46 science pointings plus a 60s LOAD. The timing
model assumes submission at its indicated hour/minute, relative LOAD start 10 s,
LOAD duration 60 s, up to 10 s feed-switch allowance, science integration 60 s,
conservative estimated direct-axis slew and 5 s settling between targets. A 30 s
margin is reserved at the end of each regular hour. Actual file timing may differ.
Initial motion during LOAD is NOT assumed to fit from arbitrary prior mount
position. Preposition the telescope if necessary: one minute at 1.5 deg/s is
only 90 degrees on a single axis. Verify that the dish is on target before
acquiring science data. No inter-file slews are included in the estimates.
For a sequence of files, check the next starting target and move in the idle
time before launch as necessary. The manifest includes modelled inter-file
transition advice for consecutive hours in the suggested passes. In particular,
coverage 16 to 17 is not guaranteed back-to-back with the conservative
no-shortway slew estimates; run on separate days or confirm preposition timing.
Do not allow long gaps/late starts inside a file.
The two supplemental edge scans have small visibility windows; follow exact
filename times and pre-position before LOAD.

MODEL AND VALIDATION
--------------------
Targets are selected for geometric elevation 20.25–79.5 deg with guard
against requested 20–80 limits, using precessed Galactic-to-equatorial
coordinates and GMST, UTC as approximate UT1; refraction, local obstructions
and motor dynamics not modelled. Ordered targets on the 5-degree coordinate grid
are grouped by common visibility and optimised for small direct Alt/Az slews.
Some interpoint links jump to a nonadjacent grid position; 5 degree refers to the
survey lattice, not a guarantee of the angular separation of every successive scan.
Direct-axis slew model: conservative worst-case no-shortway sum of azimuth and
altitude changes divided by the 1.5 deg/s rate, with allowance for sky motion
and rounding, plus 5 s settling. Target tracks screened for 0/360 azimuth jumps.
All 11 dates and target scan windows checked at 10-second resolution, including
earliest possible start and conservative latest end. Modelled range: 20.256 to
78.822 deg, including LOAD target directions. Maximum individual intra-file slew
allowance (excluding settling) 112.6 s. Total conservative intra-file
slew allowance approximately 3.84 h. Summed upper duration
(assuming no start delay or additional setup) 33.55 h;
reserve 36 independent hourly blocks plus two short edge scans. Actual on-sky
integration time = 1602 min = 26 h 42 min; LOAD 38 min.
These are modelled target coordinates and estimates, not guarantees of physical
mount motion or actual acquisition success. Run a simulated observation and
verify the 60s sensitivity and hardware overhead before unattended observing.
The relative scheduler does not itself force the modelled intertarget timing.

FILES
-----
coverage_manifest.csv: each file, coverage number, UTC launch time, number of
science scans, first/last target, elevation ranges and conservative time budget.
master_schedule.csv: one row per target/config including LOAD; estimated timing
relative to launch and modelled elevation ranges.
sky_coverage_1min.png: geographic distribution of all scheduled Galactic grid points.
unobserved_grid_points.csv: the six near-horizon targets lacking robust windows.
