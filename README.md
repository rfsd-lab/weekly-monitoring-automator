# Weekly Monitoring Automator (Funding Deals Extractor)

Built in Python during a summer internship: scans weekly startup newsletters (PDF), uses the Groq API to extract each startup funding round as structured JSON, and compiles the results into one Excel file.

Reads startup-funding newsletter PDFs, extracts each funding deal, enriches
every company with its linked webpage and/or article, prints one clean table
per newsletter in your terminal, and syncs the results into a persistent
master Excel spreadsheet across runs. Fully local-first: the only network
calls are to the Groq API and to the specific links found in the newsletter
itself.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env        # then put your Groq API key in .env
export GROQ_API_KEY=...     # or export it in your shell instead
python main.py
```

There is also a small desktop GUI that runs the same pipeline: `python gui_app.py`.

You'll be prompted for your Groq API key if `GROQ_API_KEY` isn't already set
in your environment. **Never paste a real API key into a chat with an AI
assistant** — it becomes part of that conversation's stored history. Paste it
only at this local, hidden terminal prompt, or export it as an environment
variable yourself.

**Workflow: drop PDFs into the inbox folder, then run.** Save each new
newsletter PDF into `pdf_inbox/` (created automatically the first time you
run the tool; override the location with `PDF_INBOX_DIR`), then run
`python main.py` with no arguments. It scans that folder, processes every
PDF it hasn't seen before, and moves each one into `pdf_inbox/processed/`
once done. Re-running is always safe — already-processed PDFs are tracked
by **content hash, not filename**, so it's fine if your downloads keep
reusing the same generic filename (e.g. always "newsletter.pdf") for a
genuinely new issue; that still gets picked up, while re-running on an
unchanged file does not reprocess it.

To process one specific file instead, ignoring the inbox and its
"already processed" tracking entirely (useful for a one-off file or testing):

```bash
python main.py --pdf /path/to/other_newsletter.pdf
```

If a PDF has little or no extractable text (i.e. it's a scanned image), the
tool fails with a clear message telling you to run OCR first (e.g.
`ocrmypdf newsletter.pdf newsletter_ocr.pdf`) — in inbox mode, that PDF is
left in place (not moved to `processed/`, not marked done) so it's retried
on the next run once you've fixed it.

## How it works

```
main.py
 ├─ pdf_inbox.py               -> find PDFs not yet processed (content-hash tracked)
 ├─ pdf_reader.py              -> extract raw text from a PDF (pdfplumber)
 ├─ newsletter_cleaner.py      -> strip unsubscribe/social/sponsor boilerplate
 ├─ funding_section_extractor.py -> AI: isolate the "Startup funding news" section
 ├─ deal_identifier.py         -> AI: split the section into one entry per company
 ├─ company_enricher.py        -> per company:
 │                                  - AI: parse the newsletter snippet   (rank 1)
 │                                  - fetch + AI: parse the linked article (rank 2)
 │                                  - fetch + AI: parse the company webpage (rank 3)
 ├─ merger.py                  -> resolve conflicts by trust rank (deterministic)
 ├─ table_printer.py           -> print the table for this newsletter with tabulate
 └─ excel_sync.py              -> append/merge this newsletter into the master .xlsx
