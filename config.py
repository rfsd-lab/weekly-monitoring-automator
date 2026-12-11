"""Shared configuration, constants, and small utilities used across the pipeline."""

from __future__ import annotations

import getpass
import logging
import os
import sys
from pathlib import Path
from typing import Optional

import keyring

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# Inside a PyInstaller-bundled app, __file__ resolves to a temp extraction
# folder that's wiped and re-created on every launch -- anything defaulted
# from it (inbox folder, processed-file tracker, debug dumps) would silently
# lose all persistence. Use a stable folder in the user's home directory
# instead whenever running frozen; keep the project folder itself when
# running as a plain script (so `python main.py` behaves as before).
if getattr(sys, "frozen", False):
    _APP_DATA_DIR = Path.home() / "FundingDealsExtractor"
else:
    _APP_DATA_DIR = Path(__file__).resolve().parent
_APP_DATA_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_PDF_PATH = Path.home() / "Downloads" / "newsletter.pdf"

# Drop newsletter PDFs here; `python main.py` (no --pdf) scans this folder for
# ones it hasn't processed yet (tracked by content hash in
# PROCESSED_PDFS_STATE_FILE, not filename -- so reusing the same downloaded
# filename for a new issue still gets picked up). Override with PDF_INBOX_DIR.
PDF_INBOX_DIR = Path(os.environ.get("PDF_INBOX_DIR", str(_APP_DATA_DIR / "pdf_inbox")))

# Successfully processed PDFs get moved here so the inbox only ever shows
# what's still waiting to be processed.
PDF_INBOX_PROCESSED_DIR = PDF_INBOX_DIR / "processed"

PROCESSED_PDFS_STATE_FILE = _APP_DATA_DIR / "processed_pdfs.json"

# Where intermediate JSON (and cleaned text) gets dumped for debugging.
DEBUG_OUTPUT_DIR = _APP_DATA_DIR / "debug_output"

# The persistent master spreadsheet every run syncs into (new companies
# appended, existing companies' blank fields filled in). Defaults to a
# folder under the user's Documents. Override with EXCEL_OUTPUT_PATH if you
# want it elsewhere (e.g. a synced cloud-storage folder).
_DEFAULT_EXCEL_PATH = Path.home() / "Documents" / "Funding Deals Extractor" / "funding_deals_master.xlsx"

EXCEL_OUTPUT_PATH = Path(os.environ.get("EXCEL_OUTPUT_PATH", str(_DEFAULT_EXCEL_PATH)))

# ---------------------------------------------------------------------------
# Groq / model settings
# ---------------------------------------------------------------------------

# Model used for every structured-JSON-output step (section extraction, deal
# identification, snippet/webpage/article parsing). Strict JSON-schema mode on
# Groq is currently only supported by the openai/gpt-oss models. Override
# with GROQ_MODEL (e.g. "openai/gpt-oss-20b" for lower latency/cost).
DEFAULT_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")

API_KEY_ENV_VAR = "GROQ_API_KEY"

# Where the API key is stored locally once entered once, via the `keyring`
# package -- this resolves to macOS Keychain, Windows Credential Manager, or
# the Linux Secret Service, whichever is native to the OS this runs on.
_KEYRING_SERVICE = "funding_deals_extractor"
_KEYRING_USERNAME = "groq_api_key"

# ---------------------------------------------------------------------------
# Retry / HTTP settings
# ---------------------------------------------------------------------------

MAX_RETRIES = 4
RETRY_BASE_DELAY_SECONDS = 1.5
RETRY_MAX_DELAY_SECONDS = 30.0

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0"}
HTTP_TIMEOUT_SECONDS = 20
MAX_FETCHED_PAGE_CHARS = 6000

# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------

# Below this many characters of extracted PDF text, we assume the PDF is a
# scanned image with no real text layer and tell the user to run OCR first.
MIN_EXTRACTED_TEXT_CHARS = 200


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def load_stored_api_key() -> Optional[str]:
    """Read a previously-saved API key from the OS keychain, if any.

    Returns None (rather than raising) if there's no key stored yet, or if
    this machine has no usable keychain backend at all (e.g. a headless
    Linux box with no Secret Service running) -- either way, the caller
    should just fall back to prompting.
    """
    try:
        return keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except keyring.errors.KeyringError:
        return None


def store_api_key(api_key: str) -> None:
    """Save the API key to the OS keychain so it doesn't need re-entering."""
    try:
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, api_key)
    except keyring.errors.KeyringError:
        pass


def delete_stored_api_key() -> None:
    try:
        keyring.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except keyring.errors.KeyringError:
        pass


def get_api_key() -> str:
    """Read the Groq API key from the environment, the OS keychain (if
    previously saved), or prompt for it securely -- saving it to the
    keychain afterwards so future runs don't need to ask again."""
    api_key = os.environ.get(API_KEY_ENV_VAR)
    if api_key:
        return api_key

    stored = load_stored_api_key()
    if stored:
        return stored

    print(f"{API_KEY_ENV_VAR} is not set and no key is saved yet.")
    try:
        api_key = getpass.getpass("Paste your Groq API key (input hidden): ").strip()
    except EOFError:
        raise SystemExit(
            f"\nNo input available to read an API key from. "
            f"Run this in an interactive terminal, or set {API_KEY_ENV_VAR} first, e.g.:\n"
            f"  export {API_KEY_ENV_VAR}=gsk_..."
        )
    if not api_key:
        raise SystemExit("No API key provided. Aborting.")
    store_api_key(api_key)
    return api_key


def ensure_debug_dir() -> Path:
    DEBUG_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return DEBUG_OUTPUT_DIR
