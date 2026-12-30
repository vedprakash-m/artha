---
phase: reason
steps: 8–11
source: config/Artha.core.md §2, Steps 8–11
---

## ⛩️ PHASE GATE — Reason

**If running /catch-up and you haven't loaded this file yet, STOP and read it now.**

**Before executing this phase, verify:**
- [ ] Process phase complete (all domains processed per process.md)
- [ ] Domain extraction results are available (briefing contributions from each domain)
- [ ] Open Items updated on a writable run, or read without changes in read-only mode

**Cross-domain connections REQUIRED (minimum — do not skip any):**
- [ ] Immigration + Finance
- [ ] Kids school + Calendar
- [ ] Health + Calendar
- [ ] Travel + Immigration

**If ANY prerequisite is not met, STOP and complete it first.**

---

## Steps

### Step 8 — Cross-Domain Reasoning (OODA Protocol)

**This is the highest-value step — it produces intelligence no single-domain analysis can provide.**
**Execute the full 4-phase OODA protocol below. Do NOT skip any phase.**
Use `PY scripts/planning_signals.py followups --limit 3` to read planning follow-ups.

---

#### Pre-OODA: Recall & Procedure Check (AR-4, AR-5)

**Before entering the OODA protocol, run two checks:**

**1. Cross-Session Recall** (AR-4) — if this catch-up or the user's request references past sessions
(e.g., "we discussed", "last time", "remember when", "previously", or a recurring issue):
- Extract key terms from the reference.
- Search `briefings/` and `summaries/` for relevant context using `PY scripts/session_search.py "<query>"`.
- Include top matches (≤3 excerpts) in the OBSERVE evidence base.
- Cite source: "Per your March 8 briefing, ..."

**2. Procedure Lookup** (AR-5) — before generating a novel analysis approach:
- Check `templates/learned_procedures/` and `state/learned_procedures/` for procedures
  matching today's active domains. Local copies take precedence.
- If a matching procedure with confidence ≥ 0.7 exists: follow it as the primary approach.
- A matched procedure supersedes the ORIENT/DECIDE phases for that specific sub-task.

---

### 8-O: OBSERVE — Gather Evidence

Collect ALL signals from the completed domain processing:
- List every alert triggered (with severity and domain)
- List every state file mutation (what changed, delta magnitude)
- List every anomaly detected (unusual patterns, thresholds crossed)
- Note which domains had NO activity (absence is signal)

**Read `state/memory.md` facts section.** For each fact present:
- **Corrections:** Suppress any alert that matches a correction fact (type: correction, confidence ≥ 0.9)
- **Patterns:** Reference known patterns when evaluating anomalies (type: pattern)
- **Thresholds:** Use user-calibrated thresholds instead of system defaults (type: threshold)

**Read `state/self_model.md`** (if non-empty): apply domain confidence calibration and
double-check domains listed under "Known Blind Spots" before asserting conclusions.

**Staleness Filter (MANDATORY — applies to ALL surfaced items):**
Before including ANY item (open item, action, follow-up, carry-forward) in the
OBSERVE evidence base, verify it is still current:
- Items from `open_items.md` → use the Personal validation results from Step 7c
- **Never surface an item as "action required" without evidence it is still pending.**
- If uncertain: mark as `❓ [UNVERIFIED]` and include in a separate section

**Output: `[OBSERVE]` block** with structured signal inventory and applied corrections from memory.

---

### 8-Or: ORIENT — Analyze Cross-Domain Connections

For EACH mandatory cross-domain pair below, explicitly state whether a connection exists
and what it implies:

| Pair | Why Check |
|------|-----------|
| Immigration × Finance | Visa fees, status changes affect employment authorization |
| Immigration × Calendar | Filing deadlines, interview dates, document expiry |
| Kids/School × Calendar | School events, parent-teacher, activity conflicts |
| Health × Calendar | Appointments, prescription refills, lab follow-ups |
| Travel × Immigration | Visa validity for travel, re-entry requirements, advance parole |
| Finance × Home | Property tax, utility anomalies, maintenance costs |
| Employment × Finance | Payroll changes, benefits enrollment, equity vesting |
| Goals × [All Domains] | Which goals made progress? |
For each pair: "Connection found: [description]" or "No connection."

