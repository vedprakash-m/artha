# pii-guard: ignore-file
"""Language fence, configured names, and identifier redactions."""
from pathlib import Path

import pytest

# Ensure scripts/ is importable (conftest.py handles this, but be explicit)
_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"

from pii_guard import scan, filter_text


@pytest.fixture
def sample_name(tmp_path, monkeypatch):
    import foundation
    import pii_guard

    (tmp_path / "user_profile.yaml").write_text(
        "pii_guard:\n"
        "  known_names: [Alex Example, Sam Example, '\u0420\u043e\u0431\u0438\u043d', '\u05d0\u05dc\u05db\u05e1']\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(foundation._config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pii_guard, "_CONFIGURED_NAME_RULES", None)


# ---------------------------------------------------------------------------
# §15.7 Tests
# ---------------------------------------------------------------------------

def test_non_latin_phone_number():
    """A non-Latin phone number is detected as PHONE PII."""
    found, types = scan("\u092b\u094b\u0928: \u0968\u0966\u0968\u096b\u096b\u096b\u0966\u0967\u0966\u0966")
    assert found is True, "Expected PII to be found in Devanagari phone string"
    assert "PHONE" in types, f"Expected PHONE in types, got: {types}"


def test_configured_name_detection(sample_name):
    """A configured sample name is detected as name PII."""
    found, types = scan("Alex Example")
    assert found is True, "Expected name PII to be found"
    assert types == {"KNOWN_NAME": 1}


def test_mixed_script_pii(sample_name):
    """Both a configured name and a phone written in another script are caught."""
    found, types = scan("Call Alex Example at \u0968\u0966\u0968\u096b\u096b\u096b\u0966\u0967\u0966\u0966")
    assert found is True
    assert "PHONE" in types
    assert "KNOWN_NAME" in types


def test_locality_keywords():
    """A generic locality followed by a token is flagged as potential address PII."""
    found, types = scan("\u092e\u094b\u0939\u0932\u094d\u0932\u093e \u0909\u0926\u093e\u0939\u0930\u0923")
    assert found is True
    assert "ADDR" in types


@pytest.mark.parametrize("label, delimiter, token", [
    ("dirección", ":", "Brisa"),
    ("الشارع", ":", "مثال"),
    ("街道", "：", "示例路"),
    ("улица", ":", "Примерная"),
    ("địa chỉ", ":", "Mẫu"),
])
def test_explicit_locality_fields_are_redacted(label, delimiter, token):
    filtered, findings = filter_text(f"{label}{delimiter} {token}\n")
    assert filtered == "[PII-FILTERED-ADDR]\n"
    assert findings["ADDR"] == 1
    assert "ADDR" not in scan(f"{label} {token}")[1]


@pytest.mark.parametrize("sample", [
    "\u092a\u093e\u0920", "\u0442\u0435\u043a\u0441\u0442", "\u0646\u0635",
    "\u6587\u5b57", "\ud55c\uae00", "\u05e4\u05e9\u05d5\u05d8", "\u03ba\u03b5\u03af\u03bc\u03b5\u03bd\u03bf",
    "\u0ba4\u0bae\u0bbf\u0bb4\u0bcd", "\U00010400",
], ids=["Devanagari", "Cyrillic", "Arabic", "Han", "Hangul", "Hebrew", "Greek", "Tamil", "Deseret"])
def test_language_fence_non_latin(sample):
    from action_executor import _pii_scan_params
    from lib.context_guard import ContextScrubber
    from pii_guard import SCRIPT_REVIEW, scan_action_payload, scan_document
    from pr_stage.personalizer import _has_cultural_specificity

    assert scan(sample) == (False, {SCRIPT_REVIEW: 1})
    assert scan_action_payload({"body": sample}) == []
    assert _pii_scan_params({"body": sample}, [])[0] is True
    assert ContextScrubber().scrub(sample).blocked is False
    assert scan_document(sample) == (False, {})
    context = {"cultural_keywords": ["heritage"]}
    assert _has_cultural_specificity(f"heritage {sample}", context)
    assert not _has_cultural_specificity(sample, context)


def test_language_fence_latin_unaffected():
    """English-only content is NOT flagged by the language fence."""
    found, types = scan("This is a perfectly normal English sentence with no PII.")
    assert found is False, f"English-only text must not trigger language fence: {types}"
    assert "PII_UNVERIFIED_SCRIPT" not in types, \
        f"PII_UNVERIFIED_SCRIPT must not fire for Latin-only text, got: {types}"
    from pr_stage.personalizer import _has_cultural_specificity

    latin = "heritage: caf\u00e9, nai\u0308ve \U0001f642."
    assert scan(latin) == (False, {})
    assert not _has_cultural_specificity(latin, {"cultural_keywords": ["heritage"]})


@pytest.fixture
def script_policy(tmp_path, monkeypatch):
    import foundation
    import pii_guard

    profile = tmp_path / "user_profile.yaml"
    monkeypatch.setitem(foundation._config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(pii_guard, "_CONFIGURED_NAME_RULES", None)
    monkeypatch.setattr(pii_guard, "_BLOCKED_SCRIPTS", ())
    return profile


def test_configured_script_blocks_even_when_advisory_script_appears_first(script_policy):
    from pii_guard import SCRIPT_REVIEW

    script_policy.write_text("pii_guard:\n  blocking_scripts: [Greek, Han]\n", encoding="utf-8")
    for sample in ("\u05e4\u05e9\u05d5\u05d8 \u03bb\u03ad\u03be\u03b7", "\u6587\u5b57"):
        assert scan(sample) == (True, {"PII_UNVERIFIED_SCRIPT": 1})
    for sample in ("\u05e4\u05e9\u05d5\u05d8", "\u092a\u093e\u0920"):
        assert scan(sample) == (False, {SCRIPT_REVIEW: 1})
    assert scan("\u00b5 \u0394 \u03a9 \u03c0") == (False, {})
    assert scan("\u03bb\u03ad\u03be\u03b7 SSN: 123-45-6789")[1]["SSN"] == 1


def test_configured_script_preserves_action_refusal_and_archive_warning(script_policy, monkeypatch):
    import subprocess
    import sys

    from action_executor import _pii_scan_params
    from lib import briefing_archive

    script_policy.write_text("pii_guard:\n  blocking_scripts: [Devanagari]\n", encoding="utf-8")
    sample = "\u092a\u093e\u0920"
    clean, findings = _pii_scan_params({"body": sample}, [])
    assert not clean and any("PII_UNVERIFIED_SCRIPT" in entry for entry in findings)

    run = subprocess.run
    encodings = []

    def run_with_profile(command, **kwargs):
        # Keep the real CLI in a child process; point that child at the synthetic profile.
        encodings.append((kwargs.get("encoding"), kwargs.get("env", {}).get("PYTHONIOENCODING")))
        program = (
            "import runpy, sys; from pathlib import Path; "
            "path, config, *args = sys.argv[1:]; sys.path.insert(0, str(Path(path).parent)); "
            "import foundation; foundation._config['CONFIG_DIR'] = Path(config); "
            "sys.argv = [path, *args]; runpy.run_path(path, run_name='__main__')"
        )
        return run([sys.executable, "-c", program, command[1], str(script_policy.parent), *command[2:]], **kwargs)

    events = []
    monkeypatch.setattr(subprocess, "run", run_with_profile)
    monkeypatch.setattr(briefing_archive, "_write_audit_event", lambda event, data: events.append((event, data)))
    briefing_archive._run_pii_warning(sample, "synthetic")
    assert encodings == [("utf-8", "utf-8")]
    [(event, data)] = events
    assert event == "briefing_pii_warning" and data["source"] == "synthetic"
    assert data["detail"].splitlines()[0] == "PII_FOUND:PII_UNVERIFIED_SCRIPT"


def test_scanner_cli_distinguishes_advisory_from_configured_refusal(script_policy, monkeypatch, capsys):
    import io
    import sys

    from pii_guard import do_filter, do_scan

    script_policy.write_text("pii_guard:\n  blocking_scripts: [Hebrew]\n", encoding="utf-8")
    for command in (do_scan, do_filter):
        monkeypatch.setattr(sys, "stdin", io.StringIO("\u6587\u5b57"))
        with pytest.raises(SystemExit) as advisory:
            command([])
        assert advisory.value.code == 0
        assert "PII_REVIEW:PII_SCRIPT_REVIEW" in capsys.readouterr().err
        monkeypatch.setattr(sys, "stdin", io.StringIO("\u05e4\u05e9\u05d5\u05d8"))
        with pytest.raises(SystemExit) as blocking:
            command([])
        assert blocking.value.code == 1
        assert "PII_FOUND:PII_UNVERIFIED_SCRIPT" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["Sam Example", "\u0420\u043e\u0431\u0438\u043d", "\u05d0\u05dc\u05db\u05e1"])
def test_generic_name_setting_redacts_any_configured_script(sample_name, name):
    filtered, types = filter_text(f"Contact: {name}")
    assert filtered == "Contact: [PII-FILTERED-NAME]"
    assert types["KNOWN_NAME"] == 1


def test_identifier_digits_in_context():
    """A generic ID label and non-Latin digits are detected as identifier PII."""
    found, types = scan("UID: \u0966\u0966\u0966\u0966 \u0966\u0966\u0966\u0966 \u0966\u0966\u0966\u0967")
    assert found is True, "Expected national ID PII in Devanagari digit string"
    assert "AADHAAR" in types, f"Expected identifier type for non-Latin digits, got: {types}"


# ---------------------------------------------------------------------------
# Additional robustness checks (§10.1 coverage declaration)
# ---------------------------------------------------------------------------

def test_filter_redacts_non_latin_phone():
    """filter_text() replaces a non-Latin phone with [PII-FILTERED-PHONE]."""
    filtered, types = filter_text("\u092b\u094b\u0928: \u0968\u0966\u0968\u096b\u096b\u096b\u0966\u0967\u0966\u0966")
    assert "PHONE" in types
    assert "[PII-FILTERED-PHONE]" in filtered
    assert "\u0968\u0966\u0968\u096b\u096b\u096b\u0966\u0967\u0966\u0966" not in filtered, "Raw non-Latin digits must be redacted"


def test_filter_redacts_known_name(sample_name):
    """filter_text() replaces a configured name with [PII-FILTERED-NAME]."""
    filtered, types = filter_text("Contact: Alex Example")
    assert "KNOWN_NAME" in types
    assert "[PII-FILTERED-NAME]" in filtered
    assert "Alex Example" not in filtered, "Known name must be redacted"
