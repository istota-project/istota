"""The sidecar's Baileys pin against the npm registry (#1010).

The registry parser, the "newer on the pinned line" rule and the
`whatsapp.baileys_release` doctor check. The bump script's refusals are in
tests/test_bump_baileys_script.py; that the daemon image carries the pin the
check reads is the image tier's (`tests/image/test_istota_image.py`).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from istota.transport.whatsapp import baileys_release

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _registry(times: dict[str, str], *, deprecated=(), unpublished=()) -> dict:
    """The registry document's shape, cut down to the fields read."""
    versions = {
        version: {"name": "@whiskeysockets/baileys", "version": version}
        for version in times if version not in unpublished
    }
    for version in deprecated:
        versions[version]["deprecated"] = "do not use"
    return {
        "name": "@whiskeysockets/baileys",
        "dist-tags": {"latest": "7.0.0", "legacy": "6.7.24"},
        "versions": versions,
        "time": {"created": "2023-01-01T00:00:00.000Z", "modified": "2026-12-01T12:49:18.720Z", **times},
    }


# The real listing's awkward parts, as it stood on 2026-12-01: 6.17.16 outranks
# every 6.7.x, the release candidates switch from `rc.9` to `rc10`, and 6.7.24
# was published after the 7.0 candidates began.
REGISTRY = _registry({
    "6.7.18": "2025-06-01T00:00:00.000Z",
    "6.17.16": "2024-12-01T00:00:00.000Z",
    "6.7.24": "2026-10-01T00:00:00.000Z",
    "7.0.0-rc.9": "2025-11-21T15:40:48.782Z",
    "7.0.0-rc10": "2026-05-06T16:08:20.631Z",
    "7.0.0-rc13": "2026-05-21T19:48:56.965Z",
    "7.0.0-rc14": "2026-07-29T01:14:01.606Z",
    "7.0.0": "2026-12-01T12:49:18.720Z",
})


def _releases(document=REGISTRY):
    return baileys_release.parse_registry(json.dumps(document).encode())


class TestVersions:
    @pytest.mark.parametrize("older,newer", [
        ("7.0.0-rc.9", "7.0.0-rc10"),
        ("7.0.0-rc13", "7.0.0-rc14"),
        ("7.0.0-rc14", "7.0.0"),
        ("7.0.0-rc.2", "7.0.0-rc.10"),
        ("6.7.24", "6.17.16"),
        ("7.0.0", "7.0.1"),
        ("7.0.0-rc", "7.0.0-rc.1"),
    ])
    def test_semver_order(self, older, newer):
        """npm's order: a final release above its candidates, numeric
        identifiers compared as numbers, a longer prerelease above its prefix."""
        assert baileys_release.version_key(older) < baileys_release.version_key(newer)

    @pytest.mark.parametrize("text", ["", "7", "7.0", "^7.0.0", "~7.0.0", "7.0.x", "latest", "v7.0.0", None])
    def test_anything_but_an_exact_version_is_none(self, text):
        assert baileys_release.version_key(text) is None


