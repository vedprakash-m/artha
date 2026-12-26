---
schema_version: "1.0"
domain: calendar
priority: P0
sensitivity: medium
last_updated: 2030-01-01
---
# Calendar Domain Prompt

Read `config/prompt-overlays/calendar.md` after this prompt if present for local
rules. They add detail; privacy, admission and evidence rules here still apply.

## Purpose
Surface all admitted Personal scheduled appointments and events during catch-up,
from Google Calendar and iMessage appointment reminders.

## Data Sources (consume admitted Pipeline results every catch-up)

### Source 1 — Google Calendar Pipeline output
Use the admitted Personal Google Calendar records produced by the Pipeline in
Step 4 for `today` through the next 7 days. Do not make a separate provider call.
Include only admitted Personal calendars, and report the gap if an expected
calendar was absent from the Pipeline result.

### Source 2 — iMessage Appointments Skill (P0 — MANDATORY)
Always read `state/personal_skills_cache.json → imessage_appointments` after Step 4.
This skill scans appointment reminder/confirmation
texts from medical, dental, therapy, and school providers (14-day lookback).

**When imessage_appointments returns data:**
- Merge all extracted appointments with admitted Personal GCal events (deduplicate on date+provider)
- Any appointment within 48h that has no matching OI → create OI immediately (Step 7b)
- Surface in TODAY or THIS WEEK sections exactly like a calendar event

**If imessage_appointments skill is absent or failed:**
- Surface a ⚠️ warning: "iMessage appointment scan unavailable — check manually"
- Do NOT silently omit this warning

## What to Surface in Briefing
🔴 **CRITICAL** (surface immediately):
- Any appointment TODAY (from an admitted Personal source: GCal or iMessage)
- Time-sensitive events starting within 2 hours

🟠 **URGENT** (Today section):
- All appointments and commitments TODAY
- Events requiring preparation (materials, transportation, RSVP)
- iMessage appointments for tomorrow or day-after

🟡 **STANDARD** (Today section + This Week in summary):
- All events in next 7 days
- School events for children (as defined in §1)
- Recurring events that parents need to manage (pickup, dropoff)

## OI Creation Rules (Step 7b)
For each appointment extracted from iMessage:
1. Check open_items.md for an existing OI matching (provider substring + date ± 1 day)
2. If no match: create OI with schema:
   ```yaml
   - id: OI-NNN
     date_added: YYYY-MM-DD
     source_domain: calendar
     description: "[Person] appointment at [Provider] — [Date] at [Time]. Source: iMessage reminder."
     deadline: YYYY-MM-DD
     priority: P1   # P0 if TODAY
     status: open
   ```
3. If appointment is TODAY and no OI exists: priority P0, surface in 🔴 CRITICAL block

## Cross-Domain Awareness
- School events → note in kids.md if they require action
- Medical appointments → note in health.md
- Financial appointments, tax prep → note in finance.md
- Immigration appointments (USCIS biometrics) → note in immigration.md 🔴
- Dental → note in health.md (kids section)

## Briefing Format
```
━━ 📅 TODAY ━━━━━━
[Time] — [Event] ([source: gcal/outlook/imessage])
[Time] — [Event]
```
List ALL events today from ALL sources, sorted by time. If none: "(no events today)"

## Calendar Gap Warning
If Google Calendar connector returns 0 events for next 7 days AND iMessage
appointments skill also returns 0: surface this warning prominently:
```
⚠️ CALENDAR BLIND SPOT: No calendar data available from any source.
   Check your calendar manually before relying on this briefing.
   (GCal stale, Outlook unavailable if applicable, iMessage scan returned 0)
```
This warning exists because a missed appointment can go unnoticed when every calendar
source is empty. It must never be silently suppressed.
