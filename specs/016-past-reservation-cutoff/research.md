<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Past Reservation Cutoff for Upcoming and Selection

All findings were checked against the live code on `main` after spec
PR #342 merged (4caa4d9). Line numbers are approximate.

## Live-code findings

- `_publish_reservations` (`coordinator.py` ~2070) is the single pure
  publication path for an accepted refresh (~1160) and for the stale
  re-projection after a failed one (`_publish_stale_snapshot` ~1402,
  call ~1421). Both pass the current instant as `now`.
- `_within_window` (~2199) keeps a date-only segment without a verified
  zone when its checkout date is on or after
  `utc_today + 1 - past_days`. `past_days` is at least 1
  (`config_flow.py`, `vol.Range(min=1)`).
- `_verified_timezone` (~2319) returns a zone only for an explicit,
  loaded listing timezone (feature 013 R4 decision 1).
- `_checkout_expired` (~2341) decides expiry:
  - exact instant: `now >= check_out`;
  - date with a verified zone: `date < now.astimezone(zone).date()`;
  - date without one: `date < utc_today - 1 day`;
  - no date: never expired.
- `_project` (~2511) handles two shapes:
  - At most one segment: a temporal status whose checkout expired
    becomes `checked_out` with `reservation_status=None`. A V3 record
    with unknown timing that has not expired becomes `unknown` with its
    source status in `reservation_status`.
  - Several segments, or a partial record: `_select_segment` (~2610)
    picks the segment and `_segment_status` (~2689) derives the status
    with the same expiry test.
- `_select_segment` prefers a timed segment containing `now`, then the
  earliest future timed segment, then the earliest date-only segment
  that has not expired, then the latest segment of all.
- `_reservation_sort_key` (~2447) orders timed records by check-in, then
  date-only records by local check-in date and id (feature 011 FR-010).
- `sensor.py`:
  - `_select_reservation` (~306) ranks by `_STATUS_PRIORITY` applied to
    `reservation_status or status`. Unknown values rank last. The first
    record of the best rank wins.
  - `_build_upcoming` (~496) keeps records whose
    `reservation_status or status` is `confirmed` or `checked_in`, then
    stops at ten.
  - The reservation, financial (`_money` ~924) and stale (~854) paths
    all select through `_select_reservation`.
- `GuestyReservation` (`api/models.py` ~687) is a frozen dataclass. It
  already carries one projection-only field, `reservation_status`. It is
  never serialized with `asdict` or `fields`, and it is not persisted.
- `api/validation.py` rejects a V3 segment without a valid local date,
  so a temporal record with neither a checkout date nor an instant
  never reaches publication.
- Reproduction on `main` at a90ad07, at 2026-06-15 12:00 UTC with an
  absent listing timezone: stays checking out 06-14, 06-15 and 06-20
  publish as `unknown`/`confirmed`. All three are upcoming, and the
  06-14 stay is selected.

## R1 — Where the cutoff lives

**Decision**: Classify the checkout in the coordinator projection.
Carry the indeterminate outcome as an internal projection marker that
only the sensor's upcoming list and selection read.

**Rationale**: Expiry is already decided in the projection, which both
the accepted and stale paths share, and which knows the verified zone.
The sensor has no zone cache. A marker keeps the published status
`unknown` with its source lifecycle, as feature 011 FR-010 requires.

**Alternatives considered**:

- A cutoff in `sensor.py` alone: it would need the listing timezones and
  the zone cache, which would duplicate `_verified_timezone`.
- Clearing `reservation_status` for indeterminate stays: the sensor would
  then rank them as an unknown status, but the attribute would lose the
  source lifecycle that 011 FR-010 keeps visible, and FR-012 forbids
  changing attribute shapes.
- A new published status such as `indeterminate`: it would change the
  sensor state, translations and automations (FR-012).
- Dropping indeterminate stays from the coordinator data: this would
  change the history window and hide a stay that may still be occupied
  (FR-007, FR-011).

## R2 — Unverified-zone bounds

**Decision**: Without a verified zone, a date-only checkout is:

