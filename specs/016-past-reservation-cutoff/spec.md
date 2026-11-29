<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Feature Specification: Past Reservation Cutoff for Upcoming and Selection

**Feature Branch**: `016-past-reservation-cutoff`
**Created**: 2026-11-29
**Status**: Draft
**Tracking Issue**: [#297](https://github.com/tykeal/homeassistant-guesty/issues/297);
related #314 (feature 013), #282 (feature 011)
**Input**: Past reservations can appear as upcoming and crowd out future
bookings. Prevent a reservation whose checkout has passed from being
listed in `upcoming_reservations` or selected as the current or next
reservation, while keeping the configured history, identity and write
safety, status and cancellation policy, the ten-item limit and
multi-segment projections. Account for unknown exact V3 times, local
checkout dates, explicit versus absent listing timezones and DST safety
(feature 011 FR-009/FR-010), and document the cutoff and timezone policy.

Issue #297 was filed against v1.0.0. Since then feature 013 (#314) made
the per-listing projection publish a temporal (`confirmed` or
`checked_in`) record as `checked_out` once its checkout has conclusively
passed, before the sensor applies its ten-item limit. That closes the
issue for exact checkouts and for date-only checkouts in an explicitly
configured, loadable listing timezone. One gap remains, reproduced on
`main` at a90ad07: when the listing timezone is absent or unloadable,
feature 013 expires a date-only stay only when its checkout date is more
than one day before the UTC date. Every later stay is published as an
uncertain candidate with its source lifecycle, so a stay that has
already ended in every real timezone, or may have ended, is listed as
upcoming and, being earliest in the listing's order, is selected ahead of
a genuine future booking. Example at 2026-06-15 12:00 UTC: confirmed
stays checking out 2026-06-14 and 2026-06-15 plus a stay on 2026-06-18
to 2026-06-20 select the 2026-06-14 stay and list all three.

## Clarifications

### Settled Decisions

- Only data that can be reliably proven actionable and useful is
  surfaced. A reservation whose checkout is proven past is not upcoming
  and is never selected as the current or next reservation.
- Fail closed on presentation: nothing is presented as upcoming unless
  it can be justified, and no precision is fabricated from unknown times.
- The coordinator's configured history window, reservation identity,
  write routing and the feature 008, 012, 013, 014 and 015 guards are
  unchanged.
- Entities stay available and show last-verified data marked stale after
  a failed refresh (feature 013 owner decision); unchanged.
- No release or pre-release is part of this feature.
- Prefer the simplest design that reuses the existing feature 011 and
  feature 013 time handling instead of parallel helpers.

### Derived Decisions and Rationale

- **Three checkout outcomes**: At the instant reservations are published
  (every accepted refresh, and every stale re-projection after a failed
  one), a temporal projection's checkout is *past*, *pending* (proven not
  past) or *indeterminate* (neither can be proven). Past and pending
  already exist implicitly; naming indeterminate is what lets the
  presentation fail closed without claiming the stay is past.
- **Exact checkout instant**: past at or after the instant, pending
  before it. An instant exists only when feature 011 derived it uniquely
  from a local date, wall time and verified zone (DST gaps and folds stay
  unknown), or when a legacy record carried an explicit offset.
- **Date-only checkout, verified zone**: past once the listing-local
  date is after the checkout date; pending on and before it. The checkout
  day itself stays an uncertain candidate until the local day ends
  (feature 013 FR-004a), because the departure time is unknown and
  dropping it early would hide a stay that may still be occupied.
- **Date-only checkout, unverified zone**: real zone offsets lie between
  UTC−12 and UTC+14, so at any instant the possible local dates run from
  the date twelve hours earlier in UTC to the date fourteen hours later.
  Applying the same checkout-day rule in every possible zone, the
  checkout is past when its date is before the earliest possible local
  date (it has ended everywhere), pending when it is on or after the
  latest possible local date (it has not ended anywhere), and
  indeterminate otherwise. This is still a calendar-date comparison; no
  reservation instant is derived. It replaces feature 013's coarser
  one-day margin for expiry (R4 decision 5), which left stays that had
  provably ended everywhere as candidates; the margin for the history
  window (R4 decision 8) is unchanged. The indeterminate band is one
  local date for 22 hours of each UTC day and two for the other two.
  Feature 013 FR-004b forbids claiming such a stay is past, today or
  future, so it is neither marked `checked_out` nor presented as
  upcoming. The existing per-listing timezone repair notice tells the
  user how to make it decidable.
