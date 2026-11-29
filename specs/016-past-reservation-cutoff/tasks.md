<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

<!-- Keep each task and its requirement references together. -->
<!-- markdownlint-disable MD013 -->

# Tasks: Past Reservation Cutoff for Upcoming and Selection

**Input**: Design documents in `specs/016-past-reservation-cutoff/`
(spec.md, plan.md, research.md, data-model.md,
contracts/upcoming-and-selection.md, quickstart.md)

**Tracking Issue**: [#297](https://github.com/tykeal/homeassistant-guesty/issues/297);
follow-up #343

**Testing**: Tests are required by the specification (SC-001–SC-004), the
plan's validation plan and the project constitution. For every
production-code task, first add the listed tests and observe each new or
changed behavior fail for the intended reason before implementing the
minimum change. Tests marked as **baseline controls** protect existing
behavior: run them green before the code change and keep them green
afterward. Use frozen time (`freezer.move_to`) in every test. A red test
may stay uncommitted while it is observed; do not commit intentionally
failing tests or code, so every commit stays runnable.

**[P]**: The task adds a separate test class or touches a separate file
and has no dependency on an incomplete task.

**Organization**: Tasks follow the plan's two implementation phases.
Phase 2 is the coordinator (User Stories 1, 2 and 4). Phase 3 is the
sensor and documentation (User Stories 1–4, FR-013). IDs give
traceability; dependencies are stated below. Every task stays unchecked
until its work and verification are complete.

**Delivery**: The implementation ships as one PR with three commits:
code, tests, README and repair text (`Closes #297`); the release note;
and the `tasks.md` checkbox flips only. Phase gates are local validation
runs; CI is checked on the PR head before merge.

**Scope guards (every task)**:

- Do not change `_within_window`, `_verified_timezone`,
  `_reservation_sort_key`, attribution, identity, write routing,
  diagnostics or stale marking (FR-011).
- Do not change `_STATUS_PRIORITY` values, sensor state values or any
  attribute name or shape (FR-012).
- Do not derive or compare any new reservation instant; date-only
  decisions compare calendar dates (FR-010).
- Do not touch HTTP, parsing or validation code under
  `custom_components/guesty/api/`; the only `api/` change is the
  model field in T007.
- Do not change any test in `tests/test_identity.py`,
  `tests/test_actions.py`, `tests/test_custom_field_service.py` or
  `tests/test_by_id_regression_223.py` (SC-004).

## Phase 1: Setup baseline

**Purpose**: Confirm the starting point. No new dependency or module is
added.

- [x] T001 Record the baseline on the current `main` SHA: run `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/` and `uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and record that they pass. Confirm `_checkout_expired`, `_project`, `_select_segment`, `_segment_status`, `_select_reservation` and `_build_upcoming` still match research.md "Live-code findings". Do not modify `custom_components/` in this task.

**Checkpoint**: Baseline green; live code matches the plan.

## Phase 2: Coordinator classification and projection (US1, US2, US4)

**Goal**: Each temporal projection's checkout is past, pending or
indeterminate at the publication instant, and indeterminate projections
carry the marker (plan § Classification, § Projection; research R2,
R4–R6).

**Independent Test**: spec US2 Independent Test at the coordinator
level.

### Tests for Phase 2

- [x] T002 [P] Add failing tests in `tests/test_coordinator.py`, new class `TestCheckoutCutoff`, using `_timed_listing`, `_dated_seg`, `_dated_v3` and `_published_coordinator` (or equivalent helpers), each asserting `status`, `reservation_status` and, except in the baseline controls, `checkout_indeterminate`:
  - `test_absent_zone_at_noon_utc` (US2-S1): at 2026-06-15 12:00 UTC with `timezone=""`, checkouts 06-14 → `checked_out`, `None`, `False`; 06-15 → `unknown`, `confirmed`, `True`; 06-18 → 06-20 → `unknown`, `confirmed`, `False`.
  - `test_absent_zone_early_utc` (US2-S2): at 02:00 UTC, checkout 06-15 is pending (marker `False`) and checkout 06-14 is indeterminate.
  - Parametrized `test_band_edges`: for checkout 06-15, at 09:59 UTC on 06-15 pending, at 10:00 UTC on 06-15 indeterminate, at 11:59 UTC on 06-16 indeterminate and at 12:00 UTC on 06-16 `checked_out` (FR-004).
  - `test_invalid_zone_matches_absent` (US2-S5): an explicit but unloadable zone gives the same results as `test_absent_zone_at_noon_utc`.
  - `test_checked_in_source_is_marked` (US1-S2, US2): a date-only `checked_in` stay in the band is `unknown` with source `checked_in` and the marker set.
  - Baseline controls, asserting only `status` and `reservation_status` so they run green before the field exists: `test_verified_zone_checkout_day` (US3-S2; zones ahead of and behind UTC keep the local checkout day `unknown` with source `confirmed` and expire it on the next local date), `test_verified_zone_ongoing` (US3-S3; check-in before and checkout after the local date stays an `unknown` candidate), `test_exact_checkout_boundary` (US3-S1; one minute before is not `checked_out`, at the instant is), `test_canceled_unchanged` (a canceled stay keeps `canceled`) and `test_history_window_unchanged` (a stay checking out on the UTC date at 12:00 UTC stays in the coordinator data; with `past_days=1` the unchanged window behaves as before). T007 adds the marker assertion (`False` everywhere except an indeterminate stay) to each of them.
- [x] T002a [P] Add failing unit tests in `tests/test_coordinator.py`, new class `TestCheckoutOutcome`, calling the helper through a module import (for example `from custom_components.guesty import coordinator as coordinator_module` and `coordinator_module._checkout_outcome`, so the rest of the file still collects on `main`): `check_out=None` with `check_out_local` `None` or unparsable returns `"indeterminate"` with and without a verified zone (FR-005); an exact instant returns `"past"` at it and `"pending"` one minute before (FR-002); a dated checkout returns `"past"`/`"pending"` with a verified zone (FR-003) and each of the three outcomes without one (FR-004).
- [x] T003 [P] Add failing tests in `tests/test_coordinator.py`, new class `TestCheckoutCutoffSegments`:
  - `test_return_stay_prefers_pending_segment` (US4-S1; FR-008): on an unverified listing, an A → B → A reservation whose earlier A segment is indeterminate and later A segment is pending projects the later segment with the marker `False`.
  - `test_earliest_indeterminate_segment`: track a parent listing P with no timezone and attribute two concurrent child-unit segments to it, U1 06-13 → 06-15 and U2 06-14 → 06-16. At 2026-06-16 11:00 UTC both checkouts are indeterminate; P's projection uses U1 (the earliest check-in) with the marker set, whereas the existing latest-checkout fallback would pick U2. On `main` both segments are still pending and U1 is already chosen, so the segment-choice assertion is a baseline control there; T006 re-runs it after T005 and observes it fail (U2 chosen) before adding the tier. Assert the projected dates before the marker, so the failure shows the segment choice rather than a missing attribute. A past segment next to them is never chosen while an indeterminate one exists.
  - `test_segment_per_listing` (US4-S2): a segment that has ended on listing A is `checked_out` while the pending segment on listing B is unmarked.
  - `test_verified_and_unverified_listings` (US4-S3): the same checkout date is a verified listing's local date (marker `False`) and indeterminate on an unverified listing (marker `True`).
- [x] T004 [P] Add failing test in `tests/test_coordinator.py`, class `TestStaleSnapshot`: `test_stale_reprojection_reclassifies`. After an accepted refresh at 02:00 UTC that publishes a pending stay, a failed refresh at 12:00 UTC re-projects it with the marker set, and stale marking is unchanged (spec Edge Cases; plan § Ordering and interactions).

- [x] T004a [P] Add a failing unverified-zone date-only shape to `TestExpiryBeforeUpcomingLimit` in `tests/test_reservation_sensor.py`: at `_STALE_NOW` (12:00 UTC) eleven `confirmed` stays checking out 06-14 on a listing with no timezone are `checked_out` and the future stay is listed and selected. It is red on `main` (the stays fill the ten slots) and turns green at T005, so write it and observe it red before T005 (US1-S1, US1-S3; SC-001).

### Implementation for Phase 2

- [x] T005 In `custom_components/guesty/coordinator.py`, add the constants `_EARLIEST_LOCAL_OFFSET = timedelta(hours=-12)` and `_LATEST_LOCAL_OFFSET = timedelta(hours=14)`, a `Literal["past", "pending", "indeterminate"]` alias, and `_checkout_outcome(check_out, check_out_local, zone, now)` per data-model § Checkout outcome. Remove `_checkout_expired` and update its call sites in `_project`, `_select_segment` and `_segment_status`; the `_select_segment` pending filter is `outcome == "pending"` (data-model § Segment selection step 3) (FR-001–FR-005; research R2, R6).
- [x] T006 First run `test_earliest_indeterminate_segment` after T005 and observe it choose U2. Then, in `custom_components/guesty/coordinator.py`, split the date-only tier of `_select_segment` into the earliest pending segment, then the earliest indeterminate segment, with the existing `(local check-in date or date.max, raw_position)` key, and keep the fallback to the latest segment. Update the docstring (FR-008; research R4).
- [x] T007 In `custom_components/guesty/api/models.py`, add `checkout_indeterminate: bool = False` after `partial` in `GuestyReservation`, with an `Attributes` docstring entry. In `custom_components/guesty/coordinator.py`, have `_project` set it explicitly on every projection it returns: `True` only on an `unknown` temporal projection whose outcome is indeterminate (single segment: V3 with unknown timing; several segments: `status == "unknown"` and the selected segment's outcome), `False` otherwise. Update the `_project` docstring, and add the marker assertions to the T002 baseline controls (FR-006, FR-007; data-model § GuestyReservation; research R5).
- [x] T008 Update `test_unverified_timezone_expiry_bound` in `tests/test_coordinator.py`: at 12:00 UTC its 06-14 checkout (`res-boundary`) is now `checked_out`, while `res-ahead` stays `unknown` with source `confirmed` and the marker `False`. Update its docstring. Update any other existing assertion that relied on an indeterminate stay being upcoming or preferred, and list each one in the commit body (SC-004).
- [x] T009 Phase 2 gate: run `uv run pytest tests/test_coordinator.py`, `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/` and `uv run --group releasenotes mypy custom_components/ tests/ scripts/`; all green.

**Checkpoint**: Projections carry the correct outcome; the sensor is not
yet changed.

## Phase 3: Sensor upcoming list, selection and documentation (US1–US4)

**Goal**: Indeterminate stays are never upcoming and rank after every
eligible candidate; the policy is documented (plan § Sensor,
§ Documentation; research R3, R8; contract).

**Independent Test**: spec US1 and US2 Independent Tests at the sensor
level.

### Tests for Phase 3

- [x] T010 [P] Add failing tests in `tests/test_reservation_sensor.py`, new class `TestPastReservationCutoff`, through the real coordinator and sensor setup with an absent listing timezone at 2026-06-15 12:00 UTC (`_STALE_NOW`):
  - `test_issue_example` (US2-S1; SC-001, SC-002): stays checking out 06-14, 06-15 and 06-18 → 06-20 select the 06-18 stay (state `unknown`), and `upcoming_reservations` lists only it.
  - `test_indeterminate_only_is_selected` (US2-S3): with only an indeterminate stay, it is selected with state `unknown` and its source `reservation_status`, and `upcoming_reservations` is empty.
  - `test_indeterminate_beats_history` (US2-S4): an indeterminate stay is selected over `checked_out` and `canceled` records and is absent from `upcoming_reservations` (the selection half is a baseline control; the upcoming half fails on `main`).
  - `test_candidate_beats_indeterminate_checked_in` (US2-S4; FR-007): a future `confirmed` booking is selected over an indeterminate stay whose source is `checked_in`.
  - `test_early_utc_keeps_pending_stay` (US2-S2; baseline control): at 02:00 UTC a stay checking out 06-15 is upcoming and selected.
  - `test_eleven_indeterminate_do_not_starve` (FR-009): eleven indeterminate stays plus one pending stay list only the pending one.
  - `test_verified_and_unverified_listings` (US4-S3): the verified listing lists and selects its checkout-day stay; the unverified listing does not list it.
  - `test_financial_sensor_follows_selection` (FR-011): financial sensors exist only on the legacy path, where no record is marked, so build a `GuestyFinancialSensor` on hand-built coordinator data (following `TestFinancialDiagnosticSensors`) holding, first in the list, a `checkout_indeterminate=True` record with source `reservation_status="checked_in"` and money data, then a future `confirmed` candidate (so current code selects the marked record and the test is red until T013): the sensor reads the candidate's money data, and is unavailable when the candidate has none.
- [x] T011 [P] Add failing unit tests in `tests/test_reservation_sensor.py`, new class `TestSelectionRank`, calling `_select_reservation` and `_build_upcoming` directly: an indeterminate record ranks after `checked_in` and `confirmed` (including an `unknown` pending record with source `confirmed`) and before `checked_out`, `canceled` and unknown statuses; ties keep the published order; `_build_upcoming` skips it before the ten-item limit. Baseline control: the existing `_STATUS_PRIORITY` assertion stays unchanged (FR-007, FR-009, FR-012).
- [x] T012 [P] Extend `TestExpiryBeforeUpcomingLimit` in `tests/test_reservation_sensor.py` with a `checked_in` source variant of `test_future_stay_survives_eleven_expired` (baseline control). The unverified-zone shape is T004a (US1-S1–S3; SC-001).

### Implementation for Phase 3

- [x] T013 In `custom_components/guesty/sensor.py`, rank `_select_reservation` by `(priority, 0)`, or `(_STATUS_PRIORITY["confirmed"], 1)` for a record with `checkout_indeterminate`, replacing the best only on a strictly lower rank. Have `_build_upcoming` skip records with `checkout_indeterminate`. Update both docstrings (FR-007, FR-009; research R3; contract).
- [x] T014 Update `README.md` "Unverified listing timezones" and ended-stay bullets, and `issues.listing_timezone_unverified.description` in `custom_components/guesty/strings.json` and `custom_components/guesty/translations/en.json` (identical text): a stay stops being upcoming once its checkout has passed; without a verified timezone a stay is left out of `upcoming_reservations` while its checkout may already have passed in the listing's timezone; setting the timezone makes the checkout day decidable (FR-013; research R8).
- [x] T015 Phase 3 gate: run `uv run pytest tests/test_reservation_sensor.py tests/test_coordinator.py`, `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/`, `uv run --group releasenotes mypy custom_components/ tests/ scripts/` and `uv run pre-commit run --all-files`; all green.

**Checkpoint**: Every user story scenario is covered; the feature is
complete.

## Phase 4: Polish and delivery

- [x] T016 Add `releasenotes/notes/past-reservation-cutoff-297-<hex>.yaml` (SPDX header and format as the existing notes) describing the fix under `fixes`. Commit it separately from the code.
- [x] T017 Final validation: run the full quickstart command list on the PR head, confirm every CI job is green on that SHA and that every pushed commit's signature verifies, then flip this file's checkboxes in a separate final commit.

## Dependencies & Execution Order

### Phase dependencies

- Phase 1 → Phase 2 → Phase 3 → Phase 4.
- Phase 3 needs T007 (the marker field) for its tests and code.

### Within-task ordering

- Tests (T002–T004a, T010–T012) are written before their
  implementation tasks; every test not labelled a baseline control is
  observed red first.
- T008 runs alongside T005–T007 so the Phase 2 gate is green.

### Traceability

| Requirement | Tasks |
| ----------- | ----- |
| FR-001–FR-005 | T002, T002a, T005 |
| FR-006 | T002, T007, T008 |
| FR-007; US2-S3–S4 | T002, T007, T010, T011, T013 |
| FR-008; US4-S1 | T003, T006 |
| FR-009 | T010, T011, T013 |
| FR-010 | T002, scope guards |
| FR-011 | T002, T004, T010, scope guards |
| FR-012 | T011, scope guards |
| FR-013 | T014 |
| US1-S1–S4 | T002, T004a, T012 |
| US2-S1–S2, S5 | T002, T010 |
| US2-S6 | scope guards, unchanged write suites |
| US3-S1–S3 | T002, T010 |
| US4-S2–S3 | T003, T010 |
| SC-001 | T004a, T010, T012 |
| SC-002 | T010 |
| SC-003 | T002, T010 |
| SC-004 | T008, gates |

### Parallel opportunities

- Phase 2: T002–T004a are separate test classes or files.
- Phase 3: T010–T012 are separate test classes; T014 touches separate
  files.

## Task Status and Commit Discipline

- All tasks are intentionally unchecked at generation time.
- Do not mark a task complete until its work and its tests and
  validation are actually complete.
- Commit task-status changes separately from the code or documentation
  they track.
