"""Generate visual two-column DOCX from cv-short.md.

Reads cv-short.md, produces a DOCX matching the dark-sidebar visual PDF template.
Intended for last-mile editing before sending.

Usage:
    .venv/bin/python scripts/career_docx_visual.py [output_path] [cv_path]
"""
from __future__ import annotations

import re
import sys
from datetime import date
from pathlib import Path

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib.private_overrides import private_override
from skills.career_pdf_generator import _parse_cv_sections, _normalize_unicode, _split_name, _extract_tagline

_REPO_ROOT = Path(__file__).resolve().parent.parent
_OUTPUT_DIR = _REPO_ROOT / "state" / "career"

# Colors — match cv-template-visual.html
SIDEBAR_BG   = "0f172a"
ACCENT       = RGBColor(0x38, 0xbd, 0xf8)   # #38bdf8 Light Blue-400
ACCENT_HEX   = "38bdf8"
WHITE        = RGBColor(0xf8, 0xfa, 0xfc)
SIDEBAR_TEXT = RGBColor(0xcb, 0xd5, 0xe1)
SIDEBAR_DIM  = RGBColor(0x94, 0xa3, 0xb8)
MAIN_DARK    = RGBColor(0x0f, 0x17, 0x2a)
MAIN_BODY    = RGBColor(0x33, 0x41, 0x55)
ROLE_BLUE    = RGBColor(0x02, 0x84, 0xc7)
DATE_GRAY    = RGBColor(0x64, 0x74, 0x8b)
FONT         = "Calibri"


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------

def _cell_bg(cell, hex_color: str) -> None:
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}" w:val="clear"/>')
    cell._tc.get_or_add_tcPr().append(shd)


def _cell_margins(cell, *, top=0, bottom=0, left=100, right=100) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for side, val in [("top", top), ("bottom", bottom), ("start", left), ("end", right)]:
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:w"), str(val))
        el.set(qn("w:type"), "dxa")
        tcMar.append(el)
    tcPr.append(tcMar)


def _cell_no_borders(cell) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcB = OxmlElement("w:tcBorders")
    for side in ["top", "bottom", "left", "right", "insideH", "insideV"]:
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "none")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "auto")
        tcB.append(el)
    tcPr.append(tcB)


def _table_no_borders(table) -> None:
    tbl = table._tbl
    tblPr = tbl.tblPr if tbl.tblPr is not None else OxmlElement("w:tblPr")
    tblB = OxmlElement("w:tblBorders")
    for side in ["top", "left", "bottom", "right", "insideH", "insideV"]:
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "none")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "auto")
        tblB.append(el)
    tblPr.append(tblB)
    tbl.append(tblPr)


def _sp(p, *, before=0, after=0, line=None) -> None:
    p.paragraph_format.space_before = Pt(before)
    p.paragraph_format.space_after = Pt(after)
    if line is not None:
        p.paragraph_format.line_spacing = Pt(line)


def _run(p, text: str, *, size=9.0, bold=False, italic=False, color=None) -> None:
    r = p.add_run(text)
    r.font.name = FONT
    r.font.size = Pt(size)
    r.bold = bold
    r.italic = italic
    if color:
        r.font.color.rgb = color


def _inline(p, text: str, *, size=8.5, color=None) -> None:
    """Render **bold** markers inline."""
    color = color or MAIN_BODY
    for part in re.split(r"(\*\*[^*]+?\*\*)", text):
        if part.startswith("**") and part.endswith("**"):
            _run(p, part[2:-2], size=size, bold=True, color=color)
        elif part:
            _run(p, part, size=size, color=color)


def _bottom_rule(p, hex_color=ACCENT_HEX) -> None:
    pPr = p._element.get_or_add_pPr()
    pBdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "4")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), hex_color)
    pBdr.append(bottom)
    pPr.append(pBdr)


# ---------------------------------------------------------------------------
# Sidebar helpers
# ---------------------------------------------------------------------------

def sb_section(cell, text: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=9, after=1)
    _run(p, text.upper(), size=7.5, bold=True, color=ACCENT)
    p2 = cell.add_paragraph()
    _sp(p2, before=0, after=3)
    _run(p2, "─" * 22, size=5, color=ACCENT)


