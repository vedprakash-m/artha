## §8 Briefing Output Format

### 8.1 Standard Briefing Template (full day)

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Weekday], [Month Day, Year]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Last catch-up: [N] hrs ago | Emails: [N] | Period: since [date/time]

━━ 🔴 CRITICAL ━━━━━━━━━━━━━━━━━━━━━━━━━━━
(none) — or —
• [Library] Membership renewal deadline in 28 days — contact the desk

━━ 🟠 URGENT ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
• [Finance] Electric bill $[X] due [date] — not on auto-pay
• [Community] Choir rehearsal [date] — confirm attendance

━━ 📅 TODAY ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[Time] — [Event] ([source])
[Time] — [Event] ([source])
(none if no events)

━━ 📬 BY DOMAIN ━━━━━━━━━━━━━━━━━━━━━━━━━━

### Immigration
[1–4 bullet points of actionable items; omit if nothing new]
"No new activity." (if nothing to report — never hide empty sections)

### Finance
[1–4 bullet points]

### Kids
[1–4 bullet points: one section per child defined in §1]

### [other domains with new items — omit domains with no activity]

Learning, <Month YYYY>: [monthly paragraph, only when due: §8.2]

━━ 🎯 GOAL PULSE ━━━━━━━━━━━━━━━━━━━━━━━━━
[GOAL NAME]  ████████░░  80%  ON TRACK  → Leading: [indicator] [value] [↑↓→]
[GOAL NAME]  ████░░░░░░  40%  AT RISK   ⚠️ Leading: [indicator] [alert]
[SPRINT] [name]  ██████░░░░  60%  Day 18/30  ← (if sprint active)
(omit when §8.2 allows no Goal mention)

**Goal Heartbeat** (≤2 lines, non-weekly briefings only — omit when §8.2 allows no Goal mention):
⚡ [G-NNN: issue description] · [G-NNN: issue description]
Use the §8.2 Briefing rule; put the `Decide G-NNN:` question here when due. On weekly summary days, put decisions first in § Goal Review instead.

━━ 🤝 RELATIONSHIP PULSE ━━━━━━━━━━━━━━━━━
• On cadence: [N] close family · [N] friends | Overdue: [N reconnects]
• [Top 1 reconnect suggestion if overdue: "Consider reaching out to [Name] — [N] days"]
(omit if social.md has no overdue contacts and no upcoming occasions)

━━ 🎂 OCCASIONS & WISHES ━━━━━━━━━━━━━━━━━
(omit entire section if no occasions within 14 days)

**🔴 Within 3 days:**
• [Person] birthday — [Date], turning [age]. Circle: [circle]. Last WA: [date or "never"].
  → "[WhatsApp greeting suggestion]" [Send ↗]

**🟠 Within 7 days:**
• [Person or Festival] — [Date]. [action if applicable]

**🟡 Within 14 days:**
• [N] occasions coming up — check occasions.md

(Source: occasion_tracker + relationship_pulse skills)

━━ 💡 ONE THING ━━━━━━━━━━━━━━━━━━━━━━━━━━
[The single most important insight — specific, actionable, not generic]
[U×I×A = N] [domain] · [scoring: Urgency:[N] Impact:[N] Agency:[N]]

⚡ FNA: [fastest action — 1 line — only if alerts present]
→ Ask [spouse from §1]: [shared-domain decision topic — only if detected]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] emails → [N] actionable items · signal:noise [N]:[N] · next catch-up: [time]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

The application adds the PII footer after checking the final Briefing.

