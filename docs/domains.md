# Artha Domains

[`config/domain_registry.yaml`](../config/domain_registry.yaml) is the source of
truth for Domain IDs, State Files, prompts and handlers. Use `domains` in chat
to see which routes are available in your setup. Registration does not enable a
route. Work Domains use a separate command surface; see [Work OS](work-os.md).

## Domain Catalog

| Domain ID | State File | Prompt or handler | Description |
|---|---|---|---|
| `boundary` | `state/boundary.md` | `prompts/boundary.md` | Work/life separation, contact filtering, noise reduction rules |
| `business` | `state/business.md.age` | `prompts/business.md` | Invoices, clients, quarterly taxes, expenses |
| `calendar` | `state/calendar.md` | `prompts/calendar.md` | Synthesized calendar context across all data sources |
| `capital` | `state/finance_forecast.md` | Held | 90-day cash-flow projection, liquidity alerts, sweep proposals with amount-confirm gate |
| `career_search` | `state/career_search.md.age` | `prompts/career_search.md` | Structured job evaluation, ATS-optimized CV generation, application pipeline tracking — active during campaign only |
| `caregiving` | `state/caregiving.md.age` | `prompts/caregiving.md` | Care recipient health, facility communications, coordination |
| `comms` | `state/comms.md` | `prompts/comms.md` | Communication patterns, pending replies, action items from email |
| `community` | `state/community.md` | `prompts/community.md` | Donations, volunteer hours, community organizations |
| `decisions` | `state/decisions.md` | `decisions` | Active decision log, scenario analysis |
| `digital` | `state/digital.md` | `prompts/digital.md` | Subscriptions, accounts, passwords hygiene, digital estate |
| `employment` | `state/employment.md.age` | `prompts/employment.md` | Payroll, HR, benefits, performance reviews |
| `estate` | `state/estate.md.age` | `prompts/estate.md` | Wills, beneficiaries, account inventory for estate planning |
| `finance` | `state/finance.md.age` | `prompts/finance.md` | Accounts, balances, taxes, insurance claim tracking |
| `goals` | `state/goals.md` | `prompts/goals.md` | Goal sprints, milestones, habit tracking, OKR-style structure |
| `health` | `state/health.md.age` | `prompts/health.md` | Medical records, prescriptions, appointments, insurance |
| `home` | `state/home.md` | `prompts/home.md` | Maintenance schedule, utilities, appliances, vendors |
| `immigration` | `state/immigration.md.age` | `prompts/immigration.md` | Visa status, case numbers, deadlines, document expiry |
| `inbox` | `state/inbox.md` | `inbox` | Quick-capture notes, reminders, and fleeting ideas added via /remember |
| `insurance` | `state/insurance.md.age` | `prompts/insurance.md` | Policy numbers, coverage, premiums, claim history |
| `kids` | `state/kids.md.age` | `prompts/kids.md` | School calendar, assignments, activities, milestones |
| `learning` | `state/learning.md` | `prompts/learning.md` | Courses, reading list, certifications, skill goals |
| `logistics` | `state/logistics.md` | Held | Appliance warranties, subscription renewals, receipt tracking, procurement shopping list |
| `pets` | `state/pets.md` | `prompts/pets.md` | Pet health, vaccinations, medications, vet appointments |
| `readiness` | `state/readiness.md` | Held | Cognitive readiness index from biometric pre-computation; calendar restructuring proposals |
| `relationships` | `state/relationships.md` | `prompts/social.md` | Legacy entry. Relationship health tracker — contact cadence, stale connections, nurturing |
| `shopping` | `state/shopping.md` | `prompts/shopping.md` | Wishlist, pending orders, price alerts, household supplies |
| `social` | `state/social.md` | `prompts/social.md` | Legacy entry. Relationships, occasions, gift ideas, reconnect intelligence |
| `travel` | `state/travel.md` | `prompts/travel.md` | Upcoming trips, bookings, loyalty programs, passport/visa requirements |
| `tribe` | `state/social.md` | Held | Relationship decay scoring, reconnect rankings, outreach draft staging |
| `vehicle` | `state/vehicle.md.age` | `prompts/vehicle.md` | Registration, insurance, maintenance schedule, fuel records |
| `wellness` | `state/wellness.md` | `prompts/wellness.md` | Legacy entry. Activity, sleep, nutrition, wearable data |
| `work-boundary` | `state/work/work-boundary.md` | `prompts/work-boundary.md` | After-hours creep detection, focus erosion tracking, meeting overload, work-life balance scoring |
| `work-calendar` | `state/work/work-calendar.md` | `prompts/work-calendar.md` | Enterprise calendar events, meetings, collaboration calls, scheduling conflicts |
| `work-career` | `state/work/work-career.md.age` | `prompts/work-career.md` | Continuous evidence capture for review cycles, accomplishment memory, impact tracking. Cross-references work-accomplishments.md ledger for exhaustive chronological evidence. |
| `work-comms` | `state/work/work-comms.md` | `prompts/work-comms.md` | Work email triage, collaboration messages needing response |
| `work-decisions` | `state/work/work-decisions.md` | Work command | Decision records used by Work memos and meeting preparation |
| `work-incidents` | `state/work/work-incidents.md` | Work command | Incident tracking — active incidents, severity trends, MTTR, recurring monitors. Data from configured analytics queries. |
| `work-notes` | `state/work/work-notes.md` | `prompts/work-notes.md` | Recently edited documents, collaborative pages, and shared artifacts |
| `work-open-items` | `state/work/work-open-items.md` | Work command | Open Work asks and action items used by meeting preparation |
| `work-org-calendar` | `state/work/work-org-calendar.md` | Work command | Org-level milestone dates — review deadlines, review season, fiscal year close, headcount planning, promo nomination windows. 30-day lookahead alerts surfaced in /work briefing. |
| `work-people` | `state/work/work-people.md` | `prompts/work-people.md` | Meeting prep context: org chart, roles, collaboration history |
| `work-performance` | `state/work/work-performance.md` | `prompts/work-performance.md` | Review goals, manager 1:1 pivot tracking, commitment ledger, stakeholder influence map, narrative assembly. Consumes work-accomplishments.md ledger for review evidence assembly. |
| `work-products` | `state/work/work-products.md` | `prompts/work-products.md` | Durable product/technology knowledge base — architecture, components, dependencies, team ownership. Survives project completion. Index + per-product deep files. |
| `work-project-journeys` | `state/work/work-project-journeys.md` | Work command | Long-running program timelines with milestone evidence, scope arcs, and project-tracker/incident/document provenance. Canonical source for /work promo-case and review narrative. |
| `work-projects` | `state/work/work-projects.md` | `prompts/work-projects.md` | Project-tracker work items, sprint status, blockers |
| `work-sources` | `state/work/work-sources.md` | `prompts/work-sources.md` | Curated registry of dashboard links, analytics queries, reports, and data portals |
| `work-summary` | `state/work/work-summary.md` | Work command | Fast-access Work briefing summary and freshness |