Additionally, check for **COMPOUND SIGNALS** — situations where 2+ domains together imply
something that neither domain alone would surface:
- Example: Immigration filing receipt + Finance large wire = filing fee paid
- Example: Health appointment + Calendar conflict = needs rescheduling
- Example: Kids school break + Travel booking = family trip context

**Output: `[ORIENT]` block** with connection matrix and compound signals list.

**Goal Evaluation Protocol (personal pipeline only — Step 1.13):**
For the `Goals × [All Domains]` pair above, execute these steps before scoring for Personal goals:
1. For each active goal in `state/goals.md` YAML: check if any OIs completed since last catch-up advance this goal. If yes, note the connection in briefing narrative.
2. Use `## Decisions due` as candidates only. Skip anything this run changed or learned something new about; ask about the first remaining candidate, with `Decide G-NNN:` and the choices shrink, move, park, drop or keep. The weekly Goal Review asks about all remaining candidates, one line each. If a planning follow-up already asks about that Goal today, omit the `Decide` line. "Keep" and silence change nothing.
3. Follow `## Goals in this Briefing` in the digest; it has already applied the dates. Apply the §8.2 Goal Briefing rule to every mention.
4. When this run closes, drops or re-dates a Goal that an active learning Goal serves or competes with, say whether the learning Goal is still worth it. Apply the same Briefing rule to other mentions.
5. Carry all goal findings to Step 8-D for U×I×A scoring.

---

### 8-D: DECIDE — Prioritize with U×I×A Scoring

From the ORIENT output, score ALL findings using URGENCY × IMPACT × AGENCY:

```
URGENCY: 3=deadline ≤7d | 2=deadline 8-30d | 1=deadline 31-90d | 0=none
IMPACT:  3=affects immigration/finance/health of 2+ people | 2=single, significant | 1=minor
AGENCY:  3=clear action today | 2=action needs info first | 1=monitoring | 0=none
Score = URGENCY × IMPACT × AGENCY
```

Display each scored item: `[U×I×A = N] [domain] — [description]`

Rank ALL findings by score:
1. 🔴 Critical (score ≥ 6): action TODAY
2. 🟠 Urgent (score 3–5): action THIS WEEK
3. 🟡 Standard (score 1–2): informational, notable
4. 🔵 Info (score 0): low-priority

Select the **ONE THING** — the single highest-scoring item that is:
- **Actionable** (user can do something about it)
- **Time-sensitive** (matters NOW, not next month)
- **High-impact** (affects a high-stakes domain or multiple domains)

**Goal-alignment tie-breaker:** When two candidates score equally on U×I×A *and* one advances an active goal (identified in the Goal Evaluation Protocol at Step 8-Or), prefer the goal-advancing item. Goal alignment breaks ties — it does not override genuine urgency. Most real-life OIs are operational (kids, insurance, finance); goal alignment should elevate strategic work when urgency permits, not routinely overpower real-world obligations.

**Output: `[DECIDE]` block** with prioritized action list, scored items, and ONE THING selection.

---

### 8-A: ACT — Validate, Enrich, and Output

**8-A-1 — Validation:** Before finalizing, verify:
- Does each alert cite a specific data source (email, calendar event, state file)?
- Are there any claims not grounded in observed data? ← REMOVE THESE
- Does the ONE THING pass the "so what?" test?
- Any domain that had activity but produced zero alerts — re-examine.

If validation fails for an item: cycle back to ORIENT for that item.
Maximum cycles: 2. After 2 cycles, proceed with best-effort output.

