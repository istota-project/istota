# Health tracking

Body stats, lab panels, biomarker trends, Garmin Connect daily summaries, immunization registry, medications, and medical history. Per-user SQLite on local disk at `Config.module_db_path(user, "health")` (default `{db_path.parent}/modules/{user}/health.db`); user-facing uploads stay in the workspace on the mount. All measurements stored metric (kg, cm, °C, mmHg, bpm); the display layer converts to the user's preferred units.

Health is an on-by-default module with per-user opt-out via `disabled_modules` in user settings.

## Features

**Body stats** — Time series for weight, blood pressure, resting HR, body fat %, body temp, respiratory rate, SpO2. Manual logging via skill CLI or auto-populated from Garmin sync. Unit-aware input (accepts lb, °F, etc. and converts at log time). BMI derived from latest weight + profile height.

**Labs** — Lab panels of any specimen: bloodwork, urinalysis, stool and saliva tests. Panel ingestion from three sources: drag-and-drop OCR upload (PDF/image → LLM extraction with review-and-confirm), CSV bulk import, or manual entry via skill CLI. Each panel records its specimen (`blood`, `urine`, `stool`, `saliva`, `other`) when the report states it, and the Labs page filters by it; panels from before the field existed have none. 70+ canonical biomarkers with sex-specific reference ranges, alias normalization, and auto-flagging (H/L/C). Urine markers have their own `Urine_` names, so a urine creatinine never joins the blood creatinine trend. Dipstick results with no number (negative, trace, 1+) are not extracted. Unknown markers go in an "Other" category, which is always the last section. Blood-pressure and resting-HR biomarker rows fan out to the stats time series.

**Biomarker trends** — Per-marker trend charts with out-of-range zones shaded. LLM-generated educational explainer cards for flagged markers (never diagnoses or prescriptions — hard guardrails in the prompt). Explainers cached per-user per `(name, direction)`.

**Garmin Connect** — OAuth connection via the general **Settings → Connections** page. Garmin is a cross-module connected service, shared with the location track importer — connect once and both features use the same token. Once Garmin is connected and the health module is on, the scheduler syncs every six hours (the last two days each time), and the first sync after connecting pulls the last 30 days. It also runs on demand from the "Sync health data" button on that Garmin card or the `garmin-sync` skill CLI. It pulls sleep (duration, score, stages), stress, body battery, steps, active calories, SpO2, HRV, VO2 max, and respiration. If Garmin rejects the stored tokens, the connection is marked as needing a reconnect and a notice goes to the notification bell. A Garmin outage, a network error or a rate limit leaves the connection as it is, and the next sync tries again.

**Immunizations** — Registry of administered vaccines with date, product, manufacturer, lot, site, route, and facility. Bundled canonical vaccine reference list with recommended schedules. Coverage tracker shows due-soon and overdue immunizations. Bulk import from MyChart/clipboard paste with dry-run preview. Static educational explainers per vaccine.

**Medications** — The regimen you take: prescriptions, over-the-counter drugs and supplements in one list, each with dose and unit, frequency, route, prescriber, pharmacy, reason, start and end dates, and optionally the visit that prescribed it. A medication is current until you stop it; a stop can have no known end date, and a current course can have a planned one. A dose change ends the old row and starts a new one, so the history of what you took and when stays readable. The list can be filtered to what was current in a date range, which answers questions like "what was I on when my LDL dropped in March?". Names are free text, and a medication is found by its brand or its generic name. There is no adherence logging, interaction checking or refill tracking.

**Medical history** — Encounters (doctor visits, procedures, screenings, hospitalizations) and diagnoses (active, resolved, chronic) with ICD-10 codes. `history-summary` command generates a new-doctor packet, which lists current medications with prescriptions first, then over-the-counter drugs, then supplements.

A condition is linked to every appointment it was seen at, not just one: something a GP found, a specialist was referred for and a follow-up reviewed carries all three, and appears under each of them. Link and unlink from either side — an encounter's page lists its conditions, a condition lists its appointments — and unlinking keeps both records; removing the last link does not delete the condition. Links recorded before this existed are carried over on first upgrade.

