---
phase: preflight
steps: 0–2b
source: config/Artha.core.md §2, Steps 0–2b
---

## Phase gate

Load `config/Artha.md` and this file before running `brief`. Then run `start`, in any chat
app. Its answer decides whether the run may write; an earlier refusal does not.

## Steps

### Step 0 — Eligibility and recovery

Run `PY scripts/pipeline.py --catchup start` once for writable Catch-up.
It checks strict arguments, passive preflight, key presence and handoff state
before any writes. Bad arguments stop before paths, locks or files are touched.
Never clear a checkpoint manually or ask whether to resume.
If `start` returns `refused`, show its exact `reason` and stop. Do not fall back
to a read-only Briefing.

`start` settles an earlier run on this host. It drops a run with nothing written;
compares each interrupted write by digest; completes an archived run from its
first missing step; and deletes that run's private folder once settled. An
unreadable or schema 1 checkpoint is set aside for review; back up, begin and
say the count may be one low. The returned `previous` is the only recovery
message; do not infer that a previous Briefing was seen.

An existing `pending_run` on another host returns `other_machine` and changes
nothing. Ask once: finish it there or take over here. `start --take-over` first
snapshots and drills on this host, then replaces the marker. The handoff is the
last word for other machines; local file visibility does not prove their state.
If snapshot or drill fails, return read-only and do not change State Files.

The output includes `run_id`, `run_dir`, `evidence`, `revisions`, `must_surface`,
`blind`, `previous` and `last_briefing`. Evidence is `evidence.jsonl` in the
private `~/.artha-local/catchup/<run_id>/` folder. Keep it private.

### Step 1 — Read protected State in memory

Read protected domains only when needed with `PY scripts/vault.py read <domain>`.
Never bulk decrypt. For changes, use `--catchup write` from `catchup.md`.
Outside a Catch-up, the separate revisioned route is
`PY scripts/vault.py write <domain> --expected-revision <token>`.
If the key is missing, `start` returns `read_only` and names the reason.
The `todo_sync` action remains held.

### Step 2 — Read health

Read `state/health-check.md` for context and the last Catch-up date. Unknown
freshness is Standard with an age warning. For passive health, use
`PY scripts/preflight.py --read-only`; it must not write or contact anyone.
Explicit backup status commands: `PY scripts/state_guard.py check` and
`PY scripts/state_guard.py snapshot`; snapshot is not automatic in this workflow.

### Step 2b — Format

```
if hours_elapsed is unknown: briefing_format = "standard", domain_item_cap = 5
elif hours_elapsed < 4:  briefing_format = "flash", domain_item_cap = 2
elif hours_elapsed > 48: briefing_format = "digest", email_batch_size = 20
else:                    briefing_format = "standard", domain_item_cap = 5
```

The warning for unknown freshness remains visible. Explicit overrides: `brief:flash`,
`brief:headline`, `brief:deep`, `brief:standard`, `brief:digest`.
`brief:everything` and `show everything` use Deep with no overflow loss.
The owners are `briefing_adapter.select_briefing_format` and
`briefing_adapter.should_warn_about_briefing_age`.

Read-only mode is labeled and not archived or counted. Use the `start` result
and registered Personal State Files you may read to show must-appear Open Items
and blind Connectors. Include the returned or recorded `Health:` result in the
header. Name unreadable encrypted Domains rather than guessing, and mark
immigration, finance or health `⛔ HIGH-STAKES DOMAIN BLIND` when inaccessible.
Do not collect from MCP, call another model or write anything.

→ Load `config/workflow/fetch.md`.
