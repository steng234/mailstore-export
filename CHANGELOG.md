# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Test suite** (`tests/`): stdlib `unittest` coverage for the pure helpers —
  path sanitization, filename building, MIME subject decoding, IMAP `LIST` /
  `NAMESPACE` parsing, selection parsing, `.env` loading, and date helpers.
- **CI**: the suite now runs on Python 3.9 → 3.13 alongside `py_compile`.
- **Full-text search + export** in `mailstore_webapi_export.py`: `--search`,
  `--search-preview`, per-field switches (`--search-no-subject`,
  `--search-no-body`, opt-in `--search-addresses` / `--search-attachments`),
  `--search-attachment-contents`, `--search-output` (JSON). Honors the same
  period / folder / skip-list filters as the export, is resume-aware, and
  reports archives whose search failed or returned partial results (exit
  code 1) instead of showing them as "0 matches".
- **GUI search card**: "search" (preview) and "export results" buttons; warns
  when the output folder already holds a full export.

### Changed

- **Search matches subject + body by default.** From/To/Cc/Bcc and attachment
  names are now opt-in (`--search-addresses`, `--search-attachments`;
  `mailstore_search.py --addresses / --attachments`). With them on by default
  a word present in an address (e.g. the company domain) matched every email
  in the archive, so "search + export" exported everything.
- `--search` command line is validated: an empty query, a `--search-*` flag
  without `--search`, or `--search` combined with another mode now exit 2
  instead of silently running a full export.
- Search `--include-folder` / `--exclude-folder` match the folder path
  without the archive prefix, exactly like the export (anchored `^INBOX`
  now behaves the same in both modes).
- An interrupted search/export (Ctrl+C, GUI stop) exits 1 and marks the
  results incomplete instead of reporting success.

- `build_search_payload` moved into `mailstore_webapi_export.py`
  (`WebClient.create_text_search`); `mailstore_search.py` now reuses it, and
  also flags partial/failed archives in its results table.
- README: terminal-styled header, status badges, a tests section, and author info.
- Project authorship and license set to Stefan Anghel ([@steng234](https://github.com/steng234)).

## [1.0.0] — 2026-06-03

### Added

- **Web API exporter** (`mailstore_webapi_export.py`): exports all reachable
  archives in parallel, with automatic resume via an SQLite state DB.
- **IMAP exporter** (`mailstore_export.py`) as an alternative path.
- **Full-text search** across archives (`mailstore_search.py`) and an API
  **probe/diagnostics** tool (`mailstore_webapi_probe.py`).
- **GUI** (`mailstore_gui.py`): dark terminal theme, live progress bar, archive
  search, multi-select year/month dropdowns, multi-language UI (IT / EN / ES / FR).
- **Export options**: optional `Message-ID` dedup, `--split-by-year`, year/month
  filtering, and `--count-first` for a fixed progress-bar total.
- **Crash-safe atomic writes**, Unicode-safe path handling, and collision
  resolution.
- **Cross-platform launchers**: macOS `.app`, `run_gui.command`, `run_gui.sh`
  (macOS/Linux), `run_gui.bat` / `run_gui.vbs` (Windows).
- **Icon generator** (`make_icon.py`) producing PNG / ICO / ICNS — pure stdlib.

[Unreleased]: https://github.com/steng234/mailstore-export/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/steng234/mailstore-export/releases/tag/v1.0.0
