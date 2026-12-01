"""Datums-Extraktion, Datums-Grounding & Teaser-Preis-Filter für datumsgebundene Price-Alerts."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from urllib.parse import parse_qs, urlparse

from src.detectors.comparators import find_unit_value_matches

_MONTH_NAMES: dict[str, int] = {
    "jan": 1, "januar": 1, "jänner": 1, "jaenner": 1, "january": 1,
    "feb": 2, "februar": 2, "february": 2,
    "mär": 3, "maer": 3, "mrz": 3, "märz": 3, "maerz": 3, "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "mai": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12, "dec": 12, "december": 12,
}
_MONTH_DISPLAY_TOKENS: dict[int, tuple[str, ...]] = {
    1: ("januar", "jan", "january"),
    2: ("februar", "feb", "february"),
    3: ("märz", "maerz", "mrz", "mär", "mar", "march"),
    4: ("april", "apr"),
    5: ("mai", "may"),
    6: ("juni", "jun", "june"),
    7: ("juli", "jul", "july"),
    8: ("august", "aug"),
    9: ("september", "sept", "sep"),
    10: ("oktober", "okt", "october", "oct"),
    11: ("november", "nov"),
    12: ("dezember", "dez", "december", "dec"),
}
_MONTH_ALTS = "|".join(sorted(_MONTH_NAMES, key=len, reverse=True))
_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_DMY_FULL_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(20\d{2}|\d{2})(?!\d)")
_DMY_SHORT_RE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(?!\d)")
_DAY_MONTH_RE = re.compile(
    rf"(?<!\d)(\d{{1,2}})\.?\s*({_MONTH_ALTS})\.?(?:\s+(20\d{{2}}))?\b",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    rf"\b({_MONTH_ALTS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(20\d{{2}}))?(?!\d)",
    re.IGNORECASE,
)
_URL_DATE_PARAMS: tuple[str, ...] = ("dateout", "datein", "departuredate", "returndate", "date")
_TEASER_PREFIX_RE = re.compile(
    r"(?:\b(?:schon\s+ab|bereits\s+ab|flüge\s+ab|fluege\s+ab|preise\s+ab|tickets\s+ab|"
    r"ab|starting\s+(?:at|from)|fares?\s+from|flights?\s+from|as\s+low\s+as|from)\s*)$",
    re.IGNORECASE,
)


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _infer_upcoming_year(month: int, day: int, ref: date) -> date | None:
    candidate = _safe_date(ref.year, month, day)
    if candidate is not None and candidate >= ref:
        return candidate
    return _safe_date(ref.year + 1, month, day)


def _extract_dates_from_single_text(text: str, ref: date) -> list[tuple[int, date]]:
    if not text:
        return []
    found: list[tuple[int, date]] = []
    consumed: list[tuple[int, int]] = []

    def _add(start: int, end: int, dt: date | None) -> None:
        if dt is None:
            return
        if any(not (end <= cs or start >= ce) for cs, ce in consumed):
            return
        consumed.append((start, end))
        found.append((start, dt))

    if "http://" in text or "https://" in text:
        parsed_url = urlparse(text.strip())
        qs = {k.lower(): v for k, v in parse_qs(parsed_url.query).items()}
        for key in _URL_DATE_PARAMS:
            for raw_val in qs.get(key, []):
                m = _ISO_DATE_RE.search(raw_val)
                if m:
                    dt = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                    if dt is not None:
                        found.append((-1, dt))

    for m in _ISO_DATE_RE.finditer(text):
        _add(m.start(), m.end(), _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3))))

    for m in _DMY_FULL_RE.finditer(text):
        raw_y = int(m.group(3))
        year = 2000 + raw_y if raw_y < 100 else raw_y
        _add(m.start(), m.end(), _safe_date(year, int(m.group(2)), int(m.group(1))))

    for m in _DAY_MONTH_RE.finditer(text):
        month = _MONTH_NAMES.get(m.group(2).lower())
        if not month:
            continue
        day = int(m.group(1))
        dt = _safe_date(int(m.group(3)), month, day) if m.group(3) else _infer_upcoming_year(month, day, ref)
        _add(m.start(), m.end(), dt)

    for m in _MONTH_DAY_RE.finditer(text):
        month = _MONTH_NAMES.get(m.group(1).lower())
        if not month:
            continue
        day = int(m.group(2))
        dt = _safe_date(int(m.group(3)), month, day) if m.group(3) else _infer_upcoming_year(month, day, ref)
        _add(m.start(), m.end(), dt)

    for m in _DMY_SHORT_RE.finditer(text):
        day, month = int(m.group(1)), int(m.group(2))
        if 1 <= day <= 31 and 1 <= month <= 12:
            _add(m.start(), m.end(), _infer_upcoming_year(month, day, ref))

    found.sort(key=lambda item: item[0])
    return found


def extract_target_dates(*texts: str, reference_date: date | None = None) -> tuple[date, ...]:
    """Extrahiert alle expliziten Zieldaten (dedupliziert in Reihenfolge) aus Regeltexten & URLs."""
    ref = reference_date or datetime.now(UTC).date()
    ordered: list[date] = []
    for text in texts:
        for _pos, dt in _extract_dates_from_single_text(text or "", ref):
            if dt not in ordered:
                ordered.append(dt)
    return tuple(ordered)


def format_date_de(dt: date) -> str:
    """Formatiert ein Datum kompakt im deutschen Format `TT.MM.JJJJ`."""
    return dt.strftime("%d.%m.%Y")


def _build_date_patterns(dt: date) -> tuple[re.Pattern[str], ...]:
    d, m, y = dt.day, dt.month, dt.year
    d2, m2, y2 = f"{d:02d}", f"{m:02d}", f"{y % 100:02d}"
    d_pat = f"0?{d}" if d < 10 else d2
    m_pat = f"0?{m}" if m < 10 else m2
    month_words = "|".join(_MONTH_DISPLAY_TOKENS[m])
    return (
        re.compile(rf"(?<!\d){y}[-/]{m_pat}[-/]{d_pat}(?!\d)"),
        re.compile(rf"(?<!\d){d_pat}\.{m_pat}\.(?:{y}|{y2})(?!\d)"),
        re.compile(rf"(?<!\d){d_pat}\.{m_pat}\.(?!\s*\d{{2,4}})"),
        re.compile(rf"(?<!\d){d_pat}/{m_pat}/(?:{y}|{y2})(?!\d)"),
        re.compile(rf"(?<!\d){d_pat}\.?\s*(?:{month_words})\.?(?:\s+{y})?\b", re.IGNORECASE),
        re.compile(rf"\b(?:{month_words})\.?\s+{d_pat}(?:st|nd|rd|th)?(?:,?\s+{y})?(?!\d)", re.IGNORECASE),
    )


def find_date_spans(text: str, target_date: date) -> list[tuple[int, int]]:
    """Findet alle Text-Spans, die `target_date` eindeutig nennen (verhindert Falsch-Jahres-Treffer)."""
    if not text:
        return []
    spans: list[tuple[int, int]] = []
    for pat in _build_date_patterns(target_date):
        for match in pat.finditer(text):
            tail = text[match.end() : match.end() + 8]
            year_match = re.match(r"^\s*,?\s*(20\d{2})\b", tail)
            if year_match and int(year_match.group(1)) != target_date.year:
                continue
            spans.append((match.start(), match.end()))
    return spans


def text_mentions_date(text: str, target_date: date) -> bool:
    """True, wenn `text` das konkrete `target_date` in einem gängigen DE/EN/ISO-Format enthält."""
    return bool(find_date_spans(text, target_date))


def text_mentions_all_dates(text: str, target_dates: tuple[date, ...]) -> bool:
    """True, wenn alle geforderten Zieldaten im Text vorkommen (leeres Tuple -> True)."""
    return all(text_mentions_date(text, dt) for dt in target_dates)


def ensure_dates_in_query(query: str, target_dates: tuple[date, ...]) -> str:
    """Ergänzt fehlende Zieldaten an eine Suchanfrage, damit Datumsbezug nie verloren geht."""
    clean = " ".join((query or "").split())
    if not clean or not target_dates:
        return clean
    missing = [format_date_de(dt) for dt in target_dates if not text_mentions_date(clean, dt)]
    if not missing:
        return clean
    return f"{clean} {' '.join(missing)}"


def is_teaser_price_context(text: str, price_start: int) -> bool:
    """Erkennt generische Lock-/Einstiegspreise wie `ab 14,99 €` oder `from €19.99`."""
    prefix = text[max(0, price_start - 35) : price_start]
    for sep in (".", ";", "\n", "|"):
        if sep in prefix:
            prefix = prefix.rsplit(sep, 1)[-1]
    return bool(_TEASER_PREFIX_RE.search(prefix))


def extract_non_teaser_unit_values(text: str, unit: str) -> list[float]:
    """Extrahiert Einheits-Werte unter Ausschluss generischer `ab X €` / `from €X` Teaser-Preise."""
    return [
        val
        for val, start, _end in find_unit_value_matches(text, unit)
        if not is_teaser_price_context(text, start)
    ]


def extract_date_proximate_unit_values(
    text: str,
    unit: str,
    target_dates: tuple[date, ...],
    window_chars: int = 160,
) -> list[float]:
    """Findet Nicht-Teaser-Preise, die in unmittelbarer Nähe zu den Zieldaten im Text stehen."""
    if not text or not unit or not target_dates:
        return []
    date_spans = [span for dt in target_dates for span in find_date_spans(text, dt)]
    if not date_spans:
        return []

    scored: list[tuple[int, float]] = []
    for val, start, end in find_unit_value_matches(text, unit):
        if is_teaser_price_context(text, start):
            continue
        dist = min(
            0 if not (end < ds or start > de) else min(abs(start - de), abs(ds - end))
            for ds, de in date_spans
        )
        if dist <= window_chars:
            scored.append((dist, val))
    scored.sort(key=lambda item: item[0])
    return [val for _dist, val in scored]
