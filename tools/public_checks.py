"""Static publication checks; never include a matched private value in a finding."""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import io
import json
import re
import sys
import tokenize
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = ("M1", "M2", "M3", "M4", "M5", "M6")
HOOKS = {"addon_question_link", "addon_program_note", "addon_health", "addon_ops", "addon_knowledge_hub", "addon_home_export"}
PRESENCE = {
    "work_reader": "scripts/work_reader.py",
    "work_loop": "scripts/work_loop.py",
    "kusto_runner": "scripts/kusto_runner.py",
    "work": "scripts/work",
    "mychronicles": "scripts/mychronicles.py",
    "mychronicles_discovery": "scripts/catchup_core/mychronicles_discovery.py",
    "isolated_runner": "tools/run_tests_isolated.py",
}
# Exact call expressions; values come from the reviewed production registry, not arbitrary imports.
DYNAMIC = {
    ("scripts/action_executor.py", "module_path"): ("scripts/actions/__init__.py", "_HANDLER_MAP", "values", ""),
    ("scripts/action_orchestrator.py", "module_path"): ("scripts/actions/__init__.py", "_HANDLER_MAP", "values", ""),
    ("scripts/lib/action_process.py", "module"): ("scripts/actions/__init__.py", "_HANDLER_MAP", "values", ""),
    ("scripts/eval/middleware_overhead.py", "module_path"): ("scripts/eval/middleware_overhead.py", "_attempts", "first", ""),
    ("scripts/preflight/__init__.py", "qualified"): ("scripts/preflight/__init__.py", "_CHECK_EXPORTS", "keys", "preflight."),
    ("scripts/skill_runner.py", "f'scripts.skills.{skill_name}'"): ("scripts/skill_runner.py", "_ALLOWED_SKILLS", "values", "scripts.skills."),
}
EXTERNAL = set("""yaml keyring jsonschema pydantic cryptography tzdata requests bs4 beautifulsoup4
google googleapiclient google_auth_oauthlib httplib2 msal caldav vobject objc Foundation EventKit Contacts ScriptingBridge
websockets telegram discord slack_sdk slack openai anthropic pytest pytest_asyncio hypothesis
dotenv dateutil icalendar PIL PILLOW packaging numpy pandas sqlalchemy rich click typer
fastapi uvicorn httpx aiohttp jwt jose markdown markdown_it jinja2 lxml email_validator
watchdog psutil pyperclip colorama tomli setuptools wheel boto3 azure playwright selenium
feedparser ics pyarrow duckdb regex tiktoken flask praw tweepy atproto stripe sentry_sdk
paramiko git github prometheus_client redis croniter tabulate yaml_include docx openpyxl
frontmatter html2text markdownify rapidfuzz win32file win32con win32security pywintypes
pypdf networkx graspologic mcp diff_cover coverage""".split())
MAIL = re.compile(r"(?<![\w.+-])[\w.!#$%&'*+/=?^`{|}~-]+@(?:[\w-]+\.)+[A-Za-z]{2,}(?![\w.-])")
PHONE = re.compile(r"(?<![\w])(?:\+?1[-. ]?)?(?:(?:\(\d{3}\)|\d{3})[-. ]\d{3}[-. ]\d{4}|\d{3}[-. ]\d{4})(?![\w])")
DATE = re.compile(r"(?<![\w])(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}|"
                  r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
                  r"Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2},?\s+\d{4}|"
                  r"\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
                  r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{4})(?![\w])", re.I)
AMOUNT = re.compile(r"(?<![\w])(?:[$€£¥₹]\s*\d[\d,]*(?:\.\d+)?|\b\d[\d,]*\.\d{2}\s*(?:USD|CAD|EUR|GBP|INR|AUD|NZD)\b|"
                    r"\b(?:USD|CAD|EUR|GBP|INR|AUD|NZD)\s*\d[\d,]*(?:\.\d+)?)", re.I)
