# Artha Workflow Modules

The incumbent Catch-up workflow lives in `catchup.md` and is loaded through §R in Artha.core.md.
The modules describe the phases; `--catchup start`, `--catchup write` and `--catchup finish`
are the only writable Catch-up path. A plain `pipeline.py` fetch is diagnostic only.

## Phase Architecture

The workflow is organized into **5 phases**, each containing a group of steps
that execute together:

| Phase | Steps | Module | Purpose |
|-------|-------|--------|---------|
| **Preflight** | 0–2b | [preflight.md](preflight.md) | Gate checks, in-memory state access, health-check |
| **Fetch** | 3–4d | [fetch.md](fetch.md) | Periodic triggers, data pull, context loading |
| **Process** | 5–7b | [process.md](process.md) | PII filter, domain routing, state updates |
| **Reason** | 8–11 | [reason.md](reason.md) | Cross-domain reasoning, research, briefing synthesis |
| **Finalize** | 12–19b | [finalize.md](finalize.md) | Alerts, action proposals, final text and protection |

## Customization

### Skipping steps

Set `workflow.skip_steps` in `config/user_profile.yaml`:
```yaml
workflow:
  skip_steps:
    - 1b    # Skip To Do sync
    - 15    # Skip To Do push
```

### Adding custom post-catch-up hooks

No hook writes State after `finish`. `finish` owns archival, history, health,
backup and the handoff seal. An existing hook is not a new writable phase.

### Phase dependencies

```
Preflight → Fetch → Process → Reason → Finalize
                                  ↑
                           Cross-domain reasoning
                           requires all domains
                           to be processed first
```

## Canonical Reference

The command router is `config/Artha.core.md` §R; the authoritative incumbent sequence is `catchup.md`.
These module files are documentation and customization guides — they do
NOT replace or override the core workflow.

## Metrics & Evaluation

The workflow instruments key phases for performance tracking:

| File | Source | Contents |
|------|--------|----------|
| `tmp/pipeline_metrics.json` | `pipeline.py` | Per-connector wall-clock timing, total fetch duration |
| `tmp/skills_metrics.json` | `skill_runner.py` | Per-skill execution times |
| `tmp/catchup_metrics.json` | `lib/metrics_collection.py` | Phase-level timing, counters, eval scores |

Run `python scripts/eval_runner.py` for a full report covering performance
trends, reviewed correctness and usefulness (reported separately), signal:noise ratio, and data freshness.
See `config/observability.md` for the eval command reference.
