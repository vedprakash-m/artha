#!/usr/bin/env python3
"""
privacy_scan.py — shared privacy gate for pre-commit, pre-push, make and CI
===========================================================================
One policy, four entry points (re-artha §12.9 WP-00, §12.11):

    privacy_scan.py --staged                 # pre-commit: the index
    privacy_scan.py --range <rev-list args>  # pre-push / CI: every commit in a range
    privacy_scan.py --tracked                # make pii-scan: tracked + untracked nonignored working bytes
    privacy_scan.py --unpushed               # make pii-scan: commits not on any remote
    privacy_scan.py --history                # one-time audit: every commit reachable from any ref
    privacy_scan.py --tracked --denylist PATH # override config/privacy_denylist.local.txt
    privacy_scan.py --tracked --require-denylist # missing/empty denylist is an error

Layers
------
1. Forbidden names and directories (any depth, any commit in a range).
2. Secret and fast-PII regexes over content, regardless of extension.
3. ``scripts/pii_guard.py`` deep scan of text content.
4. gitleaks over the same commits or selected working-tree bytes.

The optional literal denylist is separate from generic rules.  It is loaded from
config/privacy_denylist.local.txt unless --denylist PATH is supplied; it never
reads an environment variable or an owner profile.  Every literal, including
short or numeric values, is matched case-insensitively at Unicode word
boundaries.  Findings name its physical line number, never its value.

The gate **fails closed**: a missing or crashing scanner is a finding, never a
pass.  Nothing here has a bypass switch; the only exemptions are the reviewed
lists below, which are exact paths.
"""
from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import io, zipfile
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import tomllib
import unicodedata
from bisect import bisect_right
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Iterator

ARTHA_DIR = Path(__file__).resolve().parent.parent
if ARTHA_DIR.name == ".git":
    ARTHA_DIR = ARTHA_DIR.parent
PII_GUARD = ARTHA_DIR / "scripts" / "pii_guard.py"
DEFAULT_DENYLIST = "config/privacy_denylist.local.txt"
DAILY_MARKER = ".daily-repository"
APPROVAL_CONFIG = "privacy.approval"

# ─── Layer 1: forbidden names ───────────────────────────────────────────────
FORBIDDEN_PATTERNS = [
    "config/user_profile.yaml",
    "config/artha_config.yaml",
    "config/Artha.identity.md",
    "config/privacy_denylist.local.txt",
    "config/private_names.local.txt",
    "config/routing.yaml",
    "config/catchup_core.yaml",
    "config/contacts.md",
    "config/contacts.md.age",
    ".artha-decrypted",
    "*.artha-decrypted",          # OneDrive conflict copies of the vault lock marker
    ".tokens/*",
    "*.token.json",
    "*token*.json",
    "*creds*.json",
    "*credentials*.json",
    "cv.md",
    "cv-short.md",
    "article-digest.md",
    "scripts/render_*_cv.py",
    "scripts/career_docx_visual_*.py",
    "output/*",
    "*.jsonl",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
]

FORBIDDEN_DIR_PREFIXES = [
    "briefings/",
    "summaries/",
    "tmp/",
    ".tokens/",
    "state/",
    "backups/",
    ".archive/",
    "inbox/",
    "logs/",
    "databases/",
    "keys/",
    "tokens/",
    "credentials/",
    "cache/",
    "caches/",
    ".cache/",
    ".venv/",
    ".venv-win/",
    "venv/",
    "env/",
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
]

_FORBIDDEN_FILE = re.compile(
    r"(?i)(?:^\.env(?:\..*)?$|^id_rsa|conflicted|conflict[ _-]copy| - copy(?:\b|$)|\.pre-.*-bak$|"
    r"\.(?:age|db(?:-(?:shm|wal))?|sqlite(?:3)?(?:-(?:shm|wal))?|pem|key|p12|pfx|p8|env|bak.*)$)")

# ─── Layer 2: secret patterns ───────────────────────────────────────────────
SECRET_PATTERNS = [
    # Full bech32 key body (58 chars); the bare prefix appears in code and docs.
    (re.compile(r"AGE-SECRET-KEY-1[QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L]{58}"), "age private key"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{36,}"), "GitHub token"),
    (re.compile(r'"client_secret"\s*:\s*"[A-Za-z0-9_\-]{20,}"'), "OAuth client secret"),
    (re.compile(r"-----BEGIN\s+(RSA|EC|DSA|OPENSSH)?\s*PRIVATE KEY-----"), "private key (PEM)"),
    (re.compile(r"sk-[A-Za-z0-9]{32,}"), "OpenAI API key"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), "Google API key"),
]

PII_PATTERNS = [
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "SSN"),
    (re.compile(r"\b9\d{2}-[789]\d-\d{4}\b"), "ITIN"),
    (re.compile(r"\b4\d{3}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b"), "Visa card"),
    (re.compile(r"\b5[1-5]\d{2}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b"), "Mastercard"),
    (re.compile(r"\b3[47]\d{2}[\s\-]?\d{6}[\s\-]?\d{5}\b"), "Amex"),
]

ALLOWLIST_PATTERNS = [
    re.compile(r"\d{3}-\d{7}-\d{7}"),    # Amazon order number
    re.compile(r"\*{4}\d{4}"),            # masked card (already redacted)
    re.compile(r"[A-Z]{3}\d{10}"),        # USCIS receipt numbers
]

RAW_SUFFIXES = {
    ".pyc", ".png", ".jpg", ".jpeg", ".gif", ".pdf",
    ".zip", ".tar", ".gz", ".bin", ".exe",
    ".ico", ".woff", ".woff2", ".ttf", ".eot",
    ".7z", ".bz2", ".xz", ".jar", ".wasm", ".dll", ".so", ".dylib", ".class",
}

# Exact-path exemptions from Layer 1 (reviewed; new fixtures are added here in the same change).
FORBIDDEN_EXEMPT = {
    "scripts/render_visual_cv.py",
    "tests/fixtures/mock_emails.jsonl",
    "tests/fixtures/finance/emails.jsonl",
    "tests/fixtures/health/emails.jsonl",
    "tests/fixtures/home/emails.jsonl",
    "tests/fixtures/immigration/emails.jsonl",
    "tests/fixtures/kids/emails.jsonl",
    "tests/fixtures/correction_corpus.jsonl",   # Synthetic correction phrases.
    "tests/fixtures/goals/measurements.jsonl",  # Synthetic Goal check-ins.
    "tests/fixtures/insurance/emails.jsonl",    # Synthetic insurer mail.
    "tests/fixtures/travel/emails.jsonl",       # Synthetic travel mail.
}

# Files that contain PII/secret patterns by design (regex definitions, fake fixtures).
# Layer 1 still applies; only content layers are skipped.
PII_SCAN_EXEMPT = {
    "scripts/pii_guard.py",
    "scripts/backup.py",
    "tests/unit/test_pii_guard.py",
    "tests/unit/test_backup.py",
    "tests/unit/test_vault.py",
    "tests/unit/test_fact_extractor.py",
    "tests/integration/test_catch_up_e2e.py",
    "tests/pii_test_data.txt",
    ".githooks/pre-commit",
    ".githooks/pre-push",
    ".githooks/commit-msg",
    ".githooks/privacy_scan.py",
    "tests/dev/test_privacy_gate.py",
    ".test_durations",
}


@dataclass(frozen=True)
class Finding:
    path: str
    reason: str
    where: str = ""        # commit sha for range scans
    line: int = 0
    redactions: tuple[str, ...] = ()
    withheld: bool = False
    label: bool = False

    def render(self, deny: Denylist | None = None) -> str:
        loc = f" @{self.where[:10]}" if self.where else ""
        path = "(path withheld)" if self.withheld or (deny and not self.label and deny.match(self.path)) else self.path
        if path != "(path withheld)":
            for value in self.redactions:
                path = re.sub(re.escape(value), "[REDACTED]", path, flags=re.IGNORECASE)
        line = f":{self.line}" if self.line else ""
        return f"{path}{line}{loc}  [{self.reason}]"


class Findings(list):
    def __init__(self, values=(), raw_only=0):
        super().__init__(values)
        self.raw_only = raw_only


# ─── git plumbing ───────────────────────────────────────────────────────────

def git_env() -> dict[str, str]:
    """Environment for git subprocesses.

    On macOS ``/usr/bin/git`` is a shim that refuses to run until the Xcode
    licence is accepted (re-artha D-01).  Prefer the Command Line Tools.
    """
    env = dict(os.environ)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    clt = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and (clt / "usr/bin/git").exists():
        env.setdefault("DEVELOPER_DIR", str(clt))
    return env


def run_git(args: list[str], cwd: Path, *, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=text,
        encoding="utf-8" if text else None, errors="strict" if text else None,
        env=git_env(),
    )


def _git_ok(args: list[str], cwd: Path) -> str:
    try:
        result = run_git(args, cwd)
    except UnicodeError:
        raise ScannerError("git output is not valid UTF-8") from None
    if result.returncode != 0:
        raise ScannerError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def _error(sha: str = "") -> Finding:
    return Finding("(git)", "scanner error: Git object unreadable (fail closed)", sha, label=True)