UUID = r"[A-Fa-f0-9]{8}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{4}-[A-Fa-f0-9]{12}"
ID = re.compile(r"(?<![\w])(?:(?:ID|ACCT|ACCOUNT|DL|SSN|ITIN|PASS|CASE)[-_]\d{6,}|"
                r"(?:IOE|MSC|LIN|SRC|WAC|EAC|YSC)\d{10})(?![\w])")
DIGITS = re.compile(r"(?<![\w])\d{8,}(?![\w])")
USER = re.compile(r"(?:^|/)(?:Users|home)/(?P<unix>[A-Za-z0-9_.-]+)(?:/[A-Za-z0-9_.-]+)*/?|"
                  r"[A-Za-z]:\\Users\\(?P<win>[A-Za-z0-9_.-]+)(?:\\[A-Za-z0-9_.-]+)*\\?", re.I)
HOST = re.compile(r"(?<![\w@.-])(?:[A-Za-z0-9][A-Za-z0-9-]*\.)+(?:local|lan|corp|internal|test|invalid|localhost)(?![\w.-])", re.I)
PATH = re.compile(r"(?<![\w/])(?:\.{1,2}/)?(?:(?:scripts|tools|\.githooks)/[A-Za-z0-9_./-]+|[A-Za-z0-9_.-]+)\.(?:py|sh|ps1)(?![\w.])")
STD = set(getattr(sys, "stdlib_module_names", ())) | {"__future__", "typing_extensions"}
GENERIC = {"user", "username", "you", "yourname", "example", "sample", "test", "runner", "root",
           "nobody", "owner", "shared", "public", "default", "administrator", "me", "all", "home"}
HOSTS = {"localhost", "example.com", "example.org", "example.net", "example.invalid", "example.test",
         "github.com", "microsoft.com", "apple.com", "google.com", "openai.com", "pypi.org",
         "python.org", "npmjs.com", "w3.org", "schema.org"}

@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    line: int
    reason: str

    def render(self):
        return f"{self.rule} {self.path}:{self.line} {self.reason}"

def public_path(path):
    return ".gitignore" if path == "public.gitignore" else path

def yaml_values(text):
    values = []
    for row in text.splitlines():
        line = row.strip()
        if not line or line.startswith("#") or line.endswith(":"): continue
        line = line[2:].strip() if line.startswith("- ") else line.split(": ", 1)[-1].strip()
        values.extend(x.strip().strip("\"'") for x in (line[1:-1].split(",") if line.startswith("[") and line.endswith("]") else [line]) if x.strip())
    return values


def private_file(path, required=False):
    try:
        value = [line.strip() for line in optional_text(path).lstrip("\ufeff").splitlines()
                 if line.strip() and not line.lstrip().startswith("#")] if path is not None else []
    except (OSError, UnicodeError):
        value = []
    if required and not value:
        raise ValueError("M3: required private list missing, unreadable or empty")
    return value
def data_file(path):
    try:
        return yaml_values(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return []

def literal_values(text):
    shapes = {"date": (DATE, re.compile(r"(?:19|20|21)\d{2}")), "amount": (
        AMOUNT, re.compile(r"[\d,]+\.\d{2}|[\d,]{4,}")), "id": (ID, DIGITS,
        re.compile(UUID + r"|\d{3}-\d{2}-\d{4}")),
        "host": (re.compile(r"[A-Za-z0-9]+(?:[.-][A-Za-z0-9]+)*"),), "path": (USER,), "mail": (MAIL,)}
    values = {kind: set() for kind in shapes}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r'- (date|amount|id|host|path|mail): ("(?:[^"\\]|\\.)*")', line)
        try:
            kind, quoted = match.groups()
            value = json.loads(quoted)
            if value in values[kind] or not any(p.fullmatch(value) for p in shapes[kind]) or \
                    any(c in value for c in "*?[]") or any(ord(c) < 32 for c in value):
                raise ValueError
            if kind == "date" and len(value) != 4 and not _calendar_date(value):
                raise ValueError
            if kind == "amount" and not re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?",
                                                       re.sub(r"[^\d.,]", "", value)):
                raise ValueError
        except (AttributeError, ValueError):
            raise ValueError(f"M6: invalid literal allow entry at line {number}") from None
        values[kind].add(value)
    return values

