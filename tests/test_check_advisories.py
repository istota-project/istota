"""`scripts/check-advisories.py`: known advisories in the lock files.

Nothing here reaches PyPI or npm. PyPI answers from a dictionary, or from a
server on loopback where the HTTP itself is under test, and `npm` is a stub on
PATH that prints a canned report.
"""

import datetime
import http.server
import importlib.util
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
import yaml

from tests.support.host_stubs import write_stub

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check-advisories.py"
RELEASE_SH = REPO / "scripts" / "release.sh"
WORKFLOWS = REPO / ".github" / "workflows"
TODAY = datetime.date(2026, 12, 27)

CLEAN, ERROR, FOUND, NOT_CHECKED = 0, 1, 3, 4


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("check_advisories", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _vuln(id_, *aliases, fixed=("3.14.0",), withdrawn=None):
    return {
        "id": id_, "aliases": list(aliases), "fixed_in": list(fixed), "withdrawn": withdrawn,
        "summary": None, "details": "…", "link": f"https://osv.dev/vulnerability/{id_}", "source": "osv",
    }


# As PyPI answers for one advisory: once from GitHub and once from PyPA.
AIOHTTP = [
    _vuln("GHSA-jg22-mg44-37j8", "CVE-2026-34993", "PYSEC-2026-2104"),
    _vuln("PYSEC-2026-2104", "CVE-2026-34993", "GHSA-jg22-mg44-37j8"),
]

UV_LOCK = """\
version = 1
revision = 3

[[package]]
name = "istota"
version = "0.59.0"
source = { editable = "." }

[package.optional-dependencies]
web = [{ name = "aiohttp" }]

[[package]]
name = "aiohttp"
version = "3.13.5"
source = { registry = "https://pypi.org/simple" }
"""


def _npm_lock(packages=None):
    if packages is None:
        packages = {"node_modules/cookie": "0.6.0"}
    entries = {"": {"name": "x", "version": "1.0.0"}}
    for path, version in packages.items():
        name = path.rpartition("node_modules/")[2]
        entries[path] = {
            "version": version, "resolved": f"https://registry.npmjs.org/{name}/-/{name}-{version}.tgz",
        }
    return {"name": "x", "version": "1.0.0", "lockfileVersion": 3, "packages": entries}


def _npm_report(vulnerabilities=None, total=1):
    return {
        "auditReportVersion": 2,
        "vulnerabilities": vulnerabilities or {},
        "metadata": {"vulnerabilities": {}, "dependencies": {"total": total}},
    }


COOKIE = {
    "cookie": {
        "name": "cookie", "severity": "low", "isDirect": False, "effects": ["@sveltejs/kit"],
        "range": "<0.7.0", "nodes": ["node_modules/cookie"], "fixAvailable": True,
        "via": [{
            "source": 1103907, "name": "cookie", "dependency": "cookie", "severity": "low",
            "title": "cookie accepts cookie name, path, and domain with out of bounds characters",
            "url": "https://github.com/advisories/GHSA-pxg6-pf52-xh8x", "range": "<0.7.0",
        }],
    },
    # A dependent of a vulnerable package, with no advisory of its own.
    "@sveltejs/kit": {
        "name": "@sveltejs/kit", "severity": "low", "via": ["cookie"], "effects": [],
        "range": "*", "nodes": ["node_modules/@sveltejs/kit"], "fixAvailable": True,
    },
}

ACCEPT_AIOHTTP = """
[[accepted]]
id = "{id}"
package = "aiohttp"
reason = "Concerns the server, which is not run."
review_by = {review_by}
"""


class Tree:
    """A scratch repository holding every lock file, and canned answers."""

    def __init__(self, script, root, monkeypatch):
        self.script, self.root, self.monkeypatch = script, root, monkeypatch
        self.answers = {("aiohttp", "3.13.5"): []}
        self.asked = []
        self.write("uv.lock", UV_LOCK)
        self.write("docker/browser/requirements.txt", "# only comments\naiohttp==3.13.5\n")
        self.write("scripts/accepted-advisories.toml", "")
        for lock in script.NPM_LOCKS:
            self.write(lock, json.dumps(_npm_lock()))
            self.write(str(Path(lock).with_name("package.json")), '{"name": "x"}')
        self.bin = root / "bin"
        self.bin.mkdir()
        self.npm(_npm_report())
        # Without the machine's own npm behind the stub.
        monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
        monkeypatch.setattr(script, "fetch_json", self.fetch)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def fetch(self, url):
        name, version = re.fullmatch(r"https://pypi\.org/pypi/([^/]+)/([^/]+)/json", url).groups()
        self.asked.append((name, version))
        answer = self.answers[(name, version)]
        if isinstance(answer, Exception):
            raise answer
        return {"info": {"name": name}, "vulnerabilities": answer}

    def npm(self, report, code=0):
        (self.root / "report.json").write_text(json.dumps(report))
        write_stub(self.bin / "npm", (
            "#!/bin/sh\n"
            f'{{ echo "argv $*"; env; ls; }} >> {self.root}/npm.log\n'
            f"cat {self.root}/report.json\nexit {code}\n"
        ))

    def run(self, *args, today=TODAY):
        return self.script.main(["--root", str(self.root), *args], today=today)


@pytest.fixture
def tree(script, tmp_path, monkeypatch):
    return Tree(script, tmp_path, monkeypatch)


class TestTheVerdict:
    def test_no_advisory_anywhere_is_clean(self, tree, capsys):
        assert tree.run() == CLEAN
        out = capsys.readouterr().out
        assert "no known advisories" in out
        assert "not checked" not in out

    def test_a_planted_old_version_fails(self, tree, capsys):
        tree.answers["aiohttp", "3.13.5"] = AIOHTTP
        assert tree.run() == FOUND
        out = capsys.readouterr().out
        assert "aiohttp 3.13.5" in out
        assert "GHSA-jg22-mg44-37j8" in out and "CVE-2026-34993" in out
        assert "3.14.0" in out
        assert "no known advisories" not in out

    def test_one_advisory_under_two_ids_is_counted_once(self, tree, capsys):
        tree.answers["aiohttp", "3.13.5"] = AIOHTTP
        tree.run()
        assert capsys.readouterr().out.count("fixed in 3.14.0") == 2  # once for each lock file

    def test_a_withdrawn_advisory_is_not_reported(self, tree):
        tree.answers["aiohttp", "3.13.5"] = [
            _vuln("GHSA-jg22-mg44-37j8", withdrawn="2026-07-01T00:00:00Z"),
        ]
        assert tree.run() == CLEAN

    def test_an_npm_advisory_fails_and_a_dependent_adds_nothing(self, tree, capsys):
        tree.npm(_npm_report(COOKIE), code=1)
        assert tree.run() == FOUND
        out = capsys.readouterr().out
        assert "cookie 0.6.0" in out and "GHSA-pxg6-pf52-xh8x" in out
        assert "@sveltejs/kit" not in out

    def test_two_copies_of_an_npm_package(self, tree, capsys):
        """npm does not say which advisory is about which copy, nor may the report."""
        copies = {"node_modules/cookie": "0.6.0", "node_modules/a/node_modules/cookie": "0.5.0"}
        tree.write("web/package-lock.json", json.dumps(_npm_lock(copies)))
        entry = {**COOKIE["cookie"], "nodes": list(copies)}
        tree.npm(_npm_report({"cookie": entry}, total=2), code=1)
        assert tree.run() == FOUND
        assert "cookie, one or more of 0.5.0, 0.6.0" in capsys.readouterr().out


class TestUnreachableIsNotClean:
    def test_pypi_unreachable(self, tree, script, capsys):
        tree.answers["aiohttp", "3.13.5"] = script.NotChecked("no route to host")
        assert tree.run() == NOT_CHECKED
        out = capsys.readouterr().out
        assert "not checked" in out and "aiohttp 3.13.5" in out and "no route to host" in out
        assert "no known advisories" not in out

    def test_a_finding_beside_an_unreachable_answer_is_a_finding(self, tree, script, capsys):
        tree.answers["aiohttp", "3.13.5"] = script.NotChecked("no route to host")
        tree.npm(_npm_report(COOKIE), code=1)
        assert tree.run() == FOUND
        assert "not checked" in capsys.readouterr().out

    def test_an_answer_without_the_field_is_not_clean(self, tree, script):
        for answer in ({"info": {}}, {"vulnerabilities": ["x"]}, {"vulnerabilities": None}, []):
            tree.monkeypatch.setattr(script, "fetch_json", lambda url, answer=answer: answer)
            assert tree.run() == NOT_CHECKED, answer

    def test_pypi_is_not_asked_after_the_deadline(self, tree, script, capsys):
        tree.monkeypatch.setattr(script, "PYPI_DEADLINE_SECONDS", -1)
        assert tree.run() == NOT_CHECKED
        assert tree.asked == []
        assert "not checked: aiohttp 3.13.5" in capsys.readouterr().out

    @pytest.mark.parametrize("report, code", [
        # npm exits 1 both for findings and for its own failures.
        ({"message": "request to https://registry.npmjs.org/ failed", "error": {"summary": ""}}, 1),
        ({"error": {"code": "ENOLOCK", "summary": "This command requires an existing lockfile."}}, 1),
        ({**_npm_report(), "auditReportVersion": 3}, 0),
        (_npm_report(total=0), 0),
        # npm says it found something this script cannot read an advisory out of.
        (_npm_report({"cookie": {"via": [], "nodes": []}}), 1),
        (_npm_report({"cookie": {"via": [{"title": "?"}], "nodes": []}}), 1),
        # Readable in one entry and not in the other.
        (_npm_report({**COOKIE, "qs": {"via": [], "nodes": []}}), 1),
        (_npm_report({**COOKIE, "qs": {"via": ["ghost"], "nodes": []}}), 1),
        ([], 0),
    ])
    def test_npm_answers_that_are_not_a_report(self, tree, report, code, capsys):
        tree.npm(report, code=code)
        assert tree.run() == NOT_CHECKED
        assert "web/package-lock.json" in capsys.readouterr().out

    def test_npm_prints_something_else(self, tree):
        write_stub(tree.bin / "npm", "#!/bin/sh\necho Exit prior to config file resolving >&2\nexit 1\n")
        assert tree.run() == NOT_CHECKED

    def test_no_npm(self, tree, capsys):
        (tree.bin / "npm").unlink()
        tree.monkeypatch.setenv("PATH", str(tree.bin))
        assert tree.run() == NOT_CHECKED
        assert "npm is not installed" in capsys.readouterr().out


class TestAccepted:
    def _accept(self, tree, id_="GHSA-jg22-mg44-37j8", review_by="2027-02-01"):
        tree.answers["aiohttp", "3.13.5"] = AIOHTTP
        tree.write("scripts/accepted-advisories.toml", ACCEPT_AIOHTTP.format(id=id_, review_by=review_by))

    @pytest.mark.parametrize("id_", ["GHSA-jg22-mg44-37j8", "CVE-2026-34993", "PYSEC-2026-2104", "cve-2026-34993"])
    def test_any_alias_accepts_the_advisory(self, tree, id_, capsys):
        self._accept(tree, id_)
        assert tree.run() == CLEAN
        out = capsys.readouterr().out
        assert "Concerns the server" in out and "2027-02-01" in out

    def test_another_package_with_the_same_id_is_not_accepted(self, tree):
        self._accept(tree)
        accepted = tree.root / "scripts" / "accepted-advisories.toml"
        accepted.write_text(accepted.read_text().replace('"aiohttp"', '"yarl"'))
        assert tree.run() == FOUND

    def test_an_entry_past_its_date_fails(self, tree, capsys):
        self._accept(tree, review_by="2026-12-26")
        assert tree.run() == FOUND
        assert "2026-12-26" in capsys.readouterr().out

    def test_the_date_itself_is_still_accepted(self, tree):
        self._accept(tree, review_by="2026-12-27")
        assert tree.run() == CLEAN

    def test_an_entry_past_its_date_fails_after_the_advisory_is_gone(self, tree):
        self._accept(tree, review_by="2026-12-26")
        tree.answers["aiohttp", "3.13.5"] = []
        assert tree.run() == FOUND

    def test_an_entry_that_matches_nothing_is_named(self, tree, capsys):
        self._accept(tree)
        tree.answers["aiohttp", "3.13.5"] = []
        assert tree.run() == CLEAN
        assert "remove it" in capsys.readouterr().out

    @pytest.mark.parametrize("change", [
        lambda t: t.replace('reason = "Concerns the server, which is not run."\n', ""),
        lambda t: t.replace("Concerns the server, which is not run.", " "),
        lambda t: re.sub(r"review_by.*\n", "", t),
        lambda t: t.replace("2027-02-01", '"2027-02-01"'),
        lambda t: t.replace("2027-02-01", "2027-02-01T00:00:00"),
        lambda t: t + 'expires = "never"\n',
        lambda t: t.replace("[[accepted]]", "[[acepted]]"),
        lambda t: t + "not toml",
    ])
    def test_a_malformed_entry_is_an_error(self, tree, change, capsys):
        self._accept(tree)
        path = tree.root / "scripts" / "accepted-advisories.toml"
        path.write_text(change(path.read_text()))
        assert tree.run() == ERROR
        assert "accepted-advisories.toml" in capsys.readouterr().err

    def test_the_committed_file_is_readable(self, script):
        # Its dates are not checked here: that would turn the suite red by the calendar.
        script.read_accepted(REPO / "scripts" / "accepted-advisories.toml")


class TestReadingTheLocks:
    def test_every_version_of_a_package_is_asked_about_once(self, tree):
        tree.write("uv.lock", UV_LOCK + """
[[package]]
name = "aiohttp"
version = "3.14.0"
source = { registry = "https://pypi.org/simple" }
resolution-markers = ["python_full_version >= '3.14'"]
""")
        tree.answers["aiohttp", "3.13.5"] = AIOHTTP
        tree.answers["aiohttp", "3.14.0"] = []
        assert tree.run() == FOUND
        assert sorted(tree.asked) == [("aiohttp", "3.13.5"), ("aiohttp", "3.14.0")]

    @pytest.mark.parametrize("source", [
        '{ git = "https://example.invalid/fork.git?rev=1#abc" }',
        '{ registry = "https://pypi.example.invalid/simple" }',
        '{ url = "https://example.invalid/fork-1.0.whl" }',
        '{ editable = "../fork" }',
    ])
    def test_a_package_from_elsewhere_is_named_and_not_asked_about(self, tree, source, capsys):
        tree.write("uv.lock", UV_LOCK + f'\n[[package]]\nname = "fork"\nversion = "1.0"\nsource = {source}\n')
        assert tree.run() == CLEAN
        assert "fork 1.0" in capsys.readouterr().out
        assert tree.asked == [("aiohttp", "3.13.5")]

    def test_an_npm_package_from_elsewhere_is_named(self, tree, capsys):
        lock = _npm_lock()
        lock["packages"]["node_modules/@minot/ui"] = {
            "version": "0.11.0", "resolved": "https://gitlab.example.invalid/@minot/ui-0.11.0.tgz",
        }
        tree.write("web/package-lock.json", json.dumps(lock))
        tree.npm(_npm_report(total=2))
        assert tree.run() == CLEAN
        assert "@minot/ui 0.11.0" in capsys.readouterr().out

    def test_the_requirements_file(self, tree, script):
        tree.write("docker/browser/requirements.txt", (
            "# a comment==1.0\n\nPillow==13.0.0  # why\nflask[async] == 3.1.0 ; python_version > '3.8'\n"
            "ruamel.yaml==0.18.6 \\\n    --hash=sha256:00\n"
        ))
        pins, problems = script.read_requirements(tree.root / "docker/browser/requirements.txt")
        assert pins == [("pillow", "13.0.0"), ("flask", "3.1.0"), ("ruamel-yaml", "0.18.6")]
        assert problems == []

    @pytest.mark.parametrize("line", ["flask>=3", "flask", "flask==3.*", "-r more.txt", "flask @ https://x.invalid/f.whl"])
    def test_a_requirement_with_no_exact_version_is_not_checked(self, tree, line, capsys):
        tree.write("docker/browser/requirements.txt", f"aiohttp==3.13.5\n{line}\n")
        assert tree.run() == NOT_CHECKED
        assert line in capsys.readouterr().out

    @pytest.mark.parametrize("rel", ["uv.lock", "docker/browser/requirements.txt", "web/package-lock.json"])
    @pytest.mark.parametrize("text", [None, "", "{"])
    def test_a_lock_that_is_missing_or_unreadable_is_an_error(self, tree, rel, text, capsys):
        if text is None:
            (tree.root / rel).unlink()
        else:
            tree.write(rel, text)
        assert tree.run() == (NOT_CHECKED if (rel, text) == ("docker/browser/requirements.txt", "{") else ERROR)
        captured = capsys.readouterr()
        assert rel in captured.err + captured.out

    def test_every_lock_file_in_the_repository_is_covered(self, script):
        listed = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=False)
        if listed.returncode != 0:
            pytest.skip("not a git checkout")
        tracked = listed.stdout.splitlines()
        locks = {
            f for f in tracked
            if re.fullmatch(r"uv\.lock|package-lock\.json|npm-shrinkwrap\.json|requirements.*\.txt", Path(f).name)
        }
        assert locks == {*script.PYTHON_LOCKS, *script.NPM_LOCKS}


