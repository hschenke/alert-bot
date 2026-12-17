"""Gemockte Unit-Tests für `ai_brain`-Adapter, Per-Alert Tier-Routing, Fallbacks & UI."""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

import ai_brain
import pytest
from ai_brain import (
    BrainAuthError,
    BrainCitation,
    BrainFetchedPage,
    BrainProviderError,
    BrainSearchResult,
    BrainTier,
    BrainVersionStatus,
    ExecutionMode,
    ModelPreference,
    PaidSearchMode,
    ScrapeMode,
    ToolCategory,
    ToolSelectionMode,
    build_stale_version_warning,
    format_version_caption,
    select_tools_for_search_policy,
)
from ai_brain.catalog import build_default_sequences, build_default_tools
from pydantic import BaseModel
from src.__version__ import __version__
from src.config.settings import AppSettings
from src.detectors.brain_profile import (
    TASK_ALERT_EVAL,
    TASK_ALERT_SEARCH,
    TASK_ALERT_SEARCH_ESCALATED,
    build_alert_bot_app_profile,
    ensure_app_profile_registered,
    load_ai_brain_version_status,
    reset_profile_registration_cache,
)
from src.detectors.engine import AlertEvaluationEngine
from src.detectors.http_client import SafeHttpFetcher, SafeHttpResponse
from src.detectors.llm_gateway import (
    BrainAlertGateway,
    GeminiAlertGateway,
    create_alert_llm_gateway,
    resolve_brain_tier,
)
from src.detectors.search_provider import (
    BrainWebSearchProvider,
    FreeWebSearchProvider,
    create_web_search_provider,
)
from src.domain.enums import (
    AiBrainTier,
    ComparisonOperator,
    DetectorType,
    RuleStatus,
    TriggerMode,
)
from src.domain.exceptions import LLMProviderError
from src.domain.models import AlertEvent, AlertRule, DiscoveredItem, ThresholdSpec
from src.domain.schemas import (
    AiChangeEvaluation,
    AiMetricExtraction,
    AiSearchEvaluation,
    CompiledAlertDraft,
)
from src.security.sanitization import compute_item_fingerprint
from src.storage.repository import SqlAlertRepository
from src.storage.sqlite_executor import SqliteExecutor
from src.ui.views.new_alert_view import _build_compiler
from streamlit.testing.v1 import AppTest

SchemaT = TypeVar("SchemaT", bound=BaseModel)
ENTRYPOINT = Path(__file__).resolve().parent.parent / "streamlit_app.py"


@pytest.fixture(autouse=True)
def _reset_brain_profile_cache() -> Any:
    reset_profile_registration_cache()
    yield
    reset_profile_registration_cache()


