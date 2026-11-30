<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Checkout-Boundary Publication

**Consumers**: Reservation and financial sensors, stale-data presentation,
and automations reading `upcoming_reservations`.

**Scope**: No entity, state value, attribute name or shape, API request,
identity evidence, write route, option, storage or diagnostics key changes.
The existing reservation polling interval and feature 016 projection rules
remain authoritative.

## Publications

1. An accepted refresh publishes verified records using
   `_publish_reservations` at the current instant after awaited guest and
   identity work, then schedules the earliest relevant future checkout
   boundary from its new accepted snapshot. This final synchronous projection
   prevents a delayed refresh from returning a pre-boundary state.
2. A failed refresh may re-project only the last verified snapshot using that
   same function. The displayed data stays stale and unavailable for
   write-safety purposes; a completed failure replaces/recomputes the timer.
3. A timer event re-projects the current accepted snapshot at the boundary
   using that same function. It never calls Guesty and never changes the
   freshness or identity/write-guard state.
4. A timer callback may publish only when its schedule generation and captured
   snapshot object are still current and the coordinator is active.

## Checkout boundaries

- **Exact instant**: at `check_out`, using the offset-aware timestamp already
  accepted by feature 011/016. Equality is past.
- **Verified local date C**: checkout remains pending throughout C and becomes
  past at the first instant the listing's verified local date advances beyond
  C. The local calendar transition is converted to UTC; no fixed 24-hour
  duration or checkout time is inferred.
- **Unverified local date C**: the existing feature 016 classification changes
  to indeterminate at 10:00 UTC on C, then past at 12:00 UTC on C+1. Only the
  next relevant edge is scheduled.
- **Missing/invalid checkout**: no timer candidate.

Candidates are computed only for the segment currently selected for an
attributed, in-window publication. A boundary callback processes every
projection that changes at the same instant in one publication and schedules
the next strictly-future boundary.

## Timer lifecycle and races

- There is at most one active one-shot timer per coordinator.
- Each refresh outcome and boundary event cancels/replaces the prior schedule.
- A replaced, shutdown or unloaded timer callback that is already queued is a
  no-op.
- If a refresh accepts a newer snapshot before an older timer callback runs,
  snapshot identity rejects the old callback.
- If a refresh fails, timer re-projection continues to use the last verified
  snapshot and preserves stale state.
- No boundary publication extends the configured history window or changes
  feature 016's status, selection or upcoming-list semantics.

## Non-goals

There is no timer for check-in, future-window entry, history-window expiry,
configuration changes or API retries. The normal API polling schedule is
unchanged. No release or pre-release is produced by the spec or plan.
