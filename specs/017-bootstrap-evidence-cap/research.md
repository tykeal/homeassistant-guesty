<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Research: Fail-Closed Bootstrap Evidence Cap

Research was checked against live `main` at
`40893ef891055a14e2d976f3c25b8810f50b2e8b` after the feature 017
specification corrections merged.

## Live-Code Findings

- `ReservationIdentityGuard.async_record_bootstrap` currently materializes
  the verified sweep, records rejected pairs in `ConflictOnlyEvidence`,
  merges candidate hints, and applies `_bounded` to the bootstrap map.
  `_bounded` keeps at most `MAX_BASELINE_CODES` (5,000) pairs by sorting
  on checkout and identifier, so excess pairs are silently discarded.
- The bootstrap count must be measured from
  `observe_codes(retrieved).mapping`, after the existing collision check.
  Code-less reservations do not contribute a pair. A conflicting code is
  already an ambiguous sweep and must keep that outcome rather than being
  recategorized as overflow.
- `_bounded` is also used for ordinary current and fallback maps and
  candidate hints. The fix must be scoped to `async_record_bootstrap`;
  changing the shared helper would alter unrelated feature 008 behavior.
- `async_bootstrap_identity` runs only for the v3 reservation path. It
  skips an already-attempted baseline. With no baseline and no
  reservation entities for the new entry, it records a fresh-install
  verdict and does not request the legacy endpoint. Re-adding an entry
  therefore follows that existing fresh-install path; it is not a way to
  rerun the legacy sweep.
- A failed or ambiguous sweep currently records `bootstrap_attempted`
  without adding successful bootstrap pairs. A completed successful
  sweep stores the baseline through checked persistence, but the
  conflict-only evidence and identity baseline are separate stores.
- `ConflictOnlyEvidence` is a distinct, bounded store. It keeps no
  entries beyond its own cap, and saturation or compromised storage
  blocks writes through an existing remove-and-re-add repair message.
  Bootstrap overflow must not be mislabeled as conflict-only saturation
  or add a partial rejected-pair sample to that store.
- `classify_write_refusal` checks baseline, storage, continuity,
  ambiguity, conflict-only evidence state, and then current membership.
  The new pending/incomplete refusals must occur before membership so a
  missing-code write cannot trigger feature 012 recovery or feature 014
  by-ID retrieval.
- `async_record_refresh` rebuilds `IdentityBaseline`; any new durable
  bootstrap markers must be carried forward. The same applies to
  serialization, deserialization, `_store_bootstrap`, and the fresh
  install verdict.
- The identity storage minor version is 3. Feature 015 migration sets an
  upgrade watermark only for older version 1 or 2 payloads with a
  bootstrap map. A version 3 to 4 migration must preserve its watermark
  rather than deriving a new one. Missing new marker fields in prior
  payloads must safely default to false.
- Entity publication and failed-refresh stale behavior are managed by
  the coordinator and are independent of write authorization. This fix
  does not alter them.

## Decisions

### R1 — Reject an over-cap sweep as a whole

Count the verified distinct code-to-identifier mappings before recording
any data from the successful sweep. At or below 5,000, preserve the
existing successful flow. Above 5,000, store no bootstrap pairs,
rejected conflict-only pairs, or candidate hints from that sweep; save
an explicit incomplete verdict. The rejection is based on the verified
identity map size, not the number of records or pages.

**Why**: Saving the bounded suffix makes an incomplete identity set look
complete. There is no reliable per-reservation boundary for all
evictions: timing may be unknown and dates may be edited.

### R2 — Persist a pending marker before the request

Before spending the one-time legacy request, immediately checked-save a
pending marker in the identity baseline. Use a checked-save mode that
fails before calling Home Assistant's `Store.async_save` if shutdown
would defer the write; otherwise an unissued sweep could leave a pending
payload queued for the final write. If the save fails, do not issue the
request and do not adopt a pending verdict. The existing unstored guard
blocks writes until a baseline is stored; even if a later refresh stores
it and clears that refusal, the configured v3 path remains write-blocked
while `bootstrap_attempted` is false. Since no request occurred, a later
setup may safely try the preflight again. After the checked marker is
stored and the request begins, a pending marker on reload means the
outcome may have been lost; block writes on every route and do not retry.
The existing remove-and-re-add flow is the repair path for that
uncertainty.

After an outcome is known, persist any associated conflict-only evidence
first and then checked-save the final baseline, clearing pending only in
that final save. For overflow, skip all sweep-derived evidence and save
the incomplete verdict in the final baseline. If either checked result
save fails, the previously stored pending baseline remains the reload
verdict. If the evidence save fails, keep pending and do not adopt the
bootstrap map or hints; restart remains blocked and requires repair.
If the evidence save succeeds but the final baseline save fails, the
in-memory completed result may be adopted only behind the existing
unstored refusal. A later checked baseline save can store that known
outcome without repeating the sweep. If restart occurs first, the
persisted pending state is not retried and requires entry-reset repair.

