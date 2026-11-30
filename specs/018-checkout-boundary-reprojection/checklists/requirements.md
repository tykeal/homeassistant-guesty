<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Requirements Checklist: Checkout-Boundary Re-projection

**Purpose**: Verify timely boundary publication without extra Guesty requests
or weakening snapshot, stale-data or write-safety guarantees.
**Created**: 2026-11-30
**Feature**: [spec.md](../spec.md)

## Boundary Semantics

- [ ] CHK001 Exact checkout equality is past at the known instant.
- [ ] CHK002 Verified date-only checkout stays pending through checkout date
  and changes when listing-local date first advances.
- [ ] CHK003 Verified local-midnight conversion handles DST gaps, folds and
  skipped dates without fixed-duration assumptions or loops.
- [ ] CHK004 Unverified date-only checkout uses only the feature 016 band
  edges at 10:00 UTC on C and 12:00 UTC on C+1.
- [ ] CHK005 Missing/unparsable dates and boundaries already passed do not
  create a timer.
- [ ] CHK006 Simultaneous boundaries are handled in one publication.

## Publication and Snapshot Safety

- [ ] CHK007 Accepted, stale and timer-triggered data use the same
  feature 013 publication path.
- [ ] CHK008 Boundary callbacks do not call the API client or alter polling,
  retries or the history window.
- [ ] CHK009 A callback is tied to the snapshot and schedule generation for
  which it was created.
- [ ] CHK010 A queued callback from an old schedule cannot publish after a
  newer accepted refresh.
- [ ] CHK011 Failed-refresh re-projection preserves last-verified data,
  `stale` marking, and entity availability.
- [ ] CHK012 Timer publication never changes write eligibility, identity
  evidence, or route selection.

## Lifecycle and Validation

- [ ] CHK013 At most one active timer exists per coordinator; refreshes and
  boundary publications replace/recompute it.
- [ ] CHK014 Shutdown, unload and entry disablement cancel the timer and
  invalidate already-queued callbacks.
- [ ] CHK015 Tests cover successful/failed refresh races, DST, simultaneous
  events, timer replacement and no-API-request behavior.
- [ ] CHK016 Existing feature 016/013 projection, identity, write and
  availability tests remain unchanged except where new timer assertions are
  necessary.
- [ ] CHK017 Documentation describes all boundary rules and fresh/stale
  publication behavior.
- [ ] CHK018 The real config-entry unload path is tested with a scheduled
  boundary; unloading cancels the callback and prevents later publication.

## Notes

- Check items off only after specification review or implementation
  verification.
