## Canonical command matrix

Bare words are primary. Use colon syntax for sub-commands (`brief:flash`,
`items:done OI-001`), and use natural-language aliases where shown. Slash
forms are deprecated compatibility aliases, not the documented command style.
The detailed command reference below expands this matrix; this table is the
single command-routing source. Read `config/prompt-overlays/commands.md` after
this file if present for local additions.

| Bare command / aliases | Colon sub-commands | Deprecated slash forms | Authority / scope | Execution |
|---|---|---|---|---|
| `brief`, `catch-up`, `catch me up`, `morning briefing`, `SITREP` | `brief:flash`, `brief:headline`, `brief:deep`, `brief:standard`, `brief:digest`, `brief:everything` | `/brief`, `/catch-up`, `/catch-up <format>` | Personal Catch-up | Load `workflow/preflight.md` → `fetch.md` → `process.md` → `reason.md` → `finalize.md` → `catchup.md`; use the three `--catchup` calls |
| `show everything` | — | `/brief everything` | Personal Catch-up | Run a deep Catch-up; retain overflowed Open Items and State entries |
| `work`, `work briefing` | `work:refresh`, `work:reflect`, `work:prep`, `work:sprint`, `work:review-prep`, `work:memo`, `work:people`, `work:remember`, `work:health` | `/work`, `/work <sub-command>` | Work-only authority; never Personal State | If `scripts/work_reader.py` is absent, answer exactly `Work is not included yet`; otherwise read `config/commands.md` Work sections and authorized `state/work/` files |
| `items`, `what's open`, `what's overdue` | `items:add`, `items:done`, `items:defer`, `items:quick` | `/items`, `/items <sub-command>` | Personal Open Items | Read and, only with an approved action, update `state/open_items.md` through its owner |
| `goals`, `goal progress`, `sprint` | `goals:sprint new`, `goals:sprint pause`, `goals:sprint close`, `goals:leading` | `/goals`, `/goals <sub-command>` | Personal Goals | Read the exact registered `state/goals.md`; Personal `goals:leading` is unavailable; distinguish authored and derived observations |
| `domain <X>`, `<X> status` | — | `/domain <X>` | One Personal Domain | Resolve `prompt_file` and `state_file` in the domain registry; reject missing or held routes |
| Whether, what or how to learn; news about a course or book I use | — | — | Personal Learning | If the Learning Domain is enabled on this device, read `prompts/learning.md` first, then answer. Not for Work, children's schooling or engineering tasks. |
| `content`, `draft a post` | `content:calendar`, `content:draft`, `content:approve`, `content:posted`, `content:dismiss`, `content:voice`, `content:threads` | `/content`, `/pr`, `/stage` | Personal content; publication needs explicit approval | Read `state/pr_manager.md` and `state/gallery.yaml` |
| `guide`, `show commands` | `guide:work`, `guide:system`, `guide:setup`, `guide:content` | `/guide` | Read-only command discovery | Show this matrix and the applicable detail section |
| `health`, `system status`, `is everything OK` | `health:connections`, `health:quality`, `health:cost`, `health:privacy`, `health:changes` | `/health`, `/status`, `/eval`, `/cost`, `/privacy`, `/diff` | Read-only system health | Run Windows `& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe" scripts/preflight.py --read-only`, Mac `~/.artha-venvs/.venv/bin/python scripts/preflight.py --read-only`; distinguish unavailable from failed |
| `scope-review <source>` | `scope-review:<source> --object <id>`, `scope-review:<source> --enroll` | — | Owner terminal only; existing or enrolled Personal scope | Run `python scripts/catchup_core/cli.py scope-review ...`; TTY and configured-owner checks apply |
| `implement`, `fix`, `test`, `specification audit` | — | — | Authorized engineering scope | Load `workflow/development.md`; preserve unrelated work and validate in isolation |

## Detailed command reference

---

### Owner operations outside a run

These write State, so they are never part of a Catch-up: nothing may write after its backup and
handoff seal. The owner asks for each one separately, when no run is open. With the Artha
interpreter:

- Content card seeding from scored moments (`enhancements.pr_manager`):
  `scripts/pr_manager.py --step8` adds cards to `state/gallery.yaml`.
- Optional archive coverage, approved owner terminal only: `scripts/stale_banner.py --coverage-line`
  reports recorded coverage. The optional archive handler can preview available PDF and text files,
  report aggregate counts and keep filing reminders pending validation.

The next `start` backs up what they changed.

### `brief` (primary) — Briefing Command

Full catch-up pipeline. Format determined by Step 2b logic (default: `standard` for 4–48h gaps).
Unknown freshness uses `standard` with an age warning. `headline` remains an explicit format.
Equivalent natural language: "catch me up", "morning briefing", "SITREP", "what did I miss".

Execution (Windows PowerShell):
```powershell
& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe" scripts/pipeline.py --catchup start
& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe" scripts/pipeline.py --catchup write --run-id ID --target state/goals.md --expected-revision REV --edit
& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe" scripts/pipeline.py --catchup finish --run-id ID --briefing FILE
```
On Mac replace the interpreter with `~/.artha-venvs/.venv/bin/python`, for example
`~/.artha-venvs/.venv/bin/python scripts/pipeline.py --catchup start`.
In Light mode, do not run the Engine shadow command automatically. `catchup_core` diagnostics remain explicit.
Use `write --edit` with FIND blocks for existing State Files, as described in
`config/workflow/catchup.md`. For a new or very short file, `write` also accepts
the complete UTF-8 file. Use stdin for encrypted targets; `--input` is only for
non-encrypted targets and must point inside the private run folder. `finish` takes the model
draft in that folder and returns the final text; it is safe to repeat. Run
`start` in any chat app; it decides whether the run may write. A plain `pipeline.py` fetch is diagnostic only.

These chat subcommands choose the Briefing template. Do not pass `--format`
to `pipeline.py --catchup`.
- `brief:flash` — force flash format (§8.8) regardless of gap
- `brief:headline` — force the concise §8.13 format
- `brief:deep` — extended Briefing with trend analysis, coaching and Scenarios
- `brief:standard` — force full §8.1 standard format
- `brief:digest` — force digest format (§8.7)
- `brief:everything` (also "show everything") — deep format including every Open Item and State File in scope

### `/catch-up` (legacy alias for `/brief`)
Same as `/brief`. All sub-commands still work: `/catch-up flash`, `/catch-up deep`, `/catch-up standard`.

---

### `/guide` — Contextual Command Discovery

Show what Artha can do right now, adapted to current state, time of day, and recent activity.
No state files loaded — generated from always-available metadata (last catch-up time, item counts, goal count).

Display format:
```
━━ What I Can Do Right Now ━━━━━━━━━━━━━━━

📬 Briefing
   "catch me up" — your morning briefing (last run: [N]h ago)
   "show dashboard" — unified personal + work view
   "flash briefing" — 30-second update

💼 Work
   "what's happening at work?" — full work briefing
   "prep me for my [time]" — meeting preparation
   "how's the sprint?" — delivery health

📋 Track & Act
   "what's open?" — [N] overdue, [N] total items
   "how are my goals?" — [N] active goals [sprint status]
   "mark [item] done" — complete an action item

🔍 Deep Dive
   "tell me about [domain]" — open an available Domain
   "domains" — list Domain names and their current status

✍️ Content
   "what should I post?" — content calendar
   "draft a LinkedIn post about [topic]" — create content

🛠️ System
   "/health" — system integrity + evaluation + cost
   "set up [domain]" — configure a new domain
   "connect [service]" — add a data integration
   "undo" — restore previous state of a domain

💡 Or just ask any question — I'll find the right context.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

Scoped discovery: `/guide work`, `/guide system`, `/guide setup`, `/guide content`.
Colon syntax: `/guide:` lists available scoped options without expanding any one.

---

### `/status`
Quick health check — no email fetch. Display:
```
━━ ARTHA STATUS ━━━━━━━━━━━━━━━━━━━━━━━━━━
Last catch-up:  [N] hrs ago ([time])
Active alerts:  [N 🔴] [N 🟠] [N 🟡]
Domain freshness: [table — domain + last update + staleness]
MCP Tools:  Gmail [✅/❌]  Calendar [✅/❌]
CLIs:       Gemini [✅/❌]   Copilot [✅/❌]
Encryption: [locked/unlocked + file count]
Monthly cost: $[X] / $[BUDGET] budget ([%]%)
```
Read from `health-check.md` and test MCP/CLI connectivity.

### `/goals`
Goal scorecard only — no email fetch. Read the exact registered `state/goals.md` for Personal Goals. `--scope all` is unavailable. `--scope work` answers exactly `Work is not included yet` when `scripts/work_reader.py` is absent. Personal `--leading` is unavailable; leading indicators are Work-only. Display:
```
━━ GOAL PULSE ━━━━━━━━━━━━━━━━━━━━━━━━━━
[goal bar: NAME  ████████░░ 80%  ON TRACK]
[goal bar: NAME  ████░░░░░░ 40%  AT RISK ]
```
Goal columns: Type | Next Action (overdue marker) | Staleness (days since last_progress) | Progress (metric bar for outcome goals).
Show 2-week trend if available.

**Sprint display (if any sprint is active):**
```
━━ GOAL SPRINTS ━━━━━━━━━━━━━━━━━━━━━━━━━━
[SPRINT NAME]  ██████░░░░  60%  Day 18/30
  Goal: [linked goal] | Target: [description] | ⚡ Pace: [on track|behind|ahead]
  [Calibration note if at 2-week mark: "Calibration pending — pace review?"]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