**Why**: Retrying an unresolved sweep after restart can return fewer than
5,001 records because upstream results or the date window changed. That
retry cannot prove the earlier sweep was complete.

### R3 — Keep pending and incomplete states distinct

Persist an in-progress marker separately from the completed incomplete
verdict. A pending marker clears only after a fully stored completed
outcome; a successful over-cap result clears pending but leaves
incomplete set. If the running process retains a completed outcome after
a failed final-baseline save, its existing unstored refusal remains until
a later checked baseline save stores that outcome. If a restart loads a
pending marker whose outcome is unknown, it remains write-blocking and is
not retried; entry-reset repair is required. If the conflict-only
evidence save itself fails, do not adopt the bootstrap map or hints and
leave pending in place. A completed incomplete verdict always remains
write-blocking until entry reset.

**Why**: A single boolean would either make successful sweeps remain
blocked forever or allow incomplete results to be cleared by routine
refreshes.

### R4 — Preserve the existing fresh-install repair semantics

Remove-and-re-add clears the old entry's marker. The new entry follows
feature 008's existing fresh-install path and does not add a legacy
request. It deliberately starts without the old entry's identity
evidence; the ordinary current identity and evidence guards still apply.

**Why**: The live bootstrap lifecycle skips the deprecated legacy call
for fresh installs. Changing that behavior would extend the legacy
dependency beyond its existing upgrade-only purpose.

### R5 — Preserve 015 migration and all existing write guards

Bump the identity minor version to 4. Extend migration to accept version
3 while preserving its existing upgrade watermark. Prior payloads
without pending/incomplete fields load with both false. Refuse an
undecided bootstrap on the configured v3 path and add pending/incomplete
write refusals before membership; leave every existing refusal's order
and meaning intact otherwise.

**Why**: The new state must persist without resetting feature 015's
separate protection for evidence older releases may have discarded.

### R6 — Keep undecided v3 writes closed after preflight failure

When the configured route is v3 and a usable baseline still has
`bootstrap_attempted=false`, refuse writes before current-code
membership, recovery refresh, or by-ID lookup. Preserve this condition
through ordinary refreshes. The fresh-install path already records a
completed verdict, while an undecided baseline does not block writes
when the configured route is legacy. A pending or incomplete verdict,
however, blocks writes across all routes, so switching to legacy cannot
bypass established evidence. A failed preflight issues no request and
leaves no pending marker, so a later setup can retry safely; an
unresolved persisted pending marker still cannot be retried.

**Why**: A successful ordinary refresh can clear `_unstored` after a
preflight save failure. Without this independent undecided-state check,
writes could proceed before the only permitted sweep is retried.

### R7 — Do not queue an unissued preflight marker at shutdown

The preflight pending save must fail before invoking Home Assistant's
store when the store would defer its write to shutdown. No pending
payload is queued and no legacy request is issued; a later setup can
safely retry because the sweep never began. Validate restart after the
shutdown/final-write path without an intervening refresh.

**Why**: The normal checked-save helper reports deferred persistence as
an error after scheduling the final write. Reusing that behavior for
preflight could leave durable pending evidence for a request that was
never made.

## Alternatives Rejected

- **Use the latest evicted checkout as a watermark**: unknown timing and
  editable dates prevent a reliable bound for every evicted pair; an
  under-refusal could authorize the exact write being protected.
- **Leave continuity unconfirmed only**: a later refresh can establish
  continuity from remaining evidence without recovering the missing
  sweep pairs. This does not persist the fact that the sweep was
  truncated.
- **Mark conflict-only evidence compromised**: that store represents
  rejected-record conflict evidence, not the positive bootstrap map.
  Conflating them misstates the failure and changes feature 013's
  evidence semantics.
- **Keep the `_bounded` suffix and alert**: a warning does not prevent
  the partial set from authorizing future writes.
- **Repeat the sweep automatically**: a later response with fewer pairs
  cannot demonstrate that the earlier response was complete, and the
  legacy lookup is explicitly one-time.

## Residuals

- Earlier releases' sweep-size evictions are not detectable. Feature
  015's existing upgrade watermark remains the guard for that history.
- Removing and re-adding intentionally resets the old identity evidence
  and follows the fresh-install lifecycle. It does not prove old and new
  identifiers correspond; this is the existing explicit repair boundary.
- A completed over-cap result blocks every write in that entry until the
  entry is removed and re-added. Read-only refresh and entity publication
  continue unchanged.
- A configured v3 path with `bootstrap_attempted=false` blocks writes
  until the bootstrap is decided, even if refresh storage succeeds after
  a failed preflight. Legacy-route behavior is unchanged.
- Pending and incomplete verdicts block every write even if the entry's
  configured route changes to legacy.
