<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Checkout-Boundary Re-projection

## Implementation verification

Run from the repository root:

```bash
uv run pytest tests/test_coordinator.py
uv run pytest tests/ -x -q
uv run ruff check custom_components/ tests/ scripts/
uv run --group releasenotes mypy custom_components/ tests/ scripts/
uv run pre-commit run --all-files
```

Use frozen time and Home Assistant's point-in-time scheduler in tests. Write
each new behavior test before implementation and verify the intended failure.

1. **Exact checkout** (`tests/test_coordinator.py`):
   - At one minute before an exact checkout, the future instant is scheduled.
   - At checkout equality, one local re-projection publishes `checked_out`,
     removes the stay from `upcoming_reservations`, and makes no API request.
2. **Verified date-only checkout**:
   - Keep the stay pending throughout checkout date C.
   - Re-project at the local date transition to C+1 using the verified
     timezone, including DST gap/fold and a skipped local date.
   - Verify the instant is not computed by adding 24 hours or using a Guesty
     checkout wall time.
3. **Unverified date-only checkout**:
   - For date C, schedule 10:00 UTC on C while pending, then 12:00 UTC on C+1
     while indeterminate.
   - Confirm the sensor excludes an indeterminate stay and the second edge
     publishes `checked_out`.
4. **Timer lifecycle and race safety**:
   - Multiple records with the same boundary cause one listener publication.
   - Repeated refreshes replace the timer; no candidate cancels it.
   - Pause guest resolution across an exact checkout; the accepted refresh
     returns a current-time projection, not its earlier pending result, both
     with and without a timer already scheduled.
   - A callback from an older generation/snapshot is a no-op after accepted
     refresh replacement and after shutdown/unload.
   - Through `tests/test_init.py`, schedule a boundary on a loaded entry,
     unload the config entry, then verify its queued callback cannot publish.
   - A failed refresh keeps `snapshot_stale`, last-verified source records,
     and write-safety state unchanged during boundary publication.
5. **No API calls**:
   - Assert API request counts before and after each timer event; only normal
     refreshes may increase them.

## Manual review

Read [the contract](contracts/checkout-boundary-publication.md) alongside
the spec and compare the final implementation to the coordinator's shared
accepted/stale publication path. No manual Guesty API access is needed or
performed for boundary testing.
