<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Data Model: Retained Bootstrap Evidence and Upgrade Guard

## Identity baseline store

- **Key**: `guesty.<entry_id>.reservations_identity` (unchanged)
- **Version**: major 1 (unchanged), minor **3** (was 2)

### `IdentityBaseline` (changed)

| Field | Type | Change |
| ----- | ---- | ------ |
| `bootstrap_codes` | `dict[str, str] \| None` | No longer age-retired |
| `candidates` | `dict[str, CandidateHint]` | Hints may carry a floor |
| `upgrade_watermark` | `str \| None` | **New**; UTC ISO instant |

Every other field is unchanged.

`upgrade_watermark` rules:

- It is set only by the minor 1/2 → 3 migration, and only when the
  stored `bootstrap_codes` is not `None`. The value is
  `datetime.now(UTC) + timedelta(days=2)`.
- The guard confirms it with a checked save during the load. A failed
  or deferred save marks the guard unstored (writes refused) until a
  refresh stores the baseline.
- It is never set, moved or cleared afterwards. Every refresh, bootstrap
  and frozen hold carries the previous value.
- `to_dict` always writes the key, with `null` when absent. `from_dict`
  reads a missing key or `null` as `None`. Any other value must parse as
  an offset-aware ISO instant, normalized to UTC; otherwise `from_dict`
  raises `ValueError` and the load yields no baseline (fail closed).

### `bootstrap_codes` lifecycle (changed)

| Event | Before | After |
| ----- | ------ | ----- |
| Sweep stores pairs | ≤ 5,000 via `_bounded` | Unchanged |
| v3 search covers code, same ID | Discharged | Discharged |
| v3 search covers code, other ID | Refresh aborts | Unchanged |
| Code only via legacy fallback | Kept until aged | Kept |
| Legacy-path refresh covers code | Discharged | **Kept** |
| Not observed, check-out past | Retired | **Kept** |
| Evidence frozen | Held | Held |

The map never grows after the sweep, so it stays within 5,000 pairs.

### `CandidateHint` (changed)

| Field | Type | Change |
| ----- | ---- | ------ |
| `timing_status` | `"known" \| "unknown"` | Unchanged |
| `check_in`, `check_out` | `str \| None` | Unchanged (known only) |
| `observed_at` | `str` | Unchanged |
| `check_out_floor` | `str \| None` | **New**; `YYYY-MM-DD` |

`check_out_floor` rules:

- It is set by `_retrieved_hints` only when timing is unknown. The value
  is the latest canonical `check_out_local` of the reservation or any
  of its segments, minus one day. It is `None` when there is no such
  date.
- `__post_init__` clears it when timing is known or when it is not a
  canonical date. `to_dict` writes it; `from_dict` reads it for unknown
  hints only.
- The revalidation downgrade in `IdentityBaseline.from_dict` keeps an
  existing floor.

### Check-out lower bound (derived, not stored)

| Source | Bound |
| ------ | ----- |
| Known hint | `check_out` instant (UTC) |
| Unknown hint with floor | `check_out_floor` at 00:00 UTC |
| No hint, or unknown without floor | `None` |
| By-ID record, verified interval | Interval end (UTC) |
| By-ID record, date-only | Floor at 00:00 UTC |
| By-ID record, no check-out date | `None` |

A write is refused under FR-007/FR-009 when the bound is `None` or
`<=` the watermark.

## Conflict-only evidence store (format unchanged)

`ConflictOnlyEvidence.retire(*, superseded, absent, returned, past_days,
now, path=RESERVATIONS_API_V3)` keeps the stored format but changes its rules:

| Rule | Before | After |
| ---- | ------ | ----- |
| Superseded on v3 path | Removed | Removed |
| Superseded on legacy path | Removed | **Kept** |
| Confirmed absent | Removed | Removed |
| Dated, unreturned, past horizon, v3-search-recorded | Removed | Removed |
| Same, but legacy/sweep/fallback only | Removed | **Kept** |
| Undated | Kept | Kept |

"v3-search-recorded" means `RESERVATIONS_API_V3 in entry.paths and not
entry.fallback`. Held pairs count toward `MAX_CONFLICT_ONLY_EVIDENCE`
(5,000). Saturation stays sticky and refuses writes, as in 013.

## Guard state (in memory)

- `ReservationIdentityGuard._reservations_path: Callable[[], str]` is
  new. It defaults to a v3 supplier; the coordinator passes its
  configured path.
- `ReservationIdentityGuard.upgrade_watermark` is a new read-only
  property, the parsed baseline watermark or `None`. It is used by the
  by-ID authorization.
