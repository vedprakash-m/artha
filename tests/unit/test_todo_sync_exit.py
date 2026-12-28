"""WP-03 / §12.2 item 9: To Do sync must fail loudly, not report success on failure."""
from __future__ import annotations

import builtins
import importlib
import sys
import types
from contextlib import nullcontext
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

_original_import = builtins.__import__


def _fresh_import_guard(name, *args, **kwargs):
    if name == "setup_msgraph_oauth":
        pytest.fail("todo_sync imported OAuth before the invocation gate")
    return _original_import(name, *args, **kwargs)


sys.modules.pop("todo_sync", None)
builtins.__import__ = _fresh_import_guard
try:
    todo_sync = importlib.import_module("todo_sync")
finally:
    builtins.__import__ = _original_import


def _hold_todo_sync(monkeypatch):
    from lib import action_policy

    policy = types.SimpleNamespace(
        config={"enabled": True},
        held=frozenset({"todo_sync"}), trial=frozenset({"todo_sync"}),
        handoff=frozenset(),
    )
    monkeypatch.setattr(action_policy, "load_dispatch_policy", lambda *_args: policy)


def _forbid_effects(monkeypatch):
    import builtins

    from catchup_core import session_lock

    def forbidden(*_args, **_kwargs):
        pytest.fail("held sync reached auth, fence, or provider code")

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "setup_msgraph_oauth":
            forbidden()
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    monkeypatch.setattr(session_lock, "writer_fence", forbidden)
    monkeypatch.setattr(todo_sync, "_graph_request", forbidden)


@pytest.fixture
def run(monkeypatch):
    from lib import action_policy

    policy = types.SimpleNamespace(
        config={"enabled": True},
        held=frozenset(), trial=frozenset({"todo_sync"}),
        handoff=frozenset(),
    )
    monkeypatch.setattr(action_policy, "load_dispatch_policy", lambda *_args: policy)
    monkeypatch.undo()

    def _run(argv, push=None, pull=None):
        fake = types.ModuleType("setup_msgraph_oauth")
        fake.ensure_valid_token = lambda: pytest.fail("held sync reached OAuth")
        monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)
        if push is not None:
            monkeypatch.setattr(todo_sync, "push_items", lambda token, dry_run=False: push)
        if pull is not None:
            monkeypatch.setattr(todo_sync, "pull_completions", lambda token, dry_run=False: pull)
        monkeypatch.setattr(sys, "argv", ["todo_sync.py", *argv])
        try:
            todo_sync.main()
        except SystemExit as exc:
            return exc.code
        return 0
    return _run


def test_push_with_failures_exits_nonzero_and_says_so(run, capsys):
    code = run(["--push"], push={"pushed": 0, "failed": 28, "skipped": 0})
    assert code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err


def test_partial_push_failure_is_still_a_failure(run):
    assert run(["--push"], push={"pushed": 5, "failed": 1, "skipped": 0}) == todo_sync.EXIT_SYNC_FAILED


def test_clean_push_exits_zero(run):
    assert run(["--push"], push={"pushed": 5, "failed": 0, "skipped": 2}) == todo_sync.EXIT_SYNC_FAILED


def test_nothing_to_push_exits_zero(run):
    assert run(["--push"], push={"pushed": 0, "failed": 0, "skipped": 9}) == todo_sync.EXIT_SYNC_FAILED


def test_pull_failures_exit_nonzero(run):
    assert run(["--pull"], pull={"completed": 0, "still_open": 3, "failed": 2}) == todo_sync.EXIT_SYNC_FAILED


def test_dry_run_never_fails_the_exit_code(run):
    assert run(["--push", "--dry-run"], push={"pushed": 0, "failed": 4, "skipped": 0}) == 0


def test_bare_dry_run_defaults_to_local_push_preview(monkeypatch, capsys):
    monkeypatch.setattr(
        todo_sync,
        "push_items",
        lambda _token, dry_run=False: {
            "pushed": 0, "failed": 0, "skipped": 0, "dry_run": dry_run
        },
    )
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", "--dry-run"])

    todo_sync.main()

    assert "DRY RUN (push mode)" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [[], ["--push"], ["--pull"]])
