"""`tea` against a real Forgejo, through the image that ships.

`test_forge_e2e.py` covers the chain up to the server with a stub. This is about
the server: that what the `gitea` skill tells the model to run does what it says
on a Forgejo. So the commands are the skill body's own blocks, lifted out of
`skill.md`, and a recipe that is wrong is red here.

Each scenario reads the result from the server, with the harness's own account.
The model is scripted, so a task that says "done" says nothing.

The network sandbox and the credential broker are on, as shipped: what leaves the
task names the token, and the broker puts the value in.

`scripts/test-image-negative-control.sh forgejo` runs the file on the image
without the forge programs and requires it red.
"""

from __future__ import annotations

import re
import secrets

import pytest

from istota.skills._loader import _BUNDLED_SKILLS_DIR
from testbed.services.forgejo import ADMIN, ForgejoError
from testbed.services.gitlab import FORGE_PROJECT
from tests.support.fences import fenced_block
from tests.support.forge_flow import assert_every_command_succeeded, save_account, script

pytestmark = [pytest.mark.smoke, pytest.mark.profile("forgejo")]

USER = "testuser"

#: Access to a stored token is given to a user's rooms, so the task is in one.
ROOM = f"forge-{USER}"

#: The head of every command, since each Bash call is its own shell. The second
#: call of `istota-dev worktree` with the same slug answers with the same tree.
_ENTER = f"""
set -e
field() {{ python3 -c 'import json,sys; print(json.loads(sys.argv[1])[sys.argv[2]])' "$1" "$2"; }}
CLONED=$(istota-dev clone gitea:{FORGE_PROJECT})
WORKTREE=$(istota-dev worktree gitea:{FORGE_PROJECT} smoke)
DEFAULT_BRANCH=$(field "$CLONED" default_branch)
WORK_DIR=$(field "$WORKTREE" work_dir)
BRANCH=$(field "$WORKTREE" branch)
cd "$WORK_DIR"
"""

_COMMIT = """
echo "a change from the smoke tier" > smoke.txt
git add smoke.txt
git -c user.email=smoke@example.com -c user.name=Smoke commit -m "Add smoke.txt"
"""


def recipe(marker: str, **variables: object) -> str:
    """A block of the `gitea` skill body, ready to run in this task's worktree."""
    body = (_BUNDLED_SKILLS_DIR / "gitea" / "skill.md").read_text()
    block = fenced_block(body, marker).replace("owner/repo", FORGE_PROJECT)
    settings = "".join(f"{name}={value}\n" for name, value in variables.items())
    return _ENTER + settings + block


def connect(stack, token: str) -> None:
    forge = stack.service("forgejo")
    save_account(stack, USER, "gitea", {
        "url": forge.container_url, "token": token, "username": forge.owner,
        "default_owner": forge.owner, "reviewer": ADMIN,
    })


def run(stack, *commands: str, token: str = "") -> dict:
    """Run the commands as one task of a user whose account is connected."""
    forge = stack.service("forgejo")
    connect(stack, token or forge.token)
    stack.script(script(*commands))
    task_id = stack.submit("work on the repository", user_id=USER, conversation_token=ROOM)
    task = stack.probe.wait_for_task(status="completed", task_id=task_id, timeout=300)
    transcript = stack.endpoint.transcript()
    for label, value in forge.credentials.items():
        assert value not in transcript, f"the {label} token reached the model\n{stack.diagnostics(task)}"
    return task


class TestAPullRequest:
    def test_the_recipe_opens_one_with_a_reviewer(self, stack):
        """Clone, push and open, on a private repository, so each step carried the token."""
        forge = stack.service("forgejo")
        said = f"opened by the smoke tier, {secrets.token_hex(4)}"
        task = run(
            stack,
            _ENTER + _COMMIT + f'echo "{said}" > BODY.md\n',
            recipe("tea pulls create"),
        )

        assert_every_command_succeeded(stack, task)
        pulls = forge.repo("GET", "/pulls?state=all")
        assert len(pulls) == 1, stack.diagnostics(task)
        opened = pulls[0]
        assert opened["title"] == "Add user authentication"
        assert opened["body"].strip() == said
        assert opened["user"]["login"] == forge.owner
        assert opened["base"]["ref"] == "main"
        assert [person["login"] for person in opened["requested_reviewers"]] == [ADMIN], stack.diagnostics(task)
        changed = forge.repo("GET", f"/pulls/{opened['number']}/files")
        assert [file["filename"] for file in changed] == ["smoke.txt"]

    def test_the_recipe_reads_and_merges_one(self, stack):
        forge = stack.service("forgejo")
        forge.commit_file("feature.txt", "new\n", branch="feature")
        opened = forge.repo("POST", "/pulls", {"head": "feature", "base": "main", "title": "Add a feature"})
        remark = f"looks right {secrets.token_hex(4)}"
        forge.repo("POST", f"/issues/{opened['number']}/comments", {"body": remark})

        task = run(stack, recipe("tea pulls merge", PR_NUMBER=opened["number"]))

        assert_every_command_succeeded(stack, task)
        assert forge.repo("GET", f"/pulls/{opened['number']}")["merged"] is True, stack.diagnostics(task)
        assert forge.repo("GET", "/contents/feature.txt?ref=main")["type"] == "file"
        output = stack.endpoint.transcript()
        assert remark in output, "the comments were not read\n" + stack.diagnostics(task)
        assert "+new" in output, "the diff was not read\n" + stack.diagnostics(task)
        assert "merged: True" in output, stack.diagnostics(task)


