<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Retired Bootstrap Evidence Write Guard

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
  Retired bootstrap pairs are not retained "just in case" and are not
  reconstructed; the one-time sweep stays one-time.
- Fail closed: a write whose identity cross-check may have depended on
  retired bootstrap evidence is refused with an explanatory error.
- Feature 008, 012, 013 and 014 guards keep their meaning and order; this
  feature only adds a refusal.
- Entities stay available and keep showing the last verified data, marked
  stale when a refresh fails (feature 013 owner decision). Publication of
  reservation data is not changed by this feature.
- No release or pre-release is part of this feature.

### Derived Decisions and Rationale

- **Refuse rather than retain**: Two treatments were offered: keep the
  aged-out pairs (bounded) for conflict detection, or refuse writes whose
  cross-check evidence was retired. Refusal is chosen. Retention cannot
  help entries that already retired pairs under earlier releases, so a
  refusal rule is needed regardless; once that rule exists, retention adds
  a second mechanism and keeps data the owner's rule says to drop. The
  research for the plan records the full comparison.
- **One retirement watermark**: The system remembers one instant: the
  latest check-out of any bootstrap pair it ever retired by age, plus one
  day. The retired pair's check-out was dated by the legacy sweep, while a
  re-entering stay is dated from v3 dates and the listing's current
  default times; the two can differ by hours, but never by a full day for
  the same stay. The added day keeps every retired stay at or before the
  watermark whichever source dated it. A write to a reservation that cannot
  be proven to check out after the watermark is refused. The watermark
  never moves earlier, so shrinking and then growing `past_days` cannot
  reopen the gap.
- **Unknown history fails closed**: A baseline stored by an earlier
  release may already have retired pairs without recording a watermark.
  Every such retirement removed a pair that had checked out at least
  `past_days` (one day or more) before it ran, so the moment the baseline
  is first loaded by this feature is a safe watermark under either
  source's dating. Over-refusal is limited to reservations whose check-out
  lower bound is at or before that moment: those that had checked out
  before it, and stays with unknown exact timing whose latest local
  check-out date is no later than the day after that moment's UTC date,
  which can include a guest still in residence for up to about two and a
  half days. Because the window's first date is the feature 013 horizon
  (the search adds a one-day pad), all of them leave the window within
  `past_days` plus three days. An
  earlier-release baseline is recognized by its stored schema version, not
  by a missing field, and "recorded bootstrap evidence" means the sweep
  stored a bootstrap map at all, even one that has since emptied. The
  migrated watermark is written back to storage as part of loading, so a
  restart does not move it.
- **Retirement horizon one day past feature 013's**: A bootstrap pair is
  retired unchecked only when its check-out's UTC date plus two days is
  before the feature 013 conflict-only horizon, which is one day before
  the UTC date `past_days` ago; that is one day later than feature 013's
  own test. Feature 013's day absorbs listing time zones: the search
  returns stays whose local check-out date is on or after the window's
  first date, and such a stay can end up to fourteen hours earlier in UTC.
  The second day pays for the watermark's one-day margin. A retired
  pair's check-out is then before the start of the UTC day two days
  before the horizon, so the watermark is before the start of the UTC day
  before the horizon, which is the earliest check-out lower bound any
  stay the current window returns can have. The watermark therefore never
  covers a reservation the current window returns in steady state.
- **No watermark without bootstrap evidence**: Fresh installs, legacy-path
  entries and entries whose sweep failed or was ambiguous recorded no
  bootstrap pairs, so nothing can have been retired and nothing changes
  for them.
- **Per-reservation refusal, not an entry-wide abort**: Had a retired pair
  been kept, a re-entering reservation whose v3 identifier disagreed with
  it would have aborted the refresh and refused every write (feature 008
  FR-032). The watermark refuses only the reservations it covers. This is
  accepted, and is not a weakening of feature 008: every pair the current
  window can still return keeps feeding the entry-wide abort unchanged, and
  a retired pair could only ever speak for its own long-finished stay,
  whose writes are exactly what is refused. Refusing every write whenever
  the window reaches back past the watermark would instead disable the
  integration for a configuration change, with no stay better protected.
