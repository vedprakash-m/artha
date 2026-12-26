# Implementation status

## Operating mode

Light mode is the default and only operating mode: file-based Catch-up on either configured writer, one active writer at a time,
automatic sealed handoff (`handoff.py auto-seal`, Stop hook) checked on arrival (`preflight.py --handoff-check`).
`cutover` stays `false` in `config/catchup_core.yaml`. Details: `docs/sync-conflicts.md`, `docs/light-artha-second-laptop.md`, `config/workflow/development.md`.

The Catch-up Engine (`scripts/catchup_core/`, `docs/catchup-core.md`) is dormant. There is no authority host, release
signature, renewal or retirement process, and no reversible Engine rollback; re-enabling the Engine would need its own
specification, evidence review and owner approval.

## Known limits

- Offline concurrent writes are detected best-effort, not prevented; the handoff cannot prove the other writer stopped.
- Configured writers outside the Markdown allowlist still publish directly.
- Held: the offline sync lab (S0a) and a recorded platform A-to-B return handoff.

## History

Earlier status and handoff history are in git history and `CHANGELOG.md`; closed
specifications are archived separately.