class _FakeBrainSession:
    """Kontextmanager-Stub für `ai_brain.connect()` mit Aufzeichnung aller Aufrufe."""

    def __init__(
        self,
        *,
        structured_result: BaseModel | None = None,
        structured_error: Exception | None = None,
        search_result: BrainSearchResult | None = None,
        search_error: Exception | None = None,
        fetched_page: BrainFetchedPage | None = None,
        version_status: BrainVersionStatus | None = None,
        register_error: Exception | None = None,
    ) -> None:
        self.structured_result = structured_result
        self.structured_error = structured_error
        self.search_result = search_result
        self.search_error = search_error
        self.fetched_page = fetched_page
        self.version_status = version_status or BrainVersionStatus(
            installed_version="0.45.1",
            latest_version="0.45.1",
            is_up_to_date=True,
            status="Up to date",
        )
        self.register_error = register_error
        self.entered = False
        self.exited = False
        self.structured_calls: list[dict[str, Any]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.fetch_calls: list[str] = []
        self.registered_profiles: list[Any] = []

    def __enter__(self) -> _FakeBrainSession:
        self.entered = True
        return self

    def __exit__(self, *args: object) -> None:
        self.exited = True

    def register_app_profile(self, profile: Any) -> Any:
        if self.register_error is not None:
            raise self.register_error
        self.registered_profiles.append(profile)
        return profile

    def get_version_status(self) -> BrainVersionStatus:
        return self.version_status

    def fetch_page(self, url: str) -> BrainFetchedPage:
        self.fetch_calls.append(url)
        assert self.fetched_page is not None
        return self.fetched_page

    def generate_structured(
        self,
        prompt: str,
        schema_cls: type[SchemaT],
        *,
        tier: BrainTier | str = BrainTier.FREE,
        system_instruction: str = "",
        task: str | None = None,
    ) -> tuple[SchemaT, str]:
        self.structured_calls.append(
            {
                "prompt": prompt,
                "schema_cls": schema_cls,
                "tier": tier,
                "system_instruction": system_instruction,
                "task": task,
            }
        )
        if self.structured_error is not None:
            raise self.structured_error
        assert self.structured_result is not None
        return self.structured_result, "fake-free-model"  # type: ignore[return-value]

    def search(
        self,
        query: str,
        *,
        tier: BrainTier | str = BrainTier.FREE,
        max_results: int = 8,
        task: str | None = None,
    ) -> BrainSearchResult:
        self.search_calls.append(
            {
                "query": query,
                "tier": tier,
                "max_results": max_results,
                "task": task,
            }
        )
        if self.search_error is not None:
            raise self.search_error
        assert self.search_result is not None
        return self.search_result


class _FakeFallbackGateway:
    """Stub für Gemini-Fallback bei `BrainError`."""

    def __init__(
        self,
        *,
        structured_result: BaseModel | None = None,
        grounded_result: BaseModel | None = None,
    ) -> None:
        self.structured_result = structured_result
        self.grounded_result = grounded_result
        self.structured_calls: list[tuple[str, str, type]] = []
        self.grounded_calls: list[tuple[str, str, type]] = []

    def generate_structured(
        self,
        prompt: str,
        system_instruction: str,
        schema_cls: type[SchemaT],
        *,
        tier: str = "free",
    ) -> SchemaT:
        _ = tier
        self.structured_calls.append((prompt, system_instruction, schema_cls))
        assert self.structured_result is not None
        return self.structured_result  # type: ignore[return-value]

    def generate_grounded_structured(
        self,
        prompt: str,
        system_instruction: str,
        schema_cls: type[SchemaT],
        *,
        tier: str = "free",
    ) -> SchemaT:
        _ = tier
        self.grounded_calls.append((prompt, system_instruction, schema_cls))
        assert self.grounded_result is not None
        return self.grounded_result  # type: ignore[return-value]


class _NoopNotifier:
    def dispatch_event(self, rule: AlertRule, event: AlertEvent) -> tuple[tuple[str, ...], bool]:
        return (), True


class _StubHttpFetcher(SafeHttpFetcher):
    def __init__(self, body: str = "") -> None:
        self._body = body

    def fetch(self, url: str, headers: dict[str, str] | None = None) -> SafeHttpResponse:
        return SafeHttpResponse(url, 200, "text/html", self._body, 5)

    def post(
        self,
        url: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> SafeHttpResponse:
        return self.fetch(url, headers=headers)


class TestBrainAlertGateway:
    def test_resolve_brain_tier_normalizes_current_and_legacy_values(self) -> None:
        assert resolve_brain_tier(None) == BrainTier.FREE
        assert resolve_brain_tier("") == BrainTier.FREE
        assert resolve_brain_tier("free") == BrainTier.FREE
        assert resolve_brain_tier("paid") == BrainTier.PAID
        assert resolve_brain_tier(BrainTier.PAID) == BrainTier.PAID
        assert resolve_brain_tier("fast") == BrainTier.FREE
        assert resolve_brain_tier("standard") == BrainTier.PAID
        assert resolve_brain_tier("deep") == BrainTier.PAID
        assert resolve_brain_tier("unknown_value") == BrainTier.FREE

    def test_generate_structured_uses_free_default_and_explicit_paid_tier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expected = CompiledAlertDraft(
            title="Goldpreis unter 2400 €",
            detector_type="price_threshold",
            condition_description="Goldpreis <= 2400 €",
        )
        fake_brain = _FakeBrainSession(structured_result=expected)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        result_default = BrainAlertGateway().generate_structured(
            prompt="Überwache Goldpreis",
            system_instruction="Kompiliere präzise.",
            schema_cls=CompiledAlertDraft,
        )
        assert result_default == expected
        assert fake_brain.entered and fake_brain.exited
        assert fake_brain.structured_calls[0]["tier"] == BrainTier.FREE

        result_paid = BrainAlertGateway().generate_structured(
            prompt="Überwache Goldpreis Paid",
            system_instruction="Kompiliere präzise.",
            schema_cls=CompiledAlertDraft,
            tier="paid",
        )
        assert result_paid == expected
        assert fake_brain.structured_calls[1]["tier"] == BrainTier.PAID

    def test_generate_structured_falls_back_to_gemini_on_brain_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expected = CompiledAlertDraft(
            title="Fallback-Regel",
            detector_type="web_search",
            condition_description="Gemini Fallback",
        )
        fake_brain = _FakeBrainSession(structured_error=BrainProviderError("all models busy"))
        fallback = _FakeFallbackGateway(structured_result=expected)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        result = BrainAlertGateway(fallback_gateway=fallback).generate_structured(
            prompt="Überwache Wohnungen",
            system_instruction="Kompiliere.",
            schema_cls=CompiledAlertDraft,
        )

        assert result == expected
        assert len(fallback.structured_calls) == 1

    def test_generate_structured_wraps_brain_error_without_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_brain = _FakeBrainSession(structured_error=BrainProviderError("all free models busy"))
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        with pytest.raises(LLMProviderError, match="AI-Brain Strukturanalyse fehlgeschlagen"):
            BrainAlertGateway().generate_structured("prompt", "sys", CompiledAlertDraft)

    def test_generate_grounded_structured_applies_same_tier_to_search_and_llm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="Goldpreis Euro Feinunze",
            tier=BrainTier.PAID,
            citations=[
                BrainCitation(
                    url="https://finance.example.com/gold",
                    title="Goldpreis aktuell",
                    snippet="Aktueller Goldpreis liegt bei 2.350,50 € je Feinunze.",
                ),
                BrainCitation(
                    url="javascript:alert(1)",
                    title="XSS Versuch",
                    snippet="Bösartiger Link",
                ),
            ],
        )
        expected = AiMetricExtraction(
            value_found=True,
            numeric_value=2350.5,
            unit="€",
            context_summary="Goldpreis aktuell",
            source_url="https://finance.example.com/gold",
        )
        fake_brain = _FakeBrainSession(search_result=search_res, structured_result=expected)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        result = BrainAlertGateway().generate_grounded_structured(
            prompt="Kennzahl / Asset: Goldpreis Euro Feinunze\nZiel: <= 2400 €",
            system_instruction="Extrahiere exakt.",
            schema_cls=AiMetricExtraction,
            tier="paid",
        )

        assert result == expected
        assert fake_brain.entered and fake_brain.exited
        assert fake_brain.search_calls[0]["query"] == "Goldpreis Euro Feinunze"
        assert fake_brain.search_calls[0]["tier"] == BrainTier.PAID

        synth_call = fake_brain.structured_calls[0]
        assert synth_call["tier"] == BrainTier.PAID
        assert "https://finance.example.com/gold" in synth_call["prompt"]
        assert "javascript:" not in synth_call["prompt"]

    def test_generate_grounded_structured_falls_back_on_synthesis_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="Wohnungen Berlin",
            tier=BrainTier.FREE,
            citations=[
                BrainCitation(
                    url="https://immo.example.com/1",
                    title="Wohnung Berlin-Mitte",
                    snippet="Frei ab sofort, 1.250,00 € warm",
                )
            ],
        )
        fake_brain = _FakeBrainSession(
            search_result=search_res,
            structured_error=BrainProviderError("quota exhausted"),
        )
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        eval_res = BrainAlertGateway().generate_grounded_structured(
            prompt="Suchfokus: Wohnungen Berlin",
            system_instruction="Suche Angebote.",
            schema_cls=AiSearchEvaluation,
        )
        assert eval_res.condition_met is True
        assert len(eval_res.matches) == 1
        assert eval_res.matches[0].url == "https://immo.example.com/1"

        metric_res = BrainAlertGateway().generate_grounded_structured(
            prompt="Kennzahl / Asset: Miete Berlin",
            system_instruction="Extrahiere Zahl.",
            schema_cls=AiMetricExtraction,
        )
        assert metric_res.value_found is True
        assert metric_res.numeric_value == 1250.0
        assert metric_res.source_url == "https://immo.example.com/1"

        with pytest.raises(LLMProviderError, match="KI-Synthese fehlgeschlagen"):
            BrainAlertGateway().generate_grounded_structured(
                prompt="Suchfokus: Unbekanntes Schema",
                system_instruction="Prüfe Änderung.",
                schema_cls=AiChangeEvaluation,
            )

    def test_generate_grounded_structured_uses_gemini_fallback_on_connect_brain_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail_connect() -> _FakeBrainSession:
            raise BrainAuthError("invalid key")

        monkeypatch.setattr(ai_brain, "connect", _fail_connect)

        expected = AiSearchEvaluation(condition_met=False, summary="Fallback-OK", matches=[])
        fallback = _FakeFallbackGateway(grounded_result=expected)
        assert (
            BrainAlertGateway(fallback_gateway=fallback).generate_grounded_structured(
                "prompt", "sys", AiSearchEvaluation
            )
            == expected
        )
        assert len(fallback.grounded_calls) == 1

        with pytest.raises(LLMProviderError, match="AI-Brain Websuche fehlgeschlagen"):
            BrainAlertGateway().generate_grounded_structured("prompt", "sys", AiSearchEvaluation)

    def test_brain_gateway_lazy_resolves_gemini_fallback_from_settings_on_brain_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        expected = CompiledAlertDraft(
            title="Gemini Lazy Fallback",
            detector_type="web_search",
            condition_description="Aus Gemini erzeugt",
        )
        fake_brain = _FakeBrainSession(structured_error=BrainProviderError("brain unavailable"))
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)
        monkeypatch.setattr(GeminiAlertGateway, "_create_client", staticmethod(lambda _k: object()))
        monkeypatch.setattr(
            GeminiAlertGateway,
            "generate_structured",
            lambda self, prompt, system_instruction, schema_cls, **kw: expected,
        )

        gw = create_alert_llm_gateway(AppSettings(gemini_api_key="AIzaFakeKey12345"))
        assert isinstance(gw, BrainAlertGateway)
        assert gw.generate_structured("prompt", "sys", CompiledAlertDraft) == expected