def optional_text(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""

def privacy_scanner():
    path = ROOT / ".githooks/privacy_scan.py"
    spec = importlib.util.spec_from_file_location("_artha_public_privacy", path)
    scanner = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = scanner
    try:
        spec.loader.exec_module(scanner)
    finally:
        sys.modules.pop(spec.name, None)
    return scanner

def list_paths(path):
    return parse_list(Path(path).read_text(encoding="utf-8"))

def parse_list(text):
    paths = {}
    for raw in text.splitlines():
        if raw.strip() and not raw.lstrip().startswith("#"):
            match = re.fullmatch(r"(\S+)(?: ([0-9a-f]{64})(?: (100644|100755))?)?", raw)
            if not match:
                raise ValueError("M2: malformed approved list")
            path, sha, mode = match.groups()
            path = public_path(path)
            if path in paths: raise ValueError("M2: duplicate approved path")
            paths[path] = (sha, mode or "100644") if sha else None
    return paths

def folder_files(root):
    root = Path(root)
    if not root.is_dir(): raise ValueError("M2: export folder missing")
    files = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            files[rel] = None
        elif path.is_dir():
            if not any(path.iterdir()):
                files[rel + "/"] = None
            if path.name == ".git":
                files[rel] = None
                continue
        elif ".git" not in path.relative_to(root).parts:
            files[rel] = path.read_bytes() if path.is_file() else None
    return files

def opaque_path(path):
    return "path-" + hashlib.sha256(path.encode(errors="surrogatepass")).hexdigest()[:12]

def _matcher(scanner, values):
    if hasattr(values, "matches"):
        return values
    result = scanner.Denylist()
    for number, value in enumerate(values, 1):
        result.add("listed", value, number)
    return result

def _line(text, pos):
    return text.count("\n", 0, pos) + 1

def _in_cast(value, literals):
    return value.casefold() in {item.casefold() for item in literals}

def _date(value):
    match = re.search(r"(?<!\d)(?:19|20|21)\d{2}(?!\d)", value)
    if not match:
        return False
    year = int(match.group())
    return 2000 <= year <= 2020 or year >= 2030

def _calendar_date(value):
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%m-%d-%Y", "%m/%d/%Y", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y"):
        try:
            datetime.strptime(value.replace(",", ""), fmt)
            return True
        except ValueError:
            continue
    return False

def _prose(path, text):
    if path.endswith(".py"):
        lines = text.splitlines(keepends=True)
        try:
            tree = ast.parse(text)
            notes = [(token.start[0], token.string) for token in tokenize.generate_tokens(io.StringIO(text).readline)
                     if token.type == tokenize.COMMENT]
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and ast.get_docstring(node):
                    doc = node.body[0]
                    notes.append((doc.lineno, "".join(lines[doc.lineno - 1:doc.end_lineno])))
            return notes
        except (SyntaxError, tokenize.TokenError):
            return []
    if path.endswith((".yaml", ".yml", ".toml", ".ini", ".json", ".sh", ".ps1")):
        return [(n, line) for n, line in enumerate(text.splitlines(), 1) if line.lstrip().startswith("#")]
    return [(1, text)] if path.endswith((".md", ".rst", ".txt", ".adoc")) else []