- **past** when `date < (now_utc - 12h).date()`;
- **pending** when `date >= (now_utc + 14h).date()`;
- **indeterminate** otherwise.

**Rationale**: Every current IANA zone offset lies between UTC−12 and
UTC+14, so the listing's local date is one of the dates from
`(now_utc - 12h).date()` to `(now_utc + 14h).date()`. The verified rule
(past once the local date is after the checkout date) then holds in
every possible zone exactly when the first bound is met, and in no zone
exactly when the second bound is met. The bounds give possible local
dates; they are never compared with a reservation instant (FR-010).

The 013 bound `date < utc_today - 1` is never later than the new past
bound, so nothing 013 kept as a candidate now becomes past early. Stays
013 already expired stay expired. Stays that have ended in every zone,
which 013 kept as candidates, become `checked_out`.

**Alternatives considered**:

- Keep 013's one-day margin: it leaves provably ended stays as
  candidates (the #297 symptom).
- Treat the UTC date as the local date: it fabricates a timezone
  (feature 013 FR-004b).
- Change the history window to the same bounds: out of scope (FR-011);
  R4 decision 8 is unchanged.

## R3 — Selection rank for indeterminate stays

**Decision**: In `_select_reservation`, rank by a tuple. An
indeterminate projection ranks `(_STATUS_PRIORITY["confirmed"], 1)`.
Every other record keeps `(priority, 0)`. The first record of the best
rank still wins.

**Rationale**: This places indeterminate stays after every eligible
`checked_in` and `confirmed` candidate and before `checked_out`,
`canceled` and unknown statuses (FR-007). The `_STATUS_PRIORITY` values
are unchanged; a test pins them. Ties among indeterminate stays keep the
published order (feature 011 FR-010).

**Alternatives considered**:

- Rank indeterminate stays with unknown statuses (`len(...)`): a
  `checked_out` record would then outrank a stay that may still be
  occupied, which hides useful data without proof.
- Exclude indeterminate stays from selection entirely: with no eligible
  candidate the sensor would show history or `no_reservation` instead of
  the honest `unknown`.

## R4 — Multi-segment selection

**Decision**: `_select_segment` keeps its order. Its date-only tier
prefers the earliest pending segment, then the earliest indeterminate
segment, then falls back to the latest segment of all.

**Rationale**: A pending segment can be justified as upcoming; an
indeterminate one cannot (FR-008). Keeping the earliest indeterminate
segment before history matches the sensor rank in R3.

## R5 — Marker representation

**Decision**: Add `checkout_indeterminate: bool = False` to
`GuestyReservation`, next to `reservation_status`. `_project` sets it
explicitly on every temporal projection it returns as `unknown`.

**Rationale**: Raw records never set it, so every existing constructor
and test record keeps `False`. Setting it explicitly in `_project`
(rather than relying on `replace` copying the input) keeps a stale
re-projection from inheriting an old value. `reservation_status` sets
the precedent for a projection field on the shared model. The API client
never reads or writes it, so the API boundary (constitution II) is
unaffected.

**Alternatives considered**: A wrapper type or a side map keyed by
reservation id. Both would change the coordinator data type that every
sensor and service reads.

## R6 — Classification helper

**Decision**: Replace `_checkout_expired` with
`_checkout_outcome(check_out, check_out_local, zone, now)`, which
returns `"past"`, `"pending"` or `"indeterminate"`. The three call sites
compare its result. The two offset bounds are module constants.

**Rationale**: One helper keeps expiry, pending and indeterminate from
drifting apart, and reuses the 011/013 parsing (`_parse_local_date`) and
zone verification (`_verified_timezone`) without a parallel helper.

## R7 — Publication lag

**Decision**: Out of scope. The cutoff is evaluated at each completed
publication, accepted or stale. It is normally one reservation scan
interval later, and later when refresh execution or API retry back-off
takes longer. Time-driven re-projection between refreshes is tracked
in #343.

## R8 — Documentation

**Decision**: Update the README's unverified-timezone and ended-stay
bullets, and the `listing_timezone_unverified` repair description in
`strings.json` and `translations/en.json` (FR-013). Add one reno
`fixes` note.
