# Scheduled offset-scan acquisition

TM coordinates `OFFSET_SCAN` targets using a shared future UTC epoch. It first
configures the radio/SDP and slews the dish to its initial offset. The target
sent to DM has `scan.wait_for_start: true`, so reaching READY reports preparation
without advancing the trajectory. Once configuration is complete, TM chooses
UTC now plus two seconds and queues the dish and digitiser requests together.

The lead is `ObservationExecutionTool.OFFSET_START_LEAD_SECONDS`, default 2.0.
The chosen epoch is retained in the observation target's `scan.start` and logged
by TM, DM and DIG. Consecutive integrations on the same target continue the
existing trajectory and acquisition instead of choosing another epoch.

## DM request

Send a normal TM–DM property-set request to the dish entity:

```json
{
  "msg_type": "req",
  "action_code": "set",
  "property": "scan_start",
  "value": {
    "obs_id": "ODT-example",
    "tgt_idx": 0,
    "start_utc": "2026-11-30T12:00:02+00:00"
  }
}
```

The observation/target must match the configured OFFSET_SCAN, and the dish must
be READY in OPERATE. The start must still be future when accepted. Repeating
the same request acknowledges the existing arm without resetting its epoch.
DM uses a dedicated timer rather than waiting for the next driver poll and
preserves the requested epoch when calculating offset elapsed time.

Stop/mode changes invalidate the arm; cleared or replaced targets cannot be
started by an old queued event. Controller polling pauses while an armed dish
waits READY, avoiding a blocking STATUS command across the start deadline.

## DIG request

The existing `scanning` property accepts an optional `start_utc` in its value:

```json
{
  "msg_type": "req",
  "action_code": "set",
  "property": "scanning",
  "value": {
    "obs_id": "ODT-example",
    "tgt_idx": 0,
    "freq_scan": 0,
    "start_utc": "2026-11-30T12:00:02+00:00"
  }
}
```

Omitting `start_utc` retains immediate acquisition. An explicit start requires
an ISO datetime with a timezone; timezone offsets are normalised to UTC. A new
request whose epoch has already passed is rejected rather than silently
starting an unsynchronised observation.

For `airstream`/`rtlstream`, DIG resets and primes the backend immediately.
The producer continuously drains and discards pre-roll, shortening its last
pre-roll read towards the deadline. This avoids collecting stale FIFO samples
while waiting. The first recorded producer read starts at or after the epoch;
pre-roll does not advance SDP's read counter. Missing the preparation deadline
raises an error. Other backends gate their read timers until the requested
epoch. Early timers reschedule without reading; stop/disconnect invalidates
queued sample events through the existing generation mechanism.

RTL hardware reads round up to whole 512-byte USB packets (256 complex samples),
including the shortened final pre-roll read. Additional pre-roll/settling
samples are discarded; extra samples in ordinary producer chunks remain in the
ring for the next consumer block, preserving continuity and block sizes.

`start_utc` is control metadata and is excluded from the `scanning` identity
sent to SDP. Recorded `read_start`/`read_end` remain measured host read times,
so they can be compared with the requested trajectory epoch.

## Deployment and verification

Restart **TM, DM and DIG** with the updated code. Existing profile templates do
not need changes. Sidereal/non-sidereal tracking, drift scans and five-point
scans retain their existing start sequencing. Direct DM users can omit
`wait_for_start` to retain the original immediate offset-scan behaviour.

The two computers must have synchronised UTC clocks. This is software scheduling,
not a shared hardware trigger: OS scheduling, controller rate limiting and
servo following still affect physical pointing. After an offset test, compare
the common epoch with the first saved sample's `read_start`, the DM start-event
log timestamp, and timestamped controller feedback. Check both forward and
reverse sweeps. One-second integrations average over a window rather than
measuring an instantaneous position.

If preparation misses the epoch, the subsystem reports an error so TM can abort
the observation instead of silently starting the two systems at different times.
