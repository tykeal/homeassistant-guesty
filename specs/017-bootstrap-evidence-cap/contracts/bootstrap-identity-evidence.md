<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Contract: Bootstrap Identity Evidence

This contract describes the one-time bootstrap and write-authorization
behavior for one Home Assistant config entry. It adds no network
endpoint.

## Bootstrap State Contract

### Begin

Before the one permitted legacy sweep, the identity guard performs a
checked save of `bootstrap_pending=true`.

- **Save succeeds**: the guard may make one legacy sweep.
- **Save fails**: no legacy request is made; writes are refused while
  the identity baseline is unstored. The guard does not adopt a pending
  marker. While the configured path is v3 and the baseline remains
  `bootstrap_attempted=false`, writes remain refused even if an ordinary
  refresh stores the baseline and clears the unstored refusal. If no
  request was made, a later setup may safely retry preflight.
- If Home Assistant is stopping and the preflight write would be
  deferred to its final write, fail before calling the store so the
  pending payload is not queued. The request remains unissued and a later
  setup may safely retry.

An entry that already has `bootstrap_pending=true` does not repeat the
request after reload. An entry with `bootstrap_attempted=true` follows
the existing already-decided path.

### Complete

Let `N` be the number of distinct usable confirmation-code to
reservation-identifier pairs in the fully verified response.

For `N <= 5,000`, retain existing successful processing, saving
conflict-only evidence first. The final baseline is attempted, not
pending, and not incomplete.

For `N > 5,000`, persist no evidence from that sweep. The final baseline
is attempted, not pending, and incomplete.

For a failed or ambiguous sweep, retain existing behavior. The final
baseline is attempted, not pending, and not incomplete.

The final baseline is checked and written last. Pending is cleared only
by this successful final write. If conflict-only evidence or the final
baseline save fails, the stored pending marker remains authoritative
after restart. If the running process retains a completed outcome after
a failed final-baseline save, writes stay refused as unstored until a
later checked save stores that outcome. A restart before then cannot
infer the outcome and does not retry the sweep.

If conflict-only evidence persistence fails, keep pending set and do not
adopt the bootstrap map or hints. The unresolved sweep is never retried;
after restart it requires the existing entry-reset repair.

## Write Authorization Contract

The identity write-refusal evaluation checks durable evidence states
after existing baseline and evidence-state checks, but before
current-code membership:

- Pending refuses all reservation writes on every route and does not
  trigger a retry.
- Incomplete refuses all reservation writes on every route.
- Neither verdict can be bypassed by a target's current code, a 012
  recovery refresh, or a 014 by-ID lookup.
- A configured v3 route whose baseline has `bootstrap_attempted=false`
  is also write-blocked before membership, including after an ordinary
  refresh. This undecided-state refusal does not apply on legacy route.
- Switching the configured route cannot bypass a stored pending or
  incomplete verdict.
- Existing refusal precedence remains unchanged for baseline absence,
  unstored data, unconfirmed continuity, ambiguity, and unavailable
  conflict-only evidence.
- A completed fresh-install verdict is not affected.
- These refusals do not block read-only refresh or change entity
  publication.

## Repair Contract

- A fully stored at-cap outcome resumes existing write checks after
  pending clears.
- A fully stored over-cap outcome remains blocked by its incomplete
  verdict.
- Pending loaded after interruption remains blocked and is not retried;
  entry reset is required while its outcome is unknown.
- A failed preflight that issued no request does not create a pending
  verdict, so the undecided v3 write barrier remains while a later setup
  can safely retry after storage is available.
- A shutdown-deferred preflight save does not queue pending state; after
  restart, the unattempted v3 barrier remains until a later setup safely
  retries.
- Pending or incomplete verdicts remain write-blocking if the route
  changes to legacy.
- A known completed outcome after a failed final-baseline save can be
  persisted by a later checked save under the existing unstored refusal.
- Incomplete and abandoned-pending states use the existing explicit
  remove-and-re-add repair. The new entry uses the existing fresh-install
  behavior and does not issue a legacy sweep.