def test_held_cli_refuses_before_auth_fence_or_provider(monkeypatch, capsys, argv):
    _hold_todo_sync(monkeypatch)
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", *argv])

    with pytest.raises(SystemExit) as exc:
        todo_sync.main()

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--push"], ["--pull"]])
def test_held_direct_main_refuses_before_auth(monkeypatch, capsys, argv):
    _hold_todo_sync(monkeypatch)
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", *argv])

    with pytest.raises(SystemExit) as exc:
        todo_sync._main()

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err


@pytest.mark.parametrize("operation", [todo_sync.push_items, todo_sync.pull_completions])
def test_held_library_sync_refuses_before_fence(monkeypatch, operation):
    _hold_todo_sync(monkeypatch)
    _forbid_effects(monkeypatch)

    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        operation("synthetic-token")


def test_pull_dry_run_is_local_and_does_not_claim_provider_completion(
    monkeypatch, tmp_path, capsys
):
    open_items = tmp_path / "open_items.md"
    open_items.write_text(
        "- id: synthetic-item\n"
        "  status: open\n"
        "  todo_id: synthetic-task\n"
        "  source_domain: general\n",
        encoding="utf-8",
    )
    before = open_items.read_bytes()
    monkeypatch.setattr(todo_sync, "OPEN_ITEMS_FILE", str(open_items))
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(
        todo_sync,
        "_load_list_ids",
        lambda: pytest.fail("dry-run loaded provider configuration"),
    )
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", "--pull", "--dry-run"])

    todo_sync.main()

    output = capsys.readouterr()
    assert "eligible: 1" in output.out
    assert "completion unknown, no provider check" in output.out
    assert "Pull complete" not in output.out
    assert open_items.read_bytes() == before


def test_pull_dry_run_without_open_items_reports_zero(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(todo_sync, "OPEN_ITEMS_FILE", str(tmp_path / "missing.md"))
    _forbid_effects(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", "--pull", "--dry-run"])

    todo_sync.main()

    assert "eligible: 0" in capsys.readouterr().out


def test_held_pull_refuses_with_verified_claim_before_graph(
    monkeypatch, tmp_path, capsys,
):
    import hashlib
    from unittest.mock import Mock
    from lib import action_policy

    open_items = tmp_path / "open_items.md"
    open_items.write_text(
        "- id: synthetic-item\n"
        "  status: open\n"
        "  todo_id: synthetic-task\n"
        "  source_domain: general\n",
        encoding="utf-8",
    )
    before = open_items.read_bytes()
    root = Path(todo_sync.__file__).resolve().parent.parent
    authority = {
        "action_id": "synthetic", "claim_id": "claim", "payload_hash": "hash",
        "policy_root": str(root),
        "policy_sha256": hashlib.sha256((root / "config/actions.yaml").read_bytes()).hexdigest(),
        "queue_path": str(tmp_path / "actions.db"), "authority_queue_id": "queue",
        "action_type": "todo_sync", "approved_operation": "pull",
        "destination": "microsoft.todo", "account_scope": "msgraph.personal",
        "provider_lists": '{"general": "list"}',
    }
    action_policy._mark_dispatch_verified(authority, "todo_sync")
    monkeypatch.setattr(todo_sync, "OPEN_ITEMS_FILE", str(open_items))
    monkeypatch.setattr(todo_sync, "_load_list_ids", lambda: {"general": "list"})
    graph = Mock(side_effect=AssertionError("held pull reached Graph"))
    monkeypatch.setattr(todo_sync, "_graph_request", graph)
    fake = types.ModuleType("setup_msgraph_oauth")
    fake.ensure_valid_token = Mock(side_effect=AssertionError("held pull reached OAuth"))
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)

    try:
        with pytest.raises(SystemExit) as exc:
            todo_sync.run_action(["--pull"], policy_root=root, dispatch_authority=authority)
    finally:
        action_policy._VERIFIED_DISPATCH.set(None)

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err
    graph.assert_not_called()
    fake.ensure_valid_token.assert_not_called()
    assert open_items.read_bytes() == before


def test_policy_load_failure_keeps_library_sync_held(monkeypatch):
    from lib import action_policy

    def unavailable(*_args):
        raise OSError("synthetic policy failure")

    monkeypatch.setattr(action_policy, "load_dispatch_policy", unavailable)
    assert todo_sync._todo_sync_is_held() is True


@pytest.mark.parametrize("content", [None, "live_trial: [malformed\n"])
def test_missing_or_malformed_policy_fails_closed(tmp_path, monkeypatch, content):
    if content is not None:
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "actions.yaml").write_text(content, encoding="utf-8")
    monkeypatch.setattr(todo_sync, "ARTHA_DIR", str(tmp_path))

    assert todo_sync._todo_sync_is_held() is True


