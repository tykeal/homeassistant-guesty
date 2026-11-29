<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Past Reservation Cutoff for Upcoming and Selection

No storage, option, entity, attribute or diagnostics key changes. One
in-memory projection field is added.

## `GuestyReservation` (changed)

| Field | Type | Change |
| ----- | ---- | ------ |
| `checkout_indeterminate` | `bool` | **New**; default `False` |

Every other field is unchanged.

Rules:

- Only `_project` sets it. It is `True` only on a temporal projection
  (`confirmed` or `checked_in` source) that `_project` returns as
  `unknown` and whose checkout outcome is indeterminate.
- `_project` writes it explicitly on every projection it returns, so a
  stale re-projection never inherits an earlier value.
- Raw records from the API client never set it.
- When it is `True`, `status` is `unknown`, `reservation_status` is the
  source lifecycle, and `timing_status` is `unknown`.
- It is not a sensor attribute (FR-012). Only `_select_reservation` and
  `_build_upcoming` read it. Identity, write routing and diagnostics do
  not.

## Checkout outcome (new, internal)

`_checkout_outcome(check_out, check_out_local, zone, now)` returns one
of `past`, `pending` or `indeterminate`.

- **Exact instant**: past when `now >= check_out`, else pending;
  never indeterminate.
- **Date, verified zone**: past when the date is before the local today,
  else pending; never indeterminate.
- **Date, no verified zone**: past when the date is before
  `(now_utc - 12h).date()`, pending when it is on or after
  `(now_utc + 14h).date()`, else indeterminate.
- **Neither**: always indeterminate.

`now_utc` is the publication instant in UTC. The verified-zone local
today is `now.astimezone(zone).date()` (unchanged). Only calendar dates
are compared for a date-only checkout (FR-010).

For a checkout date C without a verified zone, the indeterminate band
runs from 10:00 UTC on C to 12:00 UTC on C+1 (26 hours).

## Projection status mapping (temporal source only)

| Outcome | Exact timing | `status` | `reservation_status` | Marker |
| ------- | ------------ | -------- | -------------------- | ------ |
| past | either | `checked_out` | `None` | `False` |
| pending | known | segment-aware (unchanged) | `None` | `False` |
| pending | unknown | `unknown` | source | `False` |
| indeterminate | unknown | `unknown` | source | `True` |

Non-temporal statuses (`canceled`, other lifecycles) pass through
unchanged with the marker `False`.

## Segment selection (`_select_segment`)

1. A timed segment containing `now` (unchanged).
2. The earliest future timed segment (unchanged).
3. The earliest pending date-only segment, by local check-in date then
   raw position (unchanged, but pending now excludes indeterminate).
4. **New**: the earliest indeterminate date-only segment, same key.
5. The latest segment of all (unchanged).

## Sensor selection rank (`_select_reservation`)

| Record | Rank |
| ------ | ---- |
| `checked_in` (source or status) | `(0, 0)` |
| `confirmed` (source or status) | `(1, 0)` |
| Indeterminate marker | `(1, 1)` |
| `checked_out` | `(2, 0)` |
| `canceled` | `(3, 0)` |
| Any other status | `(4, 0)` |

The lowest rank wins; ties keep the published order. `_STATUS_PRIORITY`
values are unchanged.

## Upcoming list (`_build_upcoming`)

A record is listed when its `reservation_status or status` is
`confirmed` or `checked_in` and its marker is `False`. The ten-item
limit applies after this filter, in the published order (FR-009).
