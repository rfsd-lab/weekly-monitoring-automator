"""Wrapper around the Groq API for every AI step in the pipeline.

Design notes:
- Each AI task has its own prompt (system + user) -- no single "do everything"
  prompt. Prompts live as module-level constants right next to the method
  that uses them, so the exact wording is easy to find and edit.
- Every task uses Groq's strict JSON-schema structured outputs
  (`response_format={"type": "json_schema", ...}`), so the response is
  *guaranteed* to be valid JSON matching the schema. As of writing, strict
  JSON-schema mode on Groq is only supported by the `openai/gpt-oss-*`
  models (see config.DEFAULT_MODEL).
- All network calls go through `_with_retry`, a small exponential-backoff
  wrapper (the SDK already retries connection/429/5xx errors internally,
  but this adds an outer safety net, logs each retry, and fails fast on
  non-retryable errors like insufficient credits).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import random
import time
from typing import Any, Optional

import groq

import taxonomy
from config import MAX_RETRIES, RETRY_BASE_DELAY_SECONDS, RETRY_MAX_DELAY_SECONDS

logger = logging.getLogger(__name__)


class AIStepError(Exception):
    """Raised when an AI step fails after retries, or returns unparseable JSON."""


class InsufficientQuotaError(AIStepError):
    """Raised when the Groq account has no credits/billing -- never worth retrying
    or silently swallowing, so callers should let this propagate and stop the run."""


@dataclasses.dataclass
class ExtractedField:
    """One source's contribution of structured fields for a single company.

    `rank` follows the trust order from the spec: 1 = newsletter snippet
    (highest trust), 2 = linked article, 3 = linked company webpage,
    4 = web search (lowest trust, cross-check only).
    """

    source: str
    rank: int
    data: dict[str, Any]


# ---------------------------------------------------------------------------
# Shared schema for every "parse text into deal fields" task (snippet,
# webpage, article, web-search summary all produce this same shape).
# ---------------------------------------------------------------------------

# The only valid values for `round_type`. Anything that doesn't clearly map
# to one of these (debt, M&A, capital increase, IPO, Series D+, undisclosed
# stage, etc.) must come back as null rather than an invented/free-text label.
ROUND_TYPE_VALUES = ["Pre-Seed", "Seed", "Series A", "Series B", "Series C", "Growth VC"]

DEAL_FIELDS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "company": {"type": ["string", "null"]},
        "foundation": {"type": ["string", "null"], "description": "Year or date the company was founded, if stated."},
        "location": {"type": ["string", "null"], "description": "HQ CITY ONLY (e.g. 'Barcelona') -- never include the country or region."},
        "round_date": {"type": ["string", "null"], "description": "Date of the funding round as stated in the source text (any format)."},
        "round_type": {
            "type": ["string", "null"],
            "enum": ROUND_TYPE_VALUES + [None],
            "description": (
                "Funding round stage -- must be exactly one of: "
                + ", ".join(ROUND_TYPE_VALUES)
                + ". Null if the round doesn't clearly fit one of these (e.g. debt, M&A, "
                "capital increase, IPO, Series D or later, undisclosed stage)."
            ),
        },
        "deal_size_equity_eur_m": {"type": ["number", "null"], "description": "Equity component of the round, in EUR millions, only if EUR is explicit or already the source currency. Only non-null if the source explicitly breaks out an equity component distinct from a separate secondary/debt component -- do NOT use this for a single unqualified round-size figure (that goes in deal_size_total_eur_m instead)."},
        "deal_size_secondary_eur_m": {"type": ["number", "null"], "description": "Secondary component of the round, in EUR millions. Only non-null if the source explicitly calls out a secondary component distinct from the primary raise."},
        "deal_size_debt_eur_m": {"type": ["number", "null"], "description": "Debt component of the round, in EUR millions. Only non-null if the source explicitly calls out a debt component."},
        "deal_size_total_eur_m": {"type": ["number", "null"], "description": "Total round size, in EUR millions. If the source states just one overall round-size figure with no separate secondary/debt breakdown, put it here."},
        "vertical_1": {
            "type": ["string", "null"],
            "enum": taxonomy.VERTICAL_VALUES + [None],
            "description": "Primary industry vertical -- must be exactly one of the provided enum values, or null if none clearly fit.",
        },
        "investors": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Investor names in the order mentioned. If a lead investor is explicitly identified, list it first.",
        },
        "currency_note": {
            "type": ["string", "null"],
            "description": "If the source states an amount in a non-EUR currency and does not give an explicit EUR conversion, record the original figure/currency here (e.g. '$12M, no EUR conversion given') and leave the EUR deal-size fields null.",
        },
    },
    "required": [
        "company", "foundation", "location", "round_date",
        "round_type", "deal_size_equity_eur_m", "deal_size_secondary_eur_m",
        "deal_size_debt_eur_m", "deal_size_total_eur_m", "vertical_1",
        "investors", "currency_note",
    ],
    "additionalProperties": False,
}

_DEAL_FIELDS_RULES = """
Rules:
- Only use information explicitly present in the given text. Never invent or guess a value.
- If a field is not stated, return null for it (or an empty array for investors).
- location must be the city only -- e.g. "Barcelona", not "Barcelona, Spain" or "Spain".
  Never include the country or region.