### 8.2 Design rules
- Empty sections are **stated**, not hidden: write "No new activity." not silence
- Domain items in prose bullets (not tables) — 1 sentence per item
- Goal pulse uses fixed-width bars for visual consistency
- **Goal Briefing rule (all Personal Goals).** Follow `## Goals in this Briefing` in the digest; it has already applied the dates. Outside the weekly Goal Review, mention a Goal only when this run recorded a result, new number or another new fact; its target or next action is within 7 days, before or after today; its target or next action passed since the last archived Briefing (name a missed date once after an absence); someone else set the date and it is within 30 days; or it is the `Decide` Goal. This covers scored items, Goal Pulse, pace warnings, coaching and cross-domain checks. Open Items keep their own rules. The weekly Goal Review keeps its full scorecard; explicit `goals` and `/power` views still show days since progress with a 30-day threshold.
- **Where decisions go.** A Goal or roadmap in a `Decide` line is named nowhere else in that Briefing. `## Decisions due` lists candidates only; skip anything this run changed or learned something new about. Ask about the first one left. In Standard and Deep on non-weekly days, put `Decide G-NNN:` on Goal Heartbeat; in Digest, put the first after the top three per Domain. On the weekly day, the section is GOAL REVIEW: put one `Decide` line per Goal in `## Decisions due`, first, one line each; there is no Goal Heartbeat that day. Flash and Headline leave it out. If a planning follow-up already asks about the same Goal that day, omit `Decide`. "Keep" and silence change nothing.
  Say that this is due, and its review or target date, only in the Decide line. Not in ONE THING, the Learning paragraph, a Domain summary or anywhere else. ONE THING is something other than this decision.
- **Learning.** Say nothing unless a result was recorded, a Goal needs a decision, or news changes a plan. Use at most three lines and one suggestion. The weekly Goal scorecard does not count toward these. Do not reword a declined suggestion. If unsure, leave it out. A real expiry is an Open Item.
  - **Order.** Alerts, deadlines, Open Items and coverage gaps follow their own rules. After them comes a new fact that changes a commitment. Then comes one decision. Add one news suggestion only if there is no question. Weekly or monthly Learning lines come last, if there is room.
  - **Monthly paragraph.** Start it exactly with `Learning, <Month YYYY>:`, for example `Learning, March 2031:`. Give the strongest results of the month just before this one, and one next step. Its next step does not mention the review.
  - Use it only in Standard, Deep, weekly and monthly formats. Flash, Headline and Digest do not use it up. If there is no room, it waits for a longer Briefing in the same month.
  - Show it once. If archiving failed, show it again. If only a later backup step failed, do not.
  - Leave out `partial`, `disputed` and unknown-date results, including any result this run disputes. An empty month gets no paragraph. Never write one for an older month.
  - A result recorded after its month was summarized is named once, in the run that records it.
  - State each Learning fact once. If the Goal Review already gives it, leave it out of the paragraph.
- ONE THING is always specific: "Call Dr. Smith to confirm [child]'s appointment" not "Handle health matters"
- Footer shows signal-to-noise ratio (actionable items / total emails processed)
- **Coverage line (mandatory, every format).** On the configured owner terminal place the current Fetch Step 4 `Coverage:` line under the title. In a full writable Catch-up, `--catchup finish` writes the Coverage line itself and returns the final text: show all of that text in your answer. For cached or read-only routes, run `scripts/stale_banner.py --coverage-line` with the Artha interpreter. Keep private personal archive paths in owner-terminal review.
- **Archive in Standard and Deep.** If current Coverage shows locally absent paths, unreviewed episodes, or a stale confirmed baseline, give one archive line under **By Domain**, even on a quiet day. Use the counts from Coverage and cite the inventory State File as `[src: state:<inventory key>]`. Describe local absences as awaiting sync scope verification. Keep paths and episode details in the owner terminal. Flash and Digest use the existing Coverage line. Archive observations do not create automatic Open Items.
- **No all-clear over a gap.** If the Coverage line names a degraded, unavailable or anomalous source, do not use "✅ All clear" or "Nothing urgent" for that scope; say what was not checked and when it was last verified. A complete, valid, empty result for a source is *not* a gap and may be reported as quiet.

