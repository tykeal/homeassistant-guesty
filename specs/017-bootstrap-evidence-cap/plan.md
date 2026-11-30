<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Implementation Plan: Fail-Closed Bootstrap Evidence Cap

**Branch**: `017-bootstrap-evidence-cap` | **Date**: 2026-11-30
**Spec**: [spec.md](spec.md)
**Tracking**: [#341](https://github.com/tykeal/homeassistant-guesty/issues/341)

## Summary

Prevent the one-time identity bootstrap from presenting an over-cap
suffix as complete. Count verified identity pairs before processing any
sweep evidence. Persist a checked pending marker before the legacy
request, reject over-cap results as a whole, and clear pending only in a
checked final baseline save after all associated evidence is durable.
An undecided v3 bootstrap blocks writes on the configured v3 route;
pending and incomplete verdicts block writes across every route. These
refusals precede recovery or by-ID fallback; ordinary read-only refresh
and feature 015 behavior remain unchanged.

## Technical Context

**Language/Version**: Python 3.14.2 or newer
**Primary Dependencies**: Home Assistant 2026.4.0 or newer; httpx 0.28
**Storage**: Home Assistant `Store` identity baseline and the existing
conflict-only evidence store
**Testing**: pytest with Home Assistant test fixtures; ruff, mypy,
pre-commit
**Target Platform**: Home Assistant custom integration
**Project Type**: Python package under `custom_components/guesty/`
**Performance Goals**: One in-memory count of the already materialized
verified sweep; no additional API request or unbounded persisted map
**Constraints**: 5,000 verified-pair cap; single permitted legacy
bootstrap call; checked writes; do not change stale entity behavior or
existing 008/012/013/014/015 guards
**Scale/Scope**: One config entry's one-time bootstrap state and its
write authorization

## Constitution Check

- **TDD**: Add focused failing tests for the pending protocol, cap
  boundary, persistence/reload, write refusals, and compatibility before
  changing production code.
- **Types and documentation**: Add full annotations and docstrings to
  new helpers and document baseline state invariants.
- **Data integrity**: Never persist partial sweep evidence as complete;
  checked pending and final-baseline writes preserve restart safety.
- **Atomicity**: Production/test code, release note, and task checkbox
  updates are separate commits as required by repository practice.
- **Privacy**: Persist only existing identity pairs plus two booleans;
  do not log codes, reservation IDs, or guest data.
- **Compatibility**: Migrate identity schema minor versions 1–3 without
  changing the feature 015 watermark. Keep fresh-install behavior and
  entity availability unchanged.
- **Scope**: No dependencies, API changes, release, or pre-release.

**Gate**: Pass. The approach reuses the existing identity baseline,
checked store, write-refusal family, and entry-reset repair lifecycle.

## Design and Persistence Sequence

1. Keep `_bounded` unchanged for normal identity maps. In
   `async_record_bootstrap`, first derive the verified code mapping and
   count its distinct pairs.
2. Before `async_bootstrap_identity` calls the legacy source, ask the
   guard to immediately checked-save a baseline with
   `bootstrap_pending=True`. Use a checked-save mode that fails before
   calling Home Assistant's `Store.async_save` if shutdown would defer
   the write; it must not queue a pending payload for the final write.
   Any preflight-save failure suppresses the API call and does not adopt
   a pending verdict. A configured v3 path with
   `bootstrap_attempted=False` remains write-blocked before membership,
   even if an ordinary refresh later stores the baseline and clears the
   unstored refusal. Since no request occurred, a later setup may safely
   retry preflight.
3. On a successful response at or below the cap, retain existing sweep
   processing. Checked-save conflict-only evidence first, then checked
   save the final baseline with pending cleared. If evidence persistence
   fails, leave pending in place and do not adopt bootstrap mappings or
   hints. If the evidence save succeeds but final baseline persistence
   fails, the known result may be adopted behind the unstored refusal and
   stored by a later checked baseline save without repeating the sweep.
4. On an over-cap response, skip all sweep-derived bootstrap mappings,
   hints, and rejected-pair evidence. Checked-save an incomplete verdict
   and clear pending only after that final baseline reaches storage.
5. If the process stops before the final baseline is stored, the earlier
   pending baseline remains durable. Startup does not issue another
   sweep; pending refuses writes until entry-reset repair. If only the
   final baseline save fails, the running process may retain the known
   completed outcome under `_unstored` until a later checked save stores
   it. If the conflict-only evidence save fails, keep pending and do not
   adopt the bootstrap map or hints.
6. Make `async_record_refresh` preserve all bootstrap state. In
   `classify_write_refusal`, refuse a configured v3 path whose baseline
   has `bootstrap_attempted=False` before membership. Pending and
   incomplete verdicts refuse every route before membership.
7. Migrate identity storage minor 3 to 4 while preserving the 015
   watermark and defaulting new fields false for earlier payloads.

### State and Write Outcomes

- **Within cap, fully stored**: pending clears; all prior identity and
  conflict checks govern writes.
- **Over cap, fully stored**: pending clears, incomplete remains; every
  reservation write is refused. Entry reset is required.
- **Pending after interruption/restart**: every write on every route is
  refused; the legacy sweep is not retried. Entry reset is required when
  the outcome is unknown. A known completed outcome may be stored later
  under the existing unstored refusal without repeating the sweep.
- **Preflight save failure**: no legacy request and no pending verdict
  is adopted. Writes remain refused while a configured v3 baseline has
  `bootstrap_attempted=False`, including after refresh clears the
  unstored refusal. A later setup may retry because no request was
  issued.
- **Conflict-only evidence save failure**: leave pending set, adopt no
  bootstrap map or hints, and require entry reset if the outcome is lost
  on restart. Do not retry the legacy request.
- **Final baseline save failure after evidence is durable**: keep writes
  refused as unstored; a later checked baseline save may store the known
  result without repeating the sweep. If restart occurs first, pending
  remains durable and blocks writes.
- **Failed or ambiguous completed sweep**: preserve existing attempted,
  continuity, and refusal behavior; clear pending only after the final
  baseline save.
- **Refreshes and entities**: existing read-only publication and stale
  handling remain unchanged; refreshes preserve pending/incomplete flags.
- **Undecided v3 bootstrap**: while the configured route is v3 and a
  usable baseline has `bootstrap_attempted=False`, writes on that route
  remain refused before current-code membership. Legacy-route writes
  remain available unless a pending or incomplete verdict exists. The
  completed fresh-install verdict is unaffected.

## Project Structure

### Documentation

```text
specs/017-bootstrap-evidence-cap/
├── checklists/requirements.md
├── contracts/bootstrap-identity-evidence.md
├── data-model.md
├── plan.md
├── quickstart.md
├── research.md
├── spec.md
└── tasks.md                 # Added in the next Speckit stage
```

### Source and Tests

```text
custom_components/guesty/identity.py
tests/test_identity.py
tests/test_actions.py
tests/test_coordinator.py
releasenotes/                 # Separate release-note commit
```

**Structure Decision**: Keep the change in the existing identity guard
and tests. Do not add a new module, store, endpoint, or dependency.

## Verification Strategy

Use focused tests first, then the full repository checks before
implementation PR:

```bash
uv run pytest tests/test_identity.py tests/test_actions.py \
  tests/test_coordinator.py -x -q
uv run pytest tests/ -x -q
uv run ruff check custom_components/ tests/ scripts/
uv run --group releasenotes mypy custom_components/ tests/ scripts/
uv run pre-commit run --all-files
```

Verify GitHub CI, review threads, and commit signatures before merging.

## Complexity Tracking

No constitution violations or added architectural components.