## Setup

Health requires no additional configuration — it's enabled by default for all users. To disable for a specific user, add `health` to their `disabled_modules` list in user settings or via the web UI Preferences page.

Install optional dependencies for full functionality:

```bash
uv sync --extra all
# or specifically for OCR:
uv sync --extra transcribe   # pytesseract + Pillow
```

OCR upload also requires `pdftotext` (from poppler-utils) for PDF text extraction.

## Database

Per-user SQLite on local disk (see above). Tables:

| Table | Purpose |
|---|---|
| `stats` | Body stat time series (metric, value, unit, date, source) |
| `panels` | Lab panels (drawn_at, lab, type, specimen, draft/confirmed, content_hash) |
| `biomarkers` | Individual biomarker results linked to panels |
| `biomarker_explainers` | Cached LLM explainer text per (name, direction) |
| `biomarker_refs` | Bundled canonical biomarker reference ranges and aliases |
| `immunizations` | Vaccine administration records |
| `immunization_refs` | Bundled canonical vaccine reference list and schedules |
| `encounters` | Medical encounters (visits, procedures, screenings) |
| `diagnoses` | Diagnoses with status (active, resolved, chronic) |
| `medications` | What the user takes: prescriptions, OTC drugs and supplements, current or stopped |
| `diagnosis_encounters` | Which appointments a condition was seen at (many-to-many) |
| `health_settings` | Key/value store for profile (DOB, height, sex) and unit display preferences |
| `documents` | Stored paperwork — scans, discharge summaries, vaccination cards |
| `document_links` | Which records a document evidences (encounter / diagnosis / immunization / medication) |

Document bytes live at `{workspace}/health/uploads/documents/{id}/{filename}` — beside the panel sources, under the one path root the file-serving routes guard. A document is stored once and can be linked to several records, so a visit summary covering a diagnosis and a vaccine given at the same visit is one file, not three copies. Size is capped by `[health] max_document_bytes` (default 25 MiB; `0` = unlimited), and the same cap bounds every upload on the health pages: a lab report, an encounter or immunization import, and a labs CSV. An upload over it is refused before anything is stored. A document that ends up attached to nothing is deleted 24 hours after the last thing that referenced it — long enough that detaching a file on the way to re-attaching it elsewhere is safe, short enough that an import you abandoned doesn't linger.

Garmin Connect OAuth tokens are not stored here — they live in the framework-level encrypted `secrets` table under `service="garmin"` (Fernet via `ISTOTA_SECRET_KEY`).

## Web pages

| Path | Content |
|---|---|
| `/health/stats` | Netdata-style sparkline grid for all body stats |
| `/health/labs` | Dates-as-rows × markers-as-columns spreadsheet with category bands, filterable by specimen |
| `/health/labs/panel?id=…` | Panel detail with inline-edit table and source preview |
| `/health/labs/upload` | Drag-and-drop OCR review-and-confirm |
| `/health/labs/marker?name=…` | Trend chart, related markers, clinical description, explainer card |
| `/health/immunizations` | Registry table, coverage status, import controls |
| `/health/immunizations/vaccine?name=…` | One vaccine's reference entry and schedule |
| `/health/immunizations/import` | Bulk import from a pasted record or an uploaded document |
| `/health/history` | Encounters and conditions |
| `/health/history/import` | Import encounters from an uploaded document |
| `/health/history/encounter?id=…` | Encounter detail — linked diagnoses, panels, and its documents |
| `/health/history/diagnoses` | Conditions list; a paperclip badge opens that condition's documents |
| `/health/immunizations/detail?id=…` | Per-record edit plus "Proof of immunization" |
| `/health/medications` | Current prescriptions, OTC drugs and supplements, the stopped history, and an add form |
| `/health/medications/detail?id=…` | Per-medication edit, its prescribing visit, and its documents |
| `/health/documents` | Every stored document with the records it is attached to; the one place a document attached to nothing shows |
| `/health/settings` | DOB/height/sex, display preferences (Garmin connect/sync lives on Settings → Connections) |

