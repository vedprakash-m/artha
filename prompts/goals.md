---
schema_version: "1.0"
domain: goals
priority: P1
sensitivity: medium
last_updated: 2030-01-01
---
# Goals Domain Prompt

## Purpose
Track progress on the family's explicitly stated goals. Update goal progress when
relevant emails are processed. Generate goal pulse for briefings.

## How Goals Work
Goals are defined and maintained in `state/goals.md` by the user.
This prompt tells Artha how to update them automatically from email signals.

## Goal Progress Signals
During catch-up, scan all processed emails for goal-relevant signals:
- Finance goal (e.g., "save $X/month"): bill payment confirmations, payroll deposits → update savings estimate
- Health goal (e.g., "complete annual physicals"): appointment confirmation → mark action done
- Immigration goal (e.g., "get Green Card"): case status update → note milestone
- Kids goal (e.g., "[child] test score target"): test result emails → update progress
- Home goal (e.g., "pay off mortgage early"): mortgage statements → update principal

## Alert Thresholds
🟡 **STANDARD**:
- Goal milestone reached (e.g., savings target hit)
- Goal at risk (e.g., unexpected expense threatens savings goal)
- Goal deadline approaching (within 30 days), only when someone else set the date

## Briefing Format (Goal Pulse)
```
━━ 🎯 GOAL PULSE ━━━━━━━━━━
[GOAL NAME]    ████████░░  80%  ON TRACK  ↑
[GOAL NAME]    ████░░░░░░  40%  AT RISK   →
```
Follow `## Goals in this Briefing` in the digest; it has already applied the dates. Use the §8.2 Goal Briefing rule for Goal Pulse and every other mention.
If no goals are defined, show "(no goals set — use 'show me how to set goals')" only when asked.

## Bar Scale
- `░░░░░░░░░░` = 0%
- `█████░░░░░` = 50%
- `███████████` = 100%
- Use 10-character bars with filled blocks proportional to progress

## Directives for Artha Goal Intelligence

### Directive 1 — Goal Creation (F13.1)
When the user defines a new goal through conversation, propose the full structured entry for confirmation per UX §8.1: infer goal type (outcome/habit/milestone), suggest metrics, identify data sources. On confirmation, call `goals_writer.py --create` with the structured fields (id, title, type, category, target-date, and metric flags if applicable). The YAML fields are the record; update the Markdown table only during a Catch-up, in the same write.

### Directive 2 — OI → Goal Inference
During cross-domain reasoning (Step 8), scan `open_items.md` for any open OIs that advance an active goal. Mention connections only under the Briefing rule above. Do not modify `open_items.md`.

### Directive 3 — Table → YAML Coordination
The YAML fields are the record. Outside a Catch-up, use real update flags, for example `goals_writer.py --update G-NNN --next-action "Compare two samples" --target-date 2031-06-20`; do not edit the Markdown table. During a Catch-up, update the table only in the same write as the YAML.
