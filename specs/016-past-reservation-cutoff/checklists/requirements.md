<!--
SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
SPDX-License-Identifier: Apache-2.0
-->

# Specification Quality Checklist: Past Reservation Cutoff

**Purpose**: Validate specification completeness and quality before planning
**Created**: 2026-11-29
**Feature**: [spec.md](../spec.md)

## Content Quality

- [x] No implementation details prescribed as the solution
- [x] Focused on user value and business needs
- [x] Written for non-technical stakeholders
- [x] All mandatory sections completed

## Requirement Completeness

- [x] No [NEEDS CLARIFICATION] markers remain
- [x] Requirements are testable and unambiguous
- [x] Success criteria are measurable
- [x] Success criteria are technology-agnostic
- [x] All acceptance scenarios are defined
- [x] Edge cases are identified
- [x] Scope is clearly bounded
- [x] Dependencies and assumptions identified

## Feature Readiness

- [x] All functional requirements have clear acceptance criteria
- [x] User scenarios cover primary flows
- [x] Feature meets measurable outcomes defined in Success Criteria
- [x] No implementation details leak into specification

## Notes

- Feature 013 already expires exact and verified-zone date-only stays
  before the ten-item limit; the spec records that and narrows the
  change to the remaining unverified-timezone window, verified on
  `main` at a90ad07.
- The cutoff and timezone policy was derived from the owner's rules
  (prove actionability, fail closed, do not fabricate precision) and
  features 011 and 013, not escalated; Derived Decisions record why.
- Attribute names such as `upcoming_reservations` and
  `reservation_status` are named because they are the user-visible
  contract being protected, not as implementation guidance.
- Time-driven republication between refreshes is explicitly out of
  scope.
- The spec amends feature 013's unverified-zone expiry margin (R4
  decision 5) and the priority notes of feature 011 FR-010, feature 013
  FR-004c and feature 013 R4 decision 9 only as recorded in Derived
  Decisions; the history window margin and priority among eligible
  candidates are unchanged.
