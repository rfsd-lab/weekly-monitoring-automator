#!/usr/bin/env python3
"""Minimal cross-platform desktop GUI for the Funding Deals Extractor.

Wraps the exact same pipeline main.py drives from the command line (scan
inbox -> process_pdf -> sync_to_excel) behind a small window: an API key
field backed by the OS keychain (via config.py) so it only needs entering
once, an input-folder picker, an output-spreadsheet picker, and a Run
button. The pipeline runs on a background thread so the window stays
responsive; its prints and log records are piped into an on-screen log
panel through a thread-safe queue.
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox

import config
import pdf_inbox
from ai_client import AIDealClient
from excel_sync import sync_to_excel
from main import process_pdf

_log_queue: "queue.Queue[str]" = queue.Queue()


class _QueueWriter:
    """File-like object standing in for stdout on the worker thread, so the
    pipeline's existing print() calls show up in the GUI log panel without
    any changes to that code."""

    def write(self, text: str) -> None:
        if text.strip():
            _log_queue.put(text)

    def flush(self) -> None:
        pass


class _QueueLogHandler(logging.Handler):
    """Routes logger.warning()/info() etc. (rate-limit retries, skipped
    files...) into the same on-screen log panel as the print() output."""

    def emit(self, record: logging.LogRecord) -> None:
        _log_queue.put(self.format(record))


def _open_path(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(str(path))
    elif sys.platform == "darwin":
        subprocess.call(["open", str(path)])
    else:
        subprocess.call(["xdg-open", str(path)])


class App:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._output_path = config.EXCEL_OUTPUT_PATH
        self._key_shown = False

        root.title("Funding Deals Extractor")
        root.geometry("600x640")
        root.minsize(480, 480)

        pad = {"padx": 12, "pady": (0, 10)}

        tk.Label(root, text="Groq API key").pack(anchor="w", padx=12, pady=(12, 2))
        key_frame = tk.Frame(root)
        key_frame.pack(fill="x", **pad)
        self.key_var = tk.StringVar(value=config.load_stored_api_key() or "")
        self.key_entry = tk.Entry(key_frame, textvariable=self.key_var, show="•")
        self.key_entry.pack(side="left", fill="x", expand=True)
        self.show_key_button = tk.Button(key_frame, text="Show", command=self._toggle_key_visibility)
        self.show_key_button.pack(side="left", padx=(6, 0))

        tk.Label(root, text="Input folder (newsletter PDFs)").pack(anchor="w", padx=12, pady=(0, 2))
        input_frame = tk.Frame(root)
        input_frame.pack(fill="x", **pad)
        self.input_var = tk.StringVar(value=str(config.PDF_INBOX_DIR))
        tk.Entry(input_frame, textvariable=self.input_var).pack(side="left", fill="x", expand=True)
        tk.Button(input_frame, text="Browse", command=self._browse_input).pack(side="left", padx=(6, 0))

        tk.Label(root, text="Output spreadsheet").pack(anchor="w", padx=12, pady=(0, 2))
        output_frame = tk.Frame(root)
        output_frame.pack(fill="x", **pad)
        self.output_var = tk.StringVar(value=str(config.EXCEL_OUTPUT_PATH))
        tk.Entry(output_frame, textvariable=self.output_var).pack(side="left", fill="x", expand=True)
        tk.Button(output_frame, text="Browse", command=self._browse_output).pack(side="left", padx=(6, 0))

        self.run_button = tk.Button(root, text="Run", command=self._on_run)
        self.run_button.pack(fill="x", padx=12, pady=(0, 10))

        tk.Label(root, text="Log").pack(anchor="w", padx=12)
        log_frame = tk.Frame(root)
        log_frame.pack(fill="both", expand=True, padx=12, pady=(2, 10))
        self.log_text = tk.Text(
            log_frame, height=16, state="disabled", wrap="word",
            font=("Menlo" if sys.platform == "darwin" else "Consolas", 10),
        )
        scrollbar = tk.Scrollbar(log_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scrollbar.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.open_button = tk.Button(
            root, text="Open spreadsheet", command=self._open_output, state="disabled"
        )
        self.open_button.pack(fill="x", padx=12, pady=(0, 12))

        self._poll_log_queue()

    # -- UI callbacks ----------------------------------------------------

    def _toggle_key_visibility(self) -> None:
        self._key_shown = not self._key_shown
        self.key_entry.configure(show="" if self._key_shown else "•")
        self.show_key_button.configure(text="Hide" if self._key_shown else "Show")

    def _browse_input(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.input_var.get() or str(Path.home()))
        if chosen:
            self.input_var.set(chosen)

    def _browse_output(self) -> None:
        current = Path(self.output_var.get()).expanduser()
        initial_dir = str(current.parent) if current.parent.exists() else str(Path.home())
        chosen = filedialog.asksaveasfilename(
            initialdir=initial_dir,
            initialfile=current.name or "funding_deals_master.xlsx",
            defaultextension=".xlsx",
            filetypes=[("Excel workbook", "*.xlsx")],
        )
        if chosen:
            self.output_var.set(chosen)

    def _on_run(self) -> None:
        api_key = self.key_var.get().strip()
        if not api_key:
            messagebox.showerror("Missing API key", "Enter your Groq API key first.")
            return
        config.store_api_key(api_key)

        input_dir = Path(self.input_var.get()).expanduser()
        output_path = Path(self.output_var.get()).expanduser()
        input_dir.mkdir(parents=True, exist_ok=True)

        self.run_button.configure(state="disabled", text="Running...")
        self.open_button.configure(state="disabled")
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

        threading.Thread(
            target=self._run_pipeline, args=(api_key, input_dir, output_path), daemon=True
        ).start()

    def _open_output(self) -> None:
        _open_path(self._output_path)

    # -- pipeline (background thread) ------------------------------------

    def _run_pipeline(self, api_key: str, input_dir: Path, output_path: Path) -> None:
        old_stdout = sys.stdout
        sys.stdout = _QueueWriter()
        try:
            # State file lives alongside whichever folder was picked, so
            # pointing the GUI at a different folder than the CLI's default
            # tracks its own "already processed" history independently.
            state_file = input_dir / ".processed_pdfs.json"
            new_pdfs = pdf_inbox.find_new_pdfs(input_dir, state_file)
            if not new_pdfs:
                print(f"No new PDFs found in {input_dir}.")
                return

            print(f"Found {len(new_pdfs)} new PDF(s) in {input_dir}.\n")
            ai_client = AIDealClient(api_key=api_key, model=config.DEFAULT_MODEL)

            total_new = total_updated = total_conflicts = 0
            for i, (pdf_path, file_hash) in enumerate(new_pdfs, start=1):
                print(f"=== PDF {i}/{len(new_pdfs)}: {pdf_path.name} ===")
                final_rows = process_pdf(pdf_path, ai_client, debug_subdir=pdf_path.stem)
                if final_rows is None:
                    print(f"Leaving {pdf_path.name} in the inbox -- fix it and run again.\n")
                    continue

                if final_rows:
                    report = sync_to_excel(final_rows, output_path)
                    total_new += report.added
                    total_updated += report.updated
                    total_conflicts += len(report.conflicts)
                    print(
                        f"Synced: {report.added} new, {report.updated} updated, "
                        f"{len(report.conflicts)} conflicts."
                    )

                pdf_inbox.mark_processed(state_file, file_hash)
                moved_to = pdf_inbox.move_to_processed(pdf_path, input_dir / "processed")
                print(f"Moved to {moved_to}\n")

            print(f"Done: {total_new} new, {total_updated} updated, {total_conflicts} conflicts total.")
        except Exception:
            traceback.print_exc()
        finally:
            sys.stdout = old_stdout
            self.root.after(0, self._on_pipeline_done, output_path)

    def _on_pipeline_done(self, output_path: Path) -> None:
        self.run_button.configure(state="normal", text="Run")
        self._output_path = output_path
        if output_path.exists():
            self.open_button.configure(state="normal")

    # -- log panel ---------------------------------------------------------

    def _append_log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text if text.endswith("\n") else text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll_log_queue(self) -> None:
        try:
            while True:
                self._append_log(_log_queue.get_nowait())
        except queue.Empty:
            pass
        self.root.after(150, self._poll_log_queue)


def _setup_gui_logging() -> None:
    handler = _QueueLogHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def main() -> None:
    _setup_gui_logging()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
