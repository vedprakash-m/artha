# Work OS — User Guide

Work OS is the professional intelligence layer of Artha. It reads your calendar, work items, communications, and project state, then gives you structured briefings, meeting prep, and career evidence — all in under 2 seconds from cached state.

---

## What Work OS Is (and Isn't)

Work OS is **not a chatbot for your work email**. It is a structured daily briefing system for knowledge workers that:

- Fetches work data once (on `/work refresh`) and caches it in `state/work/` Markdown files
- Serves every subsequent command from cache in <2s
- Keeps work data 100% separate from personal Artha data (hard separation — no cross-contamination)
- Works entirely offline if you refresh beforehand

---

## Prerequisites

| Requirement | Why |
|-------------|-----|
| `work.enabled: true` in `user_profile.yaml` | Activates all Work OS domains |
| Azure DevOps (`ado_org_url`, `ado_project`, optional) | Work item queries |
| M365 / Graph access | Calendar, comms, people data |
| Configured work assistant or connectors (optional) | Use the providers available for your work, such as WorkIQ, Microsoft Graph, Azure DevOps, or an incident connector |

If `scripts/work_reader.py` is absent, Work is not included yet.

On macOS and Linux, you can read existing Work State with `work`, `work prep`,
`work sprint`, `work people`, and `work health`. The Work journal refuses to
replace or delete an existing enrolled State File on these systems. Run `work refresh`
(including the automatic refresh after Catch-up), reflection ingest or reconciliation,
and any `work remember`, `work sources add`, or bootstrap import that updates an
existing Work State File on Windows. Creating a new file is a separate operation;
a preview or a successful provider fetch does not mean an update was saved.

To check your setup:

```
/work health
```

---

## First-Time Setup

Run the guided bootstrap interview — it asks 12 questions covering your role, team, timezone, sprint cadence, ADO config, and privacy preferences:

```
/work bootstrap
```

From a terminal, run `python scripts/work_bootstrap.py --interactive` for the
same setup. Use `--dry-run` to see the question IDs or `--answers '{"org":"Example Corp","redact_keywords":[]}'`
to apply JSON answers without an interview.

Or if you have an existing Markdown file with structured work history:

```
/work bootstrap import path/to/file.md
```

Use `--dry-run` to preview what would be written without committing.

---

## The Daily Workflow

### Step 1 — Refresh (once per morning)

```
/work refresh
```

Fetches fresh data from configured providers, such as a work assistant, Microsoft Graph, Azure DevOps, an incident connector, or Kusto with a query runner and writes State Files through the Work journal. Configured Kusto queries can update metrics such as delivery velocity and incident counts in `program-structure.md`. Refresh duration varies by provider.

SharePoint notes sync is not part of `work refresh` or Personal `artha.py --sync`.
The old sync only invoked it when `sharepoint_docs` was enabled. For an explicitly
configured Work library, the separate entry point is `scripts/sharepoint_kb_sync.py`.

For local knowledge, set `private_overrides.work_knowledge_paths` in the user
profile to the installation-relative Work folders or files. Unlisted knowledge
stays Personal. Run `python scripts/kb_bootstrap.py --work` to index those sources
and Work State Files in the separate Work graph. Personal sync does not run this
command or migrate old rows. Preview legacy cleanup with
`python scripts/kb_bootstrap.py --clean-personal-graph` before deciding whether
to apply it. Cleanup preserves a pre-clean database copy with its original data,
retains rows whose source cannot be proven, and clears incremental cache entries
for sources it changed. `work refresh` can update the
Work graph from structured Work State Files without scanning the configured
local knowledge sources. Work health and Briefing quality use Work State Files
directly, so neither needs a populated graph.

> **Tip:** If you run `/catch-up` in the morning, Work OS refresh happens automatically as a post-catch-up stage — no need to run it separately.

### Step 2 — Morning Briefing

```
/work
```

Full work briefing: today's calendar with readiness scores, active sprint health, open items, comms signals, and career/org alerts. Footer shows data age and staleness warnings.

### Step 3 — Focus by Area

