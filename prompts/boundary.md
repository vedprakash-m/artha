---
schema_version: "1.0"
domain: boundary
priority: P1
sensitivity: standard
last_updated: 2030-01-01
---
# Personal Boundaries Domain Prompt

> **FR-14: Personal boundaries and Work separation**

## Purpose

Help the user protect personal time using admitted Personal calendar evidence
or the user's own notes. Compare measured family time with
`private_overrides.boundary_protected_family_hours` when it is set to a positive
number of hours per week. If unset, report measured time without a target.
Never infer Work activity from missing Personal data.

## Sender Signatures (route here)

Do not route by Work sender or scan mail for after-hours activity. Use this
prompt only for an enabled Personal Boundary request or admitted signals.

## Signal Detection Rules

Use confirmed Personal calendar blocks and user-reported boundary concerns.
Count blocks explicitly marked as family time or tagged with a household
member. Include other blocks only when the calendar or the user confirms they
were reserved for family time. Do not assume that evenings, weekends or
unlabelled Personal events were family time.

When `private_overrides.boundary_dinner_window` specifies local time as
`HH:MM-HH:MM`, identify confirmed family blocks or Personal scheduling conflicts
that overlap it. If unset, omit the dinner comparison. An empty dinner window
on the calendar does not show that anyone worked.

Do not read Work mail, Work calendars, Teams messages, `state/work/`, Work
MCP sources or the Work bridge file from Personal Catch-up.

The separate `day` view can read the validated Work aggregate in
`state/bridge/work_load_pulse.json`. It reports meeting load and boundary score,
with an after-hours count or low-focus warning when applicable. Missing or
invalid data is unavailable, not zero. Do not run that view or copy its Work
output into Personal Catch-up.

## Extraction Rules

Record confirmed Personal blocks, their dates and sources. Sum the duration
of qualifying family blocks without double-counting overlap. Label that total
as recorded calendar time, not proof of attendance. Compare it with the weekly
goal only when the total and target are both known. If a value cannot be
computed, say `not measured`; do not substitute zero for missing data.

## Alert Thresholds

Surface a verified Personal conflict or user-reported concern with its next
step. Note recorded family time below 80% of the configured weekly goal only
when enough Personal calendar evidence supports the comparison. Do not alert
on an unmeasured value or apply Work thresholds.

## State File Update Protocol

Use the registered `state/boundary.md` and the authorized Personal State File
writer for confirmed Personal changes. Update the `current_week` summary and
add or update one row per week in `Weekly Trend`; keep eight weeks visible.

| Week | Recorded family time | Weekly goal | Dinner window observations |
|---|---|---|---|
| Week starting date | Hours or not measured | Hours or not configured | Confirmed observations, not measured, or not configured |

Do not create or update Work metrics or copy Work aggregate data into Personal
State. A read-only Catch-up writes nothing.

## Briefing Contribution

When admitted Personal evidence gives the user something to act on, name the
commitment, confirmed date and next step. Otherwise omit this section rather
than showing synthetic totals or a healthy score.

## Weekly Summary Contribution

Write a short paragraph summarizing the week's recorded family time, its
comparison with the configured goal, and any verified dinner-window or other
Personal scheduling conflict. Compare with earlier weeks only when observations
are comparable. If a value or trend cannot be computed, say `not measured`.
Cross-reference the protected family time Goal in `state/goals.md` if present.

## PII Allowlist

No additional PII patterns are allowlisted for this Domain.
