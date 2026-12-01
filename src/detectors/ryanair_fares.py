"""Direkter Live-Flugpreis-Abruf für Ryanair über die öffentliche `services-api.ryanair.com` JSON-API."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from src.detectors.date_constraints import extract_target_dates, format_date_de
from src.detectors.diagnostics import CheckTraceBuilder
from src.detectors.http_client import SafeHttpFetcher
from src.domain.exceptions import DetectorExecutionError
from src.domain.models import AlertRule

logger = logging.getLogger(__name__)

_AIRPORTS_URL = "https://services-api.ryanair.com/views/locate/5/airports/de/active"
_ONE_WAY_URL = "https://services-api.ryanair.com/farfnd/v4/oneWayFares"
_ROUND_TRIP_URL = "https://services-api.ryanair.com/farfnd/v4/roundTripFares"
_CHEAPEST_DAY_URL = "https://services-api.ryanair.com/farfnd/v4/oneWayFares/{origin}/{dest}/cheapestPerDay"
_JSON_HEADERS: dict[str, str] = {"Accept": "application/json"}
_AIRPORT_CACHE_TTL_SECONDS = 86_400.0

_FLIGHT_NUMBER_RE = re.compile(r"\bFR\s?(\d{2,4})\b", re.IGNORECASE)
_TIME_RE = re.compile(
    r"(?<!\d)(?:(?:um|ab|ca\.?|at)\s+)?(\d{1,2})(?::(\d{2})(?!\d)|\.(\d{2})\s*uhr\b)",
    re.IGNORECASE,
)
_IATA_TOKEN_RE = re.compile(r"\b([A-Z]{3})\b")
_RETURN_HINT_RE = re.compile(
    r"\b(?:rückflug|rueckflug|rück|rueck|zurück|zurueck|hin-?\s*und\s*rück|return|round\s*-?\s*trip|inbound)\b",
    re.IGNORECASE,
)
_RANGE_HINT_RE = re.compile(r"\b(?:zwischen|between|zeitraum)\b", re.IGNORECASE)
_ROUTE_ARROW_RE = re.compile(
    r"(?:\bvon\s+|\bfrom\s+)?([A-Za-zÄÖÜäöüß/\- ]{2,32}?)\s*(?:\([A-Z]{3}\)\s*)?"
    r"(?:nach|to|->|→|–|—|\s-\s)\s*([A-Za-zÄÖÜäöüß/\- ]{2,36}?)(?=\s*(?:\(|am\b|on\b|ab\b|um\b|unter\b|über\b|bis\b|für\b|hin|rück|\d{1,2}\.|\d{4}-|,|$))",
    re.IGNORECASE,
)

# Kompakter Offline-Grundstock + DE/EN-Aliase für häufige Ryanair-Flughäfen
_STATIC_AIRPORT_ALIASES: dict[str, tuple[str, ...]] = {
    "berlin": ("BER",), "brandenburg": ("BER",),
    "hamburg": ("HAM",), "lübeck": ("LBC",), "luebeck": ("LBC",),
    "bremen": ("BRE",), "köln": ("CGN",), "koeln": ("CGN",), "cologne": ("CGN",), "bonn": ("CGN",),
    "dortmund": ("DTM",), "münster": ("FMO",), "muenster": ("FMO",), "paderborn": ("PAD",),
    "düsseldorf": ("NRN",), "duesseldorf": ("NRN",), "weeze": ("NRN",),
    "frankfurt": ("HHN",), "hahn": ("HHN",), "frankfurt hahn": ("HHN",),
    "karlsruhe": ("FKB",), "baden-baden": ("FKB",), "memmingen": ("FMM",),
    "nürnberg": ("NUE",), "nuernberg": ("NUE",), "nuremberg": ("NUE",),
    "friedrichshafen": ("FDH",), "saarbrücken": ("SCN",), "saarbruecken": ("SCN",), "kassel": ("KSF",),
    "mallorca": ("PMI",), "majorca": ("PMI",), "palma": ("PMI",), "palma de mallorca": ("PMI",),
    "ibiza": ("IBZ",), "menorca": ("MAH",), "barcelona": ("BCN", "GRO", "REU"), "girona": ("GRO",),
    "madrid": ("MAD",), "malaga": ("AGP",), "málaga": ("AGP",), "alicante": ("ALC",),
    "valencia": ("VLC",), "sevilla": ("SVQ",), "seville": ("SVQ",),
    "teneriffa": ("TFS", "TFN"), "tenerife": ("TFS", "TFN"), "gran canaria": ("LPA",),
    "lanzarote": ("ACE",), "fuerteventura": ("FUE",),
    "london": ("STN", "LTN"), "stansted": ("STN",), "luton": ("LTN",),
    "manchester": ("MAN",), "edinburgh": ("EDI",), "dublin": ("DUB",),
    "rom": ("FCO", "CIA"), "rome": ("FCO", "CIA"), "fiumicino": ("FCO",), "ciampino": ("CIA",),
    "mailand": ("BGY", "MXP"), "milan": ("BGY", "MXP"), "bergamo": ("BGY",), "malpensa": ("MXP",),
    "venedig": ("VCE", "TSF"), "venice": ("VCE", "TSF"), "treviso": ("TSF",),
    "bologna": ("BLQ",), "neapel": ("NAP",), "naples": ("NAP",), "bari": ("BRI",),
    "palermo": ("PMO",), "catania": ("CTA",), "cagliari": ("CAG",), "pisa": ("PSA",),
    "lissabon": ("LIS",), "lisbon": ("LIS",), "porto": ("OPO",), "faro": ("FAO",),
    "wien": ("VIE",), "vienna": ("VIE",), "brüssel": ("CRL", "BRU"), "bruessel": ("CRL", "BRU"),
    "brussels": ("CRL", "BRU"), "charleroi": ("CRL",), "paris": ("BVA",), "beauvais": ("BVA",),
    "warschau": ("WMI", "WAW"), "warsaw": ("WMI", "WAW"), "krakau": ("KRK",), "krakow": ("KRK",),
    "danzig": ("GDN",), "gdansk": ("GDN",), "breslau": ("WRO",), "wroclaw": ("WRO",),
    "athen": ("ATH",), "athens": ("ATH",), "korfu": ("CFU",), "corfu": ("CFU",),
    "kreta": ("CHQ", "HER"), "chania": ("CHQ",), "rhodos": ("RHO",), "rhodes": ("RHO",),
    "zadar": ("ZAD",), "split": ("SPU",), "dubrovnik": ("DBV",),
    "kopenhagen": ("CPH",), "copenhagen": ("CPH",), "stockholm": ("ARN",), "oslo": ("OSL", "TRF"),
}
_KNOWN_STATIC_IATAS: frozenset[str] = frozenset(
    code for codes in _STATIC_AIRPORT_ALIASES.values() for code in codes
)
_CURRENCY_MAP: dict[str, tuple[str, str]] = {
    "€": ("EUR", "€"), "eur": ("EUR", "€"), "euro": ("EUR", "€"),
    "£": ("GBP", "£"), "gbp": ("GBP", "£"),
    "$": ("USD", "$"), "usd": ("USD", "$"),
    "chf": ("CHF", "CHF"), "pln": ("PLN", "PLN"),
}

_AIRPORT_CACHE_LOCK = threading.Lock()
_AIRPORT_CACHE: tuple[float, dict[str, tuple[str, ...]], frozenset[str]] | None = None


@dataclass(frozen=True)
class RyanairFlightQuery:
    """Strukturierter Ryanair-Flugpreis-Abfrageauftrag für ein konkretes Datum."""

    origin_candidates: tuple[str, ...]
    destination_candidates: tuple[str, ...]
    outbound_date: date
    outbound_date_to: date
    inbound_date: date | None = None
    currency: str = "EUR"
    departure_time_from: str = ""
    departure_time_to: str = ""
    flight_number: str = ""


@dataclass(frozen=True)
class RyanairFareResult:
    """Verifiziertes Live-Preisergebnis der öffentlichen Ryanair-API."""

    price: float
    currency_symbol: str
    currency_code: str
    context_summary: str
    booking_url: str
    flight_number: str = ""


def _norm_place(text: str) -> str:
    cleaned = re.sub(r"[^a-zäöüß0-9\s\-]", " ", (text or "").lower())
    return " ".join(cleaned.replace("-", " ").split())


def is_ryanair_flight_rule(rule: AlertRule) -> bool:
    """True, wenn die Regel eindeutig einen Ryanair-Flugpreis betrifft."""
    combined = " ".join(
        p for p in (rule.target_url, rule.search_query, rule.condition_description, rule.user_prompt, rule.title) if p
    ).lower()
    if "ryanair" in combined:
        return True
    return bool(
        _FLIGHT_NUMBER_RE.search(combined)
        and any(w in combined for w in ("flug", "flight", "abflug", "nach", "to"))
    )


def _resolve_currency(unit: str, combined_text: str) -> tuple[str, str]:
    key = (unit or "").strip().lower()
    if key in _CURRENCY_MAP:
        return _CURRENCY_MAP[key]
    low = combined_text.lower()
    for token, pair in (("gbp", ("GBP", "£")), ("£", ("GBP", "£")), ("chf", ("CHF", "CHF")), ("usd", ("USD", "$"))):
        if token in low:
            return pair
    return "EUR", "€"


def _extract_time_window(text: str) -> tuple[str, str]:
    match = _TIME_RE.search(text)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) if match.group(2) is not None else match.group(3))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            base = datetime(2000, 1, 1, hour, minute)
            low = max(datetime(2000, 1, 1, 0, 0), base - timedelta(minutes=35))
            high = min(datetime(2000, 1, 1, 23, 59), base + timedelta(minutes=35))
            return low.strftime("%H:%M"), high.strftime("%H:%M")
    low_txt = text.lower()
    if any(w in low_txt for w in ("morgens", "frühmorgens", "vormittags", "morning")):
        return "04:00", "12:00"
    if any(w in low_txt for w in ("mittags", "nachmittags", "afternoon")):
        return "12:00", "18:00"
    if any(w in low_txt for w in ("abends", "spätabends", "evening")):
        return "18:00", "23:59"
    return "", ""


def _build_booking_url(origin: str, dest: str, out_date: date, in_date: date | None) -> str:
    params = {
        "adults": "1",
        "teens": "0",
        "children": "0",
        "infants": "0",
        "dateOut": out_date.isoformat(),
        "dateIn": in_date.isoformat() if in_date else "",
        "isConnectedFlight": "false",
        "isReturn": "true" if in_date else "false",
        "originIata": origin,
        "destinationIata": dest,
    }
    return f"https://www.ryanair.com/de/de/trip/flights/select?{urlencode(params)}"


class RyanairFareResolver:
    """Löst Route & exaktes Datum auf und ruft Live-Preise über `services-api.ryanair.com` ab."""

    def __init__(self, http_fetcher: SafeHttpFetcher) -> None:
        self._http = http_fetcher

    def _get_airport_index(self) -> tuple[dict[str, tuple[str, ...]], frozenset[str]]:
        global _AIRPORT_CACHE
        now = time.monotonic()
        with _AIRPORT_CACHE_LOCK:
            if _AIRPORT_CACHE is not None and (now - _AIRPORT_CACHE[0]) < _AIRPORT_CACHE_TTL_SECONDS:
                return _AIRPORT_CACHE[1], _AIRPORT_CACHE[2]

        alias_map: dict[str, list[str]] = {}
        for raw_key, codes in _STATIC_AIRPORT_ALIASES.items():
            norm_key = _norm_place(raw_key)
            if norm_key:
                alias_map[norm_key] = list(codes)
        iatas: set[str] = set(_KNOWN_STATIC_IATAS)
        live_loaded = False
        try:
            resp = self._http.fetch(_AIRPORTS_URL, headers=_JSON_HEADERS)
            if resp.status_code == 200:
                raw_list = json.loads(resp.text)
                if isinstance(raw_list, list) and raw_list:
                    live_loaded = True
                    for entry in raw_list:
                        if not isinstance(entry, dict):
                            continue
                        code = str(entry.get("code") or "").strip().upper()
                        if len(code) != 3 or not code.isalpha():
                            continue
                        iatas.add(code)
                        names = [
                            str(entry.get("name") or ""),
                            str((entry.get("city") or {}).get("name") or ""),
                            *[str(a) for a in (entry.get("aliases") or [])],
                        ]
                        for raw_name in names:
                            norm = _norm_place(raw_name)
                            if len(norm) >= 3:
                                bucket = alias_map.setdefault(norm, [])
                                if code not in bucket:
                                    bucket.append(code)
        except Exception as exc:
            logger.debug("Ryanair-Flughafenliste nicht ladbar (nutze Offline-Index): %s", exc)

        frozen_map = {k: tuple(v) for k, v in alias_map.items()}
        frozen_iatas = frozenset(iatas)
        if live_loaded:
            with _AIRPORT_CACHE_LOCK:
                _AIRPORT_CACHE = (now, frozen_map, frozen_iatas)
        return frozen_map, frozen_iatas

    def _resolve_place_to_iatas(
        self,
        phrase: str,
        alias_map: dict[str, tuple[str, ...]],
        valid_iatas: frozenset[str],
    ) -> tuple[str, ...]:
        for tok in _IATA_TOKEN_RE.findall(phrase):
            if tok in valid_iatas:
                return (tok,)
        norm = _norm_place(phrase)
        if not norm:
            return ()
        if norm in alias_map:
            return alias_map[norm]
        best_len = 0
        best_codes: tuple[str, ...] = ()
        for alias, codes in alias_map.items():
            if len(alias) > best_len and re.search(rf"(?<![a-zäöüß]){re.escape(alias)}(?![a-zäöüß])", norm):
                best_len = len(alias)
                best_codes = codes
        return best_codes

    def _extract_route_from_text(
        self,
        text: str,
        alias_map: dict[str, tuple[str, ...]],
        valid_iatas: frozenset[str],
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        # 1. Explizite Richtung ("von Berlin nach Mallorca", "BER -> PMI")
        for match in _ROUTE_ARROW_RE.finditer(text):
            orig = self._resolve_place_to_iatas(match.group(1), alias_map, valid_iatas)
            dest = self._resolve_place_to_iatas(match.group(2), alias_map, valid_iatas)
            if orig and dest and orig != dest:
                return orig, dest

        # 2. Zwei gültige IATA-Codes im Text in Lesereihenfolge
        found_iatas: list[str] = []
        for match in _IATA_TOKEN_RE.finditer(text):
            code = match.group(1)
            if code in valid_iatas and code not in found_iatas:
                found_iatas.append(code)
        if len(found_iatas) >= 2:
            return (found_iatas[0],), (found_iatas[1],)

        # 3. Geordnete Ort-/Flughafen-Erkennung ohne Präposition ("Ryanair Berlin Mallorca 15.05.2027")
        norm = _norm_place(text)
        hits: list[tuple[int, int, tuple[str, ...]]] = []
        for alias in sorted(alias_map, key=len, reverse=True):
            for match in re.finditer(rf"(?<![a-zäöüß]){re.escape(alias)}(?![a-zäöüß])", norm):
                start, end = match.start(), match.end()
                if any(not (end <= hs or start >= he) for hs, he, _ in hits):
                    continue
                hits.append((start, end, alias_map[alias]))
        hits.sort(key=lambda item: item[0])
        ordered_places: list[tuple[str, ...]] = []
        for _s, _e, codes in hits:
            if codes not in ordered_places:
                ordered_places.append(codes)
        if len(ordered_places) >= 2:
            return ordered_places[0], ordered_places[1]
        return (), ()

    def parse_flight_query(
        self,
        rule: AlertRule,
        reference_date: date | None = None,
    ) -> RyanairFlightQuery | None:
        """Parst Route (IATA), genaues Datum (Hin-/Rückflug) und Zeitfenster aus URL oder Text."""
        alias_map, valid_iatas = self._get_airport_index()
        combined = " ".join(
            p for p in (rule.search_query, rule.condition_description, rule.user_prompt, rule.title) if p
        )
        orig: tuple[str, ...] = ()
        dest: tuple[str, ...] = ()
        url_out: date | None = None
        url_in: date | None = None
        url_is_return = False

        if rule.target_url.strip() and "ryanair" in rule.target_url.lower():
            parsed = urlparse(rule.target_url.strip())
            qs = {k.lower(): v[0] for k, v in parse_qs(parsed.query).items() if v}
            raw_o = (qs.get("originiata") or qs.get("origin") or "").strip().upper()
            raw_d = (qs.get("destinationiata") or qs.get("destination") or "").strip().upper()
            if len(raw_o) == 3 and raw_o.isalpha():
                orig = (raw_o,)
            if len(raw_d) == 3 and raw_d.isalpha():
                dest = (raw_d,)
            if qs.get("dateout"):
                d_out = extract_target_dates(qs["dateout"], reference_date=reference_date)
                url_out = d_out[0] if d_out else None
            if qs.get("datein"):
                d_in = extract_target_dates(qs["datein"], reference_date=reference_date)
                url_in = d_in[0] if d_in else None
            url_is_return = qs.get("isreturn", "").lower() == "true"

        if not (orig and dest):
            orig, dest = self._extract_route_from_text(combined, alias_map, valid_iatas)
        if not (orig and dest):
            return None

        dates = extract_target_dates(
            rule.search_query, rule.condition_description, rule.user_prompt, rule.title, rule.target_url,
            reference_date=reference_date,
        )
        out_date = url_out or (dates[0] if dates else None)
        if out_date is None:
            return None

        out_date_to = out_date
        in_date: date | None = url_in if (url_is_return or url_in) else None
        if in_date is None and len(dates) >= 2:
            second = dates[1]
            if _RANGE_HINT_RE.search(combined) and not _RETURN_HINT_RE.search(combined) and second >= out_date:
                out_date_to = second
            elif second >= out_date:
                in_date = second

        curr_code, _sym = _resolve_currency(rule.threshold.unit, combined)
        t_from, t_to = _extract_time_window(combined)
        fn_match = _FLIGHT_NUMBER_RE.search(combined)
        flight_no = f"FR{fn_match.group(1)}" if fn_match else ""

        return RyanairFlightQuery(
            origin_candidates=orig,
            destination_candidates=dest,
            outbound_date=out_date,
            outbound_date_to=out_date_to,
            inbound_date=in_date,
            currency=curr_code,
            departure_time_from=t_from,
            departure_time_to=t_to,
            flight_number=flight_no,
        )

    def resolve_live_fare(
        self,
        rule: AlertRule,
        trace: CheckTraceBuilder,
        reference_date: date | None = None,
    ) -> RyanairFareResult | None:
        """Ruft Live-Preise direkt über Ryanair FareFinder v4 ab; wirft Fehler wenn Tag ausgebucht/nicht geflogen."""
        if not is_ryanair_flight_rule(rule):
            return None

        fq = self.parse_flight_query(rule, reference_date=reference_date)
        if fq is None:
            trace.add_step("Ryanair erkannt, aber Route/Datum nicht eindeutig für Direkt-API parsenbar")
            return None

        trace.stage = "ryanair_api"
        trace.provider = "ryanair_farfnd_v4"
        trace.add_tool("ryanair_farfnd_v4")

        best: RyanairFareResult | None = None
        any_api_ok = False
        sold_out_seen = False

        for origin in fq.origin_candidates[:2]:
            for dest in fq.destination_candidates[:2]:
                if origin == dest:
                    continue
                res, ok, sold_out = self._query_route_pair(origin, dest, fq, trace)
                any_api_ok = any_api_ok or ok
                sold_out_seen = sold_out_seen or sold_out
                if res is not None and (best is None or res.price < best.price):
                    best = res

        if best is not None:
            trace.add_step(f"Ryanair Live-Preis gefunden: {best.price:.2f} {best.currency_code} ({best.context_summary})")
            return best

        if any_api_ok:
            route_lbl = f"{'/'.join(fq.origin_candidates)} → {'/'.join(fq.destination_candidates)}"
            date_lbl = (
                f"{format_date_de(fq.outbound_date)} / Rückflug {format_date_de(fq.inbound_date)}"
                if fq.inbound_date
                else format_date_de(fq.outbound_date)
            )
            reason = "ausgebucht" if sold_out_seen else "kein Direktflug verfügbar"
            trace.hint = (
                "An diesem exakten Datum ist auf der Ryanair-Route kein buchbarer Flug verfügbar. "
                "Prüfe Datum, Abflug-/Zielflughafen (IATA-Code) oder ggf. Uhrzeitfilter unter Edit."
            )
            raise DetectorExecutionError(
                f"Kein verfügbarer Ryanair-Flug {route_lbl} am {date_lbl} ({reason}).",
                diagnostics=trace.build(),
            )
        return None

    def _query_route_pair(
        self,
        origin: str,
        dest: str,
        fq: RyanairFlightQuery,
        trace: CheckTraceBuilder,
    ) -> tuple[RyanairFareResult | None, bool, bool]:
        if fq.inbound_date is not None:
            return self._query_round_trip(origin, dest, fq, trace)
        res, ok = self._query_one_way(origin, dest, fq, trace)
        if res is not None:
            return res, True, False
        if not ok:
            return None, False, False
        day_res, day_ok, sold_out = self._query_cheapest_per_day(origin, dest, fq, trace)
        return day_res, (ok or day_ok), sold_out

    def _query_one_way(
        self,
        origin: str,
        dest: str,
        fq: RyanairFlightQuery,
        trace: CheckTraceBuilder,
    ) -> tuple[RyanairFareResult | None, bool]:
        params: dict[str, str] = {
            "departureAirportIataCode": origin,
            "arrivalAirportIataCode": dest,
            "outboundDepartureDateFrom": fq.outbound_date.isoformat(),
            "outboundDepartureDateTo": fq.outbound_date_to.isoformat(),
            "currency": fq.currency,
            "limit": "10",
        }
        if fq.departure_time_from:
            params["outboundDepartureTimeFrom"] = fq.departure_time_from
        if fq.departure_time_to:
            params["outboundDepartureTimeTo"] = fq.departure_time_to

        url = f"{_ONE_WAY_URL}?{urlencode(params)}"
        data = self._fetch_json(url, f"oneWayFares {origin}->{dest}", trace)
        if data is None:
            return None, False

        for entry in data.get("fares") or []:
            ob = entry.get("outbound") if isinstance(entry, dict) else None
            if not isinstance(ob, dict):
                continue
            dep_str = str(ob.get("departureDate") or "")
            if not self._matches_date_range(dep_str, fq.outbound_date, fq.outbound_date_to):
                continue
            fno = str(ob.get("flightNumber") or "").replace(" ", "").upper()
            if fq.flight_number and fno and fno != fq.flight_number:
                continue
            price_obj = ob.get("price") or (entry.get("summary") or {}).get("price") or {}
            parsed = self._parse_price_obj(price_obj, fq.currency)
            if parsed is None:
                continue
            val, code, sym = parsed
            dep_time = dep_str[11:16] if len(dep_str) >= 16 else ""
            dep_day = dep_str[:10]
            date_disp = format_date_de(date.fromisoformat(dep_day)) if len(dep_day) == 10 else format_date_de(fq.outbound_date)
            parts = [p for p in (fno, f"{origin}→{dest}", f"am {date_disp}", dep_time) if p]
            return (
                RyanairFareResult(
                    price=val,
                    currency_symbol=sym,
                    currency_code=code,
                    context_summary=" ".join(parts),
                    booking_url=_build_booking_url(origin, dest, fq.outbound_date, None),
                    flight_number=fno,
                ),
                True,
            )
        return None, True

    def _query_round_trip(
        self,
        origin: str,
        dest: str,
        fq: RyanairFlightQuery,
        trace: CheckTraceBuilder,
    ) -> tuple[RyanairFareResult | None, bool, bool]:
        if fq.inbound_date is None:
            return None, False, False
        params: dict[str, str] = {
            "departureAirportIataCode": origin,
            "arrivalAirportIataCode": dest,
            "outboundDepartureDateFrom": fq.outbound_date.isoformat(),
            "outboundDepartureDateTo": fq.outbound_date_to.isoformat(),
            "inboundDepartureDateFrom": fq.inbound_date.isoformat(),
            "inboundDepartureDateTo": fq.inbound_date.isoformat(),
            "currency": fq.currency,
            "limit": "10",
        }
        if fq.departure_time_from:
            params["outboundDepartureTimeFrom"] = fq.departure_time_from
        if fq.departure_time_to:
            params["outboundDepartureTimeTo"] = fq.departure_time_to

        url = f"{_ROUND_TRIP_URL}?{urlencode(params)}"
        data = self._fetch_json(url, f"roundTripFares {origin}<->{dest}", trace)
        if data is None:
            return None, False, False

        for entry in data.get("fares") or []:
            if not isinstance(entry, dict):
                continue
            ob = entry.get("outbound") or {}
            ib = entry.get("inbound") or {}
            ob_dep = str(ob.get("departureDate") or "")
            ib_dep = str(ib.get("departureDate") or "")
            if not self._matches_date_range(ob_dep, fq.outbound_date, fq.outbound_date_to):
                continue
            if not ib_dep.startswith(fq.inbound_date.isoformat()):
                continue
            summary_price = (entry.get("summary") or {}).get("price") or {}
            parsed = self._parse_price_obj(summary_price, fq.currency)
            if parsed is None:
                continue
            val, code, sym = parsed
            ob_t = ob_dep[11:16] if len(ob_dep) >= 16 else ""
            ib_t = ib_dep[11:16] if len(ib_dep) >= 16 else ""
            ctx = (
                f"{origin}↔{dest} Hin {format_date_de(fq.outbound_date)} {ob_t} · "
                f"Rück {format_date_de(fq.inbound_date)} {ib_t}"
            ).strip()
            return (
                RyanairFareResult(
                    price=val,
                    currency_symbol=sym,
                    currency_code=code,
                    context_summary=ctx,
                    booking_url=_build_booking_url(origin, dest, fq.outbound_date, fq.inbound_date),
                ),
                True,
                False,
            )
        return None, True, False

    def _query_cheapest_per_day(
        self,
        origin: str,
        dest: str,
        fq: RyanairFlightQuery,
        trace: CheckTraceBuilder,
    ) -> tuple[RyanairFareResult | None, bool, bool]:
        if fq.departure_time_from or fq.flight_number:
            return None, True, False
        month_start = fq.outbound_date.replace(day=1).isoformat()
        url = (
            _CHEAPEST_DAY_URL.format(origin=origin, dest=dest)
            + f"?{urlencode({'outboundMonthOfDate': month_start, 'currency': fq.currency})}"
        )
        data = self._fetch_json(url, f"cheapestPerDay {origin}->{dest}", trace)
        if data is None:
            return None, False, False

        target_iso = fq.outbound_date.isoformat()
        for day_entry in (data.get("outbound") or {}).get("fares") or []:
            if not isinstance(day_entry, dict) or str(day_entry.get("day") or "") != target_iso:
                continue
            if day_entry.get("soldOut"):
                return None, True, True
            if day_entry.get("unavailable"):
                return None, True, False
            parsed = self._parse_price_obj(day_entry.get("price") or {}, fq.currency)
            if parsed is None:
                return None, True, False
            val, code, sym = parsed
            dep_str = str(day_entry.get("departureDate") or "")
            dep_time = dep_str[11:16] if len(dep_str) >= 16 else ""
            ctx = f"{origin}→{dest} am {format_date_de(fq.outbound_date)}" + (f" {dep_time}" if dep_time else "")
            return (
                RyanairFareResult(
                    price=val,
                    currency_symbol=sym,
                    currency_code=code,
                    context_summary=ctx,
                    booking_url=_build_booking_url(origin, dest, fq.outbound_date, None),
                ),
                True,
                False,
            )
        return None, True, False

    def _fetch_json(self, url: str, label: str, trace: CheckTraceBuilder) -> dict[str, Any] | None:
        try:
            resp = self._http.fetch(url, headers=_JSON_HEADERS)
            if resp.status_code != 200:
                trace.add_tool_error(f"ryanair ({label}): HTTP {resp.status_code}")
                return None
            parsed = json.loads(resp.text)
            return parsed if isinstance(parsed, dict) else None
        except Exception as exc:
            trace.add_tool_error(f"ryanair ({label}): {str(exc)[:80]}")
            logger.debug("Ryanair API-Aufruf %s fehlgeschlagen: %s", label, exc)
            return None

    @staticmethod
    def _matches_date_range(dep_iso: str, start: date, end: date) -> bool:
        if len(dep_iso) < 10:
            return False
        try:
            dep_day = date.fromisoformat(dep_iso[:10])
        except ValueError:
            return False
        return start <= dep_day <= end

    @staticmethod
    def _parse_price_obj(price_obj: Any, fallback_code: str) -> tuple[float, str, str] | None:
        if not isinstance(price_obj, dict) or price_obj.get("value") is None:
            return None
        try:
            val = float(price_obj["value"])
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        code = str(price_obj.get("currencyCode") or fallback_code).upper()
        sym = str(price_obj.get("currencySymbol") or _CURRENCY_MAP.get(code.lower(), (code, code))[1])
        return val, code, sym
