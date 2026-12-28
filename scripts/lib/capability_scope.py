from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Iterable
import re
from typing import Any, Mapping

PERSONAL_SURFACE = "personal"
_VALID_SURFACES = frozenset({"personal", "work"})
_VALID_OWNERSHIP = frozenset({"personal", "work", "unknown"})
_VALID_OPERATIONS = frozenset({"fetch", "health", "other"})
_REVIEWED_CONNECTOR_BINDINGS = {
    "gmail": ("personal", "fetch"),
    "outlook_email_personal": ("personal", "fetch"),
    "outlook_email": ("work", "fetch"),
    "icloud_email": ("personal", "fetch"),
    "google_calendar": ("personal", "fetch"),
    "outlook_calendar_personal": ("personal", "fetch"),
    "outlook_calendar": ("work", "fetch"),
    "icloud_calendar": ("personal", "fetch"),
    "canvas_lms": ("personal", "fetch"),
    "onenote_personal": ("personal", "fetch"),
    "onenote": ("work", "fetch"),
    "rss_feed": ("personal", "fetch"),
    "api_discovery": ("personal", "fetch"),
    "workiq_bridge": ("work", "fetch"),
    "workiq_teams_ai": ("work", "fetch"),
    "copilot_cowork": ("work", "other"),
    "ado_workitems": ("work", "fetch"),
    "outlookctl_bridge": ("work", "fetch"),
    "outlookctl_mail": ("work", "fetch"),
    "apple_health": ("personal", "fetch"),
    "whatsapp_local": ("personal", "fetch"),
    "imessage_local": ("personal", "fetch"),
    "homeassistant": ("personal", "fetch"),
    "todoist": ("personal", "fetch"),
    "apple_reminders": ("personal", "fetch"),
    "plaid": ("personal", "fetch"),
    "slack": ("personal", "fetch"),
    "sharepoint_docs": ("unknown", "fetch"),
    "reddit": ("personal", "fetch"),
    "m365_identity": ("work", "other"),
    "m365_write": ("work", "other"),
    "m365_query": ("work", "other"),
    "kb": ("work", "other"),
}
_REVIEWED_CONNECTOR_HANDLERS = {
    "gmail": frozenset({"connectors.google_email"}),
    "outlook_email_personal": frozenset({"connectors.msgraph_email"}),
    "outlook_email": frozenset({"connectors.msgraph_email"}),
    "icloud_email": frozenset({"connectors.imap_email"}),
    "google_calendar": frozenset({"connectors.google_calendar"}),
    "outlook_calendar_personal": frozenset({"connectors.msgraph_calendar"}),
    "outlook_calendar": frozenset({"connectors.msgraph_calendar"}),
    "icloud_calendar": frozenset({"connectors.caldav_calendar"}),
    "canvas_lms": frozenset({"connectors.canvas_lms"}),
    "onenote_personal": frozenset({"connectors.onenote"}),
    "onenote": frozenset({"connectors.onenote"}),
    "rss_feed": frozenset({"connectors.rss_feed"}),
    "api_discovery": frozenset({"connectors.api_discovery"}),
    "workiq_bridge": frozenset({"connectors.workiq_bridge"}),
    "workiq_teams_ai": frozenset({"connectors.workiq_bridge"}),
    "copilot_cowork": frozenset(),
    "ado_workitems": frozenset({"connectors.ado_workitems"}),
    "outlookctl_bridge": frozenset({"connectors.outlookctl_bridge"}),
    "outlookctl_mail": frozenset({"connectors.outlookctl_mail"}),
    "apple_health": frozenset({"connectors.apple_health"}),
    "whatsapp_local": frozenset({"connectors.whatsapp_local"}),
    "imessage_local": frozenset({"connectors.imessage_local"}),
    "homeassistant": frozenset({"connectors.homeassistant"}),
    "todoist": frozenset({"connectors.todoist"}),
    "apple_reminders": frozenset({"connectors.apple_reminders"}),
    "plaid": frozenset({"connectors.plaid_connector"}),
    "slack": frozenset({"mcp"}),
    "sharepoint_docs": frozenset({"connectors.msgraph_sharepoint"}),
    "reddit": frozenset({"connectors.reddit"}),
    "m365_identity": frozenset(),
    "m365_write": frozenset(),
    "m365_query": frozenset(),
    "kb": frozenset(),
}
# These bindings were not admitted to the Python Pipeline. Registration does not
# grant new provider access or replace the separate scope and ownership checks.
_NON_PIPELINE_HANDLERS = {"mcp", "connectors.apple_health", "connectors.msgraph_sharepoint"}