def _scanner_failure(exc: Exception) -> Finding:
    message = str(exc) if isinstance(exc, ScannerError) else ""
    if message.startswith("cannot read local privacy denylist"):
        return Finding("(denylist)", "scanner unavailable: cannot read local privacy denylist (fail closed)", label=True)
    if re.fullmatch(r"malformed denylist line \d+", message):
        return Finding("(denylist)", f"scanner error: {message} (fail closed)", label=True)
    if message.startswith("gitleaks config missing"):
        return Finding("(gitleaks)", "scanner error: gitleaks config missing, malformed or unsupported (fail closed)")
    return _error(getattr(exc, "sha", ""))


def _blob_sha(raw: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


class ScannerError(RuntimeError):
    """A scanner could not run.  Always converted into a blocking finding."""

    def __init__(self, message: str, sha: str = ""):
        super().__init__(message)
        self.sha = sha


# ─── content rules ──────────────────────────────────────────────────────────

def check_forbidden(rel_path: str) -> str | None:
    rel_path = rel_path.replace("\\", "/")
    parts = rel_path.casefold().split("/")
    if rel_path.casefold() == "state" or rel_path.casefold().endswith("/state"):
        return "state file (user data)"
    if ".git" in parts or any(part.startswith(".git") and part.endswith(".git") for part in parts):
        return "Git metadata is forbidden"
    candidate = rel_path
    if rel_path in FORBIDDEN_EXEMPT:
        return None
    name = rel_path.rsplit("/", 1)[-1]
    if _FORBIDDEN_FILE.search(name) and name != ".env.example":
        return "forbidden file type or conflict copy"
    for pattern in FORBIDDEN_PATTERNS:
        if fnmatch.fnmatch(candidate.casefold(), pattern.casefold()) or fnmatch.fnmatch(name.casefold(), pattern.casefold()):
            return f"forbidden file pattern: {pattern}"
    for prefix in FORBIDDEN_DIR_PREFIXES:
        if prefix == "state/" and re.fullmatch(r"templates/state/[^/]+\.md", rel_path, re.I):
            continue
        if candidate.casefold().startswith(prefix) or f"/{prefix}" in candidate.casefold():
            return f"forbidden directory: {prefix}"
    return None


# Published example values (SSA advertising SSN, card-network test numbers, all-zero
# placeholders).  Matching is by digits only, so this never exempts a real number.
SYNTHETIC_VALUES = {
    "123456789", "000000000", "987654321", "078051120",
    "4111111111111111", "4242424242424242", "4012888888881881",
    "5555555555554444", "5105105105105100", "378282246310005", "371449635398431",
}


def _is_allowlisted(text: str, start: int, end: int) -> bool:
    if re.sub(r"\D", "", text[start:end]) in SYNTHETIC_VALUES:
        return True
    window = text[max(0, start - 20): min(len(text), end + 20)]
    return any(p.search(window) for p in ALLOWLIST_PATTERNS)


def check_secret_hits(content: str) -> list[tuple[str, int]]:
    findings: list[tuple[str, int]] = []
    for pattern, label in SECRET_PATTERNS:
        if match := pattern.search(content):
            findings.append((f"secret ({label})", content.count("\n", 0, match.start()) + 1))
    for pattern, label in PII_PATTERNS:
        for m in pattern.finditer(content):
            if not _is_allowlisted(content, m.start(), m.end()):
                findings.append((f"PII ({label})", content.count("\n", 0, m.start()) + 1))
                break
    return findings


def check_secrets(content: str) -> list[str]:
    return [rule for rule, _ in check_secret_hits(content)]


_VALUE = r"[#A-Za-z0-9][A-Za-z0-9_. /&'-]{1,70}"
_PLACEHOLDER_WORDS = re.compile(
    r"^(?:example(?:[-_ .].*)?|sample(?:[-_ .].*)?|synthetic(?:[-_ .].*)?|"
    r"placeholder(?:[-_ .].*)?|fictional|test(?:[-_ .].*)?|"
    r"your[-_ ].*|(?:<[^>]+>|\$\{[^}]+\}|\[[^\]]+\])|"
    r"org|organization|hostname|device|laptop|desktop|machine|county|school|"
    r"district|card|owner|user|username|alias|name|spouse|child|family|"
    r"codename|project|channel|work|corporate|company|employer|none|null|todo|tbd|"
    r"str|string|int|bool|dict|list|object|value|label|text|path|john doe|jane doe|"
    r"alice|bob|contoso(?:[-_ .].*)?|fabrikam(?:[-_ .].*)?|northwind(?:[-_ .].*)?|"
    r"acme(?:[-_ .].*)?|my[-_ ]?(?:org|organization|host|hostname|device)|"
    r"(?:org|organization|host|hostname|device)[-_ ]?(?:name|id)|"
    r"(?:some|your|my)(?:user|name|org|host|alias)|self|me|you|current|all|id|foo|bar|baz|home|tmp|temp|"
    r"origin|region|remote|legacy|tenant|parent|"
    r"(?:personal|work|windows|test|example)[-_ ](?:laptop|desktop|host|hostname|machine)|"
    r"(?:john|jane|alice|bob)(?:\s+(?:doe|smith|example|test|sample))?|"
    r"(?:first|last|family|spouse|child)\s+name|"
    r"(?:test|example|sample|mock|dummy|demo|fake|fixture|placeholder|synthetic|user|owner|username|your|private|local|some)[A-Za-z0-9_-]*)$", re.I)


def _generic_value(value: str) -> bool:
    value = value.strip(" \t\"'`.,:;()[]#")
    return bool(value and len(value) >= 3 and not _PLACEHOLDER_WORDS.fullmatch(value)
                and not re.fullmatch(r"[\s_*xX-]+", value)
                and not re.fullmatch(r"(?:0000|1111|1234|9999|4242|4444|5555|5678|6789|4321|9876|4567|7890|1212)", value))


@lru_cache(maxsize=1)
def _generic_patterns() -> list[tuple[str, re.Pattern[str]]]:
    def field(label: str) -> str:
        return rf"\b(?:{label})\b\s*(?::|=|is\b)\s*[\"'`]?(?P<value>{_VALUE})"

    return [
        ("hostname with employer comment", re.compile(
            r"(?i)(?<![\w-])(?P<hostname>[A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]{3,}|[A-Za-z0-9-]{3,}\.(?:local|lan|corp|internal))"
            r"[\"']?\s*#\s*(?P<value>[^#\r\n]{2,100})")),
        ("Azure DevOps organization", re.compile(
            r"(?i)\b(?:https?://)?(?:dev\.azure\.com/|[A-Za-z0-9-]+\.visualstudio\.com)"
            r"(?P<value>[A-Za-z0-9_-]+)?")),
        ("internal codename", re.compile(field(r"(?:internal\s+)?(?:code[\s_-]?name|project\s+name)"), re.I)),
        ("internal channel", re.compile(field(r"(?:internal\s+|team\s+)?channel(?:\s+name)?"), re.I)),
        ("card last-4", re.compile(
            r"(?i)(?:(?:card|credit[-_ ]card|debit[-_ ]card)[^\r\n:;]{0,35}?"
            r"(?:ending|last[\s_-]*4|last\s+four|suffix)\s*(?:in\s*|is\s*|:|=)?"
            r"|(?:card|credit|debit)[_-]?(?:last[\s_-]*4|ending|suffix)\s*[:=]?\s*"
            r"|\blast[\s_-]*4\s*[:=]\s*|\*{4}[- ]?)"
            r"(?:[*xX]{4}[- ]?)?(?P<value>\d{4})(?!\d)")),
        ("family name", re.compile(field(r"(?:spouse|child|daughter|son|family\s+member|relative)(?:\s+name)?"), re.I)),
        ("school name", re.compile(
            r"\b(?:school|district|college|university)(?:\s+name)?\b\s*[:=]\s*[\"'`]?(?P<value>" + _VALUE + r")"
            r"|\b(?:school|district|college|university)\s+name\b\s+is\b\s*[\"'`]?(?P<named>" + _VALUE + r")", re.I)),
        ("county-specific name", re.compile(
            r"(?i:\bcounty\s*(?::|=|is\b)\s*[\"'`]?(?P<value>[A-Za-z][A-Za-z '-]{2,45}?\s+County)\b)"
            r"|\b(?P<county>(?-i:[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+){0,2}\s+County))\b")),
        ("immigration status tied to owner", re.compile(
            r"(?i)\b(?:my|owner'?s|primary\s+user'?s|applicant'?s)\s+"
            r"(?:current\s+|immigration\s+|visa\s+)?(?:status|visa|petition|case)\s*"
            r"(?::|=|is\b)\s*(?P<value>H-[1-4][AB]?|EB-[1-5]|[A-Z]-\d{3}|approved|pending|denied|in process)\b")),
        ("personal device name", re.compile(field(r"(?:(?:personal\s+)?(?:device|machine|laptop|desktop|phone)\s+name|personal\s+(?:device|machine|laptop|desktop|phone))"), re.I)),
        ("corporate alias in path", re.compile(
            r"(?i:[A-Z]:[\\/]|~[\\/])(?i:Users)[\\/](?P<value>[A-Za-z0-9_.-]+)[\\/]"
            r"|(?:^|[\\/])Users[\\/](?P<unix>[A-Za-z0-9_.-]+)[\\/]")),
    ]


def check_generic(content: str) -> list[tuple[str, int]]:
    if not re.search(r"(?i)county|(?:school|district|college|university)(?:\s+name)?\s*[:=]|"
                     r"(?:spouse|child|daughter|son|relative)(?:\s+name)?\s*[:=]|"
                     r"(?:codename|project.name|channel)(?:\s+name)?\s*[:=]|dev\.azure|visualstudio|"
                     r"card|last.?4|ending|(?:personal\s+)?(?:device|machine|laptop|desktop|phone)\s+name|"
                     r"my\s+(?:current\s+|immigration\s+|visa\s+)?(?:status|visa|petition|case)|Users[\\/]|"
                     r"#[^\n]*(?:work|employer|corporate|company|office|managed|laptop|desktop|workstation|device|pc|windows|mac)", content):
        return []
    findings: list[tuple[str, int]] = []
    lower = content.lower()
    hints = {
        "hostname with employer comment": ("#",),
        "Azure DevOps organization": ("dev.azure", "visualstudio"),
        "internal codename": ("codename", "code_name", "code-name", "code name", "project name"),
        "internal channel": ("channel",),
        "card last-4": ("card", "last", "ending", "****"),
        "family name": ("spouse", "child", "daughter", "son", "relative", "family member"),
        "school name": ("school", "district", "college", "university"),
        "county-specific name": ("county",),
        "immigration status tied to owner": ("my ", "owner", "primary user", "applicant"),
        "personal device name": ("device", "machine", "laptop", "desktop", "phone"),
        "corporate alias in path": ("users/", "users\\"),
    }
    for label, pattern in _generic_patterns():
        if not any(hint in lower for hint in hints[label]):
            continue
        if label == "hostname with employer comment" and not any(
                hint in lower for hint in ("work", "employer", "corporate", "company", "office", "managed",
                                           "laptop", "desktop", "workstation", "device", "pc", "windows", "mac")):
            continue
        for match in pattern.finditer(content):
            value = match.groupdict().get("value") or match.groupdict().get("county") or match.groupdict().get("unix") or match.groupdict().get("named") or ""
            if label == "hostname with employer comment":
                if not re.search(r"(?i)\b(?:work|employer|corporate|company|office|managed|laptop|desktop|workstation|device|pc|windows|mac)\b", value):
                    continue
                value = match.group("hostname")
                before = content[max(0, match.start() - 35):match.start()]
                if not re.search(r"(?i)\b(?:host|hostname|machine|device|laptop|desktop)\b\s*[:=]?\s*$", before) and \
                        not re.search(r"(?i)^(?:laptop|desktop|host|pc|mac)[-_]", value) and \
                        not re.search(r"\d", value):
                    continue
            if label == "Azure DevOps organization":
                if not value and ".visualstudio.com" not in match.group().casefold():
                    continue
                if not value:
                    value = match.group().split(".visualstudio.com")[0].split("//")[-1]
                if not value or value.casefold() in {"dev", "azure", "www"}:
                    continue
            if label == "internal channel" and not value.startswith("#") and not re.search(r"(?i)\b(?:internal|team)\s+channel", match.group()):
                continue
            if label == "internal channel" and re.fullmatch(r"#[CGD][A-Z0-9]{6,}", value):
                continue
            if label == "internal channel" and value.casefold() in {"#general", "#random", "#testing", "#dev", "#team", "#alerts", "#channel"}:
                continue
            if label == "family name" and (len(value.split()) < 2 or
                    not re.fullmatch(r"[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)+", value)):
                continue
            if label == "school name" and not re.fullmatch(r"[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)*", value):
                continue
            if label == "school name" and re.fullmatch(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+", value):
                continue
            if label == "personal device name" and not re.fullmatch(r"[A-Z][A-Za-z0-9_.-]+", value):
                continue
            if label == "county-specific name":
                value = value.removesuffix(" County").removesuffix(" county")
            if label == "immigration status tied to owner" and value.casefold() in {"approved", "pending", "denied", "in process"}:
                continue
            if label == "card last-4" and re.search(r"(?i)\bdigits only\b", content[max(0, match.start() - 30):match.end() + 1]):
                continue
            if label == "corporate alias in path":
                line = content[content.rfind("\n", 0, match.start()) + 1:content.find("\n", match.end()) if "\n" in content[match.end():] else len(content)]
                if re.search(r"(?i)\b(?:raise\s+OSError|PermissionError|Traceback|re\.compile)\b|\br['\"]|\(\?P<", line):
                    continue
            if _generic_value(value):
                item = (f"generic ({label})", content.count("\n", 0, match.start()) + 1)
                if item not in findings:
                    findings.append(item)
    return findings


_PII_GUARD_LOCK = threading.Lock()
_INPROCESS_PII_GUARD = None


def _load_inprocess_pii_guard():
    """Import ``scripts/pii_guard.py`` once and warm rule state for thread-safe scans."""
    global _INPROCESS_PII_GUARD  # noqa: PLW0603
    if _INPROCESS_PII_GUARD is not None:
        return _INPROCESS_PII_GUARD
    with _PII_GUARD_LOCK:
        if _INPROCESS_PII_GUARD is not None:
            return _INPROCESS_PII_GUARD
        spec = importlib.util.spec_from_file_location("_artha_inprocess_pii_guard", PII_GUARD)
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot load pii_guard specification")
        mod = importlib.util.module_from_spec(spec)
        scripts_dir = str(PII_GUARD.parent)
        added = scripts_dir not in sys.path
        if added:
            sys.path.insert(0, scripts_dir)
        try:
            spec.loader.exec_module(mod)
            mod._maybe_add_name_in_subject_pattern()
            mod._configured_name_rules()
        finally:
            if added and sys.path and sys.path[0] == scripts_dir:
                sys.path.remove(scripts_dir)
        _INPROCESS_PII_GUARD = mod
        return mod


def check_pii_guard(content: str, guard: Path = PII_GUARD) -> str | None:
    """Layer 3.  Fails closed when the guard is missing or crashes."""
    if not guard.exists():
        return "scanner unavailable: scripts/pii_guard.py missing (fail closed)"
    try:
        use_inprocess = guard.resolve() == PII_GUARD.resolve()
    except OSError:
        use_inprocess = False
    if use_inprocess:
        try:
            mod = _load_inprocess_pii_guard()
            _, found = mod._apply_filter(content)
            for noisy in mod._EMAIL_ONLY_RULES:
                found.pop(noisy, None)
        except Exception as exc:  # noqa: BLE001
            return f"scanner unavailable: pii_guard failed to run ({type(exc).__name__}) (fail closed)"
        if not found:
            return None
        return ",".join(sorted(found.keys())) or "PII detected"
    try:
        result = subprocess.run(
            [sys.executable, str(guard), "scan"], input=content, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60,
            env={**os.environ, "ARTHA_PII_DOC_SCAN": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"scanner unavailable: pii_guard failed to run ({type(exc).__name__}) (fail closed)"
    if result.returncode == 0:
        return None
    for line in (result.stderr or "").splitlines():
        if line.startswith("PII_FOUND:"):
            return line[len("PII_FOUND:"):].strip() or "PII detected"
    return "PII detected"


TEXT_SCAN_SUFFIXES = (".md", ".yaml", ".yml", ".txt")


def raw_only(path: str, raw: bytes | None = None) -> bool:
    return Path(path).suffix.lower() in RAW_SUFFIXES or bool(raw and (
        raw.startswith((b"PK\x03\x04", b"\x1f\x8b", b"%PDF-", b"\x89PNG\r\n\x1a\n",
                        b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"\x7fELF", b"\xfd7zXZ",
                        b"BZh", b"7z\xbc\xaf\x27\x1c", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"))
        or (raw.startswith(b"MZ") and b"PE\x00\x00" in raw)))


def compressed(raw: bytes | None) -> bool:
    return bool(raw and (raw.startswith((b"PK\x03\x04", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c",
                                        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"\xfd7zXZ", b"BZh", b"%PDF-")) or zipfile.is_zipfile(io.BytesIO(raw))))


def _text_views(raw: bytes, terms: tuple[str, ...] = ()) -> list[str]:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return [raw.decode("utf-16", errors="replace")]
    utf8 = raw.decode("utf-8", errors="replace")
    if b"\0" not in raw and "\ufffd" not in utf8 and (raw.isascii() or not any(v.encode(enc) in raw for t in terms if not t.isascii() for v in (t, t.casefold(), t.upper()) for enc in ("utf-16-le", "utf-16-be"))):
        return [utf8]
    return [utf8, raw.decode("utf-16-le", errors="replace"), raw.decode("utf-16-be", errors="replace")]


def scan_item(rel_path: str, content: str | bytes | None, where: str = "",
              guard: Path = PII_GUARD, denylist: Denylist | None = None) -> list[Finding]:
    """Scan one file version.  ``content`` is None for unreadable blobs."""
    findings = []
    raw = content if isinstance(content, bytes) else None
    binary = raw_only(rel_path, raw)
    withheld = bool(denylist and denylist.match(rel_path))
    if withheld and not where and content is not None:
        where = _blob_sha(content if isinstance(content, bytes) else content.encode())
    if denylist:
        for reason in denylist.match(rel_path):
            findings.append(Finding(rel_path, f"{reason} (path)", where, redactions=denylist.values(), withheld=withheld))
        if content is not None:
            views = _text_views(content, denylist.values()) if isinstance(content, bytes) else [content]
            for reason, line in dict.fromkeys(hit for view in views for hit in denylist.matches(view)):
                findings.append(Finding(rel_path, f"{reason}:{line}" if line else reason, where, line, denylist.values(), withheld))
    if isinstance(content, bytes):
        if binary or compressed(raw):
            content = None
        else:
            try:
                content = content.decode("utf-8")
            except UnicodeError:
                return [Finding("(git)", "scanner error: invalid UTF-8 (fail closed)", where or _blob_sha(content), label=True)]
    for label, pattern in _generic_patterns():
        if label == "corporate alias in path":
            for match in pattern.finditer(rel_path):
                value = match.group("value") or match.group("unix") or ""
                if _generic_value(value):
                    findings.append(Finding(rel_path, f"generic ({label})", where,
                                            redactions=(value,) + (denylist.values() if denylist else ()),
                                            withheld=withheld))
    reason = check_forbidden(rel_path)
    if reason:
        return findings + [Finding(rel_path, reason, where, redactions=denylist.values() if denylist else (), withheld=withheld)]
    if compressed(raw):
        return findings + [Finding(rel_path, "compressed container cannot be checked (fail closed)", where,
                                   withheld=withheld)]
    if binary:
        return findings
    if content is None:
        return findings + [_error(where)]
    if rel_path in PII_SCAN_EXEMPT:
        return findings
    for rule, line in check_generic(content):
        findings.append(Finding(rel_path, rule, where, line, denylist.values() if denylist else (), withheld))
    for rule, line in check_secret_hits(content):
        findings.append(Finding(rel_path, rule, where, line, denylist.values() if denylist else (), withheld))
    if rel_path.endswith(TEXT_SCAN_SUFFIXES) and not findings:
        pii = check_pii_guard(content, guard)
        if pii:
            findings.append(Finding(rel_path, f"pii_guard: {pii}", where, withheld=withheld))
    return findings


# ─── Layer 2c: owner-specific literal denylist (local only) ─────────────────
class Denylist:
    """Literal entries are numbered from their file; values never enter findings."""

    def __init__(self, status: str = "missing") -> None:
        self.entries: list[tuple[int, str, re.Pattern[str]]] = []
        self.status = status
        self.combined: re.Pattern[str] | None = None

    def add(self, category: str, term: str, line: int = 0) -> None:
        term = term.strip()
        if not term:
            return
        normalized = _normalize(term)
        parts = re.split(r"[\s_.-]+", normalized)
        literal = r"[\s_.\-/ >]*".join(re.escape(part) for part in parts if part)
        letters = sum(c.isalpha() for c in normalized)
        if letters < 5 or not any(c.isalpha() for c in normalized):
            literal = r"(?<![^\W_])" + literal + r"(?![^\W_])"
        pattern = re.compile(literal)
        self.entries.append((line or len(self.entries) + 1, term, pattern))
        self.status = "loaded"
        self.combined = re.compile("|".join(f"(?:{p.pattern})" for _, _, p in self.entries))

    def __bool__(self) -> bool:
        return bool(self.entries)

    def values(self) -> tuple[str, ...]:
        return tuple(term for _, term, _ in sorted(self.entries, key=lambda entry: -len(entry[1])))

    def match(self, content: str, line_numbers: bool = False) -> list[str]:
        content, original, offsets = _normalized(content)
        found = []
        if self.combined and self.combined.search(content):
            found = [f"denylist line {number}" + (f":{line}" if line_numbers else "")
                     for number, term, pattern in self.entries
                     if (match := next((m for m in _candidates(pattern, content)
                                        if _edge(m, term, original, offsets)), None)) is not None
                     for line in [content.count("\n", 0, match.start()) + 1]]
        return list(dict.fromkeys(found + [reason for reason, _ in self.normalized_hits(original)
                                          if reason not in {value.split(":")[0] for value in found}]))

    def matches(self, content: str) -> list[tuple[str, int]]:
        normalized = self.normalized_hits(content)
        content, original, offsets = _normalized(content)
        if not self.combined or not self.combined.search(content):
            return normalized
        newlines = [i for i, c in enumerate(content) if c == "\n"]
        found = []
        for number, term, pattern in self.entries:
            for match in _candidates(pattern, content):
                if _edge(match, term, original, offsets):
                    found.append((f"denylist line {number}", bisect_right(newlines, match.start()) + 1))
        found = list(dict.fromkeys(found))
        return found + [hit for hit in normalized if hit[0] not in {reason for reason, _ in found}]

    def normalized_hits(self, text: str) -> list[tuple[str, int]]:
        compact = _compact(text)
        found = []
        for number, term, _ in self.entries:
            needle = _compact(term)
            if sum(c.isalpha() for c in needle) < 4 or needle not in compact:
                continue
            sep = r"[\s_.\-/]"
            folded = _fold(text)
            # A word split across separators counts only from the start of a token, so
            # the end of one ordinary word plus the start of the next is not a hit.
            changed = folded != _normalize(text)
            separated = _fold(term) != _normalize(term) or re.search(sep, term) or any(
                (changed or re.search(sep, m.group())) and (m.start() == 0 or not folded[m.start() - 1].isalnum())
                for m in re.finditer((sep + "*").join(map(re.escape, needle)), folded))
            if separated:
                found.append((f"denylist line {number}", 0))
        return found


def _normalize(text: str) -> str:
    text = re.sub(r"[\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f]", "", text) if not text.isascii() else text
    return text.lower() if text.isascii() else unicodedata.normalize("NFKC", text).casefold()


def _compact(text: str) -> str:
    return "".join(c for c in _fold(text) if not c.isspace() and c not in "_.-/" and unicodedata.category(c) != "Cf")


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text).casefold() if not unicodedata.category(c).startswith("M"))


def _candidates(pattern: re.Pattern[str], content: str):
    pos = 0
    while match := pattern.search(content, pos):
        yield match
        pos = match.start() + 1


def _normalized(text: str) -> tuple[str, str, list[int] | None]:
    text = re.sub(r"[\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f]", "", text) if not text.isascii() else text
    if text.isascii():
        return text.lower(), text, None
    original = text if unicodedata.is_normalized("NFKC", text) else unicodedata.normalize("NFKC", text)
    folded = original.casefold()
    if len(original) == len(folded):
        return folded, original, None
    offsets = []
    for i, char in enumerate(original):
        offsets.extend([i] * len(char.casefold()))
    return folded, original, offsets + [len(original)]


def _edge(match: re.Match[str], term: str, original: str, offsets: list[int] | None) -> bool:
    if sum(c.isalpha() for c in _normalize(term)) < 5:
        return True
    start, end = match.span()
    if offsets:
        start, end = offsets[start], offsets[end]
    if start == 0 or end == len(original):
        return True
    def boundary(a: str, b: str) -> bool:
        return (not a.isalpha() or not b.isalpha() or
                (a.isdigit() and b.isalpha()) or (a.isalpha() and b.isdigit()) or
                (a.islower() and b.isupper()))
    return boundary(original[start - 1], original[start]) or boundary(original[end - 1], original[end])


def denylist_path_for(repo: Path, path: Path | str | None = None) -> Path:
    if path is not None:
        return Path(path)
    selected = os.environ.get("ARTHA_PRIVACY_DENYLIST")
    if selected is None:
        result = run_git(["config", "--local", "--get", "privacy.denylist"], repo)
        selected = result.stdout.strip() if result.returncode == 0 else None
    if selected:
        target = Path(selected).expanduser()
        return target if target.is_absolute() else repo / target
    repo_path = repo / DEFAULT_DENYLIST
    if repo_path.exists():
        return repo_path
    return Path(os.environ.get("ARTHA_LOCAL_DIR", str(Path.home() / ".artha-local"))) / "privacy_denylist.txt"


def load_denylist(repo: Path = ARTHA_DIR, path: Path | str | None = None) -> Denylist:
    target = denylist_path_for(repo, path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path is not None or os.environ.get("ARTHA_PRIVACY_DENYLIST") is not None or \
                run_git(["config", "--local", "--get", "privacy.denylist"], repo).returncode == 0:
            raise ScannerError("cannot read local privacy denylist (fail closed)") from None
        return Denylist()
    except (OSError, UnicodeError):
        raise ScannerError("cannot read local privacy denylist (fail closed)") from None
    deny = Denylist("empty")
    for line, value in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        value = value.strip()
        if not value or value.startswith("#"):
            continue
        if value.startswith(r"\#"):
            value = value[1:]
        if "\\" in value:
            raise ScannerError(f"malformed denylist line {line}")
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ScannerError(f"malformed denylist line {line}")
        deny.add("listed", value, line)
    return deny


_DENYLIST_CACHE: dict[tuple[Path, Path, bool], tuple[tuple[int, int] | None, Denylist]] = {}


def denylist_for(repo: Path, path: Path | str | None = None) -> Denylist:
    key = (Path(repo).resolve(), denylist_path_for(repo, path).resolve(), path is not None)
    target = key[1]
    try:
        stamp = (target.stat().st_mtime_ns, target.stat().st_size)
    except OSError:
        stamp = None
    if key not in _DENYLIST_CACHE or _DENYLIST_CACHE[key][0] != stamp:
        _DENYLIST_CACHE[key] = (stamp, load_denylist(repo, path))
    return _DENYLIST_CACHE[key][1]


def denylist_status(repo: Path, path: Path | str | None = None) -> str:
    deny = denylist_for(repo, path)
    if deny:
        return ""
    return f"Only generic rules ran: local privacy denylist {deny.status}."


def require_denylist(repo: Path, path: Path | str | None = None) -> Denylist:
    deny = denylist_for(repo, path)
    if not deny:
        raise ScannerError("cannot read local privacy denylist (fail closed)")
    return deny


def _redact_findings(findings: list[Finding], deny: Denylist) -> list[Finding]:
    if not deny:
        return findings
    return [Finding(f.path, f.reason, f.where, f.line, tuple(dict.fromkeys((*f.redactions, *deny.values()))),
                    f.withheld or bool(deny.match(f.path)), f.label)
            for f in findings]


def _attach_shas(findings: list[Finding], items) -> list[Finding]:
    shas = {rel: sha for rel, _, sha in items if sha}
    return [Finding(f.path, f.reason, f.where or shas.get(f.path, ""), f.line, f.redactions, f.withheld, f.label)
            for f in findings]


# ─── git-backed enumeration ────────────────────────────────────────────────

class GitBatch:
    def __init__(self, repo: Path):
        self.repo = repo
        self.process = subprocess.Popen(["git", "cat-file", "--batch"], cwd=repo, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=git_env())

    def read(self, sha: str) -> bytes:
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise ScannerError("invalid Git object", sha)
        self.process.stdin.write(sha.encode() + b"\n")
        self.process.stdin.flush()
        return self._response(sha)

    def _response(self, sha: str) -> bytes:
        header = self.process.stdout.readline().decode("ascii", errors="replace").split()
        if len(header) != 3 or header[0] != sha or not header[2].isdigit():
            raise ScannerError("Git object unreadable", sha)
        size = int(header[2])
        data = self.process.stdout.read(size)
        if len(data) != size or self.process.stdout.read(1) != b"\n":
            raise ScannerError("Git object unreadable", sha)
        return data

    def read_many(self, shas: list[str]) -> dict[str, bytes]:
        unique = list(dict.fromkeys(shas))
        for sha in unique:
            if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
                raise ScannerError("invalid Git object", sha)
        if len(unique) < 32:
            return {sha: self.read(sha) for sha in unique}
        result = {}
        for start in range(0, len(unique), 128):
            chunk = unique[start:start + 128]
            self.process.stdin.write(b"".join(sha.encode() + b"\n" for sha in chunk))
            self.process.stdin.flush()
            for sha in chunk:
                result[sha] = self._response(sha)
        return result

    def close(self) -> None:
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()


def _raw_changes(output: str) -> Iterator[tuple[str, str, str]]:
    parts = output.split("\0")
    records = []
    for i in range(0, len(parts) - 1, 2):
        record, path = parts[i], parts[i + 1]
        fields = record.split()
        if len(fields) != 5 or not path or not fields[0].startswith(":"):
            raise ScannerError("malformed Git change")
        records.append((fields, path))
    for fields, path in records:
        if fields[4] in {"A", "C", "M", "R", "T"}:
            yield path, fields[3], fields[1]
        elif fields[4] == "D" and check_forbidden(path):
            yield path, fields[2], fields[0].split(":")[1]


def _link_findings(rel: str, raw: bytes | None, mode: str, where: str = "") -> list[Finding]:
    if mode == "160000":
        return [Finding(rel, "submodule (gitlink) is forbidden", where)]
    if mode != "120000" or raw is None:
        return []
    target = raw.decode("utf-8", errors="replace").replace("\\", "/")
    if not target or target.startswith("/") or re.match(r"^[A-Za-z]:", target):
        return [Finding(rel, "symlink leads outside repository", where)]
    depth = len(rel.split("/")) - 1
    for part in target.split("/"):
        if part == "..":
            if not depth:
                return [Finding(rel, "symlink leads outside repository", where)]
            depth -= 1
        elif part not in ("", "."):
            depth += 1
    return []


def _index_modes(repo: Path) -> dict[str, str]:
    output = _git_ok(["ls-files", "--stage", "-z"], repo)
    modes = {}
    for entry in output.split("\0"):
        if entry:
            meta, rel = entry.split("\t", 1)
            modes[rel] = meta.split()[0]
    return modes


def staged_items(repo: Path) -> Iterator[tuple[str, bytes | None, str]]:
    output = _git_ok(["diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "--diff-filter=ACDMRT", "-z"], repo)
    batch = GitBatch(repo)
    try:
        for rel, sha, mode in _raw_changes(output):
            yield rel, b"" if mode == "160000" else batch.read(sha), sha
    finally:
        batch.close()


def tracked_items(repo: Path) -> Iterator[tuple[str, bytes | None, str]]:
    index = _git_ok(["ls-files", "--stage", "-z"], repo)
    entries = {}
    for record in index.split("\0"):
        if record:
            meta, rel = record.split("\t", 1)
            mode, sha, _ = meta.split()
            entries[rel] = (mode, sha)
    changed = set(_git_ok(["diff-files", "--name-only", "-z"], repo).split("\0"))
    untracked = _git_ok(["ls-files", "--others", "--exclude-standard", "-z"], repo).split("\0")
    parents = {repo: True}
    batch = GitBatch(repo) if entries else None
    blobs = batch.read_many([sha for rel, (mode, sha) in entries.items() if rel not in changed and mode != "160000"]) if batch else {}
    for rel in dict.fromkeys([*entries, *(n for n in untracked if n)]):
        path = repo / rel
        try:
            for parent in reversed(path.parents):
                if parent == repo or parent in parents:
                    continue
                if not parent.is_relative_to(repo):
                    continue
                if parent.is_symlink():
                    parents[parent] = False
                    raise ScannerError("linked path refused", _git_ok(["rev-parse", "HEAD"], repo))
                else:
                    parents[parent] = True
            if rel in entries and rel not in changed:
                mode, sha = entries[rel]
                if mode == "160000":
                    yield rel, b"", sha
                    continue
                if sha not in blobs:
                    blobs[sha] = batch.read(sha)
                yield rel, blobs[sha], sha
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                if rel not in entries and os.path.isabs(target):
                    raise ScannerError("linked path refused")
                yield rel, os.fsencode(target), entries.get(rel, ("", ""))[1]
                continue
            raw = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        except FileNotFoundError:
            raw = None
        except OSError as exc:
            raise ScannerError("selected file unreadable", _git_ok(["rev-parse", "HEAD"], repo)) from exc
        yield rel, raw, _blob_sha(raw) if raw is not None else entries.get(rel, ("", ""))[1]
    if batch:
        batch.close()


def commits_in(repo: Path, rev_args: list[str]) -> list[str]:
    out = _git_ok(["rev-list", "--reverse", *rev_args], repo)
    return [c for c in out.split() if c]


def history_refs(repo: Path) -> list[str]:
    return [r for r in _git_ok(["for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags"], repo).splitlines() if r]


def unpushed_args(repo: Path) -> list[str]:
    ref = "refs/remotes/origin/main"
    if run_git(["rev-parse", "--verify", "-q", ref], repo).returncode == 0:
        return ["HEAD", "--not", ref]
    if daily_repo(repo):
        return ["HEAD", "--not", "HEAD"]
    return ["HEAD"]


def _metadata_findings(deny: Denylist, label: str, text: str, sha: str) -> list[Finding]:
    return [Finding(f"({label}) {text}" if label == "tag name" else f"({label})",
                    f"{reason}:{line}", sha, line, deny.values(), label == "tag name", label != "tag name")
            for reason, line in deny.matches(text)]


def _decode_metadata(raw: bytes, encoding: str = "") -> str:
    if encoding:
        try: return raw.decode(encoding)
        except LookupError: raise ScannerError("unknown commit encoding") from None
        except UnicodeError: pass
    for codec in ("utf-8", "latin-1"):
        if codec:
            try:
                return raw.decode(codec)
            except (UnicodeError, LookupError):
                pass
    return raw.decode("latin-1")


def _metadata_parts(raw: bytes) -> tuple[dict[str, str], str]:
    header, _, message = raw.partition(b"\n\n")
    declared = ""
    for line in header.splitlines():
        if line.startswith(b"encoding "):
            declared = line[9:].decode("ascii", errors="replace")
    fields = {}
    for line in _decode_metadata(header, declared).splitlines():
        key, _, value = line.partition(" ")
        fields[key] = value
    return fields, _decode_metadata(message, declared)


def _commit_metadata(raw: bytes, sha: str, deny: Denylist) -> list[Finding]:
    fields, message = _metadata_parts(raw)
    message = re.sub(r"(?im)^Co-authored-by: Copilot App <223556219\+Copilot@users\.noreply\.github\.com>\s*$", "", message)
    findings = _metadata_findings(deny, "commit message", message, sha)
    header = _decode_metadata(raw, fields.get("encoding", "")).partition("\n\n")[0]
    header = "\n".join(line for line in header.splitlines() if not line.startswith(("author ", "committer ")))
    findings += _metadata_findings(deny, "commit object", header, sha)
    for kind in ("author", "committer"):
        if kind in fields:
            findings += _metadata_findings(deny, kind, fields[kind].rsplit(" ", 2)[0], sha)
    return findings


def _commit_identity(raw: bytes, sha: str) -> list[Finding]:
    fields, _ = _metadata_parts(raw)
    findings = []
    for kind in ("author", "committer"):
        if kind in fields:
            email = re.search(r"<([^>]*)>", fields[kind])
            if email and email.group(1) and not _PUBLISHABLE_EMAIL.search(email.group(1)):
                findings.append(Finding("(commit identity)", "author or committer email is not a GitHub noreply address", sha))
    return findings


def identity(repo: Path) -> tuple[str, str]:
    values = []
    for key, env in (("name", "ARTHA_PRIVACY_NAME"), ("email", "ARTHA_PRIVACY_EMAIL")):
        value = os.environ.get(env)
        if not value:
            for setting in (f"privacy.{key}", f"user.{key}"):
                result = run_git(["config", "--local", "--get", setting], repo)
                if result.returncode == 0 and result.stdout.strip():
                    value = result.stdout.strip()
                    break
        values.append(value or "")
    return tuple(values)


def identity_findings(repo: Path, ident: str) -> list[Finding]:
    name, email = identity(repo)
    if not name or not re.fullmatch(r"[^@\s]+@users\.noreply\.github\.com", email, re.I):
        return [Finding("(commit identity)", "configured name and GitHub noreply address required", label=True)]
    match = re.fullmatch(r"(.+) <([^>]*)>(?: \d+ [+-]\d{4})?", ident)
    if not match or match.group(1).casefold() != name.casefold() or match.group(2).casefold() != email.casefold():
        return [Finding("(commit identity)", "author or committer is not the configured name and GitHub noreply address", label=True)]
    return []


def message_findings(repo: Path, text: str, deny: Denylist) -> list[Finding]:
    text = re.sub(r"(?im)^Co-authored-by: Copilot App <223556219\+Copilot@users\.noreply\.github\.com>\s*$", "", text)
    return _metadata_findings(deny, "commit message", text, "")


def daily_repo(repo: Path) -> bool:
    if (repo / DAILY_MARKER).is_file() and not (repo / DAILY_MARKER).is_symlink():
        return True
    return run_git(["ls-files", "--error-unmatch", DAILY_MARKER], repo).returncode == 0 or \
        run_git(["cat-file", "-e", f"HEAD:{DAILY_MARKER}"], repo).returncode == 0


def _force_push() -> bool:
    parent = os.getppid()
    try:
        if sys.platform.startswith("linux"):
            args = Path(f"/proc/{parent}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        elif sys.platform == "darwin":
            args = subprocess.run(["ps", "-p", str(parent), "-o", "command="],
                                  capture_output=True, text=True, check=False).stdout
        elif sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            ntdll = ctypes.WinDLL("ntdll")
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
            ]
            kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
            ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
                                                        wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            ntdll.NtQueryInformationProcess.restype = wintypes.LONG
            class Basic(ctypes.Structure):
                _fields_ = [("reserved", ctypes.c_void_p), ("peb", ctypes.c_void_p), ("other", ctypes.c_void_p * 2),
                            ("unique", ctypes.c_size_t), ("parent", ctypes.c_size_t)]
            class Unicode(ctypes.Structure):
                _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]
            # Git for Windows can launch the hook through an MSYS shell before Python starts.
            seen = set()
            while parent and parent not in seen:
                seen.add(parent)
                handle = kernel.OpenProcess(0x0400, False, parent)
                if not handle:
                    return False
                try:
                    image = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(image))
                    if (kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size))
                            and Path(image.value).name.lower() == "git.exe"):
                        needed = wintypes.ULONG()
                        ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(needed))
                        if not needed.value:
                            return False
                        command = ctypes.create_string_buffer(needed.value)
                        if ntdll.NtQueryInformationProcess(handle, 60, command, len(command), None):
                            return False
                        value = Unicode.from_buffer(command)
                        args = ctypes.wstring_at(value.buffer, value.length // 2) if value.length else ""
                        break
                    basic = Basic()
                    if ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic), None):
                        return False
                    parent = basic.parent
                finally:
                    kernel.CloseHandle(handle)
            else:
                return False
        else:
            return False
        return bool(re.search(r"(?:^|\s)(?:--force(?:-with-lease)?(?:=|\s|$)|-f(?:\s|$))", args))
    except (OSError, AttributeError):
        return False


def approval_path(repo: Path) -> Path:
    selected = os.environ.get("ARTHA_PUBLIC_APPROVAL")
    if not selected:
        result = run_git(["config", "--local", "--get", APPROVAL_CONFIG], repo)
        selected = result.stdout.strip() if result.returncode == 0 else ""
    target = Path(selected).expanduser() if selected else Path.home() / ".artha-local" / "public-approval.json"
    if not target.is_absolute():
        target = repo / target
    if target.resolve().is_relative_to(repo.resolve()):
        raise ScannerError("approval receipt must be outside repository")
    return target


def public_push(repo: Path, lines: list[str], url: str = "") -> list[Finding]:
    try:
        require_denylist(repo)
        receipt = json.loads(approval_path(repo).read_text(encoding="utf-8"))
        if not isinstance(receipt, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("digest", ""))) or \
                not re.fullmatch(r"[0-9a-f]{40,64}", str(receipt.get("commit", ""))) or \
                receipt.get("branch") != "main" or not isinstance(receipt.get("repo"), str) or \
                Path(receipt["repo"]).resolve() != repo.resolve() or not receipt.get("origin"):
            raise ValueError("invalid approval")
        url = url or run_git(["remote", "get-url", "--push", "origin"], repo).stdout.strip()
        if url != receipt["origin"]:
            return [Finding("(push)", "push URL differs from approved origin", label=True)]
        if _force_push():
            return [Finding("(push)", "force pushes are forbidden", label=True)]
        if len(lines) != 1:
            return [Finding("(push)", "only the approved main commit may be pushed", label=True)]
        parts = lines[0].split()
        if len(parts) != 4 or not all(re.fullmatch(r"[0-9a-f]{40,64}", sha) for sha in (parts[1], parts[3])):
            return [Finding("(push)", "malformed push (fail closed)", label=True)]
        local_ref, sha, remote_ref, old = parts
        if local_ref != "refs/heads/main" or remote_ref != "refs/heads/main" or sha != receipt["commit"]:
            return [Finding("(push)", "only the approved main commit may be pushed", label=True)]
        if len(run_git(["rev-list", "--parents", "-n", "1", sha], repo).stdout.split()) > 2:
            return [Finding("(push)", "merge commits are forbidden", label=True)]
        if set(old) != {"0"} and (old == sha or run_git(["merge-base", "--is-ancestor", old, sha], repo).returncode != 0):
            return [Finding("(push)", "non-fast-forward or repeated push is forbidden", label=True)]
        return []
    except (OSError, ValueError, ScannerError):
        return [Finding("(push)", "approved public commit receipt unavailable or invalid (fail closed)", label=True)]


