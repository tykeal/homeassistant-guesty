<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

<!-- Keep each task and its requirement references together. -->
<!-- markdownlint-disable MD013 -->

# Tasks: Re-project Reservations at Checkout Boundaries

**Input**: Design documents in `specs/018-checkout-boundary-reprojection/`
(spec.md, plan.md, research.md, data-model.md,
contracts/checkout-boundary-publication.md, quickstart.md)

**Tracking Issue**: [#343](https://github.com/tykeal/homeassistant-guesty/issues/343)

**Testing**: Tests are required by the specification (SC-001–SC-005), the
plan's validation plan, and the project constitution. For every production-code
task, first add the described failing test and observe it fail for the intended
reason. Use frozen time and Home Assistant timer helpers or a controlled
point-in-time callback. A red test may remain uncommitted while observed; every
commit must pass local hooks and must not contain intentionally failing tests.

**Delivery**: The implementation PR contains production code and tests, a
documentation commit, a separate Reno note commit, and a final
`tasks.md`-checkbox-only commit. This tasks file is introduced by its own
tasks-stage PR before implementation; T015 changes only its task checkboxes.
Do not cut, tag, or suggest a release or pre-release.

## Phase 1: Setup baseline

**Purpose**: Verify the base before the code-level TDD cycle.

- [x] T001 Record the baseline on the current main SHA by running
  `uv run pytest tests/ -x -q`,
  `uv run ruff check custom_components/ tests/ scripts/`, and
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`.
  Confirm `_async_refresh`, `_async_accept_fetch`,
  `_publish_stale_snapshot`, `_publish_reservations`, `_project`, and
  `_select_segment` match `research.md`. Do not modify production code.

**Checkpoint**: Baseline is green and the live call paths match the design.

## Phase 2: User Story 1 — Publish checkout changes without polling (P1)

**Goal**: Re-project the current accepted snapshot at exact, local-date and
unverified-zone checkout boundaries without an API request.

**Independent Test**: Advance frozen Home Assistant time through each supported
boundary without calling refresh and verify coordinator and sensor output.

### Tests for User Story 1

- [x] T002 Add failing tests in `tests/test_coordinator.py` for the
  next-boundary calculation:
  - An exact offset-aware checkout schedules at the instant and equality
    becomes past.
  - A date-only verified-zone checkout schedules the first instant the local
    date advances beyond C, including DST gap/fold and a skipped date.
  - An unverified date-only checkout schedules 10:00 UTC on C while pending,
    then 12:00 UTC on C+1 while indeterminate.
  - Missing/unparsable dates and past/non-temporal checkouts produce no
    candidate.
  - Multiple candidates choose the earliest strictly-future instant.
  - Legacy/fallback records with no segments use the reservation-level fast
    path; a single V3 segment uses its own listing timezone; child segments
    attributed to a parent retain the child's verified timezone.
- [x] T003 Add failing timer-publication tests in
  `tests/test_coordinator.py`:
  - The exact checkout callback re-projects to `checked_out` and sensor
    `upcoming_reservations` excludes the stay without increasing Guesty API
    request counts.
  - A shared local midnight or band-edge callback updates simultaneous
    projections in one publication and schedules the next boundary.

### Implementation for User Story 1

- [x] T004 Implement the pure next-boundary calculation in
  `custom_components/guesty/coordinator.py`. Reuse existing temporal-status,
  `_within_window`, `_attribute_segments`, `_project` fast-path,
  `_select_segment`, `_checkout_outcome`, and `_verified_timezone` rules.
  Resolve zones only from `_zone_cache`; do not issue API requests or load new
  timezone data.
- [x] T005 Add one replaceable Home Assistant UTC point-in-time timer to
  `ReservationsCoordinator` in `custom_components/guesty/coordinator.py`.
  Handle simultaneous boundaries with one callback, publish through
  `_publish_reservations`, notify listeners once, and recompute the next
  strictly-future boundary.

**Checkpoint**: Each boundary changes the projection at the edge, with no
extra request or feature 016/013 behavior change.

**Phase gate before continuing**: Run
`uv run pytest tests/ -x -q`,
`uv run ruff check custom_components/ tests/ scripts/`,
`uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and
`uv run pre-commit run --all-files`. All must pass before Phase 3.

## Phase 3: User Story 2 — Preserve freshness across refresh/timer races (P1)

**Goal**: Never let a queued timer or an older accepted projection overwrite
newer data; keep failed-refresh data stale and write-ineligible.

**Independent Test**: Pause asynchronous guest resolution across checkout,
complete the refresh and timer callback in controlled orders, then verify the
final coordinator snapshot and freshness state.

### Tests for User Story 2

- [x] T006 Add failing race tests in `tests/test_coordinator.py`:
  - Pause guest resolution across an exact checkout and verify an accepted
    refresh returns the current-time projection rather than its earlier
    pending projection, both with and without a timer already scheduled.
  - Replace the accepted snapshot while an old callback is queued; firing the
    callback must not publish the older snapshot.
  - A failed refresh retains the last verified snapshot; a boundary callback
    must not change its stale flag, `last_update_success`, or write-safety
    outcome.
  - A timer event after a failed refresh re-projects through the shared
    publication path without changing stale/unavailable semantics.

### Implementation for User Story 2

- [x] T007 After guest resolution and identity persistence in
  `_async_accept_fetch`, run the shared `_publish_reservations` function at
  the current UTC instant and return that result. Keep the earlier publication
  only for discovering guest IDs. Add no API request.
- [x] T008 Bind each timer callback to both a monotonically increasing schedule
  generation and the exact `VerifiedSnapshot` instance. Recompute/cancel the
  timer from `_async_refresh` after every completed success or failure.
  Reject callbacks for replaced schedules, changed snapshots, shutdown or
  stopping coordinators.
- [x] T009 Factor stale and timer projection through one helper that invokes
  `_publish_reservations`. Preserve `_publish_stale_snapshot` behavior,
  stale/unavailable state, and listener notifications. Cancel and invalidate
  the boundary timer in `async_shutdown`.

**Checkpoint**: A slow accepted refresh and all timer/refresh races end with
the current accepted snapshot projected at the current time; stale data remains
stale.

**Phase gate before continuing**: Run
`uv run pytest tests/ -x -q`,
`uv run ruff check custom_components/ tests/ scripts/`,
`uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and
`uv run pre-commit run --all-files`. All must pass before Phase 4.

## Phase 4: User Story 3 — Bound timer resources to entry lifecycle (P2)

**Goal**: Keep one timer per coordinator, replace rather than accumulate it,
and release it on unload or shutdown.

**Independent Test**: Repeatedly publish snapshots, remove the final future
boundary, unload the entry, and fire callbacks that were already queued.

### Tests for User Story 3

- [x] T010 Add failing timer lifecycle tests in `tests/test_coordinator.py`
  for repeated refresh replacement, no-candidate cancellation, queued
  cancelled callbacks, and direct `async_shutdown`. Add an integration test
  in `tests/test_init.py` that schedules a boundary on the real reservations
  coordinator, unloads its config entry through `async_unload_entry`, and
  verifies the callback is cancelled and cannot publish afterward.

### Implementation for User Story 3

- [x] T011 Complete timer lifecycle handling in
  `custom_components/guesty/coordinator.py`. Ensure all scheduling paths keep
  at most one unsubscribe handle, shutdown invalidates callbacks, disabled
  entries receive no timer after unload, and a failed re-projection leaves
  data unavailable without creating a busy loop.

**Checkpoint**: No timer or callback remains usable after coordinator
shutdown/unload.

**Phase gate before continuing**: Run
`uv run pytest tests/ -x -q`,
`uv run ruff check custom_components/ tests/ scripts/`,
`uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and
`uv run pre-commit run --all-files`. All must pass before Phase 5.

## Phase 5: Documentation and delivery

- [x] T012 Update the reservation temporal behavior in `README.md` and the
  Recent Changes section of `.github/copilot-instructions.md`. Explain exact
  checkout, verified local-date and unverified band-edge publication; state
  that refreshes, stale re-projections and timer events use the accepted
  snapshot/shared publication path and that timer events make no API request.
- [x] T013 Add a Reno `fixes` note for #343 in
  `releasenotes/notes/checkout-boundary-reprojection-343-<hex>.yaml` with an
  SPDX header. Commit this release note separately from code and documentation.
- [x] T014 Phase and final gates: run
  `uv run pytest tests/test_coordinator.py tests/test_reservation_sensor.py`,
  `uv run pytest tests/ -x -q`,
  `uv run ruff check custom_components/ tests/ scripts/`,
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and
  `uv run pre-commit run --all-files`.
- [x] T015 Flip completed task checkboxes in this file in a separate final
  commit containing no other file changes. After editing, run
  `uv run pre-commit run --all-files`; then commit and push this checkbox-only
  change as part of the implementation PR before its final CI and review pass.
  Do not make a post-merge task-list commit.

After T015, push the final implementation PR head and verify every CI job is
green, Copilot review is clean, all review threads are resolved, and every
pushed commit signature verifies. Repeat that PR gate after any later commit;
these checks must cover the checkbox-only commit before merge.

## Dependencies and execution order

- Phase 1 precedes all implementation.
- T002–T003 are written and observed failing before T004–T005.
- T006 is written and observed failing before T007–T009.
- T010 is written and observed failing before T011.
- Documentation and release note follow working code; T013 is a separate
  Reno-only commit.
- T015 is the last commit and contains only this `tasks.md`.

## Traceability

| Requirement | Tasks |
| ----------- | ----- |
| FR-001–FR-004 | T002, T004 |
| FR-005 | T003, T005, T009 |
| FR-006 | T003, T008, T010–T011 |
| FR-007 | T006, T008 |
| FR-008 | T003, T006, T009 |
| FR-009 | T002, T004 |
| FR-010 | T002–T003, T010–T011 |
| FR-011–FR-012 | T003, T006–T009, T014 |
| FR-013 | T010–T011 |
| FR-014 | T012 |
| SC-001–SC-002 | T002–T005 |
| SC-003 | T006–T009 |
| SC-004 | T010–T011 |
| SC-005 | T003, T006–T009, T014 |