def _m5_m6(path, text, cast, literals, findings, *, filename=False):
    def add(rule, line, reason):
        findings.append(Finding(rule, path, line, reason))
    def allowed(kind, value):
        return value in literals.get(kind, ())
    fixture = path.startswith("tests/") or path.startswith("examples/") or "/examples/" in path
    for m in MAIL.finditer(text):
        address = m.group().lstrip("'`")
        local, domain = address.rsplit("@", 1)
        domain = domain.casefold()
        if not local or domain.startswith("odata.") and not local.strip("{}'`") or \
                domain in {"s.whatsapp.net", "c.us"} and re.fullmatch(r"(?:1\d{3})?55501\d{2}", local):
            continue
        if domain not in {"example.com", "example.org", "example.net"} and not domain.endswith(
                (".example", ".invalid", ".test", ".example.com", ".example.org", ".example.net")) and not (
                domain == "users.noreply.github.com" and re.fullmatch(r"\d+\+[\w.-]+@users\.noreply\.github\.com", address, re.I)
        ) and not (not filename and allowed("mail", address) and (
            path == "config/user_profile.example.yaml" and re.search(r"\bholidays:\s*[\"']$", text[text.rfind("\n", 0, m.start()) + 1:m.start()])
            or path.endswith(".py") and re.match(r"\s*[\"']\s*[,}\]]|\s*[\"']\s*(?:#|$)", text[m.end():].split("\n")[0]))):
            add("M5", _line(text, m.start()), "mail address outside reserved ranges")
    if fixture:
        for m in PHONE.finditer(text):
            digits = re.sub(r"\D", "", m.group())
            if not (len(digits) in (7, 10, 11) and digits[-7:-2] == "55501"):
                add("M5", _line(text, m.start()), "phone number outside reserved range")
        field = re.compile(r"(?im)^\s*(?:[-*]\s*)?(?:[\"']?name[\"']?|(?:person|people|employee|user|author|customer|owner|contact|organisation|organization|company)\s*name)\s*[:=]\s*[\"']?([A-Za-z][A-Za-z.'-]*(?:[ \t]+[A-Za-z][A-Za-z.'-]*){1,3})")
        for m in field.finditer(text):
            value = m.group(1).strip().rstrip(".")
            if not _in_cast(value, cast) and not re.fullmatch(
                    r"(?:Example|Sample|Test|Synthetic|Fictional|Placeholder|Generic|Mock|Dummy|Demo|Your|First|Last|Family|Full|User|Display|Owner|Private|Public|Local|Current|Some)(?:[ -][A-Za-z]+)*",
                    value, re.I):
                add("M5", _line(text, m.start()), "name not in cast")
    prose = [(1, text.replace("_", " "))] if filename else _prose(path, text)
    config = path.startswith(("config/", "prompts/")) and not path.endswith(".py")
    for offset, part in ([(1, text)] if config and not filename else prose):
        for pattern, group in ((DATE, 0), (r"(?im)\bdate\s*[:=]\s*[\"']?((?:19|20|21)\d{2})\b(?![-/]\d)", 1)):
            for m in re.finditer(pattern, part):
                if not _date(m[group]) and not allowed("date", m[group]):
                    add("M6", offset + _line(part, m.start()) - 1, "date outside reviewed range")
    for offset, part in prose:
        for pattern, group in ((AMOUNT, 0), (r"(?im)\b(?:salary|income|rent|price|balance|amount)\s*[:=]\s*[\"']?([\d,]+\.\d{2}|[\d,]{4,})\b", 1)):
            for m in re.finditer(pattern, part):
                if not allowed("amount", m[group]) and not re.fullmatch(r"[$€£¥₹]\s*0(?:\.0+)?", m[group]):
                    add("M6", offset + _line(part, m.start()) - 1, "money amount outside reviewed literals")
    for m in ID.finditer(text):
        digits = re.search(r"\d+$", m.group()).group()
        if not allowed("id", m.group()) and not _synthetic_digits(digits):
            add("M6", _line(text, m.start()), "identifier shape outside reviewed literals")
    for m in re.finditer(r"(?i)\b(?:account(?:[ _-](?:number|id))?|routing(?:[ _-]number)?|"
                         r"ssn|itin|passport(?:[ _-]number)?)[\"']?\s*[:=]\s*[\"']?(\d{8,19}|" + UUID +
                         r")\b|(?<!\d)(\d{3}-\d{2}-\d{4})(?!\d)", text):
        value = m[1] or m[2]
        digits = value.replace("-", "")
        if not allowed("id", value) and not _synthetic_digits(digits):
            add("M6", _line(text, m.start()), "account or government identifier outside reviewed literals")
    for m in USER.finditer(text):
        if (m["unix"] or m["win"]).casefold() not in GENERIC and not allowed("path", m.group()):
            add("M6", _line(text, m.start()), "user path outside reviewed literals")
    host_parts = [(1, text)]
    if path.endswith(".py") and not filename:
        try:
            host_parts = [(t.start[0], t.string) for t in tokenize.generate_tokens(io.StringIO(text).readline)
                          if t.type in {tokenize.STRING, tokenize.COMMENT}]
        except (SyntaxError, tokenize.TokenError):
            pass
    for offset, part in host_parts:
        for m in HOST.finditer(part):
            if m.group().casefold() not in HOSTS and not m.group().casefold().endswith((
                    ".example.com", ".example.org", ".example.net", ".example", ".test", ".invalid", ".localhost")) and \
                    not allowed("host", m.group()):
                add("M6", offset + _line(part, m.start()) - 1, "host name outside reviewed literals")
    quote = r"[\"']" if path.endswith(".py") and not filename else r"[\"']?"
    for m in re.finditer(r"(?im)\b(?:host(?:name)?|device(?:\s+name)?)[\"']?[ \t]*[:=][ \t]*" + quote +
                         r"([A-Za-z0-9][A-Za-z0-9_.-]+)", text):
        value = m.group(1).casefold()
        if value not in HOSTS | GENERIC and not allowed("host", m.group(1)) and not value.endswith((
                ".example.com", ".example.org", ".example.net", ".example", ".test", ".invalid", ".localhost")):
            if "." not in value and re.search(r"[-_0-9]", value) and not re.fullmatch(
                    r"(?:host|machine|device|worker|test|mock|synthetic|example|fixture)[-_][a-z0-9_-]+", value):
                add("M6", _line(text, m.start()), "host name outside reviewed literals")

