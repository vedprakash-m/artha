# Use Light Artha on two computers

Set up the second computer before letting it write. Only one computer can write
at a time, even when both use the same sync service. The steps are the same for
two computers running the same operating system or different ones.

In the commands below, replace `PY` with the path to your Artha Python interpreter
on that computer.

1. Verify the canonical checkout is on `main` and preserve all uncommitted work.
2. Install `age`; run `PY scripts/vault.py health`.
3. Provision the same age identity out of band with
   `PY scripts/vault.py store-key <owner-approved-key-file>`.
4. Verify that identity by decrypting a synthetic artifact for the configured
   recipient. Do not use an `ARTHA_AGE_KEY` environment value as proof.
5. Sign in separately for each enabled provider connector. OAuth tokens are not
   shared between computers. For Google, run `PY scripts/setup_google_oauth.py --read-only`;
   for Microsoft, run `PY scripts/setup_msgraph_oauth.py --reauth`.
   If you use Google Calendar, run
   `PY -B scripts/pipeline.py --source google_calendar --confirm-scope --calendar-id ID`
   on each computer. Use the exact calendar ID bound to that computer and type it
   again when prompted.
6. Run the first machine-local State File baseline:
   `PY scripts/state_guard.py snapshot`. If it reports `POPULATED WITHOUT AN OWNER MARKER`,
   rename the backup folder to a new, unused name beside it, such as
   `state-backups.before-marker`. If `ARTHA_STATE_BACKUP_DIR` is set, rename the
   folder it points to.
   Never delete it. Run `PY scripts/state_guard.py snapshot`,
   `PY scripts/state_guard.py verify` and `PY scripts/state_guard.py drill`.
   The backup root belongs to this checkout; a populated folder without a marker is not adopted automatically.
7. Report the effective Engine mode:
   `PY scripts/catchup_core/cli.py health --json`.
8. Let `brief` finish on the outgoing computer. `--catchup finish` seals the handoff
   after the snapshot and restore drill. Wait until sync reports "up to date" on both computers.
9. On the receiving computer, open a new chat and run `brief` first. A `start` that finds
   an unfinished Catch-up on the other computer returns `other_machine`. Only `start --take-over`
   takes it after a local snapshot and drill; it does not imply that the other computer
   has stopped or that its pending uploads are known. Until the first `brief` there,
   ordinary State File writes may be refused. `handoff.py verify` is always read-only:
   it cannot accept a handover. It reports `unverified ... takeover observed` on a host
   whose last accepted handover was replaced by the other host, which is expected after a switch.
   If `start` returns `refused`, the chat shows the exact reason and stops without
   producing a read-only Briefing.
10. Treat failed protection as read-only. Conflicts and uninspected write
    refusals stop takeover. Local visibility cannot prove an offline host has
    no pending upload; concurrent writing is not supported.
11. If the chat app sandboxes commands, grant it access to `~/.artha-local` and the credential store.

**Computer names:** Keep each computer's name stable. Handoff and connector sign-in
can use different forms of that name. If a rename interrupts a handoff or credential
renewal, restore the recorded name before retrying. Do not take over to clear a
name mismatch.

Before switching hosts, let `brief` finish. Wait until the configured sync provider reports up to date on
both hosts.

The checklist is complete only when the owner records a real handoff result.
