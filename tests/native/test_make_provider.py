"""The provider factory: `make_provider(spec)` over a `ProviderSpec`.

What an endpoint accepts comes from the provider's kind (`KIND_DEFAULTS`) and
its explicit settings, never from a base-URL substring.
"""

import http.server
import threading

import pytest

from istota.llm import make_provider
from istota.llm.anthropic_messages import ANTHROPIC_VERSION, AnthropicMessagesProvider
from istota.llm.openai_compat import OpenAICompatibleProvider
from istota.llm.providers import InferenceKey, ProviderSpec, resolve_compat
from istota.llm.types import TextContent, UserMessage

from ._fake_http import FakeClient, FakeStreamResponse


def _spec(kind="openai_compat", base_url="https://x.example/v1", key="k", headers=None, **settings):
    return ProviderSpec(
        id="p",
        kind=kind,
        base_url=base_url,
        inference_key=InferenceKey(key),
        extra_headers=headers or {},
        compat=resolve_compat(kind, base_url, settings),
    )


def test_a_spec_builds_the_openai_compatible_provider():
    assert isinstance(make_provider(_spec()), OpenAICompatibleProvider)


class TestTheKindPicksTheWireApi:
    """The anthropic kind speaks the Messages API, every other kind the
    OpenAI-compatible one. The host plays no part."""

    async def test_an_anthropic_spec_posts_to_v1_messages(self):
        provider = make_provider(_spec("anthropic", "https://api.anthropic.com", key="sk-ant-x"))
        assert isinstance(provider, AnthropicMessagesProvider)
        assert provider.wire_api == "messages"
        assert str(provider._client.base_url).rstrip("/") == "https://api.anthropic.com/v1"
        assert provider._client.headers["x-api-key"] == "sk-ant-x"
        assert provider._client.headers["anthropic-version"] == ANTHROPIC_VERSION
        assert "authorization" not in provider._client.headers
        await provider.aclose()

        provider._client = FakeClient(FakeStreamResponse(500, body=b"{}"))
        _ = [
            e async for e in provider.stream(
                "", [UserMessage(content=[TextContent(text="hi")])], [], model="claude-x"
            )
        ]
        assert provider._client.paths == ["/messages"]

    @pytest.mark.parametrize(
        "kind, base_url",
        [
            ("openrouter", "https://openrouter.ai/api/v1"),
            ("openai_compat", "http://localhost:11434/v1"),
            # The way back to Anthropic's OpenAI-compatible endpoint.
            ("openai_compat", "https://api.anthropic.com/v1"),
        ],
    )
    def test_every_other_kind_keeps_the_compat_provider(self, kind, base_url):
        provider = make_provider(_spec(kind, base_url))
        assert isinstance(provider, OpenAICompatibleProvider)
        assert provider.wire_api == "chat_completions"

    def test_the_providers_settings_reach_the_messages_provider(self):
        spec = _spec(
            "anthropic", "https://api.anthropic.com",
            prompt_cache_ttl="1h", reasoning_replay="off", strict_tool_schemas="on",
            reasoning_effort=False,
        )
        provider = make_provider(spec)
        assert isinstance(provider, AnthropicMessagesProvider)
        assert provider.prompt_caching is True
        assert provider.prompt_cache_ttl == "1h"
        assert provider.reasoning_replay == "off"
        assert provider.strict_tool_schemas == "on"
        assert provider._reasoning_effort is False

    def test_an_operator_header_reaches_the_messages_provider(self):
        spec = _spec(
            "anthropic", "https://gateway.example",
            headers={"Anthropic-Version": "2023-06-01", "anthropic-beta": "x"},
        )
        headers = make_provider(spec)._client.headers
        assert headers["anthropic-version"] == "2023-06-01"
        assert headers["anthropic-beta"] == "x"


def test_anything_but_a_spec_is_refused():
    from types import SimpleNamespace

    with pytest.raises(TypeError, match="ProviderSpec"):
        make_provider(SimpleNamespace(provider="openai_compat", api_key="k", base_url="https://x/v1"))


def test_a_plain_string_key_is_refused():
    spec = ProviderSpec(id="p", kind="openai_compat", base_url="https://x/v1", inference_key="k")
    with pytest.raises(TypeError, match="InferenceKey"):
        make_provider(spec)


class TestThePathRule:
    def test_an_anthropic_provider_gets_v1_added(self):
        provider = make_provider(_spec("anthropic", "https://api.anthropic.com"))
        assert str(provider._client.base_url).rstrip("/") == "https://api.anthropic.com/v1"

    def test_other_kinds_keep_their_base_url(self):
        provider = make_provider(_spec("openrouter", "https://openrouter.ai/api/v1"))
        assert str(provider._client.base_url).rstrip("/") == "https://openrouter.ai/api/v1"


