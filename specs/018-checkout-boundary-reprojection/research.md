<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Re-project Reservations at Checkout Boundaries

Research was checked against live `main` at `ad58f64` after feature 018
specification PR #354 merged. Source locations are approximate and may move.

## Live-code findings

- `ReservationsCoordinator._async_update_data` calls
  `_publish_stale_snapshot` on any failed refresh before Home Assistant marks
  the update unsuccessful.
- `ReservationsCoordinator._async_refresh` wraps Home Assistant's refresh and
  records outcomes in a `finally` block. It is the common point after the
  resulting `data`, success flag and stale re-projection have been applied.
- `_async_accept_fetch` resolves V3 timing, then calls the pure
  `_publish_reservations` function and stores the accepted `VerifiedSnapshot`.
  The snapshot holds source records and a verified acceptance time; it does
  not store the projected sensor data.
- `_publish_stale_snapshot` calls `_publish_reservations` with the current
  time/options and loaded timezone cache, then `_sorted_publication`. Its
  `snapshot_stale` marker is distinct from Home Assistant's
  `last_update_success`.
- `_publish_reservations` applies hold filtering, the configured time window,
  listing attribution and `_project`; `_project` handles temporal statuses
  through `_checkout_outcome`.
- `_attribute_segments`, `_within_window`, `_select_segment`,
  `_verified_timezone`, and `_checkout_outcome` contain the existing inclusion,
  selection, verified-zone and feature 016 semantics needed to find a
  meaningful boundary without inventing parallel policy.
- The selected listing may be a parent listing while the selected V3 segment
  belongs to a child listing. The projection stores its resolved instants and
  local date but clears `stay`, so timer discovery must use the accepted
  source snapshot to retain the segment's true listing/timezone identity.
- `async_shutdown` already stops the coordinator and shared write-miss tasks;
  config-entry unload/disable calls coordinator shutdown. The boundary
  unsubscribe must be cancelled there.
- No boundary timer exists today. The project already depends on Home
  Assistant's event helpers; use `async_track_point_in_utc_time` for one-shot
  scheduling rather than polling or creating a task loop.
- `_verified_timezone` only returns a zone when it was explicitly supplied and
  successfully loaded. Timezone loads happen during refresh via
  `_async_timezone`; boundary scheduling/callbacks must use the existing cache
  only.

## R1 — Timer owner and publication

**Decision**: The timer belongs to `ReservationsCoordinator`; it invokes a
small re-projection method that calls the existing `_publish_reservations`
function and updates coordinator data/listeners.

**Rationale**: The coordinator owns the last verified source snapshot, zone
cache, listing window and publication function. Sensor entities do not own
freshness or timezone policy. Reusing the pure function keeps accepted, stale
and timer publications consistent.

**Alternatives considered**:

- A sensor-level timer: would duplicate per-sensor projection and could
  produce inconsistent states across reservation and financial sensors.
- A new generic polling loop: adds work and timing drift without improving
  precision.
- Calling `async_refresh` from the timer: makes an unnecessary API request and
  couples a local time boundary to Guesty's retry/backoff behavior.

## R2 — Boundary discovery inputs

**Decision**: Derive the next boundary from the currently published subset of
the accepted source snapshot. Resolve only with the loaded timezone cache,
apply existing status/window/attribution filters, and select the segment using
`_select_segment` for partial or multi-segment attributions. For the
single-record fast path, use the reservation-level checkout and its source
segment's listing timezone when present.

**Rationale**: Scanning raw records alone could schedule an untracked or
out-of-window reservation. Scanning `self.data` alone loses the V3 source
segment's listing ID after projection and can apply a parent's timezone to a
child's local date. The single-record fast path must be mirrored because
legacy/fallback records have no segment list; `_select_segment([])` is invalid
and differs from `_project`'s reservation-level handling. Reusing accepted
records and their existing selection rules provides publication equivalence
and correct timezone identity.

**Alternatives considered**:

- Schedule every raw segment: wastes events for segments that are not
  published/selected and can create several timers for one projection.
- Schedule only projected `GuestyReservation` objects: loses source listing
  identity for multi-segment child-to-parent attribution.
- Add a model field solely for timer source identity: expands a model used by
  sensors and services when the source snapshot already has the needed data.

## R3 — Timer generation and snapshot freshness

**Decision**: Keep one unsubscribe handle and increment a generation on every
cancel/replacement. Capture both the generation and `VerifiedSnapshot` object
when registering the callback. Before publication, require the generation to
match, the snapshot object to remain current, and the coordinator to remain
active.

