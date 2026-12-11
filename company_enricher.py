"""Enrich one company/deal with its linked webpage/article, then hand
everything to the merger.

Each deal from deal_identifier.py carries a small list of *unclassified*
candidate URLs -- we don't know yet whether a given link is the company's
own site or a third-party press article, because that can't be reliably
judged from newsletter anchor text alone (e.g. "more from the founders"
could be either). We fetch each candidate here and classify it by comparing
its actual resolved domain against the company name -- the same fetch we
need to do anyway, so this adds no extra network calls.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import random
import re
import time
from typing import Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from ai_client import AIDealClient, AIStepError, ExtractedField, InsufficientQuotaError
from config import (
    HTTP_HEADERS,
    HTTP_TIMEOUT_SECONDS,
    MAX_FETCHED_PAGE_CHARS,
    MAX_RETRIES,
    RETRY_BASE_DELAY_SECONDS,
    RETRY_MAX_DELAY_SECONDS,
)
from deal_identifier import DealCandidate

logger = logging.getLogger(__name__)

# Cap how many of a deal's candidate links we fetch, in case identify_deals
# over-collects (e.g. a noisy snippet with several unrelated-looking links).
MAX_CANDIDATE_URLS_PER_DEAL = 3


@dataclasses.dataclass
class CompanyRecord:
    deal: DealCandidate
    newsletter_fields: Optional[ExtractedField]
    article_fields: Optional[ExtractedField]
    webpage_fields: Optional[ExtractedField]


# ---------------------------------------------------------------------------
# HTTP fetching
# ---------------------------------------------------------------------------

def verify_url(url: str) -> requests.Response:
    """Diagnostic helper: GET a URL and log its redirect chain.

    Kept as a standalone utility (e.g. for manually checking a suspicious
    newsletter link from a REPL) separate from the pipeline's own fetch,
    which does the same GET but goes straight to parsing the page.
    """
    response = requests.get(url, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=True)

    logger.debug("Input URL:  %s", url)
    logger.debug("Final URL:  %s", response.url)
    logger.debug("Final code: %s", response.status_code)

    if response.history:
        logger.debug("Redirect chain:")
        for step in response.history:
            location = step.headers.get("Location", "")
            logger.debug("- %s %s -> %s", step.status_code, step.url, location)
    else:
        logger.debug("No redirects.")

    return response


def _fetch_with_retry(url: str) -> Optional[requests.Response]:
    last_exc: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        try:
            response = requests.get(
                url, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT_SECONDS, allow_redirects=True
            )
            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code}")
            else:
                return response
        except requests.RequestException as e:
            last_exc = e
        delay = min(
            RETRY_BASE_DELAY_SECONDS * (2 ** attempt) + random.uniform(0, 1),
            RETRY_MAX_DELAY_SECONDS,
        )
        logger.warning("Fetch of %s failed (attempt %d/%d): %s -- retrying in %.1fs",
                        url, attempt + 1, MAX_RETRIES, last_exc, delay)
        time.sleep(delay)
    logger.warning("Giving up fetching %s after %d attempts: %s", url, MAX_RETRIES, last_exc)
    return None


@dataclasses.dataclass
class FetchedPage:
    final_url: str
    domain: str
    text: str
    published_date: Optional[str] = None


def _extract_published_date(soup: BeautifulSoup) -> Optional[str]:
    """Best-effort extraction of a page's publish date from common HTML
    metadata -- deterministic (not AI-guessed), so this is only ever used
    when the page actually states it, never inferred."""
    meta_lookups = [
        {"property": "article:published_time"},
        {"name": "article:published_time"},
        {"name": "date"},
        {"name": "publish-date"},
        {"name": "publication_date"},
        {"itemprop": "datePublished"},
    ]
    for attrs in meta_lookups:
        tag = soup.find("meta", attrs=attrs)
        if tag and tag.get("content"):
            return tag["content"].strip()

    time_tag = soup.find("time", attrs={"datetime": True})
    if time_tag and time_tag.get("datetime"):
        return time_tag["datetime"].strip()

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("datePublished"):
                return str(item["datePublished"]).strip()

    return None


def fetch_page(url: str) -> Optional[FetchedPage]:
    """Fetch a single URL and return its final (post-redirect) domain,
    visible text, and publish date (if stated in the page's own metadata),
    or None on failure."""
    response = _fetch_with_retry(url)
    if response is None or response.status_code != 200:
        return None

    if response.history:
        logger.debug("Redirect chain for %s: -> %s", url, response.url)

    content_type = response.headers.get("Content-Type", "")
    if "html" not in content_type and "text" not in content_type:
        logger.debug("Skipping non-HTML content at %s (%s)", url, content_type)
        return None

    domain = urlparse(response.url).netloc
    if domain.startswith("www."):
        domain = domain[4:]

    soup = BeautifulSoup(response.text, "html.parser")
    published_date = _extract_published_date(soup)
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    text = " ".join(soup.stripped_strings)[:MAX_FETCHED_PAGE_CHARS]

    return FetchedPage(final_url=response.url, domain=domain, text=text, published_date=published_date)


# ---------------------------------------------------------------------------
# Classifying a fetched link as "company's own site" vs "press article"
# ---------------------------------------------------------------------------

def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_companys_own_domain(company_name: str, domain: str) -> bool:
    """Heuristic: does this resolved domain look like the company's own site?

    Real examples this needs to get right (from an actual newsletter run):
    "Example AI" -> getexample.ai (yes), "Northwind Smart Mapping" ->
    northwindsm.com (yes), "ExampleCo.com" -> examplenews.com (no, that's a
    press article), "Contoso Photonics" -> examplevcnews.com (no).

    A plain full-name substring match misses cases like "getprosper" (the
    domain adds a prefix) or "xcaliburmp" (drops a word from the name), so
    instead we check whether the company's first significant word (>= 4
    alnum chars, to avoid false positives on short/generic words) appears
    anywhere in the domain.
    """
    words = re.findall(r"[a-z0-9]+", company_name.lower())
    domain_norm = _normalize(domain)
    if not domain_norm:
        return False
    for word in words:
        if len(word) >= 4 and word in domain_norm:
            return True
    return False


def _classify_and_fetch(
    company_name: str, candidate_urls: list[str],
) -> tuple[Optional[FetchedPage], Optional[FetchedPage]]:
    """Fetch each candidate URL and sort them into (article, webpage) --
    the first fetched page classified as a press article, and the first
    classified as the company's own site. Either may be None."""
    article: Optional[FetchedPage] = None
    webpage: Optional[FetchedPage] = None

    for url in candidate_urls[:MAX_CANDIDATE_URLS_PER_DEAL]:
        if article is not None and webpage is not None:
            break
        page = fetch_page(url)
        if page is None:
            logger.warning("Could not fetch candidate link for %s: %s", company_name, url)
            continue

        if _is_companys_own_domain(company_name, page.domain):
            if webpage is None:
                webpage = page
        else:
            if article is None:
                article = page

    return article, webpage


