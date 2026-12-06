# Manifest v2.0 — Local-First Second Brain, PKM & AI Agent Telemetry Workspace

[![Version](https://img.shields.io/badge/Version-v2.0.0-7C5CE0?style=flat-square)](https://github.com/kanak2606/manifest/releases) [![M8ven Score](https://m8ven.ai/badge/mcp/kanak2606/manifest)](https://m8ven.ai/mcp/kanak2606/manifest?s=readme) [![M8ven Verified](https://m8ven.ai/badge/mcp/kanak2606/manifest?variant=verified)](https://m8ven.ai/mcp/kanak2606/manifest?s=readme)

> **Manifest v2.0 Release:** Now featuring real-time **AI Agent (AGY) Quota Telemetry**, cumulative **Token & Cost Analytics Ledger**, compact live status indicators, and a cleaner workspace UI — alongside local-first notes, tasks, habits, Pomodoro focus, MCP server, and Tablet Kiosk display.
>
> **Trust & Verification:** `kanak2606/manifest` is a **Verified Publisher** listing on the [M8ven Trust Index](https://m8ven.ai/mcp/kanak2606/manifest?s=readme) (Grade **B · Emerging**), live-monitored on every push via the M8ven GitHub App with no concerning security findings.

A **self-hosted, local-first, privacy-first** Personal Knowledge Management (**PKM**), productivity engine, and **AI Agent quota & cost telemetry hub** built on **FastAPI** and zero-config **SQLite (WAL + FTS5)** with a built-in **Model Context Protocol (MCP) server** — no Docker or external database required.

Runs seamlessly on **Windows**, **Linux**, and **Android / Termux** with a real-time `/display` **kiosk dashboard** for **NiKiosk**.

<p align="center">
  <img src="docs/manifest-launch.gif" alt="Manifest v2.0 Product Launch Demo — Notes, Habits, Focus Timer, Agent Quota Telemetry, Cost Analytics & Kiosk" width="100%" />
</p>

---

## What's New in Version 2.0

| Area | Highlights in v2.0.0 |
|---|---|
| **Multi-Account Agent Fleet** | Connect and monitor multiple Antigravity / Google AI workspaces (`Pro`, `Pro Trial`, `Starter`) side-by-side via local OAuth (`localhost` callback or redirect URL paste) and per-account removal, with separate Gemini 3.1/3 Pro, Claude & GPT-OSS, and 5h meters plus exact reset date & time shown inline. |
| **Live Current Account Tag & Real-Time % Pill** | Automatically detects which account is actively depleting between scheduled refreshes (`DEPLETING` / `ACTIVE` / `PINNED` badge in the enlarged quota popover + manual pin toggle via `POST /api/agy/active`), surfacing the active account and its live remaining `%` right inside the auto-reloading top-bar `AGENT` pill (`active/total · handle XX%`). |
| **Agent Cost & Usage Analytics** | Dedicated Analytics v2.0 section tracking weekly tokens (`M`), weekly burn (`₹`/`$`), **persisted cumulative "Total Till Now"** spend across weekly cycles (`agy_pool_cycles`), 7D/14D/30D fleet snapshots (`agy_daily_snapshots`), stacked account bars, capacity & pool donut chart, reset readiness matrix, and sortable per-account ledger. |
| **Decluttered Workspace Shell** | Focus tile on left & Agent tile on right in the header, closed-by-default left drawer, direct one-click **Grid ↔ List** toggle, minimal `● Just now` live sync badge, and a clean top header without redundant branding text. |
| **Settings → Integrations** | Dedicated **AGY Integration Stats** switch (enabled by default), configurable auto-refresh cadence (`1–1440m`), and multi-account workspace management inside Settings. |

---

## Technical Architecture

```mermaid
flowchart LR
    subgraph Clients["Clients & AI Agents"]
        B["Desktop / Laptop Browser<br/>PKM, AGY Telemetry & Analytics UI"]
        K["Tablet NiKiosk (/display)<br/>Real-Time Kiosk Dashboard"]
        M["AI Agents & MCP Clients<br/>JSON-RPC /api/mcp (PAT)"]
    end

    subgraph Edge["FastAPI Middleware (main.py · v2.0.0)"]
        AUTH["Auth & Session<br/>JWT Cookie / Bearer PAT"]
        CSRF["CSRF & Rate Limiter<br/>5 req/60s Auto-Login"]
        STATIC["Static UI & Uploads<br/>static/ + /uploads/*"]
    end

    subgraph Routers["API Routers (notetrace_backend/routers/)"]
        R_NOTES["Second Brain & PKM<br/>notes.py · labels.py · public_notes.py"]
        R_PROD["Productivity & Analytics<br/>habits.py · focus.py · analytics.py"]
        R_AGY["Agent Telemetry (v2.0)<br/>agy.py · /quota · /analytics · /active"]
        R_RT["Real-Time & Sync<br/>display.py (SSE) · sync.py · notify.py"]
        R_EXT["AI, MCP & Backups<br/>mcp.py · ai.py · webhooks.py · full_backup.py"]
    end

    subgraph Core["Core Engine & Local Runners"]
        LOGIC["notes_logic.py<br/>CRUD · Wikilinks · FTS5 Search"]
        AGY_MOD["scripts/agy/Check.py<br/>Concurrent OAuth Quota & FX Probe"]
        SCHED["scheduler.py & events.py<br/>Reminders · Purge · SSE Event Bus"]
    end

    subgraph Storage["Local-First Persistence (Git-Ignored)"]
        DB[("SQLite (WAL + FTS5)<br/>notes · habits · agy_pool_cycles · snapshots")]
        FS[("Local Assets & OAuth Profiles<br/>data/uploads/ · data/backups/ · data/agy_accounts/")]
    end

    B -->|HTTP :8000| AUTH
    K -->|SSE /api/display/stream| AUTH
    M -->|MCP JSON-RPC| AUTH

    AUTH --> CSRF --> STATIC
    CSRF --> R_NOTES & R_PROD & R_AGY & R_RT & R_EXT

    R_NOTES --> LOGIC --> DB
    R_PROD --> DB
    R_AGY --> AGY_MOD --> FS
    R_AGY --> DB
    R_RT --> SCHED --> DB
    R_EXT --> LOGIC & FS
```

---

## Key Capabilities

- **AI Agent Multi-Account Fleet, Live % Pill & Cost Ledger (v2.0):** Live concurrent quota polling across multiple Antigravity / Google AI accounts (`/api/agy/quota`), automatic active/depleting account detection (`DEPLETING` / `ACTIVE` / `PINNED` tag + real-time account percentage in the header pill + `/api/agy/active`), inline exact reset date-time display, weekly burn & FX conversion (`USD ↔ INR`), cumulative spend persistence across reset boundaries (`/api/agy/analytics`), and visual breakdown charts.
- **Second Brain & PKM:** Markdown notes, `[[Title]]` wikilinks, backlinks, drag-and-drop checklists, freehand drawings, integrated PDF.js viewer, Grid/List quick toggle, and instant **SQLite FTS5** full-text search.
- **Native MCP Server (`/api/mcp`):** JSON-RPC endpoint (`list_notes`, `get_note`, `create_note`) secured by Personal Access Tokens (`note_pat_*`) for connecting **AI coding assistants and agentic workflows**.
- **Tasks, Habits & Focus:** Recurring tasks (RRULE), drag-reorderable **habit tracker** with inline **Sandclock countdown**, **Pomodoro / focus timer** synced across devices (`/api/focus`), and **productivity + agent analytics** (`/api/analytics`).
- **Offline-First & Kiosk Ready (`/display`):** Single-file SQLite persistence, live Server-Sent Events (`/api/display/stream`), webhooks, multi-device LAN QR pairing, ZIP backups, and one-click Android tablet deployment (`scripts/sync_to_tablet.ps1`).

---

## Privacy & Local Credentials

All personal databases and saved AGY OAuth workspaces remain strictly local and are excluded by `.gitignore`:
- `data/*.db`, `data/*.db-wal`, `data/*.db-shm`
- `data/agy_accounts/`, `**/.oauth_client.json`, `**/.widget_state.json`, `**/antigravity-oauth-token*`
- `data/uploads/*`, `data/backups/*`, `data/.jwt_secret`, `.env`

Account tokens are never committed or pushed to GitHub.

---

## Quick Start

### Windows / Desktop
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python run.py
```
Open `http://localhost:8000` (or the LAN IP printed in the terminal).

### Android / Termux + NiKiosk
Install **Termux** and **Termux:Boot** from F-Droid, copy/sync via `scripts/sync_to_tablet.ps1` (or clone into `~/NoteTrace`), and run:
```bash
cd ~/NoteTrace && chmod +x termux/*.sh
./termux/install.sh
./termux/start.sh      # Stop anytime with ./termux/stop.sh
```
Set **NiKiosk** URL to `http://127.0.0.1:8000/display` and Termux battery optimization to **Unrestricted**.

---

## Auto-Login Bookmarks

```text
http://<HOST_IP>:8000/?u=admin&p=YOUR_PASSWORD&redirect=/display
http://<HOST_IP>:8000/?token=note_pat_...&redirect=/display
```
Sets an `HttpOnly` cookie and issues an HTTP 303 redirect to strip credentials from browser history.

---

## Tests, Migrations & Packaging

```bash
python scripts/migrate.py                              # Initialize/verify SQLite + FTS5 schema
python -m unittest discover -s tests -p "test_*.py"    # Run full test suite (47 tests)
python scripts/package_manifest.py                     # Build clean release ZIP
./termux/backup.sh                                     # Live SQLite + uploads snapshot (Termux)
```

---

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Bind address and port |
| `DATA_DIR` | `./data` | Base dir for DB, uploads, backups, and `agy_accounts/` |
| `DB_PATH` | `./data/notetrace.db` | SQLite database path |
| `JWT_SECRET` | Auto / dev fallback | JWT signing secret |
| `SINGLE_USER_MODE` | `0` | `1` bypasses multi-user auth |
| `ALLOW_REGISTRATION` | `1` | Enable/disable user sign-ups |
| `TRASH_RETENTION_DAYS` | `30` | Days before trashed notes purge |
| `API_RATE_LIMIT_PER_MIN` | `60` | Per-minute API rate limit |
