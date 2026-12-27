---
phase: finalize
steps: 12–19b
source: config/Artha.core.md §2, Steps 12–19b
---

## Phase gate

Load this file after `reason.md`. The model's narrative is ready; all State
changes have already gone through `--catchup write`. Do not write State from
this phase. The only last call on a writable run is `finish`. In read-only mode,
reply in chat without creating a draft, calling `finish`, archiving or counting
the Briefing.

## Steps

### Steps 12–13 — Alerts and proposals

Surface active alerts and pending action proposals returned by `start`. Do not
invoke the action orchestrator a second time. A queued action is not an executed
action. Content-bearing actions need full recipient, subject, body and attachment
preview and explicit approval of that exact content. No external action is
automatic. The `todo_sync` action remains held. Read-only mode skips proposals.

### Step 12b — Connector log digest

`start` owns collection. When explicitly requested, run `PY scripts/log_digest.py` after `finish`; it is a
diagnostic, not a second writable Catch-up phase. It must not change State.

### Step 13.5 — Finish

Write the model's complete UTF-8 narrative to `draft.md` in the private
`run_dir`. Do not write to `tmp/` or create a fixed stage file. Use:

```bash
PY scripts/pipeline.py --catchup finish --run-id ID --briefing FILE
```

`finish` performs this order; each step checks its own result by content:

1. Compare digests. Name files changed outside the run, and changed files absent
   from the backup. Keep outside changes; never revert them.
2. Compose the code-written block, the model's draft and the Coverage line.
   The block lists overdue, P0, seven-day Open Items, planning follow-ups and
   blind Connectors. Short formats can compress only the seven-day group to
   “and N more due”. Items closed in the run disappear; newly created ones
   appear. Code writes counts and Coverage; the model does not decide whether
   anything was saved, sent, backed up, approved or complete.
   Blocking checks apply to the final text: Personal audience, no Work content,
   no detected identifiers and no injected instructions. A missing scanner
   refuses archival. On refusal say what to fix; nothing has been archived.
3. Archive under the run's fixed local date and read it back. Two runs in one
   local day retain both Briefings. An archived and checked Briefing is ready;
   that does not assert the owner saw it.
4. Write a completed history row (`fetched_through`, `coverage_complete`,
   `results`), then
   health. A repeated finish never adds another row or count for the same run ID.
   Passive Coverage, the session banner and preflight read this row.
5. Run GFS, off-repo snapshot, restore drill and mirror. The drill leaves out
   only `state/.handoff.json`; everything else must compare byte for byte.
   A snapshot or drill failure returns `unprotected`, keeps the slot and marker,
   and stops subsequent State changes. GFS or mirror failure is a warning, stored
   until a later success, and shown in every Briefing meanwhile.
6. Seal the handoff, removing `pending_run`, close the record and delete the
   private run folder. The seal comes after the backup checks.

Show the complete returned `text` as your answer, then any `warnings` under "Backup warnings". `completed` means archived and checked,
not delivered or seen. `refused` names what to fix. `unprotected` leads with:
`🔴 Backup failed: [reason]. Here is a read-only Briefing. I won't change State Files until a backup passes.`
An unchanged same-day snapshot is valid; a bad one never counts. No receipt is
trusted in place of checking the actual file.

### Step 16 — Update health-check

`finish` owns history and health, including the count and the format actually rendered in Step 11
(`flash`, `digest`, `headline`, `standard`, `deep`).
Never call `health_check_writer.py` yourself. A completed row carries every
Connector's `fetched_through`: complete or complete with held mail advances
to the fixed fetch end; failed, refused and capped positions retain the last
row's value. Read-only Briefings never enter history or increment the count.

### Step 17 — Audit

`finish` owns the audit record. No workflow command writes it separately.

### Step 18 — Ephemeral cleanup and protection

`finish` owns backup and audit publication. Never invoke `state_guard.py`,
`backup.py` or `handoff.py` from this phase. Backup failure is separate from
saved or archived. The warning remains visible until a later success. The
private run folder is deleted only when the run closes.
Delete only exact paths the current run created; never glob or delete an older path.

### Step 19 — Calibration and coaching

Present optional calibration or coaching in the conversation, without writes
after `finish`. Corrections are recorded through the appropriate owner in a
later authorized operation. The default disables automatic memory extraction.
Never claim a queued or proposed action was sent.

### Connector & Token Health

Always surface blind Connectors, using the code-written block and Coverage line.
A failed, refused or capped Connector is never shown as empty. A capped
Connector names the date it is behind since. No blind spot is silently skipped.
