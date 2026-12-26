# setup.ps1 — Artha setup for Windows
# Mirrors the behaviour of setup.sh on macOS/Linux.
#
# Usage (from a PowerShell prompt in the Artha directory):
#   Set-ExecutionPolicy RemoteSigned -Scope CurrentUser   # run once if needed
#   .\setup.ps1
#
# What this script does:
#   [1/5] Check prerequisites: Python 3.11+, Git, age
#   [2/5] Create / activate virtual environment
#   [3/5] Install dependencies
#   [4/5] Copy the starter profile and connectors if absent
#   [5/5] Initialize missing State and show key instructions
#
# Zero new binary dependencies — uses only Python, Git, and age (all documented
# as Artha prerequisites).  See docs/quickstart.md for manual steps.
#

$ErrorActionPreference = "Stop"

# ── Colour helpers ────────────────────────────────────────────────────────────
function Write-Pass  { param($msg) Write-Host "  [OK]  $msg" -ForegroundColor Green }
function Write-Fail  { param($msg) Write-Host " [FAIL] $msg" -ForegroundColor Red }
function Write-Warn  { param($msg) Write-Host " [WARN] $msg" -ForegroundColor Yellow }
function Write-Info  { param($msg) Write-Host "  [->]  $msg" -ForegroundColor Cyan }
function Write-Step  { param($msg) Write-Host "`n$msg" -ForegroundColor White }
function Copy-NewFile {
    param([string]$Source, [string]$Target)
    $temp = $null
    $created = $false
    $Target = [System.IO.Path]::GetFullPath($Target)
    try {
        $existing = Get-Item -Force -LiteralPath $Target -ErrorAction SilentlyContinue
        if ($existing) {
            if ($existing.PSIsContainer) { throw "target is a directory" }
            return
        }
        if (-not (Test-Path -LiteralPath $Source -PathType Leaf)) { throw "source is missing" }
        $parent = [System.IO.Path]::GetDirectoryName($Target)
        $temp = Join-Path $parent (".artha-setup-" + [guid]::NewGuid().ToString("N"))
        $destination = [System.IO.File]::Open($temp, [System.IO.FileMode]::CreateNew,
            [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
        $created = $true
        try {
            $inputStream = [System.IO.File]::OpenRead($Source)
            try { $inputStream.CopyTo($destination) } finally { $inputStream.Dispose() }
        } finally { $destination.Dispose() }
        try {
            [System.IO.File]::Move($temp, $Target)
            $created = $false
        } catch [System.IO.IOException] {
            $existing = Get-Item -Force -LiteralPath $Target -ErrorAction SilentlyContinue
            if ($existing -and -not $existing.PSIsContainer) { return }
            throw
        }
    } catch {
        throw "Setup copy failed: $Source -> $Target ($_)"
    } finally {
        if ($created) { [System.IO.File]::Delete($temp) }
    }
}

# ── Locate the script's own directory (handles being called from any cwd) ─────
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $ScriptDir

Write-Host ""
Write-Host "  ╔══════════════════════════════════════════════════════════╗" -ForegroundColor Cyan
Write-Host "  ║  Artha — Personal Intelligence OS   Windows Quick Setup ║" -ForegroundColor Cyan
Write-Host "  ╚══════════════════════════════════════════════════════════╝" -ForegroundColor Cyan
Write-Host ""

# ── [1/5] Prerequisites ───────────────────────────────────────────────────────
Write-Step "[1/5] Checking prerequisites..."

# Python: try 'python', then the Windows py launcher
$PythonCmd = $null
$PythonVersion = $null

foreach ($candidate in @("python", "py")) {
    try {
        $verOutput = & $candidate --version 2>&1 | Select-Object -First 1
        if ($verOutput -match "Python (\d+)\.(\d+)") {
            $maj = [int]$Matches[1]
            $min = [int]$Matches[2]
            if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                $PythonCmd = $candidate
                $PythonVersion = "Python $maj.$min"
                break
            }
        }
    } catch { }
}

if ($PythonCmd) {
    Write-Pass "$PythonVersion (via '$PythonCmd')"
} else {
    Write-Fail "Python 3.11+ not found."
    Write-Warn "Install from https://www.python.org/downloads/ or the Microsoft Store."
    Write-Warn "After installing, re-run this script."
    exit 1
}

# Git
try {
    $gitVer = git --version 2>&1 | Select-Object -First 1
    Write-Pass $gitVer
} catch {
    Write-Warn "Git not found — recommended but not required for basic use."
    Write-Warn "Install from https://git-scm.com/download/win"
}

# age and a private key are required for writable Catch-up, not installation.
$ageFound = $false
try {
    $ageVer = age --version 2>&1 | Select-Object -First 1
    Write-Pass "age $ageVer (writable Catch-up also needs a private key)"
    $ageFound = $true
} catch {
    Write-Warn "age not found — writable Catch-up requires age and a private key."
    Write-Warn "Install via: winget install FiloSottile.age"
    Write-Warn "Or download from: https://github.com/FiloSottile/age/releases"
}

# ── [2/5] Virtual environment ─────────────────────────────────────────────────
Write-Step "[2/5] Setting up virtual environment..."

$VenvRoot = Join-Path $HOME ".artha-venvs"
$VenvPath = Join-Path $VenvRoot ".venv-win"
$VenvPython = Join-Path $VenvPath "Scripts\python.exe"
$VenvActivate = Join-Path $VenvPath "Scripts\Activate.ps1"
New-Item -ItemType Directory -Force (Join-Path $HOME ".artha-local") | Out-Null

if (-not (Test-Path $VenvPath)) {
    Write-Info "Creating venv at $VenvPath ..."
    & $PythonCmd -m venv $VenvPath
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Failed to create virtual environment."
        exit 1
    }
    Write-Pass "Virtual environment created."
} else {
    Write-Pass "Virtual environment already exists at $VenvPath"
}

