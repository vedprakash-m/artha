"""scripts/skills/career_cover_letter.py — 1-page cover letter generation.

Composes an ATS-safe, 1-page cover letter from an evaluation report's Block E
personalization plan + Block B CV match + Block F hard questions. All content
is pulled deterministically from the report — no LLM calls at generation time.
The LLM's reasoning is captured in the report during `/career eval`; this skill
turns that reasoning into a structured letter.

Output:
  - `briefings/career/{NNN}-cover-letter.md`      (markdown, always)
  - `state/career/{slug}/cover-{slug}-{date}.pdf`       (PDF via Playwright, if available)

Hash-sidecar idempotency: same report content + same template → PDF reused.

"""
from __future__ import annotations

import hashlib
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_SKILLS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _SKILLS_DIR.parent
_REPO_ROOT = _SCRIPTS_DIR.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from .base_skill import BaseSkill
from lib.career_state import is_campaign_active, _read_frontmatter
from lib.career_trace import CareerTrace
from lib.private_overrides import private_override
from profile_loader import get as profile_value

log = logging.getLogger(__name__)

_STATE_FILE = _REPO_ROOT / "state" / "career_search.md"
_TEMPLATE_FILE = _REPO_ROOT / "templates" / "cv-template.html"
_OUTPUT_DIR = _REPO_ROOT / "state" / "career"  # per-company subfolders: state/career/<slug>/
_BRIEFINGS_DIR = _REPO_ROOT / "briefings" / "career"
_TMP_RENDER = _REPO_ROOT / "tmp" / "career_cover_render.html"

_CV_CANDIDATES: list[Path] = [
    Path.home() / ".artha-local" / "cv-short.md",
    Path.home() / ".artha-local" / "cv.md",
    _REPO_ROOT / "cv.md",
]