def staged_metadata(repo: Path) -> list[Finding]:
    findings = []
    for key in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        findings += identity_findings(repo, _git_ok(["var", key], repo).strip())
    return findings


def scan_tag_object(repo: Path, sha: str, deny: Denylist, batch: GitBatch | None = None,
                    seen: set[str] | None = None) -> list[Finding]:
    own = batch is None
    batch = batch or GitBatch(repo)
    seen = seen if seen is not None else set()
    findings = []
    try:
        while sha and sha not in seen:
            seen.add(sha)
            kind = _git_ok(["cat-file", "-t", sha], repo).strip()
            if kind == "tag":
                fields, message = _metadata_parts(batch.read(sha))
                if "tag" in fields:
                    findings += _metadata_findings(deny, "tag name", fields["tag"], sha)
                if "tagger" in fields:
                    findings += _metadata_findings(deny, "tagger", fields["tagger"].rsplit(" ", 2)[0], sha)
                findings += _metadata_findings(deny, "tag message", message, sha)
                sha = fields.get("object", "")
            elif kind == "blob":
                findings += scan_item("(tag target)", batch.read(sha), sha, denylist=deny)
                break
            else:
                break
    finally:
        if own:
            batch.close()
    return findings


def scan_tags(repo: Path, denylist_path: Path | str | None = None, names: set[str] | None = None) -> list[Finding]:
    deny = denylist_for(repo, denylist_path)
    findings = []
    refs = _git_ok(["for-each-ref", "--format=%(refname)%09%(objectname)%09%(objecttype)", "refs/tags"], repo)
    batch = GitBatch(repo)
    try:
        for ref in refs.splitlines():
            name, sha, kind = ref.split("\t")
            name = name.removeprefix("refs/tags/")
            if names is not None and name not in names:
                continue
            findings += _metadata_findings(deny, "tag name", name, sha)
            if kind == "tag":
                findings += scan_tag_object(repo, sha, deny, batch)
    finally:
        batch.close()
    return findings


