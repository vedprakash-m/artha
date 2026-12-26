# External Agent Drop Folder

Drop `.agent.md` files here to register new external agents with Artha.

## To Register a New Agent

1. Create a file named `<agent-name>.agent.md` in this folder with the required YAML frontmatter.
2. Run: `python scripts/agent_manager.py discover` to see unregistered agents.
3. Run: `python scripts/agent_manager.py register` to register all unregistered agents.
4. Or: `python scripts/agent_manager.py register --file config/agents/external/<name>.agent.md`

## Required Frontmatter Fields

```yaml
---
name: my-agent
label: My Agent Display Label
description: What this agent specializes in
domains:
  - documentation
trust_tier: external          # untrusted | external | verified | trusted | owned
keywords:
  - keyword one
  - keyword two
exclude_keywords:
  - exclude me
routing:
  min_confidence: 0.6
invocation:
  timeout_seconds: 60
  max_response_chars: 4000
  auto_dispatch: false
  auto_dispatch_after: 10     # promote to auto after N successful dispatches
pii_profile:
  allow:
    - REGION
    - HOSTNAME
fallback_cascade:
  - kb
  - kusto
  - cowork
---
```

