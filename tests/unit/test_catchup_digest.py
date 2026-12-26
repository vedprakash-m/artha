"""The digest is short, names every source and never hides what it leaves out."""
import json

from lib import catchup_digest


def _evidence(tmp_path, records):
    path = tmp_path / "evidence.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records) + "broken\n", encoding="utf-8")
    return path


def test_digest_lists_all_mail_and_counts_the_rest(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "open_items.md").write_text(
        "## Active\n\n- id: OI-007\n  source_domain: home\n  description: Check the fixture\n  priority: P1\n  status: open\n"
        "  deadline: 2027-01-02\n- id: OI-041\n  source_domain: home\n  description: Old one\n  priority: P2\n"
        "  status: done\n", encoding="utf-8")
    mails = [{"source": "outlook_email_personal", "subject": f"Mail {n}", "from": "a@example.invalid",
              "date_iso": f"2026-12-{n + 1:02d}", "body": f"start {n} " + "word " * 400} for n in range(20)]
    news = [{"source": "rss_feed", "subject": f"News {n}"} for n in range(60)]
    home = [{"source": "homeassistant", "entity_id": "sensor.temp", "state": "20"},
            {"source": "homeassistant", "entity_id": "binary_sensor.example_a", "state": "on"}]
    text = catchup_digest.build(_evidence(tmp_path, mails + news + home), tmp_path)
    assert all(f"| Mail {n}\n" in text and f"start {n} " in text for n in range(20))
    assert "- L1 | 2026-12-01 | a@example.invalid | Mail 0" in text and "[cut]" in text
    assert "rss_feed: 60 records, 35 not listed here" in text
    assert "homeassistant: 2 records, 1 not listed here" in text and "binary_sensor.example_a: on" in text
    assert "OI-007 | P1 | due 2027-01-02 | home | Check the fixture" in text and "Old one" not in text
    assert "Next free number: OI-042" in text and "unreadable: 1 records" in text
    assert len(text) < 20_000


def test_digest_without_open_items_or_records(tmp_path):
    path = tmp_path / "evidence.jsonl"
    path.write_text("", encoding="utf-8")
    assert "- none" in catchup_digest.build(path, tmp_path)


def test_many_mails_get_shorter_entries_never_fewer(tmp_path):
    mails = [{"source": "gmail", "subject": f"Mail {n}", "from": "a@example.invalid", "body": "word " * 400}
             for n in range(600)]
    text = catchup_digest.build(_evidence(tmp_path, mails), tmp_path)
    assert all(f"| Mail {n}\n" in text for n in range(600)) and len(text) < 150_000