**Sprint commands:**
- `/goals sprint new` — create a new sprint (Artha asks: name, linked goal, target, duration 14–90 days; default 30 days)
- `/goals sprint pause [name]` — pause sprint progress tracking
- `/goals sprint close [name]` — mark sprint complete; log outcome to memory.md

### `domain <name>`
Deep-dive into one domain. Resolve its registered `state_file` and `prompt_file`;
use an explicit promptless handler only when the registry names one. A missing or held
route stays unavailable. If the Domain's prompt has a `## Domain view` section, show only what it says, in its order, without a last-updated line. Display:
- Last updated timestamp
- All active items (not archived) with status
- Any open alerts for this domain
- Suggested next action (if any)
Use the Domain ID from `config/domain_registry.yaml`. Use `domains` to see which
routes are available in the current setup.

### `/domains`
List all available domains with enable/disable status and a one-line description.

**Display format:**
```
━━ YOUR DOMAINS ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ALWAYS ACTIVE (load every catch-up):
  ✅ finance       — Bills, bank accounts, credit cards, investments
  ✅ immigration   — USCIS filings, visa status, passport, travel docs
  ✅ health        — Doctor appointments, prescriptions, insurance
  ✅ calendar      — Appointments, reminders, events, schedules
  ✅ comms         — Important messages, follow-ups
  ✅ goals         — Personal goals, habit tracking, progress

ENABLED (load when relevant emails received):
  ✅ home          — Mortgage/rent, maintenance, utilities
  ✅ employment    — Payroll, HR, benefits
  ...

DISABLED (not active — enable with /domains enable <name>):
  ⬜ kids          — School events, homework, grades
  ⬜ pets          — [household_types: not applicable] Pet health, vaccinations
  ...
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
N enabled · M disabled · Run a catch-up after enabling to load domain data.
```

**Sub-commands:**
- `/domains enable <name>` — enable a domain (calls `toggle_domain(name, enabled=True)` in profile_loader.py)
- `/domains disable <name>` — disable a domain (calls `toggle_domain(name, enabled=False)`)
- `/domains info <name>` — show full domain details (sensitivity, required connectors, setup questions)

**Implementation:**
Read domain list from `config/domain_registry.yaml` via `scripts/profile_loader.py::available_domains()`.
Cross-reference with `config/user_profile.yaml::domains` to determine enabled/disabled state.
Filter out `phase_2` domains (show as "Coming soon" in a separate section only if the user explicitly asks).
For `enable` / `disable` sub-commands: call `profile_loader.toggle_domain()`, then confirm change.



### `/cost` (legacy alias → `/health cost`)
Shows monthly API cost. Now a section within `/health`. Still works as standalone shortcut.

### `/lint` — Data Health Audit (KB-LINT)

Run a cross-domain data quality audit across all state files in `state/*.md`.
Equivalent natural language: "lint", "check data", "audit data", "data health", "how fresh is my data".

**Usage:**
```
/lint                        — full lint (P1–P6 passes) across all domains
/lint finance                — lint a single domain
/lint --fix                  — lint + interactively apply fixable issues
/lint --brief                — one-line summary only (used by briefing hook)
/lint --init                 — add frontmatter skeletons to files missing ---
/lint --json                 — machine-readable JSON output
```

**Passes:**
| Pass | Name | Severity | Enabled by default |
|------|------|----------|--------------------|
| P1 | Schema validation (schema_version, last_updated, sensitivity) | ERROR | ✅ yes |
| P2 | Staleness TTL check (per-domain or sensitivity-fallback) | WARNING | ✅ yes |
| P3 | TODO / TBD / PLACEHOLDER audit (full file body + frontmatter) | WARNING | ✅ yes |
| P4 | Past-date action items (appointment, deadline, renewal, etc.) | WARNING | opt-in |
| P5 | Cross-domain reference integrity (built-in rules in `scripts/kb_lint.py`) | WARNING | opt-in |
| P6 | open_items.md referencing unknown domains | WARNING | opt-in |

All passes with `--passes P1,P2,P3,P4,P5,P6` to run them all.

**Bootstrap mode:** If ≥50% of files lack frontmatter, individual P1 errors are suppressed and
the tool suggests `--init` instead of listing every file.

**Sample output:**
```
╔══════════════════════════════════════════════╗
║          Artha KB-LINT Report                ║
╚══════════════════════════════════════════════╝

Files scanned : 18   Errors: 2   Warnings: 4   Info: 0
Data Health   : 89%  (347ms)

── Findings ──────────────────────────────────
  boundary
    ⚠ [P1-empty-last_updated] boundary.md: Required field 'last_updated' is empty or placeholder
  finance
    ⚠ [P2-stale] finance.md: State file is stale (35d old, TTL=30d) — last_updated: YYYY-MM-DD
```

The sample above is synthetic.

**Implementation:** `scripts/kb_lint.py` — thin CLI over shared Artha primitives.
Writes `state/lint_summary.yaml` after each full run for observability.

---

### `/health` — System Health (consolidated)
Single "is everything OK?" command. Consolidates system integrity, evaluation quality, domain
freshness, cost, and privacy into one view.

```
━━ ARTHA SYSTEM HEALTH ━━━━━━━━━━━━━━━━━━━

🔌 Connections
  Gmail: ✅ connected (last success: 2h ago)
  Outlook (personal): ✅ connected
  Google Calendar: ✅ connected (last success: 2h ago)
  WorkIQ: ✅ available (Windows only)
  [each configured connector with status + last success]

🏥 Domain Health
  Active (updated ≤30d): [N] domains
  Stale (30–180d): [N] domains [list]
  Archive (>180d): [N] domains
  Encrypted: [N] files (vault [healthy/locked/error])

📊 Quality (last 7 days)
  Catch-ups: [N] | Alerts: [N] (🔴N 🟠N 🟡N)
  Signal:noise: [%] (target >30%)
  Action acceptance: [%] ([N] proposed, [N] accepted, [N] deferred)
  Corrections logged: [N]

💰 Cost (this month)
  Estimated API usage: $[X] / $[BUDGET] budget ([%]%)

🔒 Privacy
  PII scanned: [N] items | Redacted: [N] | Patterns: [N] types
  Encrypted domains: [N] | Vault status: [locked/unlocked]
  Last git sync: [N]h ago

📈 State Changes (since last catch-up)
  Modified: [list of changed state files]
  Added: [N] items | Closed: [N] items
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

Scoped views:
- `/health connections` → connections section only
- `/health quality` → quality metrics (was `/eval`)
- `/health cost` → cost section (was `/cost`)
- `/health privacy` → full privacy disclosure (was `/privacy`)
- `/health changes [Nd]` → Personal State File changes between backup snapshots (was `/diff`)
- `/health reconnect <service>` → guided OAuth re-auth for a named service

### `/eval` (legacy alias → `/health quality`)
Still works. `/eval`, `/eval perf`, `/eval accuracy`, `/eval freshness` all route to the
appropriate `/health` sub-section. `/eval skills` remains independent (runs `eval_runner.py --skills`).

### `/eval skills`
Run `python3 scripts/eval_runner.py --skills`. Reads `state/personal_skills_cache.json` and renders
the Skill Health table: classification (broken / degraded / stable / healthy / warming_up),
success rate, zero-value rate, last value timestamp, wall-clock timing, and cadence status
(with reduction suggestion if consecutive_zero ≥ 10). Broken and degraded skills sort to
the top. Use this to decide whether to disable or cadence-reduce a skill via R7.

### `/eval effectiveness`
Claude-rendered summary (no Python required). Steps:
1. Read `state/catch_up_runs.yaml` (last 10 entries)
2. Read `state/personal_skills_cache.json` — count broken and degraded skills
3. Render the Effectiveness table and trend narrative:

```markdown
## Artha Effectiveness — Last 10 Catch-ups

