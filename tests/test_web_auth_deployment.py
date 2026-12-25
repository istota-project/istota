"""Native login configuration and token-log contracts across deployments."""

import re
import tomllib
from pathlib import Path
from string import Template

import pytest
import yaml

from istota import db, doctor, user_profiles
from istota.webui import auth as web_auth
from istota.config import Config, WebConfig
from istota.setup_wizard import ContainerAnswers, render_container_config
from testbed import profiles
from testbed.stack import lean_config

REPO = Path(__file__).resolve().parent.parent
# Email sign-in is a typed code (ISSUE-574), so set-password and a secret link
# are the routes that carry a credential in their query string. A credential
# link's JSON calls carry its token too, and its POST a credential value, so
# they have an exact location of their own beside the signed-out prefix.
TOKEN_PATHS = ("/istota/auth/set-password", "/istota/secret", "/istota/public/api/credential-link")
# An upstream failure writes the request line to the error log (ISSUE-1024).
QUIET_ERROR_LOG = "error_log stderr crit;"
NGINX = ("docker/nginx/istota.conf.template",)
LAUNCHERS = ("docker/docker-compose.yml",)


@pytest.mark.parametrize("nc_url", ["", "http://nextcloud:80"])
@pytest.mark.parametrize("oauth", [False, True])
def test_the_container_config_without_oauth_still_signs_in(nc_url, oauth):
    """Email sign-in is always written when Nextcloud login cannot be: a
    config with no usable method would lock every user out."""
    answers = ContainerAnswers(
        user_id="alice", nextcloud_url=nc_url, session_secret="s" * 64,
        oauth_client_id="client" if oauth else "", oauth_client_secret="secret" if oauth else "",
    )
    written = tomllib.loads(render_container_config(answers, inline_credentials=True))
    expected = ["nextcloud", "email"] if (nc_url and oauth) else ["email"]
    assert written["web"]["auth"] == expected
    assert written["web"]["enabled"] is True
    assert len(written["web"]["session_secret_key"]) >= 32
    assert ("oauth2_client_id" in written["web"]) == bool(nc_url and oauth)


@pytest.mark.parametrize("profile", [p for p in profiles.ALL if p.shape == "lean"], ids=lambda p: p.name)
def test_lean_profiles_keep_nextcloud_auth(profile):
    written = lean_config(profile, {})
    assert written["web"]["auth"] == ["nextcloud"]
    config = Config(web=WebConfig(**{k: written["web"][k] for k in ("auth", "session_secret_key")}))
    assert all(r.status == doctor.SKIP for r in doctor.check_web_auth(config, False)[1:])


def nginx_render(path):
    text = (REPO / path).read_text()
    return Template(text).safe_substitute(DOMAIN="bot.example.com", WEB_PORT="8766", WEBHOOKS_PORT="8765", NGINX_CLIENT_MAX_BODY_SIZE="512m")


def assert_nginx_suppression(text):
    for path in TOKEN_PATHS:
        match = re.search(r"location\s+=\s+" + re.escape(path) + r"\s*\{([^}]+)\}", text)
        assert match, f"missing exact token location: {path}"
        block = match.group(1)
        assert "access_log off;" in block, f"token access logging enabled: {path}"
        assert QUIET_ERROR_LOG in block, f"token error logging enabled: {path}"
        assert "proxy_pass http://" in block
        for header in ("Host $forwarded_host", "X-Real-IP $remote_addr", "X-Forwarded-For $proxy_add_x_forwarded_for"):
            assert f"proxy_set_header {header};" in block
        # The compose nginx forwards the scheme its ingress mode set.
        assert "proxy_set_header X-Forwarded-Proto $forwarded_proto;" in block


@pytest.mark.parametrize("path", NGINX)
def test_nginx_token_logs_suppressed(path):
    assert_nginx_suppression(nginx_render(path))


