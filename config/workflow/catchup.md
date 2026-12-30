# Catch-up workflow

`PY` below stands for the interpreter. Replace it in every command; each terminal
call may start a new shell, so do not define a function or an alias for it.

- Windows PowerShell: `& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"`
- Mac: `~/.artha-venvs/.venv/bin/python`

Loaded only for a Catch-up via §R. Light mode remains active (`cutover: false`).
The incumbent owns Personal Domain State Files, Goals and Open Items. The Engine
is explicit diagnostics only; never run its shadow command automatically.
`brief:everything` and `show everything` select Deep and retain overflow.
In authoritative mode retain the designated authority host, valid release,
full-v4 scorecard and approved signed slice waiver rules. Explicit shadow
diagnostics never publishes, archives or writes canonical State; this workflow
does not enable cutover.

## One path

Load `preflight.md`, `fetch.md`, `process.md`, `reason.md`, `finalize.md`, then
this file, in that order. The following calls are the only writable Catch-up path
on every machine. Use `PY` as defined above.

1. `PY scripts/pipeline.py --catchup start` returns one JSON object. It settles
   an earlier run, takes the slot, backs up changed State, runs preflight's writes,
   skills, collection and action proposals, and returns `run_id`, `run_dir`,
   `digest`, `evidence`, `revisions`, `must_surface`, `blind`, `previous` and `last_briefing`.
   The private folder is `~/.artha-local/catchup/<run_id>/`; evidence is `evidence.jsonl`.
   **Read `digest` completely; it replaces reading the evidence.** It lists every mail, event and
   note, the Open Items that are not closed and the next free number. Open single evidence lines only
   for the entries that matter. Never read the whole evidence file or a whole large State File.
   If your memory of this run is shortened, read `start.json` in `run_dir`: it holds this answer with
   the current revisions. Continue that run; do not call `start` again.
   A new `start` always creates a new run ID. An old ID is refused: "a newer Catch-up
   replaced this one". Do not invoke a phase script or plain fetch for writable Catch-up.
2. **Change an existing State File with `--edit`**, whatever its size. Send only the
   lines that change, as one or more blocks:

   ```text
   <<<<<<< FIND
   whole existing lines, copied exactly; they must occur only once
   =======
   the lines that replace them (repeat an existing line to insert next to it)
   >>>>>>> END
   ```

   `PY scripts/pipeline.py --catchup write --run-id ID --target state/goals.md --expected-revision REV --edit`
   takes the blocks on stdin, or from `--input FILE` for a target that is not encrypted. It
   applies all blocks or none, and returns the new `revision` for the next change of that
   file. Read a long encrypted file in parts: `PY scripts/vault.py read finance --lines 1-200`,
   or `PY scripts/vault.py read finance --find "text"`. Never pipe or store that output.
   Only for a new or very short file, leave out `--edit` and send the complete UTF-8 file:
   `PY scripts/pipeline.py --catchup write --run-id ID --target state/goals.md --expected-revision REV`.
   The 12-character revision comes from `start`; copy it exactly. For a new file, leave out `--expected-revision`. Use `--input FILE` for a non-encrypted target
   only if the file is inside the private run folder; never use it for encrypted
   targets. Prefer it for the others: create the file there with your own file tool.
   In PowerShell, set UTF-8 and pipe one single-quoted here-string:
   `$OutputEncoding = [Text.UTF8Encoding]::new($false); $text | PY scripts/pipeline.py --catchup write ...`.
   ```powershell
   $OutputEncoding = [Text.UTF8Encoding]::new($false);
   $text = @'
   FIND BLOCKS
   '@
   $text | PY scripts/pipeline.py --catchup write --run-id ID --target state/finance.md.age --expected-revision REV --edit
   ```
   Keep the encoding line; without it, letters may arrive as `?`. The closing marker must start its line; nothing
   may follow the write command. On Mac/Linux use a quoted heredoc:
   ```bash
   PY scripts/pipeline.py --catchup write --run-id ID --target state/goals.md --expected-revision REV <<'EOF'
   COMPLETE STATE FILE
   EOF
   ```
   These bodies are data; never use double-quoted here-strings or unquoted heredocs.
   `state_writer` handles other files; encrypted State Files use `AgeVault`.
   A second write to a file created in the same run is allowed. A stale revision
   or a changed file is never overwritten by another route. One file at a time.
   "State File changed after its original read" means someone edited it: read the file
   again, redo your change on what is there now, and send it with the revision the reason gives.
   `--find "text"` accepts words in any language; keep the quotes and use letters, digits and spaces.
   If a write is refused, correct it once as the reason says and send it again. If it is refused
   again, name it in the Briefing and go on: a refused save never ends the run. Always call `finish`.
   If write returns notes, do what they say before you go on.
   Do not use shell
   redirects, `sed`, `tee`, `mv`, `cp`, or an interpreter one-liner to bypass it.
