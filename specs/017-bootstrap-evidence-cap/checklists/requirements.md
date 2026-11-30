<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Requirements Checklist: Bootstrap Evidence Cap

**Purpose**: Verify the specification closes the over-cap write gap
without weakening existing safeguards.
**Created**: 2026-11-30
**Feature**: [spec.md](../spec.md)

## Scope and Decisions

- [ ] CHK001 The cap boundary is explicit: exactly 5,000 is accepted and
  5,001 is incomplete.
- [ ] CHK002 Overflow never silently truncates or trusts a partial
  sweep, including rejected conflict-only pairs and stay hints.
- [ ] CHK003 The selected all-write refusal is justified against
  date-based watermarks, unconfirmed continuity, and compromised
  conflict-only evidence.
- [ ] CHK004 Recovery is explicit through entry removal/re-add and
  follows the existing fresh-install lifecycle without adding a legacy
  request or bypassing existing guards.

## Safety and Compatibility

- [ ] CHK005 The refusal covers writes before feature 012 recovery or
  feature 014 by-ID reads can authorize them.
- [ ] CHK006 Read-only refresh, entity publication, availability, and
  stale-data behavior are expressly unchanged.
- [ ] CHK007 Successful, failed, and ambiguous at-or-under-cap sweeps
  preserve their existing behavior.
- [ ] CHK008 Reload and failed persistence cannot convert incomplete
  evidence into ready evidence.
- [ ] CHK009 Legacy payloads retain feature 015 upgrade-watermark
  behavior and do not infer an overflow from unavailable history.
- [ ] CHK010 Feature 008, 012, 013, 014, and 015 protections remain
  explicit and non-weakened.

## Validation

- [ ] CHK011 Acceptance scenarios cover the cap boundary, persistence,
  refresh, repair, and failed storage.
- [ ] CHK012 Requirements and success criteria are independently
  testable and map to the stated owner rules.
- [ ] CHK013 Recovery behavior matches the live bootstrap lifecycle:
  re-added entries without prior registered entities skip the legacy
  sweep.
- [ ] CHK014 The sweep-start marker is durably stored before the legacy
  request, blocks automatic retries after interruption, and is cleared
  only with the completed outcome.
- [ ] CHK015 A failed preflight save prevents the legacy request, does
  not adopt pending, blocks writes while bootstrap remains undecided,
  and leaves later preflight safe because no request occurred.
- [ ] CHK016 An interrupted sweep leaves writes blocked after reload and
  is not automatically retried.
- [ ] CHK017 The conflict-only evidence and final-baseline saves are
  checked in order; evidence-save failure leaves pending set and adopts
  no bootstrap maps/hints. Final-baseline failure keeps writes refused
  until the known outcome is stored; if restart happens first, the
  pending marker continues to block writes and requires entry-reset
  repair.
- [ ] CHK018 A fully stored at-or-under-cap or over-cap result clears
  the pending marker; an over-cap verdict remains blocked, and an
  incomplete or abandoned pending verdict remains blocked until the
  existing entry-reset repair.
- [ ] CHK019 A v3 baseline with `bootstrap_attempted=false` remains
  write-blocked across ordinary refreshes until the sweep is decided;
  fresh-install and legacy-path behavior is unchanged.
- [ ] CHK020 A preflight save deferred during Home Assistant shutdown
  does not queue a pending marker or issue the legacy request; after
  restart, the undecided v3 barrier remains and a later setup can retry.
- [ ] CHK021 Pending and incomplete verdicts remain write-blocking if
  the configured reservation route changes to legacy.

## Notes

- Check items off as verified during specification review.
