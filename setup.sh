#!/usr/bin/env bash
# Artha setup
#
# Usage:
#   bash setup.sh
#
# What this does:
#   1. Checks prerequisites (Python 3.11+, Git, age)
#   2. Creates a virtual environment at ~/.artha-venvs/.venv
#   3. Installs Python dependencies
#   4. Copies the starter profile, connectors and State templates if absent
#   5. Activates the PII safety git hook

set -euo pipefail

# ── Colors (only when stdout is a terminal) ──────────────────────────────────
if [ -t 1 ]; then
  RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
  BLUE='\033[0;34m'; BOLD='\033[1m'; DIM='\033[2m'; RESET='\033[0m'
else
  RED=''; GREEN=''; YELLOW=''; BLUE=''; BOLD=''; DIM=''; RESET=''
fi

pass()  { echo -e "  ${GREEN}✓${RESET}  $1"; }
fail()  { echo -e "  ${RED}✗${RESET}  $1" >&2; }
warn()  { echo -e "  ${YELLOW}!${RESET}  $1"; }
info()  { echo -e "  ${BLUE}→${RESET}  $1"; }
blank() { echo ""; }
copy_if_absent() {
  (
    source=$1 target=$2 temp=
    trap 'if [ -n "$temp" ]; then rm -f -- "$temp"; fi' EXIT
    copy_failed() { printf 'Setup copy failed: %s -> %s\n' "$source" "$target" >&2; return 1; }
    if [ -d "$target" ]; then copy_failed; exit 1; fi
    if [ -e "$target" ] || [ -L "$target" ]; then exit 0; fi
    [ -f "$source" ] || { copy_failed; exit 1; }
    for attempt in 1 2 3 4 5 6 7 8 9 10; do
      candidate="$target.artha-setup-$$-$attempt"
      if ( set -C; : > "$candidate" ) 2>/dev/null; then temp=$candidate; break; fi
    done
    [ -n "$temp" ] || { copy_failed; exit 1; }
    if ! cat "$source" > "$temp"; then copy_failed; exit 1; fi
    if ln "$temp" "$target" 2>/dev/null; then exit 0; fi
    if [ -e "$target" ] || [ -L "$target" ]; then
      if [ -d "$target" ]; then copy_failed; exit 1; fi
      exit 0
    fi
    copy_failed
    exit 1
  )
}

# ── Header ────────────────────────────────────────────────────────────────────
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
echo -e "${BOLD}   A R T H A  —  Personal Intelligence OS                        ${RESET}"
echo -e "${BOLD}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${RESET}"
blank

# ── [1/4] Prerequisite checks ─────────────────────────────────────────────────
echo -e "${BOLD}[1/4] Checking prerequisites...${RESET}"

ERRORS=0

# Python 3.11+
if command -v python3 &>/dev/null; then
  PYMAJ=$(python3 -c 'import sys; print(sys.version_info.major)')
  PYMIN=$(python3 -c 'import sys; print(sys.version_info.minor)')
  PYVER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')
  if [ "$PYMAJ" -ge 3 ] && [ "$PYMIN" -ge 11 ]; then
    pass "Python ${PYVER}"
  else
    fail "Python ${PYVER} found — Artha requires Python 3.11+."
    fail "Install a newer version from https://www.python.org/downloads/"
    ERRORS=$((ERRORS + 1))
  fi
else
  fail "Python 3 not found — install from https://www.python.org/downloads/"
  ERRORS=$((ERRORS + 1))
fi

# Git
if command -v git &>/dev/null; then
  GITVER=$(git --version | awk '{print $3}')
  pass "Git ${GITVER}"
else
  fail "Git not found — install from https://git-scm.com/"
  ERRORS=$((ERRORS + 1))
fi

# age and a private key are required for writable Catch-up, not installation.
if command -v age &>/dev/null; then
  pass "age (writable Catch-up also needs a private key)"
else
  warn "age not found — writable Catch-up requires age and a private key"
  warn "Install: brew install age (macOS) | sudo apt install age (Debian/Ubuntu)"
fi