@pytest.mark.parametrize("path", NGINX)
@pytest.mark.parametrize("token_path", TOKEN_PATHS)
def test_nginx_negative_control(path, token_path):
    text = nginx_render(path)
    assert_nginx_suppression(text)
    start = text.index("location = " + token_path)
    end = text.index("}", start)
    broken = text[:start] + text[start:end].replace("access_log off;", "access_log on;") + text[end:]
    with pytest.raises(AssertionError, match="token access logging enabled"):
        assert_nginx_suppression(broken)


# The calendar feed carries its bearer token in the path, and a signed-out
# page's JSON GET carries its link's token in the query, so every request line
# under these prefixes is a credential (sharing/feed_routes.py, webui/public_api.py).
TOKEN_PREFIXES = ("/istota/calendar/", "/istota/public/api/")


def assert_prefix_suppression(text):
    for prefix in TOKEN_PREFIXES:
        match = re.search(r"location\s+\^~\s+" + re.escape(prefix) + r"\s*\{([^}]+)\}", text)
        assert match, f"missing token prefix location: {prefix}"
        block = match.group(1)
        assert "access_log off;" in block, f"token access logging enabled: {prefix}"
        assert QUIET_ERROR_LOG in block, f"token error logging enabled: {prefix}"
        assert "proxy_pass http://$upstream_web;" in block
        assert "error_page" not in block, f"an internal redirect would log the token: {prefix}"


@pytest.mark.parametrize("path", NGINX)
def test_nginx_feed_token_logs_suppressed(path):
    text = nginx_render(path)
    assert_prefix_suppression(text)
    # nginx picks the prefix location for a feed URL, not /istota/'s.
    assert "access_log off;" in nginx_location_for(text, "/istota/calendar/" + "A" * 43 + ".ics")
    broken = text.replace("location ^~ /istota/calendar/ {\n    access_log off;",
                          "location ^~ /istota/calendar/ {\n    access_log on;")
    assert broken != text
    with pytest.raises(AssertionError, match="token access logging enabled"):
        assert_prefix_suppression(broken)


def nginx_location_for(text, path):
    """The body of the location nginx picks for ``path``: exact, else longest prefix."""
    exact, prefixes = {}, {}
    # `^~` is a prefix that also stops the regex search; none of ours compete with one.
    for match in re.finditer(r"^location\s+(=\s+|\^~\s+)?(\S+)\s*\{(.*?)^\}", text, re.M | re.S):
        is_exact = (match.group(1) or "").startswith("=")
        (exact if is_exact else prefixes)[match.group(2)] = match.group(3)
    if path in exact:
        return exact[path]
    best = max((p for p in prefixes if path.startswith(p)), key=len, default=None)
    return prefixes.get(best)


# Overland's location ingest token rides in the query on every ping; a
# trailing slash must not fall back to the logged /webhooks/ prefix.
LOCATION_INGEST = ("/webhooks/location", "/webhooks/location/")


def assert_location_ingest_suppression(text):
    for path in LOCATION_INGEST:
        block = nginx_location_for(text, path)
        assert block is not None, f"no location for {path}"
        assert "access_log off;" in block, f"token access logging enabled: {path}"
        assert QUIET_ERROR_LOG in block, f"token error logging enabled: {path}"
        assert "proxy_pass http://$upstream_webhooks;" in block


@pytest.mark.parametrize("path", NGINX)
def test_nginx_location_ingest_logs_suppressed(path):
    text = nginx_render(path)
    assert_location_ingest_suppression(text)
    # The rest of /webhooks/ keeps its access log.
    assert "access_log off;" not in nginx_location_for(text, "/webhooks/twilio")
    for line in ("access_log off;", QUIET_ERROR_LOG):
        start = text.index("location ^~ /webhooks/location {")
        end = text.index("}", start)
        broken = text[:start] + text[start:end].replace(line, "") + text[end:]
        with pytest.raises(AssertionError, match="logging enabled"):
            assert_location_ingest_suppression(broken)