class TestBrainWebSearchProvider:
    def test_maps_citations_sanitizes_urls_deduplicates_and_uses_alert_tier(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="BKK firmus Zusatzbeitrag",
            tier=BrainTier.FREE,
            citations=[
                BrainCitation(
                    url="https://www.bkk-firmus.de/beitraege",
                    title="BKK firmus Beitragssatz",
                    snippet="Der Zusatzbeitrag liegt aktuell bei 2,18 %.",
                ),
                BrainCitation(
                    url="https://www.bkk-firmus.de/beitraege",
                    title="BKK firmus Beitragssatz",
                    snippet="Duplikat derselben Quelle",
                ),
                BrainCitation(
                    url="javascript:alert(1)",
                    title="Unsicherer Treffer",
                    snippet="URL muss bereinigt werden",
                ),
            ],
        )
        fake_brain = _FakeBrainSession(search_result=search_res)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        provider = BrainWebSearchProvider(http_fetcher=_StubHttpFetcher())
        items = provider.search("BKK firmus Zusatzbeitrag", max_results=5, tier="free")

        assert fake_brain.entered and fake_brain.exited
        assert fake_brain.search_calls == [
            {
                "query": "BKK firmus Zusatzbeitrag",
                "tier": BrainTier.FREE,
                "max_results": 5,
                "task": TASK_ALERT_SEARCH,
            }
        ]
        assert len(items) == 2
        assert items[0].url == "https://www.bkk-firmus.de/beitraege"
        assert items[0].fingerprint == compute_item_fingerprint(
            "https://www.bkk-firmus.de/beitraege",
            "BKK firmus Beitragssatz",
        )
        assert items[0].summary == "Der Zusatzbeitrag liegt aktuell bei 2,18 %."
        assert items[1].title == "Unsicherer Treffer"
        assert items[1].url == ""

    def test_empty_query_returns_empty_without_connecting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called = False

        def _should_not_connect() -> _FakeBrainSession:
            nonlocal called
            called = True
            raise AssertionError("connect darf bei leerer Query nicht gerufen werden")

        monkeypatch.setattr(ai_brain, "connect", _should_not_connect)
        assert BrainWebSearchProvider().search("   ") == []
        assert called is False

    def test_falls_back_to_free_search_provider_on_brain_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_brain = _FakeBrainSession(search_error=BrainProviderError("search down"))
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        fallback_items = [
            DiscoveredItem(
                fingerprint="fp_fallback",
                title="Fallback-Treffer",
                url="https://fallback.example.com/item",
                summary="Vom FreeWebSearchProvider geliefert",
            )
        ]

        class _StubFallback:
            def __init__(self) -> None:
                self.queries: list[tuple[str, int]] = []

            def search(self, query: str, max_results: int = 10) -> list[DiscoveredItem]:
                self.queries.append((query, max_results))
                return fallback_items

        fallback = _StubFallback()
        provider = BrainWebSearchProvider(fallback_provider=fallback)
        items = provider.search("Goldpreis aktuell", max_results=6)

        assert items == fallback_items
        assert fallback.queries == [("Goldpreis aktuell", 6)]