class TestTheRegistry:
    def test_versions_and_their_publish_times_are_read(self):
        releases = {r.text: r.published for r in _releases()}
        assert releases["7.0.0"] == datetime(2026, 12, 1, 12, 49, 18, 720000, tzinfo=timezone.utc)
        assert "created" not in releases and "modified" not in releases

    def test_an_unpublished_version_is_not_a_release(self):
        """`time` keeps an entry for a version npm has since removed."""
        document = _registry({"7.0.0-rc14": "2026-07-29T00:00:00Z", "7.0.0": "2026-12-01T00:00:00Z"},
                             unpublished=("7.0.0",))
        assert [r.text for r in _releases(document)] == ["7.0.0-rc14"]

    def test_a_deprecated_version_is_not_a_release(self):
        document = _registry({"7.0.0-rc14": "2026-07-29T00:00:00Z", "7.0.0": "2026-12-01T00:00:00Z"},
                             deprecated=("7.0.0",))
        assert [r.text for r in _releases(document)] == ["7.0.0-rc14"]

    @pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'{"versions": {}}',
                                      b'{"versions": {"7.0.0": {}}, "time": {}}',
                                      b'{"versions": "x", "time": {"7.0.0": "2026-12-01T00:00:00Z"}}'])
    def test_an_unreadable_document_raises(self, body):
        with pytest.raises(baileys_release.RegistryUnavailable):
            baileys_release.parse_registry(body)

    def test_it_asks_the_registry_with_no_credential(self, monkeypatch):
        seen = []

        def get(url, headers, timeout, **kwargs):
            seen.append((url, dict(headers), kwargs.get("max_body")))
            return 200, json.dumps(REGISTRY).encode(), {}

        monkeypatch.setattr(baileys_release.fixed_get, "get", get)
        assert baileys_release.fetch_releases()
        url, headers, max_body = seen[0]
        assert url == "https://registry.npmjs.org/@whiskeysockets%2fbaileys"
        assert set(headers) == {"Accept"}
        # The full document is ~250 KB and grows with every release; a cut
        # body is unparseable, so the cap is well above the default.
        assert max_body >= 8 << 20

    @pytest.mark.parametrize("status", [404, 503, 301])
    def test_a_refusal_is_unavailable(self, monkeypatch, status):
        monkeypatch.setattr(baileys_release.fixed_get, "get", lambda *a, **k: (status, b"", {}))
        with pytest.raises(baileys_release.RegistryUnavailable, match=str(status)):
            baileys_release.fetch_releases()

    def test_a_transport_failure_is_unavailable_and_named_by_class(self, monkeypatch):
        def get(*a, **k):
            raise OSError("secret-bearing message")

        monkeypatch.setattr(baileys_release.fixed_get, "get", get)
        with pytest.raises(baileys_release.RegistryUnavailable) as raised:
            baileys_release.fetch_releases()
        assert str(raised.value) == "OSError"


class TestNewerOnTheLine:
    def test_a_candidate_pin_sees_the_final_release(self):
        newest, since = baileys_release.newer_on_line("7.0.0-rc14", _releases())
        assert newest.text == "7.0.0"
        assert since == datetime(2026, 12, 1, 12, 49, 18, 720000, tzinfo=timezone.utc)

    def test_the_6x_line_never_counts_as_newer(self):
        """6.17.16 outranks 6.7.x by semver and is seventeen months older;
        6.7.24 is newer by date. Neither is on the pinned line."""
        newest, since = baileys_release.newer_on_line("7.0.0-rc.9", _releases(_registry({
            "6.17.16": "2024-12-01T00:00:00Z", "6.7.24": "2026-10-01T00:00:00Z",
            "7.0.0-rc.9": "2025-11-21T00:00:00Z"})))
        assert (newest, since) == (None, None)

    def test_behind_since_the_oldest_newer_release(self):
        """Measured from the first release that would have changed the pin,
        as `browser.chrome_version` does."""
        newest, since = baileys_release.newer_on_line("7.0.0-rc.9", _releases())
        assert newest.text == "7.0.0"
        assert since == datetime(2026, 5, 6, 16, 8, 20, 631000, tzinfo=timezone.utc)

    def test_the_newest_release_trails_nothing(self):
        assert baileys_release.newer_on_line("7.0.0", _releases()) == (None, None)

    def test_a_final_pin_ignores_later_candidates(self):
        """Release candidates count only while the pin is one."""
        document = _registry({"7.0.0": "2026-12-01T00:00:00Z", "7.1.0-rc.1": "2026-12-10T00:00:00Z"})
        assert baileys_release.newer_on_line("7.0.0", _releases(document)) == (None, None)
        document = _registry({"7.0.0": "2026-12-01T00:00:00Z", "7.0.1": "2026-12-10T00:00:00Z"})
        assert baileys_release.newer_on_line("7.0.0", _releases(document))[0].text == "7.0.1"

    def test_a_backport_published_later_is_not_newer(self):
        document = _registry({"7.1.0": "2026-12-01T00:00:00Z", "7.0.5": "2026-12-10T00:00:00Z"})
        assert baileys_release.newer_on_line("7.1.0", _releases(document)) == (None, None)