```

`main.py` repeats the `pdf_reader.py` → ... → `excel_sync.py` chain once per
PDF found in the inbox (or just once, for an explicit `--pdf`). Every
intermediate result (raw text, cleaned text, the funding section, the
identified deals, and each company's raw source data) is saved as JSON under
`debug_output/<pdf-name>/` — one subfolder per PDF, so processing several
newsletters in one run doesn't overwrite each other's debug output.

## Source trust order

When two sources disagree on a field, the higher-trust source wins and the
disagreement is logged (not silently dropped):

1. Newsletter snippet (highest trust)
2. Linked article
3. Linked company webpage (lowest trust — only fills gaps)

Lower-ranked sources are only used to fill in fields the higher-ranked
sources left `null`. No field is ever invented — if nothing found it, it's
left blank in the table.

## AI steps

Every AI call has its own dedicated prompt (see `ai_client.py` for the exact
text) and uses Groq's strict JSON-schema structured outputs
(`response_format={"type": "json_schema", ..., "strict": true}`) so the
response is *guaranteed* to be valid JSON matching the schema — not just
"asked nicely" to be JSON. Strict JSON-schema mode on Groq is currently only
available on the `openai/gpt-oss-*` models, which is why those are the
default (see `config.DEFAULT_MODEL`). These calls also pass
`reasoning_effort="low"`: gpt-oss models spend part of their `max_tokens`
budget on hidden reasoning tokens before writing the visible answer, and
for straightforward extraction tasks like these that reasoning isn't
needed — without capping it, a response can get cut off mid-output having
spent most of its budget on reasoning nobody sees (this happened in
practice on a "copy this section verbatim" call).

1. Extract the funding section from the full newsletter text
2. Identify each company/deal entry (with its verbatim snippet and any candidate links)
3. Parse the newsletter snippet into structured fields
4. Parse the linked company webpage (context only — rarely has deal terms)
5. Parse the linked press article (deal details)

**Deciding whether a link is the company's own site or a press article is
deliberately deferred out of step 2.** Anchor text like "more from the
founders here" is genuinely ambiguous — it can't be reliably classified
from the newsletter text alone, only from where it actually leads. So step
2 just collects candidate links per company (usually 0–1, occasionally 2),
and `company_enricher.py` classifies each one *after* fetching it, by
comparing the page's real domain against the company name (e.g.
`getexample.ai` → "Example AI" is the company's own site; `examplenews.com`
→ a real news site, i.e. a press article). This was a real bug in an
earlier version: every link in one newsletter got misclassified as
`article_url`, because the model was being asked to guess a company/article
label before any fetch had happened.

**Merging candidate values by trust rank (step 6) is implemented as plain
Python, not an AI call** — the rule ("prefer the highest-ranked non-null
value, use lower ranks only to fill gaps, log disagreements") is fully
specified and deterministic, so routing it through the model would only add
cost and hallucination risk for no benefit. See `merger.py`.

Note: an earlier version also had a web-search cross-check step (rank 4,
lowest trust) using Groq's `groq/compound` agentic model. It's been removed
by request — it was unreliable on tight-quota accounts and, since it only
ever filled gaps, wasn't worth the added latency and failure surface.

## Excel sync

Every run also syncs its results into a persistent master spreadsheet —
default location is `~/Documents/Funding Deals Extractor/funding_deals_master.xlsx`; override
with `EXCEL_OUTPUT_PATH` if you want it elsewhere. The target folder is
created automatically if it doesn't exist yet. Unlike everything else in
this pipeline, this one step is stateful *across* runs, since the point is
to build up a running log of every deal seen across newsletter issues, not
just print one run's snapshot. Companies are matched between runs by name
(case/whitespace normalized), so make sure that stays consistent if you
rename a company by hand in the spreadsheet.

- **A company not yet in the spreadsheet** is appended as a new row.
- **A company already in the spreadsheet**: blank fields get filled in from
  the new run; fields that already have a value are only touched if the new
  value adds real information — a value is never blanked out.
- **Monetary fields** (the four deal-size columns): a difference under 10%
  from the existing value is treated as noise (rounding, minor
  currency-conversion differences between sources) and the original is
  kept unchanged. 10% or more is treated as a genuine conflict — the
  original value is still kept (never silently overwritten), but it's
  reported after the run so you can check both sources and fix the
  spreadsheet by hand if the new value is actually right.
- **Text fields** get the same "minor variation vs. real conflict"
  treatment via string similarity (≥90% similar text is treated as the same
  value, kept as-is; anything less is reported as a conflict, same
  keep-the-original handling).
- **Investors are additive, not conflict-checked** — a later source naming
  an extra investor the newsletter didn't mention is enrichment, not a
  disagreement, so the column is merged as a union of both runs' investor
  lists (capped at 10) rather than going through the conflict logic above.

Conflicts never stop the sync or block other companies in the same run from
updating normally — they're collected and printed as a clear list at the
end (company, field, existing value, new value) for you to resolve by hand.

## Notes and limitations

- **No email integration.** Getting the PDF into `pdf_inbox/` is on you —
  this tool doesn't connect to Outlook/IMAP/Gmail itself. If the newsletter
  arrives by email, the simplest bridge is an Outlook rule or a Power
  Automate flow that saves the attachment (or the email body) straight into
  the inbox folder (which can be a synced OneDrive/Dropbox folder) whenever
  a matching email arrives; this was the direction explored before settling
  on manual download for now. `PDF_INBOX_DIR` and `PROCESSED_PDFS_STATE_FILE`
  in `config.py` are the two things such an integration would need to know
  about.
- **Currency**: deal-size columns are €M. If a source states an amount in
  another currency without an explicit EUR conversion, the tool does not
  convert it itself — the EUR fields are left blank and the original
  figure is preserved in that source's `currency_note` field in the debug
  JSON (there's no dedicated "notes" column in the printed table).
- **Location is city only** (e.g. "Barcelona", never "Barcelona, Spain") —
  enforced by the extraction prompt, with a defensive fallback in
  `merger._city_only()` that strips anything after the first comma in case
  a source still includes the country.
- **Brief Description is always blank.** By request, the AI no longer even
  tries to generate this field (removed from `DEAL_FIELDS_SCHEMA` entirely,
  saving the tokens too) — the column stays in the table/spreadsheet for
  structural consistency but is never populated.
- **Round Date always has a value, via a fallback chain.** Not every
  company has a genuine press article (many links only lead to the
  company's own site, which has no natural "publish date"), so a single
  source can't guarantee full coverage. The order actually used:
  1. An explicit date mentioned in the newsletter/article/webpage text (as before).
  2. If none of those state one: the linked article or webpage's own HTML
     metadata publish date (`<meta property="article:published_time">`,
     `<time datetime="...">`, or JSON-LD `datePublished` — extracted
     deterministically in `company_enricher._extract_published_date()`,
     never AI-guessed).
  3. If still nothing: the newsletter issue's own send date, extracted once
     per PDF from the (possibly forwarded) email header block by a
     dedicated AI call (`extract_newsletter_issue_date` in `ai_client.py`,
     which specifically knows to prefer the original "Sent:" date over an
     outer "Date:" forward header).
- **Round Year / Round Month / Round Quarter** are all derived from the
  merged Round Date by `merger._derive_round_year_month_quarter()` —
  conservative regex matching (ISO `YYYY-MM-DD`, explicit month names, and
  numeric `DD-MM-YYYY`/`MM-DD-YYYY` disambiguated only when unambiguous —
  e.g. "24-06-2026" must be day-first since 24 can't be a month; a date
  like "06-06-2026" is genuinely ambiguous and is left blank rather than
  guessed). Quarter is derived from month, so it's only ever populated
  when month is too.
- **Round Type is constrained to a fixed list**: `Pre-Seed`, `Seed`,
  `Series A`, `Series B`, `Series C`, `Growth VC` (see `ROUND_TYPE_VALUES`
  in `ai_client.py`). This is enforced by the JSON schema itself (an
  `enum`), not just prompted — the model can only ever return one of these
  six values or `null`. Rounds described as something else (debt, M&A, a
  bare "capital increase", IPO, Series D+, or an unstated stage) come back
  as `null` rather than an invented or off-list label.
- **Vertical 1 / Sector 1 come from a fixed taxonomy**, not free text (see
  `taxonomy.py`): 187 specific
  Verticals (e.g. "Cybersecurity", "Cryptocurrency") each roll up into one
  of 10 broader Sectors (e.g. "Software", "FinTech"). The AI only ever
  chooses `vertical_1` (constrained to that exact list via a JSON schema
  enum, same mechanism as Round Type); `sector_1` is never independently
  guessed — it's looked up deterministically from the merged vertical via
  `taxonomy.sector_for_vertical()`, so the two can never end up
  inconsistent with each other.
- **Model**: structured-output steps default to `openai/gpt-oss-120b`
  (override with `GROQ_MODEL`, e.g. `export GROQ_MODEL=openai/gpt-oss-20b`
  for lower latency/cost).
- **API key**: read from `GROQ_API_KEY` if set, otherwise prompted for
  securely via `getpass` (never printed, never hardcoded, and never sent
  anywhere but directly to the Groq API from your machine).
- **"insufficient quota" error**: a 429 with an "insufficient credits/quota"
  message means the Groq account has no credits or an inactive plan — the
  tool distinguishes this from an ordinary rate limit and fails immediately
  (no pointless retries) with a link to
  https://console.groq.com/settings/billing. Add billing there and re-run.
- **"request too large" (HTTP 413) error**: Groq's free/on-demand tier has a
  strict tokens-per-minute budget (e.g. 8000 TPM), and newsletter PDFs often
  hide their real links behind very long tracking-redirect URLs (Substack in
  particular) that can blow past it if inlined as-is. `pdf_reader.py`
  replaces every hyperlink with a short `LINKREFn` placeholder (resolved
  back to the real URL only when a company/article link is actually needed)
  to keep requests small — if you still hit this on a much longer
  newsletter, try a smaller model via `GROQ_MODEL` or upgrade your Groq plan.
- **Silent gaps on later companies in a long run**: with many companies, the
  per-minute token budget can run low from cumulative usage partway through
  a run (a different failure than the single-request 413 above). Groq
  returns a `Retry-After` header on these — the tool reads and waits exactly
  that long before retrying, rather than guessing with a fixed backoff. If a
  source's fields come back completely empty in the final table, check that
  company's `debug_output/05_company_*.json`: `null` for `newsletter_fields`
  (rather than a JSON object with mostly-null fields) means the parse call
  failed outright rather than the source genuinely lacking information.
- **Link destinations are never bulk-resolved up front.** An earlier version
  tried resolving every link's real domain during PDF parsing, in one batch,
  to help classify company-vs-article. Newsletter redirect services
  (Substack in particular) throttle after a handful of distinct redirect
  lookups in a short window and silently return a generic page instead of
  erroring — so bulk-resolving 60+ links produced wrong domains for most of
  them. Links are now only resolved one at a time, at the point
  `company_enricher.py` already fetches them for a specific company — this
  happens naturally paced by the AI calls in between and hasn't triggered
  the same throttling.
- Web fetches for a company's linked article/webpage are limited to a
  company's own candidate links (usually 0–2) — no crawling beyond the
  specific links found in the newsletter, and some sites block scraping
  outright (HTTP 403) since this tool doesn't do browser automation.

## Licence

MIT. See [LICENSE](LICENSE).

## Files

| File | Responsibility |
|---|---|
| `config.py` | Paths, model/env settings, API key prompt, logging setup |
| `pdf_inbox.py` | Find not-yet-processed PDFs (content-hash tracked), move done ones |
| `pdf_reader.py` | PDF -> raw text (pdfplumber), OCR-needed detection |
| `newsletter_cleaner.py` | Strip boilerplate lines |
| `funding_section_extractor.py` | Isolate the funding section (AI) |
| `deal_identifier.py` | Split into per-company deals (AI) |
| `ai_client.py` | All Groq API calls, prompts, schemas, retry logic |
| `company_enricher.py` | Per-company fetch + parse pipeline |
| `merger.py` | Trust-rank field merging (deterministic) |
| `taxonomy.py` | Fixed Vertical -> Sector lookup table |
| `table_printer.py` | Print the final `tabulate` table |
| `excel_sync.py` | Append/merge results into the persistent master `.xlsx` |
| `main.py` | Orchestrates everything end to end |
| `gui_app.py` | Optional desktop GUI around the same pipeline |
| `Funding Deals Extractor.spec` | PyInstaller build spec for a desktop app bundle |
