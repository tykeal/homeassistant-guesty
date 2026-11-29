<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Retained Bootstrap Evidence and Upgrade Guard

**Feature Branch**: `015-retired-bootstrap-evidence`
**Created**: 2026-11-29
**Status**: Draft
**Tracking Issue**: [#327](https://github.com/tykeal/homeassistant-guesty/issues/327);
related #314, #321
**Input**: Retired bootstrap identity pairs cannot be restored when the
configured past-day window (`past_days`) grows. Decide a fail-closed
treatment for reservations whose only cross-path evidence was retired,
without weakening the feature 008, 012, 013 or 014 identity, continuity,
routing or privacy guards.

Feature 008 performs a one-time legacy bootstrap sweep for an upgrading
entry and keeps its confirmation-code to reservation pairs as cross-path
evidence. A pair the v3 path never covers is later retired unchecked once
its reservation checked out more than `past_days` ago, on the premise that
it "can never appear in a future window". That premise is false: the user
may later increase `past_days`, bringing the reservation back into the
window. The sweep is never repeated, so the retired evidence cannot be
restored, and the re-entering reservation is then written to without the
cross-check it would have had. Feature 014's by-identifier fallback reaches
the same reservations without any window at all.

## Clarifications

### Settled Decisions

- Only data that can be reliably proven actionable and useful is kept.
  The one-time sweep stays one-time; nothing is re-requested.
- Fail closed: a write whose identity cross-check may have depended on
  bootstrap evidence that is already gone is refused with an explanatory
  error.
- Feature 008, 012, 013 and 014 guards keep their meaning and order; this
  feature only keeps evidence longer and adds one refusal.
- Entities stay available and keep showing the last verified data, marked
  stale when a refresh fails (feature 013 owner decision). Publication of
  reservation data is not changed by this feature.
- No release or pre-release is part of this feature.

### Derived Decisions and Rationale

- **Stop retiring bootstrap pairs by age**: Two treatments were offered:
  keep bounded bootstrap evidence for conflict detection, or refuse writes
  that depended on retired evidence. For pairs this release still holds,
  keeping them is chosen. Feature 008 retired an unchecked pair only on
  the premise that its reservation "can never appear in a future window";
  #327 shows that premise is false, because `past_days` has no maximum. A
  pair is therefore still the only cross-path evidence for a reservation
  that can return, which is exactly what makes it actionable, and the
  owner's rule keeps it. A pair now leaves the map only when a v3-path
  refresh's own search covers it without conflict. A legacy-path refresh
  no longer discharges it: there the pair is same-path evidence that
  agrees by construction, so a match proves nothing. After such a
  discharge the pair survives a return to v3 only if its stay was in the
  last legacy refresh, and then only as softer carried-over evidence
  subject to the size bound; otherwise rolling back to the legacy path
  and returning to v3 would lose it. The map is already
  bounded: the sweep stores at most the per-map bound of 5,000 pairs and
  the map only ever shrinks afterwards, so no new cap, eviction or
  compromise marker is needed. Feature 008 already keeps legacy evidence
  retained across a path switch the same way, bounded but never aged out.
- **Unobservable conflict-only pairs are held too**: The sweep also
  records the codes of rejected legacy records as feature 013
  conflict-only evidence; legacy-path refreshes and the legacy not-found
  fallback record such pairs too. Feature 013 ages a dated pair out once
  the window no longer reaches it, relying on its window-growth
  revalidation to record it again. Only the v3 search itself can do that
  for the life of the entry: the legacy path retires and a path switch
  does not re-record anything, and the fallback drops the stay hint of a
  reservation it found invalid, so it never looks that reservation up
  again. A pair is therefore aged out only when the v3 search itself
  recorded it; every other pair is held. For the same reason as bootstrap
  discharge, a legacy-path refresh no longer supersedes any pair; a pair
  still leaves when a v3-path refresh's own search fully verifies its
  reservation, or when its reservation is confirmed absent. Held pairs
  permanently use part of feature 013's existing 5,000-pair capacity,
  which grows on long-lived legacy-path entries and whose saturation
  already fails closed; no new cap is added.
- **Why not a date-based refusal for held pairs**: A refusal keyed on a
  retired pair's check-out compares a legacy-dated instant with a v3-dated
  one, and a reservation's dates can be edited after its pair is gone, so
  no fixed margin proves which stays it covers. A retained pair is
  compared by confirmation code, the existing feature 008 FR-032 check,
  so it needs no dates at all. A returning reservation that matches its
  pair is cross-checked and discharged; one that disagrees aborts the
  refresh and refuses every write, exactly as feature 008 requires for any
  bootstrap conflict. The feature 014 conflict check already consults the
  same map, so by-identifier writes are covered too.
- **Earlier-release history fails closed with an upgrade watermark**: A
  baseline stored by an earlier release may already have retired pairs,
  and which ones cannot be known. For such a baseline that recorded a
  bootstrap map, empty or not, the moment it is first loaded by this
  feature plus two days becomes a persisted upgrade watermark. Every
  earlier age retirement removed a pair whose stored check-out was at least
  `past_days` (one day or more) before it ran. That stored check-out may
  itself be off: the earlier release could date a v3 stay from the UTC
  date of a written timestamp, up to about a day early, and across a DST
  change up to about 25 hours early. The two added days cover that error
  and the less-than-a-day difference between legacy and v3 dating, so,
  with the stay's dates unchanged since they were stored, any later
  dating of the stay checks out before the watermark. A
  v3-path write to a reservation that cannot be proven to check out after
  the watermark is refused. The watermark is set once, never moves, and is
  written back to storage as part of loading, so a restart does not move
  it. An earlier-release baseline is recognized by its stored schema
  version, not by a missing field.
- **Upgrade over-refusal is bounded**: The watermark refuses reservations
  whose check-out lower bound is at or before it: those checking out
  before the load or within two days after it, and stays with unknown
  exact timing whose latest local check-out date is no later than three
  days after the load's UTC date, which can include a guest still in
  residence for up to about four and a half days. The window's first date
  is the feature 013 horizon (the search adds a one-day pad), so in
  steady state all of them leave the window within `past_days` plus five
  days of the upgrade.
- **Residual for history lost before this feature**: A stay whose pair an
  earlier release had retired, and whose real check-out is later than
  the one that release stored by more than the margin, cannot be
  recognized: no data on hand links it to the lost pair. That needs the
  stay's dates to have changed after the earlier release dated it, by an
  extension or an edit. Closing that would mean refusing every
  reservation created before the upgrade, which would disable the
  integration for its existing bookings. This residual exists only for
  evidence lost before this feature, needs a post-checkout date edit, and
  is recorded as an accepted limitation. Earlier releases also
  discharged pairs on legacy-path refreshes, whatever their check-out. A
  stay discharged that way is covered by the watermark if it checked out
  before it; otherwise by the carried-over legacy evidence if it was in
  the last legacy refresh; otherwise it is accepted under feature 008's
  entry-level continuity, like a stay the sweep never covered. This
  feature itself never loses a pair a refresh cannot record again, so the
  residual cannot grow.
- **No watermark without bootstrap evidence**: Fresh installs, legacy-path
  entries and entries whose sweep failed or was ambiguous recorded no
  bootstrap pairs, so nothing can have been retired and nothing changes
  for them. A baseline first stored by this feature never gets a
  watermark, because it never retires a pair.
- **Per-reservation refusal for lost history, not an entry-wide abort**:
  Had an earlier release kept a lost pair, a returning reservation whose
  v3 identifier disagreed with it would have aborted the refresh (feature
  008 FR-032). For lost pairs the watermark refuses only the reservations
  it covers instead. Every pair still held keeps feeding the entry-wide
  abort unchanged; a lost pair could only ever speak for its own finished
  stay, whose writes are exactly what is refused. Refusing every write
  whenever the window reaches back past the watermark would disable the
  integration for a configuration change, with no stay better protected.
- **Where the check-out comes from**: A target is proven to check out
  after the watermark by a check-out lower bound. When the exact stay
  timing is known, the bound is the verified UTC check-out instant. When
  feature 011 leaves the exact timing unknown (missing or invalid listing
  times, DST gaps or overlaps), the bound is the start of the UTC day
  before the latest local check-out date, which no listing offset can
  precede; such stays keep their door codes and remain writable when the
  bound is after the watermark, so feature 011's unchanged write outcome
  holds. For a current target the bound comes from its stay hint from the
  last stored accepted refresh, including a target the legacy fallback is
  serving; the hint records the date-level bound as a date only. For the
  feature 014 fallback it comes from the by-identifier record itself. A
  target with no hint, which needs more current reservations than the
  5,000-hint bound, or with no check-out date at all has no bound.
- **Same refusal family**: The watermark refusal is a new explanatory
  message in the existing identity write-refusal family, evaluated after
  every existing conjunct and the current-identity membership test. It is
  not a missing-code refusal, so it never triggers the feature 012
  recovery refresh or the feature 014 by-identifier read. The feature 014
  fallback reuses its existing found-but-refused outcome with a new
  fixed-text category.
- **v3 path only**: The watermark refusal applies while the configured
  reservation path is v3 or the identity baseline was produced by the v3 path,
  which includes writes the legacy fallback serves on that path. On the legacy
  path no cross-path question arises: identifiers come from the legacy
  resource, writes go back to it, the bootstrap evidence is same-path and
  continuity is not applicable. The legacy fetch also returns every checked-in
  reservation with no date bound, so a stale checked-in stay long past its
  check-out is a current legacy target; refusing it would be steady-state
  over-refusal that protects nothing. The watermark is still kept on the
  legacy path, so a later switch back to v3 is guarded.
- **Reservations the sweep never covered are out of scope**: The sweep
  selected reservations by check-in date, plus every reservation then
  checked in. A stay that began before the sweep window and was not
  checked in at sweep time was never swept, and feature 008 accepts writes
  to it under entry-level continuity. That is feature 008's design, not
  this issue.
- **Sweep size eviction is out of scope**: A sweep larger than the
  per-map bound keeps only the latest check-outs. That loss happens once,
  at sweep time, does not depend on `past_days` growing, and for earlier
  releases cannot be detected after the fact. It is tracked as a separate
  follow-up issue.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Cross-check returning reservations (Priority: P1)

As a property manager, when I increase the past-day window and older
reservations reappear, I want them checked against the bootstrap evidence
the integration recorded for them, so a write never relies on a
cross-check that no longer exists.

**Why this priority**: This is the defect in #327. A wrong-identity write
can attach notes, statuses or custom fields to the wrong stay.

**Independent Test**: With a swept entry whose bootstrap pair for an old
reservation was never covered, run refreshes long past its check-out,
then increase `past_days` so the reservation is returned again; verify the
pair was kept, and that a matching return discharges it while a
disagreeing one aborts the refresh.

**Acceptance Scenarios**:

1. **Given** an uncovered bootstrap pair whose reservation checked out
   long before the window, **When** any number of refreshes succeed,
   **Then** the pair is still held.
2. **Given** that held pair, **When** a larger `past_days` returns its
   reservation with the same identifier, **Then** the pair is discharged
   and writes to it behave as for any cross-checked reservation.
3. **Given** that held pair, **When** a larger `past_days` returns its code
   under a different identifier, **Then** the refresh aborts and every
   write is refused, as feature 008 FR-032 requires.
4. **Given** that held pair, **When** a feature 014 by-identifier record
   carries its code under a different identifier, **Then** the existing
   by-identifier conflict check refuses the write.
5. **Given** a held pair and frozen feature 013 conflict-only evidence,
   **When** a refresh succeeds, **Then** the bootstrap map is held
   unchanged, as today.
6. **Given** a conflict-only pair the sweep recorded from a rejected
   legacy record, on the v3 path, **When** refreshes run long past its
   check-out bound, **Then** the pair is still held, and **When** a larger
   `past_days` returns its code under a different identifier, **Then** the
   existing feature 013 conflict handling applies.
7. **Given** a swept entry with a held pair that rolls back to the legacy
   path, **When** a legacy refresh returns the pair's code, the entry
   later returns to v3 and `past_days` grows to return its reservation,
   **Then** the pair is still held and is compared as in scenarios 2
   and 3.
8. **Given** a swept entry holding a conflict-only pair the sweep
   recorded, rolled back to the legacy path, **When** a legacy refresh
   returns that reservation as valid with the pair's code, the entry
   returns to v3 and `past_days` grows, **Then** the pair is still held.
9. **Given** a conflict-only pair the legacy not-found fallback recorded
   from an invalid record, or one a legacy-path refresh recorded before a
   switch to v3, **When** refreshes run long past its bound, **Then** the
   pair is still held.
10. **Given** a conflict-only pair the v3 search recorded, **When** its
    bound falls behind the window, **Then** it ages out exactly as feature
    013 specifies today.

---

### User Story 2 - Fail closed on history lost before upgrading (Priority: P1)

As a property manager upgrading from an earlier release, I want writes to
reservations whose bootstrap evidence that release may already have
discarded to be refused, so the upgrade never silently trusts an unchecked
identity.

**Why this priority**: Earlier releases already retired pairs; that loss
cannot be undone, only guarded.

**Independent Test**: Load a baseline stored by an earlier release that
holds bootstrap evidence, verify the watermark is the load time plus two
days and persists across a restart, then attempt writes to reservations on both
sides of it. Load one without bootstrap evidence and verify there is no
watermark.

**Acceptance Scenarios**:

1. **Given** a baseline from an earlier release with a bootstrap map,
   empty or not, **When** it is first loaded, **Then** the watermark
   equals the load time plus two days and is written back to storage.
2. **Given** a recorded watermark, **When** Home Assistant restarts,
   **Then** the same watermark is loaded and the same writes are refused.
3. **Given** a baseline from an earlier release with no bootstrap map, or
   a baseline first stored by this feature, **When** it is loaded,
   **Then** no watermark exists and no write outcome changes.
4. **Given** a watermark, a v3-path baseline and a larger `past_days` that
   returns a reservation with a code, **When** a note, status or
   custom-field write targets it and its check-out lower bound is at or
   before the watermark, **Then** the write is refused with the
   upgrade-watermark message, no write request is sent, no recovery
   refresh runs and no by-identifier read occurs.
5. **Given** a watermark, **When** a write targets a current reservation
   whose check-out lower bound is after the watermark, including one with
   unknown exact timing whose date-level bound is after it, **Then** this
   feature does not refuse it.
6. **Given** a watermark, **When** a write targets a current target with
   no check-out lower bound, **Then** it is refused.
7. **Given** a watermark and a target absent from the search, **When** the
   feature 014 by-identifier record's check-out lower bound is at or
   before the watermark, or it has none, **Then** the fallback refuses it
   as found but refused and sends no write.
8. **Given** a watermark and a target the legacy fallback is serving on
   the v3 path, **When** its stay hint's lower bound is at or before the
   watermark, **Then** the write is refused before any routing decision.
9. **Given** a watermark and an entry on the legacy path, **When** a write
   targets a current checked-in reservation whose check-out is long past,
   **Then** this feature does not refuse it.
10. **Given** a watermark, **When** `past_days` shrinks and later grows,
    or conflict-only evidence is frozen, **Then** the watermark is
    unchanged.

### Edge Cases

- A conflicting bootstrap pair is held, as today.
- A pair without a known check-out is held, as today; it was never retired
  by age and still is not.
- While conflict-only evidence is compromised or saturated the refresh
  concludes nothing new: the bootstrap map and watermark are both held.
- Removing and re-adding the integration entry starts a new baseline with
  no watermark; that is the existing repair path for identity evidence.
- A watermark refusal is not a missing-code refusal, so the feature 012
  recovery and feature 014 by-identifier paths are not entered for a
  current target.
- A refused write sends no request and changes no published data; entities
  remain available.
- Under a watermark, a returning reservation absent from the search or
  returned without a code, not served or looked up by the legacy
  fallback, and otherwise eligible for the feature 014 by-identifier read
  still takes the feature 012 recovery refresh and that read, because its
  check-out is only verified by the read; the fallback then refuses it and
  sends no write. One the legacy fallback serves with a code is refused by
  FR-007 directly; any other one is refused by the existing feature 012 or
  014 not-eligible outcome. Every case sends zero write requests.
- Held pairs keep their stay hints only as long as the existing hint bound
  keeps them; the comparison is by code and needs no hint.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST NOT remove a bootstrap pair because of its
  reservation's age. A pair MUST leave the bootstrap map only when a
  v3-path refresh's own search, not the legacy fallback, covers it
  without conflict (feature 008 discharge); a legacy-path refresh MUST
  leave the map unchanged.
- **FR-001a**: System MUST NOT age out a feature 013 conflict-only pair
  unless the v3 search itself recorded it (not only the legacy path, the
  legacy sweep or the legacy not-found fallback). A legacy-path refresh
  MUST NOT supersede any pair. A pair MUST still leave when a v3-path
  refresh's own search fully verifies its reservation or the reservation
  is confirmed absent, and held pairs MUST count toward feature 013's
  existing capacity and saturation.
- **FR-002**: The bootstrap map MUST stay within the existing per-map
  bound set when the sweep stores it and MUST NOT grow afterwards; no new
  eviction is introduced.
- **FR-003**: Held bootstrap pairs MUST keep feeding the existing feature
  008 refresh comparison and the feature 014 by-identifier conflict check
  unchanged, including the entry-wide abort on disagreement.
- **FR-004**: While feature 013 conflict-only evidence is frozen, system
  MUST hold the bootstrap map and the watermark unchanged.
- **FR-005**: The upgrade watermark MUST be an optional UTC instant stored
  with the identity baseline that survives restarts and reloads and never
  changes once set.
- **FR-006**: When a baseline stored by an earlier release (an earlier
  stored schema version) that recorded a bootstrap map, empty or not, is
  first loaded, system MUST set the watermark to the load time plus two
  days and write it back to storage. A baseline that never recorded a
  bootstrap map, or that was first stored by this feature, MUST have no
  watermark.
- **FR-007**: When a watermark exists and either the configured
  reservation path is v3 or the identity baseline was produced by the v3
  path, system MUST refuse a reservation write to a
  current target whose check-out lower bound is at or before the
  watermark, or that has no lower bound, with an explanatory message
  naming the reservation and the reason. The lower bound is the verified
  UTC check-out instant when the exact timing is known, otherwise the
  start of the UTC day before the latest local check-out date, taken from
  the target's stay hint from the last stored accepted refresh.
- **FR-008**: The FR-007 refusal MUST be evaluated after every existing
  identity refusal and after the current-identity membership test, and
  MUST NOT be reported as a missing current code, so it triggers neither
  the feature 012 recovery refresh nor the feature 014 by-identifier read.
- **FR-009**: When a watermark exists, the feature 014 by-identifier
  fallback MUST refuse a record whose check-out lower bound, as defined
  in FR-007 and computed from the record itself, is at or before the
  watermark, or that has no lower bound, as found but refused with a
  dedicated fixed-text category, and MUST send no write.
- **FR-010**: System MUST NOT restore or re-request evidence an earlier
  release retired, and MUST NOT add any API request.
- **FR-011**: When no watermark exists, system MUST NOT change any write
  outcome except through held bootstrap and conflict-only pairs (FR-001
  to FR-003).
- **FR-012**: Refusal messages and logs MUST contain only fixed text and
  the reservation identifier; no confirmation code, guest data or response
  content.
- **FR-013**: The feature MUST NOT change publication, entity availability
  or stale marking, and MUST NOT weaken any feature 008, 012, 013 or 014
  guard.

### Key Entities

- **Bootstrap evidence** (feature 008): Pairs from the one-time legacy
  sweep, compared on every refresh and discharged individually; no longer
  retired by age.
- **Upgrade watermark**: An optional UTC instant on the identity baseline,
  present only for an entry upgraded from an earlier release whose sweep
  recorded a bootstrap map: the first load plus two days. Every pair an
  earlier release retired checked out before it, as long as the stay's
  dates did not change after that release dated them.
- **Stay hint check-out bound** (feature 008 candidacy hint): The hint
  additionally keeps a date-only check-out lower bound when exact timing is
  unknown, so a current target's bound survives a restart. It holds dates
  only, never guest data.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In every automated `past_days` growth scenario without a
  watermark, a returning reservation whose bootstrap pair was recorded is
  compared against that pair: a match discharges it and a disagreement
  aborts the refresh, with zero write requests in the abort case.
- **SC-002**: With a watermark, in every growth scenario where the search
  returns the reservation with a code and its lower bound is at or before
  the watermark, the write is refused with zero write requests, zero
  recovery refreshes and zero by-identifier reads.
- **SC-002a**: With a watermark, in every scenario where such a
  reservation is absent from the search or returned without a code, is not
  served or looked up by the legacy fallback, and is otherwise eligible
  for the feature 014 by-identifier read, the write is refused as found
  but refused after the feature 012 recovery refresh and exactly one
  by-identifier read, with zero write requests.
- **SC-003**: In steady state with unchanged `past_days` on the v3 path,
  no reservation returned by the current window is refused by this
  feature, except, for at most `past_days` plus five days after an
  upgrade, reservations whose check-out lower bound is at or before the
  watermark (FR-006), and, only with a watermark, a target whose stay hint
  the existing hint bound dropped.
- **SC-004**: The watermark is identical before and after a restart, and a
  baseline from an earlier release that recorded a bootstrap map loads
  with a watermark in 100% of tests.
- **SC-005**: Every existing identity, continuity, routing, privacy and
  by-identifier test passes, except those asserting age-based retirement
  of bootstrap pairs or of conflict-only pairs the v3 search did not
  record, which are updated to assert retention.

## Assumptions

- `past_days` has a minimum of one day and no maximum, so no fixed horizon
  can prove a reservation will never re-enter the window.
- Confirmation codes identify one reservation within an account, so a
  held pair that disagrees with a later observation is a genuine conflict.
- Age retirement under earlier releases removed only reservations whose
  stored check-out was at least `past_days` (one day or more) before it
  ran, and that stored check-out was at most about 25 hours earlier than
  the stay's real check-out at the time it was stored.
- A stay an earlier release retired whose dates later changed so that it
  ends after the watermark is rare; the resulting residual is accepted
  (see Derived Decisions).
- Writes to reservations that checked out before the upgrade are rare;
  refusing them is an acceptable cost of failing closed.
- Listing time zones are within fourteen hours of UTC.
