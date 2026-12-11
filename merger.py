"""Merge candidate field values from all sources by trust rank.

This step is intentionally implemented as plain, deterministic Python rather
than another AI call: the merge rule itself ("prefer the highest-ranked
non-null source, fall back to lower ranks only for missing fields, never
invent a value") is fully specified and unambiguous, so running it through an
LLM would only add cost, latency, and hallucination risk with no upside.

Source trust order (lower number = more trusted):
  1 = newsletter snippet
  2 = linked article
  3 = linked company webpage
"""

from __future__ import annotations

import dataclasses
import logging
import re
from typing import Any, Optional

import taxonomy
from company_enricher import CompanyRecord

logger = logging.getLogger(__name__)

_SOURCE_FIELDS = [
    "company", "foundation", "location", "round_date",
    "round_type", "deal_size_equity_eur_m", "deal_size_secondary_eur_m",
    "deal_size_debt_eur_m", "deal_size_total_eur_m", "vertical_1",
]

_MONTH_NAMES = {
    # English
    "january": "01", "jan": "01", "february": "02", "feb": "02", "march": "03", "mar": "03",
    "april": "04", "apr": "04", "may": "05", "june": "06", "jun": "06", "july": "07", "jul": "07",
    "august": "08", "aug": "08", "september": "09", "sep": "09", "sept": "09",
    "october": "10", "oct": "10", "november": "11", "nov": "11", "december": "12", "dec": "12",
    # Spanish (this tool's newsletters are Spain-focused and mix languages)
    "enero": "01", "febrero": "02", "marzo": "03", "abril": "04", "mayo": "05", "junio": "06",
    "julio": "07", "agosto": "08", "septiembre": "09", "setiembre": "09", "octubre": "10",
    "noviembre": "11", "diciembre": "12",
    # Italian
    "gennaio": "01", "febbraio": "02", "aprile": "04", "maggio": "05", "giugno": "06",
    "luglio": "07", "settembre": "09", "ottobre": "10", "dicembre": "12",
}

_MONTH_TO_QUARTER = {
    "01": "Q1", "02": "Q1", "03": "Q1",
    "04": "Q2", "05": "Q2", "06": "Q2",
    "07": "Q3", "08": "Q3", "09": "Q3",
    "10": "Q4", "11": "Q4", "12": "Q4",
}


@dataclasses.dataclass
class FinalRow:
    company: Optional[str]
    foundation: Optional[str]
    location: Optional[str]
    brief_description: Optional[str]
    round_date: Optional[str]
    round_year: Optional[str]
    round_month: Optional[str]
    round_quarter: Optional[str]
    round_type: Optional[str]
    deal_size_equity_eur_m: Optional[float]
    deal_size_secondary_eur_m: Optional[float]
    deal_size_debt_eur_m: Optional[float]
    deal_size_total_eur_m: Optional[float]
    vertical_1: Optional[str]
    sector_1: Optional[str]
    investors: list[str]

    def to_row_dict(self) -> dict[str, Any]:
        row = {
            "Company": self.company,
            "Foundation": self.foundation,
            "Location": self.location,
            "Brief Description": self.brief_description,
            "Round Date": self.round_date,
            "Round Year": self.round_year,
            "Round Month": self.round_month,
            "Round Quarter": self.round_quarter,
            "Round Type": self.round_type,
            "Deal Size - Equity Component (€M)": self.deal_size_equity_eur_m,
            "Deal Size - Secondary Component (€M)": self.deal_size_secondary_eur_m,
            "Deal Size - Debt Component (€M)": self.deal_size_debt_eur_m,
            "Deal Size - Total (€M)": self.deal_size_total_eur_m,
            "Vertical 1": self.vertical_1,
            "Sector 1": self.sector_1,
        }
        for i in range(10):
            row[f"Investor {i + 1}"] = self.investors[i] if i < len(self.investors) else None
        return row


def _ranked_sources(record: CompanyRecord) -> list[tuple[int, dict[str, Any]]]:
    sources = []
    for field in (record.newsletter_fields, record.article_fields, record.webpage_fields):
        if field is not None:
            sources.append((field.rank, field.data))
    return sorted(sources, key=lambda pair: pair[0])


def _merge_scalar(field_name: str, ranked: list[tuple[int, dict[str, Any]]], company_name: str) -> Any:
    chosen = None
    chosen_rank = None
    for rank, data in ranked:
        value = data.get(field_name)
        if value in (None, ""):
            continue
        if chosen is None:
            chosen = value
            chosen_rank = rank
        elif value != chosen:
            logger.info(
                "%s: rank %d value for '%s' (%r) disagrees with kept rank %d value (%r) -- keeping higher-ranked value",
                company_name, rank, field_name, value, chosen_rank, chosen,
            )
    return chosen


def _merge_investors(ranked: list[tuple[int, dict[str, Any]]]) -> list[str]:
    for _, data in ranked:
        investors = data.get("investors") or []
        if investors:
            return investors[:10]
    return []


def _city_only(location: Optional[str]) -> Optional[str]:
    """Defensive normalization: the AI is instructed to return the city only,
    but if it still slips in ", Country" (or ", Region, Country"), keep just
    the first comma-separated segment rather than relying on the prompt alone."""
    if not location:
        return None
    return location.split(",")[0].strip() or None