def scan_items(items: Iterable[tuple[str, str | bytes | None, str]], guard: Path = PII_GUARD,
               repo: Path = ARTHA_DIR, denylist_path: Path | str | None = None) -> list[Finding]:
    deny = denylist_for(repo, denylist_path)
    findings = Findings()
    for rel, content, where in items:
        findings.extend(scan_item(rel, content, where, guard, deny))
        if isinstance(content, bytes) and raw_only(rel, content):
            findings.raw_only += 1
    return findings


def _cached_item(rel: str, raw: bytes, sha: str, where: str, guard: Path, deny: Denylist,
                 cache: dict[str, list[Finding]]) -> list[Finding]:
    key = (sha, rel in PII_SCAN_EXEMPT, raw_only(rel, raw), compressed(raw), check_forbidden(rel),
           Path(rel).suffix.lower() in TEXT_SCAN_SUFFIXES)
    if key not in cache:
        cache[key] = scan_item(rel, raw, "", guard, deny)
        cache[key] = [f for f in cache[key] if not f.reason.endswith("(path)") and
                      not (f.line == 0 and "corporate alias in path" in f.reason) and
                      not f.reason.startswith(("forbidden ", "state file", "encrypted "))]
    findings = [Finding(rel, f.reason, where, f.line, f.redactions,
                        f.withheld or bool(deny and deny.match(rel)), f.label) for f in cache[key]]
    if deny:
        findings += [Finding(rel, f"{r} (path)", where, redactions=deny.values(), withheld=True) for r in deny.match(rel)]
    forbidden = check_forbidden(rel)
    if forbidden:
        findings.append(Finding(rel, forbidden, where, redactions=deny.values() if deny else (),
                                withheld=bool(deny and deny.match(rel))))
    for label, pattern in _generic_patterns():
        if label == "corporate alias in path":
            for match in pattern.finditer(rel):
                value = match.group("value") or match.group("unix") or ""
                if _generic_value(value):
                    findings.append(Finding(rel, f"generic ({label})", where, redactions=(value,),
                                            withheld=bool(deny and deny.match(rel))))
    return findings