- **No date and no instant**: indeterminate. Feature 013 rejects such
  records at ingest, so none reaches publication today; the rule only
  keeps the outcome fail-closed if that ever changes.
- **Indeterminate is not suppressed history**: this feature never removes an
  indeterminate projection from the coordinator data. While the unchanged
  history window includes it, it stays published with its `unknown` status and
  source `reservation_status` (feature 011 FR-010), and its write eligibility is
  unchanged. It is only excluded from `upcoming_reservations` and from the
  eligible current/next candidates. In selection it ranks after every eligible
  `checked_in` or `confirmed` candidate, including an uncertain verified-zone
  checkout-day candidate, and before `checked_out` and `canceled` history, so a
  stay that may still be occupied is shown, as `unknown`, only when no justified
  candidate exists. This amends the priority notes of feature 011 FR-010,
  feature 013 FR-004c and feature 013 research R4 decision 9 (selection priority
  unchanged) only to the extent of FR-007: indeterminate stays leave the
  eligible candidate set, so, for example, one with a `checked_in` source status
  no longer outranks a future `confirmed` booking. Priority and ordering among
  eligible candidates are unchanged.
- **Evaluation instant**: the cutoff is evaluated when data is published,
  like every other status transition the integration polls. A checkout
  passing between two publications is reflected at the next completed
  publication, accepted or stale. That is normally one reservation scan
  interval later, but refresh execution and API retry back-off can delay
  it further, so the interval is not a maximum. Time-driven republication
  between refreshes is out of scope for this feature.
- **Hostaway #285** used date-only handling scoped to one attribute that
  retains malformed values. Guesty already rejects malformed records at
  ingest and already decides expiry in the projection that both
  selection and the upcoming list consume, so the policy here is derived
  from features 011 and 013, not copied.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Expired stays never look upcoming (Priority: P1)

A host's automations read the reservation sensor state and its
`upcoming_reservations` attribute. A stay that has ended must not appear
there, and must not be chosen over the next real booking, even when
Guesty still reports it as `confirmed` or `checked_in`.

**Why this priority**: This is the core of #297; wrong state drives
wrong automations (for example door codes or cleaning).

**Independent Test**: Publish expired `confirmed` and `checked_in` stays
of every shape next to one future booking and check the sensor state,
selected reservation and upcoming list.

**Acceptance Scenarios**:

1. **Given** a `confirmed` stay whose exact checkout passed and a future
   `confirmed` booking, **When** reservations are published, **Then** the
   future booking is selected and is the only upcoming item.
2. **Given** the same with a `checked_in` source status, **When**
   published, **Then** the expired stay is `checked_out` and is not
   upcoming or selected over the future booking.
3. **Given** eleven expired `confirmed` stays and one future booking,
   **When** published, **Then** the future booking is listed and
   selected (no starvation of the ten upcoming slots).
4. **Given** a date-only stay in a verified zone whose checkout date is
   before the listing-local date, **When** published, **Then** it is
   `checked_out` and not upcoming.

---

### User Story 2 - Unverified timezone fails closed (Priority: P1)

A host has not set a timezone on a listing. A stay whose checkout date
may already be over in the listing's unknown timezone, but has not ended
in every timezone, must not be presented as upcoming or chosen over a
booking that is provably still ahead. For a checkout date C that band
runs for 26 hours, from 10:00 UTC on C to 12:00 UTC on the next day.

**Why this priority**: This is the only path on which #297's symptom
still reproduces on `main`.

**Independent Test**: With a listing whose timezone is absent, publish
stays checking out around the UTC date at several UTC times of day, and
check the status, upcoming list and selection.