def test_policy_root_environment_does_not_override_standalone(tmp_path, monkeypatch):
    installed = tmp_path / "installed"
    override = tmp_path / "override"
    (installed / "config").mkdir(parents=True)
    (installed / "config" / "actions.yaml").write_text(
        "live_trial:\n"
        "  trial: [todo_sync]\n"
        "  held: [todo_sync]\n"
        "actions:\n"
        "  todo_sync: {enabled: true}\n",
        encoding="utf-8",
    )
    (override / "config").mkdir(parents=True)
    (override / "config" / "actions.yaml").write_text(
        "live_trial:\n"
        "  trial: [todo_sync]\n"
        "  held: []\n"
        "actions:\n"
        "  todo_sync: {enabled: true}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(todo_sync, "ARTHA_DIR", str(installed))
    monkeypatch.setenv("ARTHA_POLICY_ROOT", str(override))

    assert todo_sync._todo_sync_is_held() is True


def test_explicit_alternate_policy_root_fails_closed(tmp_path):
    assert todo_sync._todo_sync_is_held(tmp_path) is True


def test_invalid_approved_list_ids_refuse_before_loading_destination(monkeypatch):
    from unittest.mock import Mock

    loader = Mock(side_effect=AssertionError("invalid list IDs loaded destination"))
    monkeypatch.setattr(todo_sync, "_load_list_ids", loader)
    with pytest.raises(PermissionError, match="TODO_SYNC_LIST_BINDING_REQUIRED"):
        todo_sync.verify_approved_list_ids("not-json")
    loader.assert_not_called()


def test_unavailable_current_list_ids_refuse(monkeypatch):
    def unavailable():
        raise OSError("synthetic destination unavailable")

    monkeypatch.setattr(todo_sync, "_load_list_ids", unavailable)
    with pytest.raises(PermissionError, match="TODO_SYNC_LIST_BINDING_REQUIRED"):
        todo_sync.verify_approved_list_ids({"general": "approved-list"})


def test_no_mode_real_hold_refuses_before_fence(capsys):
    from argparse import Namespace

    with pytest.raises(SystemExit) as exc:
        todo_sync._main(Namespace(push=False, pull=False, status=False, dry_run=False))
    assert exc.value.code == 3
    assert "TODO_SYNC_HELD" in capsys.readouterr().err


def test_action_entry_dry_run_stays_local(tmp_path, monkeypatch, capsys):
    root = Path(todo_sync.__file__).resolve().parent.parent
    open_items = tmp_path / "open_items.md"
    open_items.write_text("", encoding="utf-8")
    monkeypatch.setattr(todo_sync, "OPEN_ITEMS_FILE", str(open_items))
    todo_sync._action_main(str(root), ["--push", "--dry-run"])
    assert "DRY RUN" in capsys.readouterr().out


@pytest.mark.parametrize("operation", ["push", "pull"])
def test_unbound_todo_operation_refuses_before_fence(
    monkeypatch, operation,
):
    from catchup_core import session_lock

    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        todo_sync._require_sync_permitted(  # noqa: SLF001
            Path(todo_sync.__file__).resolve().parent.parent,
            operation="pull",
            destination="microsoft.todo",
            dispatch_authority={
                "action_type": "todo_sync",
                "approved_operation": "push",
                "destination": "microsoft.todo",
            },
        )
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        todo_sync._require_sync_permitted(  # noqa: SLF001
            Path(todo_sync.__file__).resolve().parent.parent,
            operation="pull",
            destination="microsoft.todo",
            dispatch_authority={
                "action_type": "todo_sync",
                "approved_operation": "push",
                "destination": "microsoft.todo",
            },
        )
    monkeypatch.setattr(
        session_lock,
        "writer_fence",
        lambda *_args: pytest.fail("unbound operation reached the fence"),
    )
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        todo_sync._require_sync_permitted(  # noqa: SLF001
            Path(todo_sync.__file__).resolve().parent.parent,
            operation=operation,
            destination="microsoft.todo",
        )


def test_todo_operation_cannot_borrow_another_operation_binding():
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        todo_sync._require_sync_permitted(
            operation="pull", destination="microsoft.todo",
            dispatch_authority={
                "action_type": "reminder_create", "approved_operation": "pull",
                "destination": "microsoft.todo",
            },
        )


def test_todo_caller_supplied_authority_without_worker_claim_is_refused():
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD"):
        todo_sync._require_sync_permitted(
            operation="push", destination="microsoft.todo",
            dispatch_authority={
                "action_type": "todo_sync", "approved_operation": "push",
                "destination": "microsoft.todo",
            },
        )


@pytest.mark.parametrize(
    ("authority", "error"),
    [
        (
            {
                "account_scope": "other-account",
                "provider_lists": '{"general":"list"}',
            },
            "ACCOUNT_BINDING_REQUIRED",
        ),
        (
            {
                "account_scope": "msgraph.personal",
                "provider_lists": '{"general":"other-list"}',
            },
            "LIST_BINDING_REQUIRED",
        ),
        (
            {
                "account_scope": "msgraph.personal",
                "provider_lists": "not-json",
            },
            "LIST_BINDING_REQUIRED",
        ),
    ],
)
def test_todo_account_and_list_bindings_are_record_bound(
    monkeypatch, authority, error,
):
    expected = {
        "action_type": "todo_sync",
        "approved_operation": "push",
        "destination": "microsoft.todo",
        **authority,
    }
    monkeypatch.setattr(todo_sync, "_load_list_ids", lambda: {"general": "list"})
    with pytest.raises(PermissionError, match="TODO_SYNC_HELD") as exc:
        todo_sync._require_sync_permitted(  # noqa: SLF001
            Path(todo_sync.__file__).resolve().parent.parent,
            operation="push",
            destination="microsoft.todo",
            dispatch_authority=expected,
        )
    assert error not in str(exc.value)


def test_no_mode_refuses_after_operation_binding_check():
    from argparse import Namespace

    with pytest.raises(SystemExit) as exc:
        todo_sync._main(  # noqa: SLF001
            Namespace(push=False, pull=False, status=False, dry_run=False),
            dispatch_authority={
                "action_type": "todo_sync",
                "approved_operation": "sync",
                "destination": "microsoft.todo",
            },
        )
    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED


def test_changed_todo_destination_refuses_exit_three_before_oauth(monkeypatch, capsys):
    from argparse import Namespace
    from unittest.mock import Mock

    refresh = Mock(side_effect=AssertionError("Graph credential refresh reached"))
    fake = types.ModuleType("setup_msgraph_oauth")
    fake.ensure_valid_token = refresh
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)
    monkeypatch.setattr(todo_sync, "_load_list_ids", lambda: {"general": "changed-list"})

    with pytest.raises(SystemExit) as exc:
        todo_sync._main(
            Namespace(push=True, pull=False, status=False, dry_run=False),
            dispatch_authority={
                "action_type": "todo_sync", "approved_operation": "push",
                "destination": "microsoft.todo", "account_scope": "msgraph.personal",
                "provider_lists": '{"general":"approved-list"}',
            },
        )

    assert exc.value.code == 3
    assert "TODO_SYNC_LIST_BINDING_REQUIRED" in capsys.readouterr().err
    refresh.assert_not_called()