# ─── gitleaks ───────────────────────────────────────────────────────────────

def gitleaks_binary() -> str | None:
    return (
        os.environ.get("ARTHA_GITLEAKS")
        or shutil.which("gitleaks")
        or ("/opt/homebrew/bin/gitleaks" if os.path.isfile("/opt/homebrew/bin/gitleaks") else None)
        or ("/usr/local/bin/gitleaks" if os.path.isfile("/usr/local/bin/gitleaks") else None)
    )


GITLEAKS_PATH_EXEMPT = {
    "tests/unit/test_backup.py",
    "tests/unit/test_vault.py",
    "tests/unit/test_pii_guard.py",
    "tests/dev/test_privacy_gate.py",
    "scripts/pii_guard.py",
    ".test_durations",
}


def _gitleaks_config(repo: Path) -> Path:
    config = repo / ".gitleaks.toml"
    try:
        if config.is_symlink():
            raise ValueError("linked config")
        policy = tomllib.loads(config.read_text(encoding="utf-8"))
        if set(policy) - {"title", "extend", "allowlists"} or policy.get("extend") != {"useDefault": True}:
            raise ValueError("unsupported config")
        allowlists = policy.get("allowlists", [])
        if not isinstance(allowlists, list):
            raise ValueError("unsupported allowlists")
        path_lists = []
        for allowlist in allowlists:
            if not isinstance(allowlist, dict):
                raise ValueError("unsupported allowlist")
            if "paths" in allowlist:
                if set(allowlist) - {"description", "paths"}:
                    raise ValueError("unsupported path allowlist")
                path_lists.append(allowlist["paths"])
            elif set(allowlist) - {"description", "regexes"} or not allowlist.get("regexes"):
                raise ValueError("unsupported allowlist")
        expected = {"^" + path.replace(".", r"\.") + "$" for path in GITLEAKS_PATH_EXEMPT}
        if len(path_lists) != 1 or not isinstance(path_lists[0], list) or \
                len(path_lists[0]) != len(expected) or set(path_lists[0]) != expected:
            raise ValueError("path policy mismatch")
    except (OSError, ValueError, TypeError) as exc:
        raise ScannerError("gitleaks config missing, malformed or unsupported") from exc
    return config


