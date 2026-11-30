<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Quickstart: Bootstrap Evidence Cap

## Focused Test Loop

Write focused failing tests before production changes. Start with the
identity guard and bootstrap caller:

```bash
uv run pytest tests/test_identity.py -x -q
uv run pytest tests/test_identity.py tests/test_actions.py \
  tests/test_coordinator.py -x -q
```

The focused cases must cover:

- exactly 5,000 distinct verified pairs remain a complete sweep;
- 5,001 pairs store no sweep-derived pair, rejected-pair evidence, or
  candidate hint and leave a durable incomplete verdict;
- checked preflight persistence failure prevents the legacy request;
- preflight failure followed by a normal refresh and restart does not
  retain a pending marker or misclassify the unissued request as
  incomplete; writes remain refused while `bootstrap_attempted=false`,
  including after refresh clears the unstored refusal, and a later setup
  may retry;
- preflight attempted while Home Assistant is stopping fails before
  queuing a pending payload; restart after the final-write path, without
  an intervening refresh, remains undecided and permits a later retry;
- interrupted sweeps and result-save failures remain write-blocked
  after reload and do not retry the legacy request;
- conflict-only evidence-save failure leaves pending set and does not
  adopt bootstrap mappings or hints;
- final-baseline-save failure after successful evidence storage keeps
  writes refused as unstored, then either persists the known outcome on a
  later checked save without another sweep or remains pending after
  restart;
- completed at-cap and over-cap outcomes clear pending only after all
  related storage succeeds, with overflow still refusing writes;
- writes are refused before 012 recovery and 014 by-ID retrieval while
  bootstrap is undecided on the configured v3 path, pending, or
  incomplete;
- pending and incomplete write refusals persist if the configured route
  changes to legacy, while an undecided baseline on a legacy route is
  not blocked by the v3-only barrier;
- normal refresh does not clear the undecided, pending, or incomplete
  write barrier;
- fresh-install, failed, ambiguous, and at-cap behavior remains
  compatible;
- schema 3 migration preserves feature 015's upgrade watermark.

## Repository Quality Gates

After focused tests pass, run the required full validation:

```bash
uv run pytest tests/ -x -q
uv run ruff check custom_components/ tests/ scripts/
uv run --group releasenotes mypy custom_components/ tests/ scripts/
uv run pre-commit run --all-files
```

Do not update task checkboxes in the implementation commit. Add the
release note and tasks-only update as their own commits.

## Manual Review Points

- Confirm the one-time legacy request occurs only after the checked
  pending baseline save.
- Confirm over-cap is counted on verified distinct pairs before any
  sweep-derived persistence.
- Confirm final baseline persistence is last, so a failed result write
  leaves the stored pending marker.
- Confirm write refusal precedes current-code membership and does not
  invoke 012 or 014 recovery.
- Confirm no read-only refresh, availability, stale data, feature 015
  watermark, or other existing guard behavior changed.
