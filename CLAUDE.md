# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Parser2GIS** — a scraper for [2GIS](https://2gis.ru/) using Google Chrome via the Chrome DevTools Protocol (CDP). It exposes a single CLI interface. A companion Telegram bot (`bot/`) wraps the CLI for multi-user, parallel parsing with Bitrix24 integration. The GUI has been removed — the bot is the primary user-facing interface, with the CLI parser running under the hood.

Requires Google Chrome to be installed. Python ≥ 3.7 for the core package; Python ≥ 3.10 for the bot.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate       # Windows: .\.venv\Scripts\Activate.ps1
pip install -U pip
pip install -e .                # core parser
pip install -r bot/requirements.txt  # Telegram bot only
```

## Commands

```bash
# Run tests (requires Chrome)
pytest -v

# Run a single test
pytest tests/test_security_hardening.py -v

# Lint
flake8 parser_2gis tests

# Type check
mypy

# Run full tox suite (lint + mypy + py37..py310)
tox

# Run the CLI parser
parser-2gis -i https://2gis.ru/moscow/search/Аптеки -o output.csv -f csv --parser.max-records 10 --chrome.headless yes

# Run the Telegram bot
python -m bot.bot

# Smoke-test the bot without Telegram (DRY_RUN skips Chrome)
BOT_DRY_RUN=1 python -m bot.test_runner_smoke
```

## Architecture

### Core package: `parser_2gis/`

Entry point: `parser_2gis/main.py` → `parse_arguments()` parses required CLI args (`-i`, `-o`, `-f`), then calls `cli_app`.

**Execution flow:**
1. `main.py` parses CLI args into a `Configuration` (pydantic model in `config.py`)
2. Runner (`runner/cli.py`) iterates over URLs
3. For each URL, `parser/factory.py::get_parser()` picks the right parser class:
   - `MainParser` — search result pages (`/search/`)
   - `FirmParser` — single firm pages (`/firm/`)
   - `InBuildingParser` — in-building searches (`/inside/`)
4. Each parser opens Chrome via `ChromeRemote` (`chrome/remote.py`), navigates, intercepts CDP network responses matching `catalog.api.2gis.*` URLs, then writes results via a `FileWriter`
5. Writers (`writer/writers/`) produce CSV, XLSX, or JSON. Data models are in `writer/models/`.

**Configuration** (`config.py`): `Configuration` holds four sub-models — `ChromeOptions`, `ParserOptions`, `WriterOptions`, `LogOptions`. Persisted as JSON in OS-standard app data dir. CLI args override loaded config via `merge_with()`.

**Chrome layer** (`chrome/`):
- `ChromeRemote` wraps `pychrome` (patched at `chrome/patches/pychrome.py`) to control a headless Chrome process
- `browser.py` handles process launch and port binding
- `dom.py` provides a `DOMNode` tree for XPath-style searches without Selenium
- URL blocking for images is configured at startup via the blocked-requests list

**Security** (`security.py`): URL validation helpers — `is_supported_2gis_url`, `is_supported_2gis_search_url`, `is_safe_browser_url`, `is_blocked_network_host`. Currently consumed only by the bot (`bot/bot.py`) to validate user-supplied URLs before they reach the parser. The `--chrome.allow-insecure-no-sandbox` flag is explicitly opt-in and off by default.

### Telegram bot: `bot/`

- `bot.py` — `ConversationHandler` managing the `/parse` dialog (URLs → limit → confirm)
- `parser_runner.py` — async wrapper (`asyncio.to_thread`) around `CLIRunner`; `BOT_DRY_RUN=1` returns a fake CSV
- `result_merger.py` — merges per-URL CSVs: dedup → column filter → final CSV
- `config.py` — reads `.env`; fails closed if `ALLOWED_USERS` or `CLIENT_FIELDS_JSON` are misconfigured
- `bitrix.py` — stub or real Bitrix24 CRM integration (webhook must be HTTPS + `*.bitrix24.*` domain). Dedup by custom field `UF_CRM_*` storing the 2GIS URL — see `_PARSER_URL_FIELD` constant; the field must be created manually in each Bitrix portal.
- `admin.py` — admin-only `/admin_rollback` handler: bulk-delete parser-created leads from the caller's own Bitrix24 by time window. Logs to `bot/admin_audit.log`.

Bot config lives in `.env` (see `.env.example`). The file must have `chmod 600`.

## Key Constraints

- **pydantic v1** (`>=1.9.0,<2.0`) — do not use pydantic v2 APIs
- `flake8` max-line-length is 130; `main.py` is exempt from E501
- `--chrome.allow-insecure-no-sandbox` and `ALLOW_INSECURE_NO_SANDBOX=1` are intentionally opt-in; never enable by default
- The bot's `ALLOWED_USERS` empty → blocks everyone (fail-closed). Every `chat_id` in `ALLOWED_USERS` must have an entry in `CLIENT_FIELDS_JSON` or the bot refuses to start.
- `.env` must be `chmod 600`; bot startup validates this

## Hard rules (DO NOT VIOLATE)

- **Do not modify the parser's scraping core.** The parsing logic (`parser/`), Chrome layer (`chrome/`), writers (`writer/`), config and security work and must stay untouched. All new logic, filters, post-processing and behavior changes go into the bot (`bot/`). The GUI (`parser_2gis/gui/`, `runner/gui.py`) was intentionally removed — do not reintroduce it.
- **Chrome runs with a visible window (headful), not headless.** The bot launches the parser without `--chrome.headless yes`. This is intentional — do not switch the bot to headless mode.
- **Bot-side post-processing rules** (applied in `bot/result_merger.py` after the parser produces CSVs, before sending the final file to the user):
  - **Deduplicate** rows across all merged CSVs by `2GIS URL` only. Phone is no longer used as a merger dedup key — different points of the same chain (same name, different URL) all reach the final CSV.
  - **No phone-required filter.** Rows without `Телефон 1` are kept and uploaded to Bitrix as-is; Bitrix-side dedup against existing CRM phones is simply skipped for them.
- **Admin role** (optional): a `chat_id` with `"role": "admin"` in `CLIENT_FIELDS_JSON` gets access to `/admin_rollback` — bulk-delete parser-created leads (`SOURCE_DESCRIPTION = "Парсер 2ГИС"`) from THEIR OWN Bitrix24 by time window. Admins MUST also be in `ALLOWED_USERS`; the `role` field alone never bypasses the allowlist. Each admin can only touch their own webhook — cross-tenant deletion is impossible.

## Testing Notes

`tests/test_parser.py` launches a real Chrome and hits live 2GIS — it is an integration test, not a unit test. `tests/test_security_hardening.py` is fast and unit-like (no Chrome needed).

Run only security tests quickly:
```bash
pytest tests/test_security_hardening.py -v
```