def _parse_round_date(round_date: Optional[str]) -> Optional[tuple[int, int, int]]:
    """Parse a free-text round date -- in any of the formats actually seen in
    practice (ISO, "Month Day, Year", "Day de Month de Year", bare numeric) --
    into (day, month, year) ints, or None if genuinely unparseable.

    Numeric day/month order is resolved unambiguously when one of the two
    numbers is >12; if both are <=12 it defaults to day-first, since these
    newsletters are European/day-first by convention whenever they do use a
    bare numeric date (confirmed in practice, e.g. "24-06-2026").
    """
    if not round_date:
        return None

    # ISO format (YYYY-MM-DD) is unambiguous -- year always comes first.
    # No trailing \b: a full timestamp like "2026-06-24T07:16:03" has no word
    # boundary between the day digits and "T" (both are \w), which would
    # otherwise make the match fail right when day-of-month is 2 digits.
    iso_match = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", round_date)
    if iso_match:
        year, month, day = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return day, month, year

    lowered = round_date.lower()

    # "<day> [de] <month name> [de] <year>" -- e.g. "25 de Junio de 2026",
    # "3 julio, 2026", "22 June 2026".
    day_month_match = re.search(
        r"\b(\d{1,2})\s+(?:de\s+)?([a-zà-ÿ]+),?\s+(?:de\s+)?(\d{4})\b", lowered
    )
    if day_month_match:
        month = _MONTH_NAMES.get(day_month_match.group(2))
        if month:
            return int(day_month_match.group(1)), int(month), int(day_month_match.group(3))

    # "<month name> <day>, <year>" -- e.g. "June 22, 2026".
    month_day_match = re.search(r"\b([a-zà-ÿ]+)\s+(\d{1,2}),?\s+(\d{4})\b", lowered)
    if month_day_match:
        month = _MONTH_NAMES.get(month_day_match.group(1))
        if month:
            return int(month_day_match.group(2)), int(month), int(month_day_match.group(3))

    # Bare numeric date, e.g. "24-06-2026".
    numeric_match = re.match(r"\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b", round_date)
    if numeric_match:
        first, second, year = (
            int(numeric_match.group(1)), int(numeric_match.group(2)), int(numeric_match.group(3))
        )
        if first > 12 and 1 <= second <= 12:
            return first, second, year
        if second > 12 and 1 <= first <= 12:
            return second, first, year
        if 1 <= first <= 12 and 1 <= second <= 12:
            return first, second, year  # genuinely ambiguous -- default day-first

    return None


def _normalize_round_date(round_date: Optional[str]) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Returns (formatted "DD/MM/YYYY" date, year, month, quarter).

    If the date can't be parsed, the original free-text value is left
    untouched (returned as-is) rather than losing it -- only year/month/quarter
    stay null in that case.
    """
    parsed = _parse_round_date(round_date)
    if not parsed:
        return round_date, None, None, None
    day, month, year = parsed
    month_str = f"{month:02d}"
    formatted = f"{day:02d}/{month_str}/{year}"
    return formatted, str(year), month_str, _MONTH_TO_QUARTER[month_str]


def merge_fields(record: CompanyRecord, newsletter_issue_date: Optional[str] = None) -> FinalRow:
    """Merge one company's per-source fields into the final row.

    `newsletter_issue_date` (the newsletter's own send/publish date, the
    same for every company in a given PDF) is used only as a last-resort
    fallback when no source gave a more specific round_date -- this
    guarantees every company ends up with *some* date, even one whose only
    link was to its own site (which has no article to date).
    """
    company_name = record.deal.company_name
    ranked = _ranked_sources(record)

    merged = {field: _merge_scalar(field, ranked, company_name) for field in _SOURCE_FIELDS}

    if not merged["company"]:
        merged["company"] = company_name

    merged["location"] = _city_only(merged["location"])

    # Most newsletter/article snippets report a single, unqualified round-size
    # figure with no separate secondary/debt breakdown -- without that
    # breakdown we don't actually know how much of it is equity, so it belongs
    # in deal_size_total_eur_m, not deal_size_equity_eur_m. The AI is
    # inconsistent about which of the two fields it puts an unqualified figure
    # in, so normalize deterministically here: whenever there's no
    # secondary/debt breakdown, consolidate whatever single figure was found
    # into Total and leave Equity blank.
    if merged["deal_size_secondary_eur_m"] is None and merged["deal_size_debt_eur_m"] is None:
        single_figure = merged["deal_size_total_eur_m"] if merged["deal_size_total_eur_m"] is not None else merged["deal_size_equity_eur_m"]
        merged["deal_size_total_eur_m"] = single_figure
        merged["deal_size_equity_eur_m"] = None

    if not merged["round_date"] and newsletter_issue_date:
        merged["round_date"] = newsletter_issue_date

    round_date, round_year, round_month, round_quarter = _normalize_round_date(merged["round_date"])
    sector_1 = taxonomy.sector_for_vertical(merged["vertical_1"])

    return FinalRow(
        company=merged["company"],
        foundation=merged["foundation"],
        location=merged["location"],
        brief_description=None,
        round_date=round_date,
        round_year=round_year,
        round_month=round_month,
        round_quarter=round_quarter,
        round_type=merged["round_type"],
        deal_size_equity_eur_m=merged["deal_size_equity_eur_m"],
        deal_size_secondary_eur_m=merged["deal_size_secondary_eur_m"],
        deal_size_debt_eur_m=merged["deal_size_debt_eur_m"],
        deal_size_total_eur_m=merged["deal_size_total_eur_m"],
        vertical_1=merged["vertical_1"],
        sector_1=sector_1,
        investors=_merge_investors(ranked),
    )