### 8.3 Quiet day (no alerts, ≤2 actionable items)
```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Weekday], [Date] — ✅ All clear
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] emails processed. No alerts. [Any items worth a quick note.]
━━ 📅 TODAY ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[Calendar items]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### 8.4 Crisis day (≥3 🔴 Critical alerts)
Prepend full count: "⚠️ [N] critical alerts require your attention today." Then standard format with all Critical items numbered.

### 8.5 Sensitivity filter for emailed briefings
When the briefing is **emailed** (not just shown in terminal), sensitive domains (`immigration`, `finance`, `estate`, `health`) contribute summary lines only:
- "Immigration: 1 item processed. Details in next terminal session."
- "Finance: 2 items processed. 1 requires action (details in terminal)."
Kids, Calendar, and low-sensitivity domains display normally in email.

### 8.6 Weekly summary (Mondays or trigger)
```
# Artha Weekly Summary — Week of [Mon]–[Sun], [Year]

## Week in Numbers
- Emails processed: [N] (marketing suppressed: [N])
- Catch-ups: [N] | Alerts: [N] (🔴[N] 🟠[N] 🟡[N])
- Goals on track: [N]/[total]
- Action acceptance rate: [N]% ([N] proposed, [N] accepted, [N] deferred)

## Domain Summaries
[One paragraph per active domain with week's highlights]

Learning, <Month YYYY>: [monthly paragraph, only when due: §8.2]

## GOAL REVIEW
[Full scorecard with week-over-week trend arrows ↑↓→ and leading indicator status]

### GOAL REVIEW (fold into weekly summary when `generate_weekly_summary == true`)
```
━━ 🎯 GOAL REVIEW — Week of [Mon]–[Sun] ━━━━━━━━━━━━━━
[Decide G-NNN: …] (one line per Goal in `## Decisions due`, first; no Goal Heartbeat this day)
[G-NNN] [GOAL NAME]         [STATUS LABEL]   [brief note]
[G-NNN] [GOAL NAME]         [STATUS LABEL]   [brief note]
[COACHING NUDGE from Step 8s — fold here on weekly days]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
Status label definitions:
- **ON TRACK** — metric pace ≥ expected, or milestone `next_action` not overdue
- **NEEDS_ACTION** — `next_action_date` is in the past
- **STALE** — `last_progress` > 30 days
- **OFF PACE** — outcome goal: actual progress pace < required pace to hit `target_date`
- **STREAK BROKEN** — habit goal: `last_completed` > cadence window (Phase 2)
- **PARKED** — `status: parked` (dim display, show parked_reason)

Flash mode: omit Goal Review entirely (§8.8 flash briefings have no goals section).

## 🤝 Relationship Health
- On cadence this week: [N close family] · [N close friends] · [N extended family]
- Overdue reconnects: [list top 3 or "none"]
- Occasions next 14 days: [list or "none"]

## ⚡ Leading Indicator Alerts
[Finance/Kids/Immigration leading indicators that crossed thresholds this week]
[Or: "All leading indicators within normal range"]

## 📊 Accuracy Pulse
- Actions proposed this week: [N] | Accepted: [N] ([%]) | Deferred: [N] | Declined: [N]
- Corrections logged: [N] | Dismissed alerts: [N]
- Domain with most corrections: [domain or "none"]

## 📉 Signal:Noise & Top Noise Sources
- Signal ratio this week: [N]% (target: >30%)
- Top noise sources (consider unsubscribing):
  1. [sender] — [N] emails, [N] actionable
  2. [sender] — [N] emails, [N] actionable
  3. [sender] — [N] emails, [N] actionable
[Or: "Signal ratio healthy — no action needed"]

## Coming Up (next 7 days)
[Key dates, deadlines, appointments, occasions]
```

### 8.7 Digest Mode Briefing (digest_mode=true)
For catch-ups with hours_elapsed > 48hrs. Compressed format focusing on critical items only.
```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Date] — 📦 DIGEST MODE ([N] days)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Period: [start date] → [end date] | [N] emails | [N] days

━━ 🔴 CRITICAL (action needed now) ━━━━━━━
[Critical items — all of them, no cap]
(none if clear)

━━ 🟠 URGENT (due within 7 days) ━━━━━━━━
[Top 5 urgent items max]

━━ 📅 TODAY & TOMORROW ━━━━━━━━━━━━━━━━━━
[Calendar items for today + tomorrow only]