def _gitleaks_findings(report: str | bytes, returncode: int = 1,
                       path: str | None = None, paths: list[tuple[int, str]] | None = None) -> list[Finding]:
    """One Finding per leak, naming rule, file and commit (never the secret)."""
    import json  # noqa: PLC0415
    try:
        leaks = json.loads(report)
        if not isinstance(leaks, list) or bool(leaks) != (returncode == 1):
            raise ValueError("inconsistent report")
        for leak in leaks:
            if not isinstance(leak, dict) or not isinstance(leak.get("RuleID"), str) or \
                    not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", leak["RuleID"]):
                raise ValueError("invalid rule")
            if path is None and paths is None and (not isinstance(leak.get("File"), str) or not leak["File"]):
                raise ValueError("invalid path")
            if not isinstance(leak.get("Commit", ""), str) or \
                    not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})?", leak.get("Commit", "")):
                raise ValueError("invalid commit")
            if paths is not None and (not isinstance(leak.get("StartLine"), int) or leak["StartLine"] < 1):
                raise ValueError("missing line")
    except (ValueError, TypeError):
        return [Finding(path or "(gitleaks)", "scanner error: malformed report (fail closed)", label=path is None)]
    def selected(leak):
        if paths is None:
            return path if path is not None else leak["File"]
        index = bisect_right([start for start, _ in paths], leak["StartLine"]) - 1
        return paths[index][1] if index >= 0 else "(gitleaks)"
    return [Finding(selected(leak),
                    f"secret ({leak['RuleID']})", leak.get("Commit", ""))
            for leak in leaks]