# ---------------------------------------------------------------------------
# Enrichment
# ---------------------------------------------------------------------------

def _fill_round_date_from_page(data: dict, page: FetchedPage) -> None:
    """If the AI didn't find a round_date in the page text but the page's own
    HTML metadata states a publish date, use that instead of leaving it
    blank -- a deterministic fallback, not an AI guess."""
    if not data.get("round_date") and page.published_date:
        # HTML metadata dates are often a full ISO timestamp (e.g.
        # "2026-06-26T10:59:48.000Z") -- a round has no meaningful time-of-day,
        # so keep just the date part for a clean, human-readable spreadsheet value.
        data["round_date"] = page.published_date.split("T")[0]


def enrich_company(deal: DealCandidate, ai_client: AIDealClient) -> CompanyRecord:
    logger.info("Enriching company: %s", deal.company_name)

    # (a) + (b): parse the exact newsletter snippet -- rank 1, highest trust.
    newsletter_fields: Optional[ExtractedField] = None
    try:
        data = ai_client.parse_company_snippet(deal.snippet)
        newsletter_fields = ExtractedField(source="newsletter", rank=1, data=data)
    except InsufficientQuotaError:
        raise  # never worth degrading silently -- let the whole run stop.
    except AIStepError as e:
        logger.warning("Failed to parse newsletter snippet for %s: %s", deal.company_name, e)

    article_page, webpage_page = _classify_and_fetch(deal.company_name, deal.candidate_urls)

    # (d): linked article -- rank 2.
    article_fields: Optional[ExtractedField] = None
    if article_page:
        try:
            data = ai_client.parse_article(article_page.text)
            _fill_round_date_from_page(data, article_page)
            article_fields = ExtractedField(source="article", rank=2, data=data)
        except InsufficientQuotaError:
            raise  # never worth degrading silently -- let the whole run stop.
        except AIStepError as e:
            logger.warning("Failed to parse article for %s: %s", deal.company_name, e)

    # (c): linked company webpage -- rank 3.
    # Deliberately NOT filling round_date from this page's metadata: a
    # company's own site's "publish date" reflects whenever that page was
    # last authored/deployed, which has nothing to do with when a specific
    # funding round closed (seen in practice: a company's homepage dated
    # 2023 got used as the round date for a round covered in a 2026
    # newsletter). A genuine press article's publish date is a reasonable
    # proxy for a news event; a company's own marketing page is not.
    webpage_fields: Optional[ExtractedField] = None
    if webpage_page:
        try:
            data = ai_client.parse_company_webpage(webpage_page.text)
            webpage_fields = ExtractedField(source="webpage", rank=3, data=data)
        except InsufficientQuotaError:
            raise  # never worth degrading silently -- let the whole run stop.
        except AIStepError as e:
            logger.warning("Failed to parse company webpage for %s: %s", deal.company_name, e)

    return CompanyRecord(
        deal=deal,
        newsletter_fields=newsletter_fields,
        article_fields=article_fields,
        webpage_fields=webpage_fields,
    )
