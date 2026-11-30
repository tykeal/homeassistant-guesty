<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Fail-Closed Bootstrap Evidence Cap

**Feature Branch**: `017-bootstrap-evidence-cap`
**Created**: 2026-11-30
**Status**: Draft
**Tracking Issue**: [#341](https://github.com/tykeal/homeassistant-guesty/issues/341)
**Input**: Decide how the one-time feature 008 legacy identity bootstrap
sweep handles more than 5,000 verified identity pairs without silently
evicting evidence that later protects reservation writes.

## Context and Problem Statement

Feature 008 stores at most 5,000 bootstrap confirmation-code to
reservation-identifier pairs. Its current `_bounded` behavior keeps the
latest check-outs and silently drops earlier pairs. A write to a
reservation represented only by a dropped pair can therefore proceed
without the cross-check that the sweep was meant to supply.

Feature 015 stopped age-retiring retained pairs and added an upgrade
watermark for evidence earlier releases may already have discarded. That
watermark cannot identify losses caused by the current sweep while it is
running. A bounded, partial sweep must not be presented as complete.

## Settled Decisions

- Keep the 5,000-pair storage cap; never evict a bootstrap pair.
- Exactly 5,000 verified pairs is complete and may be stored. More than
  5,000 makes the sweep incomplete.
- An over-cap sweep stores none of that sweep's bootstrap pairs, rejected
  conflict-only pairs, or candidate hints. It records a durable
  incomplete-bootstrap verdict instead.
- Before making the one-time legacy request, the guard MUST durably store
  a pending-sweep marker. If this checked save fails, the request is not
  made and no pending verdict is adopted. The existing unstored refusal
  remains until a baseline is stored. While a v3 baseline has
  `bootstrap_attempted=false`, writes remain blocked before membership;
  ordinary refreshes preserve that flag. Because no request occurred, a
  later setup may safely retry preflight.
- A pending marker survives restart, refuses writes, and is never
  retried automatically. A successful checked final-baseline save clears
  it only after the completed sweep outcome and all associated evidence
  are durable. If the completed outcome is known in memory but the final
  baseline save fails, the existing unstored refusal remains until a
  later checked save stores that outcome without repeating the request.
  A pending marker loaded after interruption, when its outcome is
  unknown, requires the existing entry-reset repair.
- If conflict-only evidence persistence fails, the guard MUST keep the
  pending marker and MUST NOT adopt bootstrap pairs or hints. It MUST NOT
  repeat the request; an unresolved marker after restart uses the
  existing entry-reset repair.
- Persistence order is: checked pending-baseline save; one legacy
  request; checked conflict-only evidence save when applicable; then a
  checked final-baseline save with the completed outcome and pending
  marker cleared. If either checked result save fails, the durable
  pending marker remains the reload verdict.
- While that verdict is present, refuse every reservation write for the
  config entry, including writes to targets that appear in a retained
  baseline and writes that would otherwise use the 012 recovery refresh
  or 014 by-ID fallback. Read-only refresh and entity publication remain
  unchanged.
- The existing remove-and-re-add repair path is the only recovery for
  an incomplete verdict or a pending marker loaded after restart when
  the outcome is unknown. The new config entry follows feature 008's
  existing fresh-install path, which does not run a legacy sweep because
  it has no prior entry identity to reconcile. The reset is explicit and
  discards the old identity evidence; writes under the new entry still
  require all ordinary current-identity and evidence checks. Reloading
  or refreshing the old entry never clears an incomplete or abandoned
  pending verdict.
- Older persisted baselines default to no overflow verdict. Their
  already-evicted pairs cannot be identified; feature 015's upgrade
  watermark remains the guard for that separately tracked loss.
- Keep features 008, 012, 013, 014, and 015 guards intact. Failed or
  ambiguous sweeps keep their existing behavior. Entities remain
  available with last-verified data marked stale after a failed refresh.
- No release or pre-release is part of this feature.

## Decision Rationale

The sweep does not have a safe, universal checkout boundary for all
evicted pairs: a reservation can lack usable timing, and current
check-outs may have been edited. A watermark inferred from only the
retained sample could therefore under-refuse. Refusing every write is
the smallest reliable scope when the identity evidence set is incomplete.

Merely keeping continuity unconfirmed is insufficient: a later refresh
could change the continuity verdict while the missing bootstrap pairs
remain unknown. Treating the bootstrap overflow as conflict-only evidence
compromised would conflate two distinct stores and their data. A dedicated
durable incomplete verdict reuses the established identity refusal and
remove-and-re-add repair behavior without representing partial evidence
as complete or changing feature 013's conflict-only evidence semantics.

## User Scenarios & Testing

### User Story 1 - Never authorize writes from a truncated bootstrap (P1)

As a property manager, I want an oversized legacy identity sweep to fail
closed rather than silently discard pairs, so a later write cannot bypass
identity evidence that the integration could not retain.

**Independent Test**: Exercise sweeps with exactly 5,000 and 5,001
distinct verified code-to-identifier pairs, reload the guard, and verify
the exact-cap sweep remains usable while the over-cap sweep refuses
writes without retaining any partial sweep evidence.

**Acceptance Scenarios**:

1. **Given** a successful sweep with exactly 5,000 distinct verified
   pairs, **When** it is stored and reloaded, **Then** all pairs remain
   present, the pending marker is cleared only after all sweep evidence
   and the final baseline are durable, and the existing write guards
   decide each write.
2. **Given** a successful sweep with 5,001 distinct verified pairs,
   **When** its checked final baseline is stored, **Then** no pairs or
   hints from that sweep are retained, the pending marker is cleared,
   and the durable incomplete verdict continues to block writes.
3. **Given** an over-cap verdict, **When** the guard is reloaded or a
   normal refresh succeeds, **Then** the verdict remains and no write is
   authorized by continuity, recovery refresh, or by-ID evidence.
4. **Given** an incomplete verdict, **When** refresh data is published,
   **Then** the existing availability and stale-data behavior is
   unchanged.
5. **Given** a pending or incomplete verdict, **When** the entry is
   explicitly removed and re-added, **Then** the old verdict is no
   longer used, the new entry follows the existing fresh-install path
   without a legacy sweep, and writes still require every ordinary
   guard to pass.
6. **Given** persistence fails before the sweep, **When** setup runs,
   **Then** the legacy request is not made and no pending verdict is
   adopted; writes remain blocked while the v3 bootstrap is undecided,
   including after an ordinary refresh, and a later setup may safely
   retry preflight because no request occurred.
7. **Given** Home Assistant is stopping before the preflight save,
   **When** setup attempts the checked pending save, **Then** it fails
   without queuing a deferred final write, makes no legacy request, and
   leaves no pending marker after restart; writes remain blocked while
   v3 bootstrap is undecided and a later setup may retry.
8. **Given** a process stops after the sweep starts but before its
   complete outcome is stored, **When** the entry reloads, **Then** the
   pending marker refuses writes and the sweep is not automatically
   retried, even if a later upstream search would return fewer pairs.
9. **Given** conflict-only evidence persistence fails, **When** setup
   continues, **Then** the guard retains pending, adopts no bootstrap
   pairs or hints, refuses writes, and does not repeat the sweep.
10. **Given** evidence storage succeeds but the final baseline save fails,
   **When** the running process persists the known outcome on a later
   checked save, **Then** writes remain refused until that save and the
   sweep is not repeated.
11. **Given** a process restarts before that later checked save,
    **When** it loads the durable pending marker, **Then** writes remain
    refused and the sweep is not automatically retried.
12. **Given** pending or incomplete evidence exists, **When** the
    configured reservation route changes to legacy, **Then** every
    reservation write remains refused until the existing repair path
    clears that entry's evidence.

### Edge Cases

- Duplicate confirmation codes naming different reservations remain an
  ambiguous sweep under feature 008; they are not classified as cap
  overflow.
- Code-less verified reservations do not count as identity pairs.
- Rejected conflict-only pairs from the over-cap sweep are not partially
  written to feature 013 storage.
- Failed or ambiguous sweeps do not become overflow verdicts.
- A later accepted refresh must not clear an overflow verdict.
- A legacy baseline migration must preserve feature 015's existing
  upgrade watermark and default the new verdict to absent.

## Requirements

### Functional Requirements

- **FR-001**: The sweep MUST count distinct verified
  confirmation-code-to-reservation-identifier pairs before bounding or
  persisting any sweep-derived evidence.
- **FR-002**: The sweep MUST accept a count equal to 5,000 and MUST treat
  a count greater than 5,000 as incomplete.
- **FR-003**: An over-cap sweep MUST persist an incomplete verdict and
  MUST NOT persist any partial bootstrap pairs, rejected pairs, or
  candidate hints from that sweep.
- **FR-004**: Before making the legacy request, the guard MUST persist a
  pending-sweep marker using checked storage. It MUST NOT issue the
  request when that save fails and MUST NOT adopt a pending verdict.
  If Home Assistant is stopping and the save would be deferred to its
  final write, the guard MUST fail before queuing the pending payload.
  Since no request occurred, a later setup may safely retry preflight.
- **FR-005**: A pending marker MUST survive reload, refuse every
  reservation write, and prevent an automatic retry. It MUST be cleared
  only after the completed sweep outcome and all associated evidence
  have been durably stored. A known completed outcome after a failed
  final-baseline save may be stored by a later checked save while the
  existing unstored refusal blocks writes.
- **FR-006**: A persisted incomplete verdict MUST survive reload and
  normal refreshes, and MUST refuse every reservation write before any
  012 refresh recovery or 014 by-ID fallback is attempted.
- **FR-007**: The incomplete verdict MUST NOT alter read-only refresh,
  entity publication, availability, stale-data handling, or existing
  identity/continuity/conflict checks.
- **FR-008**: A pending marker MUST remain write-blocking after
  interruption or a failed conflict-only evidence save. If loaded after
  restart with an unknown outcome, it MUST NOT be retried and requires
  entry-reset repair. A failed preflight that issued no request MUST NOT
  adopt pending, and a known completed outcome may be stored by a later
  checked save under the existing unstored refusal. Only removing and
  re-adding the entry can clear an incomplete verdict or an abandoned
  pending marker. The new entry MUST follow the existing fresh-install
  lifecycle without an added legacy request; subsequent writes MUST
  still pass all current-identity and evidence guards.
- **FR-009**: A failed storage write MUST NOT authorize writes based on
  an incomplete verdict that did not reach durable storage.
- **FR-010**: Existing baselines lacking the verdict field MUST load
  without an overflow verdict, and their feature 015 upgrade watermark
  MUST be preserved.
- **FR-011**: Bootstrap sweeps at or below the cap, failed sweeps, and
  ambiguous sweeps MUST retain their existing behavior.
- **FR-012**: The completed sweep outcome MUST be stored atomically with
  its pending-marker transition so an interrupted or failed write cannot
  silently turn an over-cap result into a retryable complete state.
- **FR-013**: If the conflict-only evidence save fails, the guard MUST
  not adopt the bootstrap map or hints or clear pending.
- **FR-014**: For a v3 path with a baseline whose
  `bootstrap_attempted=false`, the guard MUST refuse all reservation
  writes before current-code membership, recovery refresh, or by-ID
  fallback. An ordinary refresh MUST preserve the undecided state. A
  legacy-path entry and a fresh install with its existing completed
  fresh-install verdict are unaffected.
- **FR-015**: Pending and incomplete evidence MUST refuse all reservation
  writes irrespective of the configured reservation route. Changing an
  entry from v3 to legacy MUST NOT bypass either verdict.

### Key Entities

- **Bootstrap verdict**: The one-time outcome for the legacy sweep,
  including whether the attempt completed and whether its evidence set
  exceeded the cap.
- **Bootstrap identity pair**: A verified confirmation code mapped to
  the reservation identifier observed by the sweep.

## Success Criteria

- **SC-001**: A sweep at exactly the configured cap stores every
  verified identity pair without changing its prior write outcomes.
- **SC-002**: A sweep one pair over the cap stores no partial evidence
  and refuses all reservation writes after restart.
- **SC-003**: All existing feature 008/012/013/014/015 checks, read-only
  behavior, and entity stale-data behavior remain unchanged for
  non-overflow cases.
- **SC-004**: The old entry remains write-blocked until removed; after
  explicit removal and re-add, the new entry follows existing fresh
  install behavior and still satisfies all ordinary write guards.

## Assumptions

- The cap applies to distinct usable pairs in the verified identity map,
  not to code-less reservations or duplicate records that do not add a
  distinct mapping.
- Removing and re-adding the config entry is the repository's existing
  repair mechanism for evidence that cannot be trusted. The resulting
  fresh install deliberately does not perform a legacy bootstrap sweep;
  that request is reserved for an existing entry with registered
  reservation entities.
- Earlier releases' sweep-size evictions are not reconstructible; the
  existing feature 015 upgrade watermark is the only applicable guard.
