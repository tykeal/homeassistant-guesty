<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Past Reservation Cutoff for Upcoming and Selection

## Implementation verification

Run these commands from the repository root:

```bash
uv run pytest tests/test_coordinator.py tests/test_reservation_sensor.py
uv run pytest tests/
uv run ruff check custom_components/ tests/ scripts/
uv run --group releasenotes mypy custom_components/ tests/ scripts/
uv run pre-commit run --all-files
```

Write the tests first, with frozen time (`freezer.move_to`), and confirm
each fails on `main` before changing the code:

1. **Coordinator classification** (`tests/test_coordinator.py`, next to
   `TestVerifiedPublication`):
   - Absent timezone at 2026-06-15 12:00 UTC: checkouts 06-14 (past),
     06-15 (indeterminate, marker set, `unknown`, source kept) and 06-20
     (pending, marker clear).
   - Absent timezone at 02:00 UTC: checkout 06-15 is pending; checkout
     06-14 is indeterminate.
   - An invalid explicit timezone behaves like an absent one.
   - A verified zone ahead of UTC and one behind it keep the checkout
     day pending and expire it on the next local date.
   - A multi-segment A → B → A stay on an unverified listing projects
     the pending later segment, not the indeterminate earlier one.
   - A stale re-projection after a failed refresh applies the same
     outcome at the new instant.
   - Update `test_unverified_timezone_expiry_bound`: at 12:00 UTC its
     06-14 checkout (`res-boundary`) is now past (SC-004).
2. **Sensor** (`tests/test_reservation_sensor.py`, next to
   `TestExpiryBeforeUpcomingLimit`):
   - Expired `confirmed` and `checked_in` stays next to a future booking.
   - Eleven expired stays plus one future booking.
   - An indeterminate stay is excluded from `upcoming_reservations`.
   - Selection: an eligible `confirmed` candidate beats an indeterminate
     stay with source `checked_in`; an indeterminate stay beats
     `checked_out` and `canceled` and shows state `unknown`.
   - Different listings, one verified and one unverified, with the same
     checkout date.
   - A financial sensor follows the new selection.
3. **Unchanged guards**: the identity, write and stale-display suites
   pass without modification.

## Manual check

1. In a test instance, remove the timezone from a Guesty listing with a
   stay that checked out yesterday (UTC) and a future booking.
2. After a refresh, the reservation sensor shows the future booking
   (`awaiting_checkin` or `unknown`), `upcoming_reservations` omits the
   past stay, and the repair notice describes the date-only policy.
3. Set the timezone in Guesty and refresh: the notice clears and the
   checkout day follows the listing's local date.
