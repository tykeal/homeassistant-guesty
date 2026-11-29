<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Retained Bootstrap Evidence and Upgrade Guard

All findings were checked against the live code on `main` after spec PR #337
merged. Line numbers are approximate.

## Live-code findings

- `_retired_bootstrap` (`identity.py` ~2285, called ~1969) drops an
  unobserved bootstrap pair whose hint check-out is before
  `now - past_days`. It runs on every refresh path, and a legacy-path
  refresh discharges any pair whose code it returns.
- The sweep (`async_record_bootstrap` ~2056) stores at most
  `MAX_BASELINE_CODES` (5,000) pairs through `_bounded`. Afterwards the
  map only shrinks: `_retired_bootstrap` never adds to it.
- `legacy_codes` (`_retained_legacy` ~2424) is already retained across a
  path switch without age retirement, bounded by the same cap.
- `ConflictOnlyEvidence.retire` (~1391) removes pairs whose identifier is
  in `superseded` or `absent`. It also removes a dated pair the refresh
  did not return once `check_out_bound` falls before
  `(now - past_days).date() - 1 day`. The call site (~2008) passes
  `superseded = retrieved - from_fallback` on every path.
- The sweep records rejected legacy records as conflict-only pairs with
  path `legacy` (~2102). The legacy not-found fallback records invalid
  pairs with `fallback=True` and pops their hints (~1946).
- `_EvidenceEntry` keeps `paths` (every observing path) and a sticky
  `fallback` flag, so "recorded by the v3 search" is
  `RESERVATIONS_API_V3 in paths and not fallback`. That errs toward
  holding a pair the search and the fallback both saw.
- `_IdentityStore._async_migrate_func` (~892) handles only minor 1 to 2.
  Home Assistant's `Store` calls it for any stored minor below the
  current one and then calls `async_save` with the result. An unhandled
  version raises `NotImplementedError`, which keeps a same-major payload
  as is.
- `CandidateHint.__post_init__` nulls both instants whenever timing is
  unknown. Nothing durable records a date-level bound today.
- `classify_write_refusal` (~2197) checks, in order: baseline usable,
  unstored, unconfirmed, ambiguous, evidence state, then membership.
- `ReservationIdentityGuard` has no notion of the configured path; the
  coordinator holds it in `reservations_path`.
- `GuestyReservation.from_v3_api_dict` leaves `check_in`/`check_out` as
  `None`. The coordinator's `_resolve_v3_timing` fills them from listing
  local times and zones. `_resolve_v3_reservations` first loads
  uncached zones in the executor.
- v1.0.0 shipped `_retired_bootstrap` with the age clause on all paths.
  Feature 013 (conflict-only evidence) is not in v1.0.0.

## R1 — Retain held evidence instead of a date-keyed refusal

**Decision**: Stop age-retiring bootstrap pairs. Keep them until a
v3-path search covers them without conflict.

**Rationale**: The 008 premise ("can never appear in a future window")
is false because `past_days` has no maximum. A held pair is the only
cross-path evidence for a reservation that can return, so it is
actionable and the owner rule keeps it. Comparison is by confirmation
code (008 FR-032 and `check_identity_conflict`), so it needs no dates.
The map is already bounded at 5,000 and never grows, which matches the
013 pattern of a hard cap with no eviction without adding a cap.

**Alternatives rejected**:

- *Refuse writes whose evidence was retired, keyed on the retired pair's
  check-out*. This was the first spec draft, rejected in review of #337.
  It compares legacy-dated and v3-dated instants, and dates can be
  edited after retirement, so no fixed margin proves which stays a pair
  covered.
- *Re-run the sweep when `past_days` grows*. This violates the one-time
  sweep (008 FR-031d) and FR-010, and adds requests.
- *A new bounded retired-evidence store*. This duplicates a map that is
  already bounded, adds a parallel mechanism, and still needs dates.

## R2 — Age out only conflict-only pairs the v3 search recorded

**Decision**: In `retire`, the horizon clause also requires
`RESERVATIONS_API_V3 in entry.paths and not entry.fallback`.

**Rationale**: 013 ages a dated pair out on the premise that window
growth re-records it. Only the v3 search can do that for the life of the
entry. The legacy path is retiring, a path switch re-records nothing,
the sweep never repeats, and the fallback pops the hint of an invalid
reservation so it never looks it up again. Such pairs are held. They use
013's existing 5,000-pair capacity, and saturation already fails closed
with the documented repair (remove and re-add the entry).

**Alternatives rejected**: A separate cap for held pairs would be a
parallel mechanism. Evicting the oldest pairs would silently lose
evidence.

## R3 — A legacy-path refresh neither discharges nor supersedes

