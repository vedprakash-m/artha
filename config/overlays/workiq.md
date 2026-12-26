# WorkIQ Overlay (v2.2)
<!-- Loaded ONLY when integrations.workiq.enabled: true in config/user_profile.yaml -->
<!-- On Mac: skip silently. On Windows with WorkIQ license only. -->

## Step 0 — WorkIQ Preflight Check (v2.2 — P1, non-blocking)

As part of preflight, run combined WorkIQ detection + auth:
```
if platform == Windows:
    check tmp/.workiq_cache.json (24h TTL)
    if cache miss/stale:
        npx -y @microsoft/workiq@{version_pin} ask -q "What is my name?"
        parse response → {available, auth_valid, user_name}
        write cache to tmp/.workiq_cache.json
    if available AND auth_valid: workiq_ready = true
    if available AND NOT auth_valid: surface "⚠️ WorkIQ auth expired — npx workiq logout && retry"
    if NOT available: log to health-check.md, continue silently
else:
    workiq_ready = false (Mac — skip silently, no error)
```
WorkIQ failure NEVER blocks catch-up. Personal calendar is always the primary source.

## Step 4 — WorkIQ Data Fetch (Windows only)

### WorkIQ Work Calendar (v2.2 — non-blocking)
Only runs if `workiq_ready == true` from Step 0 preflight.
```
if workiq_ready:
    # Build explicit date-range query (never relative dates like "this week")
    # Query variant based on context pressure:
    #   green/yellow → 7-day: TODAY through TODAY+6
    #   red/critical → 2-day: TODAY through TODAY+1
    # Read query_variant from user_profile.yaml → integrations.workiq.query_variant (default: auto)

    query = "List all my calendar events from {YYYY-MM-DD} through {YYYY-MM-DD+N}. " \
            "Format each event as one line: " \
            "DATE | START_TIME | END_TIME | TITLE | ORGANIZER | LOCATION | TEAMS(yes/no)"

    response = ask_work_iq(question=query)

    # Parse: split by newlines, split by |, extract 7 fields
    # Handle: extra whitespace, missing fields (default empty), header rows (skip),
    #         non-conforming lines (skip with warning)
    # If 0 events from non-empty response → retry once with explicit format reminder
    # If still 0 → log "format_change_warning" to ~/.artha-local/audit.md, skip WorkIQ this session

    # Apply partial redaction from user_profile.yaml → integrations.workiq.redact_keywords:
    # For each event title, replace matched keyword SUBSTRINGS with [REDACTED]
    # Preserve meeting type words (Review, Standup, Interview) for trigger classification
    # Example: "Example Project Review" → "[REDACTED] Review"

    # Save parsed+redacted events to tmp/work_calendar.json (ephemeral — deleted at Step 18)
```

### WorkIQ Work Comms (work-comms domain — opt-in, non-blocking)
Only runs if `workiq_ready == true` AND `domains.work-comms.enabled == true` in user_profile.yaml.
```
if workiq_ready and work_comms_enabled:
    # Email triage query — surface inbox items needing response
    email_query = "List emails in my inbox from the last 48 hours that need a response from me. " \
                  "Format as one line per email: SENDER | SUBJECT | RECEIVED_DATE | NEEDS_RESPONSE(yes/no)"

    # Teams query — surface DMs and channel messages needing action
    teams_query = "List my Teams messages from the last 48 hours that need my attention. " \
                  "Format as one line per message: SENDER | CHANNEL_OR_DM | MESSAGE_PREVIEW | NEEDS_ACTION(yes/no)"

    # Run email and Teams queries; results route to work-comms domain (prompts/work-comms.md)
    # Apply redact_keywords to all subjects/previews before writing to state/work/work-comms.md
    # Pre-filter: suppress no-reply@, RSVP, automated pipeline notifications
```

### WorkIQ Work People (work-people domain — trigger-loaded, opt-in)
Loaded ON-DEMAND only — when work-calendar triggers attendee lookup, or user asks "who is [name]?"
Not fetched on every catch-up. Each lookup uses the workiq_bridge connector's `people` mode.
```
if work_people_enabled and trigger_person_name:
    people_query = "Who is {person_name}? Include: job title, department, manager, " \
                   "how we have collaborated recently."
    # Results enrich the meeting prep section of the work-calendar briefing
    # Cache TTL: 7 days (org relationships change slowly)
```

### WorkIQ Meeting Actions (work-actions domain — non-blocking)
Only runs if `workiq_ready == true`. Pulls assigned actions from the last 7 days of meeting transcripts.
```
if workiq_ready:
    actions_query = "From all meetings I attended in the last 7 days that have transcripts or recordings, " \
                    "list every action item explicitly assigned to me (the signed-in Work user). " \
                    "For each action: MEETING_TITLE | MEETING_DATE | ACTION | SOURCE_QUOTE(brief)"

    response = ask_work_iq(question=actions_query)

    # Parse: split by newlines, extract 4 fields per action
    # Deduplicate: collapse identical actions from recurring meetings (keep most recent)
    # Classify each action by priority tier:
    #   🔴 delivery-critical — schedule or delivery risks: blocker, dependency, ETA, release, restart
    #   🟡 leadership-vis  — leadership communication or decisions: leadership deck, scorecard, newsletter, decision, sign-off
    # Use additional terms recorded in Work State when present.
    #   ⚪ hygiene         — all others (ADO tags, nudges, follow-ups)
    # Save parsed+classified actions to tmp/work_actions.json (ephemeral — deleted at Step 18)
    # Cap: surface top 15 actions (by priority tier, then recency)
```

### Parallel Execution Note (v3.0 — Work Domains)
When work domains are enabled, all WorkIQ queries run in parallel alongside personal data fetches.
Overall latency depends on the slowest enabled provider rather than the sum of query times.
WorkIQ failures are always non-blocking — personal data is fetched regardless.