**Acceptance Scenarios**:

1. **Given** an absent listing timezone at 12:00 UTC and stays checking
   out on the UTC date minus one, the UTC date, and a later date,
   **When** published, **Then** the first is `checked_out`, the second
   is indeterminate, and only the later stay is upcoming and selected.
2. **Given** an absent listing timezone at 02:00 UTC and a stay checking
   out on the UTC date, **When** published, **Then** it is pending: it
   is upcoming and selectable as an uncertain `unknown` candidate.
3. **Given** the same listing with only an indeterminate stay inside
   the configured history window, **When** published, **Then** it is
   still in the coordinator data, it is the
   selected record with state `unknown` and its source
   `reservation_status`, and `upcoming_reservations` is empty.
4. **Given** an indeterminate stay and a `checked_out` or `canceled`
   record and no eligible candidate, **When** the sensor selects,
   **Then** the indeterminate stay is selected; **Given** an eligible
   `confirmed` candidate as well, **Then** the candidate is selected.
5. **Given** an unloadable (invalid) explicit timezone, **When**
   published, **Then** it behaves exactly like an absent one.
6. **Given** an indeterminate stay, **When** a write targets it, **Then**
   write eligibility is unchanged by this feature.

---

### User Story 3 - Today and ongoing stays stay visible (Priority: P2)

Stays that are provably in progress, or check out today in a verified
zone, must remain visible until they provably end.

**Why this priority**: Prevents the fix from hiding valid data.

**Independent Test**: With controlled time around a checkout, publish
exact and date-only stays and compare before, at and after the boundary.

**Acceptance Scenarios**:

1. **Given** an exact checkout one minute ahead, **When** published,
   **Then** the stay is current and upcoming; **Given** publication at
   the checkout instant, **Then** it is `checked_out`.
2. **Given** a date-only stay checking out on the listing-local date in
   a verified zone (including a zone whose local date is ahead of UTC),
   **When** published, **Then** it is an uncertain `unknown` candidate,
   upcoming and selectable; on the next local date it is `checked_out`.
3. **Given** a date-only stay in a verified zone with check-in before
   and checkout after the local date, **When** published, **Then** it is
   upcoming and selectable.

---

### User Story 4 - Multi-segment and multi-listing stays (Priority: P2)

A multi-unit or moving stay is projected per listing. Each listing's
projection must use the segment that can be justified.

**Why this priority**: The projection, not the reservation, is what each
listing's sensor presents.

**Independent Test**: Publish multi-segment reservations across listings
with verified and unverified zones and check each listing's projection.

**Acceptance Scenarios**:

1. **Given** a reservation returning to an unverified-zone listing with
   an indeterminate earlier segment and a pending later segment, **When**
   published, **Then** that listing's projection uses the pending
   segment and is upcoming.
2. **Given** a reservation whose segment on listing A has ended and
   whose segment on listing B is pending, **When** published, **Then**
   A's projection is `checked_out` and B's is upcoming.
3. **Given** different listings, one verified and one unverified, with
   the same checkout date, at a time when that date is the verified
   listing's local date but indeterminate without a zone, **When**
   published, **Then** the verified listing keeps the uncertain
   candidate and the unverified listing does not list it as upcoming.

### Edge Cases

- A checkout exactly at the publication instant is past.
- A verified zone ahead of or behind UTC uses its own local date, never
  the UTC date.
- DST transition days use only local dates for date-only decisions; no
  local midnight or wall time is resolved to an instant by this feature.
- A partial V3 record is judged only by its verified segments.
- A canceled stay keeps its status on every listing and is never
  upcoming (unchanged).
- A failed refresh re-projects the last verified data at the current
  instant with the same rules, marked stale.
- More than ten pending stays: the earliest ten, in the unchanged
  feature 011 order, are listed.
- With `past_days` set to 1, the unchanged history window may already
  leave out an indeterminate stay that checked out the previous UTC
  date; this feature does not widen the window to keep it.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: At each publication instant the system MUST classify the
  checkout of every `confirmed` or `checked_in` projection as past,
  pending or indeterminate using only the rules in FR-002–FR-005.
