# Artha - Personal Intelligence OS

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)

**Your life, organized by AI.**

Artha gives your AI assistant (Claude, Codex, Gemini, or GitHub Copilot) persistent context about your life: health, finance,
family, goals, home, immigration, work. Every conversation starts where the last one ended.

No server, no Docker. Plain files in a folder, sensitive ones encrypted with `age`, and your AI CLI. No telemetry.

---

## Get Started

You need **Python 3.11+**, **Git**, and an AI CLI ([Claude Code](https://docs.anthropic.com/en/docs/claude-code/overview), Codex CLI, [Gemini CLI](https://github.com/google-gemini/gemini-cli), or GitHub Copilot).

Download the release from the project page, or use GitHub's **Code** button to
copy the clone URL. Open a terminal in the downloaded or cloned Artha folder.

macOS or Linux (Bash):
```bash
bash setup.sh
```

Windows (PowerShell):
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

Both scripts check prerequisites, create a virtual environment, install dependencies, copy missing configuration and State
templates, and configure hooks. They do not connect accounts or generate a key. Before your first writable briefing:

1. **Set up your profile.** Edit the starter at `config/user_profile.yaml` or use the
   [terminal wizard](docs/quickstart.md#step-2-create-your-profile).
2. **Set up encryption:** install `age`, generate a key once, set its public recipient in your profile, and store its
   private key as described in [the Quick Start](docs/quickstart.md#step-3-set-up-encryption).
   Without `age` and a private key, Catch-up is read-only. Keep a secure backup of the private key.
3. **Generate instructions, then run Doctor** from the repository folder:

   ```bash
   "$HOME/.artha-venvs/.venv/bin/python" scripts/generate_identity.py
   "$HOME/.artha-venvs/.venv/bin/python" artha.py --doctor
   ```
   ```powershell
   & "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/generate_identity.py
   & "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" artha.py --doctor
   ```

4. Open your AI app in this folder and type **`brief`**, without a slash.
   [Connect accounts](docs/quickstart.md#optional-connect-a-data-source) later if you want more sources.

Stuck? [docs/troubleshooting.md](docs/troubleshooting.md).

---

## Everyday commands

Type these as plain words in your AI CLI (no leading `/`):

| Say | You get |
|---|---|
| `brief` / `catch me up` | Briefing: open items, calendar, alerts |
| `items` | Open action items |
| `goals` | Goal progress |
| `domain finance` | Deep dive on one domain (health, immigration, kids, home...) |
| `work` | Work briefing |
| `guide` | All commands |

---

## Development

```bash
pip install -e ".[dev]"
git config core.hooksPath .githooks     # privacy scans on commit and push
```

See [CONTRIBUTING.md](CONTRIBUTING.md#testing) for testing in a disposable checkout. More guides are in [docs/](docs/): supported CLIs, connectors, skills, actions,
Work OS, backup and restore, security.

---

## License

[AGPL v3](LICENSE). If you distribute a modified version (including as a hosted service), you must release your
modifications under AGPL v3.
