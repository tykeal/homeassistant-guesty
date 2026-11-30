<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Bootstrap Evidence Cap

## Identity Baseline

The existing per-config-entry identity baseline remains the durable home
for bootstrap outcome state. Add two persisted boolean fields:

- `bootstrap_pending`: The preflight marker was stored, but a completed
  sweep outcome and all associated evidence have not been durably
  committed.
- `bootstrap_incomplete`: The one-time sweep completed with more than
  5,000 distinct verified identity pairs; its evidence was discarded as
  a whole.

`bootstrap_attempted` remains the existing completion/decision marker.
The allowed state combinations are:

| State | `bootstrap_attempted` | `bootstrap_pending` | `bootstrap_incomplete` |
| --- | ---: | ---: | ---: |
| Not yet decided | false | false | false |
| Request/outcome unresolved | false | true | false |
| Completed within cap, failed, or ambiguous | true | false | false |
| Completed over cap | true | false | true |

Any other combination or unreadable marker value is invalid evidence and
must fail closed rather than silently defaulting to a writable state.

### State transitions

1. A v3 upgrade requiring the legacy sweep checked-saves
   `bootstrap_pending=true` before making the request. If that save fails,
   including because shutdown would defer the write, no request is made
   and no pending payload is queued or adopted. The configured v3 path
   remains write-blocked while `bootstrap_attempted=false`, including
   after an ordinary refresh stores the baseline and clears the unstored
   refusal. A later setup may safely retry preflight.
2. A completed sweep with at most 5,000 verified pairs persists its
   associated evidence and then checked-saves the completed baseline with
   `bootstrap_attempted=true`, `bootstrap_pending=false`, and
   `bootstrap_incomplete=false`.
3. A completed sweep above 5,000 persists none of its bootstrap pairs,
   rejected pairs, or candidate hints. Its final checked baseline has
   `bootstrap_attempted=true`, `bootstrap_pending=false`, and
   `bootstrap_incomplete=true`.
4. A completed failed or ambiguous sweep records the existing attempted
   outcome and clears pending only after the final baseline is stored.
5. If interrupted before the final baseline is stored, the persisted
   pending marker remains. Reload does not retry and refuses writes. If a
   result save fails while the running process retains the completed
   outcome, the existing unstored refusal remains until a later checked
   baseline save stores that outcome. A restart before then loads the
   pending marker and requires entry-reset repair.
6. Ordinary accepted refreshes preserve both flags; they cannot clear an
   incomplete or pending state. Entry removal deletes the old identity
   store. The re-added entry follows the existing fresh-install path.

The baseline's existing `upgrade_watermark`, continuity, identity maps,
candidate hints, and conflict-evidence generation retain their existing
semantics. The new overflow fields do not alter the feature 015 watermark.

## Persistence and Migration

- Increment `IDENTITY_STORAGE_MINOR_VERSION` from 3 to 4.
- Accept prior minor versions 1, 2, and 3 in the migration function.
- Keep the feature 015 two-day upgrade-watermark migration for versions
  1 and 2. A version 3 payload already has its watermark and must retain
  it unchanged.
- For prior payloads missing `bootstrap_pending` and
  `bootstrap_incomplete`, deserialize them as false.
- Validate the new fields strictly as booleans and enforce the allowed
  state combinations. Invalid state must make the baseline unusable and
  keep writes closed; it must not be repaired by dropping fields.
- The checked preflight baseline save is the durable write-ahead record.
  Final outcome storage follows conflict-only evidence persistence, then
  a checked identity baseline save. Pending is cleared only in that final
  save. A failed result save leaves the preflight baseline authoritative
  after restart; the running process may persist its known completed
  outcome later under the existing unstored refusal. The distinct
  `bootstrap_attempted=false` refusal also ensures an ordinary refresh
  cannot open writes after a failed preflight.

## Write Authorization

`bootstrap_pending` and `bootstrap_incomplete` are durable write
refusals on every route. They are checked after the existing
baseline/evidence checks and before current-code membership, so neither
012 recovery nor 014 by-ID reads can bypass them. Separately, a
configured v3 route with `bootstrap_attempted=false` is write-blocked
before membership; this undecided-state refusal does not apply on the
legacy route. Changing routes cannot bypass a stored pending or
incomplete verdict. These states do not change read-only refresh or
entity data publication.
