"""Haupt-Controller der Streamlit Web-App (reine Präsentationsschicht)."""

from __future__ import annotations

import time

import ai_brain
import streamlit as st

from src.__version__ import __version__
from src.config.settings import AppSettings, load_app_settings
from src.detectors.brain_profile import AiBrainVersionDisplay, load_ai_brain_version_status
from src.domain.enums import AuthRole
from src.storage.repository import SqlAlertRepository, create_alert_repository
from src.ui.auth_view import (
    clear_auth_cookie,
    enforce_authentication,
    go_to_start_page,
    switch_to_admin_login,
)
from src.ui.formatters import (
    PAGE_ACTIVE_ALERTS,
    PAGE_ALERT_HISTORY,
    PAGE_NEW_ALERT,
)
from src.ui.icons import APP_ICON_PNG_PATH, inject_app_icons_head, render_brand_header
from src.ui.styles import inject_global_styles
from src.ui.views.active_alerts_view import render_active_alerts_view
from src.ui.views.events_view import render_events_view
from src.ui.views.new_alert_view import render_new_alert_view
from src.worker.dispatcher import AlertWorkDispatcher


@st.cache_resource
def _get_shared_dispatcher(settings: AppSettings) -> AlertWorkDispatcher:
    dispatcher = AlertWorkDispatcher(settings)
    dispatcher.ensure_scheduler_active()
    return dispatcher


@st.cache_resource
def _get_shared_repository(settings: AppSettings) -> SqlAlertRepository:
    return create_alert_repository(settings)


_VERSION_STATUS_CACHE_TTL_SECONDS: float = 300.0


def get_cached_ai_brain_version_status(force_reload: bool = False) -> AiBrainVersionDisplay:
    """Loads the AI-Brain version status with a 300s `st.session_state` cache."""
    configured = bool(ai_brain.is_configured())
    now = time.monotonic()
    cached = st.session_state.get("_ai_brain_version_status")
    cached_ts = float(st.session_state.get("_ai_brain_version_status_ts") or 0.0)
    cached_cfg = st.session_state.get("_ai_brain_version_status_configured")
    if (
        not force_reload
        and isinstance(cached, AiBrainVersionDisplay)
        and cached_cfg == configured
        and (now - cached_ts) < _VERSION_STATUS_CACHE_TTL_SECONDS
    ):
        return cached

    display = load_ai_brain_version_status()
    if display.status != "Error":
        st.session_state["_ai_brain_version_status"] = display
        st.session_state["_ai_brain_version_status_ts"] = now
        st.session_state["_ai_brain_version_status_configured"] = configured
    return display


def _render_sidebar_brain_version() -> None:
    """Renders the live AI-Brain version caption and stale-version warning in the sidebar."""
    display = get_cached_ai_brain_version_status()
    st.caption(display.caption)
    if display.warning:
        st.warning(display.warning)


def run_streamlit_app() -> None:
    """Initialisiert Seite, Authentifizierung, Navigation und die gewählte Teilansicht."""
    st.set_page_config(
        page_title="Alert-Bot | 24/7 Smart Monitoring",
        page_icon=APP_ICON_PNG_PATH,
        layout="wide",
    )
    inject_global_styles()
    inject_app_icons_head()

    settings = load_app_settings()
    role = enforce_authentication(settings)
    dispatcher = _get_shared_dispatcher(settings)
    repository = _get_shared_repository(settings)

    with st.sidebar:
        render_brand_header("Alert-Bot", subtitle=f"v{__version__} • 24/7 Smart Monitoring")
        _render_sidebar_brain_version()
        if role == AuthRole.READONLY:
            st.info("🔓 Read-Only View (Email Link)")
            if st.button("🔐 Admin Login", key="ro_sidebar_admin_login_btn", type="primary", use_container_width=True):
                switch_to_admin_login()
                st.rerun()
            if st.button("🏠 Go to Start Page", key="ro_sidebar_home_btn", use_container_width=True):
                go_to_start_page()
                st.rerun()
            render_events_only = True
        else:
            render_events_only = False

        default_view = str(st.query_params.get("view", "")).strip()
        pages = [PAGE_ACTIVE_ALERTS, PAGE_NEW_ALERT, PAGE_ALERT_HISTORY]
        if "active_page" not in st.session_state or st.session_state["active_page"] not in pages:
            if render_events_only or default_view == "events":
                st.session_state["active_page"] = PAGE_ALERT_HISTORY
            elif default_view == "new":
                st.session_state["active_page"] = PAGE_NEW_ALERT
            else:
                st.session_state["active_page"] = PAGE_ACTIVE_ALERTS
        elif render_events_only:
            st.session_state["active_page"] = PAGE_ALERT_HISTORY

        if not render_events_only:
            st.markdown(
                "<p style='font-size:0.8rem;font-weight:600;color:#94a3b8;margin-bottom:8px;text-transform:uppercase;letter-spacing:0.05em;'>Navigation</p>",
                unsafe_allow_html=True,
            )
            for page_name in pages:
                is_active = st.session_state["active_page"] == page_name
                if st.button(
                    page_name,
                    key=f"nav_btn_{page_name}",
                    type="primary" if is_active else "secondary",
                    use_container_width=True,
                ):
                    st.session_state["active_page"] = page_name
                    st.rerun()

        selected_page = st.session_state["active_page"]

        if settings.app_password.strip() and role == AuthRole.ADMIN:
            st.divider()
            if st.button("🚪 Logout", use_container_width=True):
                clear_auth_cookie()
                st.session_state.pop("auth_token", None)
                st.session_state["just_logged_out"] = True
                if "token" in st.query_params:
                    st.query_params.clear()
                st.rerun()

    if selected_page == PAGE_NEW_ALERT:
        render_new_alert_view(settings, repository, dispatcher)
    elif selected_page == PAGE_ALERT_HISTORY:
        render_events_view(repository, role=role)
    else:
        render_active_alerts_view(repository, dispatcher, role)
