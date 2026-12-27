#!/usr/bin/env python3
"""Report the published security advisories for what the lock files hold.

    python3 scripts/check-advisories.py

Python packages are looked up one version at a time in PyPI's JSON API. The
npm lock files go through `npm audit`, from the lock alone. Standard library
only (Python 3.11 or later) plus an `npm` on PATH, so it runs on a bare runner.
`scripts/release.sh` and `.github/workflows/advisories.yml` run it.

An advisory that stays for now goes in `scripts/accepted-advisories.toml` with
a reason and a date to look again. An entry past its date fails.

Exit codes: 0 nothing beyond what is accepted; 3 an advisory that is not
accepted, or an entry past its date; 4 something could not be checked and
nothing was found in the rest; 1 a lock file or the accepted file cannot be
read, or the script failed; 2 a usage error.

A request carries a package's name and version and a generic User-Agent.
"""

import argparse
import datetime
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
UV_LOCK = "uv.lock"
REQUIREMENTS = "docker/browser/requirements.txt"
PYTHON_LOCKS = (UV_LOCK, REQUIREMENTS)
NPM_LOCKS = (
    "web/package-lock.json",
    "docker/whatsapp-baileys/package-lock.json",
    "docs-site/package-lock.json",
)
ACCEPTED = "scripts/accepted-advisories.toml"

PYPI_INDEX = "https://pypi.org/simple"
NPM_REGISTRY = "https://registry.npmjs.org/"
USER_AGENT = "lock-advisory-check"

EXIT_CLEAN, EXIT_ERROR, EXIT_FOUND, EXIT_NOT_CHECKED = 0, 1, 3, 4

ATTEMPTS = 3
RETRY_WAIT_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 20
# For all of PyPI's answers together, so a server that accepts and never
# answers does not hold a release for each package in turn.
PYPI_DEADLINE_SECONDS = 180
NPM_TIMEOUT_SECONDS = 120

# What npm keeps of the caller's environment. HOME and every npm setting are
# left out: `offline = true` in an npmrc makes `npm audit` ask nobody and
# report nothing found, with exit 0.
NPM_KEPT_ENV = (
    "PATH", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS",
)


class InputError(Exception):
    """A file in the repository cannot be read as what it should be."""


class NotChecked(Exception):
    """PyPI or npm gave no usable answer. Never the same as no advisory."""


@dataclass
class Advisory:
    package: str
    versions: list[str]
    ids: set[str]
    fix: str
    title: str = ""


@dataclass
class LockReport:
    lock: str
    packages: int = 0
    advisories: list[Advisory] = field(default_factory=list)
    not_checked: list[str] = field(default_factory=list)
    # From a source neither PyPI nor npm publishes advisories for.
    elsewhere: list[str] = field(default_factory=list)


@dataclass
class Acceptance:
    id: str
    package: str
    reason: str
    review_by: datetime.date
    used: bool = False


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def id_order(advisory_id: str) -> tuple[int, str]:
    for rank, prefix in enumerate(("GHSA-", "CVE-", "PYSEC-")):
        if advisory_id.upper().startswith(prefix):
            return rank, advisory_id
    return 3, advisory_id


# --- the lock files ---


