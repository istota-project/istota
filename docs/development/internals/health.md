# Health

This page covers the code of the health module, `src/istota/health/`. The behaviour is in [Health](../../reference/modules/health.md), and `tests/test_docs_inventories.py` holds its tables of measurements, specimens, statuses and record kinds to the code. The bot's commands are in `src/istota/skills/health/skill.md`, the one place that lists them.

## Storage

A user's data is in `{module_data_dir}/{user_id}/health.db`, on local disk. Uploads stay in the workspace, under `health/uploads/` in the bot folder: a lab report's source in `{panel_id}/`, a document in `documents/{id}/{filename}`.

| Table | Purpose |
|---|---|
| `stats` | Measurements (metric, value, unit, date, source) |
| `panels`, `biomarkers` | Lab reports and their values |
| `biomarker_refs`, `immunization_refs` | Bundled ranges, names and schedules, from `health/data/` |
| `biomarker_explainers` | Generated texts, by name and direction |
| `immunizations`, `encounters`, `diagnoses`, `medications` | The records |
| `diagnosis_encounters` | Which visits a condition belongs to |
| `documents`, `document_links` | Files and what they belong to. `entity_id` has no foreign key, so deleting a record clears its links by hand |
| `health_settings` | Profile and units |

Garmin tokens are in the framework's encrypted `secrets` table, under the service `garmin`, since the location module uses them too.

## Reading a document

The web process cannot build a sandbox, so an extract route leaves a request (`extract_requests.py`) and the daemon runs it. At most three wait for each user. The upload is staged in a directory that no task sees.

`ocr.py` reads a PDF with `pdftotext`. With at least 200 characters the text goes to the model. Otherwise the model gets the file through its `Read` tool, inside a sandbox. Tesseract is not used here. A brain call that would grant the tool without a sandbox is refused.

The explainer's model call runs in the daemon too (`explain_requests.py`). The route leaves the prompt's fields. It waits 10 s for the daemon to take them and up to 125 s for the answer. The daemon's [lane](scheduler.md#answers-to-the-web-process) builds the prompt, asks the model and parses the answer. At most two wait for each user. The cache, the locks and the wait after a failure are in the web process.

The explainer's prompt forbids a diagnosis, a prescription and a quantified risk, and its answer is parsed strictly. Without a usable answer the page shows fixed text, which is not cached. If the model was asked and failed, it is not asked again about that marker and direction for an hour. If it was not asked, because two requests were waiting or the daemon was down, the next visit asks it. A name that is neither in the reference table nor among the user's confirmed results gets a 404.

## Writes from a task

A sandboxed task writes `task_<id>_health_ops.json`, and the scheduler applies it afterwards. `--ref NAME` names a record made in the same task, and `@NAME` refers to it.

Source files are served only by `/panels/{id}/source` and documents by `/documents/{id}/file`, both to their signed-in owner. A document is always a download, with `nosniff` and the policy `default-src 'none'; sandbox`, so that a web view that shows it as a page runs nothing in it. A report's source is shown inline only when its bytes are a PDF or a picture, and is a download like that otherwise. The inline PDF carries no policy, since a browser does not show a PDF in a sandbox.

The sweep of documents without a record runs when the module is opened, not on a schedule. It measures from the last link, unlink or upload.

## Coverage

`immunizations.compute_coverage()` is a pure function of the schedules and the doses. An unknown kind of schedule is `never_recorded` without a dose and `up_to_date` with one. A series without a dose is `never_recorded`, not `series_incomplete`.

## Garmin

`garmin_sync.py` writes one row for each metric and day, with the source `garmin`, at noon in the user's zone. The scheduler runs it in its own process, because a skill's process has no master key. An error of the sign-in deletes the tokens and raises a notice; an outage does not.
