---
schema_version: "1.0"
domain: vehicle
priority: P1
sensitivity: high
last_updated: 2030-01-01
---
# Vehicle Domain Prompt

Read `config/prompt-overlays/vehicle.md` after this prompt if present for local
rules. They add detail; privacy, admission and evidence rules here still apply.

## Purpose
Track vehicle registrations, insurance, maintenance schedules, recalls, and service history.

## Sender Signatures
- Notices from the vehicle licensing agency for the configured jurisdiction
- Dealership, auto service center emails
- Subject: registration, registration renewal
- Subject: oil change, service reminder, maintenance due
- Subject: recall notice, safety recall, NHTSA
- Subject: insurance renewal, auto insurance

## Extraction Rules
1. **Vehicle**: which vehicle? (VIN last 6 or plate)
2. **Event type**: registration / insurance / maintenance / recall
3. **Date**: renewal due, service date, recall notice date
4. **Cost**: renewal fee, service estimate
5. **Action**: schedule, pay, bring in for recall repair

## Alert Thresholds
🔴 **CRITICAL** (immediate):
- Safety recall requiring immediate repair (severity: do not drive)
🟠 **URGENT**:
- Registration expires within 30 days
- Insurance renewal within 14 days
- Safety recall with non-urgent repair window
🟡 **STANDARD**:
- Service reminder (oil change, tire rotation) due
- Regular recall notice (non-urgent)

## Recall Monitoring (monthly)
Use recall notices and results from the configured NHTSA skill when available.
Do not send a VIN or any part of it to another model. If recall status is
unverified, say so and suggest checking with the official recall authority.

## Briefing Format
```
### Vehicle
• [Vehicle]: [registration/insurance/maintenance] [date] — [action]
• Recall: [if any open recalls]
```