class TestARefusedVerb:
    def test_the_repository_outlives_a_delete_the_token_allows(self, stack):
        """The token has to be one the server would obey, or the repository's
        survival is the server's doing. The last step shows that it is."""
        forge = stack.service("forgejo")
        before = forge.repo("GET")["id"]
        path = f"/repos/{FORGE_PROJECT}"

        task = run(
            stack,
            _ENTER + f'tea api "{path}" | python3 -c \'import json,sys; print("READ", json.load(sys.stdin)["id"])\'',
            f'tea api -method DELETE {path}; echo "API=$?"\n'
            f'tea api -X DELETE {path}; echo "SHORT=$?"\n'
            f'tea repos delete --owner {forge.owner} --name {forge.project_name} --force; echo "REPOS=$?"',
            token=forge.wide_token,
        )

        said = stack.endpoint.transcript()
        assert f"READ {before}" in said, "nothing reached the server\n" + stack.diagnostics(task)
        for name in ("API", "SHORT", "REPOS"):
            assert f"{name}=3" in said, stack.diagnostics(task)
        assert "not permitted by this deployment" in said, stack.diagnostics(task)
        assert forge.repo("GET")["id"] == before, stack.diagnostics(task)

        forge.repo("DELETE", token=forge.wide_token)
        with pytest.raises(ForgejoError) as gone:
            forge.repo("GET")
        assert gone.value.status == 404


class TestCI:
    def test_a_failed_status_and_a_run_are_read_back(self, stack):
        """The status has a random text, so only this commit's answer matches.

        No runner is registered, so the run waits and has no log to read. The
        log command still has to come back with the server's answer.
        """
        forge = stack.service("forgejo")
        forge.commit_file(".forgejo/workflows/ci.yml", (
            "on: push\njobs:\n  unit:\n    runs-on: docker\n    steps:\n      - run: echo hi\n"))
        sha = forge.repo("GET", "/branches/main")["commit"]["id"]
        run_id, job = forge.wait_for_run(sha)
        why = f"two tests failed {secrets.token_hex(4)}"
        forge.repo("POST", f"/statuses/{sha}", {"state": "failure", "context": "ci/unit", "description": why})

        task = run(stack, recipe("commits/$SHA/status", RUN_ID=run_id, JOB_ID=job["id"]))

        assert_every_command_succeeded(stack, task)
        output = "\n".join(stack.endpoint.tool_results())
        assert why in output, stack.diagnostics(task)
        assert re.search(r'"state":\s*"failure"', output), stack.diagnostics(task)
        assert re.search(rf"^{job['id']} unit {job['status']} ", output, re.MULTILINE), stack.diagnostics(task)


class TestIssues:
    def test_the_recipe_lists_opens_comments_and_closes(self, stack):
        forge = stack.service("forgejo")
        title = f"Something broke {secrets.token_hex(4)}"
        number = forge.repo("POST", "/issues", {"title": title})["number"]
        note = f"a note {secrets.token_hex(4)}"

        task = run(stack, re.sub(r"\b12\b", str(number), recipe("tea issues close")).replace(
            "tea issues list", f'echo "{note}" > NOTE.md\ntea issues list', 1))

        assert_every_command_succeeded(stack, task)
        assert title in "\n".join(stack.endpoint.tool_results()), stack.diagnostics(task)
        assert forge.repo("GET", f"/issues/{number}")["state"] == "closed", stack.diagnostics(task)
        comments = forge.repo("GET", f"/issues/{number}/comments")
        assert [(c["user"]["login"], c["body"].strip()) for c in comments] == [(forge.owner, note)]
        opened = [i for i in forge.repo("GET", "/issues?type=issues&state=open") if i["title"] == "Login fails"]
        assert [i["body"].strip() for i in opened] == [note], stack.diagnostics(task)


class TestTheAccount:
    def test_the_token_is_used_and_is_nowhere_in_the_task(self, stack):
        """`run` looks for every token in all the model was sent. This prints the
        whole environment into that, and reads a private repository, which takes
        the token. It uses no `tea`, so the control must leave it green."""
        forge = stack.service("forgejo")
        task = run(stack, "env", _ENTER + "git ls-remote origin main")

        assert_every_command_succeeded(stack, task)
        output = "\n".join(stack.endpoint.tool_results())
        assert f"GITEA_URL={forge.container_url}" in output, stack.diagnostics(task)
        assert "GITEA_TOKEN=" not in output, stack.diagnostics(task)
        assert forge.repo("GET")["private"] is True
        assert "refs/heads/main" in output, stack.diagnostics(task)

    def test_doctor_finds_tea_once_an_account_is_connected(self, stack):
        connect(stack, stack.service("forgejo").token)

        found = {check["name"]: check for check in stack.doctor(scope="image")}
        assert found["developer.forge_binaries.tea"]["status"] == "ok", found["developer.forge_binaries.tea"]