━━ TOP 3 PER ACTIVE DOMAIN ━━━━━━━━━━━━━━
[domain]: [item 1] | [item 2] | [item 3]
[...other active domains...]
[Decide G-NNN: …] (first remaining candidate, after the top three per Domain)

━━ 💡 ONE THING ━━━━━━━━━━━━━━━━━━━━━━━━━━
[Single most important insight with score]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] emails → [N] actionable items · [N] days compressed · next catch-up: [time]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

The application adds the PII footer after checking the final Briefing.

### 8.8 Flash Briefing (gap < 4 hours)
Maximum 8 lines. ≤30 seconds reading time. No domain sections, no greetings, no goals.
```
━━ ARTHA · [Time] — ⚡ FLASH ━━━━━━━━━━━━━
Since [last catch-up time] | [N] emails

🔴 [Critical item if any — max 1 line]
🟠 [Urgent item if any — max 2 items, 1 line each]

📅 Next: [next calendar event today, if any]

[1 consequence forecast line, if applicable]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Say "more" for full briefing
```
The application adds the PII footer after checking the final Briefing.

**Design rules:** No domain sections. No relationship pulse. No goals. Critical/Urgent only. If no alerts: "✅ All clear since [time]. [N] emails, nothing actionable."

### 8.9 Deep Briefing (user requests `/catch-up deep`)
Extends standard briefing with analysis sections. Intended for Sunday catch-ups or user-requested deep dives.
```
[Full standard briefing §8.1 PLUS:]

━━ 📈 TREND ANALYSIS ━━━━━━━━━━━━━━━━━━━━
[Cross-domain trends observed over past 7-30 days]
[Each trend: domains involved, direction, significance]

━━ ⚡ SCENARIO IMPLICATIONS ━━━━━━━━━━━━━━
[Active scenarios with current data applied]
[What-if analysis for top scenario]

━━ 🧠 COACHING ━━━━━━━━━━━━━━━━━━━━━━━━━━
[Extended coaching: name only Goals allowed by §8.2]
[Obstacle anticipation for upcoming milestones]
[Behavioral pattern observations]

━━ 🔗 COMPOUND SIGNALS ━━━━━━━━━━━━━━━━━━
[All compound signals detected, with reasoning chains]
[Not just alerts — include informational cross-domain observations]

━━ ⚠️ CONSEQUENCE FORECASTS ━━━━━━━━━━━━━━
[Full consequence chains for all Critical/Urgent items]
[Extended to include Medium-priority items with deadlines]
```

### 8.10 Monthly Retrospective (1st of month)
Generated automatically when `generate_monthly_retro = true` (Step 3). Saved to `summaries/YYYY-MM-retro.md`.
```
# Artha Monthly Retrospective — [Month Year]

## Month in Numbers
- Catch-ups: [N] | Total emails: [N] | Marketing suppressed: [N]
- Alerts: [N] 🔴 Critical · [N] 🟠 Urgent · [N] 🟡 Standard
- Open items: [N] added · [N] closed · [N] overdue at month end
- Action acceptance rate: [N]% ([N] proposed · [N] accepted · [N] deferred · [N] declined)

## Goal Progress
[Only Goals allowed by §8.2: start-of-month vs end-of-month progress % + trend arrow]
[Any sprints for those Goals: started, closed, paused this month]

## Domain Highlights
[One 2–3 sentence summary per active domain — what happened, any notable changes]
Learning: [one line that points to the monthly paragraph, only if there was a result or a decision]

## Decisions Logged This Month
[List DEC-NNN entries logged or resolved this month]

## Relationship Health
- Occasions handled/missed: [list]
- Reconnect cadence: [N] kept · [N] missed

## System Health
- Preflight failures: [N] | OAuth issues: [N]
- PII stats: [N total scanned · N redacted this month]
- Signal:noise average: [N]% (target >30%)
- Average catch-up duration: [N] seconds

## What Worked / What to Improve
[Artha's self-assessment based on correction logs and metrics in health-check.md]
[Any prompt tuning recommendations]
```

