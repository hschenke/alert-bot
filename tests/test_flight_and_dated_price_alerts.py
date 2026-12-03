"""Tests für exakte Datums-Bindung, Teaser-Preis-Filter, Ryanair-Live-API & JSON-LD-Preise."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest
from src.detectors.date_constraints import (
    ensure_dates_in_query,
    extract_date_proximate_unit_values,
    extract_non_teaser_unit_values,
    extract_target_dates,
    is_teaser_price_context,
    text_mentions_all_dates,
    text_mentions_date,
)
from src.detectors.http_client import SafeHttpFetcher, SafeHttpResponse
from src.detectors.price_threshold_detector import PriceThresholdDetector
from src.detectors.rule_compiler import AlertRuleCompiler
from src.detectors.ryanair_fares import RyanairFareResolver, is_ryanair_flight_rule
from src.detectors.structured_price import extract_structured_product_price
from src.domain.enums import ComparisonOperator, DetectorType, TriggerMode
from src.domain.exceptions import DetectorExecutionError
from src.domain.models import AlertRule, DiscoveredItem, ThresholdSpec
from src.domain.schemas import AiMetricExtraction


class _RecordingHttpFetcher(SafeHttpFetcher):
    """Deterministischer HTTP-Stub, der alle aufgerufenen URLs protokolliert."""

    def __init__(self, responses: dict[str, tuple[int, str]]) -> None:
        self._responses = responses
        self.requested_urls: list[str] = []

    def fetch(self, url: str, headers: dict[str, str] | None = None) -> SafeHttpResponse:
        self.requested_urls.append(url)
        for key, (code, body) in self._responses.items():
            if key in url:
                return SafeHttpResponse(url, code, "application/json", body, 12)
        return SafeHttpResponse(url, 404, "text/plain", "Not Found", 5)

    def post(
        self,
        url: str,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> SafeHttpResponse:
        return self.fetch(url, headers=headers)


class _StubSearchProvider:
    def __init__(self, hits: list[DiscoveredItem]) -> None:
        self._hits = hits
        self.queries: list[str] = []

    def search(
        self,
        query: str,
        max_results: int = 10,
        *,
        tier: str = "standard",
        allow_paid: bool = False,
    ) -> list[DiscoveredItem]:
        _ = (max_results, tier, allow_paid)
        self.queries.append(query)
        return list(self._hits)


class TestDateConstraintsAndTeaserGuard:
    def test_extracts_german_english_iso_and_url_dates(self) -> None:
        ref = date(2026, 12, 1)
        assert extract_target_dates("Flug am 15.05.2027", reference_date=ref) == (date(2027, 5, 15),)
        assert extract_target_dates("Flug am 5.5.27", reference_date=ref) == (date(2027, 5, 5),)
        assert extract_target_dates("Flug am 15.05.", reference_date=ref) == (date(2027, 5, 15),)
        assert extract_target_dates("Flug am 15. Mai 2027", reference_date=ref) == (date(2027, 5, 15),)
        assert extract_target_dates("Flight May 15, 2027", reference_date=ref) == (date(2027, 5, 15),)
        assert extract_target_dates("2027-05-15 bis 2027-05-22", reference_date=ref) == (
            date(2027, 5, 15),
            date(2027, 5, 22),
        )
        assert extract_target_dates(
            "https://www.ryanair.com/de/de/trip/flights/select?dateOut=2027-05-15&dateIn=2027-05-22&originIata=BER&destinationIata=PMI",
            reference_date=ref,
        ) == (date(2027, 5, 15), date(2027, 5, 22))

    def test_text_mentions_date_enforces_exact_day_and_year(self) -> None:
        target = date(2027, 5, 15)
        assert text_mentions_date("Ryanair Flug BER-PMI am 15.05.2027 kostet 64,99 €", target) is True
        assert text_mentions_date("Flug am 15. Mai 2027: 64,99 €", target) is True
        assert text_mentions_date("Date: 2027-05-15 Price: €64.99", target) is True
        assert text_mentions_date("Flug am 15.05.2026 kostet 19,99 €", target) is False
        assert text_mentions_date("Flug am 15. Mai 2026 kostet 19,99 €", target) is False
        assert text_mentions_date("Günstige Flüge Berlin Mallorca ab 14,99 € im Mai 2027", target) is False
        assert text_mentions_all_dates("15.05.2027 und 22.05.2027", (date(2027, 5, 15), date(2027, 5, 22))) is True

    def test_ensure_dates_in_query_appends_missing_target_date(self) -> None:
        assert ensure_dates_in_query("Ryanair Flug Berlin Mallorca", (date(2027, 5, 15),)) == (
            "Ryanair Flug Berlin Mallorca 15.05.2027"
        )
        assert ensure_dates_in_query("Ryanair BER PMI 2027-05-15", (date(2027, 5, 15),)) == (
            "Ryanair BER PMI 2027-05-15"
        )

    def test_teaser_filter_blocks_generic_starting_from_prices(self) -> None:
        seo = "Günstige Ryanair Flüge Berlin nach Mallorca schon ab 14,99 €! Tickets from €19.99."
        assert is_teaser_price_context(seo, seo.index("14,99")) is True
        assert extract_non_teaser_unit_values(seo, "€") == []

        dated = "Flüge ab 14,99 €. Direktflug am 15.05.2027 (09:05 Uhr): 67,99 €."
        assert extract_non_teaser_unit_values(dated, "€") == [67.99]
        assert extract_date_proximate_unit_values(dated, "€", (date(2027, 5, 15),)) == [67.99]


class TestRyanairLiveFareResolver:
    def test_resolves_exact_one_way_fare_from_natural_language_even_when_query_lacks_date(self) -> None:
        one_way_json = json.dumps(
            {
                "fares": [
                    {
                        "outbound": {
                            "departureDate": "2027-05-15T09:05:00",
                            "arrivalDate": "2027-05-15T11:50:00",
                            "flightNumber": "FR107",
                            "price": {"value": 47.99, "currencyCode": "EUR", "currencySymbol": "€"},
                        }
                    }
                ]
            }
        )
        http = _RecordingHttpFetcher({"farfnd/v4/oneWayFares": (200, one_way_json)})
        detector = PriceThresholdDetector(http_fetcher=http, llm_gateway=None)

        rule = AlertRule(
            id="ryanair_1",
            title="Ryanair Berlin Mallorca",
            user_prompt="Überwache Ryanair Flug von Berlin nach Mallorca am 15.05.2027 unter 50 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            search_query="Ryanair Flug Berlin Mallorca",  # Datum fehlt absichtlich in search_query!
            condition_description="Ryanair Flug Berlin nach Mallorca am 15.05.2027 <= 50 €",
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=50.0, unit="€"),
            trigger_mode=TriggerMode.ON_STATE_CHANGE,
        )

        assert is_ryanair_flight_rule(rule) is True
        finding = detector.evaluate(rule)

        assert finding.measured_value == 47.99
        assert finding.condition_met is True
        assert "47,99 €" in finding.measured_display
        assert "FR107" in finding.summary
        assert "15.05.2027" in finding.summary
        assert "originIata=BER" in finding.source_url
        assert "destinationIata=PMI" in finding.source_url
        assert "dateOut=2027-05-15" in finding.source_url
        assert any(
            "departureAirportIataCode=BER" in u
            and "arrivalAirportIataCode=PMI" in u
            and "outboundDepartureDateFrom=2027-05-15" in u
            and "outboundDepartureDateTo=2027-05-15" in u
            for u in http.requested_urls
        )

    def test_resolves_direct_ryanair_booking_url_and_time_window(self) -> None:
        one_way_json = json.dumps(
            {
                "fares": [
                    {
                        "outbound": {
                            "departureDate": "2027-06-10T10:45:00",
                            "flightNumber": "FR290",
                            "price": {"value": 34.50, "currencyCode": "EUR", "currencySymbol": "€"},
                        }
                    }
                ]
            }
        )
        http = _RecordingHttpFetcher({"farfnd/v4/oneWayFares": (200, one_way_json)})
        detector = PriceThresholdDetector(http_fetcher=http, llm_gateway=None)

        rule = AlertRule(
            id="ryanair_url",
            title="Ryanair FKB nach GRO",
            user_prompt="Ryanair Flug um 10:45 unter 40 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            target_url=(
                "https://www.ryanair.com/de/de/trip/flights/select?adults=1&dateOut=2027-06-10"
                "&isReturn=false&originIata=FKB&destinationIata=GRO"
            ),
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=40.0, unit="€"),
        )
        finding = detector.evaluate(rule)
        assert finding.measured_value == 34.50
        assert finding.condition_met is True
        assert any(
            "departureAirportIataCode=FKB" in u
            and "arrivalAirportIataCode=GRO" in u
            and "outboundDepartureTimeFrom=10%3A10" in u
            and "outboundDepartureTimeTo=11%3A20" in u
            for u in http.requested_urls
        )

    def test_resolves_round_trip_ryanair_fare(self) -> None:
        rt_json = json.dumps(
            {
                "fares": [
                    {
                        "outbound": {"departureDate": "2027-05-15T09:05:00"},
                        "inbound": {"departureDate": "2027-05-22T18:20:00"},
                        "summary": {"price": {"value": 89.98, "currencyCode": "EUR", "currencySymbol": "€"}},
                    }
                ]
            }
        )
        http = _RecordingHttpFetcher({"farfnd/v4/roundTripFares": (200, rt_json)})
        detector = PriceThresholdDetector(http_fetcher=http, llm_gateway=None)

        rule = AlertRule(
            id="ryanair_rt",
            title="Ryanair Hin & Rückflug",
            user_prompt="Ryanair Flug Baden-Baden nach Mallorca Hin 15.05.2027 Rückflug 22.05.2027 unter 100 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            search_query="Ryanair Baden-Baden Mallorca 15.05.2027 22.05.2027",
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=100.0, unit="€"),
        )
        finding = detector.evaluate(rule)
        assert finding.measured_value == 89.98
        assert finding.condition_met is True
        assert "isReturn=true" in finding.source_url
        assert any(
            "departureAirportIataCode=FKB" in u
            and "outboundDepartureDateFrom=2027-05-15" in u
            and "inboundDepartureDateFrom=2027-05-22" in u
            for u in http.requested_urls
        )

    def test_sold_out_ryanair_date_raises_error_and_never_falls_back_to_cheap_seo_price(self) -> None:
        empty_one_way = json.dumps({"fares": []})
        cheapest_day_sold_out = json.dumps(
            {
                "outbound": {
                    "fares": [
                        {"day": "2027-05-14", "price": {"value": 14.99, "currencyCode": "EUR"}, "soldOut": False},
                        {"day": "2027-05-15", "price": None, "soldOut": True, "unavailable": False},
                    ]
                }
            }
        )
        http = _RecordingHttpFetcher(
            {
                "cheapestPerDay": (200, cheapest_day_sold_out),
                "farfnd/v4/oneWayFares": (200, empty_one_way),
            }
        )
        seo_hits = [
            DiscoveredItem(
                "fp_seo",
                "Günstige Flüge Berlin Mallorca | Ryanair",
                "https://www.ryanair.com/de/de/guenstige-fluege",
                "Flüge Berlin nach Mallorca schon ab 14,99 €!",
            )
        ]
        detector = PriceThresholdDetector(
            http_fetcher=http,
            llm_gateway=None,
            search_provider=_StubSearchProvider(seo_hits),
        )
        rule = AlertRule(
            id="ryanair_soldout",
            title="Ryanair BER PMI 15.05.2027",
            user_prompt="Ryanair Flug BER nach PMI am 15.05.2027 unter 50 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            search_query="Ryanair BER PMI 15.05.2027",
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=50.0, unit="€"),
        )
        with pytest.raises(DetectorExecutionError, match="Kein verfügbarer Ryanair-Flug BER → PMI am 15.05.2027"):
            detector.evaluate(rule)

    def test_airport_alias_normalization_handles_hyphens_and_german_cities(self) -> None:
        http = _RecordingHttpFetcher({})
        resolver = RyanairFareResolver(http)
        rule = AlertRule(
            id="alias_check",
            title="Ryanair Flug",
            user_prompt="Ryanair Flug von Frankfurt Hahn nach Palma de Mallorca am 18.07.2027",
            detector_type=DetectorType.PRICE_THRESHOLD,
        )
        fq = resolver.parse_flight_query(rule, reference_date=date(2026, 12, 1))
        assert fq is not None
        assert fq.origin_candidates == ("HHN",)
        assert fq.destination_candidates == ("PMI",)
        assert fq.outbound_date == date(2027, 7, 18)
        assert fq.departure_time_from == ""
        assert fq.departure_time_to == ""

        rule_with_uhr = AlertRule(
            id="uhr_check",
            title="Ryanair Flug",
            user_prompt="Ryanair Flug BER nach PMI am 15.01.2027 um 9.05 Uhr",
            detector_type=DetectorType.PRICE_THRESHOLD,
        )
        fq_uhr = resolver.parse_flight_query(rule_with_uhr, reference_date=date(2026, 12, 1))
        assert fq_uhr is not None
        assert fq_uhr.outbound_date == date(2027, 1, 15)
        assert fq_uhr.departure_time_from == "08:30"
        assert fq_uhr.departure_time_to == "09:40"


class TestGeneralDatedPriceAndStructuredProductHardening:
    def test_dated_web_price_alert_rejects_undated_cheap_seo_snippet_even_if_llm_hallucinates(self) -> None:
        class _WrongPriceLLM:
            def generate_structured(
                self, prompt: str, system_instruction: str, schema_cls: type
            ) -> AiMetricExtraction:
                # Simuliert KI, die fälschlich den generischen "ab 29,99 €"-Preis nimmt
                return AiMetricExtraction(value_found=True, numeric_value=29.99, unit="€")

        seo_hits = [
            DiscoveredItem(
                "fp_ew",
                "Eurowings Flüge Berlin - Mallorca",
                "https://flights.example.com/ber-pmi",
                "Günstige Eurowings Flüge von Berlin nach Mallorca schon ab 29,99 € buchen.",
            )
        ]
        http = _RecordingHttpFetcher(
            {"flights.example.com": (200, "<html><body><p>Günstige Flüge ab 29,99 € im ganzen Jahr!</p></body></html>")}
        )
        search = _StubSearchProvider(seo_hits)
        detector = PriceThresholdDetector(
            http_fetcher=http,
            llm_gateway=_WrongPriceLLM(),  # type: ignore[arg-type]
            search_provider=search,
        )
        rule = AlertRule(
            id="ew_dated",
            title="Eurowings Flug",
            user_prompt="Eurowings Flug Berlin nach Mallorca am 15.05.2027 unter 60 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            search_query="Eurowings Berlin Mallorca",  # Datum fehlt in search_query
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=60.0, unit="€"),
        )
        with pytest.raises(DetectorExecutionError, match="15.05.2027"):
            detector.evaluate(rule)
        # Suchanfrage wurde automatisch um das exakte Datum angereichert
        assert any("15.05.2027" in q for q in search.queries)

    def test_dated_web_price_alert_accepts_verified_exact_date_price_and_skips_teaser(self) -> None:
        hits = [
            DiscoveredItem(
                "fp_generic",
                "Eurowings Berlin Mallorca",
                "https://seo.example.com/cheap",
                "Flüge Berlin Mallorca ab 24,99 €!",
            ),
            DiscoveredItem(
                "fp_exact",
                "Eurowings BER nach PMI am 15.05.2027",
                "https://fares.example.com/ber-pmi-2027-05-15",
                "Aktueller Tarif am 15.05.2027 (Abflug 08:15): 79,99 € (andere Tage ab 29,99 €).",
            ),
        ]
        detector = PriceThresholdDetector(
            http_fetcher=_RecordingHttpFetcher({}),
            llm_gateway=None,
            search_provider=_StubSearchProvider(hits),
        )
        rule = AlertRule(
            id="ew_exact",
            title="Eurowings BER PMI 15.05.2027",
            user_prompt="Eurowings Flug Berlin nach Mallorca am 15.05.2027 unter 90 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            search_query="Eurowings BER PMI 15.05.2027",
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=90.0, unit="€"),
        )
        finding = detector.evaluate(rule)
        assert finding.measured_value == 79.99
        assert finding.condition_met is True
        assert finding.source_url == "https://fares.example.com/ber-pmi-2027-05-15"

    def test_structured_json_ld_product_price_ignores_shipping_fee_in_html(self) -> None:
        shop_html = """
        <html><head>
        <script type="application/ld+json">
        {
          "@context": "https://schema.org/",
          "@type": "Product",
          "name": "Sony WH-1000XM6",
          "offers": {
            "@type": "Offer",
            "priceCurrency": "EUR",
            "price": "249.99"
          }
        }
        </script>
        </head><body>
        <p>Versandkosten nur 4,99 €! Zubehör ab 9,99 €.</p>
        <h1>Sony WH-1000XM6</h1>
        </body></html>
        """
        assert extract_structured_product_price(shop_html, "€") == (
            249.99,
            "€",
            "JSON-LD Produktpreis (Sony WH-1000XM6)",
        )
        http = _RecordingHttpFetcher({"shop.example.com/headphones": (200, shop_html)})
        detector = PriceThresholdDetector(http_fetcher=http, llm_gateway=None)
        rule = AlertRule(
            id="shop_1",
            title="Kopfhörer Preis",
            user_prompt="Preis unter 260 €",
            detector_type=DetectorType.PRICE_THRESHOLD,
            target_url="https://shop.example.com/headphones",
            threshold=ThresholdSpec(operator=ComparisonOperator.LTE, target_value=260.0, unit="€"),
        )
        finding = detector.evaluate(rule)
        assert finding.measured_value == 249.99
        assert finding.condition_met is True

    def test_heuristic_compiler_parses_flight_price_threshold_without_confusing_date(self) -> None:
        compiler = AlertRuleCompiler(llm_gateway=None)
        draft = compiler.compile_from_prompt(
            "Überwache Ryanair Flug Berlin nach Mallorca am 15.05.2027 sobald er unter 55 € fällt"
        )
        assert draft.detector_type == DetectorType.PRICE_THRESHOLD.value
        assert draft.target_value == 55.0
        assert draft.operator == "<="
        assert draft.unit == "€"
        assert draft.trigger_mode == TriggerMode.ON_NEW_EXTREME.value
        assert "15.05.2027" in draft.search_query
