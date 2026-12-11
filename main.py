#!/usr/bin/env python3
"""Entry point: read newsletter PDF(s), extract and enrich each deal, print
the result as a terminal table, and sync into the master spreadsheet.

Usage:
    python main.py
        Scans the inbox folder (config.PDF_INBOX_DIR) for PDFs not yet
        processed (tracked by content hash, not filename) and processes
        each one found. Prints a message and exits cleanly if there's
        nothing new.

    python main.py --pdf /path/to/one_newsletter.pdf
        Processes exactly that one file instead, ignoring the inbox and
        its processed-file tracking entirely. Useful for a one-off file
        or for testing.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sys
from pathlib import Path
from typing import Optional

import config
import pdf_inbox
from ai_client import AIDealClient
from company_enricher import enrich_company
from deal_identifier import identify_deals
from excel_sync import sync_to_excel
from funding_section_extractor import extract_funding_section
from merger import FinalRow, merge_fields
from newsletter_cleaner import clean_newsletter_text
from pdf_reader import PDFExtractionError, extract_text_from_pdf
from table_printer import print_table

logger = logging.getLogger(__name__)


def _sanitize_filename(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_ " else "_" for c in name).strip().replace(" ", "_")[:60]


def _save_debug_json(filename: str, data, subdir: Optional[str] = None) -> None:
    debug_dir = config.ensure_debug_dir()
    if subdir:
        debug_dir = debug_dir / subdir
        debug_dir.mkdir(parents=True, exist_ok=True)
    path = debug_dir / filename
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str, ensure_ascii=False)
    logger.debug("Saved debug output to %s", path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--pdf",
        type=Path,
        default=None,
        help=f"Process one specific PDF instead of scanning the inbox folder ({config.PDF_INBOX_DIR})",
    )
    return parser.parse_args()


def process_pdf(pdf_path: Path, ai_client: AIDealClient, debug_subdir: str) -> Optional[list[FinalRow]]:
    """Run the full pipeline for one PDF. Returns the final rows (possibly
    empty, if no deals were found), or None if the PDF itself couldn't be
    read (bad/scanned file) -- callers should not mark that as processed."""
    print(f"Reading PDF: {pdf_path}")
    try:
        raw_text, link_map = extract_text_from_pdf(pdf_path)
    except PDFExtractionError as e:
        print(f"\nERROR: {e}\n")
        return None
    _save_debug_json("01_raw_text.json", {"text": raw_text, "link_map": link_map}, debug_subdir)

    newsletter_issue_date = ai_client.extract_newsletter_issue_date(raw_text)
    print(f"Newsletter issue date: {newsletter_issue_date or 'not found'}")
    _save_debug_json("01b_issue_date.json", {"issue_date": newsletter_issue_date}, debug_subdir)

    cleaned_text = clean_newsletter_text(raw_text)
    _save_debug_json("02_cleaned_text.json", {"text": cleaned_text}, debug_subdir)

    print("Extracting the 'Startup funding news' section...")
    section = extract_funding_section(cleaned_text, ai_client)
    _save_debug_json("03_funding_section.json", dataclasses.asdict(section), debug_subdir)

    print("Identifying individual company deals...")
    deals = identify_deals(section.text or "", ai_client, link_map)
    _save_debug_json("04_deals.json", [dataclasses.asdict(d) for d in deals], debug_subdir)

    if not deals:
        print("No company deals were identified in this newsletter.")
        return []

    final_rows = []
    for i, deal in enumerate(deals, start=1):
        print(f"Enriching {i}/{len(deals)}: {deal.company_name}...")
        record = enrich_company(deal, ai_client)
        _save_debug_json(f"05_company_{i:02d}_{_sanitize_filename(deal.company_name)}.json", {
            "deal": dataclasses.asdict(record.deal),
            "newsletter_fields": dataclasses.asdict(record.newsletter_fields) if record.newsletter_fields else None,
            "article_fields": dataclasses.asdict(record.article_fields) if record.article_fields else None,
            "webpage_fields": dataclasses.asdict(record.webpage_fields) if record.webpage_fields else None,
        }, debug_subdir)

        final_rows.append(merge_fields(record, newsletter_issue_date=newsletter_issue_date))

    _save_debug_json("06_final_rows.json", [dataclasses.asdict(r) for r in final_rows], debug_subdir)

    print()
    print_table(final_rows)
    return final_rows


def _sync_and_report(final_rows: list[FinalRow]) -> None:
    report = sync_to_excel(final_rows, config.EXCEL_OUTPUT_PATH)
    print(f"\nSynced to {report.path}: {report.added} new, {report.updated} updated.")
    if report.conflicts:
        print(f"\n{len(report.conflicts)} conflict(s) found -- kept the existing spreadsheet value, "
              f"new value was NOT applied. Check these by hand:")
        for c in report.conflicts:
            print(f"  {c.company} / {c.field}: existing={c.existing_value!r} vs new={c.new_value!r}")


def main() -> int:
    config.setup_logging()
    args = parse_args()

    # Check there's actually something to do before asking for the API key --
    # an empty inbox shouldn't nag you for credentials just to say so.
    if args.pdf is None:
        config.PDF_INBOX_DIR.mkdir(parents=True, exist_ok=True)
        new_pdfs = pdf_inbox.find_new_pdfs(config.PDF_INBOX_DIR, config.PROCESSED_PDFS_STATE_FILE)
        if not new_pdfs:
            print(f"No new PDFs found in {config.PDF_INBOX_DIR}.")
            print("Drop newsletter PDFs there and run again.")
            return 0
        print(f"Found {len(new_pdfs)} new PDF(s) in {config.PDF_INBOX_DIR}.\n")

    api_key = config.get_api_key()
    ai_client = AIDealClient(api_key=api_key, model=config.DEFAULT_MODEL)
    print(f"Using model: {config.DEFAULT_MODEL}\n")

    if args.pdf is not None:
        final_rows = process_pdf(args.pdf, ai_client, debug_subdir=args.pdf.stem)
        if final_rows is None:
            return 1
        print(f"\nDebug JSON for every step was saved to: {config.DEBUG_OUTPUT_DIR}")
        if final_rows:
            _sync_and_report(final_rows)
        return 0

    for i, (pdf_path, file_hash) in enumerate(new_pdfs, start=1):
        print(f"=== PDF {i}/{len(new_pdfs)}: {pdf_path.name} ===")
        final_rows = process_pdf(pdf_path, ai_client, debug_subdir=pdf_path.stem)
        if final_rows is None:
            print(f"Leaving {pdf_path.name} in the inbox (not marked processed) -- fix it and run again.\n")
            continue

        if final_rows:
            _sync_and_report(final_rows)

        pdf_inbox.mark_processed(config.PROCESSED_PDFS_STATE_FILE, file_hash)
        moved_to = pdf_inbox.move_to_processed(pdf_path, config.PDF_INBOX_PROCESSED_DIR)
        print(f"Moved to {moved_to}\n")

    print(f"Debug JSON for every step was saved to: {config.DEBUG_OUTPUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
