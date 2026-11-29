<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Reservation Upcoming List and Selection

**Consumers**: The per-listing reservation sensor (state and
`upcoming_reservations` attribute), the financial sensors that read the
selected reservation's money data, and automations built on them.

**Scope**: No entity, state value, attribute name or shape, service,
option, API request or diagnostics key changes. Which records are listed
and selected changes as below.

## Published projection

1. A `confirmed` or `checked_in` stay whose checkout is past is published
   as `checked_out` with `reservation_status: null` (feature 013, with the
   new bound below).
2. A stay whose checkout is pending keeps its feature 011/013 status:
   the existing segment-aware status with known timing (for example
   `confirmed` for a future destination segment of a `checked_in`
   stay), or `unknown` with the source `reservation_status` when exact
   timing is unknown.
3. A stay whose checkout is indeterminate is published as `unknown`
   with the source `reservation_status`. It stays in the coordinator
   data for as long as the unchanged history window includes it.

## Checkout outcome

- Exact checkout instant: past at or after it.
- Date only, verified listing timezone: past once the listing-local
  date is after the checkout date. The checkout day itself is pending.
- Date only, absent or unloadable timezone, at UTC instant `now`:
  - past when the checkout date is before the UTC date of `now − 12h`;
  - pending when it is on or after the UTC date of `now + 14h`;
  - indeterminate otherwise.
- No date and no instant: indeterminate (not reachable after feature
  013 validation).

## `upcoming_reservations`

- Lists `confirmed` and `checked_in` records, by status or source
  `reservation_status`, that are not indeterminate.
- Keeps the feature 011 FR-010 order and the ten-item limit, applied
  after the filter. Item shape is unchanged.

## Selected reservation (state, attributes, money)

A record ranks by its source `reservation_status` when present, else by
its status, unless it is indeterminate. Lowest rank wins; ties keep the
published order.

1. `checked_in`
2. `confirmed`
3. indeterminate stays
4. `checked_out`
5. `canceled`
6. any other status

State mapping is unchanged: a selected indeterminate stay shows state
`unknown`. A financial sensor follows the same selection. When the
selected record has no money data, the sensor is unavailable under its
existing rule.

## Examples (listing timezone absent)

At 2026-06-15 12:00 UTC, with confirmed stays checking out 06-14, 06-15
and 06-20 (check-in 06-18):

| Stay | Published | Upcoming | Selected |
| ---- | --------- | -------- | -------- |
| out 06-14 | `checked_out` | no | no |
| out 06-15 | `unknown`, source `confirmed`, indeterminate | no | no |
| 06-18 → 06-20 | `unknown`, source `confirmed` | yes | yes |

At 2026-06-15 02:00 UTC, a stay checking out 06-15 is pending: it is
upcoming and selectable as `unknown`.