- **Reservations the sweep never covered are out of scope**: The sweep
  selected reservations by check-in date, plus every reservation then
  checked in. A stay that began before the sweep window and was not
  checked in at sweep time was never swept, and feature 008 accepts writes
  to it under entry-level continuity. Extending this refusal to it would
  refuse current long stays, which carry door codes; that change belongs
  to feature 008's design, not to this issue.
- **Sweep size eviction is out of scope**: A sweep larger than the
  baseline's per-map bound keeps only the latest check-outs. That loss
  happens once, at sweep time, does not depend on `past_days` growing, and
  for earlier releases cannot be detected after the fact. It is tracked
  as a separate follow-up issue rather than folded into this one.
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
  feature 014 fallback it comes from the by-identifier record itself.
  Only a target with no check-out date at all has no bound.
- **Same refusal family**: The refusal is a new explanatory message in the
  existing identity write-refusal family, evaluated after every existing
  conjunct and the current-identity membership test. It is not a
  missing-code refusal, so it never triggers the feature 012 recovery
  refresh or the feature 014 by-identifier read. The feature 014 fallback
  reuses its existing found-but-refused outcome with a new fixed-text
  category.
- **v3 path only**: The refusal applies while the identity baseline was
  produced by the v3 path, which includes writes the legacy fallback serves
  on that path. On the legacy path no cross-path question arises:
  identifiers come from the legacy resource, writes go back to it, the
  bootstrap evidence is same-path and continuity is not applicable. The
  legacy fetch also returns every checked-in reservation with no date
  bound, so a stale checked-in stay long past its check-out is a current
  legacy target; refusing it would be steady-state over-refusal that
  protects nothing. The watermark is still kept on the legacy path, so a
  later switch back to v3 is guarded.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Refuse writes after `past_days` grows (Priority: P1)

As a property manager, when I increase the past-day window and older
reservations reappear, I want writes to any reservation whose bootstrap
identity evidence was already retired to be refused, so a write never
relies on a cross-check that no longer exists.

**Why this priority**: This is the defect in #327. A wrong-identity write
can attach notes, statuses or custom fields to the wrong stay.

**Independent Test**: With a swept entry whose bootstrap pair for an old
reservation was retired, increase `past_days` so the reservation is
returned again, then attempt each write type and verify an explanatory
refusal with no request sent.

**Acceptance Scenarios**:

1. **Given** a bootstrap pair retired by age and a later refresh with a
   larger `past_days` that returns its reservation with a code, **When** a
   note, status or custom-field write targets that reservation, **Then**
   the write is refused with the retired-evidence message, no write request
   is sent, no recovery refresh runs and no by-identifier read occurs.
2. **Given** the same entry, **When** a write targets a current reservation
   whose verified check-out is after the watermark, **Then** this feature
   does not refuse it.
3. **Given** a current target with no check-out lower bound, or whose
   date-level bound is at or before the watermark, while a watermark
   exists, **When** a write targets it, **Then** it is refused.
4. **Given** a current target whose exact timing is unknown but whose
   date-level check-out bound is after the watermark, **When** a write
   targets it, **Then** this feature does not refuse it.
5. **Given** a target absent from the search, **When** the feature 014
   by-identifier record has a check-out at or before the watermark, or no
   verifiable check-out, **Then** the fallback refuses it as found but
   refused and sends no write.
6. **Given** a target the legacy fallback is serving on the v3 path,
   **When** its stay hint's check-out is at or before the watermark,
   **Then** the write is refused before any routing decision.
7. **Given** an entry on the legacy path with a watermark, **When** a write
   targets a current checked-in reservation whose check-out is long past,
   **Then** this feature does not refuse it.

