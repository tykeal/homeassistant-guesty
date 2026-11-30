<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

<!-- markdownlint-disable MD041 -->

---

description: "Implementation tasks for fail-closed bootstrap evidence"

---

# Tasks: Fail-Closed Bootstrap Evidence Cap

**Input**: Design documents in `specs/017-bootstrap-evidence-cap/`
(spec.md, plan.md, research.md, data-model.md,
contracts/bootstrap-identity-evidence.md, quickstart.md)

**Tracking Issue**: [#341](https://github.com/tykeal/homeassistant-guesty/issues/341)

**Testing**: Tests are required by the specification and project
constitution. For every production-code task, first add the listed
tests and observe new behavior fail for the intended reason. Keep
baseline-control tests green before and after the change. Never commit
intentionally failing tests or code.

**Organization**: One user story covers fail-closed handling of an
over-cap legacy sweep and its durable write-authorization state. Test
tasks are separated by test file; all implementation tasks depend on the
test-first phase.

**Delivery**: The implementation uses separate commits for code and
tests (`Closes #341`), the Reno note, and the final tasks-only checkbox
updates. Do not cut or suggest a release or pre-release.

## Phase 1: Baseline and source verification

**Purpose**: Verify the current branch and affected lifecycle before
changing source.

- [ ] T001 Run the focused identity, action, and coordinator tests plus
  `uv run pytest tests/ -x -q`, `uv run ruff check custom_components/
  tests/ scripts/`, and
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`.
  Confirm the live bootstrap, checked-store, schema migration,
  `async_record_refresh`, and `classify_write_refusal` behavior matches
  `research.md`. Do not modify source in this task.

**Checkpoint**: Baseline results recorded; no design changes are needed.

## Phase 2: User Story 1 - Refuse writes without complete bootstrap evidence (P1)

**Goal**: A successful sweep is complete only at or below 5,000
verified pairs. An over-cap or unresolved sweep cannot authorize any
reservation write, including after reload, refresh, or route changes.

**Independent Test**: Exercise exact-cap and one-over-cap sweeps,
reload the persisted guard, and verify that the exact-cap result retains
normal write behavior while overflow and unresolved evidence stay
write-blocked without partial sweep evidence.

### Tests for User Story 1

> Write these tests first and observe them fail for the intended reason.

- [ ] T002 [P] Add focused tests in `tests/test_identity.py` for:
  - exactly 5,000 distinct verified pairs all surviving persistence and
    reload, with pending cleared only after the completed outcome is
    durable; and 5,001 producing a durable incomplete verdict with no
    sweep-derived bootstrap pairs, rejected conflict-only pairs, or
    candidate hints;
  - code-less reservations not counting, duplicate/colliding codes
    retaining existing ambiguous-sweep behavior, and deterministic
    overflow regardless of input order;
  - preflight persistence occurring before the legacy request, with a
    failed save suppressing the request and a later setup safely able to
    retry;
  - preflight during Home Assistant shutdown failing before a deferred
    payload is queued, followed by restart without an intervening
    refresh and a safe later retry;
  - conflict-only evidence-save failure retaining pending and adopting
    no bootstrap map or hints; final-baseline failure retaining
    write-blocked state until a later checked save persists the known
    outcome without repeating the request;
  - pending/incomplete persistence and reload, schema-3-to-4 migration
    preserving the feature 015 watermark, strict marker validation, and
    refresh preservation.
- [ ] T003 [P] Add focused tests in `tests/test_actions.py` and
  `tests/test_coordinator.py` for:
  - the undecided `bootstrap_attempted=false` refusal on configured v3
    before current-code membership, 012 recovery, or 014 by-ID fallback;
  - pending and incomplete refusals on every route, including after a
    configured-route switch to legacy, while undecided legacy-route
    behavior remains unchanged;
  - ordinary refresh preserving undecided, pending, and incomplete
    state, and completed fresh-install, at-cap, failed, and ambiguous
    behavior remaining compatible;
  - removing and re-adding an entry with pending/incomplete evidence:
    the old entry stays blocked, the new entry makes no legacy request,
    and its writes still pass ordinary identity and evidence checks.

**Checkpoint**: New tests fail for missing behavior; baseline controls
remain green.

## Phase 3: Implement bootstrap evidence state and refusals

**Purpose**: Implement the one-time checked persistence protocol without
changing unrelated identity, routing, or entity behavior.

- [ ] T004 In `custom_components/guesty/identity.py`, add and validate
  the durable pending and incomplete baseline fields; serialize and
  deserialize them strictly; migrate schema minor versions 1–3 to 4
  while preserving feature 015's version-3 watermark. Add an immediate
  checked-save option for preflight that raises before calling
  Home Assistant's store when shutdown would defer the write.
- [ ] T005 In `custom_components/guesty/identity.py`, count distinct
  verified identity pairs before processing sweep-derived evidence.
  Keep `_bounded` unchanged elsewhere. Retain normal processing at or
  below 5,000; for overflow, store no evidence from that sweep and
  persist the incomplete verdict only after the checked preflight.
  Preserve the checked order for conflict-only evidence and final
  baseline, keeping pending on any unresolved result-save failure.
  When only the final baseline save fails, retain the known completed
  outcome behind the unstored refusal and allow a later checked save to
  persist it without repeating the legacy request.
- [ ] T006 In `custom_components/guesty/identity.py` and
  `custom_components/guesty/__init__.py`, carry all bootstrap state
  through refresh and setup. Suppress the legacy request when preflight
  cannot be durably stored; do not queue pending state during shutdown;
  retain the existing fresh-install path and never retry a durable
  pending sweep after reload.
- [ ] T007 In `custom_components/guesty/identity.py`, implement
  pre-membership write refusals: pending and incomplete on every route,
  and `bootstrap_attempted=false` on the configured v3 route only.
  Preserve existing refusal precedence and ensure neither 012 recovery
  nor 014 by-ID fallback bypasses these states.
- [ ] T008 Update only directly related refusal text and code
  documentation in `custom_components/guesty/strings.json`,
  `custom_components/guesty/translations/en.json`, and
  `custom_components/guesty/identity.py`; explain when writes are
  refused and the existing remove-and-re-add repair behavior. Keep the
  translations identical where the repository requires it.

**Checkpoint**: Focused tests pass; the 008/012/013/014/015 guards and
entity refresh behavior are unchanged.

## Phase 4: Polish and delivery

- [ ] T009 Run the quickstart validation: focused tests, then
  `uv run pytest tests/ -x -q`,
  `uv run ruff check custom_components/ tests/ scripts/`,
  `uv run --group releasenotes mypy custom_components/ tests/ scripts/`,
  and `uv run pre-commit run --all-files`. Resolve all failures.
- [ ] T010 Add a Reno note under `releasenotes/notes/` describing the
  fail-closed overflow behavior. Commit it separately from code and
  tests.
- [ ] T011 Verify all applicable spec scenarios, CI checks, review
  threads, and pushed commit signatures on the implementation PR. Flip
  only completed task checkboxes in this file and commit those
  checkbox-only changes separately.

## Dependencies and Execution Order

### Phase dependencies

- Phase 1 → Phase 2 → Phase 3 → Phase 4.
- The test-first phase blocks all production changes.
- T004 supplies schema and checked-storage behavior required by T005–T007.
- T005 and T006 supply durable bootstrap state required by T007.
- T009 depends on all source, test, and directly related documentation
  changes being complete.
- T010 and T011 are separate commits after implementation validation.

### Parallel opportunities

- T002 and T003 touch separate test modules and can be authored in
  parallel after the baseline.
- Production changes share `identity.py` and should be applied in
  dependency order rather than concurrently.

## Requirement Traceability

| Requirement | Tasks |
| ----------- | ----- |
| FR-001–FR-003, FR-011 | T002, T005 |
| FR-004, FR-008, FR-012, FR-013 | T002, T004–T006 |
| FR-005–FR-007, FR-014–FR-015 | T003, T006–T007 |
| FR-009–FR-010 | T002, T004 |
| SC-001–SC-004 | T002–T003, T005–T009 |

## Task Status and Commit Discipline

- All tasks are unchecked at generation time.
- Mark a task complete only after its work and verification are done.
- Keep code/tests, release note, and task checkbox changes in separate
  commits.