- round_type must be exactly one of: """ + ", ".join(ROUND_TYPE_VALUES) + """. Map varied
  phrasing onto these categories where the meaning clearly matches (e.g. "seed extension" or
  "seed round" -> "Seed"; "series A round" -> "Series A"; "growth round", "growth equity", or
  "late-stage" -> "Growth VC"). If the source describes something that isn't one of these six
  stages (e.g. debt, M&A, a "capital increase" with no stage given, an IPO, Series D or later,
  or the stage simply isn't stated), return null for round_type rather than forcing the closest
  label or inventing one that isn't in the list.
- vertical_1 must be exactly one of the enum values given in the schema (a fixed industry
  taxonomy) -- pick whichever one best matches what the company does, or null if genuinely
  none fit. Do not invent a vertical outside this list.
- Report monetary figures in EUR millions only if EUR is explicitly stated or is clearly
  already the source currency. If the source uses another currency (e.g. USD, GBP) and does
  not give an explicit EUR-converted figure, leave the EUR deal-size fields null and put the
  original figure/currency in `currency_note` instead of converting it yourself.
- If the source states just ONE overall round-size figure (the common case -- most sources
  don't break the round into components), put it in deal_size_total_eur_m, NOT
  deal_size_equity_eur_m -- without an explicit breakdown we don't actually know how much of
  it is equity. Only use deal_size_equity_eur_m / deal_size_secondary_eur_m /
  deal_size_debt_eur_m when the source explicitly breaks the round into separate components
  (e.g. "€10M equity plus €5M debt, €15M total").
- If a lead investor is explicitly called out (e.g. "led by X"), list it first in `investors`.
- Respond with JSON only, matching the given schema exactly. Do not include any prose,
  explanation, or markdown formatting outside the JSON.
"""


class AIDealClient:
    def __init__(self, api_key: str, model: str) -> None:
        self.model = model
        self.client = groq.Groq(api_key=api_key)

    # -- retry helper --------------------------------------------------

    def _with_retry(self, fn, *args, **kwargs):
        last_exc: Optional[Exception] = None
        for attempt in range(MAX_RETRIES):
            retry_after: Optional[float] = None
            try:
                return fn(*args, **kwargs)
            except groq.RateLimitError as e:
                if _is_insufficient_quota(e):
                    # Billing/credits problem, not a transient rate limit -- retrying
                    # will never succeed, so fail immediately with an actionable message.
                    raise InsufficientQuotaError(
                        "Groq account has insufficient quota/credits. Check your plan and "
                        "billing at https://console.groq.com/settings/billing and try again. "
                        f"Raw error: {e}"
                    ) from e
                last_exc = e
                # A genuine rolling-window rate limit (as opposed to a single
                # oversized request) -- Groq tells us exactly how long to wait
                # via Retry-After, which is far more reliable than guessing
                # with our own backoff formula.
                retry_after = _get_retry_after_seconds(e)
            except groq.APIConnectionError as e:
                last_exc = e
            except groq.InternalServerError as e:
                last_exc = e
            except groq.APIStatusError as e:
                if _is_request_too_large(e):
                    # The prompt + max_tokens for this single call exceeds the account's
                    # per-minute token budget outright -- retrying the same payload will
                    # fail identically every time, so stop and say so clearly.
                    raise AIStepError(
                        "This request is too large for your Groq plan's per-minute token "
                        "budget (this can happen on very long or link-heavy newsletters). "
                        "Try a smaller/cheaper model via GROQ_MODEL (e.g. "
                        "'openai/gpt-oss-20b'), or upgrade your plan at "
                        f"https://console.groq.com/settings/billing. Raw error: {e}"
                    ) from e
                raise
            delay = retry_after if retry_after is not None else min(
                RETRY_BASE_DELAY_SECONDS * (2 ** attempt) + random.uniform(0, 1),
                RETRY_MAX_DELAY_SECONDS,
            )
            logger.warning(
                "AI call failed (attempt %d/%d): %s -- retrying in %.1fs",
                attempt + 1, MAX_RETRIES, last_exc, delay,
            )
            time.sleep(delay)
        raise AIStepError(f"AI call failed after {MAX_RETRIES} attempts: {last_exc}") from last_exc

    def _call_structured(
        self, system: str, user: str, schema_name: str, schema: dict[str, Any],
        max_tokens: int = 4096,
    ) -> dict[str, Any]:
        """Call the API with a strict JSON-schema output format and return the parsed dict."""

        def _do_call():
            return self.client.chat.completions.create(
                model=self.model,
                max_tokens=max_tokens,
                # These are pure extraction tasks, not multi-step reasoning --
                # gpt-oss models spend part of max_tokens on hidden reasoning
                # tokens before writing the visible answer, so without this the
                # real output can get cut off well before finishing (seen in
                # practice: a "copy this section verbatim" response truncated
                # mid-sentence, having used its whole budget on reasoning first).
                reasoning_effort="low",
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "schema": schema, "strict": True},
                },
            )

        response = self._with_retry(_do_call)
        text = response.choices[0].message.content
        return _validate_json(text, schema)

    # -- Task 0: extract the newsletter's own issue/send date -------------
    # Used as a round_date fallback so every company has *some* date, even
    # when no per-company date or article-page date is available.

    _ISSUE_DATE_SYSTEM_PROMPT = """You are an information extraction engine for email newsletters.
Given the raw text of an email (which may itself be a forward of another email), find the
date the underlying NEWSLETTER was originally sent/published -- not the date it was later
forwarded to someone else.

This text often contains email header blocks like:
  Subject: FW: Startup Weekly #123...
  Date: Thursday, 2 July 2026 at 19:39:39 ...       <- this is the FORWARD date, ignore it
  From: Example Sender
  To: Example Recipient
  From: Startup Weekly Newsletter <newsletter@example.com>
  Sent: lunedi 29 giugno 2026 07:38                  <- this is the ORIGINAL send date, use this
  To: Example Sender <sender@example.org>
  Subject: Startup Weekly #123...

When there are multiple "Date:"/"Sent:" header lines nested like this (a forward of a forward
is possible too), always pick the EARLIEST/INNERMOST one -- that's the newsletter's true issue
date. Header dates may appear in any language (e.g. Italian "lunedi 29 giugno 2026" = Monday,
29 June 2026) or format; parse whatever language/format is used.

Return the date as an ISO 8601 date (YYYY-MM-DD). If no header date can be confidently
identified, return null -- never guess.
Respond with JSON only, matching the given schema exactly."""

    _ISSUE_DATE_SCHEMA = {
        "type": "object",
        "properties": {
            "issue_date": {"type": ["string", "null"], "description": "ISO 8601 date (YYYY-MM-DD), or null."},
        },
        "required": ["issue_date"],
        "additionalProperties": False,
    }

    def extract_newsletter_issue_date(self, raw_text: str) -> Optional[str]:
        # The date header block is always near the top of the document --
        # only send the first ~2000 chars to keep this cheap.
        user = f"Email text:\n\n{raw_text[:2000]}"
        result = self._call_structured(
            self._ISSUE_DATE_SYSTEM_PROMPT, user, "issue_date", self._ISSUE_DATE_SCHEMA,
            max_tokens=1024,
        )
        return result.get("issue_date")

    # -- Task 1: extract the funding section ----------------------------

    _SECTION_SYSTEM_PROMPT = """You are an information extraction engine for startup funding newsletters.
Given the full text of a newsletter, find the section dedicated to startup funding
deals/news (it may be headed by something like "Startup funding news", "Funding News",
"Deals of the week", "This week's rounds", or similar -- match on meaning, not exact wording).
Return the EXACT verbatim text of that section only (copy it character-for-character from
the input), with no summarizing, no paraphrasing, and no commentary.
If you cannot find such a section, return found=false and section_text=null.
Respond with JSON only, matching the given schema exactly."""

    _SECTION_SCHEMA = {
        "type": "object",
        "properties": {
            "found": {"type": "boolean"},
            "section_text": {"type": ["string", "null"]},
        },
        "required": ["found", "section_text"],
        "additionalProperties": False,
    }

    def extract_funding_section(self, newsletter_text: str) -> dict[str, Any]:
        user = f"Newsletter text:\n\n{newsletter_text}"
        return self._call_structured(
            self._SECTION_SYSTEM_PROMPT, user, "funding_section", self._SECTION_SCHEMA,
            max_tokens=4096,
        )

    # -- Task 2: identify each company/deal entry ------------------------

    _DEALS_SYSTEM_PROMPT = """You are an information extraction engine for startup funding newsletters.
Given the "startup funding news" section of a newsletter, split it into one entry per
distinct company/deal mentioned.

Note on links: this text was extracted from a PDF where hyperlinks are often attached to an
anchor word (e.g. "here", "More from the founders here") rather than written out as a visible
URL. Those have been inlined into the text as literal `(link: LINKREFn)` markers (e.g.
`(link: LINKREF7)`) placed right after the anchor word/phrase they belong to -- LINKREFn is an
opaque reference token, NOT a real URL; its real destination isn't known yet at this step. A
line can carry more than one `(link: LINKREFn)` marker if several unrelated hyperlinks (e.g.
like/comment/share icons) happen to sit on the same line -- ignore markers that clearly belong
to unrelated UI elements (reactions, comments, share buttons, subscribe/account links), but do
NOT try to guess whether a relevant link is the company's own site vs. a press article -- that
can't be reliably judged from anchor text alone (e.g. "more from the founders" could be either),
and is determined later once the link is actually fetched.

For each entry, extract:
- company_name: the company's name as written.
- snippet: the EXACT verbatim text about that company only, including any `(link: LINKREFn)`
  markers in it (copy it character-for-character from the input -- do not paraphrase or
  summarize). Include the full passage about that company but do not include text about other
  companies.
- links: an array of every link that plausibly relates to this specific company/deal (its own
  site, a press article, an announcement, a tweet, etc.) -- usually 0 or 1 entries, occasionally
  2 if the snippet has both a company link and a separate press-article link. Each entry is
  either the exact `LINKREFn` token (e.g. "LINKREF7", not the full marker text) or, if it's a
  plain visible URL rather than a marker, that URL as written. Never invent a value, and never
  include markers that clearly belong to unrelated UI elements.

Respond with JSON only, matching the given schema exactly."""

    _DEALS_SCHEMA = {
        "type": "object",
        "properties": {
            "deals": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "company_name": {"type": "string"},
                        "snippet": {"type": "string"},
                        "links": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["company_name", "snippet", "links"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["deals"],
        "additionalProperties": False,
    }

    def identify_deals(self, section_text: str) -> dict[str, Any]:
        user = f"Startup funding news section:\n\n{section_text}"
        return self._call_structured(
            self._DEALS_SYSTEM_PROMPT, user, "deal_list", self._DEALS_SCHEMA, max_tokens=4096,
        )

    # -- Task 3/4/5: parse a piece of text into deal fields --------------
    # (Used for the newsletter snippet, the linked company webpage, and the
    # linked article -- same schema and rules, different source framing.)

    def _parse_text_into_fields(self, source_description: str, text: str) -> dict[str, Any]:
        system = (
            f"You are an information extraction engine for startup funding data. "
            f"You will be given {source_description}. Extract structured fields about the "
            f"company and its funding round.\n{_DEAL_FIELDS_RULES}"
        )
        user = f"Text:\n\n{text}"
        return self._call_structured(system, user, "deal_fields", DEAL_FIELDS_SCHEMA, max_tokens=2048)

    def parse_company_snippet(self, snippet: str) -> dict[str, Any]:
        """Task 3: parse the newsletter snippet for one company (rank 1, highest trust)."""
        return self._parse_text_into_fields(
            "a verbatim newsletter snippet about one company's funding round", snippet
        )

    def parse_company_webpage(self, page_text: str) -> dict[str, Any]:
        """Task 4: parse the company's own website (rank 3)."""
        return self._parse_text_into_fields(
            "text scraped from a startup's own company website (use it only for general "
            "company context such as description, location, or founding year -- it will "
            "rarely contain funding-round details)",
            page_text,
        )

    def parse_article(self, article_text: str) -> dict[str, Any]:
        """Task 5: parse a linked press article about the deal (rank 2)."""
        return self._parse_text_into_fields(
            "text scraped from a press article announcing a specific company's funding round",
            article_text,
        )


def _get_retry_after_seconds(e: "groq.RateLimitError") -> Optional[float]:
    """Read the server-provided Retry-After header, if present.

    Groq's rate limits are a rolling per-minute token/request budget -- our
    own exponential backoff is a guess at how long that needs to refill,
    while Retry-After is the server telling us exactly how long to wait.
    Respecting it (instead of always using our own formula) is what fixed
    silent failures on later companies in a run: by the time several prior
    companies' calls had consumed the rolling budget, our backoff often gave
    up (after MAX_RETRIES) before the budget actually refilled.
    """
    response = getattr(e, "response", None)
    header = getattr(response, "headers", {}).get("retry-after") if response is not None else None
    if not header:
        return None
    try:
        return min(float(header), 90.0)
    except ValueError:
        return None


def _is_insufficient_quota(e: "groq.RateLimitError") -> bool:
    """Distinguish a billing/credits problem from an ordinary, retryable rate limit."""
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        code = body.get("code") or body.get("error", {}).get("code")
        if code and "insufficient" in str(code).lower():
            return True
    text = str(e).lower()
    return "insufficient" in text and ("quota" in text or "credit" in text)


def _is_request_too_large(e: "groq.APIStatusError") -> bool:
    """Detect a single request exceeding the account's per-minute token budget
    outright (Groq returns HTTP 413 with error code 'rate_limit_exceeded',
    type 'tokens') -- distinct from an ordinary, retryable rate limit."""
    if getattr(e, "status_code", None) == 413:
        return True
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        error = body.get("error", body)
        if isinstance(error, dict) and error.get("type") == "tokens":
            return True
    return "request too large" in str(e).lower()


def _validate_json(text: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Parse `text` as JSON and do a minimal structural check against `schema`.

    The structured-outputs calls already guarantee schema conformity, but we
    still parse defensively here (and this is the only validation available
    for the web-search task, which can't use response_format alongside its
    built-in tool use).
    """
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise AIStepError(f"Model did not return valid JSON: {e}\nRaw text: {text[:500]}") from e

    if not isinstance(data, dict):
        raise AIStepError(f"Expected a JSON object, got: {type(data)}")

    required = schema.get("required", [])
    missing = [key for key in required if key not in data]
    if missing:
        raise AIStepError(f"JSON response missing required keys: {missing}")

    return data
