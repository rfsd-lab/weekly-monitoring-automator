"""Identify each company/deal entry within the funding section."""

from __future__ import annotations

import dataclasses
import logging

from ai_client import AIDealClient

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class DealCandidate:
    company_name: str
    snippet: str
    candidate_urls: list[str]


def _resolve_links(values: list[str], link_map: dict[str, str]) -> list[str]:
    """Resolve `LINKREFn` placeholder tokens back to real URLs, deduped.

    The AI is given placeholder tokens instead of real URLs (see
    pdf_reader.py) to keep the request small enough for small-model token
    budgets. Each value may be a placeholder or an already-plain URL the
    model copied verbatim. Whether a resolved URL is the company's own site
    or a press article isn't decided here -- see company_enricher.py.
    """
    resolved: list[str] = []
    for value in values:
        if not value:
            continue
        url = link_map.get(value, value)
        if url not in resolved:
            resolved.append(url)
    return resolved


def identify_deals(section_text: str, ai_client: AIDealClient, link_map: dict[str, str]) -> list[DealCandidate]:
    result = ai_client.identify_deals(section_text)
    deals = [
        DealCandidate(
            company_name=d["company_name"],
            snippet=d["snippet"],
            candidate_urls=_resolve_links(d["links"], link_map),
        )
        for d in result["deals"]
    ]
    logger.info("Identified %d company/deal entries", len(deals))
    return deals
