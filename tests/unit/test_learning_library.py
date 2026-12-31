"""Learning library parsing, previews and guarded saves."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

import pytest


HEADER = "| ID | Kind | Title | By | Topic | Status |"
COPIES = "| Item | Form | Place | Got | Access | Checked |"
MODULES = "| Course | No | Module | Contains | Where |"


def library(items=(), copies=(), modules=()):
    return "\n".join(["---", "schema_version: \"1.0\"", "domain: learning_library",
                      "last_updated: 2031-04-01", "sensitivity: reference", "---",
                      "# Learning library", "", "## Items", "", HEADER, "|---|---|---|---|---|---|",
                      *items, "", "## Copies", "", COPIES, "|---|---|---|---|---|---|", *copies,
                      "", "## Modules", "", MODULES, "|---|---|---|---|---|", *modules, ""])


def item(id="LIB-1", kind="book", title="Seed Guide", author="A. Moss", topic="soil", status="-"):
    return f"| {id} | {kind} | {title} | {author} | {topic} | {status} |"


def copy(id="LIB-1", form="print", place="shelf", got="bought 2030-02", access="open", checked="2031-04-01"):
    return f"| {id} | {form} | {place} | {got} | {access} | {checked} |"


def module(id="LIB-2", no="3", name="Lab drainage", contains="1 notebook, 1 data", place="OneDrive: Courses/Soil/03"):
    return f"| {id} | {no} | {name} | {contains} | {place} |"


def cli(*args):
    from lib.learning_library import add_commands
    parser = argparse.ArgumentParser()
    add_commands(parser.add_subparsers(dest="command", required=True))
    ns = parser.parse_args(args)
    return ns.func(ns)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    from lib import learning_library as lib
    target = tmp_path / "learning_library.md"
    local = tmp_path / "local"
    monkeypatch.setattr(lib, "_target", lambda: target)
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    return target, local


@pytest.fixture
def real_cli(tmp_path, monkeypatch):
    import handoff
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "checkout"
    root.mkdir()
    shutil.copytree(source / "scripts", root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(source / "config", root / "config")
    (root / "templates" / "state").mkdir(parents=True)
    shutil.copyfile(source / "templates/state/learning_library.md", root / "templates/state/learning_library.md")
    (root / "state").mkdir()
    (root / "config/user_profile.yaml").write_text("backup:\n  state_files:\n    - name: learning\n      sensitive: false\n  config_files: []\n")
    (root / "state/learning.md").write_text("---\nschema_version: '1.0'\nlast_updated: 2026-12-30\nsensitivity: low\n---\n# Learning\n\n"
                                          "Fictional Learning content for isolated backup verification.\n" * 3)
    local = tmp_path / "local"
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    monkeypatch.setenv("ARTHA_STATE_BACKUP_DIR", str(tmp_path / "guard"))
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    env = {**os.environ, "ARTHA_LOCAL_DIR": str(local), "ARTHA_STATE_BACKUP_DIR": str(tmp_path / "guard"),
           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "PYTHONPATH": str(root / "scripts")}
    def run(*args):
        return script("learning_records.py", *args)
    def script(name, *args):
        return subprocess.run([sys.executable, str(root / "scripts" / name), *args],
                              cwd=root, env=env, capture_output=True, text=True, check=False)
    run.script = script
    run.env = env
    def seal():
        assert handoff.seal(root, owner_confirmed_sync=True).status == "sealed"
        assert handoff.verify(root, record=False).status == "verified"
    return root, local, run, seal


def test_parse_search_access_and_change_checks():
    from lib.learning_library import access_end, check_library, check_library_change, find, parse_library, _usable_copy

    text = library([item(), item("LIB-2", "course", "Soil Course", "B. Fern"), item("LIB-4", "portal", "Portal X", "-")],
                   [copy(access="lent"), copy(form="e-book", place="Kindle"), copy("LIB-2", "video", "Portal X", "subscription", "via LIB-4"),
                    copy("LIB-4", "web", "Portal X", "subscription", "until 2031-05-08")],
                   [module()])
    parsed = parse_library(text)
    assert len(parsed.items) == 3 and len(parsed.copies) == 4 and len(parsed.modules) == 1
    assert [row.form for row in parsed.copies if row.item == "LIB-1" and _usable_copy(row, parsed, date(2031, 4, 1), set())] == ["e-book"]
    assert access_end("LIB-2", parsed, date(2031, 4, 1)) == date(2031, 5, 8)
    assert not any(_usable_copy(row, parsed, date(2031, 5, 9), set()) for row in parsed.copies if row.item == "LIB-2")
    assert check_library(text) == []
    assert "matches only in part" in find(text, "drainage lab missing", page=1).output
    assert "total: 1" in find(text, "drainage labs", page=1).output
    assert "2031-04-01" in find(text, "drainage labs", page=1).output
    assert "2031-05-08" in find(text, "drainage labs", page=1).output
    assert not check_library_change(text, text.replace("lent", "open"))
    assert check_library_change(text, text.replace("lent", "nonsense"))
    assert check_library_change(text, text.replace(item(), ""))
    assert check_library_change(text, text.replace(copy(access="lent"), ""))
    assert check_library_change(text, text.replace(module(), ""))
    assert any("LIB-99" in e for e in check_library(text, ["LIB-99"]))


def test_preview_counts_privacy_repeat_and_save_revision(paths, capsys):
    from lib.learning_library import check_library
    target, local = paths
    old = library([item()])
    target.write_text(old)
    source = local.parent / "list.csv"
    source.write_text("title,author,price\nStatistics for Machine Learning,A. Moss,ignoreme\n"
                      "Statistics for Machine Learning,A. Moss,ignoreme\n"
                      "Secret@example.com,A. Moss,$4\n"
                      "Soil Course,B. Fern,not read\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2", "--kind", "course") == 0
    output = capsys.readouterr().out
    assert "new: 2" in output and "already known: 1" in output and "unclear: 1" in output
    assert "Secret@example.com" not in output and "ignoreme" not in output and "not read" not in output
    preview = next((local / "learning-library").glob("*.json"))
    assert preview.stat().st_mode & 0o777 == 0o600
    code = output.split("code: ", 1)[1].split()[0]
    source.write_text("changed\n")
    assert cli("add-list", "--save", code) == 0
    saved = target.read_text()
    assert "Statistics for Machine Learning" in saved and "Soil Course" in saved
    assert "Secret@example.com" not in saved and "ignoreme" not in saved
    assert not preview.exists() and check_library(saved) == []
    assert cli("add-list", "--save", code) == 2


def test_matching_authors_forms_and_finish_links(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    old = library([item()], [copy()])
    target.write_text(old)
    source = local.parent / "list.txt"
    source.write_text("Seed Guide\nSeed Guide\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1", "--kind", "book", "--form", "print") == 0
    assert "unclear: 2" in capsys.readouterr().out
    source = local.parent / "list.csv"
    source.write_text("title,author,form\nSeed Guide,A. Moss,e-book\nSeed Guide,B. Fern,print\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2", "--kind", "book", "--form", "e-book") == 0
    output = capsys.readouterr().out
    assert "another copy: 1" in output and "new: 1" in output
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert len(parse_library(target.read_text()).copies) == 3


def test_set_preserves_checked_and_refuses_pending(paths, monkeypatch, capsys):
    from lib import learning_library as lib
    target, _ = paths
    old = library([item()], [copy(access="lent"), copy(form="e-book", place="Kindle")])
    target.write_text(old)
    assert cli("set", "LIB-1", "--status", "reading: e-book ch. 6") == 0
    assert "2031-04-01" in target.read_text()
    assert cli("set", "LIB-1", "--form", "e-book", "--access", "lent") == 0
    assert "reading: e-book ch. 6" in target.read_text()
    monkeypatch.setattr(lib, "_pending", lambda: True)
    assert cli("set", "LIB-1", "--status", "paused") == 2
    assert "brief" in capsys.readouterr().out


def test_counts_and_missing_library(paths, capsys):
    from lib.learning_library import count
    target, _ = paths
    items = [item(f"LIB-{n}", title=f"Book {n}", status="stopped" if n == 23 else "reference" if n == 24 else "-")
             for n in range(1, 27)]
    copies = [copy(f"LIB-{n}") for n in range(1, 27)]
    text = library(items, copies)
    learning = "## Recent Learning Activity\n- 2031-04-01 | LIB-1 ch. 4 | finished | me\n- 2031-04-02 | LIB-10 | finished | me\n- 2031-04-03 | LIB-2 | finished | me\n- unknown | LIB-3 | finished | me\n"
    result = count(text, learning=learning, year=2031)
    assert (result.owned, result.bought, result.unfinished, result.finished) == (26, 26, 23, 2)
    assert "no items in the library" in count("").output
    assert cli("find", "anything") == 0
    assert "no items in the library" in capsys.readouterr().out


def test_save_refusals_wrong_code_revision_handoff_and_size(paths, monkeypatch, capsys):
    from lib import learning_library as lib
    target, local = paths
    old = library()
    target.write_text(old)
    source = local.parent / "list.txt"
    source.write_text("A\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", "wrong") == 2
    target.write_text(old + "\n# note\n")
    assert cli("add-list", "--save", code) == 2
    assert "new preview" in capsys.readouterr().out
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    monkeypatch.setattr(lib, "_pending", lambda: True)
    assert cli("add-list", "--save", code) == 2
    monkeypatch.setattr(lib, "_pending", lambda: False)
    monkeypatch.setattr(lib, "MAX_BYTES", 100)
    assert cli("add-list", "--save", code) == 2


def test_unreadable_sections_and_rows_never_echo_text():
    from lib.learning_library import check_library, check_library_change, parse_library
    bad = library([item(), "| bad-secret | bad | bad | bad | bad | bad |"])
    assert "bad-secret" not in " ".join(check_library(bad))
    assert len(parse_library(bad).items) == 1
    assert not check_library_change(bad, bad + "\n# unrelated\n")
    assert any("unreadable" in e for e in check_library(bad))
    assert parse_library("# nothing").errors == []


def test_folder_off_paths_and_counts(tmp_path, monkeypatch, capsys):
    from lib import learning_library as lib
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", False)
    assert cli("add-list", "--folder", "Courses") == 2
    assert "folder commands are off" in capsys.readouterr().out
    assert cli("find", "--files", "LIB-2/3") == 2
    assert "folder commands are off" in capsys.readouterr().out
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    root = tmp_path / "OneDrive"
    root.mkdir()
    course = root / "Courses" / "Soil"
    course.mkdir(parents=True)
    folder = course / "03 Lab drainage"
    folder.mkdir()
    (folder / "one.ipynb").write_text("fiction")
    (folder / "two.mp4").write_text("fiction")
    (folder / "link").symlink_to(tmp_path)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    result = lib.folder_rows("Courses/Soil")
    assert len(result.modules) == 1 and "1 notebook" in result.modules[0].contains
    assert "1 video" in result.modules[0].contains
    assert len(lib.folder_files("Courses/Soil/03 Lab drainage")) == 2
    for bad in ("../outside", "/outside", "C:\\outside"):
        with pytest.raises(ValueError, match="unsafe folder"):
            lib.folder_rows(bad)


def test_scale_size_search_and_preview(paths, capsys):
    from lib.learning_library import check_library, find, parse_library
    target, local = paths
    items = [item(f"LIB-{n}", "course" if n <= 5000 else "book", f"Title {n}", "Author") for n in range(1, 5001)]
    copies = [copy(f"LIB-{n}", "video" if n <= 5000 else "print", f"Place {n}") for n in range(1, 7501)]
    copies = [copy(f"LIB-{(n % 5000) + 1}", "video" if n < 5000 else "print", f"Place {n}") for n in range(7500)]
    modules = [module(f"LIB-{n}", str(n), f"Module {n}", "1 notebook", f"OneDrive: Courses/{n}") for n in range(1, 5001)]
    text = library(items, copies, modules)
    assert len(text.encode()) < 2.5 * 1024 * 1024
    start = time.monotonic()
    assert find(text, "Module 4999").items_total + find(text, "Module 4999").modules_total >= 1
    assert time.monotonic() - start < 10
    assert check_library(text) == []
    assert len(parse_library(text).items) == 5000


def test_five_hundred_rows_count_add_up_repeat_and_preserve_exact_bytes(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    old = library()
    target.write_text(old)
    source = local.parent / "list.csv"
    rows = ["title,author,unused"]
    rows.extend(f"Title {n},A. Moss,private-{n}" for n in range(490))
    rows.extend(f"bad{n}@example.com,A. Moss,private-{n}" for n in range(10))
    source.write_text("\n".join(rows) + "\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "new: 490" in output and "unclear: 10" in output and "private" not in output
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    saved = target.read_text()
    assert len(parse_library(saved).items) == 490 and "private" not in saved
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "already known: 490" in output and "unclear: 10" in output
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert target.read_text() == saved


def test_earlier_finish_link_count_reading_goal_and_split(paths, capsys):
    from lib.learning_library import check_library_change, count
    target, local = paths
    old = library([item()], [copy()])
    target.write_text(old)
    learning = local.parent / "learning.md"
    learning.write_text("## Recent Learning Activity\n- 2031-03-01 | Soil Guide | finished | me\n"
                        "- 2031-04-01 | LIB-1 | finished | me\n- 2031-04-02 | LIB-1 | finished | me\n")
    source = local.parent / "list.csv"
    source.write_text("title,author\nSoil Guide,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    assert "LIB-2 -> result line 2" in capsys.readouterr().out
    assert count(old, since="2031-04-01", learning=learning.read_text()).finished == 1
    assert count(old, since="2031-04-02", learning=learning.read_text()).finished == 0
    split = library([item(), item("LIB-2", title="Seed Guide", author="B. Fern")],
                    [copy("LIB-2")])
    assert check_library_change(old, split) == []


def test_folder_refresh_and_multiple_folders(tmp_path, monkeypatch, capsys):
    from lib import learning_library as lib
    root = tmp_path / "OneDrive"
    root.mkdir()
    first = root / "Courses" / "Soil"
    second = root / "Archive" / "Soil"
    (first / "01 Intro").mkdir(parents=True)
    (second / "02 Lab").mkdir(parents=True)
    (first / "01 Intro" / "one.pdf").write_text("fiction")
    (second / "02 Lab" / "two.ipynb").write_text("fiction")
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    monkeypatch.setattr(lib, "_read", lambda: "")
    preview = lib.folder_rows(["Courses/Soil", "Archive/Soil"])
    assert len(preview.modules) == 2
    assert sum(row.section == "Items" for row in preview.rows) == 1
    assert sum(row.section == "Copies" for row in preview.rows) == 2
    old = library([item("LIB-1", "course", "Soil", "-")],
                  [copy("LIB-1", "files", "OneDrive: Courses/Soil", "unknown", "unknown", "-")],
                  [module("LIB-1", "1", "Intro", "1 document", "OneDrive: Courses/Soil/01 Intro"),
                   module("LIB-1", "3", "Gone", "-", "OneDrive: Courses/Soil/03 Gone")])
    monkeypatch.setattr(lib, "_read", lambda: old)
    preview = lib.folder_rows("Courses/Soil")
    assert any("missing module: LIB-1/3" in problem for _, problem in preview.problems)
    (first / "01 Intro").rename(first / "01 Moved")
    preview = lib.folder_rows("Courses/Soil")
    assert any("missing module: LIB-1/1" in problem for _, problem in preview.problems)
    assert [row.values[1] for row in preview.rows if row.section == "Modules"] == ["4"]
    (first / "link").symlink_to(second, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe folder"):
        lib.folder_rows("Courses/Soil/link")


def test_pasted_private_copy_deleted_and_external_list_kept(paths, capsys):
    from lib.learning_library import _private
    target, local = paths
    target.write_text(library())
    pasted = _private() / "pasted.txt"
    pasted.write_text("A title\n")
    assert cli("add-list", "--file", str(pasted), "--columns", "title=1") == 0
    output = capsys.readouterr().out
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert not pasted.exists()
    source = local.parent / "mine.txt"
    source.write_text("Another title\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    output = capsys.readouterr().out
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert source.exists()


def test_import_identity_keeps_order_punctuation_and_plural(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    items = [item(f"LIB-{n}", title=title, author=author) for n, (title, author) in enumerate([
        ("C++", "A. Road"), ("C#", "A. Road"), ("War and Peace", "A. Road"),
        ("3.1", "A. Road"), ("Café  Guide", "Á. Moss"), ("Seed Guide", "A. Road"),
    ], 1)]
    target.write_text(library(items))
    source = local.parent / "list.csv"
    source.write_text("title,author\nC,A. Road\nC++,A. Roads\nPeace and War,A. Road\n1.3,A. Road\n"
                      "cafe guide,Á. Moss\nSeed Guide,A. Road\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "new: 4" in output and "unclear: 0" in output and "already known: 2" in output
    assert not parse_library(target.read_text()).errors
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0


def test_different_titles_are_new_without_merging(paths, capsys):
    target, local = paths
    target.write_text(library([item(title="Seed Guide")]))
    source = local.parent / "list.csv"
    source.write_text("title,author\nSeed Guides,A. Moss\nSeed  Guide,A. Moss\nSeed Guide,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "new: 1" in output and "unclear: 0" in output and "already known: 2" in output
    assert "titles: Seed Guides" in output


def test_only_bare_id_or_exact_item_title_counts_as_finish():
    from lib.learning_library import count
    text = library([item()], [copy()])
    prefixes = ["LIB-1", "LIB-1 Seed Guide", "LIB-1: ch. 4", "LIB-1, ch. 4", "LIB-1 (chapter 4)",
                "LIB-1 section 2", "LIB-1 lab 2", "LIB-10", "LIB-1 Seed Guide, ch. 4"]
    for prefix in prefixes:
        learning = f"## Recent Learning Activity\n- 2031-04-01 | {prefix} | finished | me\n"
        assert count(text, year=2031, learning=learning).finished == (1 if prefix in prefixes[:2] else 0)


def test_duplicate_aliases_map_finishes_and_purchases_to_target():
    from lib.learning_library import count
    text = library([item(), item("LIB-2", title="Seed Guide, duplicate", status="same as LIB-1")],
                   [copy(), copy("LIB-2", "e-book", "Kindle")])
    learning = "## Recent Learning Activity\n- 2031-04-01 | LIB-2 | finished | me\n"
    result = count(text, year=2031, learning=learning)
    assert (result.owned, result.bought, result.unfinished, result.finished) == (1, 1, 0, 1)
    assert "bought: 1" in result.output


def test_owned_excludes_portals_and_loan_only_and_reading_counts_books():
    from lib.learning_library import count
    text = library([item(), item("LIB-2", "course", "Course"), item("LIB-3", "portal", "Portal"),
                    item("LIB-4", title="Loan"), item("LIB-5", title="Gift")],
                   [copy(), copy("LIB-2", got="subscription"), copy("LIB-3", got="subscription"),
                    copy("LIB-4", got="borrowed"), copy("LIB-5", got="gift")])
    learning = ("## Recent Learning Activity\n- 2031-04-01 | LIB-2 | finished | me\n"
                "- 2031-04-02 | LIB-5 | finished | me\n")
    result = count(text, year=2031, learning=learning)
    assert (result.owned, result.bought, result.unfinished, result.finished) == (2, 1, 1, 1)
    assert "borrowed: 1" in result.output and "gift: 1" in result.output and "subscription: 1" in result.output
    assert "courses finished: 1" in result.output


def test_crlf_library_set_and_preview_save_keep_exact_bytes(paths, capsys):
    target, local = paths
    old = library([item()], [copy()]).replace("\n", "\r\n")
    target.write_bytes(old.encode())
    assert cli("set", "LIB-1", "--status", "paused") == 0
    saved = target.read_bytes()
    assert b"\n" not in saved.replace(b"\r\n", b"")
    assert old.replace("| - |", "| paused |").encode().replace(b"2031-04-01\r\nsensitivity", date.today().isoformat().encode() + b"\r\nsensitivity") == saved
    source = local.parent / "list.csv"
    source.write_text("title,author\nNew,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    saved = target.read_bytes()
    assert b"\n" not in saved.replace(b"\r\n", b"") and b"New" in saved


def test_change_counts_faults_and_refuses_fewer_faulty_rows():
    from lib.learning_library import check_library_change
    old = library([item(), "| bad | kind | title | by | topic | - |",
                   "| bad2 | kind | title | by | topic | - |"])
    assert check_library_change(old, old.replace("| bad | kind | title | by | topic | - |", "")) == [
        "items: fewer rows"]
    assert not check_library_change(old, old + "\n# unrelated\n")
    assert check_library_change(old, old + "\n| bad3 | kind | title | by | topic | - |\n")
    lost = library([item()], [copy(place="private-place")])
    assert "private-place" not in " ".join(check_library_change(lost, library([item()])))


def test_change_checks_every_new_or_changed_cell_without_echoing_text(paths, capsys):
    from lib.learning_library import check_library_change
    target, local = paths
    old = library([item()], [copy()])
    for value in ("x@example.com", "/Users/example/private", r"C:\private\thing", "$42"):
        changed = old.replace("shelf", value)
        errors = check_library_change(old, changed)
        assert any("privacy" in error.lower() for error in errors)
        assert value not in " ".join(errors)
        assert not check_library_change(changed, changed + "\n# unrelated\n")
    target.write_text(old)
    source = local.parent / "list.csv"
    source.write_text("title,author\nNew,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2",
               "--form", "print", "--place", "/Users/example/private") == 0
    output = capsys.readouterr().out
    assert "unclear: 1" in output and "/Users/example/private" not in output


def test_confirming_open_updates_checked_in_one_row_replacement(paths):
    from lib.learning_library import parse_library
    target, _ = paths
    target.write_text(library([item()], [copy()]))
    assert cli("set", "LIB-1", "--form", "print", "--access", "open") == 0
    row = parse_library(target.read_text()).copies[0]
    assert row.access == "open" and row.checked == date.today().isoformat()
    assert cli("set", "LIB-1", "--form", "print", "--access", "open") == 0
    assert parse_library(target.read_text()).copies[0] == row


def test_access_end_ignores_expired_and_ended_portal_copies():
    from lib.learning_library import access_end
    text = library([item("LIB-1", "course", "Course"), item("LIB-2", "portal", "Portal")],
                   [copy("LIB-1", "video", "Portal", "subscription", "via LIB-2"),
                    copy("LIB-1", "files", "drive", "bought", "until 2031-05-08"),
                    copy("LIB-2", "web", "Portal", "subscription", "ended")])
    assert access_end("LIB-1", text, date(2031, 4, 1)) == date(2031, 5, 8)
    assert access_end("LIB-1", text, date(2031, 5, 9)) == date(2031, 5, 8)


def test_folder_module_numbers_follow_identity_not_display_number(tmp_path, monkeypatch):
    from lib import learning_library as lib
    root = tmp_path / "OneDrive"
    course = root / "Courses" / "Soil"
    (course / "01 Intro").mkdir(parents=True)
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    old = library([item("LIB-1", "course", "Soil", "-")],
                  [copy("LIB-1", "files", "OneDrive: Courses/Soil", "unknown", "unknown", "-")],
                  [module("LIB-1", "7", "Intro", "-", "OneDrive: Courses/Soil/01 Intro")])
    monkeypatch.setattr(lib, "_read", lambda: old)
    (course / "01 Intro" / "one.pdf").write_text("fiction")
    (course / "02 New").mkdir()
    preview = lib.folder_rows("Courses/Soil")
    assert [(row.values[1], row.values[2]) for row in preview.rows if row.section == "Modules"] == [
        ("7", "Intro"), ("8", "New")]


def test_plain_list_keeps_commas_and_default_csv_uses_first_column(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list"
    source.write_text("War, and Peace\nC++, C\nPlain\n")
    assert cli("add-list", "--file", str(source)) == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert "War, and Peace" in target.read_text() and "C++, C" in target.read_text()
    source = local.parent / "list.csv"
    source.write_text("title,author\nNew,A. Moss\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "These lines have 2 parts" in capsys.readouterr().out
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    assert "new: 1" in capsys.readouterr().out


@pytest.mark.parametrize("separator", ["\t", " | ", " - ", " \u2013 ", " \u2014 ", ";", ","])
def test_common_separator_without_columns_refuses_before_preview(paths, capsys, separator):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("\n".join(f"Title {n}{separator}Author {n}" for n in range(5)))
    assert cli("add-list", "--file", str(source)) == 2
    assert capsys.readouterr().out == ("refused: These lines have 2 parts. Say which is the title and which the author, "
                                       "for example --columns title=1,author=2. For one title per line, use "
                                       "--columns title=1.\n")
    assert not (local / "learning-library").exists()
    assert target.read_text() == library()


def test_separator_threshold_counts_any_parts_in_eighty_percent(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("A, B\nC, D\nE, F\nG, H\nPlain\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "2 parts" in capsys.readouterr().out
    source.write_text("A, B\nC, D\nE, F\nPlain\nOther\n")
    assert cli("add-list", "--file", str(source)) == 0
    assert "new: 5" in capsys.readouterr().out
    source.write_text("A, B, C\nD, E\nG, H\nI, J\nK, L\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "2 parts" in capsys.readouterr().out
    source.write_text("A | B | C\nD | E | F\nG | H | I\nJ | K | L\nPlain\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "3 parts" in capsys.readouterr().out
    source.write_text("A \u2013 B\nC \u2013 D \u2013 E\nF \u2013 G\nH \u2013 I \u2013 J\nPlain\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "2 parts" in capsys.readouterr().out
    source.write_text("A \u2014 B\nC \u2014 D \u2014 E\nF \u2014 G\nPlain\nOther\n")
    assert cli("add-list", "--file", str(source)) == 0
    assert "new: 5" in capsys.readouterr().out


@pytest.mark.parametrize("separator", [" | ", ";", " - ", " \u2013 ", " \u2014 "])
def test_named_author_splits_pipe_semicolon_and_dash(paths, capsys, separator):
    from lib.learning_library import parse_library
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text(f"Title{separator}A. Moss\nOther{separator}B. Fern\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert [(row.title, row.by) for row in parse_library(target.read_text()).items] == [
        ("Title", "A. Moss"), ("Other", "B. Fern")]


def test_explicit_title_one_keeps_txt_separator_whole_but_tabs_split(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("A | B\nC | D\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert [row.title for row in parse_library(target.read_text()).items] == ["A · B", "C · D"]
    source.write_text("First\tignored\nSecond\tignored\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert [row.title for row in parse_library(target.read_text()).items][-2:] == ["First\tignored", "Second\tignored"]


def test_really_open_catchup_refuses_library_save(paths, tmp_path, monkeypatch, capsys):
    import checkpoint
    import handoff
    target, local = paths
    target.write_text(library([item()], [copy()]))
    root = tmp_path / "install"
    (root / "state").mkdir(parents=True)
    monkeypatch.setattr(handoff, "_PROJECT_ROOT", root)
    run = {"schema": 2, "run_id": "synthetic", "host": "host", "started_utc": "2030-01-01T00:00:00Z",
           "local_date": "2030-01-01", "timezone": "UTC", "fetch_end_utc": "2030-01-01T00:00:00Z",
           "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {}, "warnings": []}
    checkpoint.open_run(run)
    handoff.mark_pending("synthetic", "host")
    assert handoff.active_pending()["run_id"] == "synthetic"
    assert cli("set", "LIB-1", "--status", "paused") == 2
    assert "other laptop" in capsys.readouterr().out
    assert target.read_text() == library([item()], [copy()])


def test_three_hundred_matches_page_totals_and_rows(paths, capsys):
    target, _ = paths
    target.write_text(library([item(f"LIB-{n}", title=f"Drainage {n}") for n in range(1, 301)]))
    for page, start, end in [(1, 1, 20), (2, 21, 40), (15, 281, 300)]:
        assert cli("find", "drainage", "--page", str(page)) == 0
        output = capsys.readouterr().out
        assert "items total: 300; modules total: 0" in output
        assert len([line for line in output.splitlines() if line.startswith("LIB-")]) == 20
        assert f"LIB-{start} |" in output and f"LIB-{end} |" in output


def test_folder_preview_saved_after_switch_enabled(paths, tmp_path, monkeypatch, capsys):
    from lib import learning_library as lib
    target, _ = paths
    target.write_text(library())
    root = tmp_path / "OneDrive"
    course = root / "Courses" / "Soil"
    (course / "01 Intro").mkdir(parents=True)
    (course / "01 Intro" / "one.pdf").write_text("fiction")
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    assert cli("add-list", "--folder", "Courses/Soil") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    parsed = lib.parse_library(target.read_text())
    assert [(row.id, row.title) for row in parsed.items] == [("LIB-1", "Soil")]
    assert [(row.no, row.module) for row in parsed.modules] == [("1", "Intro")]


def _timed(function):
    result = []
    def run():
        try:
            result.append(function())
        except BaseException as exc:
            result.append(exc)
    start = time.perf_counter()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive(), "operation exceeded 10 seconds"
    if isinstance(result[0], BaseException):
        raise result[0]
    return result[0], time.perf_counter() - start


def test_count_linear_for_five_thousand_items_and_fifteen_hundred_results():
    from lib.learning_library import count
    items = [item(f"LIB-{n}", title=f"Book {n}") for n in range(1, 5001)]
    copies = [copy(f"LIB-{n % 5000 + 1}", "print" if n < 5000 else "e-book", f"Place {n}")
              for n in range(7500)]
    learning = "## Recent Learning Activity\n" + "".join(
        f"- 2031-04-01 | LIB-{n % 5000 + 1} Book {n % 5000 + 1} | finished | me\n" for n in range(1500))
    result, elapsed = _timed(lambda: count(library(items, copies), year=2031, learning=learning))
    print(f"count 5000/7500/1500: {elapsed:.3f}s")
    assert (result.owned, result.bought, result.finished) == (5000, 5000, 1500)
    assert elapsed < 10


def test_count_looks_up_membership_and_acquisition_once(monkeypatch):
    from lib import learning_library as lib
    text = library([item(), item("LIB-2", "book", "Gift"), item("LIB-3", "course", "Course")],
                   [copy(), copy("LIB-2", got="gift"), copy("LIB-3", got="subscription")])
    parsed = lib.parse_library(text)
    comparisons = splits = 0
    original = lib.Item.__eq__
    def equal(left, right):
        nonlocal comparisons
        comparisons += 1
        return original(left, right)
    class Got(str):
        def split(self, *args, **kwargs):
            nonlocal splits
            splits += 1
            return super().split(*args, **kwargs)
    monkeypatch.setattr(lib.Item, "__eq__", equal)
    monkeypatch.setattr(lib, "parse_library", lambda _: parsed)
    for row in parsed.copies:
        row.got = Got(row.got)
    result = lib.count(text, learning="")
    assert (result.owned, result.bought, result.unfinished, result.finished) == (2, 1, 3, 0)
    assert "books gift: 1" in result.output and "courses subscription: 1" in result.output
    assert comparisons == 0
    assert splits == 3


def test_count_keeps_duplicate_rows_and_distinct_purchase_ids():
    from lib.learning_library import count
    text = library([item(), item(), item(status="read before")], [copy(), copy()])
    result = count(text, learning="")
    assert (result.owned, result.bought, result.unfinished, result.finished) == (3, 1, 2, 1)
    assert "books owned: 3" in result.output and "books no finish recorded: 2" in result.output
    assert "books bought, no finish recorded: 2" in result.output


def test_add_list_five_hundred_new_against_five_thousand_uses_cheap_filter(paths, capsys):
    target, local = paths
    target.write_text(library([item(f"LIB-{n}", title=f"Catalog{n:04d}") for n in range(1, 5001)]))
    source = local.parent / "list.csv"
    source.write_text("title,author\n" + "".join(f"Fresh{n:04d},A. Moss\n" for n in range(500)))
    def preview():
        return cli("add-list", "--file", str(source), "--columns", "title=1,author=2")
    status, elapsed = _timed(preview)
    output = capsys.readouterr().out
    with capsys.disabled():
        print(f"add-list 500/5000: {elapsed:.3f}s")
    assert status == 0 and "new: 500" in output
    assert elapsed < 10
    code = output.split("code: ", 1)[1].split()[0]
    status, saved_elapsed = _timed(lambda: cli("add-list", "--save", code))
    with capsys.disabled():
        print(f"add-list save 500/5000: {saved_elapsed:.3f}s")
    assert status == 0 and elapsed + saved_elapsed < 10


def test_tab_in_txt_reads_only_selected_columns(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("ignored\ttitle\tauthor\nprivate@example.com\tGood title\tA. Moss\n$99\tOther title\tB. Fern\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=2,author=3") == 0
    output = capsys.readouterr().out
    assert "new: 2" in output and "private@example.com" not in output and "$99" not in output
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert [row.title for row in parse_library(target.read_text()).items] == ["Good title", "Other title"]
    assert "private@example.com" not in target.read_text() and "$99" not in target.read_text()


def test_finished_borrowed_only_book_counts_as_finished():
    from lib.learning_library import count
    text = library([item()], [copy(got="borrowed")])
    learning = "## Recent Learning Activity\n- 2031-04-01 | LIB-1 | finished | me\n"
    result = count(text, year=2031, learning=learning)
    assert (result.owned, result.bought, result.unfinished, result.finished) == (0, 0, 0, 1)
    assert "borrowed: 1" in result.output


def test_access_end_without_usable_copy_returns_latest_past_date():
    from lib.learning_library import access_end
    text = library([item("LIB-1", "course", "Course"), item("LIB-2", "portal", "Portal")],
                   [copy("LIB-1", "video", "Portal", "subscription", "via LIB-2"),
                    copy("LIB-1", "files", "drive", "bought", "until 2031-05-08"),
                    copy("LIB-2", "web", "Portal", "subscription", "until 2031-06-01")])
    assert access_end("LIB-1", text, date(2031, 7, 1)) == date(2031, 6, 1)
    assert access_end("LIB-1", text, date(2031, 5, 9)) == date(2031, 6, 1)


def test_set_row_without_trailing_pipe_works_cleanly(paths, capsys):
    from lib.learning_library import parse_library
    target, _ = paths
    old = library([item().removesuffix(" |")], [copy().removesuffix(" |")])
    target.write_text(old)
    assert cli("set", "LIB-1", "--status", "paused") == 0
    assert cli("set", "LIB-1", "--form", "print", "--access", "open") == 0
    parsed = parse_library(target.read_text())
    assert parsed.items[0].status == "paused" and parsed.copies[0].checked == date.today().isoformat()
    assert "Traceback" not in capsys.readouterr().out


def test_folder_refresh_full_relative_place_wins_over_duplicate_name(tmp_path, monkeypatch):
    from lib import learning_library as lib
    root = tmp_path / "OneDrive"
    new = root / "Courses" / "New"
    old = root / "Courses" / "Old"
    (new / "01 Intro").mkdir(parents=True)
    (old / "01 Intro").mkdir(parents=True)
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    state = library([item("LIB-1", "course", "New", "-")],
                    [copy("LIB-1", "files", "OneDrive: Courses/Old", "unknown", "unknown", "-")],
                    [module("LIB-1", "7", "Intro", "-", "OneDrive: Courses/Old/01 Intro")])
    monkeypatch.setattr(lib, "_read", lambda: state)
    preview = lib.folder_rows(["Courses/New", "Courses/Old"])
    assert [(row.values[1], row.values[4]) for row in preview.rows if row.section == "Modules"] == [
        ("8", "OneDrive: Courses/New/01 Intro")]


def test_damaged_tables_report_specific_faults_without_row_text():
    from lib.learning_library import check_library, parse_library
    text = library([item(kind="mystery"), item(title=""), item(status="mystery"),
                    "| BAD | book | secret | - | - | - |", "damaged-secret"],
                   [copy(id="BAD"), copy(form=""), copy(got="mystery"), copy(access="mystery"),
                    copy(checked="2031-99-99")],
                   [module(id="BAD"), module(no="0"), module(name="")])
    parsed = parse_library(text)
    assert not parsed.items and not parsed.copies and not parsed.modules
    errors = " ".join(check_library(text))
    for reason in ("unknown kind", "unknown status", "unreadable ID", "missing form", "unknown got",
                   "unknown access", "unreadable row"):
        assert reason in errors
    assert "secret" not in errors
    assert "unreadable Items header" in " ".join(check_library("## Items\nnot a header\n## Copies"))
    assert "unreadable Items header" in " ".join(check_library("## Items\n| Wrong |"))
    assert "duplicate Items section" in " ".join(check_library("## Items\n" + HEADER + "\n## Items\n" + HEADER))
    assert "unreadable Items header" in " ".join(check_library("## Items"))


def test_library_lookup_and_invalid_dates_are_safe():
    from lib.learning_library import parse_library
    parsed = parse_library(library([item()]))
    assert parsed["items"] == parsed.items and parsed["LIB-1"].id == "LIB-1" and parsed["LIB-2"] is None
    with pytest.raises(KeyError):
        parsed[3]
    assert parse_library(library([item()], [copy(checked="2031-02-30")])).errors


def test_duplicate_ids_links_and_loops_are_reported_without_places():
    from lib.learning_library import check_library
    text = library([item(), item(), item("LIB-2", status="same as LIB-3"), item("LIB-3", status="same as LIB-2"),
                    item("LIB-4", status="same as LIB-99")],
                   [copy(), copy(), copy("LIB-8"), copy("LIB-1", "e-book", "private-place", access="via LIB-99"),
                    copy("LIB-2", "video", "private-place", access="via LIB-3"),
                    copy("LIB-3", "video", "private-place", access="via LIB-2")],
                   [module("LIB-8"), module("LIB-8")])
    errors = check_library(text, {"R1": ["LIB-99"], "R2": "LIB-98"})
    assert sum("duplicate ID LIB-1" in error for error in errors) == 1
    assert any("duplicate copies row" in error for error in errors)
    assert any("duplicate modules row" in error for error in errors)
    assert any("access link is not a portal" in error for error in errors)
    assert any("access link loop" in error for error in errors)
    assert any("duplicate link loop" in error for error in errors)
    assert any("missing library link LIB-99" in error for error in errors)
    assert any("missing library link LIB-98" in error for error in errors)
    assert "private-place" not in " ".join(errors)


def test_real_save_refusals_keep_state_and_preview(paths, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library([item()], [copy()]))
    for args, reason in [(("LIB-99", "--status", "paused"), "item not found"),
                         (("LIB-1", "--status", "mystery"), "unknown status"),
                         (("LIB-1", "--status", "reading: x@example.com"), "private status"),
                         (("LIB-1", "--form", "audio", "--access", "open"), "copy not found"),
                         (("LIB-1", "--form", "print", "--access", "mystery"), "unknown access")]:
        assert cli("set", *args) == 2
        assert reason in capsys.readouterr().out
    def stale(old, token):
        target.write_text(old + "\n# changed\n")
        return lib._save(old.replace("| - |", "| paused |"), old, token)
    assert lib._guarded(stale) == 2
    assert "changed after its original read" in capsys.readouterr().out
    target.unlink()
    assert cli("set", "LIB-1", "--status", "paused") == 2
    assert capsys.readouterr().out == "no items in the library\n"


def test_real_cli_first_save_creates_missing_library_and_keeps_handoff_verified(real_cli):
    import handoff
    from lib.learning_library import parse_library
    root, local, run, seal = real_cli
    seal()
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    assert result.returncode == 0, result.stdout + result.stderr
    preview = next((local / "learning-library").glob("*.json"))
    assert json.loads(preview.read_text())["revision"] == "absent"
    code = result.stdout.split("code: ", 1)[1].split()[0]
    result = run("add-list", "--save", code)
    assert result.returncode == 0, result.stdout + result.stderr
    target = root / "state/learning_library.md"
    saved = target.read_bytes()
    assert b"## Items" in saved and b"## Copies" in saved and b"## Modules" in saved
    assert f"last_updated: {date.today()}".encode() in saved
    assert [row.title for row in parse_library(saved.decode()).items] == ["Seed Guide"]
    assert not preview.exists()
    assert handoff.verify(root, record=False).status == "verified"


def test_real_cli_file_appearing_between_preview_and_save_refuses(real_cli):
    root, local, run, seal = real_cli
    seal()
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    code = result.stdout.split("code: ", 1)[1].split()[0]
    target = root / "state/learning_library.md"
    target.write_bytes((root / "templates/state/learning_library.md").read_bytes())
    result = run("add-list", "--save", code)
    assert result.returncode == 2
    assert "library changed" in result.stdout and "new preview" in result.stdout
    assert target.read_bytes() == (root / "templates/state/learning_library.md").read_bytes()


def test_real_cli_pending_handoff_blocks_save_and_set_missing_message(real_cli):
    import checkpoint
    import handoff
    root, local, run, seal = real_cli
    seal()
    assert run("set", "LIB-1", "--status", "paused").stdout.strip() == "no items in the library"
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    code = result.stdout.split("code: ", 1)[1].split()[0]
    record = {"schema": 2, "run_id": "synthetic", "host": handoff.host_id(), "started_utc": "2030-01-01T00:00:00Z",
              "local_date": "2030-01-01", "timezone": "UTC", "fetch_end_utc": "2030-01-01T00:00:00Z",
              "start_digests": {}, "start_refs": {}, "writes": {}, "connectors": {}, "warnings": []}
    checkpoint.open_run(record)
    handoff.mark_pending("synthetic", handoff.host_id())
    result = run("add-list", "--save", code)
    assert result.returncode == 2
    assert "still marked open on this laptop" in result.stdout
    assert not (root / "state/learning_library.md").exists()


def test_real_cli_missing_template_refuses_preview_and_save(real_cli):
    root, local, run, seal = real_cli
    seal()
    (root / "templates/state/learning_library.md").unlink()
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    assert result.returncode == 2
    assert result.stdout.strip() == "refused: Learning library template is missing."
    assert not (local / "learning-library").exists()
    assert not (root / "state/learning_library.md").exists()


def test_real_cli_template_removed_after_preview_refuses_save(real_cli):
    root, local, run, seal = real_cli
    seal()
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    code = result.stdout.split("code: ", 1)[1].split()[0]
    (root / "templates/state/learning_library.md").unlink()
    result = run("add-list", "--save", code)
    assert result.returncode == 2
    assert result.stdout.strip() == "refused: Learning library template is missing."
    assert not (root / "state/learning_library.md").exists()


def test_real_cli_first_save_is_in_state_guard_and_backup(real_cli):
    import zipfile
    root, local, run, seal = real_cli
    seal()
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    code = result.stdout.split("code: ", 1)[1].split()[0]
    result = run("add-list", "--save", code)
    assert result.returncode == 0, result.stdout + result.stderr
    target = root / "state/learning_library.md"
    original = target.read_bytes()
    result = run.script("state_guard.py", "snapshot")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshots = sorted((root.parent / "guard").glob("????????T*Z"))
    assert snapshots and (snapshots[-1] / "learning_library.md").read_bytes() == original
    keygen = shutil.which("age-keygen")
    assert keygen
    generated = subprocess.run([keygen], capture_output=True, text=True, check=True)
    secret = next(line for line in generated.stdout.splitlines() if line.startswith("AGE-SECRET-KEY-"))
    public = next(line.split(": ", 1)[1] for line in generated.stderr.splitlines() if "Public key:" in line)
    run.env["ARTHA_AGE_KEY"] = secret
    profile = root / "config/user_profile.yaml"
    profile.write_text(profile.read_text() + f"encryption:\n  age_recipient: {public}\n")
    result = run.script("backup.py", "snapshot", "--tier", "daily")
    assert result.returncode == 0, result.stdout + result.stderr
    archive = next((root / "backups/daily").glob("*.zip"))
    with zipfile.ZipFile(archive) as handle:
        manifest = json.loads(handle.read("manifest.json"))
        assert "state/learning_library.md" in manifest["files"]


def test_gap7_matching_all_authors_and_missing_form(paths, capsys):
    target, local = paths
    target.write_text(library([item("LIB-1", "book", "Seed Guide", "B. Fern"),
                               item("LIB-2", "book", "Seed Guide", "A. Moss")], [copy("LIB-2")]))
    source = local.parent / "list.csv"
    source.write_text("title,author,form\nSeed Guide,A. Moss,print\nSeed Guide,Alice Moss,print\n"
                      "Seed Guide,Moss A.,print\nSeed Guide,X. Other,print\n"
                      "Another,-,print\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2,form=3") == 0
    output = capsys.readouterr().out
    assert "already known: 1" in output and "unclear: 2" in output and "new: 2" in output
    assert "same title as LIB-1 by another author" in output
    source.write_text("title,got\nBought,-\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,got=2", "--got", "bought") == 0
    assert "add --form" in capsys.readouterr().out


def test_gap8_csv_records_header_ranges_and_titles(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text('title,unused\n"Broken\nvalue",x\nGood,x\n')
    assert cli("add-list", "--file", str(source), "--columns", "title=1", "--header") == 0
    output = capsys.readouterr().out
    assert "3 records from 4 lines" in output and "lines 2 to 3" in output
    assert "Good" in output and "Broken" not in output
    source.write_text('title,unused\nGood,"unused\nvalue"\nNext,x\n')
    assert cli("add-list", "--file", str(source), "--columns", "title=1", "--header") == 0
    output = capsys.readouterr().out
    assert "3 records from 4 lines" in output and "lines 2 to 3" in output
    assert "Good" in output and "Next" in output
    source.write_text('title,unused\nGood,x\nNext,"never closes\nLast,x\n')
    assert cli("add-list", "--file", str(source), "--columns", "title=1", "--header") == 0
    output = capsys.readouterr().out
    assert "Good" in output and "Last" not in output and "lines 3 to 4" in output


def test_gap9_owned_counts_and_bought_unfinished():
    from lib.learning_library import count
    rows = [item("LIB-1"), item("LIB-2", "course", "Course"), item("LIB-3", title="Both"),
            item("LIB-4", title="Duplicate", status="same as LIB-1"), item("LIB-5", title="Gift"),
            item("LIB-6", title="Loan"), item("LIB-7", title="Sample")]
    copies = [copy(), copy("LIB-2", got="subscription"), copy("LIB-3"), copy("LIB-3", "e-book", "reader", "gift"),
              copy("LIB-4"), copy("LIB-5", got="gift"), copy("LIB-6", got="borrowed"), copy("LIB-7", got="sample")]
    output = count(library(rows, copies), learning="").output
    assert "books owned: 3" in output and "courses owned: 0" in output
    assert "books gift: 2" in output and "books borrowed: 1" in output
    assert "books sample: 1" in output and "courses subscription: 1" in output
    assert "books bought, no finish recorded: 2" in output
    assert "no items in the library" not in count(library([rows[1]], [copies[1]]), learning="").output


def test_gap10_run_together_search():
    from lib.learning_library import find
    text = library([item(f"LIB-{n}", title=title) for n, title in enumerate(
        ["Intro2RecommenderSystems", "AIForEveryone", "NLPSpecialization", "GPT4", "H2O"], 1)])
    for query in ("recommender systems", "AI for everyone", "NLP specialization", "GPT 4", "H2O"):
        assert "items total: 1" in find(text, query).output
    assert "No match" in find(text, "machinelearning").output


def test_gap11_gap12_title_author_topic_price_and_clash(paths, capsys):
    from lib.learning_library import check_library_change, parse_library
    target, _ = paths
    target.write_text(library([item(), item("LIB-2", title="Other")]))
    assert cli("set", "LIB-1", "--title", "The $100 Startup", "--by", "New Author", "--topic", "new") == 0
    row = parse_library(target.read_text()).items[0]
    assert (row.title, row.by, row.topic) == ("The $100 Startup", "New Author", "new")
    assert cli("set", "LIB-2", "--title", "The $100 Startup", "--by", "New Author") == 2
    assert "LIB-1" in capsys.readouterr().out
    assert cli("set", "LIB-1", "--title", "") == 2
    assert cli("set", "LIB-1", "--title", "bad|title") == 2
    old = target.read_text()
    assert any("privacy" in value for value in check_library_change(old, old.replace("new |", "$20 |")))


def test_gap14_step_resources_portal_date_and_duplicates():
    from lib.learning_library import find, step_resources
    rows = [item(), item("LIB-2", "course", "Course"), item("LIB-3", "portal", "Portal"),
            item("LIB-4", title="Duplicate", status="same as LIB-1")]
    copies = [copy(access="lent"), copy("LIB-2", "video", "Portal", "subscription", "via LIB-3", "-"),
              copy("LIB-3", "web", "Portal", "subscription", "open", "2031-04-02")]
    text = library(rows, copies)
    assert step_resources(["LIB-1"], text, date(2031, 4, 3)) == [("no open copy recorded: LIB-1 (lent)", False)]
    assert step_resources(["LIB-2"], text, date(2031, 4, 3)) == [("", True)]
    assert "last confirmed 2031-04-02" in find(text, "LIB-2").output
    assert step_resources(["LIB-4"], text, date(2031, 4, 3)) == [("no open copy recorded: LIB-4 (lent)", False)]
    assert step_resources(["LIB-4"], library(rows, [*copies, copy("LIB-4", "e-book", "reader")]),
                          date(2031, 4, 3)) == [("", True)]


def test_gap22_damaged_header_id_and_gap23_size_warning(paths, capsys, monkeypatch):
    from lib import learning_library as lib
    target, local = paths
    old = library([item(), "| LIB-7 | broken | secret | - | - | - |"])
    target.write_text(old.replace(HEADER, "| Wrong |"))
    source = local.parent / "list.txt"
    source.write_text("New\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 2
    assert "Items header" in capsys.readouterr().out
    damaged = old.replace(HEADER, "| Wrong |")
    assert any("Items header" in value for value in lib.check_library_change(damaged,
                    damaged.replace("## Copies", "| LIB-8 | book | New | - | - | - |\n## Copies")))
    assert not lib.check_library_change(old.replace(HEADER, "| Wrong |"), old)
    target.write_text(old)
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert "LIB-8" in target.read_text()
    monkeypatch.setattr(lib, "WARN_BYTES", 100)
    monkeypatch.setattr(lib, "MAX_BYTES", 5000)
    assert cli("set", "LIB-1", "--status", "paused") == 0
    assert "2 MiB" in capsys.readouterr().out


def test_gap24_exact_id_rows_and_access_reminder(paths, capsys):
    target, _ = paths
    target.write_text(library([item(), item("LIB-10", title="Other")], [copy(), copy("LIB-10")]))
    assert cli("find", "LIB-1") == 0
    output = capsys.readouterr().out
    assert item() in output and copy() in output and "LIB-10" not in output
    assert "Checked" in output and date.today().isoformat() in output


def test_gap1_creation_guard_and_existing_handoff(real_cli):
    from lib.learning_library import check_library_creation
    root, _, run, seal = real_cli
    seal()
    assert check_library_creation(root) is None
    (root / "state/learning.md").write_text("## Recent Learning Activity\n- unknown | LIB-4 | finished | me | Title\n")
    assert "A library existed before" in check_library_creation(root)
    source = root / "list.txt"
    source.write_text("Seed Guide\n")
    result = run("add-list", "--file", str(source), "--columns", "title=1")
    code = result.stdout.split("code: ", 1)[1].split()[0]
    result = run("add-list", "--save", code)
    assert result.returncode == 2 and "Nothing was created" in result.stdout
    assert not (root / "state/learning_library.md").exists()


def test_gap3_prints_complete_corrected_finish_after_save(paths, capsys):
    target, local = paths
    target.write_text(library())
    learning = local.parent / "learning.md"
    learning.write_text("## Recent Learning Activity\n- 2031-03-01 | Seed Guide | finished | me 2031-04-03 | Old note\n")
    source = local.parent / "list.txt"
    source.write_text("Seed Guide\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    preview = capsys.readouterr().out
    assert "result line 2" in preview
    code = preview.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert "- 2031-03-01 | LIB-1 | finished | me 2031-04-03 | Seed Guide Old note corrected" in capsys.readouterr().out


def test_gap7_many_missing_forms_are_named_once(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text("title,got\nOne,bought\nTwo,bought\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,got=2") == 0
    output = capsys.readouterr().out
    assert "unclear: 2" in output and "2 rows: add --form" in output
    assert output.count("add --form") == 1


def test_gap18_busy_and_unsafe_lock_refuse_nothing_written(paths, monkeypatch, capsys):
    from catchup_core.session_lock import SessionBusy
    target, _ = paths
    target.write_text(library([item()]))
    original = target.read_bytes()
    def busy(*args, **kwargs):
        raise SessionBusy("busy lock")
    monkeypatch.setattr("catchup_core.session_lock.session_lock", busy)
    assert cli("set", "LIB-1", "--status", "paused") == 2
    assert "nothing was written" in capsys.readouterr().out
    assert target.read_bytes() == original


def test_gap14_print_unknown_expired_and_unconfirmed():
    from lib.learning_library import item_index, step_resources
    text = library([item(), item("LIB-2", "course"), item("LIB-3", "portal"), item("LIB-4", "course")],
                   [copy(access="unknown"), copy("LIB-2", "video", "Portal", "subscription", "open", "-"),
                    copy("LIB-3", "web", "Portal", "subscription", "until 2030-01-01"),
                    copy("LIB-4", "video", "Portal", "subscription", "via LIB-3", "-")])
    assert item_index(text)["LIB-1"] == ("book", "Seed Guide", "A. Moss")
    assert step_resources("LIB-1, LIB-2", text, date(2031, 4, 1)) == [
        ("", True), ("access not confirmed: LIB-2", True)]
    assert step_resources({"x": "LIB-3, LIB-4, LIB-9"}, text, date(2031, 4, 1)) == [
        ("no open copy recorded: LIB-3 (expired)", False),
        ("no open copy recorded: LIB-4 (expired)", False), ("access not confirmed: LIB-9", True)]


def test_gap1_creation_existing_unverified_and_unreadable_learning(tmp_path):
    from lib.learning_library import check_library_creation
    root = tmp_path
    state = root / "state"
    state.mkdir()
    (state / "learning_library.md").write_text("exists")
    assert check_library_creation(root) is None
    (state / "learning_library.md").unlink()
    assert "nothing was written" in check_library_creation(root)
    (state / "learning.md").write_bytes(b"\xff")
    assert "Learning State File is unreadable" in check_library_creation(root)


def test_gap18_state_writer_outcomes_and_guard_errors(paths, monkeypatch, capsys):
    from lib import learning_library as lib, state_writer
    target, _ = paths
    target.write_text(library([item()]))
    old, token = state_writer.read_versioned(target)
    assert lib._save(old, old, token) == 0
    assert lib._save(old.replace("Seed Guide", "$20"), old, token) == 0
    assert lib._save(old.replace("Seed Guide", "private@example.com"), old, token) == 2
    monkeypatch.setattr(state_writer, "write", lambda *a, **k: state_writer.WriteResult(path=target, success=False, uncertain=True))
    assert lib._save(old.replace("Seed Guide", "New"), old, token) == 3
    monkeypatch.setattr(state_writer, "write", lambda *a, **k: state_writer.WriteResult(path=target, success=False))
    assert lib._save(old.replace("Seed Guide", "New"), old, token) == 2
    assert "library write refused" in capsys.readouterr().out


def test_gap8_plain_header_and_range(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("Header\nOne\nTwo\n")
    assert cli("add-list", "--file", str(source), "--header") == 0
    assert "new: 2" in capsys.readouterr().out
    source.write_text("title,unused\nOne,x\n\nTwo,x\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    assert "unreadable: 1" in capsys.readouterr().out


def test_library_guards_and_row_edge_cases(paths, monkeypatch, capsys):
    from lib import learning_library as lib, state_writer
    target, _ = paths
    old = library([item()], [copy()])
    target.write_text(old)
    parsed = lib.parse_library(old)
    with pytest.raises(ValueError, match="unreadable library row"):
        lib._replace(old, parsed.items[0], 20, "x")
    assert cli("set", "LIB-1", "--title", "private@example.com") == 2
    assert cli("set", "LIB-1", "--title", "New", "--status", "paused") == 2
    assert cli("set", "LIB-1", "--form", "print") == 2
    assert cli("set", "LIB-1", "--status", "paused", "--form", "print") == 2
    assert cli("find", "Seed", "--page", "0") == 2
    assert cli("add-list", "--file", str(target), "--folder", "bad") == 2
    calls = 0
    def pending():
        nonlocal calls
        calls += 1
        return calls > 1
    monkeypatch.setattr(lib, "_pending", pending)
    assert lib._guarded(lambda old, token: 0) == 2
    monkeypatch.setattr(lib, "_pending", lambda: False)
    monkeypatch.setattr(lib, "check_library_creation", lambda root: "guard reason")
    monkeypatch.setattr(lib, "_target", lambda: target.parent / "missing.md")
    assert lib._guarded(lambda old, token: 0, allow_absent=True) == 0
    def conflict(*args):
        raise state_writer.StateWriteConflict("handoff mismatch")
    monkeypatch.setattr(lib, "_target", lambda: target)
    monkeypatch.setattr(state_writer, "read_versioned", conflict)
    assert lib._guarded(lambda old, token: 0) == 2


def test_library_internal_folder_and_csv_edges(paths, monkeypatch):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text("title,unused\nOne,\"unused\nvalue\"\nTwo,x\n")
    assert lib._source(source, {"title": 0}, explicit=True)[0][1]["title"] == "One"
    source.write_text("title,unused\nOne,x\n")
    assert len(lib._source(source, {"title": 0}, explicit=True, header=True)) == 1
    assert lib._parts("", ",") == []
    assert lib._parts('"bad', ",") is None
    assert lib._separator([]) is None
    assert lib._separator(["one", "two"], common=False) is None
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: None)
    assert not lib._folder_place_exists("OneDrive: Courses")
    with pytest.raises(ValueError, match="OneDrive folder not found"):
        lib._folder_root("Courses")


def test_library_remaining_branch_guards(paths, monkeypatch, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library([item()]))
    root = local.parent / "isolated"
    (root / "scripts" / "lib").mkdir(parents=True)
    monkeypatch.setattr(lib, "__file__", str(root / "scripts/lib/learning_library.py"))
    with pytest.raises(ValueError, match="template is missing"):
        lib._template()
    monkeypatch.setattr(lib, "__file__", str(Path(__file__).resolve().parents[2] / "scripts/lib/learning_library.py"))
    parsed = lib.parse_library(library([item("LIB-1", "portal"), item("LIB-2", "portal")],
                                       [copy("LIB-1", access="via LIB-2"), copy("LIB-2", access="via LIB-1")]))
    assert lib._confirmed(parsed.copies[0], parsed, {"LIB-1"}) is None
    assert lib.step_resources("LIB-1", parsed, date(2031, 4, 1)) == [("access not confirmed: LIB-1", True)]
    assert lib.step_resources("LIB-1", library([item()], [copy(access="unknown")]), date(2031, 4, 1)) == [("", True)]
    assert lib.step_resources("LIB-1", library([item()], [copy(access="unknown", form="e-book")]), date(2031, 4, 1)) == [
        ("access not confirmed: LIB-1", True)]
    old = library([item()])
    assert lib.check_library_change(old, old + "\n# note\n") == []
    assert lib._append("# note", "Items", [("LIB-1", "book", "New", "-", "-", "-")]).startswith("# note\n\n## Items")
    assert "## Items" in lib._append("# note\n", "Items", [("LIB-1", "book", "New", "-", "-", "-")])
    source = local.parent / "list.csv"
    source.write_text("title,unused\n\n")
    assert not lib._source(source, {"title": 0}, explicit=True)
    source.write_text("title,unused\nOne,\"bad\n")
    assert lib._source(source, {"title": 0}, explicit=True)[0][2]


def test_library_existing_no_author_and_new_facts(paths, capsys):
    target, local = paths
    target.write_text(library([item(author="-")], [copy(access="open")]))
    source = local.parent / "list.csv"
    source.write_text("title,author,form,place,access\nSeed Guide,-,print,shelf,lent\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2,form=3,place=4,access=5") == 0
    assert "new facts not saved" in capsys.readouterr().out
    target.write_text(library([item(author="-")]))
    source.write_text("title,author\nSeed Guide,-\nSeed Guide,-\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    assert "unclear: 1" in capsys.readouterr().out


def test_library_guard_and_csv_branch_edges(paths, monkeypatch, capsys):
    from lib import learning_library as lib, state_writer
    target, local = paths
    root = local.parent / "canonical"
    (root / "state").mkdir(parents=True)
    (root / "scripts/lib").mkdir(parents=True)
    path = root / "state/learning_library.md"
    monkeypatch.setattr(lib, "__file__", str(root / "scripts/lib/learning_library.py"))
    monkeypatch.setattr(lib, "_target", lambda: path)
    monkeypatch.setattr(lib, "check_library_creation", lambda root: "guard reason")
    assert lib._guarded(lambda old, token: 0, allow_absent=True) == 2
    monkeypatch.setattr(lib, "check_library_creation", lambda root: None)
    assert lib._guarded(lambda old, token: 0 if not token.revision else 2, allow_absent=True) == 0
    def conflict(*args):
        raise state_writer.StateWriteConflict("State File created after its original read")
    monkeypatch.setattr(lib, "check_library_creation", conflict)
    assert lib._guarded(lambda old, token: 0, allow_absent=True) == 2
    def invalid(*args):
        raise ValueError("invalid")
    monkeypatch.setattr(lib, "check_library_creation", invalid)
    assert lib._guarded(lambda old, token: 0, allow_absent=True) == 2
    monkeypatch.setattr(lib, "__file__", str(Path(__file__).resolve().parents[2] / "scripts/lib/learning_library.py"))
    monkeypatch.setattr(lib, "_target", lambda: target)
    source = local.parent / "list.txt"
    source.write_text("Header\n\nOne\n")
    assert cli("add-list", "--file", str(source), "--header") == 0
    source.write_text("A;B\nC\n")
    rows = lib._source(source, {"title": 0, "by": 1}, explicit=True)
    assert len(rows) == 2 and rows[1][2]
    source.write_text("Title;Author\nA;B\n")
    assert len(lib._source(source, {"title": 0, "by": 1}, explicit=True, header=True)) == 1
    source.write_text("title,author\nA,B\n")
    assert len(lib._source(source, {"title": 0, "by": 1}, explicit=True)) == 1
    source.write_text("A - B\n")
    assert lib._source(source, {"title": 0, "by": 1}, explicit=True)[0][1]["by"] == "B"
    source.write_text("A | B\n")
    assert lib._source(source, {"title": 0, "by": 1}, explicit=True, header=True) == []


def test_library_remaining_save_and_import_branches(paths, monkeypatch, capsys):
    from lib import learning_library as lib, state_writer
    target, local = paths
    old = library([item()])
    target.write_text(old)
    _, token = state_writer.read_versioned(target)
    old = old.replace("2031-04-01", date.today().isoformat())
    assert lib._save(old.replace("2031-04-01", date.today().isoformat()), old, token) == 0
    assert lib._save(old.replace("last_updated: " + date.today().isoformat(), "last_updated: 2031-04-01"), old, token) == 0
    assert lib._store(lib.Preview()) is not None
    writer = state_writer.write_atomic
    monkeypatch.setattr(state_writer, "write_atomic", lambda *a, **k: state_writer.WriteResult(path=target, success=False))
    with pytest.raises(ValueError, match="private preview"):
        lib._store(lib.Preview())
    monkeypatch.setattr(state_writer, "write_atomic", writer)
    source = local.parent / "list.csv"
    source.write_text("title,author\n\"Bad\nrow\",A\n")
    assert lib._source(source, {"title": 0, "by": 1}, explicit=True)[0][2]
    source.write_text("title,author\nA,B\n")
    assert lib._source(source, {"title": 0, "by": 1}, explicit=True)[0][1]["by"] == "B"
    source.write_text("title,wrong\nA,B\n")
    assert len(lib._source(source, {"title": 0, "by": 1}, explicit=True)) == 2
    parsed = lib.parse_library(library([item("LIB-1", "course"), item("LIB-2", "portal")],
                                       [copy("LIB-1", access="via LIB-2")]))
    assert lib.step_resources("LIB-1", parsed, date(2031, 4, 1)) == [("access not confirmed: LIB-1", True)]
    preview = lib._classify(lib.parse_library(library()), [(1, {"title": "Course", "place": "Platform", "form": "video"}, False),
                                                           (2, {}, False)], {"kind": "course"})
    assert preview.rows[0].values[3] == "Platform" and preview.counts["unclear"] == 1
    assert lib._append("## Items", "Items", [("LIB-1", "book", "New", "-", "-", "-")]).endswith("\n")


def test_gap18_cleanup_failure_keeps_confirmed_save(paths, monkeypatch, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("New\n")
    assert cli("add-list", "--file", str(source)) == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    def cleanup(preview):
        raise OSError("cleanup failed")
    monkeypatch.setattr(lib, "_delete_preview", cleanup)
    assert cli("add-list", "--save", code) == 0
    assert "New" in target.read_text()
    output = capsys.readouterr().out
    assert "saved: library updated" in output and "cleanup failed" in output


def test_gap18_lock_release_failure_keeps_confirmed_save(paths, monkeypatch, capsys):
    from contextlib import contextmanager
    from catchup_core import session_lock
    target, _ = paths
    target.write_text(library([item()]))
    real_lock = session_lock.session_lock
    @contextmanager
    def lock(*args, **kwargs):
        if args[0].name.startswith("learning-library-"):
            with real_lock(*args, **kwargs):
                yield
            raise OSError("release failed")
        else:
            with real_lock(*args, **kwargs):
                yield
    monkeypatch.setattr("catchup_core.session_lock.session_lock", lock)
    assert cli("set", "LIB-1", "--status", "paused") == 0
    assert "paused" in target.read_text()
    output = capsys.readouterr().out
    assert "saved: library updated" in output and "release failed" in output


def test_gap12_title_price_is_allowed_only_in_item_title():
    from lib.learning_library import check_library_change
    old = library([item()], [copy()])
    assert not check_library_change(old, old.replace("Seed Guide", "The $100 Startup"))
    assert any("privacy" in value for value in check_library_change(old, old.replace("shelf", "$20")))


def test_gap23_size_warning_does_not_refuse(paths, monkeypatch, capsys):
    from lib import learning_library as lib
    target, _ = paths
    target.write_text(library([item()]))
    monkeypatch.setattr(lib, "WARN_BYTES", 100)
    assert cli("set", "LIB-1", "--status", "paused") == 0
    assert "warning: library passes 2 MiB" in capsys.readouterr().out


def test_fix1_in_run_allows_admitted_pending_marker(tmp_path, monkeypatch):
    import handoff
    from lib.learning_library import check_library_creation
    root = tmp_path
    (root / "state").mkdir()
    (root / "state/.handoff.json").write_text('{"files": {}}')
    monkeypatch.setattr(handoff, "verify", lambda *a, **k: handoff.HandoffResult("unverified", "pending", pending_run="run"))
    assert check_library_creation(root, in_run=True) is None
    (root / "state/.handoff.json").write_text('{"files": {"state/learning_library.md": "hash"}}')
    assert "A library existed before" in check_library_creation(root, in_run=True)


def test_fix2_oserror_after_write_started_is_uncertain(paths, monkeypatch, capsys):
    from lib import state_writer
    target, _ = paths
    target.write_text(library([item()]))
    def failed(*args, **kwargs):
        raise OSError("write failed")
    monkeypatch.setattr(state_writer, "write", failed)
    assert cli("set", "LIB-1", "--status", "paused") == 3
    assert "uncertain" in capsys.readouterr().out
    assert "nothing was written" not in capsys.readouterr().out


def test_fix3_finish_links_are_unique_and_still_standing(paths, capsys):
    target, local = paths
    target.write_text(library())
    learning = local.parent / "learning.md"
    learning.write_text("## Recent Learning Activity\n- 2031-03-01 | Seed Guide | finished | me | Old\n")
    source = local.parent / "list.csv"
    source.write_text("title,author\nSeed Guide,A. Moss\nSeed Guide,B. Fern\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "Artha asks which" in output and "LIB-1" in output and "LIB-2" in output
    assert "corrected" not in output
    source.write_text("title,author\nSeed Guide,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    learning.write_text("## Recent Learning Activity\n- 2031-03-01 | Seed Guide | disputed | me | Old\n")
    assert cli("add-list", "--save", code) == 0
    assert "corrected" not in capsys.readouterr().out


def test_fix4_extension_and_stray_quote_consumes_rest(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text('title,unused\nBad,"never closes\nGood,x\nNext,x\n')
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    output = capsys.readouterr().out
    assert "lines 2 to 4" in output and "Good" not in output and "Next" not in output
    assert "new: 0" in output and "unreadable: 1" in output
    source = local.parent / "list.txt"
    source.write_text("One\tTwo\nThree\tFour\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    assert "titles: One\tTwo; Three\tFour" in capsys.readouterr().out


def test_fix5_all_finished_numbers_share_date_filter():
    from lib.learning_library import count
    text = library([item(status="read before"), item("LIB-2", "course", status="read before"),
                    item("LIB-3", title="Dated"), item("LIB-4", "course", "Dated course")],
                   [copy(), copy("LIB-2"), copy("LIB-3"), copy("LIB-4")])
    learning = ("## Recent Learning Activity\n- 2031-04-01 | LIB-3 | finished | me\n"
                "- 2031-04-02 | LIB-4 | finished | me\n")
    output = count(text, year=2031, learning=learning).output
    assert "books finished: 1" in output and "courses finished: 1" in output
    assert "read before: 2" in output
    assert "courses finished: 0" in count(text, since="2031-04-02", learning=learning).output
    assert "courses finished: 2" in count(text, learning=learning).output


def test_fix6_search_matches_whole_words_or_split_parts():
    from lib.learning_library import find
    text = library([item(title="Smart"), item("LIB-2", title="Intro2RecommenderSystems")])
    assert "No match" in find(text, "art").output
    assert "items total: 1" in find(text, "smart").output
    assert "items total: 1" in find(text, "recommender systems").output


def test_fix7_clash_in_shared_save_check():
    from lib.learning_library import check_library_change
    old = library([item(), item("LIB-2", title="Other")])
    new = old.replace("Other", "Seed Guide")
    assert "same kind, title and author as LIB-1" in " ".join(check_library_change(old, new))
    assert not check_library_change(new, new.replace("soil | - |", "new | - |", 1))


def test_fix8_open_unconfirmed_is_usable_and_portal_newest():
    from lib.learning_library import find, step_resources
    text = library([item(), item("LIB-2", "course"), item("LIB-3", "portal")],
                   [copy(access="open", checked="-"), copy("LIB-2", "video", "Portal", access="via LIB-3"),
                    copy("LIB-3", "web", "Portal", access="open", checked="2031-04-01"),
                    copy("LIB-3", "web", "Other", access="until 2020-01-01", checked="2031-04-05"),
                    copy("LIB-3", "web", "Third", access="open", checked="2031-04-03")])
    assert step_resources("LIB-1", text, date(2031, 4, 4)) == [("access not confirmed: LIB-1", True)]
    assert "last confirmed 2031-04-03" in find(text, "LIB-2").output
    assert "2031-04-05" not in find(text, "LIB-2").output


def test_fix8_canonical_ids_computed_once_for_five_thousand(monkeypatch):
    import time
    from lib import learning_library as lib
    parsed = lib.parse_library(library([item(f"LIB-{n}", title=f"Book {n}") for n in range(1, 5001)],
                                       [copy(f"LIB-{n}") for n in range(1, 5001)]))
    original = lib._canonicals
    calls = 0
    def canonical(items):
        nonlocal calls
        calls += 1
        return original(items)
    monkeypatch.setattr(lib, "_canonicals", canonical)
    start = time.perf_counter()
    assert len(lib.step_resources([f"LIB-{n}" for n in range(1, 5001)], parsed, date(2031, 4, 1))) == 5000
    assert calls == 1
    assert time.perf_counter() - start < 0.5


def test_fix9_damaged_header_is_not_empty():
    from lib.learning_library import count, find
    text = library().replace(HEADER, "| Wrong |")
    assert "no items in the library" not in find(text, "anything").output
    assert "no items in the library" not in count(text, learning="").output
    assert "total incomplete" in find(text, "anything").output
    assert "Items header" in count(text, learning="").output


def test_fix10_missing_form_not_among_titles(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text("title,got\nBought,bought\nGood,unknown\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,got=2") == 0
    output = capsys.readouterr().out
    assert "titles: Good" in output and "Bought" not in output.split("titles:", 1)[1]
    source.write_text("title,got\nBought,bought\nAlso bought,bought\nGood,unknown\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,got=2") == 0
    output = capsys.readouterr().out
    assert "titles: Good" in output and "Bought" not in output.split("titles:", 1)[1]


def test_final_csv_multiline_unused_field_is_one_record(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text('title,notes\nSoil Book,"great start\nchapter two, very good\nrecommended"\nMaps,ok\n')
    assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
    output = capsys.readouterr().out
    assert "new: 2" in output and "unreadable: 0" in output
    assert "lines 2 to 4" in output and "titles: Soil Book; Maps" in output
    assert "chapter two" not in output and "recommended" not in output


def test_final_csv_unclosed_and_strict_error_consume_rest(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    for bad in ('Bad,"never closes\nGood,x\nNext,x\n', 'Bad,"quoted"x\nGood,x\nNext,x\n'):
        source.write_text("title,notes\nBefore,ok\n" + bad)
        assert cli("add-list", "--file", str(source), "--columns", "title=1") == 0
        output = capsys.readouterr().out
        assert "new: 1" in output and "unreadable: 1" in output
        assert "lines 3 to 5" in output and "titles: Before" in output
        assert "Good" not in output and "Next" not in output


def test_final_unreadable_learning_after_confirmed_save(paths, monkeypatch, capsys):
    target, local = paths
    target.write_text(library())
    learning = local.parent / "learning.md"
    learning.write_text("## Recent Learning Activity\n")
    source = local.parent / "list.txt"
    source.write_text("New\n")
    assert cli("add-list", "--file", str(source)) == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    original = Path.read_bytes
    def read(path):
        if path == learning:
            raise OSError("unreadable")
        return original(path)
    monkeypatch.setattr(Path, "read_bytes", read)
    assert cli("add-list", "--save", code) == 0
    assert "New" in target.read_text()
    output = capsys.readouterr().out
    assert "saved: library updated" in output
    assert "finish links could not be refreshed; run check" in output
    assert "nothing was written" not in output


def test_real_damaged_list_refusals_and_column_validation(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_bytes(b"\xff")
    assert cli("add-list", "--file", str(source)) == 2
    assert "unreadable list encoding" in capsys.readouterr().out
    source.write_bytes(b"a\0b")
    assert cli("add-list", "--file", str(source)) == 2
    assert "unreadable list encoding" in capsys.readouterr().out
    source.write_text("title,author\n\"broken\n\nGood,A. Moss\nShort\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "unreadable: 1" in output and "new: 0" in output and "broken" not in output
    assert "lines 2 to 5" in output and "Good" not in output
    for columns in ("title", "invalid=1", "author=1", "title=1,author=1"):
        assert cli("add-list", "--file", str(source), "--columns", columns) == 2
        capsys.readouterr()


def test_preview_refusals_and_private_file_safety(paths, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.txt"
    source.write_text("New\n")
    assert cli("add-list", "--file", str(source)) == 0
    code = capsys.readouterr().out.split("code: ", 1)[1].split()[0]
    preview = lib._preview_path(code)
    preview.chmod(0o644)
    assert cli("add-list", "--save", code) == 2
    assert "wrong preview code" in capsys.readouterr().out
    preview.chmod(0o600)
    source.unlink()
    target.write_text(library() + "\n# changed\n")
    assert cli("add-list", "--save", code) == 2
    assert "make a new preview" in capsys.readouterr().out
    assert lib._private_source(None) is None
    assert lib._private_source(local / "learning-library") is None
    assert lib._private_source(source) is None
    linked = lib._private() / "linked"
    linked.symlink_to(target)
    assert lib._private_source(linked) is None
    linked.unlink()
    preview.unlink()
    assert lib._load(code) is None
    assert lib._load("bad") is None


def test_preview_storage_failure_from_real_path_conflict(paths, capsys):
    target, local = paths
    target.write_text(library())
    local.mkdir()
    (local / "learning-library").write_text("not a directory")
    source = local.parent / "list.txt"
    source.write_text("New\n")
    assert cli("add-list", "--file", str(source)) == 2
    assert "refused:" in capsys.readouterr().out


def test_complete_list_and_damaged_library_keep_totals_incomplete(paths, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library([item(), item("LIB-2", title="Missing")]))
    source = local.parent / "list.csv"
    source.write_text("title,author\nSeed Guide,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2", "--complete") == 0
    assert "missing from complete list: LIB-2" in capsys.readouterr().out
    damaged = library([item(), "broken-secret"])
    assert "total incomplete" in lib.find(damaged, "Seed").output
    assert "total incomplete" in lib.count(damaged, learning="").output
    assert "broken-secret" not in lib.find(damaged, "Seed").output


def test_cli_refusals_and_missing_folder_views(paths, tmp_path, monkeypatch, capsys):
    from lib import learning_library as lib
    target, _ = paths
    target.write_text(library([item("LIB-1", "course", "Soil")], [], [module("LIB-1", "3")]))
    assert cli("find") == 2
    assert cli("find", "Seed", "--page", "0") == 2
    assert cli("count", "--since", "2031-99-99") == 2
    assert cli("set", "LIB-1") == 2
    assert cli("set", "LIB-1", "--status", "paused", "--form", "print") == 2
    assert cli("add-list") == 2
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: None)
    assert cli("find", "--files", "wrong") == 2
    assert cli("find", "--files", "LIB-1/4") == 2
    with pytest.raises(ValueError, match="OneDrive folder not found"):
        lib.folder_files("Courses")
    assert lib._folder_place_exists("relative") is False
    assert lib._folder_place_exists("OneDrive: Courses") is False
    assert lib._onedrive_root is not None
    capsys.readouterr()


def test_folder_types_many_and_module_refresh(tmp_path, monkeypatch):
    from lib import learning_library as lib
    root = tmp_path / "OneDrive"
    courses = root / "Courses"
    first = courses / "First"
    second = courses / "Second"
    (first / "01 Intro").mkdir(parents=True)
    (second / "02 Lab").mkdir(parents=True)
    for name in ("deck.pptx", "data.csv", "file.bin"):
        (first / "01 Intro" / name).write_text("fiction")
    (second / "02 Lab" / "video.mov").write_text("fiction")
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    monkeypatch.setattr(lib, "_read", lambda: "")
    preview = lib.folder_rows("Courses", many=True)
    assert preview.counts["new"] == 2 and len(preview.modules) == 2
    assert "1 slides" in preview.modules[0].contains and "1 data" in preview.modules[0].contains
    assert "1 file" in preview.modules[0].contains
    assert lib.folder_files("Courses/First/01 Intro") == ["data.csv", "deck.pptx", "file.bin"]
    assert lib._type("other.unknown") == "file"


def test_size_guard_and_row_loss_refuse_without_echoing_content():
    from lib import learning_library as lib
    old = library([item()], [copy()], [module("LIB-1")])
    assert any("section disappeared" in error for error in lib.check_library_change(old, old.split("## Copies")[0]))
    assert lib.check_library_change(old, old + "\n" + "x" * (2 * 1024 * 1024))
    assert "2 MiB" in " ".join(lib.check_library(old + "\n" + "x" * (2 * 1024 * 1024)))
    assert lib.check_library_change(old, old + "\n" + "x" * (3 * 1024 * 1024))


def test_access_cycles_aliases_and_open_copy_end():
    from lib import learning_library as lib
    text = library([item("LIB-1", "portal", "First"), item("LIB-2", "portal", "Second"),
                    item("LIB-3", status="same as LIB-1")],
                   [copy("LIB-1", access="via LIB-2"), copy("LIB-2", access="via LIB-1"),
                    copy("LIB-3", access="open")])
    assert lib.step_resources("LIB-99", text, date(2031, 4, 1)) == [("access not confirmed: LIB-99", True)]
    assert lib.step_resources("LIB-3", text, date(2031, 4, 1)) == [("", True)]
    assert lib.step_resources("LIB-1", text, date(2031, 4, 1)) == [("", True)]
    assert lib.access_end("LIB-1", text, date(2031, 4, 1)) is None
    assert lib.access_end("LIB-3", text, date(2031, 4, 1)) is None
    assert lib.access_end("LIB-1", library([item()], [copy(access="open"), copy(form="e-book", access="until 2031-05-01")]),
                           date(2031, 4, 1)) is None


def test_tokenless_import_is_new(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text("title,author\n++,A. Moss\n+,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    assert "new: 2" in capsys.readouterr().out


def test_soil_probe_notes_is_new_beside_soil_probe(paths, capsys):
    from lib.learning_library import parse_library
    target, local = paths
    target.write_text(library([item(title="Soil Probe")]))
    source = local.parent / "list.csv"
    source.write_text("title,author\nSoil Probe Notes,A. Moss\nSoil Probe,B. Fern\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2") == 0
    output = capsys.readouterr().out
    assert "new: 2" in output and "unclear: 0" in output
    code = output.split("code: ", 1)[1].split()[0]
    assert cli("add-list", "--save", code) == 0
    assert [row.title for row in parse_library(target.read_text()).items] == ["Soil Probe", "Soil Probe Notes", "Soil Probe"]


def test_find_ranks_all_words_then_extra_words_then_numeric_id():
    from lib.learning_library import find
    text = library([item("LIB-10", title="Drainage Labs"), item("LIB-2", title="Drainage Labs"),
                    item("LIB-3", title="Drainage Labs Notes"), item("LIB-4", title="Drainage"),
                    item("LIB-1", title="Labs")],
                   [], [module("LIB-10", "3", "Drainage Labs Notes"), module("LIB-2", "2", "Lab drainage"),
                        module("LIB-3", "1", "Drainage")])
    result = find(text, "drainage labs")
    assert [row.id for row in result.items] == ["LIB-2", "LIB-10", "LIB-3"]
    assert [(row.course, row.no) for row in result.modules] == [("LIB-2", "2"), ("LIB-3", "1"), ("LIB-10", "3")]
    assert result.partial is False


def test_find_matches_words_split_across_course_and_module_name_or_contents():
    from lib.learning_library import find
    text = library([item("LIB-1", "course", "Garden"), item("LIB-2", "course", "Unrelated")],
                   [], [module("LIB-1", "1", "Drainage"), module("LIB-1", "2", "Lab", "drainage notes"),
                        module("LIB-2", "1", "Drainage")])
    result = find(text, "garden drainage")
    assert result.partial is False
    assert [(row.course, row.no) for row in result.modules] == [("LIB-1", "1"), ("LIB-1", "2")]
    assert "Garden | Drainage" in result.output and "Garden | Lab | drainage notes" in result.output
    assert "matches only in part" not in result.output


def test_find_shows_twenty_items_and_twenty_modules_with_course_access(paths, capsys):
    target, _ = paths
    items = [item(f"LIB-{n}", "course", f"Drainage Labs {n}") for n in range(1, 301)]
    modules = [module(f"LIB-{n}", "3", "Lab drainage", place=f"OneDrive: Courses/{n}/03") for n in range(1, 301)]
    copies = [copy("LIB-1", "files", "OneDrive: Courses/1", checked="2031-04-01")]
    target.write_text(library(items, copies, modules))
    assert cli("find", "drainage labs") == 0
    output = capsys.readouterr().out
    assert "items total: 300; modules total: 300" in output
    assert len([line for line in output.splitlines() if line.startswith("LIB-") and "/" not in line.split(" | ", 1)[0]]) == 20
    assert len([line for line in output.splitlines() if line.startswith("LIB-") and "/" in line.split(" | ", 1)[0]]) == 20
    assert "LIB-1/3 | Drainage Labs 1 | Lab drainage | 1 notebook, 1 data | OneDrive: Courses/1/03" in output
    assert "last confirmed 2031-04-01" in output
    assert cli("find", "drainage labs", "--page", "2") == 0
    output = capsys.readouterr().out
    assert "LIB-21 |" in output and "LIB-21/3 |" in output


def test_find_missing_and_empty_library_prints_exact_sentence(paths, capsys):
    target, _ = paths
    sentence = "no items in the library (this does not mean you own nothing)"
    assert cli("find", "anything") == 0
    assert capsys.readouterr().out == sentence + "\n"
    target.write_text(library())
    assert cli("find", "anything") == 0
    assert capsys.readouterr().out == sentence + "\n"


def test_find_no_match_and_empty_query_lists_everything_paged(paths, capsys):
    from lib.learning_library import find
    target, _ = paths
    items = [item(f"LIB-{n}", "course", f"Course {n}") for n in range(1, 26)]
    modules = [module(f"LIB-{n}", "1", f"Module {n}") for n in range(1, 26)]
    target.write_text(library(items, [], modules))
    assert cli("find", "absent") == 0
    assert capsys.readouterr().out == ('No match for these words. The library holds 25 items and 25 modules: '
                                       'this is not an empty library. Try a title, author or topic, or list '
                                       'everything with: find ""\n')
    assert cli("find", "") == 0
    output = capsys.readouterr().out
    assert "items total: 25; modules total: 25" in output
    assert "LIB-1 |" in output and "LIB-20 |" in output and "LIB-21 |" not in output
    assert "LIB-1/1 |" in output and "LIB-20/1 |" in output and "LIB-21/1 |" not in output
    assert cli("find", "", "--page", "2") == 0
    output = capsys.readouterr().out
    assert "LIB-21 |" in output and "LIB-25 |" in output and "LIB-21/1 |" in output
    assert find(library(items, [], modules), "", 2).items_total == 25


def test_find_item_states_access_and_last_confirmation(paths, capsys):
    target, _ = paths
    items = [item(f"LIB-{n}", title=f"Probe {n}") for n in range(1, 7)]
    copies = [copy("LIB-1", got="bought 2030-02"), copy("LIB-2", got="gift"),
              copy("LIB-3", got="borrowed"), copy("LIB-4", got="subscription"),
              copy("LIB-5", got="sample"), copy("LIB-6", got="unknown", access="unknown", checked="-")]
    target.write_text(library(items, copies))
    assert cli("find", "probe") == 0
    output = capsys.readouterr().out
    for phrase in ("owned (bought)", "gift", "on loan", "subscription", "sample", "ownership not confirmed",
                   "access: open", "access: unknown", "last confirmed 2031-04-01", "last confirmed unknown"):
        assert phrase in output
    assert "ownership not confirmed" in next(line for line in output.splitlines() if line.startswith("LIB-6 |"))


def test_find_module_is_one_copyable_line_and_title_includes_modules(paths, capsys):
    target, _ = paths
    target.write_text(library([item("LIB-2", "course", "Soil Course", "B. Fern")],
                              [copy("LIB-2", "files", "OneDrive: Courses/Soil", "bought", "open", "2031-04-01")],
                              [module("LIB-2", "3", "Lab drainage", "1 notebook, 1 data", "OneDrive: Courses/Soil/03"),
                               module("LIB-2", "4", "Other exercise", "-", "OneDrive: Courses/Soil/04")]))
    assert cli("find", "Soil Course") == 0
    output = capsys.readouterr().out
    assert "items total: 1; modules total: 2" in output
    lines = [line for line in output.splitlines() if line.startswith("LIB-2/")]
    assert len(lines) == 2
    assert lines[0] == ("LIB-2/3 | Soil Course | Lab drainage | 1 notebook, 1 data | "
                         "OneDrive: Courses/Soil/03 | access: open | last confirmed 2031-04-01")
    assert all("last confirmed" in line for line in lines)
    assert not any(line.startswith("  ") for line in output.splitlines())


def test_invalid_resolved_list_values_and_new_copy(paths, capsys):
    target, local = paths
    target.write_text(library())
    source = local.parent / "list.csv"
    source.write_text("title,author,kind,got\nNew,A. Moss,mystery,bought\nOther,A. Moss,book,mystery\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2,kind=3,got=4") == 0
    assert "unclear: 2" in capsys.readouterr().out
    source.write_text("title,author\nNew,A. Moss\n")
    assert cli("add-list", "--file", str(source), "--columns", "title=1,author=2", "--form", "print") == 0
    assert "new: 1" in capsys.readouterr().out


def test_append_missing_sections_and_module_refresh_preserve_rows():
    from lib import learning_library as lib
    text = lib._append("# Learning", "Items", [["LIB-1", "book", "Title", "-", "-", "-"]])
    assert "## Items\n" in text and "LIB-1" in text
    text = lib._append(text, "Copies", [["LIB-1", "print", "shelf", "unknown", "open", "-"]])
    assert "## Copies\n" in text
    text = library([item("LIB-1", "course", "Soil")], [], [module("LIB-1", "3", "Lab", "   ", "old")])
    parsed = lib.parse_library(text)
    assert parsed.modules[0].contains == ""
    changed = lib._apply(text, [lib.PreviewRow("Modules", ["LIB-1", "3", "Lab", "1 data", "new"], 0)])
    assert "1 data" in changed and "new" in changed
    assert lib._apply(changed, [lib.PreviewRow("Modules", ["LIB-1", "3", "Lab", "1 data", "new"], 0)]) == changed


def test_preview_malformed_json_and_long_paste_refusal(paths, capsys):
    from lib import learning_library as lib
    target, local = paths
    target.write_text(library())
    private = lib._private()
    source = private / "paste.txt"
    source.write_text("\n".join(f"Title {n}" for n in range(51)))
    assert cli("add-list", "--file", str(source)) == 0
    output = capsys.readouterr().out
    assert "titles may contain errors" in output
    code = output.split("code: ", 1)[1].split()[0]
    preview = lib._preview_path(code)
    preview.write_text("{broken")
    assert cli("add-list", "--save", code) == 2
    assert "refused:" in capsys.readouterr().out
    preview.unlink()
    lib._delete_preview(lib.Preview(code=code))


def test_folder_disabled_views_and_moved_module(tmp_path, monkeypatch):
    from lib import learning_library as lib
    with pytest.raises(ValueError, match="folder commands are off"):
        lib.folder_files("Courses")
    with pytest.raises(ValueError, match="folder commands are off"):
        lib.folder_rows("Courses")
    root = tmp_path / "OneDrive"
    course = root / "Courses" / "Soil"
    (course / "01 Intro").mkdir(parents=True)
    monkeypatch.setattr(lib, "FOLDER_COMMANDS_ENABLED", True)
    monkeypatch.setattr(lib, "_onedrive_root", lambda: root)
    state = library([item("LIB-1", "course", "Soil")],
                    [copy("LIB-1", "files", "OneDrive: Courses/Soil")],
                    [module("LIB-1", "7", "Intro", "-", "OneDrive: Old/01 Intro")])
    monkeypatch.setattr(lib, "_read", lambda: state)
    assert lib._folder_place_exists("OneDrive: Courses/Soil") is True
    preview = lib.folder_rows("Courses/Soil")
    assert any("moved module: LIB-1/7" in reason for _, reason in preview.problems)
    assert preview.rows[0].values[1] == "7"
    assert cli("find", "--files", "LIB-1/7") == 2
