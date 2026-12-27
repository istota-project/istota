"""The three longer lessons hold together, and hold to the code.

Each lesson reads files that an earlier one had made, so the names, columns and
times are looked up in the pages and compared. The labels a reader is told to
choose are compared with the code that shows them.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from istota import db
from istota.assignments import charter, validators
from istota.briefings.models import BLOCK_TEMPLATES
from istota.briefings.sources.browse import BROWSE_PRESETS
from istota.config import AssignmentsConfig, Config
from istota.rooms import egress
from istota.skills import assignment, calendar, money

ROOT = Path(__file__).resolve().parent.parent
TUTORIALS = ROOT / "docs" / "tutorials"
WEB = ROOT / "web" / "src"


def page(name: str) -> str:
    return (TUTORIALS / f"{name}.md").read_text(encoding="utf-8")


def on_page(name: str, pattern: str) -> str:
    """The one value the page gives where `pattern` has its group."""
    found = re.findall(pattern, page(name))
    assert len(found) == 1, (pattern, found)
    return found[0]


def names(listed: str) -> list[str]:
    return [part.strip() for part in listed.split(",")]


SCRIPT, ASSIGNMENT, DASHBOARD = "script-that-collects", "first-assignment", "daily-dashboard"


def test_the_script_asks_for_one_host_and_the_reader_approves_that_one():
    url = urlsplit(on_page(SCRIPT, r"`(https://[^`]+)`"))
    assert url.scheme == "https"
    assert on_page(SCRIPT, r"Choose \*\*Add\*\* beside `([^`]+)`") == url.hostname
    query = parse_qs(url.query)
    assert len(query["daily"][0].split(",")) == 5
    days = int(query["past_days"][0]) + int(query["forecast_days"][0])
    assert days == 7
    assert "are seven rows: today and the six days before" in page(SCRIPT)


def test_the_script_the_job_and_the_start_page_name_the_same_files():
    script = on_page(SCRIPT, r"Python script called (\S+) in your scripts folder")
    command = on_page(SCRIPT, r"(?m)^\s+python3 \"(.+)\"$")
    assert command == f"$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID/{Config().bot_dir_name}/scripts/{script}"

    note = on_page(SCRIPT, r"Then it writes (\S+) in the same folder")
    assert f"for **File path** `{note}`" in page(DASHBOARD)
    columns = names(on_page(SCRIPT, r"The columns are ([a-z_, ]+), in this order"))
    assert columns == ["date", "high_c", "low_c", "rain_mm", "sunrise", "sunset"]


def test_the_charter_of_the_lesson_is_one_the_host_accepts():
    file, listed, rows = re.search(
        r"You check that (\S+) has the columns ([a-z, ]+) and at least (\d+) rows", page(ASSIGNMENT),
    ).groups()
    spec = validators.parse_spec({
        "check": "csv_columns", "file": file, "columns": names(listed), "min_rows": int(rows),
    })
    assert spec["columns"] == ["title", "author", "country", "year", "why", "source"]
    for column in re.findall(r"column \*\*(\w+)\*\*", page(ASSIGNMENT)):
        assert column in spec["columns"]

    advice = on_page(ASSIGNMENT, r"You check that (\S+) is a Markdown file")
    validators.parse_spec({"check": "file_parses", "file": advice, "format": "markdown"})

    dollars, wakes = re.search(r"Budget: (\d+) dollar and (\d+) wakes", page(ASSIGNMENT)).groups()
    config = AssignmentsConfig()
    charter.validate_budget(config, max_cost_usd=float(dollars), max_wakes=int(wakes))
    hours = on_page(ASSIGNMENT, r"Check in every (\d+) hours")
    charter.validate_cadence(config, charter.parse_duration_minutes(f"{hours}h"))


def test_the_start_page_reads_the_assignment_where_it_is():
    title = on_page(ASSIGNMENT, r"(?m)^> Title: (.+)$")
    slug = charter.slugify(title)
    assert f"assignments/{slug} in your folder" in page(DASHBOARD)
    assert f"istota-skill assignment show {slug}`" in page(DASHBOARD)
    assert f'assignment "{title}"' in page(DASHBOARD)
    assert f"`{slug}`" in page(ASSIGNMENT)
    assert on_page(ASSIGNMENT, r"You check that (\S+) is a Markdown file") in page(DASHBOARD)


def test_every_block_is_a_preset_and_reads_a_file_the_lesson_made():
    text = page(DASHBOARD)
    labels = {template["label"] for template in BLOCK_TEMPLATES}
    for label in ("Notes", "Tasks", "Markets", "News from websites", "News from feeds"):
        assert label in labels
        assert f"**{label}**" in text
    assert on_page(DASHBOARD, r"For \*\*Source\*\*, choose \*\*([^*]+)\*\*") in {
        preset["name"] for preset in BROWSE_PRESETS.values()
    }
    paths = set(re.findall(r"\*\*File path\*\*,? (?:write )?`([^`]+)`", text))
    made = {
        on_page(DASHBOARD, r"> Write the file (\S+) directly"),
        on_page(DASHBOARD, r"> Make a file called (\S+) directly"),
        on_page(SCRIPT, r"Then it writes (\S+) in the same folder"),
    }
    assert paths == made


def test_each_file_is_written_before_it_is_read():
    def minutes(name: str, pattern: str) -> int:
        minute, hour = on_page(name, pattern).split()[:2]
        return int(hour) * 60 + int(minute)

    weather = minutes(SCRIPT, r"For \*\*Schedule\*\*, write `([^`]+)`")
    status = minutes(DASHBOARD, r"For \*\*Schedule\*\*, write `([^`]+)`")
    edition = minutes(DASHBOARD, r"Leave \*\*Schedule\*\* at `([^`]+)`")
    assert weather < status < edition
    assert "the weather at 6:10, the state of things at 6:50, and the page at 7:00" in page(DASHBOARD)


def test_the_approved_host_stays_when_the_command_changes(tmp_path):
    assert "It stays allowed when the command or the script changes" in page(SCRIPT)
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        host = on_page(SCRIPT, r"Choose \*\*Add\*\* beside `([^`]+)`")
        egress.add_grant(conn, "alice", "cron:weather", host, decided_via="web")
        egress.drop_job_approvals(conn, "alice", "cron:weather", keep_digest="another")
        assert host in egress.approved_hosts(conn, "alice", "cron:weather")


def test_the_commands_the_status_job_names_exist():
    text = page(DASHBOARD)
    for skill, args in (
        (calendar, ["list", "--calendar", "istota"]), (money, ["query", "SELECT account"]),
        (assignment, ["show", "short-classics"]),
    ):
        named = " ".join(args[:1] if skill is money else args)
        assert f"`istota-skill {skill.__name__.rsplit('.', 1)[-1]} {named}`" in text
        skill.build_parser().parse_args(args)


SETTINGS, ASSIGNMENTS, BRIEFINGS = (
    WEB / "lib" / "components" / part for part in ("settings", "assignments", "briefings")
)
LABELS = [
    (SCRIPT, "Refused while running", SETTINGS / "NetworkAccessCard.svelte"),
    (SCRIPT, "Network access", WEB / "routes" / "settings" / "jobs" / "+page.svelte"),
    (SCRIPT, "Run now", WEB / "routes" / "settings" / "jobs" / "+page.svelte"),
    (SCRIPT, "Last success", WEB / "routes" / "settings" / "jobs" / "+page.svelte"),
    (SCRIPT, "Last error", WEB / "routes" / "settings" / "jobs" / "+page.svelte"),
    (SCRIPT, "Create job", SETTINGS / "JobForm.svelte"),
    (ASSIGNMENT, "Add host", SETTINGS / "NetworkAccessCard.svelte"),
    (ASSIGNMENT, "Wake now", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Steps for you", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "It says it is done", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Send back", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "What is missing", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Mark done", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Done when", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Recent wakes", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Open folder", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (ASSIGNMENT, "Confirm and finish…", ASSIGNMENTS / "AssignmentDetail.svelte"),
    (DASHBOARD, "Full width", BRIEFINGS / "BlockEditor.svelte"),
    (DASHBOARD, "As is", BRIEFINGS / "BlockEditor.svelte"),
    (DASHBOARD, "Schedule and delivery", BRIEFINGS / "settings" / "ScheduleCard.svelte"),
    (DASHBOARD, "Turn on", BRIEFINGS / "settings" / "ScheduleCard.svelte"),
    (DASHBOARD, "Story count", BRIEFINGS / "BlockEditor.svelte"),
    (DASHBOARD, "File path", BRIEFINGS / "SourceConfigFields.svelte"),
]


@pytest.mark.parametrize(("name", "label", "source"), LABELS, ids=[f"{n}:{x}" for n, x, _ in LABELS])
def test_a_label_the_reader_is_told_to_find_is_on_the_screen(name, label, source):
    assert f"**{label}**" in page(name)
    assert label in source.read_text(encoding="utf-8")