---

### User Story 2 - Keep the guard across restarts and upgrades (Priority: P1)

As a property manager, I want the retirement watermark to survive restarts
and to be derived conservatively after upgrading, so the protection is
never silently lost.

**Why this priority**: A guard that a restart or an upgrade clears does not
fail closed.

**Independent Test**: Retire a pair, restart, and verify the refusal
persists. Load a baseline stored by an earlier release that holds bootstrap
evidence and verify the watermark is the load time; load one without
bootstrap evidence and verify there is no watermark.

**Acceptance Scenarios**:

1. **Given** a recorded watermark, **When** Home Assistant restarts,
   **Then** the same watermark is loaded and the same writes are refused.
2. **Given** a baseline from an earlier release with bootstrap evidence,
   **When** it is first loaded, **Then** the watermark equals the load time
   and reservations whose check-out lower bound is at or before it are
   refused.
3. **Given** a baseline from an earlier release with no bootstrap evidence,
   **When** it is loaded, **Then** no watermark exists and no write changes.
4. **Given** a watermark, **When** `past_days` shrinks and later grows, or
   when conflict-only evidence is frozen, **Then** the watermark never
   moves earlier.

---

### User Story 3 - Retire only what can never return (Priority: P2)

As a property manager, I want bootstrap evidence near the window's edge
kept until no refresh could still return it, so normal operation never
refuses a reservation the current window returns.

**Why this priority**: Over-refusal in steady state would break legitimate
post-checkout writes without improving safety.

**Independent Test**: Place a bootstrap pair's check-out between the old
retirement instant and this feature's horizon; verify it is retained and
no watermark is recorded.

**Acceptance Scenarios**:

1. **Given** an uncovered pair whose check-out's UTC date plus two days
   is on or after the feature 013 horizon, **When** a refresh succeeds,
   **Then** the pair is retained and no watermark is recorded for it.
2. **Given** an uncovered pair whose check-out's UTC date plus two days
   is before that horizon, **When** a refresh succeeds, **Then** the pair
   is retired and the watermark becomes the later of its current value and
   that check-out plus one day.
3. **Given** a pair the refresh covered without conflict, **When** it is
   discharged, **Then** the watermark is unchanged, because the pair was
   checked rather than retired unchecked.

### Edge Cases

- A conflicting bootstrap pair is never retired (feature 008 behavior); it
  never moves the watermark.
- A pair without a known check-out is never retired by age (feature 008
  behavior); it never moves the watermark.
- While conflict-only evidence is compromised or saturated the refresh
  concludes nothing new: the bootstrap map and watermark are both held.
- Removing and re-adding the integration entry starts a new baseline with
  no watermark; that is the existing repair path for identity evidence.
- A watermark refusal is not a missing-code refusal, so the feature 012
  recovery and feature 014 by-identifier paths are not entered for a
  current target.
- A refused write sends no request and changes no published data; entities
  remain available.
- A re-entering reservation absent from the search or returned without a
  code, not served or looked up by the legacy fallback, and otherwise
  eligible for the feature 014 by-identifier read still takes the feature
  012 recovery refresh and that read, because its check-out is only
  verified by the read; the fallback then refuses it and sends no write.
  A re-entering reservation the legacy fallback serves with a code is
  refused by FR-007 directly; any other one is refused by the existing
  feature 012 or 014 not-eligible outcome. Every case sends zero write
  requests.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST retire a bootstrap pair the refresh did not
  cover only when its known check-out's UTC date plus two days is before
  the feature 013 conflict-only retirement horizon (one day before the UTC
  date `past_days` before the refresh), compared as dates.
- **FR-002**: When a refresh retires one or more bootstrap pairs by age,
  system MUST set the retirement watermark to the later of its current
  value and the latest check-out among the pairs it retired plus one
  day.
- **FR-003**: The watermark MUST be stored with the identity baseline,
  survive restarts and reloads, and never move earlier.