class TestCachingDefaultResolution:
    def test_the_anthropic_kind_defaults_caching_on(self):
        assert make_provider(_spec("anthropic", "https://gateway.example"))._prompt_caching is True

    def test_other_kinds_default_caching_off(self):
        assert make_provider(_spec("openai_compat", "http://localhost:11434/v1"))._prompt_caching is False

    def test_openrouter_defaults_caching_on_for_the_models_that_need_marks(self):
        provider = make_provider(_spec("openrouter", "https://openrouter.ai/api/v1"))
        assert provider.prompt_caching_for("anthropic/claude-sonnet-4.6") is True
        assert provider.prompt_caching_for("deepseek/deepseek-v4") is False

    def test_an_explicit_setting_wins_on_openrouter(self):
        url = "https://openrouter.ai/api/v1"
        off = make_provider(_spec("openrouter", url, prompt_caching=False))
        on = make_provider(_spec("openrouter", url, prompt_caching=True))
        assert off.prompt_caching_for("anthropic/claude-sonnet-4.6") is False
        assert on.prompt_caching_for("deepseek/deepseek-v4") is True

    def test_explicit_false_honored_on_anthropic(self):
        spec = _spec("anthropic", "https://api.anthropic.com", prompt_caching=False)
        assert make_provider(spec)._prompt_caching is False

    def test_explicit_true_honored_on_local(self):
        spec = _spec("openai_compat", "http://localhost:11434/v1", prompt_caching=True)
        assert make_provider(spec)._prompt_caching is True


class TestOpenRouterAppAttribution:
    def test_openrouter_injects_attribution_headers(self):
        headers = make_provider(_spec("openrouter", "https://openrouter.ai/api/v1"))._client.headers
        assert headers["HTTP-Referer"] == "https://istota.cynium.com"
        assert headers["X-Title"] == "Istota"

    def test_other_kinds_get_no_attribution(self):
        headers = make_provider(_spec("anthropic", "https://api.anthropic.com"))._client.headers
        assert "HTTP-Referer" not in headers
        assert "X-Title" not in headers

    def test_an_openai_compat_provider_on_openrouters_host_gets_none(self):
        # The kind decides, not the host.
        headers = make_provider(_spec("openai_compat", "https://openrouter.ai/api/v1"))._client.headers
        assert "X-Title" not in headers

    def test_operator_extra_headers_override_attribution(self):
        spec = _spec(
            "openrouter", "https://openrouter.ai/api/v1",
            # Case-insensitive: operator's own casing wins, defaults not added.
            headers={"http-referer": "https://example.com", "X-Title": "Custom"},
        )
        headers = make_provider(spec)._client.headers
        assert headers["HTTP-Referer"] == "https://example.com"
        assert headers["X-Title"] == "Custom"


class TestAProviderWithNoKey:
    """A local endpoint commonly takes none. `Bearer ` with nothing after it is
    a header value the HTTP client refuses, so nothing was ever sent (#1484)."""

    @staticmethod
    async def _authorization_received(spec_headers):
        received = []

        class Endpoint(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                received.append(self.headers.get("Authorization"))
                body = (
                    b'data: {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": "stop"}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Endpoint)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        provider = make_provider(
            _spec("openai_compat", f"http://127.0.0.1:{server.server_port}/v1", key="", headers=spec_headers)
        )
        try:
            events = [
                e async for e in provider.stream(
                    "", [UserMessage(content=[TextContent(text="hi")])], [], model="m"
                )
            ]
        finally:
            await provider.aclose()
            server.shutdown()
            server.server_close()
        assert events[-1].message.stop_reason != "error", events[-1].message.error_message
        return received

    async def test_it_is_asked_without_an_authorization_header(self):
        assert await self._authorization_received({}) == [None]

    async def test_a_header_of_the_operators_own_is_sent(self):
        assert await self._authorization_received({"Authorization": "Basic eA=="}) == ["Basic eA=="]


class TestPromptCacheKeyResolution:
    """Unset means on for OpenRouter and OpenAI's own host, off elsewhere. An
    explicit value wins, except on the anthropic kind: the Messages API has no
    such field."""

    @pytest.mark.parametrize(
        "kind, base_url, setting, expected",
        [
            ("openrouter", "https://openrouter.ai/api/v1", None, True),
            ("openai_compat", "https://api.openai.com/v1", None, True),
            ("anthropic", "https://api.anthropic.com", None, False),
            ("openai_compat", "http://localhost:11434/v1", None, False),
            ("anthropic", "https://api.anthropic.com", True, False),
            ("openai_compat", "http://localhost:11434/v1", True, True),
            ("openrouter", "https://openrouter.ai/api/v1", False, False),
            ("openai_compat", "https://api.openai.com/v1", False, False),
        ],
    )
    def test_matrix(self, kind, base_url, setting, expected):
        assert make_provider(_spec(kind, base_url, prompt_cache_key=setting)).prompt_cache_key is expected


class TestPromptCacheTtl:
    def test_defaults_to_5m(self):
        assert make_provider(_spec("anthropic", "https://api.anthropic.com")).prompt_cache_ttl == "5m"

    def test_passes_1h_through(self):
        spec = _spec("anthropic", "https://api.anthropic.com", prompt_cache_ttl="1h")
        assert make_provider(spec).prompt_cache_ttl == "1h"

    def test_an_unknown_value_runs_as_5m(self):
        spec = _spec("anthropic", "https://api.anthropic.com", prompt_cache_ttl="1d")
        assert make_provider(spec).prompt_cache_ttl == "5m"
