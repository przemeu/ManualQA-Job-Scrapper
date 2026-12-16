# Job Fetcher — Manual QA Job Hunter & Application Tracker

An automated **job scraping, filtering, and application management dashboard** built for **Manual QA / QA Engineers** looking for work in Poland — remote or in the Tricity area (Gdańsk, Gdynia, Sopot).

The app combines three things in one local web UI:

1. **Multi-portal job aggregator** — collects QA offers from Polish and international job boards.
2. **Manual-QA quality filter** — rejects automation/SDET-heavy roles, wrong locations, and duplicates.
3. **Mini-CRM** — moves every offer through your recruitment pipeline, tracks notes, salaries, interviews, and market insights.

![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python)
![FastAPI](https://img.shields.io/badge/FastAPI-0.100%2B-009688?logo=fastapi)
![SQLite](https://img.shields.io/badge/SQLite-Database-003B57?logo=sqlite)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright)
![TailwindCSS](https://img.shields.io/badge/Tailwind-CSS-38B2AC?logo=tailwind-css)

---

## Features

### Multi-portal scraper

| Source | Type |
|---|---|
| JustJoin.it (JJIT) | general job board |
| NoFluffJobs (NFJ) | general job board |
| Pracuj.pl | general job board |
| TheProtocol.it | general job board |
| BulldogJob | general job board |
| Solid.jobs | general job board |
| 4programmers.net | general job board |
| RocketJobs | general job board |
| Praca.pl | general job board |
| LinkedIn | job offers + recruiter feed posts |
| QABoard.pl | QA-specific board |
| Company career pages / ATS | Sii, Astek, Capgemini, Jit Team, Britenet, BlueSoft, Scalo, Consdata, Connectis, Ailleron, Altkom, Billennium, Sentione and more |

- **Deep Search** mode for a more exhaustive scan.
- **Portal health** view showing which sources are currently working.
- **Live scan progress** with scanned / rejected / accepted counters, percentage, and ETA.

### Intelligent filtering

- **Manual QA focus** — rejects developer, SDET, and automation-heavy titles/descriptions while keeping genuine manual and exploratory QA roles.
- **Location filters** — remote offers and Tricity/Pomerania (Gdańsk, Gdynia, Sopot, Rumia, Reda, Tczew, etc.).
- **Duplicate detection** — by URL, by company + title, and across portals.
- **Configurable match score** based on positive and negative keywords.
- **Automation audit log** (`scan_audit_report.json`) with reasons for rejected offers.

### Salary & contract intelligence

- Detects contract type: **B2B**, **UoP**, or both.
- Parses monthly, daily (manday), and yearly salary ranges.
- Estimates **net (“na rękę”) monthly pay** using configurable Polish tax/ZUS settings.
- Contract-type badges and gross/net ranges in the offer cards.

### Application pipeline & mini-CRM

Stages: **To Apply → Applied → Recruiter Screen → Tech Interview → Offer → Rejected → Ghosted**.

- Tabs: **NEW**, **ACCEPTED**, **IGNORED**, **WRONG**, **ALL**, **Recruiter Posts**.
- **Swimlane/Kanban board** for accepted offers with drag & drop and resizable columns.
- Recruiter notes, technical task details, expected salary, and interview date.
- **Recruitment timeline** (`job_activity_log`) for stage changes and snapshots.
- **Offline offer snapshots** — saves the description so the offer is still readable after it disappears from the portal.
- **Manual offer addition** from a URL with auto-fetching metadata and duplicate checks.
- **Ghosted detection** — stale applications are marked automatically after a configurable number of days.
- Privacy helpers: **hide salaries**, **blur company names and positive-stage offers** (Alt+B).
- Light/dark theme.

### Market insights

- Median salary and salary range benchmarks.
- Percentage of offers with transparent pay.
- Remote-work share.
- Top in-demand QA skills.

### Automation & notifications

- **Background auto-scan** at a configurable interval (e.g. every 30/60 minutes).
- **Manual stop** with a confirmation popup — the scanner finishes the current network request, keeps offers found so far, and skips notifications for the partial run.
- **Stuck-scan watchdog** — if a scan makes no progress for 5 minutes (or exceeds 60 minutes), the app force-restarts the Playwright driver so a hung browser call cannot block all future scans.
- Windows is kept awake while auto-scan is enabled (display sleep still allowed).
- **Windows toast notifications** and optional **Telegram bot alerts**.
- LinkedIn session alerts, with a **dedicated app browser profile** (logged in once) that never touches your regular browser session.

### Export & UI

- **CSV export** (UTF-8 BOM, semicolon-separated — Excel-friendly) for the current view.
- Sorting by newest, company, salary, or title.
- Colored source badges and portal chips.

---

## Project structure

```text
Aplikowanie/
├── app.py                     # FastAPI app, REST API, scheduler, insights, snapshots, CSV
├── scraper.py                 # Portal scrapers and scan orchestration
├── company_scrapers.py        # Direct company career pages and ATS boards
├── parsers.py                 # Filtering, salary parsing, skills, match score, LinkedIn posts
├── database.py                # SQLite schema, migrations, deduplication, pipeline, activity log
├── notifier.py                # Desktop and Telegram notifications
├── static/index.html          # Full frontend (Tailwind CDN + vanilla JS)
├── extensions/
│   └── linkedin-cookie-sync/  # Legacy (deprecated) li_at sync extension
├── linkedin_profile/          # Dedicated LinkedIn Chromium profile (not committed)
├── requirements.txt
├── Run_QA_Scraper.bat         # Windows launcher
├── jobs.db                    # Local database (not committed)
├── scraper.log                # Runtime log (not committed)
├── scan_audit_report.json     # Last scan audit (not committed)
├── debug_*.py                 # Ad-hoc debugging scripts
└── scratch/                   # Experimental UI/scraper test scripts
```

---

## How it works

1. A scan is started manually (`Scan`, `Deep Search`, or a single portal) or by the background scheduler.
2. `scraper.run_scraper()` opens the portals with Playwright (headless Chromium) and/or uses HTTP requests.
3. Each raw offer passes through filters in `parsers.py`:
   - title must look like a QA role,
   - automation/SDET roles are rejected,
   - location must be remote or Pomerania/Tricity,
   - URLs and company+title pairs already in the database are skipped.
4. Offers are normalized: company, title, salary, contract type, publication date, city, and tech stack.
5. Cross-portal deduplication runs before insertion into SQLite.
6. New offers land in the **NEW** tab and trigger desktop/Telegram notifications.
7. You move offers through the recruitment stages; every change is logged in the timeline.
8. Optional: scan **LinkedIn recruiter posts** from the last 24 hours, evaluate whether they are Manual QA roles, and promote a post into a regular job offer.

---

## Requirements

- **Python 3.10+**
- Windows 10/11 for desktop toast notifications (the rest also works on other systems)
- Internet access — Tailwind CSS and Lucide icons are loaded from a CDN
- Chromium installed for Playwright

---

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/przemeu/ManualQA-Job-Scrapper.git
cd ManualQA-Job-Scrapper
```

### 2. Create a virtual environment (recommended)

```bash
python -m venv .venv
.venv\Scripts\activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

### 4. Run the app

```bash
python app.py
```

Or double-click / run:

```bat
Run_QA_Scraper.bat
```

Then open:

```text
http://127.0.0.1:8000
```

The SQLite database (`jobs.db`) is created automatically on first startup. Schema migrations and backfills run every time the app starts.

---

## Configuration

Open **Settings** in the top bar to configure:

- **Auto-scan** — on/off and interval in minutes.
- **Desktop notifications** — Windows toasts.
- **Telegram notifications** — bot token, chat ID, and a test message button.
- **LinkedIn app profile** — log in once in the app's own Chromium profile; required for authenticated LinkedIn search and recruiter posts.
- **Match keywords** — positive and negative keywords used by the match score.
- **Tax/ZUS settings** — used for the “na rękę” salary estimate.
- **Follow-up threshold** — number of days before an application is considered stale.

### Telegram setup

1. Create a bot with **@BotFather** and copy the token.
2. Get your chat ID from **@userinfobot**.
3. Paste both into Settings.
4. Click **Test Alert**, then enable Telegram notifications.

### LinkedIn app profile setup

The scraper does **not** reuse your everyday browser session. Sharing one `li_at`
cookie between a real browser and automation makes LinkedIn treat the second
client as session hijacking and logs you out — so the app keeps its **own**
persistent Chromium profile in `linkedin_profile/`.

1. Open **Settings → LinkedIn** and click **Zaloguj się do LinkedIn**.
2. A separate Chromium window opens. Log in there (2FA works normally). It closes
   automatically once the LinkedIn feed is reached.
3. The profile is stored locally (git-ignored). **Wyloguj / usuń profil** deletes
   only the app's profile — your normal browser stays logged in.
4. Scans reuse that profile in a **headed but off-screen** Chromium window, so the
   browser fingerprint matches the login session. A window may flash in the
   taskbar briefly during a scan; it never touches your normal browser.

The legacy `extensions/linkedin-cookie-sync` extension and the `li_at` cookie
field are **deprecated**: the server discards synced cookies instead of storing
them. Uninstall the extension in Brave if you installed it. Public/guest LinkedIn
search still works as a fallback when the app profile is not logged in.

---

## REST API overview

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/jobs?status=...` | List offers for a tab |
| GET | `/api/jobs/counts` | Counters for all tabs |
| PUT | `/api/jobs/{id}/status` | Change tab/status |
| PATCH | `/api/jobs/{id}/pipeline` | Update stage, notes, salary, interview date |
| POST | `/api/jobs/manual` | Add an offer manually |
| POST | `/api/jobs/preview-url` | Fetch metadata from a URL |
| POST | `/api/jobs/{id}/snapshot` | Save an offline description snapshot |
| GET | `/api/jobs/{id}/activity` | Recruitment timeline |
| GET | `/api/insights` | Salary and market statistics |
| GET | `/api/export/csv` | CSV export |
| POST | `/api/refresh?portal=ALL&deep=false` | Start a scan |
| GET | `/api/scraper/status` | Live scan progress |
| POST | `/api/scraper/stop` | Gracefully stop the running scan |
| GET | `/api/portals/health` | Portal availability |
| GET/POST | `/api/settings` | Read/update settings |
| POST | `/api/test-notification` | Test Telegram/desktop alerts |
| GET/POST | `/api/recruiter-posts...` | LinkedIn recruiter posts workflow |
| POST | `/api/linkedin/login` | Open the app's dedicated LinkedIn login window |
| GET | `/api/linkedin/profile/status` | Dedicated profile login status |
| POST | `/api/linkedin/logout` | Remove the app's dedicated LinkedIn profile |
| POST | `/api/admin/clean-duplicates` | Clean duplicate offers in the database |

---

## Data & privacy

`jobs.db` stores your offers, notes, salary expectations, and settings — including the Telegram token. It is **excluded from Git** via `.gitignore`. The dedicated LinkedIn profile in `linkedin_profile/` holds live session cookies and is also git-ignored. Do not share the database, the profile folder, or `scraper.log` publicly.

Supported API docs are available at `http://127.0.0.1:8000/docs` while the app is running.

### Security model

- The server binds to `127.0.0.1` only. A middleware rejects foreign `Host`
  headers (DNS rebinding) and cross-site writes, so a random website cannot
  trigger scans or sign the app's LinkedIn profile out.
- The LinkedIn session lives **only** in `linkedin_profile/`. It is git-ignored,
  never copied into `jobs.db`, and never shared with your everyday browser.
- Authenticated scans run in a headed, off-screen Chromium so the fingerprint
  (User-Agent, plugins, client hints) matches the window you logged in with.
- The legacy `li_at` cookie field and the `extensions/linkedin-cookie-sync`
  extension are deprecated. The server now discards synced cookies instead of
  storing them — **uninstall the extension** if you installed it, since it keeps
  a second copy of your session token in browser storage.
- If you ever pasted `li_at` into Settings or ran the extension, treat that token
  as exposed: LinkedIn → *Settings → Sign in & security → Where you're signed in*
  → **Sign out of all sessions**, then log in again in the app. This also
  invalidates any older database/backup copies of the token.
- Do not use the app while logged out of LinkedIn in the app profile, and avoid
  saving your LinkedIn password in the app's Chromium window (decline the
  "save password" prompt).

---

## Backups

Create a ZIP backup of the working project (source, database, extensions, tests) while the app is stopped:

```powershell
$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$zip = "backups\JobFetcher_backup_$stamp.zip"
$items = Get-ChildItem -Force | Where-Object { $_.Name -notin @('.git', '__pycache__', 'backups', 'linkedin_profile') }
Compress-Archive -Path $items.FullName -DestinationPath $zip -CompressionLevel Optimal
```

Backups are stored in `backups/` and are not committed to Git. **Never include
`linkedin_profile/`** — it contains live LinkedIn session cookies. Do not place
the project folder inside OneDrive/Dropbox/Google Drive, which would upload that
session to a cloud provider.

---

## Notes & troubleshooting

- **Scans return nothing / portals block requests** — job boards change markup and rate-limit often. Check `scraper.log`, use **Portal health**, and update the relevant scraper.
- **LinkedIn authwall / 429** — click **Zaloguj się do LinkedIn** in Settings to refresh the app's dedicated profile (your browser session is unaffected).
- **No toast notifications** — `windows-toasts` works only on Windows 10/11; notifications must also be enabled in Settings.
- **Styles or icons missing** — Tailwind and Lucide are loaded from CDNs; check your internet connection.
- **`jobs.db` is locked** — do not run two app instances against the same database.
- **Large `scraper.log`** — it is rotated only manually; delete it while the app is stopped.

---

## Disclaimer

This project is intended for personal job-search use. Scraping job portals may be subject to their terms of service and rate limits. Use it responsibly, keep scan intervals reasonable, and do not redistribute scraped content.
