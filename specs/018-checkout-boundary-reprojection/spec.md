<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Re-project Reservations at Checkout Boundaries

**Feature Branch**: `018-checkout-boundary-reprojection`
**Created**: 2026-11-30
**Status**: Draft
**Tracking Issue**: [#343](https://github.com/tykeal/homeassistant-guesty/issues/343)
**Related**: #297 (feature 016), #314 (feature 013), #282 (feature 011)

## Context and Problem Statement

Feature 016 evaluates a reservation's checkout outcome when the shared
reservation publication path runs. An accepted refresh or a failed-refresh
re-projection therefore publishes the correct state, but a checkout that
passes between those events remains visible in its previous state until the
next completed reservation refresh. API retry back-off can make that delay
longer than the configured scan interval.

Schedule a local re-projection of the last verified reservation data at the
next checkout boundary whose outcome can change. Update the reservation
sensor and `upcoming_reservations` without another Guesty request. Accepted
and stale data must continue to use feature 013's shared publication path;
the timer must never weaken freshness, identity or write-safety rules.

## Settled Decisions

- A boundary event re-projects only the most recently accepted verified
  snapshot through the same `_publish_reservations` path used by accepted
  refreshes and stale re-projections. It makes no Guesty API request.
- Exact checkout is past at the instant itself; schedule that exact instant
  when it is still in the future.
- For a date-only checkout with a verified listing timezone, the stay stays
  pending throughout its checkout date and becomes past at the first instant
  the listing-local date advances beyond that date. Normally this is the next
  local midnight. No checkout time is inferred.
- For a date-only checkout without a verified, loadable listing timezone,
  checkout date C becomes indeterminate at 10:00 UTC on C and past at
  12:00 UTC on C+1. These are the existing feature 016 UTC−12/UTC+14 band
  edges. No local date or exact checkout instant is invented.
- A missing or invalid checkout value, an already-past boundary, or a
  non-temporal reservation creates no timer.
- A verified timezone is only one explicitly supplied by the listing and
  already loaded successfully. A boundary callback does not load timezone
  data or perform other I/O.
- Keep at most one active boundary timer per reservation coordinator. Recompute
  it after every refresh outcome, including a failed refresh, and after each
  timer publication. Cancellation, unload and shutdown invalidate pending
  callbacks.
- A callback is bound to the snapshot for which it was scheduled. If a newer
  refresh has accepted a snapshot, an older callback cannot publish over it.
- If a refresh fails, boundary publication re-projects the same last-verified
  data and preserves its stale/unavailable status. It never marks stale data
  fresh or satisfies a write guard.
- Feature 016 classification, selection, history-window, timezone and
  precision policies; feature 013 validation and publication; and reservation
  identity, write routing and API retry behavior remain unchanged.
- No new entity, state, attribute, option, storage, request, or release is
  introduced. No release or pre-release is part of this feature.

## User Scenarios & Testing

### User Story 1 - Checkouts update without waiting for a poll (Priority: P1)

A host's automations use a reservation sensor and its
`upcoming_reservations` attribute. When a checkout boundary passes between
polls, the integration should reflect the new outcome at that boundary rather
than waiting for another API refresh.

**Why this priority**: A stale upcoming reservation can select the wrong stay
for automations. This is the issue's central latency gap.

**Independent Test**: Freeze time before each supported boundary, publish a
verified reservation snapshot, advance to the boundary without running a
refresh, and assert the sensor state and upcoming list immediately reflect
feature 016's outcome.

**Acceptance Scenarios**:

1. **Given** a timed stay with an exact checkout one minute ahead, **When**
   that instant arrives without a refresh, **Then** it is re-projected as
   `checked_out` and is no longer upcoming.
2. **Given** a date-only stay checking out today in a verified timezone,
   **When** the listing-local date first advances, **Then** the stay is
   re-projected as `checked_out` without deriving a checkout time.
3. **Given** a date-only stay checking out on date C and no verified timezone,
   **When** 10:00 UTC on C arrives, **Then** the stay becomes indeterminate
   and is excluded from upcoming; **When** 12:00 UTC on C+1 arrives, **Then**
   it is re-projected as `checked_out`.
4. **Given** there is no future boundary that changes an eligible reservation,
   **When** a publication completes, **Then** no active boundary timer remains.

### User Story 2 - Refreshes and timers cannot publish stale snapshots

(Priority: P1)

A host's refresh can complete or fail while a boundary timer is due. A timer
must never replace a more recently accepted snapshot, and a failed refresh
must continue showing the last verified data as stale.

**Why this priority**: Re-projecting an obsolete snapshot could resurrect a
reservation removed by a newer accepted refresh or overwrite its current
projection.

**Independent Test**: Arrange a timer and refresh to race, accept a newer
snapshot, then fire the prior timer callback and verify only the newer data is
published. Repeat with a failed refresh and verify stale markers remain.

**Acceptance Scenarios**:

1. **Given** an old snapshot's timer is queued and a newer refresh is accepted,
   **When** the old callback runs, **Then** it does not publish the old
   snapshot.
2. **Given** a refresh fails after a verified snapshot was accepted,
   **When** a boundary passes, **Then** that snapshot is re-projected through
   the shared publication path and remains marked stale.
3. **Given** a refresh completes at or shortly after a timer event, **When**
   both publications finish, **Then** the final state is computed from the
   newest accepted snapshot at the current time.

### User Story 3 - Timers follow entry lifecycle and time rules (Priority: P2)

A host expects timer resources to be bounded and for calendar boundaries to
respect the listing's verified timezone, including DST changes and simultaneous
checkouts.

**Why this priority**: Timers must not leak after config entry unload or
accumulate across normal polling and boundary events.

**Independent Test**: Exercise multiple overlapping checkouts, DST boundary
dates, repeated publications, entry unload and disabled-entry setup; assert
the next boundary, callback count, cancellation and absence of API calls.

**Acceptance Scenarios**:

1. **Given** several checkouts share a boundary, **When** it arrives,
   **Then** one local publication handles all of them and only one next timer
   is retained.
2. **Given** a verified-zone checkout date around a DST transition, **When**
   the next local date begins, **Then** the boundary follows the timezone's
   calendar-date change and not a fixed 24-hour duration.
3. **Given** an entry is unloaded, disabled or shut down, **When** its
   previously scheduled boundary would arrive, **Then** it cannot publish and
   no timer remains.
4. **Given** a timer event re-projects a snapshot, **When** the event runs,
   **Then** the number of Guesty API requests does not increase.

### Edge Cases

- A timer scheduled at an exact checkout must classify equality as past.
- A DST fold or gap at local midnight must use the first actual instant at
  which the listing-local date advances; it must not fabricate a reservation
  checkout instant.
- A local date skipped by a timezone transition must not result in a past
  callback or a repeated timer loop.
- A verified-zone boundary and an exact checkout can coincide; one callback
  must publish all simultaneous changes.
- An invalid/unloadable timezone follows feature 016's unverified-zone band.
- Repeated refreshes before a boundary replace, rather than accumulate, the
  timer.
- A cancelled callback that was already queued must become a no-op.
- A boundary event during request failure or while the coordinator has no
  accepted snapshot must not publish unverified data.
- The timer must not extend or bypass the configured publication history
  window.

## Requirements

### Functional Requirements

- **FR-001**: The system MUST schedule a local re-projection at the next
  checkout boundary that can change the published outcome of a currently
  published temporal reservation.
- **FR-002**: Exact checkouts MUST use their known offset-aware instant and
  MUST transition to past at that instant.
- **FR-003**: A date-only checkout with a verified timezone MUST transition
  to past at the first instant the listing-local date is after its checkout
  date. The system MUST NOT derive a reservation checkout time.
- **FR-004**: A date-only checkout without a verified timezone MUST use the
  existing feature 016 UTC−12/UTC+14 rules and MUST schedule only the relevant
  10:00 UTC on checkout date C and 12:00 UTC on C+1 band edges.
- **FR-005**: A boundary event MUST re-project verified data through the same
  feature 013 publication path used for accepted and stale data and MUST NOT
  issue a Guesty API request.
- **FR-006**: Each coordinator MUST have at most one active boundary timer.
  The next boundary MUST be recomputed after every refresh outcome and
  boundary publication; a new schedule MUST replace and cancel the prior one.
- **FR-007**: A timer callback MUST be invalidated when its schedule is
  replaced, its snapshot becomes obsolete, or the coordinator shuts down or
  unloads. A callback for an older snapshot MUST NOT publish over a newer
  accepted snapshot.
- **FR-008**: Boundary re-projection after a failed refresh MUST retain the
  last verified snapshot and its stale/unavailable semantics. It MUST NOT
  make stale data fresh or authorize a write.
- **FR-009**: Scheduling MUST use only already available listing timezone
  data. Missing, invalid or unloaded timezones MUST follow feature 016's
  unverified-zone rules without blocking or making requests.
- **FR-010**: Simultaneous boundaries MUST be handled by one projection and
  listener update. Timer scheduling MUST avoid busy loops for DST gaps,
  folds, skipped dates, or a boundary that is no longer in the future.
- **FR-011**: The feature MUST NOT change feature 016 outcome classification,
  exact-time/date precision, selection, history-window behavior, or feature
  013 validation and shared publication semantics.
- **FR-012**: The feature MUST NOT change reservation identity, write
  eligibility or routing, API retries, entity availability, sensor
  attributes, or add an API request, entity, option or persistent storage.
- **FR-013**: The timer MUST be cancelled on coordinator shutdown/unload,
  including config-entry disablement, with no later publication.
- **FR-014**: Documentation MUST describe the boundary rules and distinguish
  accepted, stale and timer-triggered publication.

### Key Entities

- **Verified reservation snapshot**: The latest accepted source records and
  associated verified data from which accepted, stale and boundary
  publications are projected.
- **Checkout boundary timer**: A replaceable, in-memory one-shot schedule for
  the earliest qualifying boundary of the current snapshot.

## Success Criteria

### Measurable Outcomes

- **SC-001**: At each tested exact, verified-local-date and unverified-band
  boundary, state and upcoming membership update on that boundary without
  waiting for a reservation scan.
- **SC-002**: No timer-triggered publication causes an additional Guesty API
  request.
- **SC-003**: In all refresh/timer race tests, no older snapshot is published
  after a newer accepted snapshot.
- **SC-004**: At most one timer is active per coordinator; all timers are
  cancelled on unload/shutdown and callbacks already queued after cancellation
  publish nothing.
- **SC-005**: Failed-refresh stale data retains its stale state through
  boundary re-projection, and all existing identity/write-safety and
  feature 016/013 tests remain green.

## Assumptions

- Feature 016's exact, verified-zone date-only and unverified-zone band
  classifications remain authoritative.
- The coordinator has the already-verified snapshot required for a boundary
  publication; a timer never creates a snapshot from API or entity data.
- Home Assistant's event-loop timer helpers can schedule aware UTC instants;
  verified local-midnight conversion must preserve calendar-date semantics
  across timezone transitions.
- Normal polling remains enabled and unchanged; timer publication is an
  additional local update, not a replacement poll or refresh interval.
