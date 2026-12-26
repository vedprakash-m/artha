"""Render a tailored cv-*.md to the dark-sidebar visual PDF with a *real* text layer.

Usage: python3 scripts/render_visual_cv.py <cv.md> <out_prefix> <company> <role>
Writes <out_prefix>.html and <out_prefix>.pdf (headless Chrome).

Why this exists instead of the stock template path:
  1. Fonts. The template's woff2 files are *variable* fonts; Chrome cannot embed those as
     real fonts and falls back to Type 3 glyph drawings, which select and edit badly
     (misaligned highlight boxes). We use static TrueType instances in fonts/static/.
  2. Stacking order. The stock CSS makes each <li> `position: relative` with an absolute
     ::before bullet; Chrome paints positioned boxes late, so every bullet lands after all
     headings in the PDF text stream. We use native list markers instead.
  3. Ligatures are disabled so copy/search yields real letters.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
from skills.career_pdf_generator import _render_visual_fragments  # noqa: E402
from lib.state_writer import write_atomic  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
FONTS = REPO / "fonts" / "static"

FONT_FACES = "\n".join(
    f"@font-face {{ font-family: '{fam}'; font-weight: {w}; src: url('file://{FONTS}/{fn}') format('truetype'); }}"
    for fam, w, fn in [
        ("Space Grotesk", 400, "SpaceGrotesk-400.ttf"), ("Space Grotesk", 700, "SpaceGrotesk-700.ttf"),
        ("DM Sans", 400, "DMSans-400.ttf"), ("DM Sans", 500, "DMSans-500.ttf"), ("DM Sans", 700, "DMSans-700.ttf"),
    ]
)


def _sub(text: str, pattern: str, repl: str) -> str:
    n = len(re.findall(pattern, text, flags=re.S))
    assert n == 1, (pattern, n)
    return re.sub(pattern, repl, text, flags=re.S)


def build_html(md_path: Path, company: str, role: str) -> str:
    md = md_path.read_text(encoding="utf-8")
    if md.startswith("---"):
        md = md[md.find("\n---", 3) + 4:].lstrip("\n")
    t = (REPO / "templates" / "cv-template-visual.html").read_text(encoding="utf-8")

    t = re.sub(r"@font-face\s*\{.*?\}", "", t, flags=re.S)           # drop variable-font faces
    t = t.replace("<style>", "<style>\n" + FONT_FACES, 1)
    # Bullets: native markers, no positioned boxes. The fallback markdown renderer emits bare <li>
    # (no <ul>), so indentation lives on the <li> itself.
    t = _sub(t, r"\.sidebar li \{.*?\}\s*\.sidebar li::before \{.*?\}",
             ".sidebar li { margin-left: 12px; list-style: disc outside; font-size: 8.2pt; line-height: 1.3; "
             "margin-bottom: 3px; color: #cbd5e1; }\n    .sidebar li::marker { color: #38bdf8; }")
    t = _sub(t, r"\.main ul \{.*?\}\s*\.main li \{.*?\}\s*\.main li::before \{.*?\}",
             ".main ul { list-style: none; padding-left: 0; margin-top: 3px; margin-bottom: 4px; }\n"
             "    .main li { list-style: disc outside; margin-left: 14px; font-size: 8.6pt; line-height: 1.22; "
             "margin-bottom: 2px; color: #334155; }\n    .main li::marker { color: #94a3b8; }")
    assert "position: absolute" not in t and "position: relative" not in t
    t = t.replace("</style>", "    html, body { font-variant-ligatures: none; font-feature-settings: 'liga' 0, 'clig' 0; }\n"
                  "    /* slightly tighter sidebar so Contact + Projects + Education + Skills fit one page */\n"
                  "    .role-block { margin-top: 4px; } .main ul { margin-top: 1px; }\n"
                  "    .sidebar h2 { margin-top: 8px; } .sidebar .skill-group { margin-bottom: 6px; } .sidebar .edu-entry { margin-bottom: 5px; }\n  </style>", 1)

    f = _render_visual_fragments(md)
    vals = {"NAME_FIRST": f["name_first"], "NAME_LAST": f["name_last"], "TAGLINE": f["tagline"],
            "CONTACT_HTML": f["contact_html"], "EDUCATION_HTML": f["education_html"],
            "SKILLS_HTML": f["skills_html"], "MAIN_HTML": f["main_html"], "COMPANY": company, "ROLE": role,
            "SCORE": "", "ARCHETYPE": "", "DATE": "", "KEYWORDS": ""}
    for k, v in vals.items():
        t = t.replace("{{" + k + "}}", v)
    # GitHub gets its own label (the stock contact renderer files it under "Web").
    t = re.sub(r"<strong>Web:</strong>( <a href=\"https://github\.com)", r"<strong>GitHub:</strong>\1", t)
    # Optional "Selected AI Projects" block in the sidebar, between Contact and Education.
    m = re.search(r"^## Selected (?:AI )?Projects\s*\n(.*?)(?=^## |\Z)", md, flags=re.S | re.M)
    if m:
        items = re.findall(r"^\*\*(.+?)\*\*\s*·\s*(.+)$", m.group(1), flags=re.M)
        blocks = "\n".join(
            f'<div class="skill-group"><span class="skill-label">{n}</span><div class="skill-value">{d}</div></div>'
            for n, d in items)
        assert t.count("<h2>Education</h2>") == 1
        t = t.replace("<h2>Education</h2>", f"<h2>Selected AI Projects</h2>\n{blocks}\n\n      <h2>Education</h2>", 1)
    return re.sub(r'<div class="pdf-meta".*?</div>', "", t, flags=re.S)


def main() -> int:
    md_path, prefix, company, role = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
    html_path, pdf_path = prefix.with_suffix(".html"), prefix.with_suffix(".pdf")
    written = write_atomic(html_path, build_html(md_path, company, role))
    if not written.success:
        raise OSError(f"Could not write {html_path}: {'; '.join(written.middleware_log)}")
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={pdf_path.resolve()}", f"file://{html_path.resolve()}"],
                   check=True, capture_output=True)
    print(f"OK: {pdf_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
