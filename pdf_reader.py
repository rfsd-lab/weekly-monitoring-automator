"""Local PDF text extraction."""

from __future__ import annotations

import logging
from pathlib import Path

import pdfplumber

from config import MIN_EXTRACTED_TEXT_CHARS

logger = logging.getLogger(__name__)


class PDFExtractionError(Exception):
    """Raised when the PDF can't be found or has no usable text layer."""


def _extract_page_text_with_links(page, uri_to_placeholder: dict[str, str], link_map: dict[str, str]) -> str:
    """Extract a page's text with hyperlink URLs inlined as `(link: PLACEHOLDER)`.

    Many newsletters (Substack in particular) attach the actual URL as a PDF
    link annotation on an anchor word like "here" rather than writing the URL
    out as text -- plain `page.extract_text()` silently drops those links
    entirely. We reconstruct the page line by line and, for each hyperlink
    annotation, append a marker to whichever line it vertically overlaps, so
    the link survives right next to the company/article it belongs to.

    We use a short placeholder (e.g. `LINKREF7`) instead of the real URL:
    tracking-redirect URLs can run 200-400+ characters each, and a page can
    have dozens of them -- inlining the real URLs bloats the text sent to
    the AI far past what small-model token budgets allow. `link_map`
    accumulates placeholder -> real URL so callers can resolve the
    placeholder the AI picks back into a fetchable URL.

    Note: we deliberately do NOT resolve each link's real destination here.
    An earlier version tried bulk-resolving every link's destination domain
    up front (to help classify "company site" vs "press article"), but
    newsletter redirect services (Substack in particular) throttle after a
    handful of distinct redirect lookups in a short window and silently
    return a generic page instead of erroring -- resolving 60+ links here
    produced wrong domains for most of them. Classification happens later,
    per company, at the point company_enricher.py already fetches the link
    -- naturally paced by the AI calls in between, and only for links that
    actually matter instead of every link in the document.
    """
    lines = page.extract_text_lines()
    if not lines:
        return page.extract_text() or ""

    line_links: dict[int, list[str]] = {}
    for link in page.hyperlinks:
        uri = link.get("uri")
        if not uri or uri.startswith("mailto:"):
            continue
        placeholder = uri_to_placeholder.get(uri)
        if placeholder is None:
            placeholder = f"LINKREF{len(link_map) + 1}"
            uri_to_placeholder[uri] = placeholder
            link_map[placeholder] = uri

        center = (link["top"] + link["bottom"]) / 2
        best_idx = min(
            range(len(lines)),
            key=lambda i: 0 if lines[i]["top"] <= center <= lines[i]["bottom"]
            else min(abs(lines[i]["top"] - center), abs(lines[i]["bottom"] - center)),
        )
        line_links.setdefault(best_idx, [])
        if placeholder not in line_links[best_idx]:
            line_links[best_idx].append(placeholder)

    out_lines = []
    for i, line in enumerate(lines):
        text = line["text"]
        for placeholder in line_links.get(i, []):
            text += f" (link: {placeholder})"
        out_lines.append(text)
    return "\n".join(out_lines)


def extract_text_from_pdf(pdf_path: Path) -> tuple[str, dict[str, str]]:
    """Extract text (with hyperlink URLs inlined as short placeholders) from
    every page, in order, plus the placeholder -> real URL map.

    Raises PDFExtractionError with a clear message if the file is missing or
    the PDF appears to have little/no extractable text (i.e. it's likely a
    scanned image and needs OCR first).
    """
    if not pdf_path.exists():
        raise PDFExtractionError(
            f"PDF not found at {pdf_path}. "
            f"Save your newsletter PDF to that exact path and try again."
        )

    page_texts: list[str] = []
    link_map: dict[str, str] = {}
    uri_to_placeholder: dict[str, str] = {}
    with pdfplumber.open(pdf_path) as pdf:
        num_pages = len(pdf.pages)
        for i, page in enumerate(pdf.pages, start=1):
            text = _extract_page_text_with_links(page, uri_to_placeholder, link_map)
            page_texts.append(text)
            logger.debug("Extracted %d chars from page %d/%d", len(text), i, num_pages)

    full_text = "\n\n".join(page_texts)

    if len(full_text.strip()) < MIN_EXTRACTED_TEXT_CHARS:
        raise PDFExtractionError(
            "This PDF has little to no extractable text. It is likely a scanned "
            "image rather than a text-based PDF, so this tool can't read it. "
            "Run OCR on the file first (e.g. with 'ocrmypdf newsletter.pdf "
            "newsletter_ocr.pdf') and point the tool at the OCR'd file."
        )

    logger.info(
        "Extracted %d characters of text from %d pages (%d unique links found)",
        len(full_text), num_pages, len(link_map),
    )
    return full_text, link_map
