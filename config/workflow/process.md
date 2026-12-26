---
phase: process
steps: 5–7b
source: config/Artha.core.md §2, Steps 5–7b
---

## ⛩️ PHASE GATE — Process

**If running /catch-up and you haven't loaded this file yet, STOP and read it now.**

**Before executing this phase, verify:**
- [ ] Fetch phase complete (`--catchup start` returned `ready` or read-only collection is named)
- [ ] `digest` read completely; Tier A State Files searched for what it names (health-check, memory, comms, calendar, goals)
- [ ] Email volume tier is known (from Step 4d)

### CRITICAL — Email Body Requirement

You MUST read the **full body** (its evidence line) of the top 10 highest-priority emails
(priority order: 🔴 Critical > 🟠 Urgent > 🟡 Standard > 🔵 Low).

**Processing from search snippets alone is EXPLICITLY PROHIBITED.**

If a full email body cannot be read:
- Flag every snippet-derived data point: `[snippet — verify in email client]`
- Log: `⚠️ Email [N] body unavailable — processed from snippet`
- Do NOT fabricate content from partial subject lines

**If ANY prerequisite is not met, STOP and complete it first.**

---

## Steps

### Step 5 — PII pre-filter + email pre-processing

**5a — Marketing suppression (run first, before PII scan):**

When pipeline.py is run, it automatically calls `scripts/email_classifier.py`
for each connector's email records, tagging them with `marketing: true|false`.
Records with `marketing: true` should be suppressed and NOT routed in Step 6.

If using AI CLI without pipeline.py, apply these rules manually:
Immediately discard emails matching:
- Known marketing sender domains: `@promotions.google.com`, `@e.amazon.com`, `*.bulk-mailer.*`
- Subject: "unsubscribe", "20% off", "sale ends", "limited time offer", "flash sale"
- Header: `List-Unsubscribe:` present AND sender is not a trusted domain

Trusted domains (never suppress): USCIS, IRS, financial institutions, your employer,
your immigration attorney, medical insurance providers, government agencies.
(Configure personal domains in `artha_config.yaml` → `email_classifier.whitelist_domains`.)

**5b — Redaction:**
`start` already filtered the collected mail, and `finish` runs the blocking identifier check on
the final text. Run no separate scanner. If you see an identifier, redact it per §4 rules before
writing anything. **Never persist raw PII.**

**5c — Content preparation:**
1. Strip HTML, convert to plain text
2. Remove quoted/forwarded history beyond most-recent reply
3. Strip standard footers
4. Truncate each body to 1,500 tokens — append `[…truncated]` if cut
5. Batch-summarize if digest mode or >50 emails

**5d — Context offloading (pipeline mode):**
In a Catch-up, the collected records are in the `evidence` file that `start`
returned. Read it with your view tool, in ranges when it is large; it already
stays outside the chat until you read it. Do not use the reader below for it.

For a diagnostic fetch outside a Catch-up, run the Pipeline with `--output` to
publish the processed snapshot and sidecar. Then read that batch only through:
`PY scripts/lib/local_paths.py --read-eligible`.
Never open `~/.artha-local/pipeline_output.jsonl` by path; the shared reader rejects
missing, pending, held, mismatched, or revoked snapshots.

### Step 6 — Route emails to domains

Apply routing table (§3 / `config/routing.yaml`).
Unknown senders: classify by content.
Marketing emails (Step 5a survivors): suppress, do not route.
Emails may route to multiple domains.

### Step 6b — Domain loading strategy (lazy loading)

**Tier A (always-load):** `calendar`, `comms`, `goals`, `finance`, `immigration`, `health`
**Tier B (lazy-load):** All other enabled domains — load ONLY if at least one email was routed here in Step 6.

**Skill cache location:** Personal skill results are persisted at `state/personal_skills_cache.json` (not `tmp/`). This file is separate from Work cache data. The cache carries per-skill health counters (`health.classification`, `health.consecutive_zero`, etc.) used by R7 cadence reduction and `/eval skills`.

### Step 7 — Process domains (IN PARALLEL where possible)

**Skip all domain writes in read-only mode** → log `⏭️ Step 7 skipped — read-only mode`
For an existing State File, send FIND blocks with
`--catchup write --run-id ID --target PATH --expected-revision REV --edit`.
Use the registered target path and the revision from `start`, or the latest
successful write in this run. For a new or very short file, see the whole-file
form in `config/workflow/catchup.md`. Never edit the target directly.
Encrypted content is supplied only on stdin; other targets may use `--input`
inside the private run folder. The result is checked by file.

