<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

<!-- Keep each task and its requirement references together. -->
<!-- markdownlint-disable MD013 -->

# Tasks: Retained Bootstrap Evidence and Upgrade Guard

**Input**: Design documents in `specs/015-retired-bootstrap-evidence/`
(spec.md, plan.md, research.md, data-model.md,
contracts/identity-retention-and-upgrade-guard.md, quickstart.md)

**Tracking Issue**: [#327](https://github.com/tykeal/homeassistant-guesty/issues/327);
related #314, #321

**Testing**: Tests are required by the specification (SC-001–SC-005), the
plan's validation plan and the project constitution. For every
production-code task, first add the listed tests and observe each new or
changed behavior fail for the intended reason before implementing the
minimum change. Tests marked as **baseline controls** protect existing
behavior: run them green before the code change and keep them green
afterward. A red test may stay uncommitted while it is observed; do not
commit intentionally failing tests or code, so every commit stays
runnable.

**[P]**: The task adds a separate test class or touches a separate file
and has no dependency on an incomplete task.

**Organization**: Tasks follow the plan's three implementation phases.
Phase 2 is User Story 1 (retention). Phases 3 and 4 are User Story 2
(watermark, then the by-ID refusal). IDs give traceability; dependencies
are stated below. Every task stays unchecked until its work and
verification are complete.

**Delivery**: The implementation ships as one PR with three commits:
code, tests and README (`Closes #327`); the release note; and the
`tasks.md` checkbox flips only. Phase gates are local validation runs;
CI is checked on the PR head before merge.

**Scope guards (every task)**:

- Do not touch `custom_components/guesty/sensor.py` (#297 is a separate
  feature) or anything under `custom_components/guesty/api/`.
- Do not add any API request, retry, option, entity or diagnostics key
  (FR-010, FR-013).
- Do not reorder or weaken any existing refusal in
  `classify_write_refusal`, `guard_reservation_write` or
  `_authorize_by_id_record` (FR-008, FR-013).
- Messages and logs contain fixed text and the reservation identifier
  only (FR-012).

## Phase 1: Setup baseline

**Purpose**: Confirm the starting point. No new dependency, module or
store is added.

- [x] T001 Record the baseline on the current `main` SHA: run `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/` and `uv run --group releasenotes mypy custom_components/ tests/ scripts/`, and record that they pass. Confirm `IDENTITY_STORAGE_MINOR_VERSION == 2` and that `_retired_bootstrap` and `ConflictOnlyEvidence.retire` still match research.md "Live-code findings". Do not modify `custom_components/` in this task.

**Checkpoint**: Baseline green; live code matches the plan.

## Phase 2: User Story 1 — Cross-check returning reservations (Priority: P1)

**Goal**: Bootstrap pairs and unobservable conflict-only pairs are never
lost to age, so a reservation brought back by a larger `past_days` is
still cross-checked (plan § Retention; research R1–R3).

**Independent Test**: spec US1 Independent Test.

### Tests for User Story 1

- [x] T002 [P] Add failing tests in `tests/test_identity.py`, new class `TestBootstrapRetention`: `test_uncovered_pair_survives_refreshes_past_check_out` (US1-S1; several v3 refreshes with frozen time far past the hint check-out keep the pair), `test_grown_window_match_discharges_pair` (US1-S2; a v3 refresh with a grown window returning the code with the same ID removes it, and `classify_write_refusal` for that reservation then returns `None`), `test_grown_window_disagreement_aborts` (US1-S3; returning the code under another ID makes the comparison ambiguous and the refresh stores nothing; baseline control for FR-032), `test_legacy_refresh_keeps_matching_pair` (US1-S7; a legacy-path refresh returning the code leaves the map unchanged, and a later v3 refresh with a grown window still compares it), `test_fallback_only_code_is_not_discharged` (a code observed only through the legacy fallback stays), `test_frozen_evidence_holds_map` (US1-S5; baseline control for the frozen hold) and `test_map_never_grows_after_sweep` (FR-002; no refresh adds a pair; baseline control). Use `ReservationIdentityGuard.async_record_refresh` directly, as `test_unchecked_entry_retires_once_safely_past` does (FR-001–FR-004; SC-001).
- [x] T003 [P] Add failing tests in `tests/test_identity.py`, new class `TestConflictOnlyRetention`, using the existing `_evidence`, `_pair`, `_ready_evidence` and `_EVIDENCE_NOW` helpers: `test_sweep_pair_held_past_horizon` (US1-S6; path `legacy`; after the horizon a v3 refresh returning the code under a different identifier gets the same feature 013 conflict outcome a fresh pair gets), `test_legacy_path_pair_held_past_horizon` (US1-S9), `test_v3_fallback_pair_held_past_horizon` (US1-S9; path `v3` with the ID in `fallback_ids`), `test_v3_search_pair_ages_out` (US1-S10; baseline control for 013 aging), `test_pair_seen_by_search_and_fallback_is_held`, `test_legacy_refresh_supersedes_nothing` (`retire(..., path=RESERVATIONS_API_LEGACY)` keeps superseded IDs), `test_v3_refresh_supersedes` (baseline control), `test_absence_retires_on_any_path` (baseline control) and `test_held_pairs_count_toward_capacity` (a held pair occupies capacity and saturation still fails closed) (FR-001a; SC-001).
- [x] T004 [P] Add failing tests in `tests/test_identity.py`, new class `TestConflictOnlyRefreshPath`: `test_legacy_valid_return_keeps_sweep_pair` (US1-S8; a sweep pair whose reservation a later legacy refresh returns as valid with the same code survives the switch back to v3 and a grown window) and `test_refresh_passes_path_to_retire` (an end-to-end `async_record_refresh` on the legacy path does not supersede a pair a v3 search would have) (FR-001a).
- [x] T005 [P] Add failing tests in `tests/test_actions.py`, new class `TestRetainedBootstrapWrites`, with no watermark: `test_held_pair_drives_by_id_conflict` (US1-S4; after v3 refreshes far past the hint check-out, a by-ID record carrying the held code under another identifier is refused as `found_refused` / `identity_conflict` with zero write requests) and `test_grown_window_abort_sends_no_write` (SC-001; a grown-window refresh returning the held code under another identifier aborts, and a following write sends zero requests) (FR-003).

### Implementation for User Story 1

- [x] T006 In `custom_components/guesty/identity.py`, replace `_retired_bootstrap(previous, observed, check_outs, past_days)` with `_discharged_bootstrap(previous, observed, path)`: return `None` when no sweep ran, a copy of the previous map on the legacy path, and on v3 drop only pairs `observed` maps to the same identifier. Update the call site in `async_record_refresh`, keeping the frozen hold and keeping `check_outs` for `_bounded(fallback_observed, check_outs)`. Update the docstring to drop the "can never recur" premise (FR-001–FR-004; plan § Retention).
- [x] T007 In `custom_components/guesty/identity.py`, add keyword-only `path: str = RESERVATIONS_API_V3` to `ConflictOnlyEvidence.retire`: ignore `superseded` unless `path == RESERVATIONS_API_V3`, and require `RESERVATIONS_API_V3 in entry.paths and not entry.fallback` in the horizon clause. Pass `path=path` at the `async_record_refresh` call site. Update the docstring (FR-001a; research R2, R3).
- [x] T008 Update the existing tests that encode the replaced rules (SC-005; plan § Implementation Phases 1): rewrite `test_unchecked_entry_retires_once_safely_past` to assert retention (rename it, for example `test_unchecked_entry_is_retained`); in `TestEvidenceWriteRefusals::test_growing_window_revalidates`, record the aging pair on the v3 path; in `TestEvidenceSaveOrder::test_additions_are_saved_before_identity`, run the refreshes on the v3 path so the supersession save still happens. Do not change any other existing test in this phase.
- [x] T009 Phase 2 gate: run `uv run pytest tests/test_identity.py tests/test_coordinator.py`, `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/` and `uv run --group releasenotes mypy custom_components/ tests/ scripts/`; all green.

**Checkpoint**: US1 complete; no write outcome changes without a
watermark except through held pairs (FR-011).

## Phase 3: User Story 2 — Upgrade watermark for current targets (Priority: P1)

**Goal**: An entry upgraded from an earlier release with bootstrap
evidence gets a persisted watermark, and writes to current targets that
cannot be proven to check out after it are refused (plan § Watermark,
§ Refusal; research R4–R6, R8, R9).

**Independent Test**: spec US2 Independent Test.

### Tests for User Story 2 (current targets)

- [x] T010 [P] Add failing tests in `tests/test_identity.py`, new class `TestCheckOutFloor`: `test_unknown_hint_keeps_floor_round_trip` (`to_dict`/`from_dict`), `test_known_hint_clears_floor`, `test_non_canonical_floor_is_dropped`, `test_retrieved_hints_floor_is_latest_local_date_minus_one` (reservation-level and segment `check_out_local`, unparsable ones ignored; partial records use segment dates), `test_no_local_date_no_floor`, `test_revalidation_downgrade_keeps_floor`, and `test_lower_bound_helpers` covering `hint_check_out_lower_bound` (known instant, floor at 00:00 UTC, `None`) and `reservation_check_out_lower_bound` (verified interval end, date floor, `None`) (data-model § CandidateHint; research R6).
- [x] T011 [P] Add failing tests in `tests/test_identity.py`, new class `TestUpgradeWatermarkMigration`, using `hass_storage`, `_preset` and frozen time: parametrized `test_minor_payload_with_bootstrap_map_gets_watermark` (minor 1 and 2; non-empty map and `{}`; watermark is now + 2 days in UTC ISO; minor 1 also keeps `revalidation_pending`), parametrized `test_payload_without_bootstrap_map_has_none` (`null`, missing key, and a stale `upgrade_watermark` key that is removed), `test_storage_rewritten_as_minor_three`, `test_restart_keeps_same_watermark` (reload after advancing time into a new guard on the same storage: the same watermark loads, a target at or before it is still refused with `REFUSAL_UPGRADE_WATERMARK` and a target after it is still allowed), `test_downgraded_payload_rederives_later_watermark`, `test_minor_three_payload_never_gains_one`, `test_non_mapping_payload_loads_no_baseline` (baseline control), `test_unreadable_watermark_loads_no_baseline`, `test_failed_checked_save_marks_unstored` and `test_deferred_checked_save_marks_unstored` (writes refused with `REFUSAL_UNSTORED` until a successful `async_record_refresh` stores the baseline with the same watermark) (US2-S1–S3; FR-005, FR-006; SC-004).
- [x] T012 [P] Add failing tests in `tests/test_identity.py`, new class `TestUpgradeWatermarkRefusal`, with a stored v3 baseline, a watermark and the target in `codes`: parametrized `test_known_bound_relative_to_watermark` (before and at → `REFUSAL_UPGRADE_WATERMARK` with `missing_current_code=False`; after → `None`), parametrized `test_floor_bound_relative_to_watermark` (US2-S5), `test_no_hint_is_refused` (US2-S6), `test_legacy_path_and_legacy_baseline_not_refused` (US2-S9), `test_v3_configured_with_legacy_baseline_is_refused`, `test_legacy_configured_with_v3_baseline_is_refused`, `test_no_watermark_never_refuses` (FR-011), `test_existing_refusals_take_precedence` (unstored, unconfirmed, ambiguous, evidence state and missing code come first; FR-008), `test_watermark_survives_shrink_grow_and_frozen` (US2-S10; FR-004) and `test_message_contains_only_reservation_id` (FR-012).
- [x] T013 [P] Add failing tests in `tests/test_actions.py`, new class `TestUpgradeWatermarkWrites`, through the real services: for `add_reservation_note` and `set_reservation_status`, a current target whose bound is at or before the watermark is refused with the contract message as a plain `GuestyActionError` (not `ReservationIdentityPresentError`/`ReservationIdentityAbsentError`), with zero write requests, zero recovery refreshes and zero by-ID reads, and the coordinator's published reservation data unchanged and its entities still available and not stale (US2-S4; SC-002; FR-013); a target after the watermark writes normally; and a legacy-fallback-served target on the v3 path is refused before any routing decision (US2-S8). Add the same refusal and success cases for `set_custom_field` with `target_type: reservation` in `tests/test_custom_field_service.py`, new class `TestUpgradeWatermarkCustomFieldWrites`.
- [x] T014 [P] Add failing test in `tests/test_coordinator.py`, new class `TestIdentityPathSupplier`: the coordinator constructs the guard with a `reservations_path` supplier that reflects the configured path live, and a guard built without one applies the refusal (default v3). Add `test_unknown_timing_refresh_stores_floor`: a real coordinator refresh of an unknown-timing v3 reservation stores a hint whose `check_out_floor` is the latest local check-out date minus one day, and with a watermark a write to it is refused when that floor is at or before the watermark and allowed when after (research R6; plan source tree "hint floor end to end").

### Implementation for User Story 2 (current targets)

- [x] T015 In `custom_components/guesty/identity.py`, add `check_out_floor: str | None = None` to `CandidateHint` (cleared when timing is known or the value is not a canonical date; serialized in `to_dict`, read in `from_dict` for unknown hints), the helpers `_check_out_floor(reservation)`, `hint_check_out_lower_bound(hint)` and `reservation_check_out_lower_bound(reservation)`, and set the floor in `_retrieved_hints` for unknown-timing hints. Keep the floor in `IdentityBaseline.from_dict`'s revalidation downgrade (data-model § CandidateHint; research R6).
- [x] T016 In `custom_components/guesty/identity.py`, add `upgrade_watermark: str | None = None` to `IdentityBaseline`, written by `to_dict` and read by `from_dict` (a non-`None` value must be an offset-aware ISO instant, normalized to UTC, otherwise `ValueError`). Carry `previous.upgrade_watermark` into the `IdentityBaseline(...)` built in `async_record_refresh`; the `replace(...)` sites keep it. Add a read-only `ReservationIdentityGuard.upgrade_watermark` property returning the parsed instant or `None` (FR-005; data-model § IdentityBaseline).
- [x] T017 In `custom_components/guesty/identity.py`, set `IDENTITY_STORAGE_MINOR_VERSION = 3` and extend `_IdentityStore._async_migrate_func` for minor 1 and 2: non-mapping payloads unchanged; minor 1 keeps `revalidation_pending: True`; `bootstrap_codes is not None` sets `upgrade_watermark` to `datetime.now(UTC) + timedelta(days=2)` and records on the store that this load migrated one; otherwise any `upgrade_watermark` key is removed. In `ReservationIdentityGuard.async_load`, when the store migrated a watermark and the baseline loaded, save the payload again with `async_save_checked`; on `OSError` (including `_DeferredWrite`) set `_unstored = True`. Update the docstrings (FR-006; plan § Watermark; research R4, R5).
- [x] T018 In `custom_components/guesty/identity.py`, add `REFUSAL_UPGRADE_WATERMARK` with the contract text, a keyword `reservations_path: Callable[[], str]` on `ReservationIdentityGuard.__init__` defaulting to a supplier of `RESERVATIONS_API_V3`, and the final check in `classify_write_refusal` after the membership test (refuse when a watermark exists, `RESERVATIONS_API_V3` is the configured path or `baseline.path`, and the hint bound is `None` or `<=` the watermark; `missing_current_code=False`). In `custom_components/guesty/coordinator.py`, pass `reservations_path=lambda: self.reservations_path` (FR-007, FR-008; research R8, R9; contract § Write refusal).
- [x] T019 Update the existing minor-version assertions (SC-005; plan § Implementation Phases 2): `test_store_is_version_one_minor_two` and the stored `minor_version` in `test_minor_one_payload_downgrades_every_known_hint` in `tests/test_identity.py`, and `test_step_2_accepted_refresh_saves_minor_two` in `tests/test_init.py`, to minor 3 (renaming them is allowed). Any existing test that presets a minor 1 or 2 payload holding `bootstrap_codes` and tests non-upgrade behavior presets minor 3 instead. Do not change any other existing test.
- [x] T020 Phase 3 gate: run `uv run pytest tests/test_identity.py tests/test_actions.py tests/test_custom_field_service.py tests/test_coordinator.py tests/test_init.py`, `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/` and `uv run --group releasenotes mypy custom_components/ tests/ scripts/`; all green.

**Checkpoint**: Current targets are guarded; no 012 refresh or 014 read
follows a watermark refusal.

## Phase 4: User Story 2 — By-ID refusal (Priority: P1)

**Goal**: The feature 014 fallback refuses a by-ID record whose check-out
cannot be proven after the watermark (plan § By-ID refusal; research R7).

### Tests for the by-ID refusal

- [x] T021 [P] Add failing tests in `tests/test_actions.py`, new class `TestByIdUpgradeWatermark`, using the existing by-ID fixtures: with a watermark and an absent target, a record whose bound is before or at the watermark is refused as `found_refused` / `upgrade_watermark` with the contract hint, after exactly one 012 refresh and one by-ID read, with zero write requests and the published reservation data unchanged and its entities still available and not stale (US2-S7; SC-002a; FR-013); the same for a current target returned without a code (`codeless` qualifier), including a listing-pair mismatch that still yields `identity_conflict` ahead of `upgrade_watermark` and a codeless target after the watermark that writes normally; a record after the watermark writes normally; a record whose listing zone is not cached uses the date-level bound and is refused or written accordingly; a record with no segment dates keeps `found_refused` / `malformed` (baseline control); a bound computation error is refused as `upgrade_watermark`; no watermark leaves every 014 outcome unchanged (FR-011); existing categories keep precedence (`identity_conflict` before `upgrade_watermark`); and the message carries no code, date or guest data (FR-012). Add one `set_custom_field` refusal case in `tests/test_custom_field_service.py`, class `TestUpgradeWatermarkCustomFieldWrites`.
- [x] T022 [P] Add failing test in `tests/test_coordinator.py`, class `TestIdentityPathSupplier`: `resolve_record_timing` resolves a v3 record from cached zones only, leaves an uncached zone date-only, and issues no request or executor job.

### Implementation for the by-ID refusal

- [x] T023 In `custom_components/guesty/coordinator.py`, add the synchronous `ReservationsCoordinator.resolve_record_timing(reservation)` returning `_resolve_v3_timing((reservation,), self._timing_listings(), self._zone_cache)[0]` (plan § By-ID refusal; research R7).
- [x] T024 In `custom_components/guesty/actions.py`, add `_BY_ID_HINTS["upgrade_watermark"]` with the contract text, and in `_authorize_by_id_record`, after every existing check and before returning `_ByIdEvidence`, refuse with `refuse("upgrade_watermark")` when `coordinator.identity.upgrade_watermark` is set and `reservation_check_out_lower_bound(coordinator.resolve_record_timing(parsed))` is `None` or `<=` it, treating any exception as a refusal. Bind the existing malformed check's `GuestyReservation.from_v3_api_dict(dict(raw))` result to a new name such as `parsed`; do not reuse the codeless branch's `record` (a `SnapshotRecord`). Leave `_check_by_id_write` unchanged (FR-009; contract § By-ID fallback category).
- [x] T025 Update `README.md` § "Reservation writes are fail-closed": describe the upgrade-watermark refusal next to the existing refusals (who sees it, why, that it is not retried and sends nothing, and that removing and re-adding the entry is the repair path), and add `found but refused` (`upgrade_watermark`) to the outcome list (FR-012, FR-013).
- [x] T026 Phase 4 gate: run `uv run pytest tests/test_actions.py tests/test_custom_field_service.py tests/test_coordinator.py tests/test_by_id_regression_223.py`, `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/ tests/ scripts/`, `uv run --group releasenotes mypy custom_components/ tests/ scripts/` and `uv run pre-commit run --all-files`; all green.

**Checkpoint**: Every US2 scenario is covered; the feature is complete.

## Phase 5: Polish and delivery

- [x] T027 Add `releasenotes/notes/retained-bootstrap-evidence-327-<hex>.yaml` (format as `by-id-write-fallback-321-*.yaml`) describing the retention fix and the upgrade-watermark refusal under `fixes` and `upgrade`. Commit it separately from the code.
- [x] T028 Final validation: run the full quickstart command list on the PR head, confirm every CI job is green on that SHA and that every pushed commit's signature verifies, then flip this file's checkboxes in a separate final commit.

## Dependencies & Execution Order

### Phase dependencies

- Phase 1 → Phase 2 → Phase 3 → Phase 4 → Phase 5.
- Phase 3 needs Phase 2 only for a green suite; its code is independent.
- Phase 4 needs T015 (`reservation_check_out_lower_bound`), T016
  (`upgrade_watermark` property) and T017 (watermark creation).

### Within-task ordering

- Tests (T002–T005, T010–T014, T021–T022) are written and observed red
  before their implementation tasks.
- T008 and T019 run alongside the implementation tasks whose rules they
  reflect, so each gate is green.

### Traceability

| Requirement | Tasks |
| ----------- | ----- |
| FR-001; US1-S1–S3, S7 | T002, T006, T008 |
| FR-001a; US1-S6, S8–S10 | T003–T004, T007, T008 |
| FR-002 | T002, T006 |
| FR-003; US1-S3–S4 | T002, T005, T006 |
| FR-004; US1-S5, US2-S10 | T002, T012 |
| FR-005; US2-S1–S2 | T011, T016–T017 |
| FR-006; US2-S1, S3 | T011, T017, T019 |
| FR-007; US2-S4–S6, S8–S9 | T010, T012–T015, T018 |
| FR-008 | T012–T013, T018 |
| FR-009; US2-S7 | T021–T024 |
| FR-010 | T013, T021–T022 |
| FR-011 | T012, T021 |
| FR-012 | T012, T021, T025 |
| FR-013 | T013, T021, T025, scope guards |
| SC-001 | T002–T005 |
| SC-002 | T013 |
| SC-002a | T021 |
| SC-003 | T012–T013 |
| SC-004 | T011 |
| SC-005 | T008, T019, gates |

### Parallel opportunities

- Phase 2: T002–T005 are separate test classes.
- Phase 3: T010–T012 are separate classes in `tests/test_identity.py`;
  T013 and T014 touch other files.
- Phase 4: T021 and T022 touch separate files.

## Task Status and Commit Discipline

- All tasks are intentionally unchecked at generation time.
- Do not mark a task complete until its work and its tests and
  validation are actually complete.
- Commit task-status changes separately from the code or documentation
  they track.
