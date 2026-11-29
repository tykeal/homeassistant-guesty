<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Identity Retention and Upgrade Guard

**Consumers**: The existing Home Assistant actions
`guesty.add_reservation_note`, `guesty.set_reservation_status`, and
`guesty.set_custom_field` with `target_type: reservation`. The feature
014 by-ID write fallback is also a consumer.

**Scope**: No service, field, response shape, API request, option,
entity or diagnostics key changes. One identity refusal and one by-ID
refusal category are added. Evidence retention rules change.

## Retention (no user-visible output)

1. A bootstrap pair is removed only when a v3-path refresh's own search
   maps its code to the same reservation identifier.
2. A legacy-path refresh leaves the bootstrap map unchanged.
3. A conflict-only pair ages out only if the v3 search recorded it and
   it was never seen through the legacy fallback. A legacy-path refresh
   supersedes no pair. Confirmed absence removes a pair on any path.
4. While conflict-only evidence is frozen, the bootstrap map and the
   watermark are held.

## Upgrade watermark

- It exists only for a baseline migrated from identity store minor 1 or
  2 whose `bootstrap_codes` was not `null`.
- Its value is the first-load time plus two days, unchanged afterwards.
- The load confirms it with a checked save. Until it is confirmed
  persisted, every write is refused with the existing unstored-baseline
  message.

## Write refusal (current targets)

Evaluated by `ReservationIdentityGuard.classify_write_refusal`, after all
existing refusals and the membership test:

| Condition | Result |
| --------- | ------ |
| No watermark | No change |
| Watermark, configured path and baseline path both legacy | No change |
| Watermark, v3 involved, bound after watermark | No change |
| Watermark, v3 involved, bound at/before or no bound | Refused |

The refusal is raised as `GuestyActionError`, not as a missing-code
error, with this exact message:

```text
Reservation '{reservation_id}' may predate identity evidence that an
earlier Guesty integration release discarded, so its identity cannot be
cross-checked and the write is refused.
```

It is one line in code; the wrap above is for readability. The only
interpolated value is the reservation identifier. No request is sent,
no feature 012 recovery refresh runs and no feature 014 read occurs.

## By-ID fallback category

Inside `_authorize_by_id_record`, after every existing check:

| Condition | Outcome |
| --------- | ------- |
| No watermark | Unchanged |
| Record bound after watermark | Unchanged |
| Bound at/before watermark, none, or error | `found_refused` |

The refused outcome uses the category `upgrade_watermark`, and
`_BY_ID_HINTS["upgrade_watermark"]` holds:

```text
the reservation may predate identity evidence from an earlier release;
review it in Guesty
```

As with the existing hints, it is one line in code. The outcome sends no
write and uses the existing 014 message format, stem and qualifier.

## Logging and privacy

- No new log line carries a confirmation code, guest data, a raw
  response or a date. The existing 014 outcome log records the category
  only.
- The watermark and hint floor never appear in entity attributes,
  events or diagnostics.