| Command | What it shows |
|---------|---------------|
| `/work pulse` | 30-second snapshot — meetings, comms, boundary, program health (risk posture + R/Y/G) |
| `/work sprint` | Delivery health, burndown, blockers |
| `/work prep` | Today's meetings with readiness scoring + program context |
| `/work comms` | Email/Teams signals, exec visibility |
| `/work people <name>` | Person lookup — org context, collaboration history; suggests checking the configured source when not found locally |
| `/work notes [meeting-id]` | Post-meeting captures, weekly summaries; meeting-id search; an authorized assistant or source connector can help when local notes are unavailable |
| `/work projects` | All active projects and their state |
| `/work sources` | Registered data sources |
| `/work docs` | Recent work artifacts |
| `/work graph` | Stakeholder influence map with trajectory icons |
| `/work scope` | Ownership areas and next actions |

---

## Meeting Intelligence

### Before a Meeting

```
/work prep
```

Shows today's meetings with a readiness score (0–100) based on: recurring meeting history, carry-forward items, attendee seniority, open action items, and high-stakes keywords. For program-related meetings, also injects program context: risk posture and relevant workstream metrics (red/green).

### During a Meeting (Live Assist)

```
/work live <meeting-id>
```

Surfaces attendee context, open decisions, carry-forward items, and project context for the named meeting.

### After a Meeting

```
/work notes <meeting-id>
```

Captures decisions (D-NNN IDs), action items (OI-NNN IDs), and notes. Appends atomically to `state/work/work-notes.md` through the Work journal. Supports meeting-id search to filter entries. If no local notes are found and WorkIQ is available, it can help locate a transcript.

For quick capture without structure:

```
/work remember <text>
```

---

## Career & Performance

### Performance Review Prep

```
/work review-cycle-prep
```

Assembles evidence for your review cycle: matched milestones, scope expansion, visibility events, manager feedback, evidence gaps, and quantitative evidence from configured sources when available.

```
/work review-cycle-prep --calibration
```

Generates a third-person performance review brief for a manager or review panel: talking points, an impact table, and gaps to address. Use the same evidence standard for safety or care quality in nursing, learning outcomes in teaching, delivery or reliability in engineering, and accuracy or controls in accounting. Use only aggregate or redacted evidence.

Kusto program metrics are optional. Set `private_overrides.work_kusto_query_metrics` to map your query IDs to metric formats (`fleet_size`, `velocity`, `throughput`, or `incidents`). An empty map leaves program metrics unchanged and reports that no mapping is configured.

### Promotion Readiness

```
/work promo-case
```

Analyzes your project journeys for scope arc, evidence density, and visibility events. Outputs a promotion readiness score with gap analysis.

```
/work promo-case --narrative
```

Generates a full promotion narrative Markdown draft ready for submission.

### Project Journey Timeline

```
/work journey [project-name]
```

Shows milestone timeline with ADO/incident/doc provenance — the base layer for promo-case and review evidence.

---

## Decision Support

```
/work decide <context>
```

Surfaces related past decisions, project context, and a 6-question decision frame. Allocates a D-NNN ID and logs a skeleton entry to `state/work/work-decisions.md`.

---

## Status Memos & Content

### Weekly Status Memo

```
/work memo --weekly
```

Auto-drafts a weekly status memo from sprint data, decisions, and delivery notes via the Narrative Engine.

### Custom Memo

```
/work memo
```

Interactive Narrative Engine — choose template: `weekly_memo`, `talking_points`, `boundary_report`, `review_summary`, `escalation`, `decision`.

### Team Newsletter

```
/work newsletter [period]
```

Drafts a team newsletter from sprint, decision, and career data. When `program-structure.md` has metrics from configured sources, includes a **Program Health** section with risk posture, per-workstream status, and the top metrics at risk.

### Leadership Deck

```
/work deck [topic]
```

Scaffolds a leadership deck outline for the given topic. The executive summary includes program risk posture and signal counts when available. Data & Metrics shows per-workstream status with top metrics. Risks surfaces the top metrics at risk from the program structure.

---

## Work-Life Boundary

```
/work boundary
```

Surfaces boundary violations: after-hours meeting patterns, weekend pings, meeting load vs. focus block ratio, and policy compliance status.

---

## Absence Recovery

```
/work return [window]
```

Catch-up after PTO or travel. Summarizes what changed while you were away across all domains. Window examples: `3d`, `1w`, `2w`.

---

## Data Sources

### View Registered Sources

```
/work sources
```

### Add a New Source

```
/work sources add <url> [context]
```

Registers a new data source (document, dashboard, runbook) in `state/work/work-sources.md` for use in briefings and evidence assembly.

---

## 11 Work OS Domains

Each domain has a state file in `state/work/` that is updated on refresh:

