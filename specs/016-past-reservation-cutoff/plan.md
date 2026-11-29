<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Past Reservation Cutoff for Upcoming and Selection

**Date**: 2026-11-29 | **Spec**: [spec.md](spec.md)
**Input**: `specs/016-past-reservation-cutoff/spec.md`
**Tracking Issue**: [#297](https://github.com/tykeal/homeassistant-guesty/issues/297)

## Summary

Stop presenting a stay as upcoming, or selecting it as the current or
next reservation, once its checkout may have passed and cannot be
proven otherwise. Keep the history window, identity and write guards.

1. **Checkout outcome (FR-001 to FR-005)**: `_checkout_expired` in
   `coordinator.py` becomes `_checkout_outcome`, which returns `past`,
   `pending` or `indeterminate`. Exact and verified-zone rules are
   unchanged. Without a verified zone, a date-only checkout is past
   before the UTC date of `now − 12h`, pending on or after the UTC date
   of `now + 14h`, and indeterminate between them. No date and no
   instant is indeterminate.
2. **Projection marker (FR-006, FR-007)**: `GuestyReservation` gains
   `checkout_indeterminate: bool = False`. `_project` sets it on the
   `unknown` projections whose outcome is indeterminate, and clears it
   on every other projection it returns.
3. **Segment choice (FR-008)**: `_select_segment` prefers the earliest
   pending date-only segment, then the earliest indeterminate one,
   before falling back to the latest segment.
4. **Sensor (FR-007, FR-009)**: `_build_upcoming` skips marked records
   before the ten-item limit. `_select_reservation` ranks a marked
   record after every `checked_in` and `confirmed` candidate and before
   `checked_out`.
5. **Docs (FR-013)**: README bullets, the
   `listing_timezone_unverified` repair text and a reno note.

The history window, attribution, identity, write routing, stale display
and availability rules are unchanged (FR-011).

## Technical Context

**Language/Version**: Python 3.14+ (`pyproject.toml` requires `>=3.14.2`)
**Primary Dependencies**: Home Assistant `>=2026.4.0`, httpx; standard
library `datetime`/`zoneinfo` (feature 011) only
**Storage**: None. The marker is an in-memory projection field; nothing
is persisted.
**Testing**: pytest, pytest-asyncio, pytest-homeassistant-custom-component,
respx, pytest-freezer; run through `uv`
**Target Platform**: Home Assistant custom integration
**Project Type**: Python Home Assistant integration
**Performance Goals**: Two `timedelta` additions per publication per
date-only projection; no new request or cache.
**Constraints**:

- Fail closed on presentation; never claim a stay is past, today or
  future without proof (feature 013 FR-004b).
- No new exact instant is derived for a reservation; date-only decisions
  compare calendar dates (FR-010).
- No feature 008, 012, 013, 014 or 015 guard changes; the history window
  margin (013 R4 decision 8) is unchanged.
- `_STATUS_PRIORITY` values and every sensor attribute shape are
  unchanged (FR-012).

**Scale/Scope**: One coordinator module, one sensor module and one model
field. No new service, option, entity, attribute or diagnostics key.

## Constitution Check

Pre-research gate: **PASS**.

- **Code quality/TDD**: Tests for each outcome, the marker, segment
  choice, the upcoming list and selection are written first and fail on
  `main`. Ruff, mypy strict, 100% docstrings and the full suite remain
  gates.
- **API client boundary**: The model gains one optional projection
  field next to `reservation_status`; no HTTP, parsing or validation
  code in `api/` changes.
- **User experience**: Entities stay available; state values and
  attribute shapes are unchanged. The repair notice and README explain
  the policy.
- **Performance**: No new request, cache, retry or timer.
- **Security/privacy**: No new log or message content.
- **Phased development**: Two phases with a green suite at each
  boundary (see [phases](#implementation-phases)).
- **Licensing/commit gates**: New documents carry SPDX headers; the
  implementation follows REUSE, lint, type and DCO rules.
- No constitution violation is required.

## Phase 0 — Research Findings

[research.md](research.md) records each decision with alternatives. No
NEEDS CLARIFICATION remains. The decisions that shape the design:

1. The cutoff lives in the shared projection; the sensor reads a marker
   (R1).
2. The unverified-zone bounds come from the UTC−12 to UTC+14 offset
   range and compare calendar dates only (R2).
3. Indeterminate stays rank after eligible candidates and before history
   (R3), and the same holds for segment choice (R4).
4. The marker is a defaulted model field set explicitly by `_project`
   (R5), and one classification helper replaces `_checkout_expired`
   (R6).
5. Publication lag and time-driven re-projection are out of scope (R7).

## Phase 1 — Design

Artifacts: [data-model.md](data-model.md),
[contracts/upcoming-and-selection.md](contracts/upcoming-and-selection.md),
[quickstart.md](quickstart.md).

### Classification (`coordinator.py`)

- Module constants `_EARLIEST_LOCAL_OFFSET = timedelta(hours=-12)` and
  `_LATEST_LOCAL_OFFSET = timedelta(hours=14)`, documented as the IANA
  offset range.
- A `Literal["past", "pending", "indeterminate"]` alias for the outcome.
- `_checkout_outcome(check_out, check_out_local, zone, now)`:
  - `check_out` set: `past` when `now >= check_out`, else `pending`.
  - Otherwise parse `check_out_local` with `_parse_local_date`; `None`
    gives `indeterminate`.
  - Verified zone: `past` when the date is before
    `now.astimezone(zone).date()`, else `pending`.
  - No verified zone: with `utc_now = now.astimezone(UTC)`, `past` when
    the date is before `(utc_now + _EARLIEST_LOCAL_OFFSET).date()`,
    `pending` when it is on or after
    `(utc_now + _LATEST_LOCAL_OFFSET).date()`, else `indeterminate`.
- `_checkout_expired` is removed; its three call sites compare the
  outcome with `"past"` or `"pending"`.

### Projection (`coordinator.py`)

- Single segment: compute the outcome once (legacy passes only the
  instant, as today). `past` returns `checked_out` with
  `reservation_status=None` and the marker `False`. A V3 record with
  unknown timing returns `unknown`, the source `reservation_status` and
  `checkout_indeterminate=(outcome == "indeterminate")`. Every other
  return sets the marker `False` explicitly.
- Several segments: after `_select_segment` and `_segment_status`, set
  `checkout_indeterminate` to `status == "unknown"` and the selected
  segment's outcome is `indeterminate`.
- `_segment_status` uses the outcome for its expiry test; its mapping is
  otherwise unchanged.
- `_select_segment` splits its date-only tier into pending and
  indeterminate lists, both ordered by
  `(_parse_local_date(check_in_local) or date.max, raw_position)`.

### Sensor (`sensor.py`)

- `_select_reservation` computes a `(priority, 0)` rank from
  `reservation_status or status`, or `(_STATUS_PRIORITY["confirmed"], 1)`
  when `checkout_indeterminate`. Strictly lower ranks replace the best,
  so ties keep the published order. The docstring states the new order.
- `_build_upcoming` skips records with `checkout_indeterminate`; its
  docstring replaces the claim that only `checked_out` stays are
  excluded.

### Model (`api/models.py`)

- `checkout_indeterminate: bool = False` after `partial`, with an
  `Attributes` docstring entry.

### Documentation

- README "Unverified listing timezones" and ended-stay bullets
  (~136-145): a stay is no longer upcoming once its checkout has passed;
  without a verified timezone a stay is left out of
  `upcoming_reservations` while its checkout may already have passed
  somewhere, and setting the timezone makes the checkout day decidable.
- `strings.json` and `translations/en.json`
  `issues.listing_timezone_unverified.description`: the same policy in
  one sentence.
- `releasenotes/notes/past-reservation-cutoff-297-<hex>.yaml` with a
  `fixes` entry.

### Ordering and interactions

- `_within_window` and its margin are unchanged, so an indeterminate stay
  remains published exactly as long as it does today.
- Identity hints, write routing and diagnostics never read the marker.
- `_with_guest` and `_sorted_publication` use `replace` and sort keys
  that do not read the marker, so it survives guest attachment and the
  feature 011 order is unchanged.
- The stale path calls the same `_publish_reservations` with the current
  instant, so the marker is recomputed on every stale re-projection.

## Constitution Check — post-design gate

**PASS**. The design adds no API request, store or option. It narrows
what is presented, using one classification helper that replaces an
existing one, and one projection field.

## Project Structure

### Documentation (this feature)

```text
specs/016-past-reservation-cutoff/
├── spec.md
├── plan.md              # This file
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/
│   └── upcoming-and-selection.md
├── checklists/
│   └── requirements.md
└── tasks.md             # Created by the tasks stage
```

### Source and tests (implementation stage)

```text
custom_components/guesty/
├── coordinator.py        # outcome helper, projection marker, segments
├── sensor.py             # upcoming filter, selection rank
├── api/models.py         # checkout_indeterminate field
├── strings.json          # repair notice text
└── translations/en.json  # repair notice text
README.md
tests/
├── test_coordinator.py         # outcomes, marker, segments, stale
└── test_reservation_sensor.py  # upcoming, selection, financial
releasenotes/notes/past-reservation-cutoff-297-<hex>.yaml
```

**Structure Decision**: Single integration package; no API-layer
behavior change.

## Implementation Phases

1. **Coordinator (US1, US2, US4)**: The outcome helper, the model field,
   the projection marker and the segment tier.
   `test_unverified_timezone_expiry_bound` changes: at 12:00 UTC its
   06-14 checkout is now past (SC-004). Any other assertion that relied
   on an indeterminate stay being upcoming or preferred is updated and
   listed in the commit body. Suite green.
2. **Sensor and docs (US1–US4, FR-013)**: The upcoming filter, the
   selection rank, README and repair text. Suite green, then the release
   note.

## Validation Plan

- Outcomes: exact instant one minute before, at and after; verified
  zones ahead of and behind UTC on, before and after the checkout day;
  absent and invalid zones at 02:00 and 12:00 UTC around the band edges
  (10:00 UTC on C and 12:00 UTC on C+1).
- Projection: marker and source status on single- and multi-segment
  stays; `checked_in` and `confirmed` sources; canceled stays unchanged.
- Segments: A → B → A with an indeterminate earlier and a pending later
  segment on the unverified listing.
- Sensor: eleven expired plus one future; indeterminate excluded from
  upcoming; ranking against `checked_in`, `confirmed`, `checked_out` and
  `canceled`; a selected indeterminate stay shows `unknown`; financial
  sensors follow the selection.
- Stale: a failed refresh re-projects with the new instant and keeps
  `stale: true`.
- Unchanged: identity, write, by-ID and diagnostics suites pass without
  edits.
- Commands: `uv run pytest tests/`,
  `uv run ruff check custom_components/ tests/ scripts/`,
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`,
  `uv run pre-commit run --all-files`.

## Agent Context

`.github/copilot-instructions.md` gains one Recent Changes line. No new
language, framework, storage or tool is introduced, so Active
Technologies is unchanged.

## Planning Scope

This plan covers design only. Tasks and implementation belong to their
separate Speckit stages. Time-driven re-projection between refreshes is
tracked as follow-up issue #343.