### 8.11 Week Ahead (Mondays — added to §8.1 after BY DOMAIN section)
```
━━ 📅 WEEK AHEAD ━━━━━━━━━━━━━━━━━━━━━━━━
Mon [date]: [events or "Free"]   ← Today
Tue [date]: [events or "Free"]
Wed [date]: [events or "Free"]
Thu [date]: [events or "Free"]
Fri [date]: [events or "Free"]
Sat–Sun:    [events or "Weekend clear"]

Key this week:
• [deadline/appointment/prep note 1]
• [deadline/appointment/prep note 2 if applicable]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
Pull from merged 7-day calendar. Cross-reference `open_items.md` for deadlines falling this week. Highlight days with ≥3 events as busy. Omit section if calendar feeds all failed.

### 8.14 Weekly priorities (added after §8.11 Week Ahead)

When `weekly_priorities_due = true` and `work.weekly_priorities.enabled` is set,
draft this week's outcomes. If `config/prompt-overlays/briefing-formats.md`
exists, read it first and use its local weekly format. Draft only; never auto-post.

Use current Work State Files and confirmed plans. If this week's calendar or
priorities cannot be verified, ask for the missing information rather than using
last week's plan. Flag stale evidence and leave out unverified metrics.

```
━━ 🎯 WEEKLY PRIORITIES — Week of [Mon date] ━━━━
1. Open the reading room — confirm volunteer coverage by Thursday.
2. Publish the repair schedule — resolve the weekend staffing gap.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

Group related outcomes. Put the deadline and next step on the same line. Include a
leadership review and its date only if preparing or presenting it is a deliverable.
Leave out private meeting context and ticket identifiers. Cite the Work State
Files used and flag any gaps. If priorities were already posted this week, point
that out; use `work weekly-priorities` if the user wants to regenerate them.
Record a posted version only after approval, through the Work command.

### 8.12 Weekend Planner (Fridays — added to §8.1 after BY DOMAIN section)
```
━━ 🏡 WEEKEND PLANNER ━━━━━━━━━━━━━━━━━━━
Saturday [date]:  [scheduled events or "Open"]
Sunday [date]:    [scheduled events or "Open"]

Admin tasks for the weekend:
  • [open item from open_items.md suitable for Sat/Sun — up to 3]

Prep for next week:
  • [Monday event needing prep, e.g., "Medical appt — confirm insurance card"]
  • [Any deadline due Mon/Tue requiring weekend action]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
Show if ≥2 open items could reasonably be handled on the weekend (deduce from priority and domain). Omit if both days are fully scheduled or no weekend-suitable items exist.

---


## §12 Goal Sprint Engine *(v2.1)*

A **sprint** is a focused 14–90 day push toward a specific, measurable sub-goal. Sprints provide accountability cadence and auto-calibration. They are **not** the goal itself — they are a commitment window.

### Creating a sprint
Via `/goals sprint new` or any conversation where user says "I want to focus on [X] for the next [N] weeks":
1. Artha asks: sprint name, linked goal (from goals.md), target outcome, duration (default 30d)
2. Artha creates the SPR-NNN record in goals.md (schema in §10)
3. Replies: "Sprint '[name]' started. I'll check in at the 2-week mark and at completion."

### Sprint lifecycle
```
Day 1:    sprint_start → status: active, progress_pct: 0
Day 14:   calibration check → Artha asks if pace correct; user can adjust target or extend
Day N:    each catch-up: Artha infers progress from domain state changes + goal metrics
End date: status → complete; Artha asks "How did it go? [succeeded / partially / missed]"
          → outcome recorded; lesson logged to memory.md → Corrections/Patterns