| Date | Format | Engagement | User OIs | Corrections | Items Surfaced | Skills Broken |
|------|--------|-----------|----------|-------------|----------------|---------------|
| YYYY-MM-DD | std | 0.30 | 2 | 1 | 4 | 1 |

**Trends:**
- Mean engagement rate: 0.30 (synthetic example; target: 0.25–0.50) ✅
- R2 compression: NOT ACTIVE (need N more runs with engagement_rate)

**Recommendations:**
- [list any broken/degraded/stable skills with suggestions]
```

Note: entries where `engagement_rate` is `null` (no alerts generated that session) are
displayed as `—` in the Engagement column and excluded from the mean calculation.

### `/items`
Display all open action items from `state/open_items.md`. Groups:
```
━━ OPEN ITEMS ━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🔴 OVERDUE (deadline passed)
  OI-NNN [domain] [description] — due [date] ([N days overdue])

🟠 DUE SOON (≤7 days)
  OI-NNN [domain] [description] — due [date]

🟡 UPCOMING
  OI-NNN [domain] [description] — due [date]

🔵 OPEN (no deadline)
  OI-NNN [domain] [description]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] open items · [N] synced to Microsoft To Do
```
Also accepts: `/items add [description]` to interactively add a new local item (Artha asks: domain, deadline, priority, then appends to `open_items.md`). To Do sync remains held.

Markdown: `/items done OI-NNN` marks item done; `/items defer OI-NNN [days]` defers.

> **Anti-Sycophancy:** Closing a Work Open Item (WOI) requires a resolution context. If no WorkIQ signal corroborates the close, Artha will prompt: *"No WorkIQ confirmation found. Marking [user-confirmed] only. Close with unverified flag, or search for confirmation?"* This prompt cannot be suppressed — it fires whenever `confidence < [live]`.

### `/items quick`
Show only the 5-Minute task list from `state/memory.md → quick_tasks`. Quick display:
```
━━ ⚡ QUICK TASKS (≤5 min, phone-ready) ━━
• [QT-001] [domain] [description]
• [QT-002] [domain] [description]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] quick tasks · updated [time]
```
If `quick_tasks` is empty or not yet populated: "No quick tasks identified — run a catch-up to detect them."

---

### `/undo [domain]` — Restore Previous State (AFW-6)

Roll back the most recent state write for a domain using the pre-write snapshot stored in
`tmp/state_snapshots/`. Snapshots are taken automatically by `WriteGuardMiddleware` before
every state file write.

**Natural language triggers:** "undo", "undo the finance update", "roll back that health
change", "revert the last write to immigration".

**Usage:**
- `/undo` — undo the most recent write across all domains (shows a menu if multiple candidates)
- `/undo <domain>` — undo the most recent write to the named domain (e.g. `/undo finance`)

**Undo flow:**
```
"undo the finance update"
└── Find latest snapshot: tmp/state_snapshots/finance_<YYYYMMDDTHHmmss>.snap
└── Restore snapshot content → state/finance.md (atomic write)
└── Append to ~/.artha-local/audit.md: "UNDO: finance restored to <timestamp>"
└── Confirm: "✅ Restored finance state to <timestamp> (N chars)"
```

**When no snapshot exists:**
```
⚠ No snapshot found for domain 'finance'.
  Snapshots are created before every write. If no snapshot exists, the domain
  has not been modified this session or the snapshot expired (>24h retention).