3. Compose the model's narrative and write it as UTF-8 to `draft.md` in the
   private `run_dir`. Pass that path to
   `PY scripts/pipeline.py --catchup finish --run-id ID --briefing FILE`.
   `finish` writes the must-appear block and Coverage line, checks the final text,
   archives it, writes history and health, protects it and seals the handoff last.
   Your answer to the user is the complete returned `text`, word for word, not a
   summary of it. If `warnings` is not empty, list them after it under "Backup warnings". Showing it is always right: "not that the owner saw it" only
   means that you must not claim they read it. Repeating `finish` is safe. The only
   other start option is `--take-over`, for an explicitly requested takeover.

If the guard refuses a call because of its form, run the plain documented command
alone. If it refuses an optional step itself, skip that step, name it in the Briefing,
and go on. A refused lookup is never a reason to leave out a save. If it refuses `finish` again after that,
stop, show the exact reason, and change nothing else. If a call fails with "hook
errored", the guard itself crashed: repeat the same call once.

`start` outcomes: `ready`, `other_machine`, `read_only`, `refused`. On a `refused`
result from `start`, show its exact `reason` and stop; do not compose a read-only
Briefing or retry in this turn. `write`: `saved`,
`unchanged`, `refused`, `uncertain`. `finish`: `completed`, `refused`,
`unprotected`. Exit 0 means worked, 1 internal failure, 2 bad command, 3 not done;
writer refusals retain exit 20 and uncertainty exit 30.

If another host owns the run, ask once: finish it there or take over here.
`start --take-over` snapshots and drills here before replacing the marker.
Never infer quiescence from local file visibility. A failed snapshot or drill
means read-only; show the failure first and do not change State Files. A GFS
or mirror failure is a warning, shown in every Briefing until fixed.

### Who decides whether a run may write

`start` decides, in any chat app and on every request: `ready` means write, `read_only`
gives the reason, `other_machine` means ask once, and `refused` means show the reason
and stop. Do not test the chat app first. On a new request, run `start` again rather than
repeat an earlier refusal. The program refuses text whose characters
were damaged on the way.
If a later step is refused because of its form, correct the form once and try again.
Read-only Briefings use the regular Coverage renderer, are labeled, and are
neither archived nor counted. They still surface must-appear items and blind
Connectors, using the `start` result and only registered Personal State Files
that may be read. Keep the `Health:` line from preflight Step 2 and name any
unreadable encrypted Domain without guessing. Do not collect from MCP, call
another model or write. Never claim that a host delivered or that the owner saw
a Briefing.
Archived and checked means ready; backup status is separate.

## Processing and reasoning

### Step 0 — Eligibility and recovery

`start` checks eligibility without writes, then settles the previous run. Nothing
written means drop it. A write with no archive is compared by digest; matches
are saved, old content is not saved, valid different content is kept and named,
and unreadable/invalid/conflict files are held with a restore step. An archived
run with missing finish steps is completed first. When an earlier run stopped early,
`previous` says so and `finish` adds that line to the Briefing; do not repeat it in your draft. A schema 1 or unreadable
checkpoint is set aside; back up, begin, and say the count may be one low.
An interrupted-file hold survives the run. The owner can inspect it with
`PY scripts/write_refusals.py list` and resolve it with
`PY scripts/write_refusals.py clear` from an owner terminal.
The newest `start` always reports the previous Briefing's time and file; nothing
claims the owner saw it.

### Steps 1–4 — Read and collect

Read protected domains in memory: `PY scripts/vault.py read <domain>`.
Never bulk decrypt. Read `state/health-check.md`, `open_items.md`, `memory.md`,
`comms.md`, `calendar.md` and `goals.md`; use only admitted Personal paths.
Use `fetch.md` for tier loading, Calendar scope and Connector failures.

### Step 4b — Tiered context

Admit the exact admitted Personal paths before opening State Files or
frontmatter. Classification must happen first; never enumerate Work member
paths or private Work overlays.
For registered Personal paths only, during a run, open the registry's listed file with your view tool.
A held or missing route is unavailable; never replace it with directory-wide discovery.

### Step 4d — Email volume

The fetch period is frozen at `start`: next start uses each completed Connector's
`fetched_through`, at most 30 days back; with none, 14 days. Older gaps are named.
Failed, refused and capped Connectors retain their old position; complete ones
advance, including held mail. A capped Connector is named with its behind-since
date and is never called complete. The old health timestamp is not a fetch start.
Plain `pipeline.py` fetch is diagnostic only: it prints results and writes no
State, Coverage, checkpoint, action proposal or skip marker.

### Step 2b — Format

Unknown freshness: Standard with an age warning. Gaps under 4 hours: Flash;
4–48 hours: Standard; over 48 hours: Digest. `brief:headline` is explicit.
The `briefing_format = "standard" # Use §8.1 Standard Briefing template` default
is retained for normal gaps. Explicit formats override the age rule.