| Domain | State File | What It Tracks |
|--------|-----------|----------------|
| `work-calendar` | work-calendar.md | Today/week meetings, readiness, carry-forward |
| `work-comms` | work-comms.md | Email/Teams signals, exec engagement, unread count |
| `work-projects` | work-projects.md | All active projects, status, blockers |
| `work-people` | work-people.md | Collaboration graph, stakeholder seniority, visibility events |
| `work-notes` | work-notes.md | Post-meeting notes, decisions (D-NNN), action items (OI-NNN) |
| `work-boundary` | work-boundary.md | Meeting load, hours, after-hours patterns |
| `work-career` | work-career.md | Role alignment, scope arc, career velocity |
| `work-performance` | work-performance.md | Sprint metrics, delivery score, goals progress |
| `work-sources` | work-sources.md | Registered data source registry |
| `work-project-journeys` | work-project-journeys.md | Long-running program timelines with milestone provenance |
| `work-org-calendar` | work-org-calendar.md | Org dates: review deadlines, fiscal events, review season |
| `work-scope` | work-scope.md | Ownership areas, priority tiers, co-owners, next actions per area |
| Weekly priorities | the weekly priorities file in `state/work/` | Weekly priorities, draft history, style patterns |
| `program-structure` | program-structure.md | program metrics and signal summary — Kusto-validated |
| `golden-queries` | golden-queries.md | configured Kusto queries for program metrics — schema-validated KQL |

---

## Agent Tiers

Work OS ships two agent definitions for use with an agent runner CLI:

| Tier | File | Best For |
|------|------|----------|
| `artha-work` | `config/agents/artha-work.md` | Any M365 user (Graph baseline) |
| `artha-work-enterprise` | `config/agents/artha-work-enterprise.md` | M365 + Azure DevOps |

The tier is selected based on your `user_profile.yaml` provider config.

---

## Privacy & Separation

- Work state files live in `state/work/` — **never mixed** with personal state
- Write Work State only through the journaled Work scripts, never through file tools
- `user_profile.yaml` is gitignored — your org, team, and ADO config never reach GitHub
- Cross-surface bridge artifacts (`work_load_pulse.json`, `work_context.json`) carry **only aggregate numeric metrics** — no strings, names, or content cross the boundary
- `privacy.redact_keywords` in `user_profile.yaml` controls keyword redaction for Work writes
- Before each launch, the background agent gets read and write denies for every
  existing entry directly under `state/` except `state/work/`, including
  extensionless files and the contents of subdirectories. Briefings, summaries,
  backups, the user profile, and the inbox are also denied. Relative deny rules
  match trailing path components. Conflict-copy names use segment wildcards;
  links are denied by name without following them. On Windows, rules can be
  grouped by prefix without matching the top-level `state/work/` directory.
  Launch is refused if an inventory rule would match `work`, State cannot be
  listed, or the command exceeds 8,000 characters for a batch launcher or
  32,000 for another Windows launcher. These permissions reflect the launch-time
  inventory; they do not cover new entries created after it or provide a
  filesystem sandbox. The post-run audit checks certain writes, not reads.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| "State file is stale" warning | Run `/work refresh` |
| Missing domain data | Check `/work health` → "Provider coverage" |
| ADO queries return nothing | Verify `ado_org_url`, `ado_project`, `ado_area_path` in `user_profile.yaml` |
| Agent runner not found | Install the agent runner CLI; Work OS falls back to direct providers automatically |
| Bootstrap not completing | Run `/work bootstrap` interactively; use `--dry-run` to debug |

For detailed connector diagnostics: see [docs/connectors.md](connectors.md).

---

## Quick-Reference Command Card

```
/work                    Morning briefing
/work pulse              30-second snapshot
/work refresh            Fetch fresh data (required daily)
/work prep               Today's meetings with readiness score
/work notes <id>         Post-meeting capture
/work remember <text>    Quick micro-capture
/work sprint             Sprint & delivery health
/work people <name>      Person context lookup
/work review-cycle-prep Review cycle evidence assembly
/work promo-case         Promotion readiness report
/work promo-case --narrative  Full promo narrative draft
/work decide <context>   Structured decision support
/work memo --weekly      Auto-draft weekly status
/work weekly-priorities  Weekly team priorities
/work scope              Ownership areas & next actions
/work return [Nd]        Absence recovery catch-up
/work health             System & connector health check
/work bootstrap          Guided first-time setup
```
