"""Strip newsletter boilerplate (unsubscribe links, social links, sponsor
clutter, footers) so the AI steps see less noise."""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Lines that are pure boilerplate get dropped outright. Matched case-insensitively
# against the *whole* line (after stripping), so keep these fairly specific.
_BOILERPLATE_LINE_PATTERNS = [
    r"^unsubscribe.*$",
    r"^view (this )?(email )?in (your )?browser.*$",
    r"^you('re| are) receiving this (email|newsletter).*$",
    r"^update your (email )?preferences.*$",
    r"^manage (your )?subscription.*$",
    r"^copyright ©?\s*\d{4}.*$",
    r"^©\s*\d{4}.*$",
    r"^all rights reserved.*$",
    r"^follow us on.*$",
    r"^(sponsored|advertisement|promoted) (by|content).*$",
    r"^this (email|newsletter) was sent to.*$",
    r"^add us to your address book.*$",
    r"^forward to a friend.*$",
    r"^\s*(linkedin|twitter|x\.com|instagram|facebook|youtube)\s*$",
]

# Lines that are just a bare URL to a known social/tracking/footer domain.
_BOILERPLATE_URL_DOMAINS = [
    "unsubscribe",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "facebook.com",
    "youtube.com",
    "mailchimp.com",
    "list-manage.com",
    "sendgrid.net",
]

_compiled_line_patterns = [re.compile(p, re.IGNORECASE) for p in _BOILERPLATE_LINE_PATTERNS]
_bare_url_re = re.compile(r"^https?://\S+$", re.IGNORECASE)


def _is_boilerplate_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    for pattern in _compiled_line_patterns:
        if pattern.match(stripped):
            return True
    if _bare_url_re.match(stripped):
        lowered = stripped.lower()
        if any(domain in lowered for domain in _BOILERPLATE_URL_DOMAINS):
            return True
    return False


def clean_newsletter_text(raw_text: str) -> str:
    """Remove obvious boilerplate lines and collapse excess blank lines."""
    lines = raw_text.splitlines()
    kept_lines = []
    dropped = 0
    for line in lines:
        if _is_boilerplate_line(line):
            dropped += 1
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines)
    # Collapse 3+ blank lines into 2.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    logger.info("Cleaned newsletter text: dropped %d boilerplate lines", dropped)
    return cleaned.strip()