def test_the_direct_http_redirect_logs_no_request_line():
    """The port-80 server in `direct` redirects every path, credential paths
    included, so a hand-typed http:// link would log its token."""
    text = (REPO / "docker/nginx/direct-http.conf").read_text()
    redirect = re.search(r"location / \{([^}]*)\}", text)
    assert redirect and "return 301" in redirect.group(1)
    assert "access_log off;" in redirect.group(1)


def nginx_size(value):
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
    return int(value[:-1]) * units[value[-1].lower()] if value[-1].isalpha() else int(value)


def test_nginx_caps_every_sign_in_form_just_above_the_app():
    """ISSUE-777: the forms read with no session get a small proxy limit.

    The paths come from the app's own router, so a new POST on it lands in
    this check. The proxy's limit stays above the app's, so the app's page
    answers a body between the two, and within a small multiple of it.
    """
    pytest.importorskip("fastapi")
    from istota.webui import app as web_app

    from istota.webui import mobile_routes, public_api

    routers = (web_app.auth_router, web_app.public_router)
    posts = sorted(route.path for router in routers for route in router.routes if "POST" in route.methods)
    # Signing out reads no body.
    posts.remove("/istota/logout")
    # Every sign-in posts JSON on the signed-out prefix, whose location keeps
    # no access log: set-password's body carries its link's token, the Mac
    # app's its login code. The iOS app's approval is posted there too.
    assert {"/istota/public/api/sign-in", "/istota/public/api/sign-in-code/request",
            "/istota/public/api/sign-in-code", "/istota/public/api/reset",
            "/istota/public/api/set-password", "/istota/public/api/local-sign-in",
            "/istota/public/api/mobile-approve"} <= set(posts)
    assert not {"/istota/login/email", "/istota/auth/reset", "/istota/auth/sign-in-code",
                "/istota/auth/sign-in-code/request", "/istota/auth/set-password",
                "/istota/auth/local", "/istota/auth/mobile/authorize/{request_id}"} & set(posts)
    # What still posts under /istota/auth/ is the iOS app's own handoff, read
    # at its 4 KiB (`read_handoff_fields`), which nginx's location is held to.
    handoff = {path for path in posts if path.startswith("/istota/auth/")}
    assert handoff == {"/istota/auth/mobile/requests", "/istota/auth/mobile/pair",
                       "/istota/auth/mobile/exchange"}
    assert "/istota/public/api/draft-review" in posts
    assert "/istota/public/api/job-approval" in posts
    assert "/istota/public/api/credential-link" in posts and "/istota/public/api/google-link" in posts
    # A secret link's address is a document only; every link posts JSON.
    assert "/istota/secret" not in posts
    text = nginx_render(NGINX[0])
    # A credential link's JSON carries a credential value at the store's cap.
    limits = {"/istota/public/api/credential-link": web_app._SECRET_FORM_BODY_LIMIT}
    for path in posts:
        if path.startswith(public_api.PREFIX):
            limits.setdefault(path, public_api.BODY_LIMIT)
    for path in handoff:
        limits[path] = mobile_routes.HANDOFF_BODY_LIMIT
    for path in posts:
        limit = limits[path]
        block = nginx_location_for(text, path)
        assert block is not None, f"no location for {path}"
        found = re.search(r"client_max_body_size\s+(\S+);", block)
        assert found, f"{path} falls back to the upload cap"
        assert limit < nginx_size(found.group(1)) <= 4 * limit, path


def launcher_command(path):
    text = (REPO / path).read_text()
    return yaml.safe_load(text)["services"]["web"]["entrypoint"][-1].split("/app/.venv/bin/uvicorn", 1)[1]


def assert_launcher_suppression(command):
    assert "--no-access-log" in command.split(), "uvicorn token access logging enabled"


@pytest.mark.parametrize("path", LAUNCHERS)
def test_uvicorn_token_logs_suppressed(path):
    command = launcher_command(path)
    assert_launcher_suppression(command)
    with pytest.raises(AssertionError, match="uvicorn token access logging enabled"):
        assert_launcher_suppression(command.replace("--no-access-log", ""))