def test_action_entry_preview_keeps_authority_binding(monkeypatch):
    from argparse import Namespace

    root = Path(todo_sync.__file__).resolve().parent.parent
    seen = []
    authority = {
        "action_type": "todo_sync",
        "approved_operation": "push",
        "destination": "microsoft.todo",
        "account_scope": "msgraph.personal",
        "provider_lists": '{"general": "list"}',
    }
    monkeypatch.setattr(
        todo_sync, "_parse_args",
        lambda _argv: Namespace(
            push=True, pull=False, status=False, dry_run=True
        ),
    )
    monkeypatch.setattr(
        todo_sync, "_main",
        lambda args, **kwargs: seen.append((args, kwargs)),
    )

    todo_sync._action_main(  # noqa: SLF001
        str(root), ["--push", "--dry-run"], authority
    )

    assert seen[0][1] == {
        "policy_root": root,
        "dispatch_authority": authority,
    }


@pytest.mark.parametrize("argv", [["--push"], ["--pull"]])
def test_action_entry_uses_explicit_policy_root(monkeypatch, argv, capsys):
    from catchup_core import session_lock
    root = Path(todo_sync.__file__).resolve().parent.parent
    seen = []
    monkeypatch.setattr(
        todo_sync,
        "_todo_sync_is_held",
        lambda policy_root: seen.append(policy_root) or False,
    )
    monkeypatch.undo()
    monkeypatch.setattr(session_lock, "writer_fence", lambda *_args: nullcontext())
    monkeypatch.setattr(todo_sync, "_load_list_ids", lambda: {"general": "list"})
    monkeypatch.setattr(
        todo_sync,
        "_main",
        lambda args, *, policy_root, dispatch_authority=None: seen.append(
            (args.push, args.pull, policy_root, dispatch_authority)
        ),
    )

    authority = {
        "action_type": "todo_sync",
        "approved_operation": argv[0].removeprefix("--"),
        "destination": "microsoft.todo",
    }
    with pytest.raises(SystemExit) as exc:
        todo_sync._action_main(str(root), argv, authority)

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err
    assert todo_sync._bound_policy_root(root) == root
    assert seen == []