def _synthetic_digits(value):
    return len(set(value)) <= 1 or any(value in seq * 3 for seq in ("0123456789", "9876543210"))

def _resolve(module, rel, paths):
    if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module):
        return None
    base = module.replace(".", "/")
    if module.split(".")[0] in STD | EXTERNAL:
        return ""
    if base.removeprefix("scripts/").split("/") in [["work", hook] for hook in HOOKS]:
        return ""
    for root in ("", Path(rel).parent.as_posix() + "/", "scripts/", "scripts/lib/", "scripts/middleware/",
                 "tests/", "tools/", "tools/uat/", ".githooks/"):
        path = (root + base).removeprefix("./")
        if path + "/__init__.py" in paths:
            return path + "/__init__.py"
        if path + ".py" in paths:
            return path + ".py"
        if any(p.startswith(path + "/") and p.endswith(".py") for p in paths):
            return path + "/"
    if base in {"work", "scripts/work"}:
        return "scripts/work/"
    if base in {p.removesuffix(".py") for p in PRESENCE.values()} | set(PRESENCE):
        return ""
    return None

def _identifiers(raw):
    try:
        nodes = list(ast.walk(ast.parse(raw)))
        return {item.id for item in nodes if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)} | {
            node.name for node in nodes if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        } | {alias.asname or alias.name.split(".")[0] for alias in nodes if isinstance(alias, ast.alias)}
    except (SyntaxError, TypeError, ValueError):
        return set()

def _literal(node, assignments, seen=()):
    if isinstance(node, ast.Constant) and isinstance(node.value, str): return node.value
    if isinstance(node, ast.Name) and node.id in assignments and node.id not in seen:
        return _literal(assignments[node.id], assignments, (*seen, node.id))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right, left = _literal(node.right, assignments, seen), _literal(node.left, assignments, seen)
        return f"{left}/{right}" if left and right else right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "Path" and node.args:
        return _literal(node.args[0], assignments, seen)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join":
        return "/".join(value for arg in node.args if (value := _literal(arg, assignments, seen)) and value != "..")
    return None