## Domain State File Format

Each state file is a Markdown document with a YAML frontmatter block:

```markdown
---
domain: <name>
last_updated: YYYY-MM-DD
updated_by: artha-catchup | user_interview | bootstrap
schema_version: "1.0"
---

## Summary
[One-paragraph current status]

## Key Data
[Domain-specific structured data]

## Action Items
- [ ] ...

## Alerts
[Any time-sensitive items]
```

### Population Status

The `updated_by` frontmatter field indicates how the file was last populated:

| Value | Meaning |
|-------|---------|
| `bootstrap` | Placeholder data — not yet populated with real data |
| `user_interview` | Populated via `/bootstrap <domain>` interview |
| `artha-catchup` | Updated by automated email/calendar extraction |

Files with `updated_by: bootstrap` are shown with a ⚠ indicator in the dashboard.

## Domain Priority

Domains are ranked by urgency × importance for the catch-up briefing:

1. **P0 — Life-impacting deadlines**: estate, insurance, immigration (if applicable)
2. **P1 — Financial health**: finance, vehicle (registration/insurance)
3. **P2 — Family logistics**: kids, health, home
4. **P3 — Planning & enrichment**: travel, social, learning, goals
5. **P4 — Background maintenance**: digital, shopping, boundary, comms, calendar

See the registry entry and its prompt or handler for the Domain's alert thresholds.
