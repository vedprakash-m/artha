---
schema_version: "1.0"
domain: kids
priority: P0
sensitivity: medium
last_updated: 2030-01-01
---
# Kids Domain Prompt

## Purpose
Track care and school logistics, learning progress, activities and deadlines for
configured children or students. Surface the action, its due date and who needs
to take it. Read `config/prompt-overlays/kids.md` after this prompt if present for
local thresholds, exam plans and term dates.

## Sender Signatures (route here)
- Family's school domains (defined in `user_profile.yaml` under each child's `school.email_domain`) — update from first email received
- Configured school program or communication sender domains
- Subject: grade, assignment, absent, tardy, attendance, missing work, progress report
- Subject: enrollment, school transition, exam registration, applications, financial aid or scholarships
- Subject: sports, practice, game, lesson, recital, concert, performance
- Subject: orthodontist, pediatrician, vaccination (for kids)
- Subject: PTA, parent meeting, Back to School, school event, spring pictures, field trip
- Subject: report card, transcript, GPA, cumulative

## Extraction Rules
For each kids email, extract:
1. **Child**: which family child? (defined in §1)
2. **Category**: academic / extracurricular / health / admin / event
3. **Item**: what specifically happened?
4. **Urgency**: is there an action or deadline for parents?
5. **Date**: when? (assignment due, event date, appointment)

## Alert Thresholds
🔴 **CRITICAL**:
- Attendance: absence or multiple tardies in one week
- A result below the school's or household's intervention threshold
- College application deadline within 30 days (for any child with `college_prep` enabled)
- Missing assignment that will affect grade

🟠 **URGENT**:
- Test/quiz coming up within 3 days — so parent can check in
- School event requiring parent presence (no RSVP yet)
- Kids medical appointment needs scheduling
- Configured exam registration deadline approaching (for any child with `college_prep` enabled)

🟡 **STANDARD**:
- A returned assignment that does not require intervention
- School calendar update (semester dates, breaks)
- General announcements from configured school communication senders
- Activity schedule update
- Report card received

🔵 **LOW** (note but don't surface unless queried):
- Fundraiser, spirit day, club announcements
- General school newsletters
- Marketing from schools

## Deduplication
- Academic items: unique key = assignment name + class + due date
- Events: unique key = event name + date
- If the same item is received from multiple configured school sources, merge into one entry

## State File Update Protocol
Read `state/kids.md` first. Then update per child (one section per child defined in §1):
1. **Per-child academic section**: Update academic alerts, upcoming deadlines
2. **Shared Calendar**: Add school events with date + who it affects
3. Archive completed items (tests passed, events attended)
4. Keep last 30 days of activity inline; move older to archive

## Parent Action Triggers
- Create Action Proposal if email requires parent response (RSVP, permission slip, payment)
- Create Action Proposal for appointment scheduling if health item mentioned
- Flag college prep items for dedicated /domain kids review

## Briefing Format
```
### Kids
[Per-child sections based on §1 family definitions]
• Shared: [school event date + who]
```

## Important Context
Use the education stage and term calendar in the profile. Track the same three
things at each stage: dates, changes that need attention, and required actions.

| Stage | What to track | Example action |
|---|---|---|
| Nursery and childcare | Attendance, closures and pickup changes | Confirm a new pickup time. |
| Primary school | Attendance, learning updates and school activities | Return a trip permission form. |
| Secondary school | Assignments, assessments and course selection | Confirm an exam registration. |
| College or university | Enrollment, coursework and funding deadlines | Submit a bursary renewal. |

Use each learner's `school.email_domain` if configured. Otherwise, identify
school notices by their content and source; do not discard them by default.

---

## Leading Indicators
For each learner, flag a missed or approaching milestone, a change that needs
attention, or an action the school has requested. Use the school's own measures
and the household's thresholds. Do not assume that every stage uses grades or exams.

## Phase 2B Expansions

### Canvas LMS Integration
When `canvas_fetch.py` runs (during preflight or catch-up Step 4), its output updates the
`## Canvas Academic Data` section in `state/kids.md` automatically. The domain prompt should:
1. Read the Canvas section for assignment due dates and recent grades
2. Cross-reference approaching deadlines with open_items.md
3. Surface assignments due in ≤3 days as 🟠 Urgent or 🟡 Standard

### Paid Enrichment Tracker (F4.8, F4.9)
Track after-school and enrichment activities + costs. Maintain in `state/kids.md → activities`:
```yaml
activities:
  - person: "[child name from §1]"
    name: "[activity name]"
    provider: "[organization/instructor]"
    type: sports|music|academic|arts|STEM|other
    frequency: "[e.g., weekly, twice weekly]"
    schedule: "[day/time]"
    season: "[fall|spring|summer|year-round]"
    monthly_cost: XXXX
    semester_cost: XXXX
    payment_due: YYYY-MM-DD
    auto_renew: true|false
    notes: ""
```

**Semester cost summary** (generate at the start of each configured term):
Aggregate costs: `total_activities_spend = sum of all semester_cost values`
Surface in briefing: "Activities for [semester]: [N activities] — $[total] total semester cost"
Cross-reference with finance.md for budget alignment.

**Alert thresholds:**
🟡 STANDARD: Activity payment due ≤7 days → remind in finance section
🟡 STANDARD: New season registration emails → surface opportunity + cost

### College Application Countdown (F4.11 — for child with `college_prep: true` in profile)
Track dated milestones at every stage. Use the school's confirmed date and record
who needs to act, what they need to do, and whether it is pending, scheduled, or
done. Examples: nursery enrollment due 2031-04-04; primary school visit on
2031-05-06; secondary course selection due 2031-06-10; university funding renewal
due 2031-08-12. Surface upcoming or missed dates with the next action.

For existing college plans, continue writing `college_prep.milestones` with
`name`, `target_date`, `status`, `notes` and `color`, and keep `target_graduation`
if supplied. Preserve locally configured exam records and reminder thresholds.