class TestWhatIsSent:
    def test_npm_runs_apart_from_the_users_settings(self, tree):
        tree.monkeypatch.setenv("NPM_CONFIG_OFFLINE", "true")
        tree.monkeypatch.setenv("NODE_ENV", "production")
        tree.monkeypatch.setenv("SOME_TOKEN", "planted-sentinel")
        tree.write("web/.npmrc", "offline=true\n")
        assert tree.run() == CLEAN
        log = (tree.root / "npm.log").read_text()
        argv = [line for line in log.splitlines() if line.startswith("argv ")]
        assert len(argv) == 3
        for line in argv:
            assert line.startswith("argv audit --package-lock-only --json ")
            assert "--registry=https://registry.npmjs.org/" in line
            assert "--offline=false" in line and "--user-agent=" in line
        assert "NPM_CONFIG_OFFLINE" not in log and "NODE_ENV" not in log and "planted-sentinel" not in log
        assert "HOME=" + str(Path.home()) + "\n" not in log
        assert ".npmrc" not in log

    @pytest.fixture
    def server(self):
        """Answers the requests in turn with `replies`, and keeps what came in."""
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.server.seen.append((self.path, dict(self.headers)))
                status, body = self.server.replies.pop(0)
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        httpd.seen, httpd.replies = [], []
        httpd.url = f"http://127.0.0.1:{httpd.server_port}/x"
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        yield httpd
        httpd.shutdown()
        thread.join()
        httpd.server_close()

    @pytest.fixture(autouse=True)
    def _no_waiting(self, script, monkeypatch):
        monkeypatch.setattr(script, "RETRY_WAIT_SECONDS", 0)

    def test_the_request_names_neither_the_project_nor_the_machine(self, script, server):
        server.replies = [(200, b'{"vulnerabilities": []}')]
        assert script.fetch_json(server.url) == {"vulnerabilities": []}
        _, headers = server.seen[0]
        assert set(headers) <= {"Host", "Accept", "Accept-Encoding", "Connection", "User-Agent"}
        assert headers["User-Agent"] == script.USER_AGENT
        assert "istota" not in script.USER_AGENT

    def test_a_server_error_is_tried_again(self, script, server):
        server.replies = [(503, b""), (200, b"{}")]
        assert script.fetch_json(server.url) == {}

    @pytest.mark.parametrize("replies", [
        [(503, b"")] * 3,
        [(200, b"<html>sign in to this network</html>")] * 3,
        [(404, b'{"message": "Not Found"}')],
    ])
    def test_no_answer_is_not_checked(self, script, server, replies):
        server.replies = list(replies)
        with pytest.raises(script.NotChecked):
            script.fetch_json(server.url)
        assert server.replies == []

    def test_a_refused_connection_is_not_checked(self, script, server):
        server.shutdown()
        server.server_close()
        with pytest.raises(script.NotChecked):
            script.fetch_json(server.url)


