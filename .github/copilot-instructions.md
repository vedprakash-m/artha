# Artha — Agent Instructions

Applies to every coding agent. Prefer caution over speed; use judgment for trivial work. Combine with project instructions and the user's current authorization.

**Python means the Artha interpreter:** Windows `& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe"`, Mac `~/.artha-venvs/.venv/bin/python`. Read every `python`, `python3` or `PY` in instructions and prompts that way; a bare `python` fails on Windows.

## Protect existing work

- Before development edits, verify the intended checkout and branch. Never discard or overwrite unrelated changes.

## Protect live data

- `state/`, `briefings/`, `summaries/` and `backups/` hold the user's live data outside git recovery. Keep ad hoc deletions, moves, truncation and resets away from those directories. Run tests in a disposable checkout as described in `CONTRIBUTING.md`.
- Before any command that can remove or rewrite ignored files, run `python3 scripts/state_guard.py snapshot` and confirm it succeeds. If `python3 scripts/state_guard.py check` reports `NO STATE BACKUP` or `STATE SHRANK`, stop and tell the user; do not continue the task.
- During writable Catch-up, `--catchup finish` runs backup and restore checks. Their built-in rotation is authorized and requires no separate deletion command. Only these commands may rotate expired copies after publishing a verified replacement.
  GFS and its mirror rotate within the new archive's tier. The off-repo State File snapshots in
  `~/.artha-local/state-backups/` retain the newest 30. Leave live backups alone during development.

## Load and route

- Before responding, read and follow `config/Artha.md`; use `config/glossary.md` terms. At session start, load `state/lessons.md` fully.
- `config/Artha.md` §R is the authoritative router: load its workflow files in order, including every Catch-up workflow. Coding requests use `config/workflow/development.md`; do not ingest household data for development.
- Commands use **bare words, without `/`**: VS Code intercepts slash commands (`/brief` fails with “Unknown command”).

| Command / aliases | Purpose / data |
|---|---|
| `brief`, `catch-up`, `catch me up`, `morning briefing`, `SITREP` | Catch-up → Briefing; execute the routed workflow |
| `work`, `what's happening at work`, `work briefing` | Work Briefing; authorized files in `state/work/` |
| `items`, `what's open`, `what's overdue`, `action items` | Open Items; `state/open_items.md` |
| `goals`, `how are my goals`, `goal progress`, `sprint` | Goals; `state/goals.md` |
| `domain <X>`, `tell me about <X>`, `<X> status` | Deep dive; `prompts/<X>.md` + authorized `state/<X>.md` |
| Anything about learning or a Goal with `category: learning`: `is this course worth it?`, `I want to understand / finish / publish X`, `what should I learn or read next?`, `I am stuck on X`, `I finished / started / dropped X`, a pasted course outline or plan, anything naming R1 or a roadmap, `pause / resume / decline that` | Learning: read `prompts/learning.md` **before answering**, also for a short follow-up such as `yes, let's do that`; then answer or save exactly as it says. Skip only if `config/Artha.md` does not list Learning among the active Domains. Not for Work, children's schooling or engineering tasks |
| `do I own a book / course on X?`, `which of my courses covers X?`, `should I buy this book / course?`, `what is new in X?` about a topic, tool or course | Learning: read `prompts/learning.md` first. Look up what I own with `python scripts/learning_records.py find "words"`. Search outside only with `python scripts/safe_cli.py`; never use a web search or web fetch tool. Skip only if `config/Artha.md` does not list Learning among the active Domains |
| `content`, `what should I post`, `draft a post` | Content calendar; `state/pr_manager.md` + `state/gallery.yaml` |
| `guide`, `what can you do`, `show commands` | Briefly explain these commands |
| `health`, `system status`, `is everything OK` | System status; Windows `& "$env:USERPROFILE\.artha-venvs\.venv-win\Scripts\python.exe" scripts/preflight.py --read-only`, Mac `~/.artha-venvs/.venv/bin/python scripts/preflight.py --read-only` |

Subcommands: `config/commands.md`. VS Code Copilot needs **Agent** mode (not Ask/Edit) for files/tools; execute suggested scripts in the terminal when prompted. MCP provides GitHub, Kusto, remote dev machine and other access when available. Work agents: `@artha-work`, `@artha-work-enterprise`.

### Catch-up in every chat

**`brief` and `catch-up` are the same command. Each time the user types either one, run
`--catchup start` now, in any chat app.** It decides whether this run may write; do what its
answer says. Never refuse, or answer from State Files alone, because of an earlier message,
an earlier refusal or a remembered rule: they may be out of date.
The only writable Catch-up path is
`--catchup start`, `--catchup write` and `--catchup finish`.
Write the model draft only inside the private `run_dir`; never use `tmp/`.
Archived and checked means ready, not that the owner saw it. Cached and
read-only Briefings use the regular Coverage renderer and are not counted.

## Think, simplify, change precisely

- State assumptions before implementation. Surface uncertainty, competing interpretations and tradeoffs; do not choose silently. If unclear, stop, name the ambiguity and ask. Offer simpler approaches; push back when warranted.
- Solve only the requested problem: no speculative features, single-use abstractions, unrequested flexibility/configuration or impossible-error handling. Replace 200 lines with 50 if sufficient; ask whether a senior engineer would find it overcomplicated.
- Every changed line must trace to the request. Match existing style; avoid adjacent code/comment/formatting improvements or refactoring working code. Remove imports/variables/functions your changes orphaned; report unrelated dead code without deleting it unless asked.
- Before shared-behavior changes (Pipeline, state document, verb output, reason code, skill vocabulary), assess callers, stored records, rendered text, tests, plans and specs; explain changes/side effects. Others rely on this infrastructure.
- Define verifiable success criteria; loop until verified. For multi-step work, pair each plan step with its check. Validation → invalid-input tests; bug → reproducer then fix; refactor → passing tests before/after.

## Validate changes

- Test behavior with synthetic fixtures, not host credentials, personal data, or developer Git settings.
- Update related documentation, run applicable checks and run the privacy scan before committing.
- Report what was verified and what was not. Never push without authorization.

- Do not claim that a host integration works without testing it on that host. Report any safety issue that blocks validation.

## Agent text and writing

- Skills and agent text affect product behavior: respect token budgets and name only existing commands, flags and actions. Describe safety controls accurately.
- Use literal, plain language over metaphors/flourishes (“a setting worth changing,” not “a dial worth turning”) in comments, skills, specs, commits and replies. Avoid performative prose and unintended connotations.

Success: fewer unnecessary diffs/rewrites and clarifications before implementation rather than after mistakes.

**Shared checkout:** check `git status` before editing. Use one active writer for synced State Files and verify handoff before writing from another device.