def connector_registration_error(name: object, handler: object = None) -> str | None:
    """Check exact Connector and handler registration without importing a provider."""
    identity = normalize_handler_path(handler)
    raw = handler.replace("\\", "/") if isinstance(handler, str) else ""
    if handler is not None and raw != "mcp" and not (
        re.fullmatch(r"(?:scripts\.)?connectors\.[a-z][a-z0-9_]*", raw)
        or re.fullmatch(r"(?:scripts/)?connectors/[a-z][a-z0-9_]*\.py", raw)
    ):
        return f"Connector {name!r} has an invalid handler path: {handler!r}."
    if not isinstance(name, str) or name not in _REVIEWED_CONNECTOR_HANDLERS:
        if handler is not None:
            return f"Connector {name!r} is not registered for handler {handler!r}."
        return f"Connector {name!r} is not registered."
    if handler is not None and identity not in _REVIEWED_CONNECTOR_HANDLERS[name]:
        return f"Connector {name!r} has an unregistered handler."
    return None


_WORK_CONNECTOR_HANDLERS = frozenset({
    "connectors.ado_workitems",
    "connectors.outlookctl_bridge",
    "connectors.outlookctl_mail",
    "connectors.workiq_bridge",
})
_WORK_CONNECTOR_NAMES = frozenset({
    "ado", "workiq", "workiq_bridge", "ado_workitems", "outlookctl_bridge", "outlookctl_mail",
})

_REVIEWED_PERSONAL_SKILLS = frozenset({
    "ai_trend_radar",
    "bill_due_tracker",
    "career_cover_letter",
    "career_pdf_generator",
    "credit_monitor",
    "financial_resilience",
    "home_device_monitor",
    "home_intelligence",
    "imessage_appointments",
    "mental_health_utilization",
    "nhtsa_recalls",
    "noaa_weather",
    "occasion_tracker",
    "passport_expiry",
    "portal_scanner",
    "property_tax",
    "school_calendar",
    "subscription_monitor",
    "uscis_status",
    "visa_bulletin",
    "whatsapp_last_contact",
})
_REVIEWED_PERSONAL_NAMESPACES = frozenset({
    "calendar",
    "career",
    "health",
    "watch",
})


@dataclass(frozen=True)
class CapabilityDecision:
    status: str
    reason: str
    surface: str
    operation: str = ""


def normalize_handler_path(handler: object) -> str:
    if not isinstance(handler, str):
        return ""
    normalized = handler.strip().lower().replace("\\", "/")
    normalized = normalized.removesuffix(".py")
    if normalized.startswith("scripts/"):
        normalized = normalized[len("scripts/") :]
    if normalized.startswith("scripts."):
        normalized = normalized[len("scripts.") :]
    return normalized.replace("/", ".")


def command_handler(
    entry: Mapping[str, Any], *, kind: str, handler: str | None = None
) -> str:
    if handler is not None:
        return normalize_handler_path(handler)
    handler = ""
    if kind == "connector":
        fetch = entry.get("fetch")
        health = entry.get("health_check")
        if isinstance(fetch, Mapping):
            handler = normalize_handler_path(fetch.get("handler"))
        if not handler and isinstance(health, Mapping):
            handler = normalize_handler_path(health.get("handler"))
    return handler


def canonical_handler_identity(
    entry: Mapping[str, Any],
    *,
    kind: str,
    handler: str | None = None,
) -> str:
    """Return the shared identity used for scope checks and imports."""
    return command_handler(entry, kind=kind, handler=handler)


def _known_work_identity(
    entry: Mapping[str, Any], *, kind: str, name: str, handler: str
) -> bool:
    return (
        kind == "skill" and (name == "kb_quality_check" or name.startswith("work_"))
        or kind == "connector" and name not in _REVIEWED_CONNECTOR_BINDINGS
        and (name in _WORK_CONNECTOR_NAMES or handler in _WORK_CONNECTOR_HANDLERS)
    )


