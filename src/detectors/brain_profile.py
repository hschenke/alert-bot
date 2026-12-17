"""AI-Brain caller wiring, declarative task profile registration, and version status."""

from __future__ import annotations

import inspect
import logging
import threading
from dataclasses import dataclass
from typing import Any, TypeVar

import ai_brain
from ai_brain import BrainError, BrainTier
from pydantic import BaseModel

from src.__version__ import __version__

logger = logging.getLogger(__name__)
SchemaT = TypeVar("SchemaT", bound=BaseModel)

AI_BRAIN_CALLER: str = "Alert-Bot"
AI_BRAIN_APP_ID: str = "alert-bot"
AI_BRAIN_APP_ICON: str = "🚨"
AI_BRAIN_APP_DESCRIPTION: str = "24/7 autonomous price, web-search, and page-change alert monitoring"

TASK_ALERT_SEARCH: str = "alert_search"
TASK_ALERT_SEARCH_ESCALATED: str = "alert_search_escalated"
TASK_ALERT_EVAL: str = "alert_eval"

_profile_lock = threading.Lock()
_profile_registered: bool = False


@dataclass(frozen=True)
class AiBrainVersionDisplay:
    """Presentation model for the AI-Brain version caption and stale-version warning."""

    caption: str
    warning: str | None = None
    installed_version: str = ""
    latest_version: str = ""
    status: str = "Unknown"
    is_up_to_date: bool = True


def reset_profile_registration_cache() -> None:
    """Resets the process-wide profile registration flag (used in unit tests)."""
    global _profile_registered
    with _profile_lock:
        _profile_registered = False