@pytest.fixture
def auth_config(tmp_path, monkeypatch):
    monkeypatch.delenv("ISTOTA_WEB_AUTH", raising=False)
    monkeypatch.delenv("ISTOTA_WEB_SESSION_SECRET_KEY", raising=False)
    monkeypatch.delenv("ISTOTA_WEB_ALLOW_INSECURE_SESSION", raising=False)
    config = Config(db_path=tmp_path / "auth.db", web=WebConfig(auth="email", session_secret_key="test-session-secret"))
    config.site.hostname = "bot.example.com"
    config.web.trusted_proxy_hops = 1
    config.email.enabled = True
    config.admin_users = {"alice"}
    db.init_db(config.db_path)
    user_profiles.ensure_profile(config.db_path, "alice")
    web_auth.upsert_identity(config.db_path, "alice", "alice@example.com")
    return config


def results(config):
    return {r.name.removeprefix("web.auth."): r for r in doctor.check_web_auth(config, False)}


def test_doctor_healthy_passwordless_and_registry(auth_config):
    found = results(auth_config)
    assert set(found) == {"methods", "site_hostname", "mail", "identities", "admins", "proxy_ip", "session_secret"}
    assert all(r.status == doctor.OK and r.scope == doctor.DEPLOYMENT for r in found.values())
    assert doctor.CHECK_SCOPES["web.auth"] == doctor.DEPLOYMENT
    assert ("web.auth", doctor.check_web_auth) in doctor.CHECKS
    assert "config/default" in found["methods"].detail


def test_doctor_missing_login_requirements(auth_config):
    auth_config.site.hostname = ""
    auth_config.web.session_secret_key = ""
    auth_config.email.enabled = False
    found = results(auth_config)
    assert found["site_hostname"].status == doctor.FAIL
    assert found["session_secret"].status == doctor.FAIL
    assert found["mail"].status == doctor.WARN
    assert "1" in found["mail"].detail
    assert found["identities"].status == doctor.WARN


def test_doctor_profile_identity_counts_and_admins(auth_config):
    user_profiles.ensure_profile(auth_config.db_path, "bob")
    web_auth.upsert_identity(auth_config.db_path, "orphan", "orphan@example.com", create_profile=True)
    with db.get_db(auth_config.db_path) as conn:
        conn.execute("DELETE FROM user_profiles WHERE user_id = ?", ("orphan",))
    auth_config.admin_users = set()
    found = results(auth_config)
    assert found["identities"].status == doctor.WARN
    assert "1 without" in found["identities"].detail
    assert "1 orphan" in found["identities"].detail
    assert found["admins"].status == doctor.FAIL


def test_doctor_method_source_proxy_and_secret_override(auth_config, monkeypatch):
    monkeypatch.setenv("ISTOTA_WEB_AUTH", "email")
    monkeypatch.setenv("ISTOTA_WEB_SESSION_SECRET_KEY", "override-session-secret")
    auth_config.web.session_secret_key = ""
    auth_config.web.trusted_proxy_hops = 0
    found = results(auth_config)
    assert "ISTOTA_WEB_AUTH" in found["methods"].detail
    assert found["proxy_ip"].status == doctor.WARN
    assert found["session_secret"].status == doctor.OK
    assert "override-session-secret" not in repr(found)


def test_doctor_empty_methods_and_database_failure(auth_config):
    auth_config.web.auth = []
    assert results(auth_config)["methods"].status == doctor.FAIL
    auth_config.web.auth = ["email"]
    auth_config.db_path = auth_config.db_path.parent / "missing" / "auth.db"
    found = results(auth_config)
    assert found["identities"].status == doctor.FAIL
    assert found["admins"].status == doctor.FAIL


def test_doctor_on_a_missing_database_creates_none(auth_config):
    """#1264: the read reported FAIL, but only after opening the path created
    an empty database where its folder existed."""
    missing = auth_config.db_path.parent / "absent.db"
    auth_config.db_path = missing
    found = results(auth_config)
    assert found["identities"].status == doctor.FAIL
    assert not missing.exists()