def _classify_surface(
    entry: Mapping[str, Any], *, kind: str, name: str, handler: str
) -> tuple[str, str]:
    if _known_work_identity(entry, kind=kind, name=name, handler=handler):
        return "work", ""
    binding = _REVIEWED_CONNECTOR_BINDINGS.get(name)
    if kind == "connector" and binding is not None:
        if binding[0] == "unknown" and isinstance(entry.get("ownership"), str):
            ownership = entry["ownership"].strip().lower()
            if ownership in _VALID_OWNERSHIP:
                return (ownership, "unknown_ownership" if ownership == "unknown" else "")
            return "unknown", "unsupported_scope"
        return (
            ("unknown", "unknown_ownership")
            if binding[0] == "unknown"
            else (binding[0], "")
        )
    if kind == "connector" and (
        name in _WORK_CONNECTOR_NAMES or handler in _WORK_CONNECTOR_HANDLERS
    ):
        return "work", ""

    declared: set[str] = set()
    if kind == "connector" and "ownership" in entry:
        ownership = entry["ownership"]
        if (
            not isinstance(ownership, str)
            or ownership.strip().lower() not in _VALID_OWNERSHIP
        ):
            return "unknown", "unsupported_scope"
        normalized_ownership = ownership.strip().lower()
        if normalized_ownership == "unknown":
            return "unknown", "unknown_ownership"
        declared.add(normalized_ownership)

    for field in ("surface", "scope"):
        if field not in entry or entry[field] is None or entry[field] == "":
            continue
        value = entry[field]
        if not isinstance(value, str) or value.strip().lower() not in _VALID_SURFACES:
            return "unknown", "unsupported_scope"
        declared.add(value.strip().lower())

    if "command_namespace" in entry:
        namespace = entry["command_namespace"]
        if namespace is not None and namespace != "":
            if not isinstance(namespace, str):
                return "unknown", "unsupported_scope"
            normalized_namespace = namespace.strip().lower()
            if normalized_namespace == "work":
                declared.add("work")
            elif normalized_namespace in _REVIEWED_PERSONAL_NAMESPACES:
                declared.add(PERSONAL_SURFACE)
            else:
                return "unknown", "unsupported_scope"

    if len(declared) > 1:
        return "unknown", "unsupported_scope"
    if declared:
        return next(iter(declared)), ""
    if kind == "connector":
        return "unknown", "unknown_ownership"
    if kind == "skill" and name in _REVIEWED_PERSONAL_SKILLS:
        return PERSONAL_SURFACE, ""
    state_file = entry.get("state_file")
    if (
        kind == "domain"
        and isinstance(state_file, str)
        and state_file.replace("\\", "/").startswith("state/")
        and not state_file.replace("\\", "/").startswith("state/work/")
    ):
        return PERSONAL_SURFACE, ""
    return "unknown", "entry has no reviewed Personal binding"


def _classify_operation(
    entry: Mapping[str, Any], *, kind: str, name: str
) -> tuple[str, str]:
    if kind != "connector":
        return "", ""
    binding = _REVIEWED_CONNECTOR_BINDINGS.get(name)
    if binding is not None:
        return binding[1], ""
    value = entry.get("operation")
    if value is None:
        surface = entry.get("surface")
        if (
            isinstance(surface, str)
            and surface.strip().lower() in _VALID_SURFACES
            and isinstance(entry.get("fetch"), Mapping)
            and isinstance(entry["fetch"].get("handler"), str)
            and entry["fetch"].get("handler")
        ):
            return "fetch", ""
        return "unknown", "unsupported_scope"
    if not isinstance(value, str) or value.strip().lower() not in _VALID_OPERATIONS:
        return "unknown", "unsupported_scope"
    return value.strip().lower(), ""