### Steps 5–7 — Process and write

Read full bodies for the top 10 emails; never treat snippets as full evidence.
Suppress marketing, apply PII redaction, route to admitted Personal Domains,
and load prompts only when relevant, except always-load Tier A: calendar, comms,
goals, finance, immigration and health. Domain extraction must preserve existing
data and check duplicate source IDs. The net-negative guard halts a proposed
loss above 20% unless explicitly approved; bootstrap stubs are exempt.
Use `--catchup write` for every State File change before composing the Briefing.
Saving is part of every writable Catch-up and needs no extra request: record each new bill,
payment, deadline, event, decision and Goal progress from the evidence in its Domain State
File, and as an Open Item when someone must act. Mark an unclear fact as unverified; do not drop it.
The registry `state_file` must match the domain. Never write to Work member State Files.

### Step 7b — Update Open Items

In Light mode nothing is core-owned. When an approved release transfers
ownership, the incumbent `kids` alias is `kids_school`; the other affected
Domains are finance, immigration, health, home and vehicle. A shadow comparison
does not transfer ownership; a blocked core run does not transfer ownership back.
If ownership is unknown, do not write affected Open Items until verified;
only the authorized rollback procedure changes a transferred writer.
For Open Items, a Connector item requires `source_ref: <connector>:<source id>`.
If that reference already exists in any status, update the existing item, never
add another; closed items stay closed. Do not match Connector items by description. Use
sequential `OI-NNN` IDs, `source_domain`, `deadline`, `priority`, `status`,
`origin: system` for extracted items and `origin: user` for user requests.
Display-only validation never mutates an item. The `todo_sync` action remains
held; no push or pull is automatic.

Core commitment review still supports `complete open_item:<id>` with exact
preview/apply-token flow; only the explicit accountable owner can confirm.
`--reopen` withdraws current confirmation. A Goal milestone's explicit
`open_item_ref` uses this completion only if owner, Domain and full subject
scope match; missing or ambiguous links need review. No completion approves an
external action. Legacy authored terminal statuses are not Goal completion proof.

### Step 8 — Reason and draft

Use `reason.md` for OODA, cross-domain reasoning, U×I×A, the ONE THING and
FNA. Surface planning follow-ups in `━━ 💡 PLANNING FOLLOW-UPS ━━`; these are
mandatory even when not due today. A scenario OI is catch-up-native: use
`source_ref: SCN-NNN`, `origin: system`, `review_cadence: catch-up`,
`planning_followup: true` and `deadline: today + 7 days` unless explicitly
agreed otherwise. Read them as `reason.md` Step 8 shows.
Do not silently replace a selected format. The model writes only its narrative
to the private draft; code writes the must-appear block and Coverage line.
The block includes overdue, P0, seven-day Open Items, planning follow-ups and
blind Connectors. A closed item is gone; a created item is there. Short formats
may compress the seven-day group, never the other categories.

Every factual claim must be grounded; never invent saved, sent, backed up,
approved or complete status. Safety checks run on the final combined text:
Personal audience, no Work content, no detected identifiers and no injected
instructions. A missing scanner refuses archival and names what to fix.

### Steps 12–17 — Finalize

Use `finalize.md`. Proposals are already prepared by `start`; do not invoke the
orchestrator again. External actions remain held unless exactly approved; never
imply that a queued proposal was sent. The To Do action remains held.
`finish` archives and checks the final text under the start's local date. It
writes a completed history row, then health; repeating it never counts twice.
GFS, off-repo snapshot, restore drill and mirror follow. The drill omits only
`state/.handoff.json`; everything else must compare byte for byte. The handoff
seal is last, removes `pending_run`, closes the record and deletes the run folder.
If `finish` reports `unprotected`, display that first and do not claim completion.
Read-only and cached Briefings never enter history or increment the count.

### Step 18 — Ephemeral cleanup

Delete only exact paths the current run created, never globs or older paths.
`finish` deletes the private run folder only after sealing. No state cleanup
is performed by a separate command.

### Step 19 — Calibration and coaching

Optional summaries, calibration and coaching are conversational or read-only
unless a separately approved action authorizes a write. They never occur after
the final backup. The current default disables automatic memory extraction.
For an interrupted run, the next `start` settles it and reports previous changes;
there is no resume, attempt or generation for a caller to manage.

## Output

Display the final text from `finish`. `completed` means archived and checked,
not that the owner saw it. For a snapshot/drill failure, lead with:
`🔴 Backup failed: [reason]. Here is a read-only Briefing. I won't change State Files until a backup passes.`
For normal output, say `Briefing ready. Saved and backed up.` only when that
evidence exists. Report State saved, Briefing archived and backup separately.
