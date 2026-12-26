"""The spouse label comes from the local profile; source carries no household names."""
from __future__ import annotations

from datetime import date

import pytest
import yaml

import import_transactions as it  # noqa: E402

BANK_HEADER = "Transaction Date,Post Date,Description,Category,Type,Amount,Memo"


@pytest.mark.parametrize("configured", [None, {}, {"example-": {
    "columns": {"date": "Posted", "description": "Details", "amount": "Value", "category": "Group"},
    "date_format": "%d/%m/%Y", "spend_sign": "negative", "institution": "Sample Bank",
}}])
def test_mapped_csv_import_is_opt_in_and_preserves_credit_semantics(tmp_path, configured):
    overrides = {} if configured is None else {"transaction_csv_mappings": configured}
    (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump({"private_overrides": overrides}))
    inbox = tmp_path / "imports"
    inbox.mkdir()
    (inbox / "example-card.csv").write_text(
        "Posted,Details,Value,Group\n29/02/2000,Bicycle service,-48.50,Travel\n"
        "01/03/2000,Adjustment,10.00,Travel\n02/03/2000,Invalid,NaN,Travel\n",
    )
    txns = it.parse_all_files(inbox, config_dir=str(tmp_path))
    if not configured:
        assert txns == []
    else:
        assert [(t.date, t.description, t.amount, t.raw_category, t.institution, t.txn_type)
                for t in txns] == [
            (date(2000, 2, 29), "Bicycle service", 48.50, "Travel", "Sample Bank", "debit"),
            (date(2000, 3, 1), "Adjustment", 10.00, "Travel", "Sample Bank", "credit"),
        ]


def test_label_from_profile(tmp_path):
    (tmp_path / "user_profile.yaml").write_text("family:\n  spouse:\n    name: Sam Example\n")
    assert it._spouse_label(str(tmp_path)) == "Sam"


def test_label_falls_back_when_profile_is_unusable(tmp_path):
    empty = tmp_path / "e"
    empty.mkdir()
    assert it._spouse_label(str(empty)) == "Partner"
    odd = tmp_path / "o"
    odd.mkdir()
    (odd / "user_profile.yaml").write_text("family:\n  spouse:\n    name: ''\n")
    assert it._spouse_label(str(odd)) == "Partner"