def resolve_capability(
    entry: Mapping[str, Any],
    *,
    kind: str,
    name: str,
    host: str,
    surface: str = PERSONAL_SURFACE,
    handler: str | None = None,
    operation: str | None = None,
) -> CapabilityDecision:
    requested_surface = surface.strip().lower() if isinstance(surface, str) else ""
    if requested_surface not in _VALID_SURFACES:
        return CapabilityDecision(
            "held",
            "unsupported_scope",
            "unknown",
        )
    requested_operation = operation.strip().lower() if isinstance(operation, str) else ""
    if operation is not None and requested_operation not in _VALID_OPERATIONS:
        return CapabilityDecision("held", "unsupported_scope", "unknown")

    selected_handler = canonical_handler_identity(entry, kind=kind, handler=handler)
    selected_operation, operation_error = _classify_operation(
        entry, kind=kind, name=name
    )
    if operation_error:
        return CapabilityDecision(
            "held", operation_error, "unknown", selected_operation
        )
    health_binding = entry.get("health_check") if operation == "health" else None
    if operation == "health":
        fetch_binding = entry.get("fetch")
        if (
            not isinstance(health_binding, Mapping)
            or (
                "handler" in health_binding
                and (
                    not isinstance(health_binding["handler"], str)
                    or not health_binding["handler"]
                )
            )
            or (
                "handler" not in health_binding
                and not (
                    health_binding.get("non_refreshing_auth") is True
                    and isinstance(fetch_binding, Mapping)
                    and isinstance(fetch_binding.get("handler"), str)
                    and fetch_binding["handler"]
                )
            )
        ):
            return CapabilityDecision(
                "held", "unsupported_scope", "unknown", "health"
            )
        selected_operation = "health"
    if (
        requested_operation
        and selected_operation
        and requested_operation != selected_operation
    ):
        return CapabilityDecision(
            "not_applicable",
            "unsupported_scope",
            "unknown",
            selected_operation,
        )
    declared_surface, scope_error = _classify_surface(
        entry, kind=kind, name=name, handler=selected_handler
    )
    if (
        kind == "connector"
        and selected_operation == "fetch"
        and not selected_handler
    ):
        return CapabilityDecision(
            "held", "no_fetch_handler", declared_surface, selected_operation
        )
    reviewed_handlers = _REVIEWED_CONNECTOR_HANDLERS.get(name)
    if (
        kind == "connector" and selected_operation in {"fetch", "health"}
        and reviewed_handlers is not None and selected_handler not in reviewed_handlers
    ):
        return CapabilityDecision("held", "unauthorized", declared_surface, selected_operation)
    if (
        kind == "connector"
        and declared_surface == PERSONAL_SURFACE
        and selected_handler in _WORK_CONNECTOR_HANDLERS
    ):
        return CapabilityDecision(
            "held",
            "unauthorized",
            declared_surface,
            selected_operation,
        )
    if (
        handler is not None
        and kind == "connector"
        and selected_operation in {"fetch", "health"}
    ):
        bound_handlers = set()
        for field in ("fetch", "health_check"):
            binding = entry.get(field)
            if isinstance(binding, Mapping):
                identity = normalize_handler_path(binding.get("handler"))
                if identity:
                    bound_handlers.add(identity)
        if selected_handler not in bound_handlers:
            return CapabilityDecision(
                "held",
                "unauthorized",
                declared_surface,
                selected_operation,
            )
    if scope_error:
        return CapabilityDecision(
            "held", scope_error, declared_surface, selected_operation
        )
    if declared_surface != requested_surface:
        return CapabilityDecision(
            "held",
            (
                "work_isolated"
                if declared_surface == "work" and requested_surface == PERSONAL_SURFACE
                else "unsupported_scope"
            ),
            declared_surface,
            selected_operation,
        )
    if not entry.get("enabled", True):
        return CapabilityDecision(
            "disabled", "entry is disabled", declared_surface, selected_operation
        )
    if entry.get("held") is True:
        return CapabilityDecision(
            "held",
            str(entry.get("hold_reason", "unsupported_scope")),
            declared_surface,
            selected_operation,
        )
    current_host = host.lower()
    run_on = entry.get("run_on", "all")
    if run_on != "all":
        allowed = {str(run_on).lower()} if isinstance(run_on, str) else {
            str(value).lower() for value in run_on
        }
        if current_host not in allowed:
            return CapabilityDecision(
                "unsupported_host",
                "platform",
                declared_surface,
                selected_operation,
            )
    return CapabilityDecision("available", "", declared_surface, selected_operation)


def connector_eligibility(
    entry: Mapping[str, Any],
    *,
    name: str,
    host: str,
    surface: str,
    handler: str,
    operation: str,
) -> tuple[str, CapabilityDecision]:
    """Resolve and bind one connector operation before import or authentication."""
    handler_identity = canonical_handler_identity(
        entry, kind="connector", handler=handler
    )
    decision = resolve_capability(
        entry,
        kind="connector",
        name=name,
        host=host,
        surface=surface,
        handler=handler_identity,
        operation=operation,
    )
    if decision.status != "available":
        return handler_identity, decision
    registration_error = connector_registration_error(name, handler or None)
    selected_binding = entry.get("health_check" if operation == "health" else "fetch")
    if operation == "health" and isinstance(selected_binding, Mapping) and "handler" not in selected_binding:
        selected_binding = entry.get("fetch")
    if not registration_error and isinstance(selected_binding, Mapping) and "handler" in selected_binding:
        registration_error = connector_registration_error(name, selected_binding["handler"])
    if registration_error:
        return handler_identity, CapabilityDecision("held", registration_error, decision.surface, operation)
    return handler_identity, decision


def connector_surface(entry: Mapping[str, Any], *, name: str) -> str:
    binding = _REVIEWED_CONNECTOR_BINDINGS.get(name)
    if binding is not None and binding[0] != "unknown":
        return binding[0]
    if _known_work_identity(entry, kind="connector", name=name, handler=command_handler(entry, kind="connector")):
        return "work"
    ownership = entry.get("ownership", entry.get("surface"))
    return ownership.strip().lower() if isinstance(ownership, str) else "unknown"


def purpose_relevant_fetch_connectors(
    connectors: Iterable[Mapping[str, Any]],
    *,
    host: str,
    surface: str = PERSONAL_SURFACE,
    required_names: Iterable[str] = (),
) -> list[Mapping[str, Any]]:
    """Return purpose-relevant fetch entries, retaining explicit denials."""
    result: list[Mapping[str, Any]] = []
    required = set(required_names)
    for entry in connectors:
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        decision = resolve_capability(
            entry,
            kind="connector",
            name=name,
            host=host,
            surface=surface,
            handler=entry.get("fetch", {}).get("handler", ""),
            operation="fetch",
        )
        if name in required:
            result.append(entry)
            continue
        if decision.status == "disabled":
            continue
        if decision.surface != surface or decision.operation != "fetch":
            continue
        result.append(entry)
    return result