class CareerCoverLetter(BaseSkill):
    """Generate a 1-page cover letter from an evaluation report."""

    def __init__(
        self,
        name: str = "career_cover_letter",
        priority: str = "P1",
        report_number: Optional[str] = None,
    ) -> None:
        super().__init__(name=name, priority=priority)
        self.report_number = report_number
        self._md_path: Optional[Path] = None
        self._pdf_path: Optional[Path] = None
        self._trace = CareerTrace()

    @property
    def compare_fields(self) -> List[str]:
        return ["report_number", "md_path", "pdf_path", "status"]

    # ------------------------------------------------------------------
    # pull()
    # ------------------------------------------------------------------

    def pull(self) -> Dict[str, Any]:
        if not is_campaign_active(_STATE_FILE):
            return {"status": "skipped", "reason": "No active career campaign"}
        if not self.report_number:
            raise ValueError("report_number required")

        report_path = self._resolve_report_path()
        if not report_path:
            return {"status": "failed", "error": f"report {self.report_number} not found"}
        report_text = report_path.read_text(encoding="utf-8")

        cv_path = self._resolve_cv_path()
        cv_text = cv_path.read_text(encoding="utf-8") if cv_path else ""

        digest_path = Path.home() / ".artha-local" / "article-digest.md"
        digest_text = digest_path.read_text(encoding="utf-8") if digest_path.exists() else ""

        template_html = _TEMPLATE_FILE.read_text(encoding="utf-8")

        return {
            "status": "ok",
            "report_text": report_text,
            "report_path": report_path,
            "cv_text": cv_text,
            "digest_text": digest_text,
            "template_html": template_html,
        }

    # ------------------------------------------------------------------
    # parse()
    # ------------------------------------------------------------------

    def parse(self, raw_data: Dict[str, Any]) -> Dict[str, Any]:
        if raw_data.get("status") in ("skipped", "failed"):
            return raw_data

        report_text: str = raw_data["report_text"]
        cv_text: str = raw_data["cv_text"]
        digest_text: str = raw_data["digest_text"]
        template_html: str = raw_data["template_html"]

        fm = _extract_frontmatter(report_text)
        company = fm.get("company", "Company")
        role = fm.get("role", "Role")
        score = fm.get("score", "")
        archetype = fm.get("archetype", "")

        contact = _extract_contact_line(cv_text)
        headline_phrases = _extract_block_e_headlines(report_text)
        cv_match_evidence = _extract_block_b_evidence(report_text, limit=3)
        proof_points = _extract_proof_points(digest_text, limit=3)
        keywords = _extract_keywords(report_text)
        posture_paragraph = _extract_posture(report_text)

        letter_md = _compose_letter_md(
            company=company,
            role=role,
            archetype=archetype,
            contact=contact,
            headline_phrases=headline_phrases,
            cv_match_evidence=cv_match_evidence,
            proof_points=proof_points,
            posture=posture_paragraph,
            keywords=keywords,
        )

        _BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
        md_path = _BRIEFINGS_DIR / f"{self.report_number}-cover-letter.md"
        md_path.write_text(letter_md, encoding="utf-8")
        self._md_path = md_path

        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        slug = _slug(company)
        (_OUTPUT_DIR / slug).mkdir(parents=True, exist_ok=True)
        pdf_filename = f"cover-{slug}-{date_str}.pdf"
        pdf_path = _OUTPUT_DIR / slug / pdf_filename

        letter_html = _md_to_html(letter_md)
        rendered_html = (
            template_html
            .replace("{{CV_CONTENT}}", letter_html)
            .replace("{{COMPANY}}", company)
            .replace("{{ROLE}}", role)
            .replace("{{SCORE}}", str(score))
            .replace("{{ARCHETYPE}}", archetype)
            .replace("{{DATE}}", date_str)
            .replace("{{KEYWORDS}}", ", ".join(keywords[:10]))
        )

        input_hash = hashlib.sha256(rendered_html.encode("utf-8")).hexdigest()[:32]
        hash_sidecar = pdf_path.with_suffix(pdf_path.suffix + ".inputhash")
        if pdf_path.exists() and hash_sidecar.exists():
            try:
                if hash_sidecar.read_text(encoding="utf-8").strip() == input_hash:
                    log.info("career_cover_letter: cached PDF at %s", pdf_path)
                    self._pdf_path = pdf_path
                    self._trace.write_cover_event(
                        op="cached",
                        report_number=self.report_number,
                        output_path=str(pdf_path),
                    )
                    return self._result_dict(company, role, cached=True)
            except Exception:
                pass

        _TMP_RENDER.parent.mkdir(parents=True, exist_ok=True)
        _TMP_RENDER.write_text(rendered_html, encoding="utf-8")
        pdf_result = _render_pdf(_TMP_RENDER, pdf_path, self.report_number)
        try:
            _TMP_RENDER.unlink(missing_ok=True)
        except Exception:
            pass

        if pdf_result.get("success"):
            self._pdf_path = pdf_path
            try:
                hash_sidecar.write_text(input_hash, encoding="utf-8")
            except Exception:
                pass
            self._trace.write_cover_event(
                op="generated",
                report_number=self.report_number,
                output_path=str(pdf_path),
            )
        else:
            self._trace.write_cover_event(
                op="failed",
                report_number=self.report_number,
                output_path=str(md_path),
                error=pdf_result.get("error"),
            )

        return self._result_dict(company, role, pdf_failed=not pdf_result.get("success"))

    # ------------------------------------------------------------------
    # to_dict()
    # ------------------------------------------------------------------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "report_number": self.report_number,
            "md_path": str(self._md_path) if self._md_path else None,
            "pdf_path": str(self._pdf_path) if self._pdf_path else None,
            "status": self.status,
            "last_run": self.last_run,
        }

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _result_dict(self, company: str, role: str, cached: bool = False, pdf_failed: bool = False) -> Dict[str, Any]:
        return {
            "status": "success",
            "md_path": str(self._md_path) if self._md_path else None,
            "pdf_path": str(self._pdf_path) if self._pdf_path else None,
            "company": company,
            "role": role,
            "cached": cached,
            "pdf_failed": pdf_failed,
        }

    def _resolve_report_path(self) -> Optional[Path]:
        if not _BRIEFINGS_DIR.exists():
            return None
        for f in _BRIEFINGS_DIR.glob(f"{self.report_number}-*.md"):
            if "cover-letter" in f.name or "interview-prep" in f.name:
                continue
            return f
        return None

    def _resolve_cv_path(self) -> Optional[Path]:
        fm = _read_frontmatter(_STATE_FILE)
        custom = (fm.get("profile") or {}).get("cv_path")
        if custom:
            p = Path(str(custom)).expanduser()
            if p.exists():
                return p
        for c in _CV_CANDIDATES:
            if c.exists():
                return c
        return None


# ---------------------------------------------------------------------------
# Free functions — deterministic extractors + composer
# ---------------------------------------------------------------------------