def read_uv_lock(path: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """``(pins, elsewhere)``: every locked package, whatever extra or marker it
    is for, and the ones that do not come from PyPI."""
    pins, elsewhere = [], []
    for package in tomllib.loads(path.read_text(encoding="utf-8"))["package"]:
        source = package["source"]
        if source in ({"editable": "."}, {"virtual": "."}):
            continue
        if source.get("registry", "").rstrip("/") == PYPI_INDEX:
            pins.append((normalize(package["name"]), package["version"]))
        else:
            elsewhere.append(f"{package['name']} {package.get('version', '(no version)')}")
    return pins, elsewhere


def read_requirements(path: Path) -> tuple[list[tuple[str, str]], list[str]]:
    """``(pins, problems)``: a line that names no exact version is a problem,
    since there is nothing to look up."""
    pins, problems = [], []
    for raw in path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        line = re.sub(r"(^|\s)#.*", "", raw).strip()
        if not line:
            continue
        pin = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([A-Za-z0-9.!+_-]+)\s*(?:;.*|--hash=.*)?", line)
        if pin:
            pins.append((normalize(pin.group(1)), pin.group(2)))
        else:
            problems.append(f"{line}: not an exact version")
    return pins, problems


def read_npm_lock(path: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """``({path in node_modules: (name, version)}, elsewhere)``."""
    installed, elsewhere = {}, []
    for where, package in json.loads(path.read_text(encoding="utf-8"))["packages"].items():
        if not where or package.get("link"):
            continue
        name = package.get("name") or where.rpartition("node_modules/")[2]
        version = package.get("version", "(no version)")
        installed[where] = (name, version)
        if not package.get("resolved", NPM_REGISTRY).startswith(NPM_REGISTRY):
            elsewhere.append(f"{name} {version}")
    return installed, elsewhere


def read_accepted(path: Path) -> list[Acceptance]:
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InputError(f"{path}: {exc}") from exc
    if set(document) - {"accepted"}:
        raise InputError(f"{path}: only [[accepted]] entries belong here")
    entries = []
    for number, raw in enumerate(document.get("accepted", []), start=1):
        if set(raw) != {"id", "package", "reason", "review_by"}:
            raise InputError(f"{path}: entry {number} needs id, package, reason and review_by, and nothing else")
        if not all(isinstance(raw[key], str) and raw[key].strip() for key in ("id", "package", "reason")):
            raise InputError(f"{path}: entry {number}: id, package and reason are text and not empty")
        if type(raw["review_by"]) is not datetime.date:
            raise InputError(f"{path}: entry {number}: review_by is a date without quotes, such as 2027-01-31")
        entries.append(Acceptance(**raw))
    return entries


# --- PyPI ---


def fetch_json(url: str):
    """The JSON at ``url``. NotChecked when three attempts bring none."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    reason = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_WAIT_SECONDS * attempt)
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
            if exc.code < 500 and exc.code != 429:
                break
        except (OSError, http.client.HTTPException) as exc:
            reason = str(exc) or type(exc).__name__
        except ValueError:
            reason = "the answer is not JSON"
    raise NotChecked(reason)


def pypi_advisories(name: str, version: str) -> list[Advisory]:
    payload = fetch_json(f"https://pypi.org/pypi/{quote(name, safe='')}/{quote(version, safe='')}/json")
    try:
        records = [
            (
                {raw["id"], *raw["aliases"]},
                [f"fixed in {v}" for v in raw["fixed_in"]],
            )
            for raw in payload["vulnerabilities"] if not raw.get("withdrawn")
        ]
    except (KeyError, TypeError, AttributeError) as exc:
        raise NotChecked("PyPI's answer has no readable list of advisories") from exc
    return [
        Advisory(name, [version], ids, ", ".join(sorted(set(fixes))) or "no fixed version yet")
        for ids, fixes in merge_aliases(records)
    ]


def merge_aliases(records: list[tuple[set[str], list[str]]]) -> list[tuple[set[str], list[str]]]:
    """One record for each advisory. PyPI lists the same one from GitHub and
    from PyPA, each naming the other as an alias."""
    merged: list[tuple[set[str], list[str]]] = []
    for ids, fixes in records:
        same = [m for m in merged if m[0] & ids]
        merged = [m for m in merged if not m[0] & ids]
        merged.append((ids.union(*(m[0] for m in same)), sum((m[1] for m in same), []) + fixes))
    return merged


def check_python(root: Path) -> list[LockReport]:
    pins_of, reports = {}, []
    for lock in PYTHON_LOCKS:
        report = LockReport(lock)
        try:
            if lock == UV_LOCK:
                pins, report.elsewhere = read_uv_lock(root / lock)
            else:
                pins, report.not_checked = read_requirements(root / lock)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InputError(f"{lock}: {type(exc).__name__}: {exc}") from exc
        if not pins and not report.not_checked:
            raise InputError(f"{lock}: no packages in it")
        pins_of[lock] = sorted(set(pins))
        report.packages = len(pins_of[lock])
        reports.append(report)

    deadline = time.monotonic() + PYPI_DEADLINE_SECONDS

    def look_up(pin):
        if time.monotonic() > deadline:
            return NotChecked(f"PyPI took more than {PYPI_DEADLINE_SECONDS} seconds")
        try:
            return pypi_advisories(*pin)
        except NotChecked as exc:
            return exc

    pins = sorted({pin for each in pins_of.values() for pin in each})
    print(f"asking PyPI about {len(pins)} packages, then npm about {len(NPM_LOCKS)} lock files", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = dict(zip(pins, pool.map(look_up, pins)))
    for report in reports:
        for pin in pins_of[report.lock]:
            if isinstance(answers[pin], NotChecked):
                report.not_checked.append(f"{' '.join(pin)}: {answers[pin]}")
            else:
                report.advisories.extend(answers[pin])
    return reports


# --- npm ---


def run_npm_audit(lock: Path) -> str:
    """What `npm audit` prints for a copy of the lock, away from the
    repository's and the user's npm settings."""
    if shutil.which("npm") is None:
        raise NotChecked("npm is not installed")
    with tempfile.TemporaryDirectory(prefix="advisories-") as scratch:
        project = Path(scratch) / "project"
        project.mkdir()
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(lock.with_name(name), project / name)
        env = {key: os.environ[key] for key in NPM_KEPT_ENV if key in os.environ}
        argv = [
            "npm", "audit", "--package-lock-only", "--json", f"--registry={NPM_REGISTRY}", "--offline=false",
            f"--user-agent={USER_AGENT}", f"--cache={scratch}/cache", f"--userconfig={scratch}/user-npmrc",
            f"--globalconfig={scratch}/global-npmrc", "--logs-max=0", "--update-notifier=false",
        ]
        try:
            result = subprocess.run(
                argv, cwd=project, env={**env, "HOME": scratch}, capture_output=True, text=True,
                timeout=NPM_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise NotChecked(f"npm audit gave no answer in {NPM_TIMEOUT_SECONDS} seconds") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise NotChecked(f"npm audit did not run: {exc}") from exc
    return result.stdout


def npm_advisories(output: str, installed: dict[str, tuple[str, str]]) -> list[Advisory]:
    """The advisories in a report. npm exits 1 for findings and for its own
    failures alike, so the report's shape decides, not the exit status."""
    try:
        report = json.loads(output)
    except ValueError:
        raise NotChecked("npm audit printed no report") from None
    if not isinstance(report, dict):
        raise NotChecked("npm audit printed no report")
    if report.get("error") or "vulnerabilities" not in report:
        error = report.get("error")
        summary = error.get("summary") if isinstance(error, dict) else None
        raise NotChecked(f"npm audit failed: {report.get('message') or summary or 'no reason given'}")
    if report.get("auditReportVersion") != 2:
        raise NotChecked("npm audit printed a report of another version")
    try:
        if report["metadata"]["dependencies"]["total"] < len(installed):
            raise NotChecked("npm audit read fewer packages than the lock holds")
        found: dict[tuple[str, str], Advisory] = {}
        for name, entry in report["vulnerabilities"].items():
            # A string in `via` is a dependency that is vulnerable itself and
            # has an entry of its own.
            named = [via for via in entry["via"] if isinstance(via, str)]
            if not entry["via"] or not set(named) <= set(report["vulnerabilities"]):
                raise NotChecked(f"npm audit names no advisory for {name}")
            versions = {installed[node][1] for node in entry["nodes"] if node in installed}
            for via in (v for v in entry["via"] if isinstance(v, dict)):
                id_ = via["url"].rstrip("/").rpartition("/")[2]
                advisory = found.setdefault(
                    (via["name"], id_), Advisory(via["name"], [], {id_}, "", via["title"]))
                advisory.versions = sorted({*advisory.versions, *versions})
                advisory.fix = " or ".join(filter(None, (advisory.fix, f"affects {via['range']}")))
    except (KeyError, TypeError, AttributeError) as exc:
        raise NotChecked("npm audit printed a report this script cannot read") from exc
    if report["vulnerabilities"] and not found:
        raise NotChecked("npm audit found something and named no advisory")
    return list(found.values())


def check_npm(root: Path, lock: str) -> LockReport:
    try:
        installed, elsewhere = read_npm_lock(root / lock)
        if not installed:
            raise InputError(f"{lock}: no packages in it")
        report = LockReport(lock, packages=len(installed), elsewhere=elsewhere)
        try:
            report.advisories = npm_advisories(run_npm_audit(root / lock), installed)
        except NotChecked as exc:
            report.not_checked.append(f"every package: {exc}")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise InputError(f"{lock}: {type(exc).__name__}: {exc}") from exc
    return report


# --- the report ---


def acceptances_for(advisory: Advisory, accepted: list[Acceptance]) -> list[Acceptance]:
    ids = {i.casefold() for i in advisory.ids}
    return [
        entry for entry in accepted
        if entry.id.strip().casefold() in ids and normalize(entry.package.strip()) == normalize(advisory.package)
    ]


def printable(text: str) -> str:
    return "".join(c if c.isprintable() else " " for c in text)


def print_lock(report: LockReport, accepted: list[Acceptance], today: datetime.date) -> int:
    """Print one lock file's part and return how many advisories are open."""
    lines = []
    open_count = 0
    heading = None
    for advisory in sorted(report.advisories, key=lambda a: (a.package, a.versions, min(map(id_order, a.ids)))):
        name = f"{advisory.package} {', '.join(advisory.versions)}"
        if len(advisory.versions) > 1:
            # npm lists the affected copies for the package, not for each advisory.
            name = f"{advisory.package}, one or more of {', '.join(advisory.versions)}"
        if name != heading:
            lines.append(f"  {name}")
            heading = name
        ids = " ".join(sorted(advisory.ids, key=id_order))
        lines.append("    " + "  ".join(filter(None, (ids, advisory.title, advisory.fix))))
        entries = acceptances_for(advisory, accepted)
        for entry in entries:
            entry.used = True
        current = [entry for entry in entries if entry.review_by >= today]
        if current:
            lines.append(f"      accepted until {current[0].review_by}: {current[0].reason}")
        else:
            open_count += 1
    lines += [f"  not checked: {problem}" for problem in report.not_checked]
    if report.elsewhere:
        lines.append(f"  from another source, with no advisories to look up: {', '.join(report.elsewhere)}")
    print(f"{report.lock}: {report.packages} packages, {open_count} advisories not accepted")
    for line in lines:
        print(printable(line))
    return open_count


def main(argv: list[str] | None = None, today: datetime.date | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="the checkout whose lock files are read")
    args = parser.parse_args(argv)
    today = today or datetime.date.today()

    try:
        accepted = read_accepted(args.root / ACCEPTED)
        reports = check_python(args.root) + [check_npm(args.root, lock) for lock in NPM_LOCKS]
    except InputError as exc:
        print(f"cannot check for advisories: {exc}", file=sys.stderr)
        return EXIT_ERROR

    open_count = sum(print_lock(report, accepted, today) for report in reports)
    not_checked = sum(len(report.not_checked) for report in reports)
    expired = [entry for entry in accepted if entry.review_by < today]

    print()
    for entry in expired:
        print(f"{ACCEPTED}: {entry.id} for {entry.package} is past its date, {entry.review_by}. "
              "Look again, then set a new date or remove the entry.")
    if not not_checked:
        for entry in accepted:
            if not entry.used and entry not in expired:
                print(f"{ACCEPTED}: {entry.id} for {entry.package} matches nothing any more; remove it")
    if not_checked:
        print(f"{not_checked} not checked: no usable answer, which does not mean that there is no advisory.")
    if open_count:
        print(f"{open_count} advisories are not accepted, counted once for each lock file. Update the package, or accept the advisory in {ACCEPTED}.")
    if open_count or expired:
        return EXIT_FOUND
    if not_checked:
        return EXIT_NOT_CHECKED
    print("no known advisories" + (" beyond the accepted ones" if accepted else ""))
    return EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