def run_gitleaks(repo: Path, *, staged: bool = False, log_opts: str | None = None,
                 binary: str | None = None, content: bytes | None = None,
                 path: str | None = None, config: Path | None = None,
                 contents: list[tuple[str, bytes]] | None = None) -> list[Finding]:
    exe = binary or gitleaks_binary()
    if not exe or (not os.path.isabs(exe) and shutil.which(exe) is None) or \
            (os.path.isabs(exe) and not os.access(exe, os.X_OK)):
        return [Finding(path or "(gitleaks)", "scanner unavailable: gitleaks not installed (fail closed)", label=path is None)]
    try:
        config = config if config is not None else _gitleaks_config(repo)
    except ScannerError:
        return [Finding("(gitleaks)", "scanner error: gitleaks config missing, malformed or unsupported (fail closed)", label=True)]
    paths = None
    if contents is not None:
        chunks = []
        paths = []
        line = 1
        for rel, raw in contents:
            paths.append((line, rel))
            chunks.append(raw)
            chunks.append(b"\n")
            line += raw.count(b"\n") + 1
        content = b"".join(chunks)
    args = [exe, "stdin" if content is not None else "git",
            "--no-banner", "--redact", "--log-level=error", "--report-format=json",
            "--report-path=-", f"--config={config}"]
    if staged:
        args += ["--staged"]
    elif log_opts:
        args += [f"--log-opts={log_opts}"]
    if content is None:
        args.append(str(repo))
    try:
        result = subprocess.run(args, input=content, capture_output=True,
                                text=content is None, timeout=600, env=git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        return [Finding(path or "(gitleaks)", f"scanner failed to run ({type(exc).__name__}) (fail closed)", label=path is None)]
    if result.returncode in (0, 1):
        return _gitleaks_findings(result.stdout, result.returncode, path, paths)
    return [Finding(path or "(gitleaks)", f"scanner error (exit {result.returncode}) (fail closed)", label=path is None)]


# ─── entry points ───────────────────────────────────────────────────────────

def scan_staged(repo: Path = ARTHA_DIR, guard: Path = PII_GUARD, binary: str | None = None,
                denylist_path: Path | str | None = None, strict: bool = False) -> list[Finding]:
    try:
        if strict:
            require_denylist(repo, denylist_path)
        modes = _index_modes(repo)
        items = list(staged_items(repo))
        findings = scan_items(items, guard, repo, denylist_path)
        if strict:
            findings += staged_metadata(repo)
            if daily_repo(repo) and not (repo / DAILY_MARKER).is_file():
                findings.append(Finding(DAILY_MARKER, "daily repository marker cannot be removed", label=True))
        findings += _staged_public(repo, items, denylist_path)
        for rel, raw, sha in items:
            findings += _link_findings(rel, raw, modes.get(rel, ""), sha)
        if items:
            findings += _attach_shas(_redact_findings(run_gitleaks(repo, staged=True, binary=binary),
                                                      denylist_for(repo, denylist_path)), items)
        return findings
    except Exception as exc:
        return Findings([_scanner_failure(exc)])


def _index_policy(repo, rel):
    entries = _git_ok(["ls-files", "--stage", "--", rel], repo).splitlines()
    if not entries:
        return ""
    if len(entries) != 1 or not re.fullmatch(r"100(?:644|755) [0-9a-f]+ 0\t" + re.escape(rel), entries[0]):
        raise ScannerError("invalid indexed public policy")
    return _git_ok(["cat-file", "blob", entries[0].split()[1]], repo)


def _staged_public(repo, items, denylist_path):
    try:
        public_list = _index_policy(repo, "public-files.txt")
        if not any(line.strip() and not line.lstrip().startswith("#") for line in public_list.splitlines()):
            return []
        module_path = repo / "tools/public_checks.py"
        if not module_path.is_file():
            raise ScannerError("public checks unavailable")
        spec = importlib.util.spec_from_file_location("artha_hook_public_checks", module_path)
        checks = importlib.util.module_from_spec(spec)
        old = sys.modules.get(spec.name)
        sys.modules[spec.name] = checks
        try:
            spec.loader.exec_module(checks)
        finally:
            if old is None:
                sys.modules.pop(spec.name, None)
            else:
                sys.modules[spec.name] = old
        paths = checks.parse_list(public_list)
        selected = {checks.public_path(rel): raw for rel, raw, _ in items if checks.public_path(rel) in paths}
        if not selected:
            return []
        required = daily_repo(repo)
        deny = (require_denylist if required else denylist_for)(repo, denylist_path)
        names = repo / "config/private_names.local.txt"
        private = require_denylist(repo, names) if required or names.exists() else ()
        cast = checks.yaml_values(_index_policy(repo, "tests/fixtures/cast.yaml"))
        literals = checks.literal_values(_index_policy(repo, "tests/fixtures/literal_allow.yaml"))
        return [Finding(f.path, f"{f.rule}: {f.reason}", line=f.line, label=True)
                for f in checks.scan_files(selected, selected, words=deny, private=private, cast=cast, literals=literals,
                                           rules=("M3", "M4", "M5", "M6"), scanner=sys.modules[__name__])]
    except (OSError, UnicodeError, ValueError, ScannerError):
        return [Finding("(public checks)", "scanner unavailable: public checks failed (fail closed)", label=True)]


# Commit identity is published with every commit, so a personal address must never leave the machine.
# `.invalid` is reserved by RFC 2606 and never a real mailbox (test fixtures use it).
_PUBLISHABLE_EMAIL = re.compile(r"(@users\.noreply\.github\.com|\.invalid)$", re.IGNORECASE)


def scan_range(repo: Path, rev_args: list[str], guard: Path = PII_GUARD,
               binary: str | None = None, denylist_path: Path | str | None = None,
               strict: bool = False) -> list[Finding]:
    batch = None
    try:
        commits = commits_in(repo, rev_args)
        findings = Findings()
        deny = denylist_for(repo, denylist_path)
        batch = GitBatch(repo)
        cache = {}
        raw_seen = set()
        for commit in commits:
            metadata = batch.read(commit)
            findings += _commit_identity(metadata, commit)
            if strict or any(identity(repo)):
                fields, _ = _metadata_parts(metadata)
                for kind in ("author", "committer"):
                    if kind in fields:
                        findings += identity_findings(repo, fields[kind])
            findings += _commit_metadata(metadata, commit, deny)
            output = _git_ok(["diff-tree", "--root", "--no-commit-id", "--raw", "--no-abbrev", "--no-renames", "-r", "-m",
                              "--diff-filter=ACDMRT", "-z", commit], repo)
            for rel, sha, mode in _raw_changes(output):
                raw = b"" if mode == "160000" else batch.read(sha)
                findings += _link_findings(rel, raw, mode, commit)
                findings += _cached_item(rel, raw, sha, commit, guard, deny, cache)
                if raw_only(rel, raw) and sha not in raw_seen:
                    raw_seen.add(sha)
                    findings.raw_only += 1
        tag_names = set(_git_ok(["tag", "--list"], repo).splitlines())
        selected = {part.removeprefix("refs/tags/") for arg in rev_args for part in arg.split("..")
                    if part.removeprefix("refs/tags/") in tag_names}
        if selected and not any(arg.startswith("refs/heads/") for arg in rev_args):
            findings += scan_tags(repo, denylist_path, selected)
        if commits:
            findings += _redact_findings(run_gitleaks(repo, log_opts=" ".join(rev_args), binary=binary), deny)
        return findings
    except Exception as exc:
        return Findings([_scanner_failure(exc)])
    finally:
        if batch:
            batch.close()


def _parse_shard(spec: str) -> tuple[int, int]:
    parts = spec.split("/", 1)
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"invalid --shard spec {spec!r}")
    index, total = int(parts[0]), int(parts[1])
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"invalid --shard bounds {index}/{total}")
    return index, total