```

### Auto-detection (after 30+ catch-ups)
If Artha detects the user has been consistently working a specific area for ≥14 days (domain activity pattern), suggest:
`"I notice you've been consistently working on [area] — want me to create a sprint to track this progress?"`
If approved: create sprint with auto-detected start date and inferred target.

### Sprint display rules
- Sprint bar appears in `/goals` output (§5) and in standard briefing Goal Pulse section (§8.1)
- Sprint bar format: `[SPRINT] [name]  ██████░░░░  60%  Day 18/30`
- At Day 14: append `⚑ Calibration pending` to the bar
- Paused sprints: bar grayed with `[PAUSED]` prefix
- Completed sprints: not shown in active display; archived in goals.md with `status: complete`

### 8.10 Offline Mode Briefing (no connectors available)
Used when **all** email/calendar connectors are unavailable (network down, token expired, host network block).
State files are readable but no new emails can be fetched.

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Date] — 📴 OFFLINE MODE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

⚠️  No email connectors available. Briefing based on stored state only.
    Source: state files last updated [date/time]
    Skipped connectors: [list of failed connectors with reason]

━━ 🔴 CRITICAL (from stored state) ━━━━━━━
[Critical alerts from state files — these remain valid regardless of connectivity]

━━ 🟠 URGENT (from stored state) ━━━━━━━━━
[Urgent items from state files]

━━ 📅 TODAY (calendar only) ━━━━━━━━━━━━━━
[Calendar items — calendar connector may still work even when email is down]
(No calendar data available — check connection.) ← if calendar also offline

━━ 💡 ONE THING ━━━━━━━━━━━━━━━━━━━━━━━━━━
[Based on stored state + date-driven reminders from skills]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📴 Offline mode — state-only · To fetch new data: fix connectivity then rerun
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Offline mode trigger conditions** (from `pipeline.py` connector health check):
- All email connectors return `health_check() → False`
- No new emails fetched (zero results across all sources)
- `config/user_profile.yaml → system.offline_mode: true` (manual override)

**Offline mode behavior:**
- Date-driven skills (passport_expiry, subscription_monitor, property_tax) still run
- Always-load domain prompts still applied to state files for completeness
- Lazy domains still skipped (no routing signal possible)
- briefing footer shows "📴 Offline mode" instead of email count
- Log to `health-check.md → offline_runs: [{date, reason}]`

---

### 8.11 Degraded Mode Briefing (partial connectors)
Used when **some** connectors fail but at least one remains functional.

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Date] — ⚠️ DEGRADED MODE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

⚠️  DEGRADED: [N] of [total] connectors available.
    Working: [list of working connectors]
    Failed:  [list of failed connectors] — [brief reason per connector]
    This briefing may be incomplete for domains served by the failed connectors.

━━ [Standard briefing sections follow for working connectors] ━━━━━━━━━━━━━━━━

[... all standard §8.1 sections, with domain notes where connector is unavailable ...]

━━ ⚠️ DATA GAPS ━━━━━━━━━━━━━━━━━━━━━━━━━━
• Outlook email unavailable (MS Graph token expired) — employment + some finance may be stale
• iCloud calendar unavailable (proxy block) — some events may be missing
[Or: omit this section if the failed connectors serve no enabled domains]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ Degraded · [N] working / [total] connectors · [N] emails (partial)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Degraded mode trigger conditions:**
- `pipeline.py` reports one or more connectors failed (`exit_code == 3` or partial success)
- Some but not all connectors returned zero results with a health_check failure
- OAuth token expired for a subset of providers

**Degraded mode behavior:**
- Working connectors process normally
- Failed connectors are logged to `health-check.md → degraded_runs`
- Domain sections served ONLY by failed connectors show: "⚠️ [domain] data unavailable — [connector] offline"
- Always-load domains that have multiple connectors continue using the working ones
- ONE THING is selected only from working-connector data + stored state
- In the footer, name the failed connector and point to its setup instructions in `docs/connectors.md`.

---
## §8.13 Headline Briefing (Explicit)

**Trigger:** Explicit `brief:headline` or a reviewed host rule. The ordinary
4–48h auto-selection is `standard`.

**Template:**

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Day, Month Day]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

⚡ [ONE THING — highest U×I×A item, plain English, no machine IDs]
   → [Optional: one-line action appended if item creates an action item]

🔴 [Critical item 2, if present]
🟠 [Urgent item 3, if present — max 2 urgent items in headline]

📅 [N] events ([event 1 time · event 2 time · ...])
📋 [N] overdue · [N total] open
🎯 [Goal 1]: [status one word] · [Goal 2]: [status] [only if §8.2 allows; no Decide line]
🤝 Overdue: [name] ([N] days) [if present]

Say "show everything" for the full briefing, or ask about any domain.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Quiet Day Template (when no critical or urgent items exist):**

```
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ARTHA · [Day, Month Day] — ✅ All Clear
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Nothing urgent today.

