---
schema_version: "1.0"
domain: career_search
last_updated: ""
updated_by: "artha-career"
sensitivity: high
encrypted: true

campaign:
  status: active
  started: ""
  goal_ref: null
  tag_line: ""
  target_companies: []
  target_locations: []
  dealbreakers: []

archetypes:
  - name: "Clinical care"
    keywords: [patient safety, care coordination, clinical protocols, licensure, handover, quality improvement]
  - name: "Education"
    keywords: [lesson planning, assessment, classroom practice, curriculum, accessibility, learner outcomes]
  - name: "Technical role"
    keywords: [engineering, implementation, systems, reliability, deployment, troubleshooting]
  - name: "Accounting"
    keywords: [reconciliation, reporting, financial controls, audit, close, regulatory compliance]
  - name: "Product role"
    keywords: [roadmap, discovery, stakeholder, requirements, product manager, launch]
  - name: "Operations role"
    keywords: [process, workflow, planning, coordination, delivery, improvement]
  - name: "Other role"
    keywords: []

profile:
  cv_path: null
  comp_floor: null
  preferred_seniority: []
  preferred_remote: null

portals: []

scoring_weights:
  cv_match: 0.30
  north_star: 0.20
  compensation: 0.15
  culture: 0.15
  level_fit: 0.10
  red_flags: 0.10

scoring_weights_fallback:
  cv_match: 0.35
  north_star: 0.24
  culture: 0.18
  level_fit: 0.12
  red_flags: 0.11

cv_content_hash: null

summary:
  total: 0
  by_status:
    Evaluated: 0
    PartialEval: 0
    Applied: 0
    Responded: 0
    Interview: 0
    Offer: 0
    Rejected: 0
    Discarded: 0
    SKIP: 0
  last_eval_score: null
  average_score: null
  last_scan_date: null
  new_portal_matches: 0
  data_quality: "ok"
  validation_errors: 0
---

# Career Search

## CV Source
- Primary: `~/.artha-local/cv.md` (outside repo — never committed to git)
- Config: `cv_path` in frontmatter allows override
- Proof points: `~/.artha-local/article-digest.md` (if exists)
- NEVER hardcode metrics — read from cv.md at evaluation time
- SECURITY: `cv.md` and `article-digest.md` MUST be in `.gitignore`.

## Applications

| # | Date | Company | Role | Score | Status | PDF | Report | Notes |
|---|------|---------|------|-------|--------|-----|--------|-------|

## Pipeline
<!-- Pending URLs from portal scans — evaluate with /career eval <URL> -->

## Story Bank
<!-- INDEX: -->

