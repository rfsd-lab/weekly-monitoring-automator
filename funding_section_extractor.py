"""Isolate the "Startup funding news" section from the cleaned newsletter text."""

from __future__ import annotations

import dataclasses
import logging
from typing import Optional

from ai_client import AIDealClient

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class FundingSection:
    found: bool
    text: Optional[str]


def extract_funding_section(cleaned_text: str, ai_client: AIDealClient) -> FundingSection:
    result = ai_client.extract_funding_section(cleaned_text)
    section = FundingSection(found=result["found"], text=result["section_text"])

    if not section.found or not section.text:
        logger.warning(
            "Could not find a 'Startup funding news' section in the newsletter. "
            "Falling back to using the entire cleaned newsletter text."
        )
        return FundingSection(found=False, text=cleaned_text)

    logger.info("Found funding section (%d characters)", len(section.text))
    return section