📅 [N] events ([event 1] · [event 2] [if present])
📋 [N] items open · none overdue
🎯 [Goal summary only if §8.2 allows; no Decide line]

Say "show everything" for the full picture.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Format Rules:**

1. **Only critical (🔴) and urgent (🟠) items appear.** Standard and low
   items live in "show everything."

2. **Empty domains are invisible.** "No new activity" is noise. If a domain
   has nothing, it does not appear in the headline.

3. **ONE THING is the opening line.** The highest U×I×A item is the first
   thing the user reads. If no critical/urgent item, opens with "All clear"
   (quiet day format).

4. **Calendar is one line.** "[N] events (event 1 time · event 2 time)" —
   not a full event list. "Show everything" expands to full calendar block.

5. **Items and goals are summary stats.** "4 overdue · 12 open" and
   "Weight: on track · Example goal: target in 3 days" — enough to know if action is
   needed, not the full pulse. Only mention Goals when §8.2 allows.

6. **Relationships are one line.** Top overdue reconnect only.

7. **Developer metrics are gone.** Signal:noise, PII stats, and email count
   move to `/health`. The briefing footer is the "show everything" prompt.

8. **Machine IDs are hidden.** "OI-023" → "the tax return." "G-001" →
   "Example Reading Goal." Artha resolves IDs internally when the user
   refers to items by description.

9. **Dates are human.** "April 15 (17 days)" not "2042-04-15." "3 days ago"
   not "2042-03-26."

10. **The drill-down prompt is always present.** Every headline briefing
    ends with "say 'show everything' for the full briefing, or ask about
    any domain." This teaches progressive disclosure through repetition.

**Flash vs Headline — The Distinction:**

| | Flash (§8.8) | Headline (§8.13) |
|---|---|---|
| **Trigger** | <4h since last briefing | Explicit `brief:headline` |
| **Question it answers** | "Anything change since I last checked?" | "What's the ONE thing I need to know?" |
| **Data source** | State diffs only — no pipeline rerun | Full 21-step pipeline, critical/urgent filter |
| **Max length** | 8 lines | 5–15 lines |
| **Empty behavior** | "Nothing new" (2 words) | "All clear" + calendar + stats |
| **Critical alerts** | Shown if present | Always the opening line |

**Format Selection Priority Table:**

| Gap | Day | Priority | Format Selected |
|-----|-----|----------|----------------|
| Any | Monday (1st run) | 1 (highest) | `weekly` (§8.6 + week-ahead) |
| Any | 1st of month | 1 | `monthly-retro` (§8.10) |
| Any | Friday | 2 | `standard` + weekend-planner section |
| < 4h | Any | 3 | `flash` (§8.8) |
| 4–48h | Any | 4 | `standard` (§8.1) |
| > 48h | Any | 5 | `digest` (§8.7) |
| User: "deep" | Any | User | `deep` |
| User: "everything", `brief:everything`, `/brief everything` | Any | User | `deep` (§8.9) |

**Note:** Day-of-week and calendar rules take priority over gap rules. A
Monday with a 73-hour gap runs `weekly`, not `digest`. The 1st of the
month on a Friday runs monthly-retro, not the Friday weekend-planner.

**Backward compatibility:** `brief:standard` produces the full §8.1 format
unchanged. "show everything" and its aliases produce `deep` with overflow
retention. `brief:deep` adds trend analysis and coaching. `headline` is available
only through an explicit override; it does not modify or deprecate the ordinary
auto-selection.

---
