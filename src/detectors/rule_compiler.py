"""Übersetzt natürlichsprachliche Überwachungswünsche per KI (oder Heuristik-Fallback) in AlertRules."""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime

from src.config.constants import DEFAULT_CHECK_INTERVAL_MINUTES, DEFAULT_COOLDOWN_MINUTES
from src.detectors.comparators import parse_localized_float
from src.detectors.llm_gateway import AlertLLMGateway, call_llm_structured
from src.domain.enums import (
    AiBrainTier,
    ChannelType,
    ComparisonOperator,
    DetectorType,
    RuleStatus,
    TriggerMode,
    WeatherMetric,
)
from src.domain.models import AlertRule, ThresholdSpec
from src.domain.schemas import CompiledAlertDraft
from src.security.sanitization import (
    validate_check_interval,
    validate_css_selector,
    validate_json_path,
    validate_optional_email,
    validate_rule_title,
    validate_search_query,
    validate_user_prompt,
)
from src.security.ssrf_guard import validate_safe_external_url

logger = logging.getLogger(__name__)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_CITY_PREPOSITION_RE = re.compile(
    r"\b(?:in|für|fuer|bei|ort)\s+([A-ZÄÖÜa-zäöüß][A-ZÄÖÜa-zäöüß\-\s]{1,35}?)(?=\s+(?:via|über|ueber|unter|ab|bei|sobald|wenn|erreicht|steigt|fällt|faellt|oder|und|,|\.)|$)",
    re.IGNORECASE,
)
_VALUE_CHANGE_HINT_RE = re.compile(
    r"\b(?:ändert|aendert|verändert|veraendert|änderung|aenderung|wechselt|changes|changed|change)\b",
    re.IGNORECASE,
)
_DIRECTIONAL_THRESHOLD_RE = re.compile(
    r"(?:>=|<=|>|<|==|!=|\b(?:über|ueber|unter|mindestens|maximal|höchstens|hoechstens|"
    r"steigt|fällt|faellt|sinkt|erreicht|überschreitet|ueberschreitet|unterschreitet|"
    r"above|below|at\s+least|at\s+most|less\s+than|greater\s+than|under|over|drops|rises|exceeds)\b)",
    re.IGNORECASE,
)


def is_pure_value_change_intent(*texts: str) -> bool:
    """True, wenn die Beschreibung eine reine Wertänderung ohne Schwellenwert/Richtung beschreibt."""
    combined = " ".join(t.strip() for t in texts if t and t.strip())
    if not combined:
        return False
    return bool(_VALUE_CHANGE_HINT_RE.search(combined)) and not bool(
        _DIRECTIONAL_THRESHOLD_RE.search(combined)
    )