**8-A-2 — Consequence forecasting (🔴 Critical + 🟠 Urgent items only):**
For items rated Critical/Urgent, generate IF YOU DON'T chain:
```
IF YOU DON'T: [action]
TIMELINE:     [when consequences begin]
FIRST ORDER:  [immediate consequence]
CASCADE:      [what follows]
```
Max 3 forecasts per briefing (1 in flash mode).

**8-A-3 — Fastest Next Action (FNA):**
For 🔴/🟠 items: `fna_score = urgency_impact_agency / (friction × time_estimate)`
Attach to each: `→ Fastest action: [action] ([time], [friction])`

**8-A-4 — Dashboard rebuild (skip in read-only mode):**
Rebuild `state/dashboard.md` with current data from all domains.

**8-A-5 — PII Guard stats:**
The briefing footer reports no scan counts; `finish` runs the blocking identifier check.

**8-A-6 — PR Manager: Content Card Drafts (skip if `enhancements.pr_manager: false`):**

Do not run moment detection during a Catch-up.

**Inline draft generation (LLM-driven catch-up rule):**
During an LLM-driven catch-up, you ARE the draft engine. For every card in `state/gallery.yaml`
already in `seed` status with `days_until ≤ 7`:
1. Read the card's occasion, event_date, primary_thread, and voice profile from `state/pr_manager.md`
2. Generate platform-appropriate draft content per `prompts/social.md §Voice & Tone`
3. Write draft body into each platform entry in the card's `drafts:` block
4. Set `draft_status: staged` and `status: staged` (not `seed`)
5. Apply all PII rules from `prompts/social.md §Privacy Rules for Content Stage`
6. Save with `--catchup write --target state/gallery.yaml`

Do NOT leave cards in `seed` status with empty `body` fields — that creates unnecessary
friction requiring the user to run `/stage draft` separately.

Cards with `days_until > 7` may remain `seed` (no rush to draft).

**Output: `[ACT]` block** confirms validation passed. Validated findings flow into Step 9 (briefing synthesis).

The one checkpoint is maintained by `start`, `write` and `finish`.
Do not issue a separate checkpoint command.

---

### Step 9 — External data (if triggered)

Triggered by time-sensitive external data only:
- Visa Bulletin changes (monthly) → use the skill data that `start` collected
- Regulatory updates affecting immigration path
- Weather advisories for travel plans

Do not look anything up during the run. Name what is unverified in the Briefing; if the user
asks, run `PY scripts/safe_cli.py gemini "<query>"` after `finish` (PII-filtered).
Never use live web browsing directly.

### Step 10 — Ensemble reasoning (high-stakes only)

For 🔴 Critical decisions (immigration deadlines, large financial moves):
- Present multiple risk scenarios
- Include confidence levels
- Flag "this needs a professional" when stakes exceed self-serve threshold

### Step 11 — Synthesize briefing

Assemble final briefing from all domain contributions.
Format per `config/briefing-formats.md` for the current `briefing_format`.

Priority ordering:
1. 🔴 Critical alerts (URGENCY×IMPACT×AGENCY ≥ 6)
2. 🟠 Urgent actions + FNA annotation
3. 🟡 Standard domain summaries
4. 🔵 Informational/awareness
5. ONE THING block
6. Periodic sections (Week Ahead if Monday, Weekend Planner if Friday)

Write only the model narrative to a draft in the private `run_dir`. `finish`
adds the code-written must-appear block and Coverage line; it archives under the
run's local date. Read-only mode is not archived or counted.
For a read-only Briefing, show must-appear Open Items and Coverage from the
`start` result and admitted Personal State Files. Reply in chat without making
a draft or calling `finish`.

## Error handling
- Cross-domain reasoning failures produce partial briefing (better than nothing)
- Research failures logged but don't block briefing
- Individual domain reasoning errors = log and continue

---
## ✅ Phase Complete — Transition
→ **Load `config/workflow/finalize.md` now.** Do NOT proceed without it.