class TestReleaseSh:
    """`release.sh` run in a scratch repository with a stand-in for the check,
    up to the refusal, or past the check to the next one."""

    def _cut(self, tmp_path, status, *args):
        work = tmp_path / "work"
        (work / "scripts").mkdir(parents=True)
        shutil.copy(RELEASE_SH, work / "scripts" / "release.sh")
        (work / "scripts" / "check-advisories.py").write_text(
            f"import sys\nprint('the check ran')\nsys.exit({status})\n")
        (work / "CHANGELOG.md").write_text("# Changelog\n")  # no [Unreleased]: where a cut stops next
        env = {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp_path),
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        }
        for argv in (
            ["init", "-q", "-b", "main"], ["config", "user.name", "t"],
            ["config", "user.email", "t@example.invalid"], ["config", "gpg.format", "ssh"],
            ["config", "user.signingkey", "/nonexistent"], ["add", "-A"], ["commit", "-q", "-m", "start"],
        ):
            subprocess.run(["git", *argv], cwd=work, env=env, check=True, capture_output=True)
        result = subprocess.run(
            ["bash", "scripts/release.sh", "9.9.9", "--skip-catalog-check", *args],
            cwd=work, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 1
        return result

    @pytest.mark.parametrize("status, says", [
        (FOUND, "scripts/accepted-advisories.toml"),
        (NOT_CHECKED, "not checked"),
        (ERROR, "exit 1"),
    ])
    def test_it_stops_the_cut_and_names_the_way_through(self, tmp_path, status, says):
        result = self._cut(tmp_path, status)
        assert "the check ran" in result.stdout
        assert says in result.stderr and "--skip-advisory-check" in result.stderr
        assert "[Unreleased]" not in result.stderr

    def test_a_clean_check_lets_the_cut_go_on(self, tmp_path):
        result = self._cut(tmp_path, CLEAN)
        assert "the check ran" in result.stdout
        assert "no [Unreleased] section" in result.stderr

    def test_the_flag_skips_it(self, tmp_path):
        result = self._cut(tmp_path, FOUND, "--skip-advisory-check")
        assert "the check ran" not in result.stdout
        assert "no [Unreleased] section" in result.stderr


class TestTheWorkflow:
    @pytest.fixture(scope="class")
    def workflow(self):
        return yaml.safe_load((WORKFLOWS / "advisories.yml").read_text())

    def test_it_runs_weekly_and_by_hand(self, workflow):
        triggers = workflow[True]  # YAML 1.1 reads `on` as true
        assert set(triggers) == {"schedule", "workflow_dispatch"}
        (entry,) = triggers["schedule"]
        assert re.fullmatch(r"\d+ \d+ \* \* [0-6]", entry["cron"])

    def test_it_can_only_read(self, workflow):
        assert workflow["permissions"] == {"contents": "read"}
        assert not any("permissions" in job for job in workflow["jobs"].values())
        assert "secrets." not in (WORKFLOWS / "advisories.yml").read_text()

    def test_it_runs_the_script_and_keeps_its_exit_status(self, workflow):
        (job,) = workflow["jobs"].values()
        assert job["steps"][-1]["run"] == "python3 scripts/check-advisories.py"
        assert "continue-on-error" not in str(workflow)

    def test_its_actions_are_pinned_as_the_release_workflow_pins_them(self, workflow):
        def uses(path):
            return set(re.findall(r"uses: (\S+)", path.read_text()))
        assert uses(WORKFLOWS / "advisories.yml") <= uses(WORKFLOWS / "release.yml")
