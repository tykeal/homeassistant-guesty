<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Re-project Reservations at Checkout Boundaries

**Branch**: `018-checkout-boundary-reprojection` | **Date**: 2026-11-30
| **Spec**: [spec.md](spec.md)
**Tracking Issue**: [#343](https://github.com/tykeal/homeassistant-guesty/issues/343)

## Summary

Publish changes in reservation checkout outcome at the next known checkout
boundary without polling Guesty. Add one replaceable Home Assistant
point-in-time timer to `ReservationsCoordinator`, and have both failed-refresh
and timer-driven re-projection use the existing pure `_publish_reservations`
function. Bind scheduled callbacks to a timer generation and the exact
`VerifiedSnapshot` instance so replaced schedules and older snapshots cannot
publish.

Boundary discovery uses the same already-resolved segment data, listing
attribution, history-window check, and segment-selection rules as publication.
It schedules the earliest future exact checkout, verified-zone local date
advance, or unverified-zone band edge. One callback re-projects all simultaneous
changes, notifies listeners once, and recomputes the next boundary.

## Technical Context

**Language/Version**: Python 3.14.2+
**Primary Dependencies**: Home Assistant 2026.4.0+, httpx 0.28+; standard
library `datetime`/`zoneinfo`
**Storage**: None; timer and generation are coordinator-local in-memory state
**Testing**: pytest, pytest-homeassistant-custom-component, pytest-freezer;
`uv`
**Target Platform**: Home Assistant custom integration
**Project Type**: Python integration
**Performance Goals**: One bounded scan of the accepted snapshot after each
refresh outcome and boundary; no network request or blocking work at a boundary
**Constraints**: Exact-time/date precision and publication behavior remain
feature 016/013-owned; last-verified/stale and write safety are unchanged;
timer is cancelled on shutdown/unload
**Scale/Scope**: `coordinator.py`, focused coordinator tests, README, agent
context line, and one Reno fix note; no model, option, storage, entity, API,
or migration changes

## Constitution Check

**Pre-research gate: PASS.**

- **Code quality/TDD**: Add frozen-time boundary and lifecycle tests before
  production changes. Run the focused coordinator/sensor tests, full suite,
  Ruff, mypy, and pre-commit.
- **API boundary**: Timer code lives in the coordinator and never calls the
  API client. It uses only accepted records and existing verified timezone
  cache entries.
- **Safety**: No timer-created data can satisfy freshness or identity/write
  guards. Failed-refresh data remains stale.
- **Performance**: One timer per coordinator; one local projection per event;
  no polling interval change, retries, or blocking timezone load.
- **Compatibility**: No entity, state, attribute, option, storage format, or
  reservation DTO change.
- **Phased development**: Tests first, then coordinator integration, then
  docs/release note, with green gates at each stage.
- **Licensing and delivery**: New documents carry SPDX headers. The Reno note
  is a separate commit and task checkboxes are a separate final commit.

## Phase 0 — Research Findings

[research.md](research.md) records the current call paths, boundary semantics,
alternatives and race analysis. Its findings were verified against `main` at
`ad58f64` after the specification PR merged.

Key constraints:

1. `_publish_reservations` is already shared by accepted and stale projection;
   preserve it as the sole classification/projection path.
2. `_verified_snapshot` stores accepted source reservations; boundaries must
   use that snapshot, not data retained by a sensor or an unverified fetch.
3. Use current attribution, window and segment selection when finding a
   published projection's boundary, so an excluded or untracked segment does
   not create a needless timer.
4. A callback must validate its schedule generation and snapshot identity
   immediately before publishing.
5. Date-only local boundaries are calendar transitions. Convert the next
   local date boundary through the verified `ZoneInfo`; do not add a fixed
   24-hour duration or derive a checkout time.

## Phase 1 — Design

### Coordinator timer

Add `_checkout_boundary_unsub: Callable[[], None] | None` and a monotonically
increasing `_checkout_boundary_generation` to `ReservationsCoordinator`.
`_schedule_checkout_boundary()` first cancels the existing unsubscribe,
advances the generation, and exits when shutdown/stopping, without an accepted
snapshot, or without displayed data. Otherwise it computes the earliest future
boundary from the current accepted snapshot and registers exactly one
`async_track_point_in_utc_time` callback.

Boundary discovery resolves the snapshot using only the already-loaded
`_zone_cache`, then applies the same status, history window, attribution and
segment choice as `_publish_reservations`/`_project`. It mirrors `_project`'s
single-record fast path for legacy and single-segment records, using the
reservation-level checkout and, when present, its segment's listing timezone.
It calls `_select_segment` only for partial or multi-segment projections.
This keeps the source segment's timezone identity without asking
`_select_segment` to choose from the empty segment list used by legacy records.
It considers only temporal reservations whose selected projection can still
change:

- exact aware `check_out`: schedule the instant when it is later than `now`;
- verified local checkout date C: schedule local midnight at the start of
  C+1, converted to UTC through the verified zone, when the outcome is still
  pending;
- unverified local checkout date C: when pending, schedule 10:00 UTC on C;
  when indeterminate, schedule 12:00 UTC on C+1.

All candidates are compared in UTC; use the earliest strictly-future instant.
The local date construction must follow `ZoneInfo` calendar semantics at
midnight transitions and skip past candidates. Coincident boundaries coalesce
to one timer event.

The callback receives the captured generation and snapshot. It returns without
publishing if the coordinator is shutting down/stopping, the generation no
longer matches, or `self._verified_snapshot` is no longer that same object.
Otherwise it re-projects at the current UTC instant with the shared
`_publish_reservations` function, retains `snapshot_stale` and
`last_update_success`, notifies listeners once, then schedules the next
boundary. It makes no API call.

An accepted fetch first projects to discover guest IDs and resolve guest
details. After all awaited guest and identity work, it MUST run
`_publish_reservations` again at the current UTC instant and return that
projection. Otherwise an exact checkout could pass during a slow guest lookup,
then an older pending result could overwrite a correct timer publication. The
final pass is synchronous and makes no additional request.

`_async_refresh` recomputes the timer in its `finally` path after Home
Assistant has applied either a successful result or a failed-refresh stale
projection. This ensures both outcomes replace the previous timer, including
an accepted snapshot replaced just before a queued old callback. The callback
also checks snapshot identity, so cancellation races are harmless.

Extract the body of `_publish_stale_snapshot` into a shared
`_reproject_snapshot(snapshot, now)` method. The failed-fetch path calls it and
continues to set stale state as today; the boundary path calls the same method
without changing the coordinator's stale/fresh state. If re-projection fails,
retain existing fail-safe behavior and do not schedule from unavailable data.
`async_shutdown` cancels the timer and increments the generation before
delegating to Home Assistant.

### Documentation and delivery

- Add a README section explaining exact, verified local-date and unverified
  band-edge updates, including that scheduled publication uses the last
  verified snapshot and does not fetch.
- Update `.github/copilot-instructions.md` Recent Changes for feature 018;
  Active Technologies do not change.
- Add a single Reno `fixes` note for #343 in its own implementation commit.
- Flip `tasks.md` checkboxes in a separate final implementation commit only
  after local validation, green CI, signature verification and completion of
  the remaining tasks.

## Constitution Check — post-design gate

**PASS**. The design adds one non-persistent one-shot timer and uses the
existing publication function. No new request, cache, storage, option, status,
attribute, or write authorization is introduced.

## Project Structure

### Documentation (feature 018)

```text
specs/018-checkout-boundary-reprojection/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   └── checkout-boundary-publication.md
├── checklists/
│   └── requirements.md
└── tasks.md
```

### Source and tests (implementation)

```text
custom_components/guesty/
└── coordinator.py          # replaceable timer and shared re-projection
README.md                   # checkout boundary behavior
tests/
├── test_coordinator.py     # boundaries, freshness, stale and lifecycle
└── test_init.py            # config-entry unload cancellation
releasenotes/notes/
└── checkout-boundary-reprojection-343-<hex>.yaml
```

**Structure Decision**: Keep timer ownership with `ReservationsCoordinator`,
which owns both the accepted snapshot and the shared publication path. No new
module or persistent entity is needed.

## Implementation Phases

Each implementation phase ends with the full unit suite, Ruff, mypy and
pre-commit passing before the next phase begins. This keeps the task phases
aligned with the constitution's phased-development gate.

1. **Boundary publication**: Add tests for exact checkout, verified local-date,
   unverified 10:00/12:00 edges, simultaneous boundaries, and source/timezone
   selection. Implement candidate calculation, one-shot registration and
   callback publication. Run the phase gate before freshness work.
2. **Freshness and races**: Test refresh work spanning checkout, obsolete
   queued callbacks and failed-refresh stale data. Add the final current-time
   accepted projection, generation/snapshot checks, refresh-outcome timer
   recomputation and the shared stale/timer re-projection helper. Run the phase
   gate before lifecycle work.
3. **Entry lifecycle**: Test repeated replacement, no-candidate cancellation,
   shutdown and the real config-entry unload path. Ensure disabled/unloaded
   entries cannot publish from a cancelled or already-queued callback. Run the
   phase gate before documentation.
4. **Documentation and delivery**: Add README and agent-context updates, add
   the Reno note in a separate commit, run full quickstart/pre-commit checks,
   and leave task checkbox updates for the final commit.

## Validation Plan

- Freeze time before and at an exact checkout; timer event changes the
  projection at equality and causes no Guesty call.
- Check verified-zone date C is pending on C and past at the first instant
  local date becomes C+1; cover zones ahead/behind UTC, DST gap/fold, and a
  skipped local date.
- For an unverified date-only C, check the 10:00 UTC C transition to
  indeterminate and the 12:00 UTC C+1 transition to past. Confirm there is no
  extra 10:00 event while pending before C.
- Cover multiple records sharing a boundary, earliest-boundary selection,
  timer replacement on repeated refresh, queued callback after snapshot
  replacement, and callback after shutdown.
- Exercise the real `async_unload_entry` path after scheduling a boundary;
  verify the callback is cancelled and cannot publish after entry unload.
- Fail a refresh, trigger a boundary from the last verified snapshot and
  confirm the stale marker, entity availability and write-safety result do
  not change.
- At every implementation-phase checkpoint, run
  `uv run pytest tests/ -x -q`,
  `uv run ruff check custom_components/ tests/ scripts/`,
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and
  `uv run pre-commit run --all-files` before proceeding.

## Planning Scope

This plan adds time-driven re-projection only for checkout boundaries tracked
by issue #343. It does not schedule check-in, history-window, configuration,
or API-refresh boundaries.