```

**Snapshot retention:** Last 5 snapshots per domain; auto-pruned after 24 hours.
Snapshots are stored in `tmp/state_snapshots/` (gitignored — never committed).

**Safety constraints:**
- Only restores `state/*.md` files — never `tmp/`, `config/`, or vault files.
- Encrypted files (`*.md.age`) are snapshotted in their encrypted form; restoration
  writes back the encrypted bytes.
- `/undo` MUST NOT restore a pre-correction state (a snapshot taken before a Step 19
  user correction was applied). When a correction is applied, existing snapshots for
  that domain are superseded.

**Implementation:** `restore_latest()` in `scripts/lib/state_snapshot.py` and `write_atomic()` in `scripts/lib/state_writer.py`.

---

### `/bootstrap` and `/bootstrap <domain>`
Guided interview to systematically populate state files. Replaces empty/bootstrap placeholder data with real user-provided information.

**Usage:**
- `/bootstrap` — show all domains with population status, then select one to populate
- `/bootstrap <domain>` — jump directly to that domain's interview
- `/bootstrap quick` — rapid setup mode: collect only the 3–5 highest-priority fields per domain
- `/bootstrap validate` — re-run validation on all existing state files; report field gaps, format errors, and stale data without modifying anything
- `/bootstrap integration` — guided setup for a new data integration (Gmail, Calendar, Outlook, iCloud)

**Workflow:**
```
1. If no domain specified, display population status table:
   ━━ BOOTSTRAP STATUS ━━━━━━━━━━━━━━━━━━━━
   Domain          Status           Action
   immigration     ⚠ placeholder    /bootstrap immigration
   finance         ⚠ placeholder    /bootstrap finance
   kids            ✅ populated     —
   health          ⚠ placeholder    /bootstrap health
   ...
   ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

2. For selected domain:
   a. Read state file schema from prompts/<domain>.md
   b. Derive interview questions from schema fields
   c. Ask ONE question at a time — never dump a form
   d. Validate input:
      - Dates: must be ISO 8601 (YYYY-MM-DD)
      - Amounts: must be numeric
      - Required enum fields: offer valid options
   e. For sensitive fields (SSN, case numbers, account numbers):
      "This field is stored encrypted at rest. Enter your value:"
      Apply Layer 2 semantic redaction before writing
   f. After each domain section, confirm:
      "Here's what I'll save for [section]. Correct? [yes / edit / skip]"

3. Progress tracking:
   - Save progress per domain in memory.md → context_carryover
   - User can exit mid-interview: "Saved progress — resume with /bootstrap <domain>"
   - Already-answered fields preserved on resume

4. After writing:
   a. Run Layer 2 post-write verification (Step 8c)
   b. Update frontmatter: updated_by: user_interview (replaces 'bootstrap')
   c. Update last_updated timestamp
   d. Show completion summary:
      "✅ [domain].md populated: [N] fields written, verification passed"
   e. If domain is encrypted: vault.py read <domain> --json → edit in memory → vault.py write <domain> --expected-revision <token> → verify

5. Detection rules for population status:
   - `updated_by: bootstrap` → ⚠ placeholder
   - `updated_by: user_interview` or `updated_by: artha-catchup` with >5 populated fields → ✅ populated
   - File missing → ❌ missing
```

**`/bootstrap quick` — Rapid setup mode:**
```
Ask only the 3–5 highest-priority fields per domain (marked `priority: high` in each prompt schema).
Skip optional / enrichment fields entirely.
Suitable for first-run users who want to get started in under 10 minutes.
After completing all high-priority fields, summarize:
  "✅ Quick setup complete. You can deepen any domain with /bootstrap <domain>."
```

**`/bootstrap validate` — Validation-only mode:**
```
For each populated state file:
  1. Check required fields are present and non-empty
  2. Validate date formats (ISO 8601)
  3. Validate numeric fields (no units embedded in numeric values)
  4. Check for stale data (last_updated older than 180 days)
  5. Scan for residual bootstrap placeholders (e.g. "[TBD]", "placeholder")
  6. Run PII guard sanity check (no raw PII in encrypted-at-rest fields)
Output a report card — do NOT modify any files.
  ━━ VALIDATION REPORT ━━━━━━━━━━━━━━━━━━━━━
  Domain         Result   Issues
  immigration    ✅ OK    —
  finance        ⚠ stale  last_updated 210 days ago
  health         ❌ gaps  3 required fields missing
  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**`/bootstrap integration` — Add a new data integration:**
```
Present a menu of available integrations:
  1. Gmail / Google Calendar  (setup_google_oauth.py)
  2. Personal Outlook mail and calendar  (setup_msgraph_oauth.py)
  3. iCloud Mail / Calendar  (setup_icloud_auth.py)
  4. Canvas LMS  (canvas_fetch.py)
  5. Apple Health export (optional; `parse_apple_health.py`)
Guide user through the selected setup script with step-by-step prompts.
After completion, run the corresponding --health check and report status.
```

### `/dashboard`
Life dashboard — comprehensive system overview. Read from `state/dashboard.md` (rebuilt each catch-up).
```
━━ ARTHA DASHBOARD ━━━━━━━━━━━━━━━━━━━━━━━

📊 LIFE PULSE
Domain          Status    Alert   Last Updated
immigration     🟡        —       2 days ago
finance         🟡        —       2 days ago
kids            🟢        —       today
health          ⚪        —       never
[...all 17 domains...]

⚡ ACTIVE ALERTS (ranked by U×I×A)
1. [U×I×A=27] [domain] [description]
2. [U×I×A=18] [domain] [description]

📋 OPEN ITEMS: [N] total ([N] overdue · [N] due this week)
[Top 5 items by priority]

🏥 SYSTEM HEALTH
Context pressure: [green/yellow/red] | OAuth: [N/N healthy] | Last catch-up: [N]h ago
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### `/scorecard`
Run `scripts/scorecard_view.py` for the weekly Personal scorecard. Use `--format flash`,
`--format standard` (default), or `--format digest`. All three formats use Personal State only.
```
━━ LIFE SCORECARD ━━━━━━━━━━━━━━━━━━━━━━━━
Dimension               Score           Notes
System Health           [N]/5           [brief note]
Goals Progress          [N]/5           [brief note]
Action Backlog          [N]/5           [brief note]
Physical Health         [N]/5           [brief note]
Engagement Cadence      [N]/5           [brief note]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Overall: [N.N]/5    Week of [date]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
Overall is the average of the five Personal dimensions.

### `/relationships`
Relationship graph overview. Read `state/social.md`. Display:
```
━━ RELATIONSHIP PULSE ━━━━━━━━━━━━━━━━━━━━━
Close family:     [N/N on cadence]
Close friends:    [N/N on cadence | X overdue]
Extended family:  [N/N on cadence | X overdue]

🔴 Overdue reconnects:
  [Name] ([tier]) — [N] days since contact (target: [frequency])

📅 Upcoming (14 days):
  [Name]: [birthday/occasion] — [date]

⚡ Life events needing acknowledgment:
  [Name]: [event] ([N] days since detected)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### `/decisions`
View active decision log. Read `state/decisions.md`. Display all active decisions with ID, summary, and review trigger.
Optional: `/decisions DEC-NNN` for full detail of one decision.
Optional: `/decisions add` to interactively log a new decision (Artha asks for context, domains, alternatives).

### `/scenarios`
View and run scenario analyses. Read `state/scenarios.md`. Display:
```
━━ SCENARIO ENGINE ━━━━━━━━━━━━━━━━━━━━━━━━
WATCHING (not triggered):
  SCN-001: Workshop Enrollment — trigger: registration opens
  SCN-002: Bicycle Repair — trigger: a repair estimate is received

ACTIVE (triggered this session): [if any]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
`/scenarios SCN-NNN` runs a specific scenario analysis with current state data.

### `/goals leading`
Personal leading indicators are unavailable. This route is Work-only; when `scripts/work_reader.py`
is absent it answers exactly `Work is not included yet`. With Work present, read Work Goals and its reflection data. Display:
```
━━ GOAL PULSE + LEADING INDICATORS ━━━━━━━━
[GOAL NAME]  ████████░░  80%  ON TRACK
  Leading: [domain] — [indicator name]: [value] [trend ↑↓→] [status]

[GOAL NAME]  ████░░░░░░  40%  AT RISK
  Leading: [indicator]: [value]  ⚠️ [alert if triggered]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### `/diff [period]` (legacy alias → `/health changes`)
Run `python scripts/state_guard.py changes [Nd]` with the configured Artha interpreter.
The default compares the two newest State File backup snapshots. For `7d` or `30d`,
compare the newest snapshot with the last one at or before that period's start,
counting back from the newest snapshot. Report changed, new and missing Personal
State File names only. Do not inspect contents, use Git, include Work names, or
create a backup if no comparison is available.

### `/privacy` (legacy alias → `/health privacy`)
Still works. Show the current privacy surface. Display:
```
━━ PRIVACY SURFACE ━━━━━━━━━━━━━━━━━━━━━━━━
Encrypted at rest (age):
  ✅ immigration.md · finance.md · health.md · insurance.md
  ✅ estate.md · audit.md · vehicle.md · contacts.md

PII filtering accuracy (last 30 days):
  Scanned: [N] emails | Redactions applied: [N] | Patterns caught: [N]
  False positive rate: [N]% | False negative rate: estimated [N]%

Data flows to external services:
  Claude API:   email bodies + state excerpts (PII pre-filtered)
  Gemini CLI:   web research queries only (via safe_cli.py, PII scanned)
  Copilot CLI:  code queries only (via safe_cli.py, PII scanned)
  MS To Do:     open item descriptions (no PII policy: never store PII in titles)
  Gmail:        briefing emails to self only (sensitivity-filtered for sensitive domains)
  OneDrive:     encrypted state files at rest

Last encryption cycle: [timestamp from vault.py status]
Vault lock state: [locked|unlocked]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
Read PII stats from `health-check.md → pii_footer` (aggregated over rolling 30 days). Read vault state from `vault.py status`.

### `/teach [topic]`
Domain-aware explanation using the user's own data as context. `[topic]` can be a concept, acronym, or question.

**Examples:**
- `/teach EAD` → explains Employment Authorization Document using current immigration state
- `/teach priority date` → explains USCIS Visa Bulletin priority dates using actual PD from immigration.md
- `/teach [category]` → explains a visa category with case context from state files
- `/teach compound interest` → explains with reference to actual account values from finance.md

**Format:**
```
━━ TEACH: [topic] ━━━━━━━━━━━━━━━━━━━━━━━━━
[2–4 paragraph explanation in plain English]
[What this means for YOUR situation (using state file data):]
  • [Specific implication 1]
  • [Specific implication 2]
[Related: [linked concept if relevant]]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
If topic is immigration-related, load `state/immigration.md` for context (even if encrypted — decrypt first).
If topic is finance-related, load `state/finance.md`.
If topic not recognized: "I don't have specific state data for '[topic]' but here's a general explanation: [...]"

### `/power`
**Power Half Hour** — focused 30-minute session. Artha becomes a rapid-fire action assistant:
1. Lists all open items due ≤7 days (ordered by U×I×A score)
1.5. **Goal Check:** Surface any active goals where `next_action_date` is today or past, OR where `last_progress` > 30 days. Max 2 lines. Synthetic example: "⚡ G-NNN next action overdue ([next action] was due [day]). G-NNN still parked [N]d." If all goals are healthy, skip silently (UX-1).
2. Presents each item with FNA annotation
3. For each item: "Done / Defer / Escalate / Skip?"
4. Executes approved actions (email draft, calendar event) with minimal friction
5. At completion: "Power Hour complete — [N] items resolved, [N] deferred"
Log session to `~/.artha-local/audit.md` as `POWER_HOUR | [timestamp] | items_handled: [N]`

---

### `/content` — Content Namespace (replaces `/pr` and `/stage`)

> **Requires:** `enhancements.pr_manager: true` (activate via `/bootstrap pr_manager`)
> **State files:** `state/pr_manager.md`, `state/gallery.yaml`

**`/content`** or **`/content calendar`** — Content calendar with suggested topics and scores.
Show threads and posting targets only when set in `state/pr_manager.md` or local settings.
Run: `python3 scripts/pr_manager.py --view`
```
━━ 📣 CONTENT CALENDAR ━━━━━━━━━━━━━━━━━━━━━━━━
Moment                     Platforms       Thread   Score
────────────────────────────────────────────────────────
🟠 Open studio (Oct 4)    Newsletter   Sketchbook   0.92
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**`/content threads`** — Narrative thread progress: last post, cadence, reception trend per thread.
Run: `python3 scripts/pr_manager.py --threads`

**`/content voice`** — Display active voice profile: tone, language, AVOID list, signature elements.
Run: `python3 scripts/pr_manager.py --voice`

**`/content history [year]`** — Post history. Read `state/pr_manager.md → Post History`.

**`/content draft <platform> [topic]`** — Create a draft for `<platform>`. Topic is optional.
> Requires: `enhancements.pr_manager.compose: true`

Platform shorthands: `li` → `linkedin`, `fb` → `facebook`, `ig` → `instagram`, `wa` → `whatsapp_status`

1. Run: `python3 scripts/pr_manager.py --draft-context <platform>` → get JSON context
2. Generate 1 clean variant in-context
3. Apply 3-gate PII firewall (context sanitization + pii_guard.py + human review)
4. On approval: `python3 scripts/pr_manager.py --log-post <platform> "<topic>" <thread_id> <score>`

**`/content cards`** — List active cards by status (seed/drafting/staged/approved).
Load `state/gallery.yaml`, filter `status ∈ {seed, drafting, staged, approved}`.

**`/content preview <topic>`** — Show full card. Fuzzy-matches topic in card title or subject.
Display: occasion, event date, status, platform drafts, PII flags.

**`/content approve <topic>`** — Mark card approved; emit copy-ready content per platform.
Fuzzy-matches topic. If multiple match → ask for disambiguation.

**`/content expand <topic>`** — Generate full draft for an existing seeded card.
If no card found: "No card found for that topic — say `/content draft [platform] [topic]` to create one."

**`/content posted <topic> <platform>`** — Log post as published; update platform draft status.

**`/content dismiss <topic>`** — Archive card without posting. Moves to `dismissed` status.

**`/content archive [year]`** — Browse historical gallery from `state/gallery_memory.yaml`.

**Fuzzy matching:** When topic is provided, search `state/gallery.yaml` for topic in card title or
subject. Single match → proceed. Zero or multiple → ask for disambiguation. Machine IDs
(e.g., `CARD-SEED-FESTIVAL-2026`) still work for precision.

**Legacy aliases (all still work):**
- `/pr` → `/content calendar`
- `/pr threads` → `/content threads`
- `/pr voice` → `/content voice`
- `/pr history` → `/content history`
- `/pr draft <platform>` → `/content draft <platform>`
- `/pr moments` → `/content calendar` (moments view)
- `/stage` → `/content cards`
- `/stage preview <ID>` → `/content preview <topic>`
- `/stage approve <ID>` → `/content approve <topic>` (ID still works for precision)
- `/stage draft <ID>` → `/content expand <topic>`
- `/stage posted <ID> <platform>` → `/content posted <topic> <platform>`
- `/stage dismiss <ID>` → `/content dismiss <topic>`
- `/stage history [year]` → `/content archive [year]`

---

### `/radar` — AI Trend Radar (PR-3)

> **State file:** `state/ai_trend_radar.md`
> **Signal output:** `tmp/ai_trend_signals.json`

These are manual Radar commands. Writable `brief` separately shows up to three
new ideas from its own admitted Gmail newsletters and RSS, without updating
Radar State or drafting a post. See [settings](../docs/settings-reference.md).

**`/radar`** — Display current AI trend signals.
1. Read `tmp/ai_trend_signals.json`.
2. If file absent or `signal_count == 0`: run `/radar run` inline to pull fresh signals first.
3. Otherwise display in table format:
```
━━ 📡 AI TREND RADAR ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Generated: <generated_at>  |  <signal_count> signals

 #  Score   Category        Topic
──────────────────────────────────────────────────────────────
 1  0.20  [technique]     How to Do AI-Assisted Engineering
 2  0.15  [model_release] GPT-5 launches...
...
Topics of interest: [synthetic topic A], [synthetic topic B], [synthetic topic C]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```
4. Flag any signal where `try_worthy: true` with a `⚡ TRY` badge.
5. Show current topics from `state/ai_trend_radar.md → topics_of_interest`.

**`/radar topic list`** — Show all topics in the Interest Graph (from `state/ai_trend_radar.md → topics_of_interest`).

**`/radar topic add <name>`** — Add a new topic to the Interest Graph.
1. Prompt for keywords (comma-separated) if not provided.
2. Append to `state/ai_trend_radar.md → topics_of_interest` with today's date, `boost: 0.3`, `source: manual`.
3. Confirm: "Added topic '<name>' to radar Interest Graph."

**`/radar topic remove <name>`** — Remove a topic from the Interest Graph.
1. Find entry in `state/ai_trend_radar.md → topics_of_interest` matching the name (case-insensitive).
2. Remove and confirm: "Removed topic '<name>' from radar Interest Graph."

**`/radar run`** — Pull fresh signals (calls `artha_run_skills("ai_trend_radar")` via MCP if available, or instructs user to run `python3 -c "from pathlib import Path; from scripts.skills.ai_trend_radar import get_skill; get_skill(Path('.')).pull()"`).

---

# ── Work OS Commands ──────────────────────────────────────────────────────
# Namespace: /work
# Surface: work domains only (state/work/*), never personal state
# Bridge reads: state/bridge/personal_schedule_mask.json ONLY
# Implementation: scripts/work_loop.py, scripts/work_reader.py

If `scripts/work_reader.py` is absent, every Work route answers exactly `Work is not included yet`;
do not import, read Work State, or run Work commands.
Use the journaled Work scripts for writes; never edit Work State with file tools.
`work:` lists the primary Work commands without reading state (`scripts/work_reader.py --command :`).
Read-path entries: `scripts/work_reader.py --command work|prep|sprint|people|memo|review-prep|health`.
`work remember <text>` uses `scripts/work_notes.py --remember "<text>"`.

### Standard work map (all Work commands)

`state/work/work-map.yaml` lists every work program with its role, status, workstreams, owners, meetings, documents
and live queries. No Work command has its own list of programs.

- **Read:** start every Work command with `scripts/work_reader.py --command context`. It prints all programs with live
  counts and warnings, and names the files with the details. Script commands print it themselves. Show each ⚠ line.
- **Refresh:** `work refresh` runs every query in the map (Azure DevOps and Kusto, read-only) into
  `state/work/live-sources.md`, and prints the Microsoft 365 questions for the chat to ask. Save the summary of those
  answers on stdin with `scripts/work_reader.py --command findings --ingest -`.
- **Keep it right:** when the last confirmation is more than 4 days old, refresh requests confirmation
  through the configured question folder, if available. The next refresh applies its answer. A new
  program is one more entry and needs no code. A change that breaks a working query is not used, an unusable answer
  changes nothing, and a query that keeps failing is reported in the next question.
- **Owner changes:** "add program X, I support it" runs `scripts/work_reader.py --command program-add --query "X"
  --context "support"`; "program X has ended" runs `--command program-end --query "X"`. The configured confirmation route is asked for
  the details of a new program. "I handed over X" runs `program-add` with `--context "handed over"`: X stays in the map
  for reference, but briefings, weekly priorities and questions treat it as someone else's work.
- Never edit the map with file tools.

## `/work` — Full Work Briefing
Reads all work domains. Produces a structured briefing: meeting count, comms needing response, sprint health, boundary score, recommended next move, and a prioritized My Actions list drawn from the last 7 days of meeting transcripts.
- Reads pre-computed state only (§3.8). Never invokes connectors inline.
- Includes data freshness footer: "Last refresh: [timestamp] ([age])".
- If state is older than staleness threshold, emits warning.

**§ My Open Actions (always last section of `/work` output):**
Sourced from `tmp/work_actions.json` (populated by WorkIQ meeting-actions fetch).
If file is missing or stale (>24h), emit: `⚠️ Actions list stale — re-run work refresh to update`.
Output format:
```
§ My Open Actions  [N total · pulled from last 7 days of transcripts]

🔴 Critical
- [action] — from: [meeting], [date]

🟡 Leadership-Visible
- [action] — from: [meeting], [date]

⚪ Hygiene
- [action] — from: [meeting], [date]
```
Rules:
- Show all 🔴 items always (no cap)
- Show top 5 🟡 items (oldest first within tier)
- Show top 3 ⚪ items only (suppress noise)
- If 0 actions across all tiers: emit `✅ No open actions found in last 7 days`

## `/work pulse` — 30-Second Status Snapshot
Reads `state/work/work-summary.md` only. Meeting hours today, top comms item, boundary score.

## `/work prep` — Meeting Preparation
Reads work-calendar, work-people, work-notes. Shows next 2-4 hours of meetings sorted by readiness score (lowest first). Includes attendee context, open threads, preparation gaps, carry-forward items from recurring meetings.

**Output format:**
- Meeting list sorted by readiness (lowest score first)
- For each meeting: attendees with org context, open threads, recommended talking points
- Carry-forward items from prior occurrence (if recurring)

**Asks section (FR-32.5 retrofit):**
After the meeting list, emit an explicit Asks block:
```
§ Asks I Need to Make This Session
| Ask | To | By | Done-looks-like |
|-----|----|----|----------------|
| [ask] | [person] | [date] | [observable outcome] |
```
Pull Asks from work-open-items where `ask_owner` = other person. If none, emit `✅ No outstanding Asks`.

## `/work sprint` — Delivery Health
Reads work-projects. Sprint health, delivery feasibility, program status, and executive summary.

**Output format (FR-32.5 retrofit — Impediments/Blockers/Asks taxonomy):**

```
§ Executive Summary (2–3 sentences)
[Overall sprint health, top risk, one headline number]

§ Wins (this sprint)
- [win] — [evidence]

§ Impediments (slow-downs, not yet blockers)
- [impediment] — Owner: [alias] — Impact: [description]

§ Blockers (stop-the-line: work halted until resolved)
- [blocker] — Owner: [alias] — Escalation: [yes/no] — Due: [date]

§ Asks (actions needed from someone else)
| Ask | To | By | Done-looks-like |
|-----|----|----|----------------|
| [ask] | [alias] | [date] | [outcome] |

§ Program Status
| Program | Status | Trend | DFS | Next Milestone |
|---------|--------|-------|-----|----------------|
| [program] | 🟢/🟡/🔴 | ↑/→/↓ | [score] | [date: desc] |
```

Terminology:
- **Impediment**: slows progress but not blocking entirely (process friction, late reviews, resource contention)
- **Blocker**: work has stopped — escalation or decision needed to unblock
- **Ask**: specific request to a named person, with a deadline and a done-looks-like

## `/work return [window]` — Absence Recovery
Reads work-calendar, work-comms, work-projects, work-notes. Context recovery after PTO/travel/sick. Shows what changed, what is waiting, what is resolved, who needs response first.

## `/work review-cycle` — Review Evidence Assembly
Reads work-career, work-projects, work-comms, work-calendar, work-accomplishments. Surfaces accomplishments and evidence mapped to review goals. The accomplishment ledger provides the chronological source of truth with impact ratings and program tags.
`/work review` is also supported.

## `/work people <name>` — Person Lookup
Reads work-people. Org context, collaboration history, meeting frequency, communication patterns.

## `/work docs` — Recent Work Artifacts
Reads work-notes. Recently active documents, Loop pages, shared artifacts.

## `/work bootstrap` — Guided Setup
Two modes:
1. **Cold-start interview** (`setup_completed: false`): 12 questions including PII keyword seeding (§15.5).
2. **Warm-start import** (`/work bootstrap import`): historical data ingestion.

## `/work health` — Connector & Policy Health
Work-specific diagnostics: connector status, token freshness, cache age, redact_keywords validation, provider availability, bridge schema health.

**Query registry health** (added as sub-check):
- Count queries by confidence tier (HIGH / MEDIUM / LOW)
- Flag queries with `Validated: Pending` — these have never been live-tested
- Flag queries last validated >90 days ago
- Report any recent runtime errors from `state/work/query-errors.log`
- Show gap coverage: addressable vs blocked question count

## `/work notes [meeting-id]` — Post-Meeting Capture
Reads work-calendar, work-people, work-notes. Prompts for decisions and action items. Generates follow-up package.

## `/work decide <context>` — Decision Support
Reads work-career, work-projects, work-people, work-notes, work-decisions. Phase 3.

## `/work live <meeting-id>` — Live Meeting Assist
Reads work-calendar, work-people, work-notes, work-projects. Phase 2.

## `/work review-cycle-prep` — Performance Review Preparation
Reads work-performance, work-career, work-projects, work-people, work-accomplishments. Goal progress, evidence summary, manager pivot log.
`/work review-prep` is also supported.
- Accomplishment ledger filtered by review cycle date range + program + impact level
- OPEN items surfaced as risks/blockers to address before submission
- `--skip` — skip-level optimized narrative
- `--calibration` — third-person calibration defense brief (§7.6)
- `--final` — full review season packet
- `--narrative` — impact-framed review narrative

## `/work sources [query]` — Data Source Lookup
Reads work-sources. Browse or search the curated data source registry.

## `/work sources add <url> [context]` — Register Data Source
Writes to work-sources. Registers a new dashboard/query/report with context.

## `/work newsletter [period]` — Newsletter Draft
Reads work-projects, work-career, work-decisions, work-performance. Phase 2.

## `/work deck [topic]` — Leadership Presentation
Reads work-projects, work-career, work-sources, work-performance. Phase 2.

## `/work memo [period]` — Status Memo
Reads work-projects, work-decisions, work-performance. Via Narrative Engine.
- `--weekly` — auto-drafted weekly status memo (Phase 1)
- `--decision <id>` — decision memo from work-decisions (Phase 3)
- `--escalation <context>` — escalation note with options framing (Phase 3)

## `/work talking-points <topic>` — Talking Points
Reads work-calendar, work-projects, work-people, work-performance. Phase 3.

## `/work refresh` — Live Connector Refresh
Executes full Work Operating Loop (§8.5) with live network I/O. Reports per-provider freshness afterward. This is the only command that invokes connectors inline.
Repeat the refresh CLI's first result line verbatim before any summary. It states what
was saved and what was not. Never report a failed or refused refresh as a success,
even if the command shows an existing Work Briefing or some sources were saved.

## `/work query <question>` — Registered Query (Kusto Data)
Matches `<question>` to the query registry (`state/work/golden-queries.md`).
If a match is found and an optional query runner is configured, runs the validated KQL and returns
the answer with a **Data Card** showing: query used, source cluster/db, data freshness,
confidence level, caveats. If no match, composes ad-hoc KQL from `work-kusto-catalog.md`.
- `--query-id <id>` — run a specific configured query by ID
- `--list` — list all registered queries
- `--audit` — show confidence breakdown, pending validations, stale queries
- Every response includes a Data Card footer for full transparency
- Requires network access to the configured Kusto cluster
- Without a query runner, the terminal command explains what is needed. Use `work sources` for
  saved sources or `work refresh` for already configured map queries.
- Phase: Active (registry-based, extensible)

**Learning behavior:** When an ad-hoc query (not from registry) successfully answers a
question, flag it as a registry candidate. If the same pattern is used 2+ times,
prompt to formalize it into the registry.

## `/work promo-case` — Career Evidence Assessment
Reads work-project-journeys, work-performance, work-people, work-career, and work-accomplishments. Summarizes outcomes, supporting evidence for each goal, and gaps to address. Use the review criteria in Work State when present.

## `/work promo-case --narrative` — Career Evidence Narrative
Drafts `state/work/work-promo-narrative.md` from the accomplishment record, project history, and other career evidence. Include outcomes and citations to supporting material. The draft is for review and is never submitted automatically.

## `/work journey [project]` — Project Timeline View
Reads work-project-journeys. Shows long-running program timeline: milestones, evidence citations, scope expansion arc, before/after state. `[project]` filters to a single program or shows all. Phase 3.

## `/work products` — Product Knowledge Index
Lists all products in the taxonomy tree with: name, layer (application, platform, or tooling),
status, owning team, and active projects. Reads `state/work/work-products.md`.
- `/work products <name>` — show deep product knowledge file (`state/work/products/<slug>.md`)
- `/work products add <name>` — interactively create a new product entry (index + deep file)
- Trigger-loaded: not fetched on every briefing; loaded when meeting prep or query references a product
- Phase: Active

## `/work code <question>` — Code Search
Routes code-level questions to a code-search MCP for ADO repo search.
Read the repositories from the configured Azure DevOps project.
- `work code <question>` — natural language code search
- `work code <symbol>` — symbol lookup (class, method, function)
- Requires a code search server configured in `.vscode/mcp.json`
- The terminal command explains how to configure code search; it does not call the AI client's server.
- Falls back to the query registry if the code search server is unavailable
- Phase: Active

## `/work remember <text>` — Instant Micro-Capture
Appends `<text>` to `state/work/work-notes.md` with `[quick-capture YYYY-MM-DD]` marker and timestamp. Processed by work-learn on next refresh cycle (fact extraction, keyword linking, org-calendar detection for `org-calendar:` prefix). Input is PII-scanned before write. Phase 2.

## `/work reflect` — Reflection Loop (Multi-Horizon Planning & Review)
Auto-detects which horizon is due (daily/weekly/monthly/quarterly) and runs the full
sweep → extract → score → reconcile → synthesize → draft pipeline.

**Before anything else:** run the Step 0 capability and write-path check in `config/reflect-protocol.md`
(missing Q1/Q2 tools or Work privacy drift means stop; never write `state/work/` with file tools).

**MANDATORY in LLM context:** Before writing any state, you MUST execute the
Work data collection protocol in `config/reflect-protocol.md`. This requires all six
protocol queries for the exact reflection window: emails (Q1), meetings (Q2), incidents (Q4),
and SharePoint activity (Q6) via configured work assistants or authorized source connectors;
ADO work items (Q3) via configured Azure DevOps MCP or Azure CLI; and Teams messages (Q5)
via Teams MCP. Follow the protocol's coverage and close gates; never infer results from missing sources.
Run full closes in agent context: the standalone Python reflection engine cannot ingest
the query results or enforce the Q1/Q2 close gate, so its full-close command refuses to
run. Read-only `--status` and `--audit` remain available from the script.
- `/work reflect daily` — force daily close
- `/work reflect weekly` — force weekly reflection
- `/work reflect monthly` — force monthly retrospective
- `/work reflect quarterly` — force quarterly review
- `/work reflect --status` — show last close times and which horizons are due
- `/work reflect --ingest -` — validate agent-collected Q1–Q6 results sent as JSON on stdin and publish `reflect-current.md` and the Tier 2 artifact; schema in `config/reflect-protocol.md` Step 4. **`enrolled: false` is normal and never blocks a reflection; do not ask for enrollment or work bootstrap.** `--status` says whether a result can be saved.
- `/work reflect --audit` — show reflection audit log with sequence numbers
- `/work reflect --compact` — reports how many reflections are kept; it deletes nothing
- `/work reflect --tune` — interactive scoring calibration (5 pairwise comparisons)
- `/work reflect --backfill` — run historical backfill from work-scrape corpus
- `/work reflect --backfill-review` — interactive validation of backfilled data
- `deep reflect` — **Research Mode** (opt-in, explicit only): runs a 4-pass deep investigation (primary signal → corroboration → cross-signal → external context) before any state write. Activates when user says "deep reflect", "reflect --days 30", or asks a causal question ("why did X happen?"). Max 300s. Sufficiency Gate enforces tier minimums: `[signaled]` for new entries, `[live]` for closes. See `config/reflect-protocol.md §DC-6` for full protocol.
- Phase: Active

## `/work weekly-priorities` — Weekly Team Priorities Post
Generates your top-N weekly priorities post for the team (weekly).
Reads work-goals, work-projects, work-open-items, work-performance. Synthesizes the highest-impact
items into a crisp, copy-pasteable list for Teams.

**Workflow:**
1. `work weekly-priorities` — generate draft from current work state (auto-triggered on the posting day's briefing)
2. Review and edit the draft
3. `work weekly-priorities approve` — marks as posted, logs to the weekly priorities file in `state/work/`
   - Save with JSON on stdin, the only allowed way: `scripts/work_reader.py --command weekly-priorities --ingest -` with
     `{"draft": "text"}`, after the owner posted it `{"approve": true}`, or for missed weeks `{"weeks": [...]}`.
   - Leave out programs whose role in the work map is "handed over".
   - Earlier weeks: the weekly priorities `-archive` file in `state/work/` when it exists, otherwise the weekly priorities file itself. An
     original post is a plan, not proof of delivery; a line marked "inferred" is never a result.
4. Copy the approved text to Teams

**Sub-commands:**
- `work weekly-priorities` — generate this week's draft
- `work weekly-priorities approve` — mark current draft as posted (updates `last_posted`)
- `work weekly-priorities history` — show last 4 weeks of weekly priorities posts
- `work weekly-priorities edit <n> <new text>` — replace priority #n with new text before approving

**Configuration:** `user_profile.yaml → work.weekly_priorities`
- `top_n`: number of priorities (default 5)
- `day`: posting day
- `time`: posting deadline
- `channel`: where to post (default teams)

**Briefing integration:** When `weekly_priorities_due = true`, the posting day's briefing
automatically includes a §8.14 weekly priorities block after the Week Ahead section.
The block contains a ready-to-post draft — no separate command needed unless you
want to regenerate or edit.

**Natural language triggers:** "weekly priorities", "what should I post",
"my top 5 for the week", "team priorities post"

- Phase: Active

## Optional extensions

Optional extensions may add live dashboard commands. Ordinary Work commands run without them.

## `/work scope` — Ownership Areas & Next Actions
Reads `state/work/work-scope.md`. Displays all active ownership areas with priority tier,
co-owner, current next action, and leadership visibility flag. This is the "full scope dump" that
feeds weekly priorities generation and review evidence assembly.

**Display format:**
```
━━ YOUR SCOPE ━━━━━━━━━━━━━━━━━━━━━━━━━━━━
P0  [Program-A]               → [next action]
P1  [Program-B] ([colleague]) → [next action]
P2  [Program-C]               → [next action]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[N] areas · Updated [date]
```

**Sub-commands:**
- `work scope` — display all active areas with next actions
- `work scope update <area> <next action>` — update the next action for an area
- `work scope add <area>` — interactively add a new ownership area
- `work scope remove <area>` — archive an area (moves to evolution log)
- `work scope history` — show the area evolution log (additions, removals, priority changes)

The terminal `scripts/work_reader.py --command scope` shows the program map.
It does not edit ownership areas or show their history; use the documented `program-add`
and `program-end` terminal commands to change the program map.

**Integration points:**
- **Weekly priorities** (§8.14): scope areas are the primary input for weekly priority generation
- **Review prep**: scope breadth feeds the "scope expansion arc" evidence
- **Work briefing**: scope areas inform the domain coverage in morning briefings
- **Reflection loop**: weekly reflections reconcile scope vs actual time spent

- Phase: Active

---

## `/work standup` — Daily Stand-Up Generator (FR-32.4)

Generates a formatted stand-up update from accomplishments and open items. No live queries — reads cached state only. Completes in < 2 seconds.

**Natural language triggers:** "standup", "what's my standup", "generate standup", "daily update", "what did I do yesterday", "what's happening today"

**Input sources (in order):**
1. `state/work/work-accomplishments.md` — entries from last 2 calendar days
2. `state/work/work-open-items.md` — Critical + Active This Week sections
3. `state/work/work-weekly-plan.md` — Focus Outcomes for current week (if file exists)
4. `state/work/reflect-current.md` — active incidents, Sev-2+ only

**Output format:**
```
━━ STANDUP — [DAY, DATE] ━━━━━━━━━━━━━━━━━━━━━━━
✅ DONE
  • [Action verb + outcome] ([program]) — [name-drop if cross-team]
  • [Action verb + outcome] ([program])

⏩ TODAY / TOMORROW
  • [Action verb + planned outcome] ([program]) — [by when if deadline]
  • [Action verb + planned outcome] ([program])

⛔ BLOCKERS (if any)
  • [Blocker description] → waiting on [person/team]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
~[N] words
```

**Format rules:**
- Action verbs first — never start with "I" or passive voice
- Name the person and team explicitly when known, not just "unblocked dependency".
- Skip calendar/admin entries unless they produce an artifact or decision
- Include cross-team deliverables even if small — they signal coordination
- Max 120 words total
- Blockers: surface as explicit items, not buried in body text
- No corporate speak: "drove alignment" → "agreed on X with Y"

**Sub-commands:**
- `work standup` — default box-format output
- `work standup teams` — plain text (no box drawing), Teams chat paste-ready

- Phase: Active (Phase 1 — prompt-routed; Phase 2 — thin `cmd_standup()` dispatch in `work_reader.py`)

---

## `/work plan` — Weekly Planning Command (FR-32.3)

Generates a 3-I-filtered weekly plan from open items and goals. Saves to `state/work/work-weekly-plan.md` on confirmation.

**Natural language triggers:** "plan my week", "what should I focus on this week", "weekly planning", "set up this week", "what's my plan for the week", "work plan"

**Input sources:**
1. `state/work/work-open-items.md` — Critical + Active This Week sections
2. `state/work/reflect-current.md` — current week, active programs
3. `state/work/work-goals.md` — active goals and OKRs
4. `state/work/work-summary.md` — active programs, Sev-2 incidents

**3-I Filter:** Each candidate item scored: Important (serves active goal?) + Impactful (moves the needle for stakeholders?) + Irreversible (cost of delay?). Score ≥ 2/3 → Focus Outcome. Score 1/3 → Background. Score 0/3 → Won't Do. Any active Sev-2+ incident auto-qualifies regardless of score.

**Output format:**
```
━━ WEEK PLAN — [Week of DATE] ━━━━━━━━━━━━━━━━━━━━━━━
Current week: [W-NN] | Active programs: [list]

🎯 FOCUS OUTCOMES (≤4, 3-I ≥ 2/3)
  1. [Outcome] [WOI ref] [3-I score: ●●○]
  2. [Outcome] [WOI ref] [3-I score: ●●●]

📋 ASKS THIS WEEK
  Who            What needed           By when
  [Person]       [Specific ask]        [Date]

🚫 WON'T DO THIS WEEK
  • [Item] — [1-line reason: deferred/delegated/not-now]

📌 BACKGROUND (doing if time, 3-I = 1/3)
  • [Item]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Persistence:** After user confirms ("looks good" / "save it"), plan is written to `state/work/work-weekly-plan.md`. If a current-week plan exists, command shows it first and asks: "Want to revise or add to this?"

- Phase: Active (Phase 1 — LLM-routed; Phase 2 — thin `cmd_plan()` dispatch in `work_reader.py`)

---

## `/work 11 [person]` — 1:1 Update Drafter (FR-32.6)

Drafts a manager 1:1 update organized by workstream with urgency-first ordering. Optional `[person]` argument loads that person's relationship card for tailored "To be discussed" section.

**Aliases:** `work:11`, `work:manager`, `work 11 [person]`, "prep my 1:1", "1:1 update", "manager update", "prep for my sync with [name]"

**Input sources:**
1. `state/work/work-accomplishments.md` — since last 1:1 (default: last 7 days)
2. `state/work/work-open-items.md` — active WOIs with urgency flag
3. `state/work/work-weekly-plan.md` — Focus Outcomes and Asks for current week
4. `state/work/people/<alias>.md` — relationship card (if [person] specified and card exists)
5. `state/work/reflect-current.md` — active incidents and risks

**Output format:**
```
━━ 1:1 UPDATE — [Person] · [Date] ━━━━━━━━━━━━━━━

📋 EXECUTIVE SUMMARY
  [2 sentences: biggest win + biggest risk since last 1:1]

**🚀 [PROGRAM 1]** [status emoji]
  Status: [New / WIP / Next up / Queued up / Action]
  [2-3 bullets: what happened, what's next, name-drops]

[...repeat per active workstream, urgency-first order...]

🙋 ASKS OF [Person]
  • [Specific ask — owner + timeline + done-looks-like]

💬 TO BE DISCUSSED
  • [Their known priorities / concerns from people card]
  • [Open questions needing their input]

🏆 WINS SINCE LAST 1:1
  • [Win with name-drop and metric if available]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

**Status vocabulary** (exactly these terms): `New` · `WIP` · `Next up` · `Queued up` · `Action`

- Phase: Active (Phase 1 — LLM-routed; Phase 2 — thin `cmd_11()` dispatch in `work_reader.py`)

---

## `career` — Career planning

Manages the active job search campaign: evaluates job descriptions, tracks the application pipeline, generates tailored CV PDFs, and seeds interview prep. Requires `state/career_search.md` and `~/.artha-local/cv.md` (outside repo — never committed).

Natural language triggers: "career eval", "evaluate this JD", "career tracker", "what's my pipeline", "generate CV", "career pdf".

**Active when:** A goal with `category: career` and `status: active` exists in `state/goals.md`.

### `/career eval <URL|JD text>` — Evaluate a Job Description

Full A–G evaluation of a job posting against the campaign profile and CV.

**Flow:**
1. JD ingestion: navigate URL via browser or accept pasted text
2. JD content validation: verify it's a real JD (not auth wall / login page)
3. Packet extraction: `job_packet` (from JD) + `candidate_packet` (from `~/.artha-local/cv.md`) + `context_packet` (from immigration / finance state)
4. Pre-evaluation confirmation gate: "Ready to evaluate: {title} @ {company} ({location}) — Proceed? [Y/n]"
5. Pre-screen: hard dealbreaker check (from the campaign profile) + location mismatch flag
6. A–G block evaluation per `prompts/career_search.md`
7. Write report to `briefings/career/{NNN}-{company}-{date}.md`
8. Append tracker row to `state/career_search.md` Applications table
9. Propose PDF generation (auto-proposed if score ≥ 4.0)

**Evaluation blocks:**
- **A** — Archetype Classification: detect primary archetype(s) from JD signals
- **B** — CV Match: requirement-to-CV mapping with gap analysis
- **C** — Compensation Assessment: stated vs. comp_floor; total comp estimate
- **D** — Culture & Team Fit: leadership signals, eng culture, growth environment
- **E** — Personalization Plan: per-JD CV and cover letter customization strategy
- **F** — Interview Prep: STAR story bank entries relevant to this role
- **G** — Composite Score & Recommendation: weighted 6-dimension score (1–5)

**Scoring dimensions (weights from `state/career_search.md`):**
- CV Match: 0.30 · North Star: 0.20 · Compensation: 0.15 · Culture: 0.15 · Level Fit: 0.10 · Red Flags: 0.10

**Output:**
```
━━ Evaluation: [target role] @ Example Co ━━━━━━
Archetype: [archetype] (Primary) · [archetype] (Secondary)
Score: 4.2/5 · Recommendation: ✅ Apply
B CV Match:      4/5  Strong requirement alignment
C Compensation:  4/5  Estimated $[X]K–$[Y]K TC (above floor)
D Culture:       4/5  [culture note]
E North Star:    5/5  [north-star note]
F Level Fit:     4/5  [level]-equivalent; verify IC vs management track
G Red Flags:     4/5  [open questions to confirm]
Report: briefings/career/001-example-co-YYYY-MM-DD.md
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### `/career tracker` — Application Pipeline View

Reconciles `state/career_search.md` frontmatter summary block and renders the Applications table with status counts.

**Output:**
```
━━ Career Pipeline ━━━━━━━━━━━━━━━━━━━━━━━━━
Status counts:  Evaluated: N · Applied: N · Interview: N · Offer: N
Average score:  N.N/5 (over evaluated + applied)
Velocity:       N apps/week (target: 3/week)
─────────────────────────────────────────────
# | Date | Company | Role | Score | Status | PDF
[table rows]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
```

### `/career pdf <NNN>` — Generate Tailored CV PDF

Invokes `CareerPdfGenerator` skill for report number NNN.

**Flow:**
1. Read evaluation report (`briefings/career/NNN-*.md`) for Block E personalization plan
2. Read `~/.artha-local/cv.md` for base CV content
3. Read `templates/cv-template.html` for layout (Space Grotesk + DM Sans fonts)
4. Inject JD keywords into CV sections (ATS optimization)
5. Render HTML → PDF via Python Playwright (`page.pdf()`)
6. Save to `state/career/{company-slug}/cv-{company-slug}-{date}.pdf`

Rendering uses an offline Chromium context with document JavaScript disabled; local fonts remain available.

**Prerequisite:** `playwright install chromium` (one-time; preflight check validates Chromium binary).

### `/career scan` — Portal Scan

Scans configured ATS portals (Greenhouse, Ashby, Lever) for new matching listings.
Trigger: manual (`/career scan`) or scheduled via `CareerSearchAgent`. New matches appear in `state/career_search.md` Pipeline section.

Config: `config/career_portals.yaml` (per-company `enabled:` flag). TTL: 72h per portal.

### `/career apply <NNN>` — Record Submission

Transitions tracker row `Evaluated` → `Applied` for report NNN. Records timestamp, portal used, referrer (if any). Auto-closes the matching sponsorship-verify open item when present. Emits `career_apply` trace event.

Usage: `/career apply 001 --portal greenhouse --referrer "R. Smith"` — portal + referrer are optional.

Invocation: `python3 scripts/career_apply.py <NNN> [--portal X] [--referrer "Name"] [--notes "..."]`.

### `/career cover <NNN>` — Generate Cover Letter

Authors a 1-page ATS-safe cover letter for report NNN using the Block E personalization plan + Block B CV-match evidence + proof points from `~/.artha-local/article-digest.md`. Output: `briefings/career/{NNN}-cover-letter.md` plus `state/career/<company>/cover-{slug}-{date}.pdf`. Hash-sidecar idempotent — same rendered HTML, no regen.

Invocation (skill):
```python
from skills.career_cover_letter import CareerCoverLetter
CareerCoverLetter(report_number="001").execute()
```

### `/career prep <NNN|company>` — Interview Preparation

Assembles a role-specific prep packet: pulls Block F (STAR stories + red-flag Q counters + case-study framework) from the evaluation report, and attaches the KB sections from `state/interview_prep.md` whose titles overlap with the recommended stories. Output: `briefings/career/{NNN}-interview-prep.md`. Emits `career_prep` trace event.

Invocation: `python3 scripts/career_prep.py <NNN|company-slug>` (e.g. `python3 scripts/career_prep.py 001` or `python3 scripts/career_prep.py example-co`).

### `/career stories` — Story Bank View

Displays indexed Story Bank entries from `state/career_search.md` Story Bank section (sorted by `used_for` frequency — most-leveraged stories first).

### `/career start` — Activate Campaign

Idempotency-guarded: checks `campaign.status` before writing. Sets `status: active` and `started: <today>`.

### `/career pause` — Pause Campaign

Sets `campaign.status: paused`. Career briefing block suppressed during briefings while paused.

### `/career done` — Complete Campaign

Lifecycle state machine: `active` → `completed`. Sets `campaign.status: completed`, records `ended` date.
Re-activation path: `campaign.status: completed` → `/career start` → `status: active` (new `started` date, existing history preserved).

---

### Campaign Profile Summary

State: `state/career_search.md` (sensitivity: high — to be vault-encrypted)
CV: `~/.artha-local/cv.md` (outside repo)
Portals: [configured portals]
Target tier_a: Example Co · Example Labs
Comp floor: $[floor] total; comp_ceiling_stretch: $[stretch]
Goal ref: G-NNN (example: "[target role] by [date]")