def sb_text(cell, text: str, *, size=8.0, bold=False, italic=False,
            color=None) -> None:
    p = cell.add_paragraph()
    _sp(p, before=0, after=1, line=11)
    _run(p, text, size=size, bold=bold, italic=italic, color=color or SIDEBAR_TEXT)


def sb_dim(cell, text: str) -> None:
    sb_text(cell, text, size=7.5, color=SIDEBAR_DIM)


def sb_bullet(cell, text: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=1, after=1, line=11)
    _run(p, "• ", size=7, color=ACCENT)
    _run(p, text, size=8.0, color=SIDEBAR_TEXT)


def sb_gap(cell, pt=4) -> None:
    p = cell.add_paragraph()
    _sp(p, before=0, after=pt)
    _run(p, "", size=1)


# ---------------------------------------------------------------------------
# Main column helpers
# ---------------------------------------------------------------------------

def main_h2(cell, text: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=5, after=2)
    _run(p, text.upper(), size=9.0, bold=True, color=MAIN_DARK)
    _bottom_rule(p)


def main_role(cell, role: str, company: str, dates: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=4, after=0)
    _run(p, company, size=9.5, bold=True, color=MAIN_DARK)
    _run(p, "   " + dates.upper(), size=7.5, color=DATE_GRAY)
    p2 = cell.add_paragraph()
    _sp(p2, before=0, after=1)
    _run(p2, role, size=9.0, bold=True, color=ROLE_BLUE)


def main_bullet(cell, text: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=1, after=1, line=11)
    p.paragraph_format.left_indent = Inches(0.16)
    p.paragraph_format.first_line_indent = Inches(-0.14)
    _run(p, "•  ", size=5.5, color=ACCENT)
    _inline(p, text, size=8.5)


def main_summary(cell, text: str) -> None:
    p = cell.add_paragraph()
    _sp(p, before=2, after=3, line=11.5)
    _inline(p, text, size=8.5)


# ---------------------------------------------------------------------------
# Markdown parser → DOCX content
# ---------------------------------------------------------------------------

def _parse_experience(md: str, cell) -> None:
    """Walk Professional Experience section lines and emit DOCX elements."""
    for line in md.splitlines():
        s = line.strip()
        if not s or s == "---":
            continue
        # Role header: ### Title | Company | Date
        if s.startswith("### "):
            parts = [p.strip() for p in s[4:].split(" | ")]
            role = parts[0] if len(parts) > 0 else ""
            company = parts[1] if len(parts) > 1 else ""
            dates = parts[2] if len(parts) > 2 else ""
            main_role(cell, role, company, dates)
        # Italic context line — skip
        elif s.startswith("*") and s.endswith("*") and not s.startswith("**"):
            continue
        # Bullet
        elif s.startswith("- "):
            main_bullet(cell, s[2:])
        # Bold sub-header standing alone
        elif s.startswith("**") and s.endswith("**"):
            p = cell.add_paragraph()
            _sp(p, before=3, after=1)
            _run(p, s[2:-2], size=8.5, bold=True, color=MAIN_DARK)


def _parse_edu_sidebar(edu_md: str, cell) -> None:
    sb_section(cell, "Education")
    for line in edu_md.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        content = line[2:].strip()
        parts = [p.strip() for p in re.split(r"\s*·\s*", content) if p.strip()]
        if not parts:
            continue
        degree = re.sub(r"\*\*(.+?)\*\*", r"\1", parts[0])
        institution = parts[1] if len(parts) > 1 else ""
        year_extras = " · ".join(parts[2:]) if len(parts) > 2 else ""
        sb_text(cell, degree, bold=True, color=WHITE)
        if institution:
            sb_dim(cell, institution)
        if year_extras:
            sb_dim(cell, year_extras)
        sb_gap(cell, 4)


def _parse_skills_sidebar(skills_md: str, cell) -> None:
    sb_section(cell, "Skills")
    pattern = re.compile(
        r"\*\*([^*]+?):\*\*\s*(.+?)(?=\n\s*\*\*[^*]+?:\*\*|\Z)", re.DOTALL
    )
    for m in pattern.finditer(skills_md):
        label = m.group(1).strip()
        value = re.sub(r"\s+", " ", m.group(2)).strip()
        sb_text(cell, label, bold=True, color=ACCENT, size=7.5)
        sb_text(cell, value, size=7.5)
        sb_gap(cell, 3)