## Skill CLI

The `health` skill exposes `istota-skill health <subcommand>`. Key subcommands:

- `log`, `stats`, `latest` — body stat CRUD and queries
- `panels`, `panel`, `add-panel`, `add-biomarker` — lab panel management (`--specimen` on `panels` and `add-panel`)
- `trend`, `summary` — biomarker analysis
- `upload`, `import-csv`, `export-csv` — bulk data operations
- `settings`, `set` — profile and display preferences
- `encounters`, `encounter`, `add-encounter`, `update-encounter`, `delete-encounter` — medical visits
- `history-summary` — the new-doctor packet
- `diagnoses`, `diagnosis`, `add-diagnosis`, `resolve-diagnosis`, `update-diagnosis`, `delete-diagnosis` — conditions
- `link-encounter`, `unlink-encounter` — attach a condition to an appointment it was seen at, or detach it (both records are kept)
- `immunizations`, `immunization`, `add-immunization`, `update-immunization`, `delete-immunization` — vaccine records
- `medications`, `medication`, `add-medication`, `update-medication`, `stop-medication`, `delete-medication` — the medication regimen (`medications --status all --since D --until D` for what was current in a window)
- `vaccine-refs`, `coverage`, `explain-immunization` — reference data and coverage
- `import-immunizations` — bulk import from clipboard/paste
- `garmin-status`, `garmin-sync`, `garmin-disconnect` — Garmin integration
- `documents`, `document`, `attach-document`, `detach-document` — file paperwork against a record

Attaching takes a `TYPE:ID` token: `istota-skill health attach-document --path ~/inbox/card.jpg --to immunization:5`. Types are `encounter`, `diagnosis`, `immunization`, `medication`. The agent attaches files the user supplied; deleting a document stays a web-UI action behind a confirmation, since it removes the file from every record it is attached to.

## Immunization coverage status

`coverage` resolves each vaccine in the registry to one of seven states, from its schedule kind and the doses on record:

| Status | Meaning |
|---|---|
| `up_to_date` | Covered, with nothing due inside the 30-day window |
| `due_soon` | Next dose falls inside the 30-day window (`annual`, `every_10y`) |
| `overdue` | Next dose has passed (`annual`, `every_10y`) |
| `series_incomplete` | The series was started and has doses left |
| `never_recorded` | No dose of this vaccine has been recorded |
| `expired` | A `travel_pre_trip` vaccine whose interval has run out |
| `risk_based` | Recommended on risk factors rather than a schedule, with no dose recorded — never auto-flagged as missing |

`series_incomplete` means what it says: you started the series and have doses left. A series vaccine with zero recorded doses is `never_recorded`. It used to read part-done from the start, so an empty immunizations page opened on ten vaccines that looked half-finished, and the health summary the model reads listed all ten as needing action.

A schedule kind the code does not recognise falls back to `never_recorded` with no dose and `up_to_date` with one.

All mutating operations are deferred under sandbox (written to `task_<id>_health_ops.json`, replayed post-task by the scheduler).

## Privacy

Health data is the most sensitive data in the system. The health DB is the single source of truth.

- Quantitative health data (measurements, biomarker values, lab dates, symptoms, medication names and schedules) must never be written to USER.md, the knowledge graph, dated memories, or KV.
- Biomarker values are excluded from briefings and log channels.
- Source files for uploaded labs are served only through the auth-gated `/panels/{id}/source` route; attached documents likewise through `/documents/{id}/file`. Neither is ever a public share link. Documents are always served as a download with `nosniff`, because one may have arrived from outside (an email attachment the agent filed).
- Stable identity-level medical facts (allergies, named chronic conditions) belong in the knowledge graph; detailed records stay in the health DB.