def scan_tracked(repo: Path = ARTHA_DIR, guard: Path = PII_GUARD,
                 shard: tuple[int, int] | None = None,
                 denylist_path: Path | str | None = None) -> list[Finding]:
    try:
        config = _gitleaks_config(repo)
        deny = denylist_for(repo, denylist_path)
        items = list(tracked_items(repo))
        if daily_repo(repo) and run_git(["rev-parse", "--verify", "-q", "HEAD"], repo).returncode == 0:
            head = set(_git_ok(["ls-tree", "-r", "--name-only", "-z", "HEAD"], repo).split("\0"))
            changed = set(_git_ok(["diff", "HEAD", "--name-only", "-z"], repo).split("\0"))
            state = lambda p: "state" in [part.casefold() for part in p.split("/")]
            present = {rel for rel, _, _ in items}
            missing = [Finding(p, check_forbidden(p)) for p in changed - present if state(p) and p in head]
            items = [item for item in items if not (state(item[0]) and item[0] in head and item[0] not in changed)]
        else:
            missing = []
        modes = _index_modes(repo)
        mode_findings = [finding for rel, raw, sha in items
                         for finding in _link_findings(rel, raw, modes.get(rel, "120000" if (repo / rel).is_symlink() else ""), sha)]
        if shard is not None:
            index, total = shard
            items.sort(key=lambda entry: (0 if entry[0] in GITLEAKS_PATH_EXEMPT or entry[1] is None else -len(entry[1]),
                                          entry[0]))
            items = items[index - 1::total]
        raw_count = sum(raw is not None and raw_only(rel, raw) for rel, raw, _ in items)
        selected = [(rel, raw) for rel, raw, _ in items if raw is not None and rel not in GITLEAKS_PATH_EXEMPT]
        combined = len(selected) >= 16
        cache = {}

        def _scan_entry(item: tuple[str, bytes | None, str]) -> list[Finding]:
            rel, raw, where = item
            entry_findings = (_cached_item(rel, raw, where, "", guard, deny, cache)
                              if raw is not None and where else scan_item(rel, raw, where, guard, deny))
            if not combined and raw is not None and rel not in GITLEAKS_PATH_EXEMPT:
                entry_findings.extend(_attach_shas(_redact_findings(
                    run_gitleaks(repo, content=raw, path=rel, config=config), deny), [item]))
            return entry_findings

        findings = Findings(mode_findings + missing, raw_only=raw_count)
        for item in items:
            findings.extend(_scan_entry(item))
        if combined:
            findings += _attach_shas(_redact_findings(run_gitleaks(repo, contents=selected, config=config), deny),
                                     items)
        return findings
    except Exception as exc:
        return Findings([_scanner_failure(exc)])


def report(findings: list[Finding], title: str, *, repo: Path = ARTHA_DIR,
           denylist_path: Path | str | None = None, require_denylist: bool = False) -> int:
    # Redirected Windows stdout can default to cp1252; diagnostics are UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        warning = denylist_status(repo, denylist_path)
        deny = denylist_for(repo, denylist_path)
    except ScannerError:
        warning = ""
        deny = Denylist()
        findings = [*findings, Finding("(denylist)", "scanner unavailable: cannot read local privacy denylist (fail closed)", label=True)]
    if warning:
        print(f"⚠  {warning}")
        if require_denylist:
            findings = [*findings, Finding("(denylist)", "scanner unavailable: local privacy denylist required (fail closed)", label=True)]
    if isinstance(findings, Findings):
        print(f"Raw-only binary/compressed files: {findings.raw_only}")
    if not findings:
        print(f"✓  {title}: {'generic checks passed; local denylist not active' if warning else 'all checks passed'}.")
        return 0
    print(f"⛔  {title} BLOCKED — PII, secrets or forbidden files detected:\n")
    for f in sorted(set(findings), key=lambda x: (x.path, x.where, x.reason)):
        print(f"   {f.render(deny)}")
    print("\n   Fix: remove the data (and purge it from history if already committed), then retry.")
    print("   There is no bypass: --no-verify is not an accepted workflow (re-artha §12.8).")
    return 1


def main(argv: list[str]) -> int:
    repo = ARTHA_DIR
    if not argv:
        print(__doc__)
        return 30
    path = None
    require = False
    options = list(argv)
    if "--denylist" in options:
        index = options.index("--denylist")
        if index + 1 >= len(options):
            print("--denylist requires a path")
            return 30
        path = options[index + 1]
        options = options[:index] + options[index + 2:]
    if "--require-denylist" in options:
        require = True
        options.remove("--require-denylist")
    if not options:
        print(__doc__)
        return 30
    mode, *options = options
    def output(findings: list[Finding], title: str) -> int:
        return report(findings, title, repo=repo, denylist_path=path, require_denylist=require)
    if mode == "--staged":
        return output(scan_staged(repo, denylist_path=path), "Pre-commit")
    if mode == "--tracked":
        shard = None
        if len(options) == 2 and options[0] == "--shard":
            try:
                shard = _parse_shard(options[1])
            except ValueError as exc:
                print(exc)
                return 30
        elif options:
            print(f"unknown options for --tracked: {' '.join(options)}")
            return 30
        label = f"Working-tree scan shard {shard[0]}/{shard[1]}" if shard else "Working-tree scan (tracked + untracked nonignored)"
        if shard is not None:
            findings = scan_tracked(repo, shard=shard, denylist_path=path)
        else:
            findings = scan_tracked(repo, denylist_path=path)
        return output(findings, label)
    if mode == "--unpushed":
        return output(scan_range(repo, unpushed_args(repo), denylist_path=path), "Unpushed-commit scan")
    if mode == "--range":
        return output(scan_range(repo, options, denylist_path=path), "Range scan")
    if mode == "--history":
        try:
            refs = history_refs(repo)
            findings = scan_range(repo, refs, denylist_path=path) if refs else Findings()
            tags = scan_tags(repo, denylist_path=path)
            findings += tags
        except (ScannerError, OSError, UnicodeError) as exc:
            findings = Findings([_error(getattr(exc, "sha", ""))])
        return output(findings, "Full-history audit")
    print(f"unknown mode {mode}")
    return 30


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
