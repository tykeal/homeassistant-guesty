<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Retained Bootstrap Evidence and Upgrade Guard

**Date**: 2026-11-29 | **Spec**: [spec.md](spec.md)
**Input**: `specs/015-retired-bootstrap-evidence/spec.md`
**Tracking Issue**: [#327](https://github.com/tykeal/homeassistant-guesty/issues/327)

## Summary

Stop discarding cross-path identity evidence that a later refresh can
still need, and fail closed on the evidence earlier releases already
discarded.

1. **Bootstrap retention (FR-001 to FR-004)**: `_retired_bootstrap` in
   `identity.py` loses its age clause. A bootstrap pair leaves the map
   only when a v3-path refresh's own search covers it without conflict.
   A legacy-path refresh leaves the map unchanged. The map is already
   capped at 5,000 pairs when the sweep stores it and only shrinks, so no
   cap, eviction or marker is added.
2. **Conflict-only retention (FR-001a)**: `ConflictOnlyEvidence.retire`
   ages a dated pair out only when the v3 search itself recorded it
   (`RESERVATIONS_API_V3 in entry.paths and not entry.fallback`). A
   legacy-path refresh supersedes nothing. Held pairs keep counting
   toward the existing 5,000-pair cap, whose saturation fails closed.
3. **Upgrade watermark (FR-005, FR-006)**: The identity `Store` minor
   version goes from 2 to 3. Migrating a minor 1 or 2 payload that holds
   a `bootstrap_codes` map, empty or not, stores
   `upgrade_watermark = load time + 2 days` (UTC ISO). The guard
   re-saves the migrated payload with the checked save and refuses
   every write as unstored until it is persisted, so no write relies on
   an unpersisted value. No other path creates one.
4. **Watermark refusal (FR-007, FR-008)**: `classify_write_refusal`
   gains one last check, after the membership test. When a watermark
   exists and the configured path or the baseline path is v3, a current
   target is refused unless its stay hint proves a check-out lower bound
   strictly after the watermark. The refusal has
   `missing_current_code=False`, so no feature 012 recovery refresh and
   no feature 014 read follow.
5. **Date-level hint bound**: `CandidateHint` gains a date-only
   `check_out_floor` for unknown exact timing: the day before the
   latest local check-out date. Its start, 00:00 UTC, can precede no
   listing's real check-out.
6. **By-ID refusal (FR-009)**: `_authorize_by_id_record` computes the
   same lower bound from the by-ID record. The record's v3 timing is
   resolved with the coordinator's cached listing zones, with no new
   I/O. A bound at or before the watermark, or no bound, is refused as
   `found_refused` with the new category `upgrade_watermark`.

Nothing is re-requested (FR-010). Publication, availability and stale
marking are unchanged (FR-013).

## Technical Context

**Language/Version**: Python 3.14+ (`pyproject.toml` requires `>=3.14.2`)
**Primary Dependencies**: Home Assistant `>=2026.4.0`, httpx; standard
library `datetime` only for the new bound arithmetic
**Storage**: Identity baseline `Store`
(`guesty.<entry_id>.reservations_identity`), major 1, minor 2 → 3. One
new optional baseline field (`upgrade_watermark`) and one new optional
hint field (`check_out_floor`).
The conflict-only evidence store format is unchanged.
**Testing**: pytest, pytest-asyncio, pytest-homeassistant-custom-component,
respx, pytest-freezer, `hass_storage`; run through `uv`
**Target Platform**: Home Assistant custom integration
**Project Type**: Python Home Assistant integration
**Performance Goals**: No new API request. Retained bootstrap pairs stay
within the 5,000 bound already applied by the sweep. Each write adds one
dictionary lookup and one datetime comparison.
**Constraints**:

- Fail closed: no bound, an unreadable watermark or an unreadable hint
  bound refuses or loads no baseline.
- No feature 008, 012, 013 or 014 guard is weakened or reordered.
- Messages and logs contain fixed text and the reservation identifier
  only.
- Rollback to a minor 2 release still loads the payload (it ignores the
  new keys).

**Scale/Scope**: One config entry per guard; three reservation write
services. No new service, option, entity or diagnostics key.

## Constitution Check

Pre-research gate: **PASS**.

- **Code quality/TDD**: Each phase starts with failing tests for
  retention, FR-001a holding, legacy no-discharge, migration, watermark
  persistence and every refusal path. Ruff, mypy strict, 100% docstrings
  and the full suite remain gates.
- **API client boundary**: No change under `custom_components/guesty/api/`.
  Retention, migration and refusal live in `identity.py`; the by-ID
  bound lives in `actions.py`, with a thin read-only coordinator helper.
- **User experience**: Refusals reuse the identity refusal family and the
  feature 014 `found_refused` outcome with a fixed-text hint. Entities
  stay available.
- **Performance**: No new request, cache or retry.
- **Security/privacy**: The watermark and hint bound are timestamps and
  dates only. No confirmation code, guest data or response content enters
  a message or log (FR-012).
- **Phased development**: Three phases with a green suite at each
  boundary (see [phases](#implementation-phases)).
- **Licensing/commit gates**: New documents carry SPDX headers; the
  implementation follows REUSE, lint, type and DCO rules.
- No constitution violation is required.

## Phase 0 — Research Findings

[research.md](research.md) records each decision with alternatives. No
NEEDS CLARIFICATION remains. The decisions that shape the design:

1. Retention, not a date-keyed refusal, for evidence this release holds
   (R1). The 008 retirement premise is false, and code comparison needs
   no dates.
2. Only the v3 search can re-record a conflict-only pair, so only those
   pairs age out (R2).
3. A legacy-path match proves nothing cross-path, so it neither
   discharges nor supersedes (R3).
4. Earlier-release loss is fenced by a schema-version watermark with a
   two-day margin, which covers v1.0.0's up-to-25-hour dating error (R4,
   R5).
5. Unknown-timing stays need a persisted date-level bound (R6).
6. The by-ID bound reuses the coordinator's timing resolver against
   cached zones only (R7).

## Phase 1 — Design

Artifacts: [data-model.md](data-model.md),
[contracts/identity-retention-and-upgrade-guard.md](contracts/identity-retention-and-upgrade-guard.md),
[quickstart.md](quickstart.md).

### Retention

- Replace `_retired_bootstrap(previous, observed, check_outs, past_days)`
  with `_discharged_bootstrap(previous, observed, path)`. It returns
  `None` when no sweep ran. On the legacy path it returns a copy of the
  previous map. On v3 it drops each pair whose code `observed` maps to
  the same identifier and keeps everything else. `observed` already
  excludes fallback-sourced codes (`all_observed` minus
  `fallback_observed`). The frozen hold at the call site is unchanged.
- `ConflictOnlyEvidence.retire` gains a keyword-only
  `path: str = RESERVATIONS_API_V3`, so existing direct callers in the
  tests (supersession, saturation and capacity tests) keep today's v3
  behavior. The
  `superseded` set is ignored unless `path == RESERVATIONS_API_V3`. The
  horizon clause additionally requires
  `RESERVATIONS_API_V3 in entry.paths and not entry.fallback`. Absence
  still removes a pair on any path. The call site passes `path=path`.
- `check_outs` stays, because `_bounded(fallback_observed, check_outs)`
  still uses it. `past_days` stays on `async_record_refresh` for
  `evidence.advance` and `retire`.

### Watermark

- `IdentityBaseline.upgrade_watermark: str | None = None` is serialized
  by `to_dict` and read by `from_dict`. A present value that is not an
  offset-aware ISO instant raises `ValueError`, so the load fails closed
  with no baseline, as for an unreadable path. The value is normalized
  to UTC.
- The refresh store at the `IdentityBaseline(...)` construction carries
  `previous.upgrade_watermark`. The bootstrap and replace sites keep it
  through `dataclasses.replace`; a brand-new baseline has none.
- `IDENTITY_STORAGE_MINOR_VERSION = 3`. `_IdentityStore._async_migrate_func`
  handles `old_major == STORAGE_VERSION and old_minor in (1, 2)`:
  - A non-mapping payload is returned unchanged, as today.
  - Minor 1 keeps `revalidation_pending: True`.
  - When `old_data.get("bootstrap_codes") is not None`, the payload gets
    `upgrade_watermark = (datetime.now(UTC) + timedelta(days=2))
    .isoformat()`. A minor 1 or 2 payload is always re-derived, even if
    it carries a value from a downgrade, because the earlier release may
    have retired pairs since; a later watermark only refuses more.
  - Otherwise any stale `upgrade_watermark` key is removed, so a payload
    without bootstrap evidence never carries one.
  - Any other version still raises `NotImplementedError`.

  Home Assistant `Store.async_load` then calls plain `async_save` with
  the migrated payload. That save only logs a failed write, so it cannot
  prove persistence. `_IdentityStore` therefore records that this load
  migrated a watermark, and `ReservationIdentityGuard.async_load` saves
  the loaded payload again through `async_save_checked`. If that raises
  `OSError` (`_DeferredWrite` included), the guard sets `_unstored`, so
  every write is refused with the existing `REFUSAL_UNSTORED` until a
  refresh stores the baseline, which carries the watermark, through
  `async_store`. An unpersisted watermark therefore never authorizes a
  write. If Home Assistant restarts first, the next load re-derives a
  later watermark, which only refuses more.

### Refusal

- `ReservationIdentityGuard.__init__` gains a keyword
  `reservations_path: Callable[[], str]`. It defaults to a supplier of
  `RESERVATIONS_API_V3`, so the refusal applies when the path is
  unknown. The coordinator passes
  `lambda: self.reservations_path`.
- New constant `REFUSAL_UPGRADE_WATERMARK` (contract text). After the
  membership test, `classify_write_refusal` refuses when
  `baseline.upgrade_watermark` is set,
  `RESERVATIONS_API_V3 in (self._reservations_path(), baseline.path)`,
  and `hint_check_out_lower_bound(baseline.candidates.get(id))` is
  `None` or `<=` the watermark. The refusal is
  `IdentityWriteRefusal(message, missing_current_code=False)`, and
  `guard_reservation_write` raises it as a plain `GuestyActionError`.
- New pure helpers in `identity.py`:
  - `hint_check_out_lower_bound(hint)` returns the known `check_out`
    instant, else 00:00 UTC of `check_out_floor`, else `None`.
  - `reservation_check_out_lower_bound(reservation)` returns the end of
    `_verified_candidate_interval`, else 00:00 UTC of the floor derived
    by `_check_out_floor`, else `None`.
  - `_check_out_floor(reservation)` returns the latest canonical
    `YYYY-MM-DD` among the reservation's and its segments'
    `check_out_local`, minus one day.

  `_retrieved_hints` stores the floor on every unknown-timing hint.
  `from_dict`'s revalidation downgrade keeps an existing floor.

### By-ID refusal

- `ReservationsCoordinator.resolve_record_timing(reservation)` returns
  `_resolve_v3_timing((reservation,), self._timing_listings(),
  self._zone_cache)[0]`. It is synchronous and uses only zones already
  cached, so an uncached zone leaves the stay date-only and yields the
  lower date-level bound.
- `_authorize_by_id_record`, after every existing check and before
  returning `_ByIdEvidence`, refuses with `refuse("upgrade_watermark")`
  when `coordinator.identity.upgrade_watermark` is set and the bound of
  the resolved `from_v3_api_dict` record is `None` or `<=` it. Any
  exception while computing the bound is also refused
  (`upgrade_watermark`). A record without verified segment dates never
  reaches this check: `validate_record` already refuses it as
  `malformed`, and a partial record is refused there too. A segment
  check-out date the validator filled from the top-level date is the
  record's local check-out date, so it yields a date-level bound like
  any other.
- `_BY_ID_HINTS["upgrade_watermark"]` holds the fixed hint text from the
  contract. `_check_by_id_write` needs no change: the watermark never
  changes, and the record does not change between authorization and
  write.

### Ordering and interactions

- The new check is last in `classify_write_refusal`. Every 008, 012
  and 013 refusal keeps precedence, and a missing-code target still
  takes the 012/014 route. The 014 fallback applies the watermark to the
  record it reads (spec Edge Cases, SC-002a).
- `_execute_recovered_reservation_write` (through
  `guard_reservation_write`), `_check_recovery_witness` (the write
  recheck) and `_check_by_id_write` re-run `classify_write_refusal`, so
  a target that becomes current after the 012 refresh is checked
  against its new hint. `_check_recovery_context` deliberately excludes
  the guard and is unchanged.
- Diagnostics, publication, stale marking and routing code are
  untouched. `sensor.py` is not touched (#297).

## Constitution Check — post-design gate

**PASS**. The design adds no API surface and no new store. It adds one
refusal at the end of an existing chain and one by-ID category. It
retains data only where a later refresh can still use it, and it bounds
that data with existing caps.

## Project Structure

### Documentation (this feature)

```text
specs/015-retired-bootstrap-evidence/
├── spec.md
├── plan.md              # This file
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   └── identity-retention-and-upgrade-guard.md
├── checklists/
│   └── requirements.md
└── tasks.md             # Created by the tasks stage
```

### Source and tests (implementation stage)

```text
custom_components/guesty/
├── identity.py      # retention, FR-001a, watermark, hint floor, refusal
├── actions.py       # by-ID watermark category and hint
└── coordinator.py   # guard path supplier, resolve_record_timing
tests/
├── test_identity.py             # retention, migration, refusal, bounds
├── test_actions.py              # guard and by-ID refusals
├── test_custom_field_service.py # custom-field write refusal
├── test_init.py                 # minor 3 upgrade assertion
└── test_coordinator.py          # path supplier, hint floor end to end
releasenotes/notes/retained-bootstrap-evidence-327-<hex>.yaml
```

**Structure Decision**: Single integration package; no API-layer change.

## Implementation Phases

1. **Retention (US1)**: Bootstrap discharge rules, FR-001a in `retire`,
   and the existing tests that encode the replaced rules (SC-005):
   - `test_unchecked_entry_retires_once_safely_past` asserts retention.
   - `TestEvidenceWriteRefusals::test_growing_window_revalidates` records
     its aging pair on the v3 path, keeping its age-out and window-growth
     intent.
   - `TestEvidenceSaveOrder::test_additions_are_saved_before_identity`
     runs its refreshes on the v3 path, so the supersession save it
     checks still happens.

   The save-order change follows directly from FR-001a ("a legacy-path
   refresh MUST NOT supersede any pair"); it is a retention-rule test,
   which SC-005 treats like an age-retirement test. Suite green.
2. **Watermark and refusal (US2, current targets)**: Minor 3 migration,
   baseline field, hint floor, bound helpers, guard path supplier and
   `REFUSAL_UPGRADE_WATERMARK`. The migration tests that assert minor
   version 2 (`test_store_is_version_one_minor_two` and the stored
   `minor_version` in
   `test_minor_one_payload_downgrades_every_known_hint` in
   `tests/test_identity.py`, and
   `test_step_2_accepted_refresh_saves_minor_two` in `tests/test_init.py`)
   are updated to minor 3; this is the expected schema change, not a
   weakened guard. Tests that preset a minor 1 or 2 payload holding
   `bootstrap_codes` now also receive a watermark; any of them that test
   non-upgrade behavior preset minor 3 instead. Suite green.
3. **By-ID refusal (US2, scenario 7)**: Coordinator helper, by-ID
   category and hint. Suite green, then the release note.

## Validation Plan

- Retention: an uncovered bootstrap pair survives refreshes far past
  its check-out. A match on a grown v3 window discharges it; a
  disagreement aborts. A legacy refresh returning its code keeps it. The
  frozen hold is unchanged.
- FR-001a: sweep, legacy-path, legacy-fallback and v3-fallback pairs are
  held past the horizon; v3-search pairs age out as before. A legacy
  refresh supersedes nothing; absence still retires.
- Migration: minor 1 and 2 payloads with a non-empty map, `{}`, `None`
  and a missing map; a non-mapping payload; the watermark equals frozen
  now + 2 days; storage is rewritten as minor 3; a restart keeps the
  same value; an unreadable watermark loads no baseline. A failed or
  deferred checked save after migration refuses writes as unstored
  until a refresh stores the baseline with the same watermark.
- Refusal: exact bound before, at and after the watermark; unknown
  timing with a floor before and after; no hint; legacy configured path
  with a legacy baseline is not refused; a fallback-served target is
  refused before routing; no 012 refresh and no 014 read follow.
- By-ID: a record before the watermark, at it, and after it; a record
  with no dates stays `malformed`; a record whose zone is uncached uses
  the date-level bound; zero write requests on refusal; message
  privacy.
- Commands: `uv run pytest tests/`,
  `uv run ruff check custom_components/ tests/ scripts/`,
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`,
  `uv run pre-commit run --all-files`.

## Agent Context

`.github/copilot-instructions.md` gains one Active Technologies line for
the identity `Store` minor version 3 and one Recent Changes line. No new
language, framework or tool is introduced.

## Planning Scope

This plan covers design only. Tasks and implementation belong to their
separate Speckit stages. The sweep-time size eviction noted in the spec
is tracked as a separate follow-up issue.