def _extract_frontmatter(report_text: str) -> dict:
    try:
        import yaml  # noqa: PLC0415
        if report_text.startswith("---\n"):
            end = report_text.find("\n---", 4)
            if end > 0:
                return yaml.safe_load(report_text[4:end]) or {}
    except Exception:
        pass
    return {}


_CONTACT_RE = re.compile(r"^[^#\n].*@.*·.*", re.MULTILINE)


def _extract_contact_line(cv_text: str) -> str:
    lines = cv_text.splitlines()
    for i, line in enumerate(lines[:10]):
        if "@" in line and ("·" in line or "|" in line):
            return line.strip()
    return ""


def _extract_block_e_headlines(report_text: str) -> List[str]:
    """Pull the top 3 CV Change rationales from Block E — these are the
    strongest framing hooks for paragraph 1."""
    m = re.search(
        r"### Top 5 CV Changes\s*\n.*?\n((?:\|.*?\n)+)",
        report_text,
        re.DOTALL,
    )
    if not m:
        return []
    rows = m.group(1).splitlines()
    rationales: list[str] = []
    for row in rows:
        parts = [p.strip() for p in row.strip().strip("|").split("|")]
        if len(parts) >= 4 and parts[0].isdigit():
            rationales.append(parts[3])
        if len(rationales) >= 3:
            break
    return rationales


def _extract_block_b_evidence(report_text: str, limit: int = 3) -> List[str]:
    """Pull top requirement → evidence mappings from Block B."""
    m = re.search(
        r"## B\) CV Match\s*\n(.+?)(?=\n## [CDEFG]\))",
        report_text,
        re.DOTALL,
    )
    if not m:
        return []
    block = m.group(1)
    bullets: list[str] = []
    for line in block.splitlines():
        s = line.strip()
        if s.startswith(("- ", "* ", "1.", "2.", "3.")):
            txt = re.sub(r"^[-*]\s+|^\d+\.\s+", "", s)
            if len(txt) > 30 and "→" in txt or "—" in txt or ":" in txt:
                bullets.append(txt)
            if len(bullets) >= limit:
                break
    return bullets


def _extract_proof_points(digest_text: str, limit: int = 3) -> List[str]:
    """Pull headline bullets from article-digest.md (the first N bullets under the first capability section)."""
    if not digest_text:
        return []
    configured = private_override("career_proof_point_headings", [])
    titles = [title for title in configured if isinstance(title, str) and title.strip()] if isinstance(configured, list) else []
    headings = tuple(f"## {title}" for title in (titles or ["Proof Points", "Capabilities"]))
    bullets: list[str] = []
    in_section = False
    for line in digest_text.splitlines():
        s = line.strip()
        if s.startswith(headings):
            in_section = True
            continue
        if in_section and s.startswith("- **"):
            bullets.append(s[2:])
            if len(bullets) >= limit:
                break
    return bullets


_KEYWORDS_RE = re.compile(r"### Keywords Extracted\s*\n\s*(.+?)(?=\n##|\Z)", re.DOTALL)


def _extract_keywords(report_text: str) -> List[str]:
    m = _KEYWORDS_RE.search(report_text)
    if not m:
        return []
    raw = m.group(1).strip()
    return [k.strip() for k in raw.split(",") if k.strip()]


_POSTURE_RE = re.compile(r"\*\*TL;DR:\*\*\s*(.+?)(?=\n\n|\n##|\Z)", re.DOTALL)


def _extract_posture(report_text: str) -> str:
    m = _POSTURE_RE.search(report_text)
    return m.group(1).strip() if m else ""


