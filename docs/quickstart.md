# Artha Quick Start Guide

Install Artha and get your first Briefing. Connecting an account is optional.

## The Fast Way (macOS / Linux / Windows)

Download the release from the project page, or use GitHub's **Code** button to
copy the clone URL. Open a terminal in the downloaded or cloned Artha folder.

```bash
bash setup.sh
```

Windows (PowerShell):
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

Both scripts install dependencies, copy a minimal profile and missing State templates, and configure hooks.
They do not connect accounts or generate a key. After setup, start at [Step 2](#step-2-create-your-profile)
and follow the remaining steps in order.

**What you need: Python 3.11+ and Git for cloning.** `age` and a private key are required for writable Catch-up;
without them, Catch-up is read-only.

---

## Prerequisites

| Prerequisite | Why | Notes |
|---|---|---|
| **Python 3.11+** | Runs all Artha scripts | [python.org](https://www.python.org/downloads/) |
| **Git** | Clone the repo | [git-scm.com](https://git-scm.com/) |
| **`age`** | Encrypts sensitive State Files; required with a private key for writable Catch-up | `brew install age` · `sudo apt install age` · `winget install FiloSottile.age` |
| **An AI CLI** | Runtime — Artha runs *inside* your chosen CLI | [Gemini CLI](https://github.com/google-gemini/gemini-cli) · [GitHub Copilot](https://github.com/features/copilot) · [Claude Code](https://docs.anthropic.com/en/docs/claude-code/overview) |

A Google account (Gmail + Calendar) is optional but recommended for the best experience.

---

## Step 1: Clone & Install

Follow [the installation steps above](#the-fast-way-macos--linux--windows).

---

## Step 2: Create Your Profile

Setup creates `config/user_profile.yaml` from the minimal starter and never overwrites an existing profile.
The populated example is reference material only. Edit the local profile and set your name, one email
address, and your timezone. Leave the explicit empty device and redaction policies in place unless you
intend to configure them. The fields to edit are:

```yaml
family:
  primary_user:
    name: "Your Name"
    emails:
      gmail: "you@example.com"    # or outlook/icloud — at least one required

location:
  timezone: "Etc/UTC"   # replace with your IANA timezone
```

Alternatively, run the terminal wizard on an untouched starter profile. The wizard leaves an edited
profile unchanged; make later changes directly in `config/user_profile.yaml`.

```bash
"$HOME/.artha-venvs/.venv/bin/python" artha.py --setup
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" artha.py --setup
```

---

## Step 3: Set Up Encryption

Mac (bash):
```bash
mkdir -p ~/.artha-local
age-keygen -o ~/.artha-local/age-key.txt
age-keygen -y ~/.artha-local/age-key.txt
```

Windows (PowerShell):
```powershell
New-Item -ItemType Directory -Force "$HOME\.artha-local" | Out-Null
age-keygen -o "$HOME\.artha-local\age-key.txt"
age-keygen -y "$HOME\.artha-local\age-key.txt"
```

Set `encryption.age_recipient` in `config/user_profile.yaml` to the public key shown by `age-keygen -y`.
Then store the private key in your credential store:

```bash
"$HOME/.artha-venvs/.venv/bin/python" scripts/vault.py store-key ~/.artha-local/age-key.txt
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/vault.py store-key "$HOME\.artha-local\age-key.txt"
```

Keep a secure backup of the private key; never commit it. Setup only prints these instructions; it does not
generate or store the key. Without `age` and a private key, Catch-up remains read-only.

---

## Step 4: Generate Artha's Instruction File

From the repository folder, validate the profile and generate `config/Artha.md`:

```bash
"$HOME/.artha-venvs/.venv/bin/python" scripts/generate_identity.py --validate
"$HOME/.artha-venvs/.venv/bin/python" scripts/generate_identity.py
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/generate_identity.py --validate
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/generate_identity.py
```

## Step 5: Run Doctor

```bash
"$HOME/.artha-venvs/.venv/bin/python" artha.py --doctor
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" artha.py --doctor
```

## Step 6: Run Your First Catch-Up

Open your AI app in the Artha folder and type the plain word `brief`, without a slash.
To set up more Domains conversationally later, ask the AI app: **Help me set up my Artha domains.**

## Optional: Connect a Data Source

### Google (Gmail + Calendar) — recommended for most users

Before running the setup script you need a Google Cloud OAuth client (~15 min, one-time):

1. Go to [console.cloud.google.com](https://console.cloud.google.com/) → create a project (e.g., "Artha Personal")
2. **APIs & Services → Library** — enable **Gmail API** and **Google Calendar API**
3. **APIs & Services → OAuth consent screen** → External → fill App name ("Artha") and your email → under **Test users**, add your own Gmail address
4. **APIs & Services → Credentials → + Create Credentials → OAuth 2.0 Client ID** → Desktop app → note `client_id` and `client_secret`
5. Run the setup script and paste them when prompted:

```bash
"$HOME/.artha-venvs/.venv/bin/python" scripts/setup_google_oauth.py --read-only
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/setup_google_oauth.py --read-only
```

> **"This app isn't verified" warning:** During the Google login flow, Chrome/Firefox will show a red warning screen. Click **Advanced → Go to Artha (unsafe)** to proceed — this is expected for personal OAuth apps that haven't been submitted to Google for review.

After sign-in, add these two entries **under the existing `connectors:` key** in
`config/connectors.yaml`, alongside `rss_feed`. Replace `you@example.com` with the Google account
you authorized. Use your own main calendar: verify that its explicit ID matches your Google account
address in **Settings → your calendar → Integrate calendar → Calendar ID**. Do not enter the alias `primary`.

```yaml
  gmail:
    provider: google
    enabled: true
    auth: {method: oauth2, token_file: gmail-token.json}
    fetch:
      handler: connectors.google_email
      account_ref: you@example.com
      account_scope: personal
      collection: mailbox
      subjects: [owner]
      admission:
        allowed_sender_domains: []
        work_label_ids: []
        work_recipient_domains: []
        unknown_metadata: hold
    health_check: {handler: connectors.google_email, non_refreshing_auth: true}
  google_calendar:
    provider: google
    enabled: true
    auth: {method: oauth2, token_file: gcal-token.json}
    fetch:
      handler: connectors.google_calendar
      account: you@example.com
      calendar_ids: [you@example.com]
    health_check: {handler: connectors.google_calendar, non_refreshing_auth: true}
```

**Gmail:** New sender domains are held until you approve them by adding them to
`gmail.fetch.admission.allowed_sender_domains`. An empty list approves none. Do this only for domains you trust.
If your mailbox also contains work mail, list the Gmail label IDs and recipient domains to exclude in
`work_label_ids` and `work_recipient_domains`; the example is for a personal-only mailbox.

**Google Calendar:** In your foreground macOS Terminal or Windows console (not an AI shell or a pipe),
run the command for your system with the exact configured ID. Type that same ID when prompted to
confirm. Catch-up can then reuse the saved confirmation for that account and calendar on this device.
This confirmation is unavailable on Linux.

```bash
"$HOME/.artha-venvs/.venv/bin/python" -B scripts/pipeline.py --source google_calendar --confirm-scope --calendar-id "you@example.com"
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" -B scripts/pipeline.py --source google_calendar --confirm-scope --calendar-id "you@example.com"
```

### Outlook / Microsoft 365

```bash
"$HOME/.artha-venvs/.venv/bin/python" scripts/setup_msgraph_oauth.py
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/setup_msgraph_oauth.py
```

Sign in with your personal Microsoft account. Under the existing `connectors:` key in
`config/connectors.yaml`, add:

```yaml
  outlook_email_personal:
    provider: microsoft
    enabled: true
    auth: {method: oauth2, token_file: msgraph-personal-token.json}
    fetch: {handler: scripts/connectors/msgraph_email.py, folder: inbox}
  outlook_calendar_personal:
    provider: microsoft
    enabled: true
    auth: {method: oauth2, token_file: msgraph-personal-token.json}
    fetch: {handler: scripts/connectors/msgraph_calendar.py, calendar_ids: ["YOUR_GRAPH_CALENDAR_ID"]}
```

Use a Microsoft Graph calendar ID (from `GET /me/calendars` for the same account). Omitting
`calendar_ids` lets the connector discover calendars instead. The unsuffixed `outlook_email` and
`outlook_calendar` names are Work routes and are held in Personal Catch-up.

### iCloud Mail / Calendar

```bash
"$HOME/.artha-venvs/.venv/bin/python" scripts/setup_icloud_auth.py
```
```powershell
& "$HOME\.artha-venvs\.venv-win\Scripts\python.exe" scripts/setup_icloud_auth.py
```

Use an Apple app-specific password; setup stores it in the OS credential store, not in YAML.
Under the existing `connectors:` key, add:

```yaml
  icloud_email:
    provider: icloud
    enabled: true
    auth: {method: app_password}
    fetch: {handler: scripts/connectors/imap_email.py, folder: inbox}
  icloud_calendar:
    provider: icloud
    enabled: true
    auth: {method: app_password}
    fetch: {handler: scripts/connectors/caldav_calendar.py, calendar_filter: ["YOUR_CALENDAR_NAME"]}
```

The iCloud filter matches part of a calendar name or URL, ignoring case; use a unique match.
Outlook and iCloud fetches only read provider data. They run during writable Personal Catch-up
without a separate sender-approval or calendar-confirmation prompt. Read-only Catch-up does not
fetch them, and connected read-only health checks do not support their authentication.

### No cloud accounts

The public RSS feed needs no account. Writable Catch-up still requires `age` and a private key.

---

## Troubleshooting

See [docs/troubleshooting.md](troubleshooting.md) for common issues.
See [docs/supported-clis.md](supported-clis.md) for CLI-specific setup.