- **FR-004**: A bootstrap pair discharged by a matching observation, a
  conflicting pair, and a pair without a known check-out MUST NOT move the
  watermark.
- **FR-005**: While feature 013 conflict-only evidence is frozen, system
  MUST hold the watermark unchanged along with the bootstrap map.
- **FR-006**: When a baseline stored by an earlier release (an earlier
  stored schema version) that recorded a bootstrap map, empty or not, is
  first loaded, system MUST set the watermark to the load time and write
  it back to storage. A baseline that never recorded a bootstrap map MUST
  have no watermark. A baseline stored by this feature without a watermark
  MUST load without one.
- **FR-007**: When a watermark exists and the identity baseline was
  produced by the v3 path, system MUST refuse a reservation
  write to a current target whose check-out lower bound is at or before
  the watermark, or that has no lower bound, with an explanatory message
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
- **FR-010**: System MUST NOT retain, restore or re-request retired
  bootstrap pairs, and MUST NOT add any API request.
- **FR-011**: When no bootstrap evidence was ever recorded, system MUST NOT
  set a watermark and MUST NOT change any write outcome.
- **FR-012**: Refusal messages and logs MUST contain only fixed text and
  the reservation identifier; no confirmation code, guest data or response
  content.
- **FR-013**: The feature MUST NOT change publication, entity availability
  or stale marking, and MUST NOT weaken any feature 008, 012, 013 or 014
  guard.

### Key Entities

- **Bootstrap retirement watermark**: An optional UTC instant on the
  identity baseline. Absent when no bootstrap pair has been, or could have
  been, retired by age. Otherwise every bootstrap pair ever retired by age
  checked out at least one day before it. Pairs dropped by the sweep's
  size bound are out of scope (see Derived Decisions).
- **Stay hint check-out bound** (feature 008 candidacy hint): The hint
  additionally keeps a date-only check-out lower bound when exact timing is
  unknown, so a current target's bound survives a restart. It holds dates
  only, never guest data.
- **Bootstrap evidence** (feature 008): Pairs from the one-time legacy
  sweep, compared on every refresh and discharged or retired individually.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In every automated `past_days` growth scenario where the
  search returns the re-entering reservation with a confirmation code, a
  write to it is refused with zero write requests, zero recovery refreshes
  and zero by-identifier reads.
- **SC-001a**: In every automated scenario where such a reservation is
  absent from the search or returned without a code, is not served or
  looked up by the legacy fallback, and is otherwise eligible for the
  feature 014 by-identifier read, the write is refused
  as found but refused after the feature 012 recovery refresh and exactly
  one by-identifier read, with zero write requests.
- **SC-002**: In steady state with unchanged `past_days` on the v3 path,
  no reservation returned by the current window is refused by this
  feature, except, for at most `past_days` plus three days after an
  upgrade, reservations whose check-out lower bound is at or before the
  first load (FR-006).
- **SC-003**: The watermark is identical before and after a restart, and a
  baseline from an earlier release that recorded a bootstrap map loads
  with a watermark in 100% of tests.
- **SC-004**: Every existing identity, continuity, routing, privacy and
  by-identifier test passes unchanged.

## Assumptions

- `past_days` has a minimum of one day and no maximum, so no fixed horizon
  can prove a reservation will never re-enter the window.
- Retirement under earlier releases removed only reservations that had
  checked out at least `past_days` (one day or more) before it ran, so the
  first-load time is a safe watermark despite the less-than-one-day
  difference between legacy and v3 dating.
- Writes to reservations that checked out long ago are rare; refusing
  them is an acceptable cost of failing closed.
- Feature 013's horizon is the established safe retirement bound for
  evidence the window may still return; this feature retires one day
  later than it.
- For the same stay, the legacy check-out instant and the v3 check-out
  instant derived from the local date and listing default time differ by
  less than one day.
- Listing time zones are within fourteen hours of UTC.