def _parse_contact_sidebar(contact_line: str, cell) -> None:
    sb_section(cell, "Contact")
    parts = [p.strip() for p in re.split(r"\s*·\s*", contact_line) if p.strip()]
    for p in parts:
        if "@" in p:
            sb_bullet(cell, p)
        elif "linkedin" in p.lower():
            sb_bullet(cell, p)
        elif re.search(r"\.(net|com|io|org|ai|dev|co|me)(/|$)", p.lower()):
            sb_bullet(cell, p)
        elif re.search(r"^\+?[\d][\d\s\-\(\)\.]{6,}$", p.strip()):
            sb_bullet(cell, p)
        else:
            sb_bullet(cell, p)  # location


# ---------------------------------------------------------------------------
# Main builder
# ---------------------------------------------------------------------------

def build(cv_path: Path, output_path: Path) -> None:
    text = _normalize_unicode(cv_path.read_text(encoding="utf-8"))
    name, contact, sections = _parse_cv_sections(text)
    first, last = _split_name(name)
    summary_raw = sections.get("Summary", "")
    tagline = _extract_tagline(summary_raw)

    # Strip tagline line from summary body
    lines = summary_raw.strip().split("\n")
    first_nonblank = next((i for i, l in enumerate(lines) if l.strip()), None)
    if first_nonblank is not None and re.match(
        r"^([A-Z][a-zA-Z\s,]+?)\s*[—–·.]", lines[first_nonblank].strip()
    ):
        summary_body = "\n".join(lines[first_nonblank + 1:]).lstrip()
    else:
        summary_body = summary_raw

    doc = Document()
    if doc.paragraphs:
        doc.paragraphs[0]._element.getparent().remove(doc.paragraphs[0]._element)

    for sec in doc.sections:
        sec.page_width = Inches(8.5)
        sec.page_height = Inches(11)
        sec.top_margin = Inches(0.0)
        sec.bottom_margin = Inches(0.0)
        sec.left_margin = Inches(0.0)
        sec.right_margin = Inches(0.0)

    table = doc.add_table(rows=1, cols=2)
    table.autofit = False
    table.allow_autofit = False
    _table_no_borders(table)

    row = table.rows[0]
    left, right = row.cells[0], row.cells[1]
    left.width  = Inches(2.38)
    right.width = Inches(6.12)

    _cell_bg(left, SIDEBAR_BG)
    _cell_margins(left,  top=230, bottom=210, left=200, right=140)
    _cell_margins(right, top=230, bottom=210, left=200, right=220)
    _cell_no_borders(left)
    _cell_no_borders(right)
    left.vertical_alignment  = WD_ALIGN_VERTICAL.TOP
    right.vertical_alignment = WD_ALIGN_VERTICAL.TOP

    # ------------------------------------------------------------------
    # LEFT SIDEBAR
    # ------------------------------------------------------------------

    # Name
    name_p = left.paragraphs[0]
    _sp(name_p, before=0, after=2)
    _run(name_p, first.upper() + "\n", size=17, bold=True, color=WHITE)
    _run(name_p, last.upper(), size=17, bold=True, color=ACCENT)

    # Tagline
    p = left.add_paragraph()
    _sp(p, before=3, after=10)
    _run(p, tagline, size=8.5, italic=True, color=RGBColor(0x7d, 0xd3, 0xfc))

    _parse_contact_sidebar(contact, left)
    _parse_edu_sidebar(sections.get("Education", ""), left)
    _parse_skills_sidebar(sections.get("Skills", ""), left)

    # ------------------------------------------------------------------
    # RIGHT MAIN
    # ------------------------------------------------------------------
    exp_md = sections.get("Professional Experience", "")

    main_h2(right, "Professional Summary")
    main_summary(right, summary_body.strip())

    main_h2(right, "Experience")
    _parse_experience(exp_md, right)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))
    print(f"✓ {output_path}")


if __name__ == "__main__":
    today = date.today().strftime("%Y-%m-%d")
    if len(sys.argv) > 1:
        out = Path(sys.argv[1])
    else:
        folder = private_override("career_visual_docx_subdirectory", "") or ""
        prefix = private_override("career_visual_docx_prefix", "cv-") or "cv-"
        out = _OUTPUT_DIR / folder / f"{prefix}{today}-visual.docx"
    cv  = Path(sys.argv[2]) if len(sys.argv) > 2 else \
        Path.home() / ".artha-local" / "cv-short.md"
    build(cv, out)
