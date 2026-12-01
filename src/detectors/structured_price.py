"""Deterministische Extraktion strukturierter Produktpreise (JSON-LD & Meta-Tags) aus Shop-HTML."""

from __future__ import annotations

import json
import re
from typing import Any

from bs4 import BeautifulSoup

from src.detectors.comparators import parse_localized_float

_CURRENCY_TO_UNIT: dict[str, str] = {
    "EUR": "€",
    "USD": "$",
    "GBP": "£",
    "CHF": "CHF",
}
_UNIT_NORMALIZE: dict[str, str] = {
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "$": "USD",
    "usd": "USD",
    "dollar": "USD",
    "£": "GBP",
    "gbp": "GBP",
    "chf": "CHF",
    "sfr": "CHF",
}
_OFFER_TYPES: frozenset[str] = frozenset({"offer", "product"})


def _normalize_currency(raw: str) -> str:
    return _UNIT_NORMALIZE.get((raw or "").strip().lower(), (raw or "").strip().upper())


def _currency_matches(found_currency: str, expected_unit: str) -> bool:
    if not expected_unit.strip() or not found_currency.strip():
        return True
    return _normalize_currency(found_currency) == _normalize_currency(expected_unit)


def _iter_json_ld_nodes(payload: Any) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        nodes.append(payload)
        graph = payload.get("@graph")
        if isinstance(graph, list):
            for entry in graph:
                nodes.extend(_iter_json_ld_nodes(entry))
    elif isinstance(payload, list):
        for entry in payload:
            nodes.extend(_iter_json_ld_nodes(entry))
    return nodes


def _extract_offer_price(offer: Any, expected_unit: str) -> tuple[float, str] | None:
    if isinstance(offer, list):
        for entry in offer:
            found = _extract_offer_price(entry, expected_unit)
            if found is not None:
                return found
        return None
    if not isinstance(offer, dict):
        return None

    offer_type = str(offer.get("@type", "")).strip().lower()
    if "aggregateoffer" in offer_type:
        return None

    raw_price = offer.get("price")
    if raw_price is None:
        price_spec = offer.get("priceSpecification")
        if isinstance(price_spec, dict):
            raw_price = price_spec.get("price")
    if raw_price is None:
        return None

    val = float(raw_price) if isinstance(raw_price, (int, float)) else parse_localized_float(str(raw_price))
    if val is None or val <= 0:
        return None

    currency = str(offer.get("priceCurrency") or "").strip().upper()
    if not _currency_matches(currency, expected_unit):
        return None
    unit = _CURRENCY_TO_UNIT.get(currency, currency or expected_unit)
    return val, unit


def extract_structured_product_price(
    raw_html: str,
    expected_unit: str = "",
) -> tuple[float, str, str] | None:
    """Liest einen eindeutigen Produktpreis aus Schema.org JSON-LD oder OpenGraph-Meta-Tags."""
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.IGNORECASE)}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json:
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        for node in _iter_json_ld_nodes(parsed):
            raw_type = node.get("@type", "")
            type_names = (
                {str(t).strip().lower() for t in raw_type}
                if isinstance(raw_type, list)
                else {str(raw_type).strip().lower()}
            )
            if not (type_names & _OFFER_TYPES):
                continue
            offers = node.get("offers") if "product" in type_names else node
            found = _extract_offer_price(offers, expected_unit)
            if found is not None:
                val, unit = found
                name = str(node.get("name") or "").strip()[:80]
                ctx = f"JSON-LD Produktpreis ({name})" if name else "aus JSON-LD Produktdaten"
                return val, unit, ctx

    amount_meta = (
        soup.find("meta", attrs={"property": "product:price:amount"})
        or soup.find("meta", attrs={"property": "og:price:amount"})
        or soup.find("meta", attrs={"itemprop": "price"})
    )
    if amount_meta and amount_meta.get("content"):
        val = parse_localized_float(str(amount_meta.get("content")))
        curr_meta = (
            soup.find("meta", attrs={"property": "product:price:currency"})
            or soup.find("meta", attrs={"property": "og:price:currency"})
            or soup.find("meta", attrs={"itemprop": "priceCurrency"})
        )
        curr = str(curr_meta.get("content") or "").strip().upper() if curr_meta else ""
        if val is not None and val > 0 and _currency_matches(curr, expected_unit):
            unit = _CURRENCY_TO_UNIT.get(curr, curr or expected_unit)
            return val, unit, "aus Produkt-Meta-Daten"

    return None