For each domain with new emails/events:
a. Resolve the domain through `config/domain_registry.yaml`: load its `prompt_file`,
   or use its explicit `route_handler`; reject held or missing routes
b. Load the registry `state_file` for that domain
c. Extract structured data per prompt instructions
d. Apply Layer 2 semantic redaction (§4) before writing
e. Check for duplicate entries (same source + same item ID = update in place)
f. **Net-negative write guard:** if proposed write removes >20% of existing fields → HALT, surface diff, wait for user confirmation
g. Write the registry `state_file` atomically
h. Collect briefing contribution (1–5 bullets per domain)

**Post-write verification (after each successful write):**
- File exists and is non-empty (>100 bytes)
- First line is `---` (valid YAML frontmatter)
- `domain:` field present and matches expected domain
- `last_updated:` field present with valid ISO-8601 timestamp

### Step 7b — Update open_items.md

**Skip in read-only mode** → log `⏭️ Step 7b skipped — read-only mode`

**Core-owned Domains:** Apply the Open Items ownership fence in `config/workflow/catchup.md` Step 7b before
writing, including its `kids` alias and its handling of unknown ownership and rollback.

1. Read `state/open_items.md`
2. For each actionable item (🔴 or 🟠 rated, or `action_required: true`):
   - Connector item: require `source_ref: <connector>:<source id>`; if that reference already exists in any status, update the existing item, never add another. Do not match Connector items by description.
   - New item: append with schema `OI-NNN`, date_added, source_domain, description, deadline, priority, status: open, **`origin: system`**; include `source_ref` for a Connector item
3. Use sequential OI-NNN ids (read current max, increment by 1)
4. Use `--catchup write --edit` with FIND blocks to update the existing file;
   never edit it directly.
   A Connector reference already present in any status is an update, never an
   addition. Closed items are not reopened by refetching.

### Step 7c — Open Items Staleness Validation (MANDATORY)

**Before surfacing ANY open item in the briefing, verify it is still open.**
This step is display-only. It does not update `status`, `completed_date`, or any
other field in `state/open_items.md`. Route any proposed mutation through the
existing **Step 7b owner** and show it only after that owner persists it.

This step prevents stale/completed items from cluttering the briefing. Without it,
items that were resolved days ago keep appearing as "open" because the state file
was never updated.

**Validation protocol:**
1. Read ALL items with `status: open` from `state/open_items.md`
2. For items older than 3 days (`date_added` or `last_seen` > 3d ago):
   - Check whether the owner closed it in a subsequent Personal record
   - Check only authorized Personal evidence collected in this request
3. **Classify each item:**
   - ✅ **DONE CANDIDATE** — evidence of completion found → route the proposed status and date to the Step 7b owner
   - ⏳ **STILL OPEN** — no evidence of completion → retain the existing display
   - ❓ **STALE/UNCERTAIN CANDIDATE** — item is >7 days old with no activity signal →
     show a provisional stale marker and route any status change to the Step 7b owner
4. **Briefing display rules:**
   - Only show items with status `open` or `stale` (with stale marker)
   - A persisted DONE item moves to `## Completed`; a candidate remains provisional
   - Show count: "30 items checked: 12 still open, 15 done, 3 stale"

**Why this matters:** Without validation, the open items list grows monotonically —
items are added but never removed, creating a "wall of stale tasks" that erodes
trust in the briefing. The user should never have to say "that's already done."

**Note:** `origin: system` marks auto-extracted OIs. User-requested OIs get `origin: user` at Step 19. `source_domain:` continues to record which domain the item came from (e.g., `source_domain: finance`). The two fields answer different questions: `origin` = who created it, `source_domain` = where it came from.

## Error handling
- PII detection on unresolvable content = skip that email, log to audit.md
- Domain processing errors = log to audit.md, continue other domains
- Net-negative guard = block write, surface diff, await user decision
- Read-only mode = skip all writes, continue reading

The writer records each file's intent and readback in the single checkpoint.
Do not issue separate checkpoint commands or attempt to recover by rewriting.

---
## ✅ Phase Complete — Transition
→ **Load `config/workflow/reason.md` now.** Do NOT proceed without it.