**Decision**: `_discharged_bootstrap` returns the previous map unchanged
on the legacy path. `retire` ignores `superseded` unless the path is v3.

**Rationale**: On the legacy path the bootstrap and conflict-only
evidence are same-path data that agree by construction, so a match proves
nothing cross-path. Under the old rules a rollback to legacy and a later
return to v3 lost the pair. Absence still retires on any path, because
a confirmed-absent reservation cannot return.

## R4 — Recognize earlier-release baselines by schema version

**Decision**: Bump `IDENTITY_STORAGE_MINOR_VERSION` from 2 to 3. Set the
watermark only in the migration from minor 1 or 2, and only when the
payload's `bootstrap_codes` is not `None` (an empty map included).

**Rationale**: Only an earlier release could have age-retired pairs, and
only for an entry whose sweep stored a map. A missing field cannot tell
"earlier release" from "never had one". The stored minor version can.
`{}` counts, because an earlier release may have emptied the map by
retirement. Home Assistant saves the migrated payload during the load,
but that save only logs a failure. The guard therefore saves it again
with the checked save and, on failure, refuses writes as unstored until
a refresh persists the baseline, so a restart reads the same value
before any write relies on it (FR-005). A downgrade then re-upgrade
re-derives a later watermark. That is safe: the later value only
refuses more, and the earlier release may have retired more pairs while
it ran.

**Alternatives rejected**: Inferring from `bootstrap_attempted` would be
wrong because failed and ambiguous sweeps also set it without storing
pairs. A separate store file adds a second migration surface.

## R5 — Two-day margin

**Decision**: Watermark = first load time + 2 days.

**Rationale**: Every earlier age retirement removed a pair whose stored
check-out was at least `past_days` (at least one day) before the run, so
before the load. v1.0.0 could date a v3 stay from the UTC date of a
written timestamp, up to a day early and about 25 hours across a DST
change. The legacy and v3 dating of one stay differ by less than a day.
Two days cover both, so any later dating of an unchanged stay checks out
before the watermark. A stay whose dates were edited after the earlier
release dated it, by more than the margin, is the accepted residual
(spec Derived Decisions).

## R6 — Date-level hint bound for unknown timing

**Decision**: `CandidateHint.check_out_floor` (ISO date) is set only on
unknown-timing hints. It is the latest canonical `check_out_local` among
the reservation and its segments, minus one day. The bound is 00:00 UTC
of that date.

**Rationale**: Listing zones are within 14 hours of UTC. The earliest
real check-out on local date D is local 00:00 at UTC+14, which is D-1
10:00 UTC, after D-1 00:00 UTC. Any segment's check-out precedes the
reservation's final one, so taking the latest parsable date still
gives a lower bound when other dates are unparsable. Feature 011 keeps
unknown-timing stays writable. Without a durable bound they would all be
refused under a watermark, which is steady-state over-refusal. The floor
is a date only (FR-012).

## R7 — By-ID bound from the record, cached zones only

**Decision**: Resolve the by-ID record's timing with
`_resolve_v3_timing` against the timing listings and the existing
`_zone_cache`, through a synchronous coordinator helper. Then apply
`reservation_check_out_lower_bound`.

**Rationale**: FR-009 computes the bound from the record itself. Using
cached zones only adds no I/O (FR-010). An uncached zone leaves the
stay date-only and gives the lower date-level bound, which fails
toward refusal. The category is checked after every existing 014
check, so 014 outcomes keep precedence.

## R8 — Path condition and supplier

**Decision**: The guard receives a `reservations_path` supplier. The
refusal applies when the configured path or `baseline.path` is v3. The
default supplier returns v3.

**Rationale**: This follows the spec's FR-007 rule. The refusal covers
a v3 entry whose writes the legacy fallback serves, and a configured
switch whose first v3 refresh has not run yet. It exempts a legacy-only
entry, where an old checked-in stay is a normal target. A missing
supplier fails closed.

## R9 — Refusal placement and type

**Decision**: The refusal comes last in `classify_write_refusal`, with
`missing_current_code=False`.

**Rationale**: Every existing refusal keeps precedence (FR-008, FR-013).
Because it is not a missing-code refusal, the 012 recovery refresh and
014 read never run for a current target. A non-current target still
takes those paths and is refused by R7 or by the existing outcomes, with
zero writes (SC-002a).

## Residuals and follow-up

- History lost before this feature, for a stay later edited past the
  margin, cannot be recognized (spec, accepted).
- Sweep-time eviction above 5,000 pairs is out of scope; a follow-up
  issue tracks it.
- A held pair's stay hint may still be dropped by the 5,000-hint bound.
  Comparison is by code, so retention does not depend on the hint.
