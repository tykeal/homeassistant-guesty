<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Checkout-Boundary Re-projection

No persisted model, reservation DTO, entity state, attribute, config option,
or diagnostics key changes. The schedule exists only in the lifetime of one
`ReservationsCoordinator`.

## Coordinator state

- **Boundary unsubscribe** (`Callable[[], None] | None`): Cancels the
  registered Home Assistant point-in-time callback.
- **Boundary generation** (`int`): Invalidates replaced or already-queued
  callbacks.
- **Verified snapshot** (existing `VerifiedSnapshot | None`): Accepted input
  for refresh, stale, and boundary publication.

The callback also captures the exact snapshot object for which it was
registered. It is valid only when both the generation and snapshot identity
still match the coordinator.

## Boundary candidate

An internal candidate is an aware UTC `datetime`; candidates are not stored
or exposed. The next schedule is the minimum strictly-future candidate that
can change a currently published temporal projection.

- **Exact instant E**: when pending (`now < E`), use E.
- **Verified local date C**: when pending and the local date is not after C,
  use the first instant the local date advances beyond C (normally local
  midnight at C+1).
- **Unverified local date C**: when pending, use 10:00 UTC on C; when
  indeterminate, use 12:00 UTC on C+1.
- **Invalid/missing date or instant**: no candidate.
- **Any date-only checkout already past**: no candidate.

The coordinator obtains the candidate from the currently selected segment
using existing publication eligibility, window, attribution, timezone and
segment-selection logic. The actual checkout classification is never
reimplemented by the timer.

## State lifecycle

1. **Accepted refresh**: After awaited guest and identity work, the coordinator
   runs `_publish_reservations` once more at the current instant and returns
   that result. Home Assistant publishes it; `_verified_snapshot` is replaced
   and the coordinator schedules the earliest boundary from it. The final
   synchronous projection prevents a slow refresh from returning a pre-boundary
   state after an intervening timer event.
2. **Failed refresh with a verified snapshot**: existing stale handling
   re-projects the last accepted snapshot through `_publish_reservations`,
   keeps `snapshot_stale=True` and the last success false; refresh completion
   replaces the timer using that snapshot.
3. **Boundary event**: only if its generation and snapshot are current, the
   callback re-projects the accepted snapshot at the current instant through
   `_publish_reservations`, retains the current stale/fresh flags, notifies
   listeners, and schedules the next boundary.
4. **New refresh or schedule**: cancel the prior timer and advance its
   generation. Any queued callback from the old generation becomes a no-op.
5. **No candidate, no display, shutdown or unload**: cancel and retain no
   active timer. Shutdown/unload also invalidates callbacks already queued.

`last_update_success`, `snapshot_stale`, identity state and write-safety
evidence remain owned by the refresh/identity paths. A timer does not update
them.