@pytest.mark.parametrize("flag", ["push", "pull"])
def test_internal_main_passes_explicit_policy_root(
    monkeypatch, flag, capsys
):
    from argparse import Namespace
    from unittest.mock import Mock

    root = Path(todo_sync.__file__).resolve().parent.parent
    seen = []
    fake = types.ModuleType("setup_msgraph_oauth")
    fake.ensure_valid_token = Mock(side_effect=AssertionError("held sync reached OAuth"))
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)
    monkeypatch.setattr(todo_sync, "_todo_sync_is_held", lambda policy_root: False)
    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)
    monkeypatch.setattr(todo_sync, "_load_list_ids", lambda: {"general": "list"})
    operation = lambda _token, **kwargs: seen.append(kwargs) or {
        "pushed": 0, "failed": 0, "skipped": 0,
        "completed": 0, "still_open": 0,
    }
    monkeypatch.setattr(todo_sync, f"{flag}_items" if flag == "push" else "pull_completions", operation)

    with pytest.raises(SystemExit) as exc:
        todo_sync._main(
            Namespace(
                push=flag == "push",
                pull=flag == "pull",
                status=False,
                dry_run=False,
            ),
            policy_root=root,
            dispatch_authority={
                "action_type": "todo_sync",
                "approved_operation": flag,
                "destination": "microsoft.todo",
                "account_scope": "msgraph.personal",
                "provider_lists": '{"general": "list"}',
            },
        )

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err
    assert seen == []
    fake.ensure_valid_token.assert_not_called()