- **FR-002**: With a verified exact checkout instant, the checkout MUST
  be past at or after that instant and pending before it.
- **FR-003**: Without an exact instant but with a valid local checkout
  date and a verified listing timezone, the checkout MUST be past when
  the date is before the listing-local current date and pending
  otherwise.
- **FR-004**: Without an exact instant and without a verified listing
  timezone, the checkout MUST be past when its date is before the UTC
  date twelve hours before the publication instant, pending when its
  date is on or after the UTC date fourteen hours after it, and
  indeterminate otherwise.
- **FR-005**: Without an exact instant and without a valid checkout
  date, the checkout MUST be indeterminate.
- **FR-006**: A past checkout MUST be published as `checked_out` without
  a source lifecycle (feature 013 behavior, with FR-004's bound).
- **FR-007**: An indeterminate checkout MUST NOT be removed from the
  coordinator data by this feature; while the history window includes
  it, it MUST be published with status `unknown` and its source
  `reservation_status`. It MUST NOT be listed in `upcoming_reservations`,
  and in current/next selection MUST rank after every eligible
  `checked_in` or `confirmed` candidate and before `checked_out` and
  `canceled` records.
- **FR-008**: For a listing with several segments of one reservation,
  segment selection MUST prefer a pending date-only segment over an
  indeterminate one; the existing preference for timed current and
  future segments and the fallback to the latest past segment remain.
- **FR-009**: The upcoming list MUST keep its ten-item limit, applied
  after exclusions, and its existing feature 011 FR-010 order.
- **FR-010**: The system MUST NOT derive, display or compare any new
  exact instant; date-only decisions MUST use calendar dates only, so
  DST gaps and folds cannot change them.
- **FR-011**: The configured history window, reservation identity,
  write eligibility and routing, status and cancellation mapping, stale
  display and entity availability rules MUST be unchanged. Every sensor
  that uses the shared selection, including the financial sensors, MUST
  follow FR-007; a financial sensor whose newly selected reservation has
  no money data becomes unavailable under its existing rule, rather than
  keeping the previous selection.
- **FR-012**: Reservation sensor attributes MUST keep their names and
  shapes; no attribute is added or removed.
- **FR-013**: The README and the unverified-timezone repair notice MUST
  describe the cutoff and timezone policy: when a stay stops being
  upcoming, that a stay of a listing without a verified timezone is
  left out of `upcoming_reservations` while it may already have ended,
  and that setting the timezone makes the checkout day decidable.

### Key Entities

- **Per-listing projection**: the reservation as published for one
  listing; gains an internal indeterminate-checkout marker that only the
  sensor's upcoming list and selection read.
- **Verified listing timezone**: an explicit, loadable listing timezone
  (feature 013 R4 decision 1); the model's UTC default is not verified.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: In 100% of synthetic scenarios from #297 (expired
  `confirmed`, expired `checked_in`, eleven expired plus one future,
  date-only older checkout) the future booking is selected and listed,
  and no expired stay is listed.
- **SC-002**: With an unverified timezone, 0 indeterminate stays are
  listed as upcoming or selected while an eligible candidate exists.
- **SC-003**: 100% of provably ongoing stays and verified-zone
  checkout-day stays remain listed and selectable.
- **SC-004**: All existing tests pass; any existing assertion that
  depended on an indeterminate stay being upcoming or preferred is
  identified and updated, and the reservation write and identity suites
  pass unmodified.

## Assumptions

- Real timezone offsets lie between UTC−12 and UTC+14 in the IANA
  timezone database, so a local date is never more than one day from
  the UTC date.
- Guesty's lifecycle status may lag reality; the live occurrence of
  stale `confirmed` or `checked_in` statuses is unconfirmed (#297).
- A transition appears at the next completed publication, normally one
  reservation scan interval later but possibly later when refresh
  execution or API retries take longer; time-driven republication is out
  of scope.
