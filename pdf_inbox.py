"""Track which newsletter PDFs in the inbox folder have already been
processed, so re-running the tool only picks up new ones.

Tracked by content hash (SHA-256), not filename -- newsletter downloads
often reuse the same filename (e.g. always "newsletter.pdf") for a
genuinely new issue, so filename-based tracking would silently skip real
new content.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_processed_hashes(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    return set(json.loads(state_path.read_text(encoding="utf-8")))


def mark_processed(state_path: Path, file_hash: str) -> None:
    hashes = load_processed_hashes(state_path)
    hashes.add(file_hash)
    state_path.write_text(json.dumps(sorted(hashes), indent=2), encoding="utf-8")


def find_new_pdfs(inbox_dir: Path, state_path: Path) -> list[tuple[Path, str]]:
    """Return (path, content_hash) for every *.pdf directly in inbox_dir
    (not its "processed" subfolder) not yet marked processed."""
    if not inbox_dir.exists():
        return []
    processed = load_processed_hashes(state_path)
    new_files = []
    for path in sorted(inbox_dir.glob("*.pdf")):
        file_hash = _hash_file(path)
        if file_hash not in processed:
            new_files.append((path, file_hash))
        else:
            logger.debug("Skipping already-processed PDF: %s", path.name)
    return new_files


def move_to_processed(path: Path, processed_dir: Path) -> Path:
    processed_dir.mkdir(parents=True, exist_ok=True)
    dest = processed_dir / path.name
    if dest.exists():
        # Same filename already moved here before (e.g. reused across
        # issues) -- disambiguate rather than overwrite.
        dest = processed_dir / f"{path.stem}_{path.stat().st_mtime_ns}{path.suffix}"
    path.rename(dest)
    return dest