if [ "$ERRORS" -gt 0 ]; then
  blank
  echo -e "${RED}${BOLD}Setup cannot continue — fix the issues above and re-run setup.sh${RESET}"
  exit 1
fi

blank

# ── [2/4] Virtual environment ─────────────────────────────────────────────────
echo -e "${BOLD}[2/4] Setting up virtual environment...${RESET}"
VENV_DIR="$HOME/.artha-venvs/.venv"

if [ -d "$VENV_DIR" ]; then
  pass "Virtual environment already exists at ~/.artha-venvs/.venv"
else
  info "Creating virtual environment at ~/.artha-venvs/.venv ..."
  python3 -m venv "$VENV_DIR"
  pass "Virtual environment created"
fi

# shellcheck disable=SC1090
source "$VENV_DIR/bin/activate"
blank

# ── [3/4] Dependencies ────────────────────────────────────────────────────────
echo -e "${BOLD}[3/4] Installing dependencies...${RESET}"
info "This takes ~30 seconds the first time (cached on subsequent runs)"
pip install -q --disable-pip-version-check -r scripts/requirements.txt
pass "Dependencies installed"
if [ ! -e ".claude/settings.json" ] && [ ! -L ".claude/settings.json" ]; then
  python tools/configure_agent_hooks.py
fi

# PII safety git hook
if git rev-parse --git-dir &>/dev/null 2>&1 && [ -z "$(git config --get core.hooksPath || true)" ]; then
  git config core.hooksPath .githooks 2>/dev/null && pass "PII safety hook activated" || true
fi

# Machine-local data directory (outside the synced folder)
mkdir -p ~/.artha-local && pass "~/.artha-local directory ensured"

blank

# ── [4/4] First-run files ──────────────────────────────────────────────────────
echo -e "${BOLD}[4/4] Initializing missing configuration and State...${RESET}"
if [ ! -e "config/user_profile.yaml" ] && [ ! -L "config/user_profile.yaml" ]; then
  copy_if_absent config/user_profile.starter.yaml config/user_profile.yaml
  pass "Starter profile copied → config/user_profile.yaml"
else
  pass "Existing profile preserved"
fi
if [ ! -e "config/connectors.yaml" ] && [ ! -L "config/connectors.yaml" ]; then
  copy_if_absent config/connectors.example.yaml config/connectors.yaml
  pass "Example connectors copied → config/connectors.yaml"
else
  pass "Existing connectors preserved"
fi
mkdir -p state
templates_dir=templates/state
[ -d "$templates_dir" ] || templates_dir=state/templates
for template in "$templates_dir"/*.md; do
  [ -f "$template" ] || continue
  name=${template##*/}
  [ "$name" = "README.md" ] && continue
  if [ ! -e "state/$name" ] && [ ! -L "state/$name" ] && [ ! -e "state/$name.age" ] && [ ! -L "state/$name.age" ]; then
    copy_if_absent "$template" "state/$name"
  fi
done
pass "Missing State Files initialized from $templates_dir; existing files preserved"
blank
info "1. Edit config/user_profile.yaml or run: \"\$HOME/.artha-venvs/.venv/bin/python\" artha.py --setup"
info "The wizard only fills an untouched starter profile; it leaves an edited profile unchanged."
info "Writable Catch-up requires age and a private key. Without them, Catch-up is read-only."
info "2. With age installed, generate a key once: age-keygen -o ~/.artha-local/age-key.txt"
info "Show its public key: age-keygen -y ~/.artha-local/age-key.txt; set encryption.age_recipient in config/user_profile.yaml."
info "Store its private key: \"\$HOME/.artha-venvs/.venv/bin/python\" scripts/vault.py store-key ~/.artha-local/age-key.txt"
info "Keep a secure backup of the private key; never commit it."
info "3. Generate instructions: \"\$HOME/.artha-venvs/.venv/bin/python\" scripts/generate_identity.py"
info "4. Run diagnostics: \"\$HOME/.artha-venvs/.venv/bin/python\" artha.py --doctor"
info "5. Open your AI app in this folder and type: brief"