**Rationale**: HA cancellation removes the timer, but a callback may already be
queued. Snapshot identity prevents a prior refresh's callback from
re-publishing old source data after a newer accepted refresh. A generation
protects against callbacks from a replaced timer even when the snapshot is
the same after an unsuccessful poll.

**Alternatives considered**:

- Rely only on the unsubscribe function: cannot invalidate a callback already
  queued by the event loop.
- Compare only snapshot timestamps or reservation content: timestamps are not
  a unique publication version; identical source records can still represent
  a new accepted refresh. Object identity directly tracks replacement.
- Use a task per timer: adds cancellation/shutdown complexity without
  asynchronous work at the boundary.

## R4 — Refresh integration point

**Decision**: Recompute/cancel the timer in the `finally` path of the
coordinator's `_async_refresh` override, after the superclass has completed
both success and failure handling. Timer callbacks also re-project and
recompute. After all asynchronous guest and identity work, accepted refreshes
must run the final shared publication synchronously at the current instant
before returning their data.

**Rationale**: An accepted refresh updates `self.data` and `_verified_snapshot`
inside Home Assistant's refresh. A failure updates data to a stale
re-projection before HA marks it unsuccessful. The wrapper's `finally`
therefore sees the completed state for both paths and can atomically replace
the prior timer.

The initial accepted projection is needed to identify guest lookups. If those
lookups or identity persistence cross a checkout instant, returning that
earlier projection can overwrite the timer's newer state. A final pure
projection after the awaits prevents that race without changing the accepted
snapshot or making another request.

**Alternatives considered**:

- Schedule inside `_async_fetch_reservations`: later awaits and HA assignment
  mean the new snapshot may not yet be displayed, while failures bypass that
  path.
- Schedule only from `_publish_stale_snapshot`: accepted refreshes would keep
  timers tied to old data.
- Schedule from `async_request_refresh`: requests can be debounced or
  coalesced and do not mean a publication completed.

## R5 — Verified local-midnight conversion

**Decision**: For a pending verified-zone date-only checkout C, form the next
calendar date C+1 at local `00:00` with its loaded `ZoneInfo` and convert that
aware time to UTC. Schedule only if the resulting UTC instant is strictly
after `now`.

**Rationale**: `ZoneInfo` resolves a gap/fold using the timezone's transition
rules. The candidate represents the first actual instant the local calendar
date advances; it does not create a reservation-specific checkout time or
assume a 24-hour day. A skipped date maps to the first later local date and
therefore cannot leave a past timer repeating.

**Alternatives considered**:

- Add `timedelta(days=1)` to a UTC instant: wrong across DST and skipped-date
  transitions.
- Convert all date-only checkouts to Guesty wall times: invents precision and
  violates feature 016/011 policies.
- Schedule at the next UTC midnight: not the verified listing's date boundary.

## R6 — Unverified timezone edges

**Decision**: Reuse `_checkout_outcome` to determine the current state. A
pending date C schedules 10:00 UTC on C; an indeterminate date C schedules
12:00 UTC on C+1; a past date schedules nothing.

**Rationale**: Those are exactly the transitions where the existing
UTC−12/UTC+14 classification changes. Scheduling just the next relevant edge
avoids an extra callback when the reservation's outcome does not change.

**Alternatives considered**:

- Schedule both edges for every date: correct but creates unnecessary
  publications and timer churn.
- Recalculate at generic midnight: does not match the policy's 10:00/12:00
  UTC boundaries and could change early/late.

## R7 — API calls, stale state and lifecycle

**Decision**: A boundary callback only re-projects the current accepted
snapshot, updates coordinator `data`, notifies listeners, and schedules the
next boundary. It leaves `snapshot_stale` and `last_update_success` untouched.
`async_shutdown` cancels and invalidates the timer.

**Rationale**: This preserves feature 013's publication path, feature 016's
classification and feature 013's stale-display ownership. It adds no Guesty
request and cannot make stale data an accepted/write-eligible refresh.

**Alternatives considered**:

- Mark timer data as a successful refresh: would misstate freshness and could
  bypass write guards.
- Keep timers alive after entry unload: leaks callbacks and could notify
  removed entities.
- Persist a timer/deadline: unnecessary; a process restart has no in-memory
  accepted snapshot to re-project until the normal refresh succeeds.
