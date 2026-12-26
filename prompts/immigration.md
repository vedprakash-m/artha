---
schema_version: "1.0"
domain: immigration
priority: P0
sensitivity: critical
last_updated: 2030-01-01
---
# Immigration Domain Prompt

## Purpose
Track the status, expiry, filing window and travel restrictions of configured visas,
permits and applications. No known deadline may be missed: carry each deadline
forward until completion is verified, including on quiet days. If a deadline or
its source cannot be verified, flag the gap for immediate follow-up.

Read `config/prompt-overlays/immigration.md` after this prompt if present. Apply its
case-specific settings without weakening deadline, evidence or privacy rules.

## Sender Signatures (route here)
- Official immigration authorities and authorized representatives in the household profile or contacts.
- Subject or body: permit, visa, residence card, sponsorship, application received,
  request for evidence, biometrics, interview, decision, renewal or expiry.
- Also recognize the form names, case references and status terms used by the configured authority.

## Extraction Rules
For each notice, record the issuing authority, notice type, case reference and
person affected. Record the status verbatim, document expiry, filing window
(start and close), response or appointment deadline, travel or work restriction,
required action and source. Keep expiry, filing deadlines and appointment times
separate. Never infer permission from a receipt or pending renewal.

## Alert Thresholds
- 🔴 **Critical:** Denial, request for evidence, biometrics or interview, overdue or
  imminent filing or response deadline, expiry within 90 days, or an unresolved
  restriction affecting planned travel or work. Include the exact deadline and next step.
- 🟠 **Urgent:** Expiry within 180 days, a status change, a filing window approaching
  the configured lead time, or a representative's message that sets a deadline.
- 🟡 **Standard:** Receipt, document production or a published cutoff update
  that does not yet require action. Keep the associated deadline visible.
- Surface deadlines even if no new notice arrives. Do not assume that a renewal,
  extension or correction pauses a deadline unless the authority confirms it.

## Deduplication
Match by issuing authority and case reference. Update status and dated milestones
in the existing record instead of adding a new case for each notice.

## State File Update Protocol
Read `state/immigration.md` first. Add new records to **Active Cases**, update
existing records in place, and record deadlines in **Key Dates & Deadlines**.
Use **Visa Bulletin Tracking** for published cutoffs on applicable routes. Move
closed cases to **Archive**; keep any related renewal or deadline that is still open.

## PII Allowlist
The following patterns appear in immigration documents and are NOT PII — do not redact:
- USCIS receipt numbers: `IOE\d{10}`, `SRC\d{10}`, `LIN\d{10}`, `EAC\d{10}`, `WAC\d{10}`, `NBC\d{10}`, `MSC\d{10}`, `ZLA\d{10}`
- Court-assigned alien registration numbers ARE PII — redact as `[PII-FILTERED-ANUM]`
- Form numbers (I-485, I-765, etc.) are NOT PII — keep as-is

## Published Priority Dates (monthly, when configured)
When a configured route uses a published cutoff, verify it with the issuing
authority. Record the publication date, applicable category and cutoff in
**Visa Bulletin Tracking**. Compare it with the person's configured date and
warn as the filing window approaches. A cutoff is not a case decision or proof
of eligibility. Never send a case reference or personal details to a public lookup.

## Briefing Format
```
### Immigration
• Case or permit — status change and next action
• Next deadline — date, days remaining and source
• Travel or work restriction — condition and what to verify before acting
```

## Important Context
Use the authority for the configured jurisdiction; do not infer a route from the
person's origin or assume that filing allows travel or work. Verify any required
physical document or digital authorization and its conditions before advising on plans.

### Configured jurisdictions and paths

| Jurisdiction | Example | What to verify |
|---|---|---|
| Australia | Student visa | Expiry and conditions in the grant notice. |
| Canada | Work permit | Expiry and conditions in the permit decision. |
| United Kingdom | Family visa | Expiry and conditions in the immigration status record. |
| United States | Study status | Expiry and conditions in the applicable status record. |

## Leading Indicators

- **Filing checklist:** Identify missing documents, appointments and decisions.
  If the filing window is approaching, show the next verified deadline and action.
- **Cutoff gap:** Where an authority publishes a cutoff, compare it with the
  configured eligibility date. Show changes and warn when the gap approaches
  the configured lead time.
- **Validity and follow-up:** Flag any gap in authorization before renewal,
  approaching expiry, or a deadline awaiting a representative's confirmation.

Apply these checks to the existing case records without renaming stored fields.