def utc_now_iso() -> str:
    """Liefert den aktuellen UTC-Zeitstempel im ISO-8601-Format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _coerce_enum(enum_cls: type, raw: str, default: object) -> object:
    cleaned = (raw or "").strip().lower()
    for item in enum_cls:
        if item.value == cleaned:
            return item
    return default


def _detect_currency_unit(lower_prompt: str) -> str:
    if "€" in lower_prompt or "euro" in lower_prompt or " eur" in lower_prompt:
        return "€"
    if "$" in lower_prompt or "usd" in lower_prompt or "dollar" in lower_prompt:
        return "$"
    if "£" in lower_prompt or "gbp" in lower_prompt:
        return "£"
    if "chf" in lower_prompt:
        return "CHF"
    if "%" in lower_prompt or "prozent" in lower_prompt:
        return "%"
    return ""


class AlertRuleCompiler:
    """Kompiliert Freitext-Aufträge in saubere, validierte `AlertRule`-Objekte."""

    def __init__(
        self,
        llm_gateway: AlertLLMGateway | None = None,
        compiler_prompt: str = "",
    ) -> None:
        self._llm = llm_gateway
        self._compiler_prompt = compiler_prompt

    def compile_from_prompt(
        self,
        user_prompt: str,
        notify_email: str = "",
        *,
        ai_tier: AiBrainTier = AiBrainTier.STANDARD,
        ai_allow_paid: bool = False,
    ) -> CompiledAlertDraft:
        """Erzeugt einen strukturierten Regel-Entwurf per KI oder lokaler Heuristik."""
        _ = notify_email
        clean_prompt = validate_user_prompt(user_prompt)
        if self._llm is not None:
            try:
                draft = call_llm_structured(
                    self._llm,
                    prompt=f"Benutzerwunsch:\n{clean_prompt}",
                    system_instruction=self._compiler_prompt or "Übersetze den Wunsch in eine präzise Alert-Regel.",
                    schema_cls=CompiledAlertDraft,
                    tier=ai_tier.value,
                    allow_paid=ai_allow_paid,
                )
                if (
                    draft.detector_type == DetectorType.PRICE_THRESHOLD.value
                    and draft.target_value is not None
                ):
                    if is_pure_value_change_intent(clean_prompt, draft.condition_description):
                        return draft.model_copy(update={"target_value": None})
                    if draft.trigger_mode == TriggerMode.ON_STATE_CHANGE.value:
                        return draft.model_copy(update={"trigger_mode": TriggerMode.ON_NEW_EXTREME.value})
                return draft
            except Exception as exc:
                logger.warning("KI-Regel-Compiler fehlgeschlagen (%s), nutze Heuristik-Fallback: %s", type(exc).__name__, exc)
        return self._heuristic_draft(clean_prompt)

    @staticmethod
    def build_validated_rule(
        draft: CompiledAlertDraft,
        user_prompt: str,
        notify_email: str = "",
        notify_on_first_match: bool = True,
        cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
        existing_id: str | None = None,
        ai_tier: AiBrainTier = AiBrainTier.STANDARD,
        ai_allow_paid: bool = False,
    ) -> AlertRule:
        """Baut aus einem Entwurf eine vollständig validierte, sofort ausführbare `AlertRule`."""
        clean_prompt = validate_user_prompt(user_prompt)
        clean_title = validate_rule_title(draft.title or clean_prompt[:80])
        clean_email = validate_optional_email(notify_email)
        clean_url = validate_safe_external_url(draft.target_url) if draft.target_url.strip() else ""

        detector = _coerce_enum(DetectorType, draft.detector_type, DetectorType.WEB_SEARCH)
        trigger = _coerce_enum(TriggerMode, draft.trigger_mode, TriggerMode.ON_STATE_CHANGE)
        metric = _coerce_enum(WeatherMetric, draft.weather_metric, WeatherMetric.TEMPERATURE_C)
        operator = _coerce_enum(ComparisonOperator, draft.operator, ComparisonOperator.GTE)

        interval = validate_check_interval(
            max(1, min(1440, int(draft.suggested_interval_minutes or DEFAULT_CHECK_INTERVAL_MINUTES)))
        )
        now_iso = utc_now_iso()

        threshold = ThresholdSpec(
            location_name=draft.location_name.strip()[:100],
            weather_metric=metric,  # type: ignore[arg-type]
            operator=operator,  # type: ignore[arg-type]
            target_value=draft.target_value,
            unit=draft.unit.strip()[:20],
            css_selector=validate_css_selector(draft.css_selector),
            json_path=validate_json_path(draft.json_path),
            extreme_step=max(0.0, float(draft.extreme_step or 0.0)),
        )

        return AlertRule(
            id=existing_id or uuid.uuid4().hex[:12],
            title=clean_title,
            user_prompt=clean_prompt,
            detector_type=detector,  # type: ignore[arg-type]
            status=RuleStatus.ACTIVE,
            search_query=validate_search_query(draft.search_query),
            target_url=clean_url,
            condition_description=(draft.condition_description or clean_prompt).strip()[:500],
            threshold=threshold,
            trigger_mode=trigger,  # type: ignore[arg-type]
            check_interval_minutes=interval,
            cooldown_minutes=max(0, int(cooldown_minutes)),
            notify_on_first_match=notify_on_first_match,
            notify_email=clean_email,
            channels=(ChannelType.EMAIL,),
            ai_tier=ai_tier,
            ai_allow_paid=bool(ai_allow_paid),
            next_check_at=now_iso,
            created_at=now_iso,
            updated_at=now_iso,
        )

    @staticmethod
    def _heuristic_draft(prompt: str) -> CompiledAlertDraft:
        """Deterministischer Offline-Fallback für Wetter-, Preis-/Flug-, URL- und Angebots-Wächter."""
        lower = prompt.lower()
        url_match = _URL_IN_TEXT_RE.search(prompt)
        found_url = url_match.group(0).rstrip(".,;)") if url_match else ""
        detected_unit = _detect_currency_unit(lower)
        op = "<=" if any(w in lower for w in ("unter", "kleiner", "maximal", "bis ", "sinkt", "fällt", "faellt", "<=")) else ">="

        if any(w in lower for w in ("temperatur", "grad", "°c", "wetter", "frost", "hitze", "wind")):
            city_match = _CITY_PREPOSITION_RE.search(prompt)
            city = city_match.group(1).strip() if city_match else "Berlin"
            wx_val = parse_localized_float(prompt, "°C", strict_unit=True)
            if wx_val is None:
                wx_val = parse_localized_float(prompt)
            target = wx_val if wx_val is not None else 20.0
            return CompiledAlertDraft(
                title=f"Weather Alert: {city} ({op} {target:g} °C)",
                detector_type=DetectorType.WEATHER_THRESHOLD.value,
                condition_description=prompt,
                location_name=city,
                weather_metric=WeatherMetric.TEMPERATURE_C.value,
                operator=op,
                target_value=target,
                unit="°C",
                trigger_mode=TriggerMode.ON_STATE_CHANGE.value,
                suggested_interval_minutes=15,
            )

        is_apartment_search = any(w in lower for w in ("wohnung", "mietwohnung", "immobilie", "inserat", "kleinanzeigen"))
        is_price_or_flight = any(
            w in lower for w in ("preis", "flug", "flight", "ryanair", "kurs", "aktie", "etf", "goldpreis", "bitcoin", "beitragssatz")
        )
        price_val = (
            parse_localized_float(prompt, detected_unit, strict_unit=True)
            if detected_unit
            else parse_localized_float(prompt)
        )
        if not is_apartment_search and (
            (found_url and price_val is not None and (detected_unit or is_price_or_flight))
            or (is_price_or_flight and (price_val is not None or is_pure_value_change_intent(prompt)))
        ):
            target_val = None if is_pure_value_change_intent(prompt) else price_val
            clean_query = _URL_IN_TEXT_RE.sub("", prompt).strip()[:160]
            title_val = f" ({op} {target_val:g} {detected_unit})".replace("  )", ")") if target_val is not None else ""
            return CompiledAlertDraft(
                title=f"Price Alert{title_val}" if found_url else f"{clean_query[:65]}{title_val}"[:90],
                detector_type=DetectorType.PRICE_THRESHOLD.value,
                condition_description=prompt,
                search_query="" if found_url else clean_query,
                target_url=found_url,
                operator=op,
                target_value=target_val,
                unit=detected_unit or ("€" if "flug" in lower or "ryanair" in lower else ""),
                trigger_mode=(
                    TriggerMode.ON_NEW_EXTREME.value
                    if target_val is not None
                    else TriggerMode.ON_STATE_CHANGE.value
                ),
                suggested_interval_minutes=30,
            )

        if found_url:
            return CompiledAlertDraft(
                title=f"Page Change: {found_url[:55]}",
                detector_type=DetectorType.PAGE_CHANGE.value,
                condition_description=prompt,
                target_url=found_url,
                trigger_mode=TriggerMode.ON_STATE_CHANGE.value,
                suggested_interval_minutes=15,
            )

        return CompiledAlertDraft(
            title=prompt[:75],
            detector_type=DetectorType.WEB_SEARCH.value,
            condition_description=prompt,
            search_query=prompt[:160],
            trigger_mode=TriggerMode.EVERY_NEW_ITEM.value,
            suggested_interval_minutes=30,
        )