@pytest.mark.parametrize("mode", ["absent", "empty", "filled"])
def test_transaction_import_dispatch_and_categories(tmp_path, mode, capsys):
    empty = {"transaction_parsers": {}, "transaction_category_keywords": {}, "account_aliases": {}}
    filled = {
        "transaction_parsers": {"sample_": "chase", "ledger.": "chase"},
        "transaction_category_keywords": {"transportation": ["auto insurance", "sample insurance"]},
        "account_aliases": {"sample_": "sample_card"},
        "account_last4": {"sample_card": "0123"},
    }
    if mode != "absent":
        profile = {"private_overrides": filled if mode == "filled" else empty}
        (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    cfg = str(tmp_path)
    exports = tmp_path / "exports"
    exports.mkdir()
    ledger = f"{BANK_HEADER}\n02/03/2001,02/04/2001,Auto insurance,,Sale,-12.34,\n"
    (exports / "ledger.xls").write_text(ledger, encoding="utf-8")
    (exports / "sample_export.xls").write_text(
        "Transaction Date,Description,Amount\n04/05/2001,Sample Insurance,-23.45\n",
        encoding="utf-8",
    )
    if mode == "filled":
        for name in ("ledger.csv", "ledger.html", "unlisted.xls"):
            (exports / name).write_text(ledger, encoding="utf-8")
    txns = it.parse_all_files(exports, config_dir=cfg)
    expected = [("Auto insurance", 12.34, "XXXX")]
    if mode == "filled":
        expected.append(("Sample Insurance", 23.45, "0123"))
        skipped = ("ledger.csv", "ledger.html", "unlisted.xls")
    else:
        skipped = ("sample_export.xls",)
    assert [(t.description, t.amount, t.account_last4) for t in txns] == expected
    assert [line for line in capsys.readouterr().out.splitlines() if line.startswith("Skipped ")] == [
        f"Skipped {name}: set private_overrides.transaction_parsers" for name in skipped
    ]
    assert it.categorize("Auto insurance", "", config_dir=cfg) == "transportation"
    assert it.categorize("Sample Insurance", "", config_dir=cfg) == ("transportation" if mode == "filled" else "other")
    section = it.render_finance_section({}, {}, {}, txns)
    end = "2001-04-05" if mode == "filled" else "2001-02-03"
    assert f"> Imported {date.today()} from bank/card exports (2001-02-03 to {end})." in section


@pytest.mark.parametrize(("header", "row", "institution", "kind"), [
    (BANK_HEADER, "02/03/2001,02/04/2001,Sample purchase,,Sale,-12.34,", "BankA", "debit"),
    ('Sample metadata\nDate,Description,Debit,Credit,Category', '"Feb 03, 2001",Sample purchase,12.34,,', "BankB", "debit"),
    ("Date,Transaction,Name,Memo,Amount", "2001-02-03,DEBIT,Sample purchase,,-12.34", "BrokerA", "debit"),
    ("Date,Name,Type,Status,Currency,Amount,Fees,Total", "02/03/2001,Sample payment,General Payment,Completed,USD,12.34,0,12.34", "ProviderA", "credit"),
    ("Date,Time,Name,Type,Status,Currency,Amount,Fees,Total", "02/03/2001,10:20:30,Sample payment,General Payment,Completed,USD,12.34,0,12.34", "ProviderA", "credit"),
])
def test_inference_accepts_complete_csv_headers(tmp_path, header, row, institution, kind):
    (tmp_path / "sample.csv").write_text(f"{header}\n{row}\n", encoding="utf-8")
    assert [(t.institution, t.txn_type, t.amount) for t in it.parse_all_files(tmp_path, config_dir=str(tmp_path))] == [
        ({"BankA": "Chase", "BankB": "Citi", "BrokerA": "Fidelity", "ProviderA": "PayPal"}[institution], kind, 12.34),
    ]


@pytest.mark.parametrize(("header", "row", "institution"), [
    ("Date,Description,Amount", "02/03/2001,Sample purchase,12.34", "American Express"),
    ("Date,Description,Amount,Running Bal.", "02/03/2001,Sample purchase,-12.34,100", "Bank of America"),
    ("Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit",
     "2001-02-03,2001-02-04,0100,Sample purchase,Other,12.34,", "Capital One"),
    ("Trans. Date,Post Date,Description,Amount,Category",
     "02/03/2001,02/04/2001,Sample purchase,12.34,Other", "Discover"),
])
def test_other_shipped_column_mappings(tmp_path, header, row, institution):
    (tmp_path / "example.csv").write_text(f"{header}\n{row}\n", encoding="utf-8")
    [transaction] = it.parse_all_files(tmp_path, config_dir=str(tmp_path))
    assert (transaction.institution, transaction.description, transaction.amount, transaction.txn_type) == (
        institution, "Sample purchase", 12.34, "debit",
    )


@pytest.mark.parametrize(("header", "row"), [
    ("Transaction Date,Description,Type,Amount", "02/03/2001,Sample purchase,Sale,-12.34"),
    (f"{BANK_HEADER},Extra", "02/03/2001,02/04/2001,Sample purchase,,Sale,-12.34,,sample"),
    ("Date,Description,Debit,Credit", '"Feb 03, 2001",Sample purchase,12.34,'),
    ("Date,Transaction,Name,Amount", "2001-02-03,DEBIT,Sample purchase,-12.34"),
    ("Date,Name,Type,Status,Currency,Amount", "02/03/2001,Sample payment,General Payment,Completed,USD,12.34"),
])
def test_inference_skips_uncertain_csv_headers(tmp_path, capsys, header, row):
    (tmp_path / "sample.csv").write_text(f"{header}\n{row}\n", encoding="utf-8")
    assert it.parse_all_files(tmp_path, config_dir=str(tmp_path)) == []
    assert capsys.readouterr().out == "Skipped sample.csv: set private_overrides.transaction_parsers\n"


def test_html_import_uses_optional_format_addon(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    import sys

    path = tmp_path / "sample.html"
    path.write_text("<table><tr><td>Example</td></tr></table>", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "addon_transaction_parsers", None)
    assert it.parse_all_files(tmp_path, config_dir=str(tmp_path)) == []
    assert capsys.readouterr().out == "Skipped sample.html: set private_overrides.transaction_parsers\n"
    example = it.Txn(date(2000, 2, 29), "Library membership", 12.34, "", "XXXX", "Sample Bank", "Owner", "debit", "sample.html")
    monkeypatch.setitem(sys.modules, "addon_transaction_parsers", SimpleNamespace(
        PARSERS={"sample": lambda file, **_kwargs: [example] if file == path else []},
        detect=lambda sample: "sample" if "Example" in sample else None,
    ))
    assert it.parse_all_files(tmp_path, config_dir=str(tmp_path)) == [example]
    assert capsys.readouterr().out == "  Parsed sample.html: 1 rows\n"