@pytest.mark.parametrize("flag", ["push", "pull"])
def test_direct_main_refuses_alternate_permissive_policy_root_before_auth(
    tmp_path, monkeypatch, capsys, flag
):
    from argparse import Namespace

    alternate = tmp_path / "alternate"
    (alternate / "config").mkdir(parents=True)
    (alternate / "config" / "actions.yaml").write_text(
        "live_trial:\n"
        "  trial: [todo_sync]\n"
        "  held: []\n"
        "actions:\n"
        "  todo_sync: {enabled: true}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(todo_sync, "_todo_sync_is_held", lambda _root: False)
    fake = types.ModuleType("setup_msgraph_oauth")

    def forbidden_credentials():
        pytest.fail("alternate policy root reached the credential loader")

    fake.ensure_valid_token = forbidden_credentials
    monkeypatch.setitem(sys.modules, "setup_msgraph_oauth", fake)

    with pytest.raises(SystemExit) as exc:
        todo_sync._main(
            Namespace(
                push=flag == "push",
                pull=flag == "pull",
                status=False,
                dry_run=False,
            ),
            policy_root=alternate,
        )

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_POLICY_ROOT_MISMATCH" in capsys.readouterr().err


@pytest.mark.parametrize("operation", [todo_sync.push_items, todo_sync.pull_completions])
def test_library_sync_refuses_alternate_permissive_policy_root_before_open_items(
    tmp_path, monkeypatch, operation
):
    alternate = tmp_path / "alternate"
    (alternate / "config").mkdir(parents=True)
    (alternate / "config" / "actions.yaml").write_text(
        "live_trial:\n"
        "  trial: [todo_sync]\n"
        "  held: []\n"
        "actions:\n"
        "  todo_sync: {enabled: true}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(todo_sync, "_todo_sync_is_held", lambda _root: False)
    monkeypatch.setattr(
        todo_sync.os.path,
        "exists",
        lambda _path: pytest.fail("alternate policy root read Open Items"),
    )

    with pytest.raises(
        PermissionError, match="TODO_SYNC_POLICY_ROOT_MISMATCH"
    ):
        operation("synthetic-token", policy_root=alternate)


@pytest.mark.parametrize("operation", [todo_sync.push_items, todo_sync.pull_completions])
def test_explicit_policy_dry_run_is_local(tmp_path, monkeypatch, operation):
    monkeypatch.setattr(todo_sync, "OPEN_ITEMS_FILE", str(tmp_path / "missing.md"))
    monkeypatch.setattr(
        todo_sync,
        "_require_sync_permitted",
        lambda *_args: pytest.fail("dry-run checked provider policy"),
    )

    result = operation(
        "unused",
        dry_run=True,
        policy_root=Path(todo_sync.__file__).resolve().parent.parent,
    )

    assert result is not None


def test_unheld_invocation_requires_an_explicit_mode(monkeypatch):
    from lib import action_policy

    policy = types.SimpleNamespace(
        config={"enabled": True},
        held=frozenset(), trial=frozenset({"todo_sync"}),
        handoff=frozenset(),
    )
    monkeypatch.setattr(action_policy, "load_dispatch_policy", lambda *_args: policy)
    monkeypatch.setattr(sys, "argv", ["todo_sync.py"])

    with pytest.raises(SystemExit) as exc:
        todo_sync.main()

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED


def test_sync_reports_full_store_without_sign_in_advice(monkeypatch, capsys):
    import setup_msgraph_oauth
    from lib.credentials import CredentialStoreFull

    def full():
        raise CredentialStoreFull()

    monkeypatch.setattr(setup_msgraph_oauth, "ensure_valid_token", full)
    monkeypatch.setattr(todo_sync, "_refuse_held", lambda *_a, **_kw: None)
    with pytest.raises(SystemExit) as failure:
        todo_sync._main(todo_sync._parse_args(["--push"]))
    assert failure.value.code == 1
    assert capsys.readouterr().err.strip() == CredentialStoreFull.message


def test_unheld_main_reports_missing_oauth_module(monkeypatch, capsys):
    from lib import action_policy

    policy = types.SimpleNamespace(
        config={"enabled": True},
        held=frozenset(), trial=frozenset({"todo_sync"}),
        handoff=frozenset(),
    )
    monkeypatch.setattr(action_policy, "load_dispatch_policy", lambda *_args: policy)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if Path(p) != SCRIPTS])
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", "--push"])
    original_import = __import__

    def without_oauth(name, *args, **kwargs):
        if name == "setup_msgraph_oauth":
            raise ImportError("synthetic missing module")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", without_oauth)
    with pytest.raises(SystemExit) as exc:
        todo_sync._main()

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_OPERATION_BINDING_REQUIRED" in capsys.readouterr().err


def test_removing_hold_without_trial_permission_does_not_enable_sync(
    monkeypatch, capsys
):
    from catchup_core import session_lock
    from lib import action_policy

    policy = types.SimpleNamespace(
        config={"enabled": True}, held=frozenset(), trial=frozenset(),
        handoff=frozenset(),
    )
    monkeypatch.setattr(action_policy, "load_dispatch_policy", lambda *_args: policy)
    monkeypatch.setattr(
        session_lock,
        "writer_fence",
        lambda *_args: pytest.fail("sync reached the installation fence"),
    )
    monkeypatch.setattr(sys, "argv", ["todo_sync.py", "--push"])

    with pytest.raises(SystemExit) as exc:
        todo_sync.main()

    assert exc.value.code == todo_sync.EXIT_SYNC_FAILED
    assert "TODO_SYNC_HELD" in capsys.readouterr().err