class TestTheDoctorCheck:
    def _run(self, monkeypatch, tmp_path, *, pinned="7.0.0-rc14", registry=REGISTRY,
             provider="baileys", enabled=True, probe=True):
        from istota import doctor
        from istota.config import Config
        from istota.transport.whatsapp import baileys_bridge

        fetched = []

        def fetch(timeout=10.0):
            fetched.append(True)
            if registry is None:
                raise baileys_release.RegistryUnavailable("ConnectError")
            return baileys_release.parse_registry(json.dumps(registry).encode())

        monkeypatch.setattr(baileys_release, "fetch_releases", fetch)
        monkeypatch.setattr(baileys_bridge, "shipped_library_version", lambda: pinned)
        monkeypatch.setattr(doctor, "_utcnow", lambda: NOW)
        config = Config()
        config.whatsapp.enabled = enabled
        config.whatsapp.provider = provider
        result = doctor.check_whatsapp_baileys_release(config, probe)
        return result, fetched

    def test_a_newer_release_out_past_the_wait_warns_naming_the_script(self, monkeypatch, tmp_path):
        from istota import doctor

        result, _ = self._run(monkeypatch, tmp_path, pinned="7.0.0-rc.9")
        assert result.status == doctor.WARN
        assert "7.0.0-rc.9" in result.detail and "behind 7.0.0;" in result.detail
        assert "scripts/bump-baileys.sh 7.0.0" in result.remedy
        assert "istota-stack update" in result.remedy
        assert result.scope == doctor.DEPLOYMENT

    def test_a_newer_release_within_the_wait_is_ok_and_names_both(self, monkeypatch, tmp_path):
        """7.0.0 came out on the 1st; at noon on the 20th that is 18 whole days. Within the
        wait it reads OK, with both versions in the detail."""
        from istota import doctor

        monkeypatch.setattr(doctor, "BAILEYS_TRAIL_WARN_DAYS", 30)
        result, _ = self._run(monkeypatch, tmp_path)
        assert result.status == doctor.OK
        assert "7.0.0-rc14" in result.detail and "behind 7.0.0;" in result.detail
        assert "18 days" in result.detail

    def test_past_the_default_wait_warns(self, monkeypatch, tmp_path):
        from istota import doctor

        assert 7 <= doctor.BAILEYS_TRAIL_WARN_DAYS < 18
        assert self._run(monkeypatch, tmp_path)[0].status == doctor.WARN

    def test_the_newest_release_is_ok(self, monkeypatch, tmp_path):
        from istota import doctor

        result, _ = self._run(monkeypatch, tmp_path, pinned="7.0.0")
        assert result.status == doctor.OK
        assert "7.0.0" in result.detail

    def test_an_unreachable_registry_is_ok_naming_the_pin(self, monkeypatch, tmp_path):
        from istota import doctor

        result, _ = self._run(monkeypatch, tmp_path, registry=None)
        assert result.status == doctor.OK
        assert "7.0.0-rc14" in result.detail
        assert "could not be read" in result.detail and "ConnectError" in result.detail

    def test_a_pin_that_is_not_an_exact_version_warns_without_a_request(self, monkeypatch, tmp_path):
        """Nothing can be compared, so it must not read as the newest release."""
        from istota import doctor

        result, fetched = self._run(monkeypatch, tmp_path, pinned="^7.0.0")
        assert result.status == doctor.WARN
        assert "not an exact version" in result.detail
        assert fetched == []

    def test_no_pin_to_read_skips_without_a_request(self, monkeypatch, tmp_path):
        from istota import doctor

        result, fetched = self._run(monkeypatch, tmp_path, pinned="")
        assert result.status == doctor.SKIP
        assert fetched == []

    @pytest.mark.parametrize("kwargs", [{"enabled": False}, {"provider": "whatsapp_cloud"}, {"probe": False}])
    def test_outside_baileys_and_unprobed_skip_without_a_request(self, monkeypatch, tmp_path, kwargs):
        from istota import doctor

        result, fetched = self._run(monkeypatch, tmp_path, **kwargs)
        assert result.status == doctor.SKIP
        assert result.scope == doctor.DEPLOYMENT
        assert fetched == []

    def test_it_is_registered_for_deployments(self):
        from istota import doctor

        assert "whatsapp.baileys_release" in [check[0] for check in doctor.CHECKS]
        assert doctor.CHECK_SCOPES["whatsapp.baileys_release"] == doctor.DEPLOYMENT
        assert "whatsapp.baileys_release" not in doctor.DEEP_CHECKS