# Activate the venv for the rest of this script
& $VenvActivate

# ── [3/5] Install dependencies ────────────────────────────────────────────────
Write-Step "[3/5] Installing dependencies..."

$RequirementsFile = Join-Path $ScriptDir "scripts\requirements.txt"
if (-not (Test-Path $RequirementsFile)) {
    Write-Fail "requirements.txt not found at $RequirementsFile"
    exit 1
}

Write-Info "Running: pip install -r scripts\requirements.txt"
& $VenvPython -m pip install -r $RequirementsFile --quiet --upgrade
if ($LASTEXITCODE -ne 0) {
    Write-Fail "pip install failed — check your internet connection."
    exit 1
}
Write-Pass "Dependencies installed."

# Portable hooks are shared by Copilot/VS Code and Claude; never embed this host's absolute paths.
$HookSettings = Join-Path $ScriptDir ".claude\settings.json"
if (-not (Get-Item -Force -LiteralPath $HookSettings -ErrorAction SilentlyContinue)) {
    & $VenvPython (Join-Path $ScriptDir "tools/configure_agent_hooks.py") --root $ScriptDir
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Agent hook setup failed; existing settings and domain records were preserved."
        exit 1
    }
}

# ── [4/5] Profile and connectors ──────────────────────────────────────────────
Write-Step "[4/5] Checking profile and connectors..."

$ProfileFile  = Join-Path $ScriptDir "config\user_profile.yaml"
$StarterFile  = Join-Path $ScriptDir "config\user_profile.starter.yaml"
$ConnectorsFile = Join-Path $ScriptDir "config\connectors.yaml"
$ExampleConnectors = Join-Path $ScriptDir "config\connectors.example.yaml"

if (-not (Get-Item -Force -LiteralPath $ProfileFile -ErrorAction SilentlyContinue)) {
    Copy-NewFile $StarterFile $ProfileFile
    Write-Pass "Starter profile copied → config\user_profile.yaml"
} else {
    Write-Pass "Profile already exists at config\user_profile.yaml"
}
if (-not (Get-Item -Force -LiteralPath $ConnectorsFile -ErrorAction SilentlyContinue)) {
    Copy-NewFile $ExampleConnectors $ConnectorsFile
    Write-Pass "Example connectors copied → config\connectors.yaml"
} else {
    Write-Pass "Existing connectors preserved"
}

# Install PII git hook without replacing an existing Git setting.
if ((Test-Path (Join-Path $ScriptDir ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
    git rev-parse --git-dir 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        $hookPath = git config --get core.hooksPath 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $hookPath) {
            git config core.hooksPath .githooks 2>$null
            if ($LASTEXITCODE -eq 0) { Write-Pass "PII safety hook activated" }
            else { Write-Warn "Could not install git hook — run 'make pii-scan' manually before commits." }
        } else {
            Write-Pass "Existing Git hook setting preserved"
        }
    }
} else {
    Write-Warn ".git directory not found — skipping hook installation (not a git repo?)."
}

# ── [5/5] First-run State ─────────────────────────────────────────────────────
Write-Step "[5/5] Initializing missing State..."
$StateDir = Join-Path $ScriptDir "state"
$TemplatesDir = Join-Path $ScriptDir "templates\state"
if (-not (Test-Path -LiteralPath $TemplatesDir -PathType Container)) {
    $TemplatesDir = Join-Path $StateDir "templates"
}
New-Item -ItemType Directory -Force $StateDir | Out-Null
if (Test-Path -LiteralPath $TemplatesDir -PathType Container) {
    Get-ChildItem -LiteralPath $TemplatesDir -Filter "*.md" -File | ForEach-Object {
        if ($_.Name -eq "README.md") { return }
        $target = Join-Path $StateDir $_.Name
        $sealed = "$target.age"
        if (-not (Get-Item -Force -LiteralPath $target -ErrorAction SilentlyContinue) -and
            -not (Get-Item -Force -LiteralPath $sealed -ErrorAction SilentlyContinue)) {
            Copy-NewFile $_.FullName $target
        }
    }
}
Write-Pass "Missing State Files initialized from $TemplatesDir; existing files preserved"

Write-Host ""
Write-Host "  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host "  Artha setup is complete!                                       " -ForegroundColor Green
Write-Host "  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" -ForegroundColor Cyan
Write-Host ""
Write-Info "Virtual environment: $VenvPath"
Write-Info "Activate manually:  & '$VenvActivate'"
Write-Host ""
Write-Info "1. Edit config/user_profile.yaml or run: & '$VenvPython' artha.py --setup"
Write-Info "The wizard only fills an untouched starter profile; it leaves an edited profile unchanged."
Write-Info "Writable Catch-up requires age and a private key. Without them, Catch-up is read-only."
Write-Info '2. With age installed, generate a key once: age-keygen -o "$HOME/.artha-local/age-key.txt"'
Write-Info 'Show its public key: age-keygen -y "$HOME/.artha-local/age-key.txt"; set encryption.age_recipient in config/user_profile.yaml.'
Write-Info "Store its private key: & '$VenvPython' scripts/vault.py store-key `"`$HOME/.artha-local/age-key.txt`""
Write-Info "Keep a secure backup of the private key; never commit it."
Write-Info "3. Generate instructions: & '$VenvPython' scripts/generate_identity.py"
Write-Info "4. Run diagnostics: & '$VenvPython' artha.py --doctor"
Write-Info "5. Open your AI app in this folder and type: brief"
