<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Retained Bootstrap Evidence and Upgrade Guard

## Implementation verification

Run these commands from the repository root:

```bash
uv run pytest tests/test_identity.py tests/test_coordinator.py
uv run pytest tests/test_actions.py tests/test_custom_field_service.py
uv run pytest tests/
uv run ruff check custom_components/ tests/ scripts/
uv run --group releasenotes mypy custom_components/ tests/ scripts/
uv run pre-commit run --all-files
```

Write the tests first, phase by phase:

1. **Retention**:
   - A swept entry with an uncovered pair keeps it across refreshes
     long past its check-out.
   - With a grown `past_days`, a v3 match discharges it and a different
     identifier aborts the refresh.
   - A legacy-path refresh returning the code keeps it.
   - Sweep, legacy-path and fallback conflict-only pairs are held past
     the horizon, while v3-search pairs age out.
   - A legacy refresh supersedes nothing.
   - Rewrite `test_unchecked_entry_retires_once_safely_past` to assert
     retention. Move the pairs of `test_growing_window_revalidates` and
     `test_additions_are_saved_before_identity` to the v3 path, so they
     keep testing age-out and the supersession save. Update the
     minor-version assertions in `TestIdentityStoreMigration` and
     `test_step_2_accepted_refresh_saves_minor_two` from 2 to 3.
2. **Watermark**:
   - Seed `hass_storage` with minor 1 and minor 2 payloads holding a
     non-empty map, `{}`, `null` or no key.
   - With frozen time, check the watermark is now + 2 days only for the
     first two, and that storage was rewritten as minor 3.
   - Reload and check the same value.
   - An unreadable stored watermark loads no baseline.
   - Make the checked save after migration fail, and separately defer
     it: writes are refused as unstored until a refresh stores the
     baseline, which then holds the same watermark.
3. **Refusal**:
   - With a watermark, a v3 baseline and a current target, test a known
     check-out before, at and after the watermark.
   - Test an unknown-timing hint whose floor is before and after it, and
     a target with no hint.
   - A legacy configured path with a legacy baseline is not refused.
   - Assert zero write requests, zero recovery refreshes and zero by-ID
     reads on refusal.
4. **By-ID**:
   - With a watermark, a record read for an absent target with a bound
     before it or at it is refused as `found_refused` /
     `upgrade_watermark`.
   - A record after the watermark writes normally.
   - A record with no segment dates keeps the existing `found_refused` /
     `malformed` outcome.
   - A record whose zone is not cached uses the date-level bound: it is
     refused when that bound is at or before the watermark and writes
     normally when it is after.

## Manual check (optional)

1. Install a build of an earlier release, let an upgrading entry run its
   bootstrap sweep, then install this build.
2. Open `.storage/guesty.<entry_id>.reservations_identity`. It should
   show `"minor_version": 3` and an `upgrade_watermark` two days after the
   restart.
3. A write is refused with the upgrade-watermark message when the
   target's check-out lower bound is at or before that instant. The
   bound is the exact check-out when timing is known, otherwise 00:00
   UTC of the day before the local check-out date. This includes stays
   already checked out and guests checking out within about two days of
   the upgrade (longer for unknown timing). Stays whose bound is after
   the watermark are unaffected.
