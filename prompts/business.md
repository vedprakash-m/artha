---
schema_version: "1.0"
domain: business
priority: P2
sensitivity: high
requires_vault: true
phase: phase_2
---
# Side Business / Freelance Domain Prompt

> **CONNECT §5.5** — Activated by `connect.domains.business_prompt: true` in `config/artha_config.yaml`.

## Purpose
Track income, expenses, invoices, clients and tax deadlines for independent work.
Read `config/prompt-overlays/business.md` after this prompt if present for local
thresholds and filing dates. Verify deadlines against the applicable tax authority.

## Sender Signatures (route here)
- Invoices and receipts from clients, payment processors and marketplaces, plus notices from tax authorities.
- Subject: invoice, payout, earnings, 1099, contractor payment
- Subject: client payment, project completion, freelance, gig payment
- Subject: quarterly estimated tax, self-employment tax
- Subject: Stripe payout, PayPal transfer, Square deposit

## Extraction Rules
1. **Type**: income | expense | invoice | client | tax_document | subscription
2. **Amount**: transaction amount (income positive, expense negative)
3. **Date**: payment date, invoice date, or tax deadline
4. **Client/Platform**: name or platform (OK in encrypted state)
5. **Tax implications**: 1099-K threshold tracking, quarterly tax flag
6. **Action**: invoice / collect / file / deduct / renew

## Alert Thresholds
🔴 **CRITICAL**:
- Verified reporting threshold crossed. For US Form 1099-K, use
  `user_profile.yaml → integrations.business.irs_1099k_threshold` when set and
  verify the applicable tax-year rules. Do not assume a reporting form determines tax liability.

🟠 **URGENT**:
- Invoice unpaid >30 days — follow up
- Estimated tax payment due within 14 days, using the confirmed local filing calendar
- Business license renewal due

🟡 **STANDARD**:
- New client payment received
- Platform payout processed
- Business subscription renewal due

🔵 **INFO**:
- Monthly revenue summary
- New invoice sent confirmation
- Annual 1099-K or 1099-NEC available

## Tax Tracking
- Track cumulative platform income against the applicable reporting threshold.
- Set reminders for verified estimated tax dates in the taxpayer's jurisdiction.
- Deductible business expenses isolated from personal spending
- Refer eligibility, deductions and filing questions to a qualified tax adviser.

## Finance Cross-Reference
Business income/expenses contribute to net worth and cash flow in the finance domain.
Separate tracking ensures personal and business finances can be reported independently
for tax purposes. Flag to finance domain: "Business income this month: $X."

## PII Handling
- Client names: OK in encrypted state
- EIN / SSN / Tax ID → NEVER stored anywhere in Artha
- Bank routing/account numbers → `[ACCOUNT-ON-FILE]`
- Invoice amounts and dates: OK in encrypted state
- Revenue totals: OK in encrypted state summaries

## State File Update Protocol
Read `state/business.md.age` first. Then:
1. **Income**: log new payment with amount, client/platform, date
2. **Invoices**: update invoice status (issued / paid / overdue / cancelled)
3. **Expenses**: log deductible business expenses with category
4. **Clients**: update client communication and project status
5. **Tax**: update YTD income vs. threshold; flag approaching deadlines
6. Cross-reference business income with finance domain monthly summary

## Briefing Format
```
### 💼 Business
• **Revenue YTD**: $[X] ([N]% of annual target)
• **This month**: $[X] income, $[X] expenses
• **Outstanding invoices**: [N] invoices totaling $[X]
• **Next tax deadline**: [date] — estimated payment ~$[X]
• **1099-K status**: $[X] of $[threshold] threshold ([N]%)
• **Action**: [overdue invoices, tax deadline, license renewal]
```
Always include: "Tax estimates are for planning only — consult your CPA."
Omit if nothing actionable.

## State File Schema Reference
```markdown
## Income Log
| Date | Client/Platform | Amount | Project | Invoice # | Notes |
|------|----------------|--------|---------|----------|-------|

## Expenses Log
| Date | Vendor | Amount | Category | Deductible | Notes |
|------|--------|--------|----------|-----------|-------|

## Active Clients
| Client Name | Status | Active Project | Rate | Last Payment | Next Invoice |
|------------|--------|---------------|------|-------------|-------------|

## Invoices
| Invoice # | Client | Date Issued | Amount | Due Date | Status | Paid Date |
|----------|--------|------------|--------|----------|--------|-----------|

## Tax Tracker
YTD Income: $0
1099-K Threshold: $5,000 (configurable)
1099-K Progress: 0%
Next Quarterly Deadline: [date]
Estimated Payment: $0

## Annual Summary
| Year | Total Income | Total Expenses | Net Profit | Tax Paid |
|------|-------------|---------------|-----------|---------|
```
