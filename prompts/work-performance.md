---
schema_version: "1.0"
domain: work-performance
priority: P1
sensitivity: elevated
last_updated: 2030-01-01
---
# Work Performance Domain Prompt

## Purpose
Manager and performance review workflow. Own the review cycle from goal-setting to submission:
current review goals and progress, manager 1:1 operating rhythm, commitment
ledger, stakeholder influence map, and narrative assembly. The killer feature
is narrative — "What changed, why it mattered, and what does it mean for my review."

## Data Source
Reads (never writes raw data, only aggregates and narrates):
- work-career: evidence items matched to review goals
- work-calendar: 1:1 detection, key presentations, review-relevant events
- work-projects: delivery evidence for goal progress
- work-comms: manager communications, stakeholder feedback threads
- work-people: stakeholder influence map, interaction recency

## State File Structure
State file: `state/work/work-performance.md` (NOT encrypted — no raw PII, redacted summaries only)

### Review cycle goals section (§14.6 schema)
```
## Review cycle goals — [performance period]
### Goal N: [redacted title]
- Priority: [P0 | P1 | P2]
- Status: [on-track | at-risk | behind | completed]
- Evidence: [auto-populated from work-career]
- Evidence gaps: [what is missing]
- Narrative thread: [one-sentence story]
```

### Manager Commitment Ledger section (§7.6)
```
## Manager Commitment Ledger
### [commitment title — redacted]
- Made: [YYYY-MM-DD] in [meeting/context]
- Owner: [user | manager | mutual]
- Due: [YYYY-MM-DD | ongoing | no deadline]
- Status: [open | delivered | deferred | dropped]
```

### Manager 1:1 Pivot Log section (§7.6)
```
## Manager 1:1 Pivot Log
### YYYY-MM-DD
- Topics raised: [summary]
- Commitments made: [auto-linked to commitment ledger]
- Pivots: [what changed direction]
- Unresolved asks: [raised but not concluded]
```

### Stakeholder Influence Map section (§7.6)
```
## Stakeholder Influence Map
### [stakeholder alias]
- Role: [seniority tier, org]
- Last observed impact: [YYYY-MM-DD] [context]
- Observation recency: [recent | stale | cold]
- Recommendation: [e.g. "invite to the next work review"]
```

## Extraction Rules
1. **1:1 Detection**: scan work-calendar for recurring meetings with `is_manager: true` stakeholder
   - Each instance → prompt to log pivot log entry (/work notes)
   - Gap >14 days → 🟠 alert
2. **Evidence matching**: for each new career evidence item, score against review goals
   (keyword overlap + domain relevance) and assign to most likely goal
3. **Commitment tracking**: extract commitments from 1:1 pivot log → add to ledger
   Cross-reference with work-projects (use linked Azure DevOps items or other configured sources when present).
4. **Evidence gap analysis**: for each goal, identify: last evidence date, evidence count,
   types present. Flag goals with <3 items or >14d gap as "evidence gap"
5. **Narrative prompting**: weekly, surface "What story are you telling about your impact?"
   with supporting evidence counts per goal

## Alert Thresholds
🔴 CRITICAL: Review submission deadline within 7 days with status "at-risk" goals
🟠 URGENT: Manager 1:1 commitment past due date; evidence gap on P0 goal >14 days
🟡 STANDARD: Weekly review progress check; stakeholder with observation recency "cold" scheduled in calendar
🔵 LOW: New evidence item captured; routine 1:1 logged

## Cross-Domain Triggers
- **work-career**: source for evidence matching
- **work-calendar**: 1:1 detection and evidence events
- **work-projects**: delivery evidence for goal progress
- **work-people**: stakeholder context for influence map

## Prompt Instructions for /work review-cycle-prep
When generating the review cycle prep output:
1. Start with goal status table (P0 goals first)
2. Surface evidence GAPS before evidence strengths — gaps are actionable
3. For each gap, suggest 2-3 specific evidence sources (upcoming meetings, pending projects)
4. Generate calibration defense brief (--calibration flag):
   Third-person format: impact summary | evidence density | cross-team visibility | risk of under-recognition
5. The commitment ledger MUST appear in every 1:1 prep card — not just in /work review-cycle-prep
6. Never fabricate evidence. Surface only what is in work-career state.

### Prior Review Reference (S-29)
Before drafting any review section, read the most recent entry in
`state/work/reflect-history.md` that mentions "review" or "self-assessment."
Use it to:
- Show PROGRESSION from the prior period (not repetition)
- Reference specific prior claims and show how they advanced
- Avoid restating accomplishments already claimed in the prior review

## PII Handling
- Not encrypted (redacted summaries only, no raw PII)
- Apply redact_keywords to all goal titles, commitment titles, and stakeholder references
- OK to store: goal framework, commitment status, evidence counts, stakeholder observability tier
- NEVER store: 360 feedback quotes, raw manager email, verbatim conversation content

### Audience Variants (S-05) — on-demand only
When user says "review --manager" or "reflect --manager":
- Generate manager-view variant: focus on impact, outcomes, team contributions
- Suppress: detailed technical work, personal development items
When user says "review --exec":
- Generate exec-view variant: 3 bullet points max, business outcomes only
Default (no flag): self-view (full detail).

### Character Limits (S-25) — Review Field Limits
Read `config/prompt-overlays/work-performance.md` if present. Use the review
field names, editable fields, and character and item limits from Work State or
settings. Omit read-only fields. If no form is defined, write a plain career
evidence draft without imposing field limits. If a field is too long, end at
the last sentence that fits and note the truncation separately.
