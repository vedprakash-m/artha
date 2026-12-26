# Cross-Platform Git + OneDrive Setup for Artha

OneDrive can synchronize both working files and Git's `.git` directory. If two
machines share a Git index through OneDrive, index conflicts can look like
working-file changes. Keep Git metadata local to each machine.

## Recommended layout

Clone the Artha repository outside OneDrive on each machine. Use the URL for
your repository, and use Git to share committed code changes. Configure OneDrive
only for the Artha data you intend to sync; do not move `.git` into OneDrive.
Before enabling a second writer, follow the [additional-writer checklist](light-artha-second-laptop.md).

## Existing checkout inside a synced folder

Before changing an existing setup, preserve uncommitted work, local-only Git
history, and a verified State backup. Do not delete or replace `.git` in place
or reset a dirty checkout. If your checkout sits in a synced folder, set up a fresh clone at a local path outside that folder
and verify that your changes and State are recoverable before retiring the old
checkout.

On macOS, the OneDrive File Provider exclusion attribute is available for local
use. Do not assume that setting it on one machine excludes `.git` on another
machine. Windows does not have the same attribute. Keeping both checkouts
outside the synced folder avoids relying on this exclusion.

## Switching machines

1. Finish any open Catch-up and follow the [handoff and conflict runbook](sync-conflicts.md).
2. Check `git status` and preserve uncommitted changes. Update the local branch
   from the configured Git remote when ready to make code changes.
3. Before pushing, review what is staged and run the repository's privacy checks.
   Keep private settings, State Files, `briefings/`, `summaries/`, and `backups/`
   out of Git. See [Publishing](publishing.md) for the public export workflow.

A clean Git status does not prove OneDrive has finished syncing. If a conflict
leaves files unexpectedly modified, inspect them with `git status` and `git diff`
and follow the runbook. Do not discard changes just to clear the status.