def supports_kwarg(func: Any, name: str) -> bool:
    """Returns True when callable accepts `name` as a keyword argument or via `**kwargs`."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    for param in params:
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def supports_positional_arg(func: Any) -> bool:
    """Returns True when callable accepts at least one positional argument."""
    try:
        params = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        param.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for param in params
    )


def connect_ai_brain() -> Any:
    """Connects to `ai_brain` with explicit `caller='Alert-Bot'` when supported."""
    if supports_kwarg(ai_brain.connect, "caller"):
        return ai_brain.connect(caller=AI_BRAIN_CALLER)
    return ai_brain.connect()


def _build_search_task(
    task_profile_cls: Any,
    search_policy_cls: Any,
    tool_category: Any,
    *,
    task_id: str,
    label: str,
    description: str,
    paid_search: str,
) -> Any:
    return task_profile_cls(
        task_id=task_id,
        label=label,
        description=description,
        search=search_policy_cls(
            enabled=True,
            allowed_categories=[tool_category.WEB_SEARCH, tool_category.NEWS_SEARCH],
            selection_mode="priority",
            max_search_tools=2,
            allow_trailing_tools=False,
            maps_mode="off",
            scrape_mode="off",
            paid_search=paid_search,
            default_source_scope=None,
        ),
    )


def build_alert_bot_app_profile() -> Any | None:
    """Builds the `alert-bot` AppProfileSpec with search, escalated search, and eval tasks."""
    app_profile_cls = getattr(ai_brain, "AppProfileSpec", None)
    task_profile_cls = getattr(ai_brain, "TaskProfileSpec", None)
    search_policy_cls = getattr(ai_brain, "SearchPolicySpec", None)
    build_preset_fn = getattr(ai_brain, "build_task_preset", None)
    tool_category = getattr(ai_brain, "ToolCategory", None)
    if None in (app_profile_cls, task_profile_cls, search_policy_cls, build_preset_fn, tool_category):
        return None

    search_task = _build_search_task(
        task_profile_cls,
        search_policy_cls,
        tool_category,
        task_id=TASK_ALERT_SEARCH,
        label="Alert Web Search",
        description="Web and news search for alert checks without academic or weather tools.",
        paid_search="off",
    )
    escalated_task = _build_search_task(
        task_profile_cls,
        search_policy_cls,
        tool_category,
        task_id=TASK_ALERT_SEARCH_ESCALATED,
        label="Alert Search (Escalated)",
        description="Escalated web and news search using free-first paid search on Paid tier.",
        paid_search="free_first",
    )
    eval_task = build_preset_fn(
        "structured_fast",
        task_id=TASK_ALERT_EVAL,
        label="Alert Evaluation",
        paid_execution_mode="single",
    )
    return app_profile_cls(
        app_id=AI_BRAIN_APP_ID,
        display_name=AI_BRAIN_CALLER,
        icon=AI_BRAIN_APP_ICON,
        description=AI_BRAIN_APP_DESCRIPTION,
        app_version=__version__,
        tasks=[search_task, escalated_task, eval_task],
    )


def _register_profile_on(active_brain: Any, profile: Any) -> bool:
    global _profile_registered
    if not hasattr(active_brain, "register_app_profile"):
        return False
    register_fn = getattr(active_brain, "register_app_profile", None)
    if not callable(register_fn) or not supports_positional_arg(register_fn):
        return False
    register_fn(profile)
    with _profile_lock:
        _profile_registered = True
    logger.info("AI-Brain app profile '%s' registered (%s).", AI_BRAIN_APP_ID, profile.app_version)
    return True


def ensure_app_profile_registered(brain: Any | None = None, *, force: bool = False) -> bool:
    """Idempotently registers the `alert-bot` app profile once per process."""
    with _profile_lock:
        if not force and _profile_registered:
            return True
    profile = build_alert_bot_app_profile()
    if profile is None:
        return False
    try:
        if brain is not None:
            return _register_profile_on(brain, profile)
        if not ai_brain.is_configured():
            return False
        with connect_ai_brain() as active_brain:
            return _register_profile_on(active_brain, profile)
    except (BrainError, TypeError, ValueError) as exc:
        logger.warning("AI-Brain app profile registration skipped: %s", exc)
        return False


def call_brain_search(
    brain: Any,
    query: str,
    *,
    tier: BrainTier,
    max_results: int | None = None,
    task: str | None = None,
) -> Any:
    """Calls `brain.search` with `task` only when supported by the installed `ai_brain`."""
    kwargs: dict[str, Any] = {"tier": tier}
    if max_results is not None:
        kwargs["max_results"] = max_results
    if task and supports_kwarg(brain.search, "task"):
        kwargs["task"] = task
    return brain.search(query, **kwargs)


def call_brain_generate_structured(
    brain: Any,
    prompt: str,
    schema_cls: type[SchemaT],
    *,
    tier: BrainTier,
    system_instruction: str,
    task: str | None = None,
) -> Any:
    """Calls `brain.generate_structured` with `task` only when supported by `ai_brain`."""
    kwargs: dict[str, Any] = {"tier": tier, "system_instruction": system_instruction}
    if task and supports_kwarg(brain.generate_structured, "task"):
        kwargs["task"] = task
    return brain.generate_structured(prompt, schema_cls, **kwargs)


def get_installed_ai_brain_version() -> str:
    """Returns the locally installed `ai_brain` package version string."""
    get_installed = getattr(ai_brain, "get_installed_version", None)
    if callable(get_installed):
        return str(get_installed() or "").strip()
    return str(getattr(ai_brain, "__version__", "") or "").strip()


def _fallback_version_display(installed: str, *, status: str, offline: bool = False) -> AiBrainVersionDisplay:
    if offline:
        caption = f"AI-Brain `v{installed}` · Offline" if installed else "AI-Brain · Offline"
    else:
        caption = f"AI-Brain `v{installed}`" if installed else "AI-Brain"
    return AiBrainVersionDisplay(
        caption=caption,
        installed_version=installed,
        status=status,
        is_up_to_date=True,
    )


def load_ai_brain_version_status() -> AiBrainVersionDisplay:
    """Loads and formats the live AI-Brain version status with safe legacy fallbacks."""
    installed = get_installed_ai_brain_version()
    if not ai_brain.is_configured():
        return _fallback_version_display(installed, status="Offline", offline=True)
    try:
        with connect_ai_brain() as brain:
            ensure_app_profile_registered(brain)
            get_status_fn = getattr(brain, "get_version_status", None)
            if not callable(get_status_fn):
                return _fallback_version_display(installed, status="Legacy")
            status_obj = get_status_fn()
    except (BrainError, TypeError, ValueError, OSError) as exc:
        logger.warning("AI-Brain version status could not be loaded: %s", exc)
        return _fallback_version_display(installed, status="Error")

    resolved_installed = str(getattr(status_obj, "installed_version", installed) or installed)
    format_fn = getattr(ai_brain, "format_version_caption", None)
    caption = (
        format_fn(status_obj)
        if callable(format_fn)
        else (f"AI-Brain `v{resolved_installed}`" if resolved_installed else "AI-Brain")
    )
    warn_fn = getattr(ai_brain, "build_stale_version_warning", None)
    warning = warn_fn(status_obj) if callable(warn_fn) else None
    return AiBrainVersionDisplay(
        caption=caption,
        warning=warning,
        installed_version=resolved_installed,
        latest_version=str(getattr(status_obj, "latest_version", "") or ""),
        status=str(getattr(status_obj, "status", "Unknown") or "Unknown"),
        is_up_to_date=bool(getattr(status_obj, "is_up_to_date", True)),
    )