class TestFactoriesAndPerAlertPropagation:
    def test_llm_gateway_factory_prefers_brain_then_gemini_then_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings_with_gemini = AppSettings(gemini_api_key="AIzaFakeKey12345")
        settings_empty = AppSettings(gemini_api_key="")

        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        gw_with_fb = create_alert_llm_gateway(settings_with_gemini)
        gw_no_fb = create_alert_llm_gateway(settings_empty)
        assert isinstance(gw_with_fb, BrainAlertGateway)
        assert isinstance(gw_no_fb, BrainAlertGateway)
        assert gw_with_fb._settings == settings_with_gemini

        monkeypatch.setattr(ai_brain, "is_configured", lambda: False)
        monkeypatch.setattr(GeminiAlertGateway, "_create_client", staticmethod(lambda _k: object()))
        assert isinstance(create_alert_llm_gateway(settings_with_gemini), GeminiAlertGateway)
        assert create_alert_llm_gateway(settings_empty) is None

    def test_search_provider_factory_switches_cleanly_on_brain_configuration(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        http = _StubHttpFetcher()

        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        assert isinstance(create_web_search_provider(http), BrainWebSearchProvider)

        monkeypatch.setattr(ai_brain, "is_configured", lambda: False)
        assert isinstance(create_web_search_provider(http), FreeWebSearchProvider)

    def test_engine_propagates_alert_tier_equally_to_search_and_llm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="Wohnung Berlin",
            tier=BrainTier.PAID,
            citations=[
                BrainCitation(
                    url="https://immo.example.com/1",
                    title="3-Zimmer Berlin",
                    snippet="1.200 € warm",
                )
            ],
        )
        eval_res = AiSearchEvaluation(condition_met=True, summary="1 Wohnung gefunden", matches=[])
        fake_brain = _FakeBrainSession(search_result=search_res, structured_result=eval_res)
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        monkeypatch.setattr(ai_brain, "connect", lambda: fake_brain)

        repo = SqlAlertRepository(SqliteExecutor(":memory:"))
        try:
            rule = AlertRule(
                id="paid_tier_rule",
                title="Wohnungen Berlin",
                user_prompt="3-Zimmer Wohnung Berlin",
                detector_type=DetectorType.WEB_SEARCH,
                search_query="Wohnung Berlin",
                trigger_mode=TriggerMode.EVERY_NEW_ITEM,
                ai_tier=AiBrainTier.PAID,
                created_at="2026-12-01T10:00:00+00:00",
                updated_at="2026-12-01T10:00:00+00:00",
            )
            repo.upsert_rule(rule)
            engine = AlertEvaluationEngine(AppSettings(), repo, _NoopNotifier(), http_fetcher=_StubHttpFetcher())
            engine.evaluate_rule(rule)

            assert len(fake_brain.search_calls) == 1
            assert fake_brain.search_calls[0]["tier"] == BrainTier.PAID
            assert len(fake_brain.structured_calls) == 1
            assert fake_brain.structured_calls[0]["tier"] == BrainTier.PAID
        finally:
            repo.close()

    def test_engine_and_compiler_wire_brain_and_fallback_automatically(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = SqlAlertRepository(SqliteExecutor(":memory:"))
        try:
            http = _StubHttpFetcher()

            monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
            engine_brain = AlertEvaluationEngine(AppSettings(), repo, _NoopNotifier(), http_fetcher=http)
            assert isinstance(engine_brain._llm, BrainAlertGateway)
            assert isinstance(engine_brain._search_provider, BrainWebSearchProvider)
            assert isinstance(engine_brain._web_search._search_provider, BrainWebSearchProvider)
            assert isinstance(engine_brain._price._search_provider, BrainWebSearchProvider)
            assert isinstance(engine_brain._weather._search_provider, BrainWebSearchProvider)
            assert isinstance(_build_compiler(AppSettings())._llm, BrainAlertGateway)

            monkeypatch.setattr(ai_brain, "is_configured", lambda: False)
            engine_fallback = AlertEvaluationEngine(AppSettings(), repo, _NoopNotifier(), http_fetcher=http)
            assert engine_fallback._llm is None
            assert isinstance(engine_fallback._search_provider, FreeWebSearchProvider)
            assert _build_compiler(AppSettings())._llm is None
        finally:
            repo.close()


class TestPerAlertAiBrainOptionsUI:
    @staticmethod
    def _configure_env(monkeypatch: pytest.MonkeyPatch, db_file: Path) -> None:
        monkeypatch.setenv("SQLITE_PATH", str(db_file))
        monkeypatch.setenv("TURSO_URL", "")
        monkeypatch.setenv("TURSO_KEY", "")
        monkeypatch.setenv("AI_BRAIN_KEY", "")
        monkeypatch.setenv("APP_PASSWORD", "")
        monkeypatch.setenv("GEMINI_API_KEY", "")
        monkeypatch.setenv("WORKER_MODE", "github")

    def test_settings_page_is_completely_removed_and_ai_options_live_in_each_alert(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        db_file = tmp_path / "per_alert_ai.db"
        self._configure_env(monkeypatch, db_file)

        # Seed eine bestehende Regel mit Standard-Default
        repo = SqlAlertRepository(SqliteExecutor(db_file))
        try:
            repo.upsert_rule(
                AlertRule(
                    id="r_ai_1",
                    title="Goldpreis",
                    user_prompt="Goldpreis unter 2400 €",
                    detector_type=DetectorType.PRICE_THRESHOLD,
                    status=RuleStatus.ACTIVE,
                    search_query="Goldpreis Euro Feinunze",
                    threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=2400.0, unit="€"),
                    created_at="2026-12-01T10:00:00+00:00",
                    updated_at="2026-12-01T10:00:00+00:00",
                )
            )
        finally:
            repo.close()

        at = AppTest.from_file(ENTRYPOINT).run()
        assert not at.exception

        # Settings-Page existiert restlos nicht mehr in der Navigation
        sidebar_labels = [b.label for b in at.sidebar.button]
        assert not any("Settings" in lbl for lbl in sidebar_labels)
        assert len(sidebar_labels) == 3

        # Active Alert Card zeigt Default-Badge "🧠 Free"
        assert any("🧠 Free" in c.value for c in at.caption)
        assert not any("· Free" in c.value or "· Paid" in c.value for c in at.caption)

        # Edit Alert: kompakte AI-Brain-Option (Free/Paid) ändern & speichern
        at = at.button(key="edit_r_ai_1").click().run()
        assert not at.exception
        edit_tier_box = at.selectbox(key="ed_r_ai_1_ai_tier")
        assert edit_tier_box.value == AiBrainTier.FREE
        assert list(edit_tier_box.options) == ["Free", "Paid"]
        assert not any(c.key == "ed_r_ai_1_ai_paid" for c in at.checkbox)

        edit_tier_box.select(AiBrainTier.PAID)
        at = at.button(key="ed_r_ai_1_save").click().run()
        assert not at.exception
        assert any("🧠 Paid" in c.value for c in at.caption)

        verify_repo = SqlAlertRepository(SqliteExecutor(db_file))
        try:
            updated = verify_repo.get_rule("r_ai_1")
            assert updated is not None
            assert updated.ai_tier == AiBrainTier.PAID
        finally:
            verify_repo.close()

        # New Alert View: Free ist Default, 2 Optionen (Free, Paid)
        new_btn = next(b for b in at.sidebar.button if "New Alert" in b.label)
        at = new_btn.click().run()
        assert not at.exception
        new_tier_box = at.selectbox(key="new_alert_ai_tier")
        assert new_tier_box.value == AiBrainTier.FREE
        assert list(new_tier_box.options) == ["Free", "Paid"]
        assert not any(c.key == "new_alert_ai_paid" for c in at.checkbox)


class TestAlertBotAppProfileAndTaskRouting:
    def test_app_profile_spec_and_tool_filtering(self) -> None:
        profile = build_alert_bot_app_profile()
        assert profile is not None
        assert profile.app_id == "alert-bot"
        assert profile.display_name == "Alert-Bot"
        assert profile.icon == "🚨"
        assert profile.app_version == __version__
        assert [t.task_id for t in profile.tasks] == [
            TASK_ALERT_SEARCH,
            TASK_ALERT_SEARCH_ESCALATED,
            TASK_ALERT_EVAL,
        ]

        search_task = profile.get_task(TASK_ALERT_SEARCH)
        escalated_task = profile.get_task(TASK_ALERT_SEARCH_ESCALATED)
        eval_task = profile.get_task(TASK_ALERT_EVAL)
        assert search_task is not None
        assert escalated_task is not None
        assert eval_task is not None

        assert search_task.search.allowed_categories == [
            ToolCategory.WEB_SEARCH,
            ToolCategory.NEWS_SEARCH,
        ]
        assert search_task.search.max_search_tools == 2
        assert search_task.search.selection_mode == ToolSelectionMode.PRIORITY
        assert search_task.search.allow_trailing_tools is False
        assert search_task.search.scrape_mode == ScrapeMode.OFF
        assert search_task.search.paid_search == PaidSearchMode.OFF
        assert search_task.search.default_source_scope is None

        assert escalated_task.search.allowed_categories == search_task.search.allowed_categories
        assert escalated_task.search.max_search_tools == 2
        assert escalated_task.search.selection_mode == ToolSelectionMode.PRIORITY
        assert escalated_task.search.allow_trailing_tools is False
        assert escalated_task.search.scrape_mode == ScrapeMode.OFF
        assert escalated_task.search.paid_search == PaidSearchMode.FREE_FIRST
        assert escalated_task.search.default_source_scope is None

        assert eval_task.is_structured is True
        assert eval_task.paid_execution_mode == ExecutionMode.SINGLE
        assert eval_task.model_preference == ModelPreference.FAST_CHEAP

        tools = build_default_tools()
        seqs = build_default_sequences()

        free_selected = select_tools_for_search_policy(
            tools, seqs[BrainTier.FREE], search_task.search, allow_paid=False
        )
        free_ids = {t.id for t in free_selected}
        assert free_ids
        assert free_ids.isdisjoint({"arxiv_api", "wikipedia_api", "open_meteo", "serper_search", "tavily_search", "firecrawl_search"})
        assert all(t.category in {ToolCategory.WEB_SEARCH, ToolCategory.NEWS_SEARCH} for t in free_selected)

        paid_selected = select_tools_for_search_policy(
            tools, seqs[BrainTier.PAID], escalated_task.search, allow_paid=True
        )
        paid_ids = [t.id for t in paid_selected]
        assert set(paid_ids).isdisjoint({"arxiv_api", "wikipedia_api", "open_meteo"})
        first_paid_idx = next(i for i, t in enumerate(paid_selected) if t.paid_cost_per_1k > 0)
        last_free_idx = max(i for i, t in enumerate(paid_selected) if t.paid_cost_per_1k == 0)
        assert last_free_idx < first_paid_idx
        assert any(tid in paid_ids for tid in ("serper_search", "tavily_search", "firecrawl_search"))

    def test_explicit_caller_idempotent_registration_and_task_call_sites(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        connect_callers: list[str] = []
        search_res = BrainSearchResult(
            query="Goldpreis",
            tier=BrainTier.FREE,
            citations=[
                BrainCitation(
                    url="https://finance.example.com/gold",
                    title="Goldpreis",
                    snippet="2.350 €",
                )
            ],
        )
        eval_res = CompiledAlertDraft(
            title="Goldpreis",
            detector_type="price_threshold",
            condition_description="Goldpreis <= 2400 €",
        )
        fake_brain = _FakeBrainSession(
            structured_result=eval_res,
            search_result=search_res,
            fetched_page=BrainFetchedPage(
                url="https://example.com",
                title="Page",
                text_content="Content",
                extractor_used="jina_reader",
            ),
        )

        def _connect(*, caller: str = "") -> _FakeBrainSession:
            connect_callers.append(caller)
            return fake_brain

        monkeypatch.setattr(ai_brain, "connect", _connect)

        provider = BrainWebSearchProvider(http_fetcher=_StubHttpFetcher())
        provider.search("Goldpreis", max_results=4, tier="free")
        provider.search_escalated("Goldpreis", max_results=4, tier="free")
        provider.fetch_page_fallback("https://example.com")

        gw = BrainAlertGateway()
        gw.generate_structured("prompt", "sys", CompiledAlertDraft)
        gw.generate_grounded_structured("Suchfokus: Goldpreis", "sys", CompiledAlertDraft, tier="paid")

        assert connect_callers == ["Alert-Bot"] * 5
        assert len(fake_brain.registered_profiles) == 1
        assert fake_brain.registered_profiles[0].app_id == "alert-bot"
        assert [c["task"] for c in fake_brain.search_calls] == [
            TASK_ALERT_SEARCH,
            TASK_ALERT_SEARCH_ESCALATED,
            TASK_ALERT_SEARCH,
        ]
        assert fake_brain.search_calls[1]["tier"] == BrainTier.PAID
        assert [c["task"] for c in fake_brain.structured_calls] == [
            TASK_ALERT_EVAL,
            TASK_ALERT_EVAL,
        ]

        assert ensure_app_profile_registered(fake_brain, force=True) is True
        assert len(fake_brain.registered_profiles) == 2

    def test_registration_error_does_not_abort_search_or_llm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="Goldpreis",
            tier=BrainTier.FREE,
            citations=[
                BrainCitation(
                    url="https://finance.example.com/gold",
                    title="Goldpreis",
                    snippet="2.350 €",
                )
            ],
        )
        eval_res = CompiledAlertDraft(
            title="Goldpreis",
            detector_type="price_threshold",
            condition_description="<= 2400 €",
        )
        fake_brain = _FakeBrainSession(
            structured_result=eval_res,
            search_result=search_res,
            register_error=BrainProviderError("turso busy"),
        )
        monkeypatch.setattr(ai_brain, "connect", lambda *, caller="": fake_brain)

        items = BrainWebSearchProvider(http_fetcher=_StubHttpFetcher()).search("Goldpreis")
        assert len(items) == 1
        assert BrainAlertGateway().generate_structured("p", "s", CompiledAlertDraft) == eval_res


class TestAiBrainBackwardCompatibility:
    def test_legacy_brain_without_caller_profile_or_task_params_still_works(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        search_res = BrainSearchResult(
            query="Legacy",
            tier=BrainTier.FREE,
            citations=[
                BrainCitation(url="https://example.com/legacy", title="Legacy", snippet="OK")
            ],
        )
        eval_res = CompiledAlertDraft(
            title="Legacy",
            detector_type="web_search",
            condition_description="Legacy ok",
        )

        class _LegacyBrain:
            def __init__(self) -> None:
                self.search_calls: list[tuple[str, BrainTier | str, int]] = []
                self.structured_calls: list[tuple[str, type[Any]]] = []

            def __enter__(self) -> _LegacyBrain:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def search(self, query: str, *, tier: BrainTier | str = BrainTier.FREE, max_results: int = 8) -> BrainSearchResult:
                self.search_calls.append((query, tier, max_results))
                return search_res

            def generate_structured(
                self,
                prompt: str,
                schema_cls: type[SchemaT],
                *,
                tier: BrainTier | str = BrainTier.FREE,
                system_instruction: str = "",
            ) -> tuple[SchemaT, str]:
                _ = (tier, system_instruction)
                self.structured_calls.append((prompt, schema_cls))
                return eval_res, "legacy-model"  # type: ignore[return-value]

        legacy_brain = _LegacyBrain()
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        monkeypatch.setattr(ai_brain, "connect", lambda: legacy_brain)

        items = BrainWebSearchProvider(http_fetcher=_StubHttpFetcher()).search("Legacy", max_results=3)
        assert len(items) == 1
        assert legacy_brain.search_calls == [("Legacy", BrainTier.FREE, 3)]

        out = BrainAlertGateway().generate_structured("p", "s", CompiledAlertDraft)
        assert out == eval_res
        assert len(legacy_brain.structured_calls) == 1

        display = load_ai_brain_version_status()
        assert display.status == "Legacy"
        assert display.warning is None
        assert f"v{ai_brain.__version__}" in display.caption

    def test_missing_profile_classes_or_zero_arg_register_returns_false_cleanly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _ZeroArgRegisterBrain:
            def register_app_profile(self) -> None:
                raise AssertionError("should not be called when taking 0 args")

        assert ensure_app_profile_registered(_ZeroArgRegisterBrain()) is False

        monkeypatch.setattr(ai_brain, "AppProfileSpec", None)
        assert build_alert_bot_app_profile() is None
        assert ensure_app_profile_registered(_FakeBrainSession()) is False


class TestSidebarVersionStatus:
    @staticmethod
    def _setup_empty_db_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
        db_file = tmp_path / name
        repo = SqlAlertRepository(SqliteExecutor(db_file))
        repo.close()
        monkeypatch.setenv("SQLITE_PATH", str(db_file))
        monkeypatch.setenv("TURSO_URL", "")
        monkeypatch.setenv("TURSO_KEY", "")
        monkeypatch.setenv("AI_BRAIN_KEY", "")
        monkeypatch.setenv("APP_PASSWORD", "")
        monkeypatch.setenv("WORKER_MODE", "github")

    def test_sidebar_shows_offline_status_when_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._setup_empty_db_env(monkeypatch, tmp_path, "ver_offline.db")
        monkeypatch.setattr(ai_brain, "is_configured", lambda: False)

        at = AppTest.from_file(ENTRYPOINT).run()
        assert not at.exception
        assert any("Offline" in c.value and f"v{ai_brain.__version__}" in c.value for c in at.sidebar.caption)
        assert len(at.sidebar.warning) == 0

    def test_sidebar_shows_up_to_date_and_stale_warning_when_configured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._setup_empty_db_env(monkeypatch, tmp_path, "ver_online.db")
        up_to_date = BrainVersionStatus(
            installed_version="0.45.1",
            latest_version="0.45.1",
            is_up_to_date=True,
            status="Up to date",
        )
        fake_ok = _FakeBrainSession(version_status=up_to_date)
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        monkeypatch.setattr(ai_brain, "connect", lambda *, caller="": fake_ok)

        at = AppTest.from_file(ENTRYPOINT).run()
        assert not at.exception
        assert any(format_version_caption(up_to_date) == c.value for c in at.sidebar.caption)
        assert len(at.sidebar.warning) == 0

        stale = BrainVersionStatus(
            installed_version="0.44.0",
            latest_version="0.45.1",
            is_up_to_date=False,
            status="Update available",
        )
        fake_stale = _FakeBrainSession(version_status=stale)
        monkeypatch.setattr(ai_brain, "connect", lambda *, caller="": fake_stale)

        at_stale = AppTest.from_file(ENTRYPOINT).run()
        assert not at_stale.exception
        assert any(format_version_caption(stale) == c.value for c in at_stale.sidebar.caption)
        expected_warning = build_stale_version_warning(stale)
        assert expected_warning is not None
        assert any(expected_warning == w.value for w in at_stale.sidebar.warning)

    def test_version_status_cache_ttl_300s_and_error_not_cached(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import src.ui.app as ui_app

        class _FakeSt:
            def __init__(self) -> None:
                self.session_state: dict[str, Any] = {}

        fake_st = _FakeSt()
        monkeypatch.setattr(ui_app, "st", fake_st)
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)

        now_box = {"t": 1000.0}
        monkeypatch.setattr(ui_app.time, "monotonic", lambda: now_box["t"])

        calls = {"n": 0}

        def _fake_load() -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                return ui_app.AiBrainVersionDisplay(
                    caption=f"AI-Brain `v{ai_brain.__version__}`",
                    installed_version=ai_brain.__version__,
                    status="Error",
                )
            return ui_app.AiBrainVersionDisplay(
                caption="AI-Brain `v0.45.1` · Up to date",
                installed_version="0.45.1",
                latest_version="0.45.1",
                status="Up to date",
            )

        monkeypatch.setattr(ui_app, "load_ai_brain_version_status", _fake_load)

        # Error status must not be cached
        first = ui_app.get_cached_ai_brain_version_status()
        assert first.status == "Error"
        assert "_ai_brain_version_status" not in fake_st.session_state

        # Valid status is cached for 300s
        second = ui_app.get_cached_ai_brain_version_status()
        assert second.status == "Up to date"
        assert calls["n"] == 2

        now_box["t"] = 1299.0
        third = ui_app.get_cached_ai_brain_version_status()
        assert third == second
        assert calls["n"] == 2

        now_box["t"] = 1301.0
        fourth = ui_app.get_cached_ai_brain_version_status()
        assert fourth.status == "Up to date"
        assert calls["n"] == 3

        # Real BrainError falls back cleanly to installed package version
        monkeypatch.undo()
        monkeypatch.setattr(ai_brain, "is_configured", lambda: True)
        monkeypatch.setattr(
            ai_brain,
            "connect",
            lambda *, caller="": (_ for _ in ()).throw(BrainProviderError("network timeout")),
        )
        err_display = load_ai_brain_version_status()
        assert err_display.status == "Error"
        assert f"v{ai_brain.__version__}" in err_display.caption
