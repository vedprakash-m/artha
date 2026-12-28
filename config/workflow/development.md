# Authorized development

1. Read the requested specification, applicable contracts and the current implementation before editing.
2. Work only in the designated checkout on `main`, as required by `.github/copilot-instructions.md`; do not create worktrees or task branches. If launched elsewhere, stop and continue in a main-checkout session. Preserve unique work and unrelated changes, never force-switch a dirty checkout, and keep private production payloads out of fixtures.
3. State assumptions and verifiable acceptance cases. The owner's implementation request authorizes routine local fixes;
   it does not manufacture another adult's consent, external-action approval, live UAT or a release decision.
4. Reproduce defects with synthetic, isolated tests, then repair the relevant boundary. Use `tools/run_tests_isolated.py`
   for the full suite; never exercise production persistence to validate code. When
   `~/.artha-local/tests-not-allowed-here` exists, tests must not run on that computer in any form: use GitHub or
   another computer. Never remove the file, bypass it, or run a copy without the check; only the owner decides.
5. Run the applicable quality gates, generated-register checks and privacy scan. Record actual results and remaining gaps.
   CI checks capability-register drift with `python tools/gen_capability_register.py --check`; run it locally before a push.
   Before finalizing a change, run `python tools/check_spec_drift.py`; if the private canonical specs are in another checkout, pass `--spec-dir PATH` to check them against this checkout.
6. Light mode is the only operating mode: `cutover` stays `false` and there is no release, signature, renewal or
   authority-host step. Keep unreviewed action types disabled until their evidence exists, and do not replace missing
   outcomes with test counts or inferred capability success. Follow the standing Git delivery instructions once checks pass.

## Several devices, one checkout

If several devices share a checkout, use one designated writer. Before editing, run `git status` and
look at recently modified files; never edit, stage or reformat another machine's uncommitted changes. Use
the handoff marker for an open Catch-up. The last `finish` step seals it after
backup verification; a different host cannot take it without explicit `--take-over`.
That first snapshots and drills locally. A conflict copy or uninspected write
refusal still stops a takeover. The check cannot prove that an offline device
has no pending upload, so one device remains the supported writer. Keep commits
local unless the owner separately directs a push.
Never run two Catch-ups or two vault/encrypt operations at once.