def _compose_letter_md(
    *,
    company: str,
    role: str,
    archetype: str,
    contact: str,
    headline_phrases: List[str],
    cv_match_evidence: List[str],
    proof_points: List[str],
    posture: str,
    keywords: List[str],
) -> str:
    """Opinionated 3-paragraph cover letter composition.

    Paragraph 1: Why this role at this company (Block E headline phrases give the framing).
    Paragraph 2: Concrete proof of fit (top 3 Block B evidence or proof points).
    Paragraph 3: Close with specific ask (15-min intro call + quantified-result offer).

    Keep the body under ~400 words so it fits on one page at 10pt with the CV template.
    """
    today = datetime.now(timezone.utc).strftime("%B %d, %Y")
    date_line = today

    opener_why: str
    if headline_phrases:
        opener_why = headline_phrases[0]
    elif posture:
        opener_why = posture
    else:
        opener_why = f"the {archetype} work on your team" if archetype else "the work your team is doing"

    evidence_bullets: List[str] = []
    if cv_match_evidence:
        evidence_bullets.extend(cv_match_evidence[:3])
    elif proof_points:
        evidence_bullets.extend(proof_points[:3])

    body_evidence = "\n".join(f"- {b}" for b in evidence_bullets)

    secondary_framings: List[str] = headline_phrases[1:3] if len(headline_phrases) > 1 else []
    secondary_line = ""
    if secondary_framings:
        secondary_line = " Beyond the direct overlap, I also bring " + "; and ".join(
            p.rstrip(".") for p in secondary_framings
        ) + "."

    defaults = private_override("career_cover_letter_defaults", {}) or {}
    defaults = defaults if isinstance(defaults, dict) else {}
    fit = defaults.get("fit") or ""
    archetype_clause = ""
    if fit:
        archetype_clause = f"\n\nI bring the {archetype} archetype you are hiring for, alongside " if archetype else "\n\nI bring "
    closing = defaults.get("closing") or "I would welcome a conversation about how my experience could support your team's priorities."
    signature = defaults.get("signature") or profile_value("family.primary_user.name", "")
    signed = f"\n\nWarmly,\n{signature}" if signature else ""

    return f"""# Cover Letter — {company} · {role}

*{date_line}*

{contact}

---

Dear {company} Hiring Team,

I am writing to apply for the **{role}** role. What caught my attention: {opener_why.rstrip('.')}.{secondary_line} The shape of this role maps cleanly to how I have spent the last several years — and I want to show you how.

Three points that directly address the scope of this role:

{body_evidence}{archetype_clause}{fit}

{closing}

Thank you for your consideration.{signed}

---

<!--
  ATS keywords anchored (first 10): {", ".join(keywords[:10])}
  Archetype: {archetype}
-->
"""


# ---------------------------------------------------------------------------
# Minimal Markdown → HTML (shared with pdf generator semantics)
# ---------------------------------------------------------------------------


def _md_to_html(md: str) -> str:
    """Tiny markdown-to-HTML — enough for cover letter structure."""
    html_lines: list[str] = []
    in_ul = False
    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("# "):
            if in_ul:
                html_lines.append("</ul>"); in_ul = False
            html_lines.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.startswith("## "):
            if in_ul:
                html_lines.append("</ul>"); in_ul = False
            html_lines.append(f"<h2>{_inline(line[3:])}</h2>")
        elif line.startswith("- "):
            if not in_ul:
                html_lines.append("<ul>"); in_ul = True
            html_lines.append(f"<li>{_inline(line[2:])}</li>")
        elif line.startswith("---"):
            if in_ul:
                html_lines.append("</ul>"); in_ul = False
            html_lines.append("<hr>")
        elif line.startswith("<!--") or line.strip() == "-->":
            continue
        elif not line.strip():
            if in_ul:
                html_lines.append("</ul>"); in_ul = False
            html_lines.append("")
        else:
            if in_ul:
                html_lines.append("</ul>"); in_ul = False
            html_lines.append(f"<p>{_inline(line)}</p>")
    if in_ul:
        html_lines.append("</ul>")
    return "\n".join(html_lines)


_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITAL_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")


def _inline(text: str) -> str:
    text = _BOLD_RE.sub(r"<strong>\1</strong>", text)
    text = _ITAL_RE.sub(r"<em>\1</em>", text)
    return text


# ---------------------------------------------------------------------------
# PDF rendering — small wrapper around Playwright
# ---------------------------------------------------------------------------


def _render_pdf(html_path: Path, pdf_path: Path, report_number: str) -> Dict[str, Any]:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import]
    except ImportError:
        return {"success": False, "error": "Playwright not installed"}

    def _do_render() -> Dict[str, Any]:
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(
                    extra_http_headers={"X-Artha-Context": f"career-cover-{report_number}"}
                )
                page = context.new_page()
                page.goto(f"file://{html_path.resolve()}")
                page.wait_for_load_state("networkidle")
                page.pdf(
                    path=str(pdf_path),
                    format="Letter",
                    print_background=True,
                    margin={"top": "0.6in", "bottom": "0.5in", "left": "0.7in", "right": "0.7in"},
                )
                browser.close()
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    r1 = _do_render()
    if r1["success"]:
        return r1
    log.warning("career_cover_letter: retry after %s", r1.get("error"))
    return _do_render()


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str) -> str:
    return _SLUG_RE.sub("-", text.lower()).strip("-")[:40]