def _registry_values(raw, symbol, mode):
    try:
        tree = ast.parse(raw)
    except (SyntaxError, TypeError, ValueError):
        return set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == symbol for t in targets):
            continue
        expr = node.value
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "frozenset" and expr.args:
            expr = expr.args[0]
        if mode == "keys" and isinstance(expr, ast.Dict):
            return {key.value for key in expr.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
        if mode == "first" and isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            return {item.elts[0].value for item in expr.elts if isinstance(item, (ast.Tuple, ast.List)) and item.elts
                    and isinstance(item.elts[0], ast.Constant) and isinstance(item.elts[0].value, str)}
        if isinstance(expr, ast.Dict):
            items = expr.values
        elif isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            items = expr.elts
        else:
            continue
        return {item.value for item in items if isinstance(item, ast.Constant) and isinstance(item.value, str)}
    return set()


def _imports(rel, text, paths, files, findings, safe):
    def add(line, reason):
        findings.append(Finding("M1", safe, line, reason))
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        add(1, "Python source cannot be parsed")
        return
    nodes = list(ast.walk(tree))
    bindings = sorted(((target.id, node.value, node.lineno) for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign))
                       for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
                       if isinstance(target, ast.Name)), key=lambda item: item[2])
    def values(expr):
        return {n.value for n in ast.walk(expr) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    commands = {alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and node.module == "subprocess" for alias in node.names}
    aliases = {alias.asname or (alias.name if isinstance(node, ast.ImportFrom) else alias.name.split(".")[0]):
               (f"{node.module}.{alias.name}" if isinstance(node, ast.ImportFrom) else
                alias.name if alias.asname else alias.name.split(".")[0])
               for node in ast.walk(tree) if isinstance(node, ast.Import) or
               isinstance(node, ast.ImportFrom) and node.module in {"importlib", "importlib.util", "runpy", "builtins"}
               for alias in node.names}
    def target(func):
        if isinstance(func, ast.Name):
            return aliases.get(func.id, func.id)
        if isinstance(func, ast.Attribute):
            return target(func.value) + "." + func.attr
        return ""
    def resolve(name):
        return _resolve(name, rel, paths)
    optional = {child for node in ast.walk(tree) if isinstance(node, ast.Try) and any(
        {getattr(n, "id", "") for n in ast.walk(h.type)} & {"ImportError", "ModuleNotFoundError"}
        for h in node.handlers if h.type) for stmt in node.body for child in ast.walk(stmt)}
    def presence(expr):
        return isinstance(expr, ast.Call) and getattr(expr.func, "id", "") in {"_work_included", "work_included"}
    for owner in nodes:
        body = getattr(owner, "body", ())
        for i, stmt in enumerate(body if isinstance(body, list) else ()):
            if isinstance(stmt, ast.If) and presence(stmt.test):
                optional.update(child for item in stmt.body for child in ast.walk(item))
            elif isinstance(stmt, ast.If) and isinstance(stmt.test, ast.UnaryOp) and isinstance(stmt.test.op, ast.Not) and \
                    presence(stmt.test.operand):
                optional.update(child for item in stmt.orelse for child in ast.walk(item))
                if stmt.body and isinstance(stmt.body[-1], (ast.Return, ast.Raise)):
                    optional.update(child for item in body[i + 1:] for child in ast.walk(item))
    for node in nodes:
        if node in optional and isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Import):
            for alias in node.names:
                if resolve(alias.name) is None:
                    add(node.lineno, "first-party import is not exported")
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = Path(rel).parent.parts
                base = ".".join((*parent[:len(parent) - node.level + 1], *((base,) if base else ())))
            source = resolve(base)
            if source is None and not all(resolve(base + "." + a.name) is not None for a in node.names):
                add(node.lineno, "first-party import is not exported")
            elif source and (source.endswith("/") or source.endswith("/__init__.py")):
                for alias in node.names:
                    if alias.name != "*" and resolve(base + "." + alias.name) is None and \
                            alias.name not in _identifiers(files.get(source)):
                        add(node.lineno, "first-party import is not exported")
        elif isinstance(node, ast.Call) and (call := target(node.func)) in {
                "importlib.import_module", "importlib.util.spec_from_file_location", "runpy.run_path",
                "__import__", "builtins.__import__"}:
            index = int(call.endswith(".spec_from_file_location"))
            assignments = {name: expr for name, expr, at in bindings if at < node.lineno and expr is not None}
            if index < len(node.args) and (value := _literal(node.args[index], assignments)):
                if index or call == "runpy.run_path":
                    _script(value, rel, paths, node.lineno, add, strict=True)
                elif resolve(value) is None and node not in optional:
                    add(node.lineno, "dynamic import is not exported")
            elif not index and node.args and (dispatch := DYNAMIC.get((rel, ast.unparse(node.args[0])))):
                registry, symbol, mode, prefix = dispatch
                if registry not in files or registry not in paths:
                    add(node.lineno, "reviewed import registry is not exported")
                    continue
                candidates = _registry_values(files[registry], symbol, mode)
                if not candidates:
                    add(node.lineno, "reviewed import registry is empty or unreadable")
                for candidate in candidates:
                    if resolve(prefix + candidate) is None:
                        add(node.lineno, "bounded dynamic import is not exported")
            elif index and len(node.args) > index and (loader := next((f for f in nodes if isinstance(f, ast.FunctionDef) and node in ast.walk(f)
                                           and any(a.arg == getattr(node.args[index], "id", "")
                                                   for a in f.args.args)), None)):
                arg = next(i for i, a in enumerate(loader.args.args) if a.arg == node.args[index].id)
                callers = [n for n in nodes if isinstance(n, ast.Call) and getattr(n.func, "id", "") == loader.name]
                candidates = [_literal(n.args[arg], assignments) if arg < len(n.args) else None for n in callers]
                if not candidates or None in candidates:
                    add(node.lineno, "unknown dynamic import")
                for value in filter(None, candidates):
                    _script(value, rel, paths, node.lineno, add, strict=True)
            elif node.args and (table := {
                ("artha.py", "pkg"): "required_packages", ("scripts/pipeline.py", "module_name"): "_ALLOWED_MODULES",
                ("scripts/precompute.py", "module_path"): "_DOMAIN_HANDLERS",
            }.get((rel, getattr(node.args[0], "id", "")))) and (expr := assignments.get(table)):
                for value in values(expr):
                    if ("." in value or table == "required_packages") and resolve(value) is None:
                        add(node.lineno, "bounded dynamic import is not exported")
            else:
                add(node.lineno, "unknown dynamic import")
        if isinstance(node, ast.Call) and ((isinstance(node.func, ast.Attribute) and node.func.attr in {
                "run", "Popen", "call", "check_call", "check_output"} and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess") or
                (isinstance(node.func, ast.Name) and node.func.id in commands)) and node.args and isinstance(node.args[0], (ast.List, ast.Tuple)):
            argv = node.args[0].elts
            if argv and isinstance((exe := getattr(argv[0], "value", None)), str) and exe.endswith((".py", ".sh", ".ps1")):
                _script(exe, rel, paths, node.lineno, add)
            if not argv or not (target(argv[0]) == "sys.executable" or re.fullmatch(
                    r"(?:.*[/\\])?(?:python(?:3(?:\.\d+)?)?(?:\.exe)?|pwsh|powershell|bash|sh)", str(getattr(argv[0], "value", "")))):
                continue
            for item in argv[1:]:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    _script(item.value, rel, paths, item.lineno, add)
def _script(value, rel, paths, line, add, strict=False):
    value = value.replace("\\", "/")
    if value.startswith(("./", "../")):
        value = str(Path(rel).parent.joinpath(value)).replace("\\", "/").removeprefix("./")
    if value in paths or value in {"public.gitignore", ".gitignore"} and ".gitignore" in paths: return
    if value in PRESENCE.values() or value.startswith("scripts/work/") and value.removeprefix("scripts/work/").removesuffix(".py") in HOOKS: return
    if "/" not in value and value.endswith((".py", ".sh", ".ps1")):
        if not any(p in paths for p in (str(Path(rel).parent / value), f"scripts/{value}", f"tests/{value}", f"tools/{value}")):
            add(line, "script path is not exported")
    elif strict or value.startswith(("scripts/", "tools/", ".githooks/")) and value.endswith((".py", ".sh", ".ps1")):
        if value not in paths: add(line, "script path is not exported")

def scan_files(files, paths, *, words=(), private=(), cast=(), literals=None, rules=RULES, scanner=None):
    scanner = scanner or privacy_scanner()
    words, private = _matcher(scanner, words), _matcher(scanner, private)
    literals = literals or {}
    findings = []
    pins = paths if isinstance(paths, dict) else {}
    paths = {public_path(p) for p in paths}
    def scan_text(path, text, *, filename=False):
        hits = []
        for label, matcher in (("word", words), ("private name", private)):
            if "M3" in rules or filename:
                hits.extend(Finding("M3", path, line, f"{label} {reason}")
                            for reason, line in matcher.matches(text))
        if "M4" in rules or filename:
            hits.extend(Finding("M4", path, _line(text, m.start()), "secret pattern")
                        for pattern, _ in scanner.SECRET_PATTERNS if (m := pattern.search(text)))
        if filename or "M5" in rules or "M6" in rules:
            _m5_m6(path, text, cast, literals, hits, filename=filename)
        return hits

    unsafe = {}
    for path in sorted(paths | files.keys()):
        hits = scan_text(path, path, filename=True)
        hidden = hits or scanner.check_forbidden(path) or not path.isprintable()
        safe = unsafe[path] = opaque_path(path) if hidden else path
        findings.extend(Finding(f.rule, safe, 0, f.reason) for f in hits if f.rule in rules)
    for path in sorted(paths - set(files)):
        if "M2" in rules:
            findings.append(Finding("M2", unsafe[path], 0, "listed file is missing"))
    for path, raw in files.items():
        safe = unsafe[path]
        if "M2" in rules and path not in paths:
            findings.append(Finding("M2", safe, 0, "extra unlisted entry"))
        if "M2" in rules and raw is None:
            findings.append(Finding("M2", safe, 0, "entry is not a regular file"))
        if raw is None or path not in paths: continue
        pin = pins.get(path) or pins.get("public.gitignore" if path == ".gitignore" else path)
        if "M2" in rules and pin and isinstance(pin, (tuple, list)) and hashlib.sha256(raw).hexdigest() != pin[0]:
            findings.append(Finding("M2", safe, 0, "listed SHA-256 mismatch"))
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            findings.append(Finding("M2", safe, 0, "file is not UTF-8"))
            continue
        findings.extend(Finding(f.rule, safe, f.line, f.reason)
                        for f in scan_text(path, text) if f.rule in rules)
        if "M1" in rules:
            if path.endswith(".py"):
                _imports(path, text, paths, files, findings, safe)
            elif path.endswith((".yaml", ".yml")) or path.startswith((".githooks/", "hooks/")):
                for line, row in enumerate(text.splitlines(), 1):
                    if re.match(r"\s*(?:(?:-\s*)?(?:handler|command|script):|(?:exec\s+)?(?:python3?|pwsh)\s)", row):
                        for match in PATH.finditer(row):
                            _script(match.group(), path, paths, line,
                                    lambda lineno, reason: findings.append(Finding("M1", safe, lineno, reason)))
    return list(dict.fromkeys(findings))

def summary(findings):
    return "\n".join(f"{rule}: {sum(f.rule == rule for f in findings)}" for rule in RULES)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--list", type=Path, required=True)
    parser.add_argument("--words", type=Path)
    parser.add_argument("--names", type=Path)
    parser.add_argument("--require-private", action="store_true")
    args = parser.parse_args(argv)
    try:
        root = args.root
        words = private_file(args.words or root / "config/privacy_denylist.local.txt", args.require_private)
        private = private_file(args.names or root / "config/private_names.local.txt", args.require_private)
        cast = data_file(root / "tests/fixtures/cast.yaml")
        literals = literal_values(optional_text(root / "tests/fixtures/literal_allow.yaml"))
        findings = scan_files(folder_files(root), list_paths(args.list), words=words, private=private,
                              cast=cast, literals=literals)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(summary(findings))
    for finding in findings:
        print(finding.render())
    return int(bool(findings))
if __name__ == "__main__":
    sys.exit(main())
