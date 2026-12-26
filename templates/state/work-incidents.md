---
schema_version: "1.0"
domain: work-incidents
last_updated: ""
work_os: true
generated_by: work_domain_writers
encrypted: false
active_count: 0
sev_summary: {}
---

# Work Incidents — Incident Tracker

*Active and recent incidents from the incident system via configured queries.
Updated on `/work refresh` when query access is available.*

## Active Incidents (Sev 0–2)

| ID | Severity | Title | Age | Owning Team | Region | Link |
|----|----------|-------|-----|-------------|--------|------|

<!-- Populated by write_incidents_state() from the active-incidents query -->

## Incident Summary (90-day)

| Metric | Value | Source |
|--------|-------|--------|
| Total incidents (90d) | — | [query] |
| Sev 0 count | — | [query] |
| Sev 1 count | — | [query] |
| Sev 2 count | — | [query] |
| MTTR Sev 1 | — | [query] |
| MTTR Sev 2 | — | [query] |
| Top recurring monitor | — | [query] |

## Incident Trend

<!-- Weekly incident counts, rendered as sparkline or table -->

## Top Owning Teams (90-day)

| Team | Total | Sev 0-1 | Sev 2 | Avg Age (days) |
|------|-------|---------|-------|----------------|

<!-- From the owning-teams query -->
