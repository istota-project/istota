"""Tests for istota.nextcloud.talk module."""

import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from istota.nextcloud.talk import (
    TalkClient,
    TalkResponseError,
    clean_message_content,
    split_message,
    truncate_message,
)
from istota.config import Config, NextcloudConfig
from tests.support.talk_chat_paging import client_over


@pytest.fixture
def config():
    return Config(
        nextcloud=NextcloudConfig(
            url="https://nc.test",
            username="istota",
            app_password="pass",
        )
    )


@pytest.fixture
def client(config):
    return TalkClient(config)


def _mock_httpx_client():
    """Create a mock httpx.AsyncClient that works as an async context manager."""
    mock_client = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return mock_client


class TestTalkClient:
    @pytest.mark.asyncio
    async def test_send_message(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {"id": 42}}}
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.send_message("room1", "Hello!")

        mock_http.post.assert_called_once()
        call_kwargs = mock_http.post.call_args
        assert "room1" in call_kwargs.args[0]
        assert call_kwargs.kwargs["json"] == {"message": "Hello!"}
        assert call_kwargs.kwargs["auth"] == ("istota", "pass")
        assert result == {"id": 42}

    @pytest.mark.asyncio
    async def test_send_message_with_reply(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {"id": 43}}}
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.send_message("room1", "Reply!", reply_to=10)

        call_kwargs = mock_http.post.call_args
        assert call_kwargs.kwargs["json"] == {"message": "Reply!", "replyTo": 10}

    @pytest.mark.asyncio
    async def test_edit_message(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {}}}
        mock_http.put = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.edit_message("room1", 42, "Updated text")

        mock_http.put.assert_called_once()
        call_kwargs = mock_http.put.call_args
        assert "room1/42" in call_kwargs.args[0]
        assert call_kwargs.kwargs["json"] == {"message": "Updated text"}
        assert call_kwargs.kwargs["auth"] == ("istota", "pass")
        assert call_kwargs.kwargs["headers"]["OCS-APIRequest"] == "true"

    @pytest.mark.asyncio
    async def test_edit_message_raises_on_http_error(self, client):
        mock_http = _mock_httpx_client()
        import httpx
        mock_response = MagicMock()
        mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "404", request=MagicMock(), response=MagicMock(),
        )
        mock_http.put = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            with pytest.raises(httpx.HTTPStatusError):
                await client.edit_message("room1", 99, "fail")

    @pytest.mark.asyncio
    async def test_list_conversations(self, client):
        mock_http = _mock_httpx_client()
        rooms = [{"token": "room1"}, {"token": "room2"}]
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": rooms}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.list_conversations()

        assert result == rooms
        call_kwargs = mock_http.get.call_args
        assert "/api/v4/room" in call_kwargs.args[0]

    @pytest.mark.asyncio
    async def test_poll_messages_new(self, client):
        """With last_known_message_id, uses lookIntoFuture=1."""
        mock_http = _mock_httpx_client()
        messages = [{"id": 11, "message": "Hi"}]
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ocs": {"data": messages}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.poll_messages("room1", last_known_message_id=10, timeout=5)

        assert result == messages
        call_kwargs = mock_http.get.call_args
        params = call_kwargs.kwargs["params"]
        assert params["lookIntoFuture"] == 1
        assert params["lastKnownMessageId"] == 10
        assert params["timeout"] == 5

    @pytest.mark.asyncio
    async def test_poll_messages_304_empty(self, client):
        """304 response returns empty list."""
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.status_code = 304
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.poll_messages("room1", last_known_message_id=10)

        assert result == []

    @pytest.mark.asyncio
    async def test_poll_messages_non_json_names_what_came_back(self, client):
        """A 2xx whose body is not JSON is reported with status, type and body.

        Production logged ~100 of these a day as the bare decoder message
        "Expecting value: line 1 column 1 (char 0)", which an empty body, an
        HTML error page and an XML envelope all produce.
        """
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "text/html; charset=UTF-8"}
        mock_response.text = "<html>\n<body>502 Bad Gateway</body>\n</html>"
        mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            with pytest.raises(TalkResponseError) as excinfo:
                await client.poll_messages("room1", last_known_message_id=10)

        message = str(excinfo.value)
        assert "room1" in message
        assert "HTTP 200" in message
        assert "text/html" in message
        assert "502 Bad Gateway" in message

    @pytest.mark.asyncio
    async def test_poll_messages_empty_body_reports_its_length(self, client):
        """An empty 2xx body is the shape that says least — say it is empty."""
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "application/json"}
        mock_response.text = ""
        mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            with pytest.raises(TalkResponseError) as excinfo:
                await client.poll_messages("room1", last_known_message_id=10)

        assert "0 chars" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_poll_messages_json_without_ocs_envelope(self, client):
        """Valid JSON that is not an OCS envelope is a different fault."""
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"error": "nope"}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            with pytest.raises(TalkResponseError) as excinfo:
                await client.poll_messages("room1", last_known_message_id=10)

        assert "ocs envelope" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_poll_messages_body_snippet_is_bounded(self, client):
        """A huge error page does not become a huge log line."""
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.headers = {"content-type": "text/html"}
        mock_response.text = "x" * 10000
        mock_response.json.side_effect = json.JSONDecodeError("Expecting value", "", 0)
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            with pytest.raises(TalkResponseError) as excinfo:
                await client.poll_messages("room1", last_known_message_id=10)

        assert len(str(excinfo.value)) < 400

    @pytest.mark.asyncio
    async def test_poll_messages_history(self, client):
        """Without last_known_message_id, uses lookIntoFuture=0 and reverses."""
        mock_http = _mock_httpx_client()
        # API returns newest-first
        messages = [{"id": 3, "message": "C"}, {"id": 2, "message": "B"}, {"id": 1, "message": "A"}]
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ocs": {"data": messages}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.poll_messages("room1")

        # Should be reversed to oldest-first
        assert result == [{"id": 1, "message": "A"}, {"id": 2, "message": "B"}, {"id": 3, "message": "C"}]
        call_kwargs = mock_http.get.call_args
        params = call_kwargs.kwargs["params"]
        assert params["lookIntoFuture"] == 0

    @pytest.mark.asyncio
    async def test_get_latest_message_id(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": [{"id": 99, "message": "latest"}]}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.get_latest_message_id("room1")

        assert result == 99
        call_kwargs = mock_http.get.call_args
        assert call_kwargs.kwargs["params"] == {"lookIntoFuture": 0, "limit": 1}

    @pytest.mark.asyncio
    async def test_get_latest_message_id_empty(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": []}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.get_latest_message_id("room1")

        assert result is None


class TestGetParticipants:
    @pytest.mark.asyncio
    async def test_basic_call(self, client):
        mock_http = _mock_httpx_client()
        participants = [
            {"actorId": "alice", "actorType": "users"},
            {"actorId": "istota", "actorType": "users"},
        ]
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": participants}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.get_participants("room1")

        assert result == participants
        call_kwargs = mock_http.get.call_args
        assert "/participants" in call_kwargs.args[0]
        assert "room1" in call_kwargs.args[0]


class TestTruncateMessage:
    def test_short_unchanged(self):
        msg = "Hello world"
        assert truncate_message(msg) == msg

    def test_long_truncated(self):
        msg = "x" * 5000
        result = truncate_message(msg, max_length=100)
        assert len(result) == 100
        assert result.endswith("[Message truncated - full response available in task log]")

    def test_exact_length_unchanged(self):
        msg = "a" * 4000
        assert truncate_message(msg) == msg


class TestSplitMessage:
    def test_short_message_single_part(self):
        msg = "Hello world"
        assert split_message(msg) == ["Hello world"]

    def test_exact_limit_single_part(self):
        msg = "a" * 4000
        assert split_message(msg) == [msg]

    def test_splits_on_paragraph_boundary(self):
        para1 = "a" * 2000
        para2 = "b" * 2000
        msg = f"{para1}\n\n{para2}"
        parts = split_message(msg, max_length=2020)
        assert len(parts) == 2
        assert parts[0].startswith("a")
        assert parts[0].endswith("(1/2)")
        assert parts[1].startswith("b")
        assert parts[1].endswith("(2/2)")

    def test_splits_on_newline_when_no_paragraph_break(self):
        line1 = "a" * 2000
        line2 = "b" * 2000
        msg = f"{line1}\n{line2}"
        parts = split_message(msg, max_length=2020)
        assert len(parts) == 2

    def test_splits_on_sentence_boundary(self):
        sentence1 = "a" * 1990 + "."
        sentence2 = " " + "b" * 1990
        msg = sentence1 + sentence2
        parts = split_message(msg, max_length=2020)
        assert len(parts) == 2
        # Part content (before page indicator) should end with "."
        content = parts[0].rsplit(" (", 1)[0]
        assert content.rstrip().endswith(".")

    def test_hard_split_no_boundaries(self):
        msg = "x" * 8000
        parts = split_message(msg, max_length=4000)
        assert len(parts) >= 2
        total_content = "".join(p.rsplit(" (", 1)[0] for p in parts)
        assert "x" * 8000 == total_content

    def test_multiple_splits(self):
        msg = "\n\n".join(["a" * 1500] * 5)
        parts = split_message(msg, max_length=2000)
        assert len(parts) > 2
        for i, part in enumerate(parts):
            assert part.endswith(f"({i + 1}/{len(parts)})")

    def test_all_parts_within_limit(self):
        msg = "x" * 10000
        parts = split_message(msg, max_length=4000)
        for part in parts:
            assert len(part) <= 4000

    @pytest.mark.parametrize("limit", [1, 2, 5, 9, 10, 11, 20])
    def test_a_tiny_limit_terminates(self, limit):
        """Found while giving `TalkTransport` a limit small enough to force a
        split in a test (ISSUE-405). Ten characters are reserved for the
        " (1/3)" indicator, so at `max_length <= 10` the budget went to zero,
        every branch put the split at position 0, and the loop appended an
        empty part and re-examined the same text for ever — a hang rather than
        a bad split. Not reachable from the shipped 30000-character capability,
        which is why nothing had hit it.
        """
        parts = split_message("part one. part two. part three.", max_length=limit)
        assert parts
        assert "" not in parts
        assert "".join(p.split(" (")[0] for p in parts).replace(" ", "") == (
            "partone.parttwo.partthree."
        )


_CODE = "\n".join(f"line_{i} = compute({i})" for i in range(400))
_SCRIPT = "Here is the script:\n\n```python\n" + _CODE + "\n```\n\nRun it with `python x.py`."


def _fences(part: str) -> int:
    return sum(1 for line in part.splitlines() if line.lstrip().startswith("```"))


class TestSplitInsideACodeBlock:
    """ISSUE-1236: a cut inside a fenced block left each part unbalanced."""

    def test_every_part_is_balanced(self):
        parts = split_message(_SCRIPT, 4000)
        assert len(parts) > 1
        assert [_fences(p) % 2 for p in parts] == [0] * len(parts)

    def test_the_cut_closes_and_reopens_the_fence(self):
        parts = split_message(_SCRIPT, 4000)
        first, second = parts[0].splitlines(), parts[1].splitlines()
        # The page marker sits after the closing fence, on its own line.
        assert first[-2:] == ["```", f"(1/{len(parts)})"]
        assert second[0] == "```python"

    def test_the_code_survives_the_split(self):
        parts = split_message(_SCRIPT, 4000)
        code = [
            line for p in parts for line in p.splitlines()
            if line.startswith("line_")
        ]
        assert code == _CODE.splitlines()

    def test_every_part_fits(self):
        for p in split_message(_SCRIPT, 4000):
            assert len(p) <= 4000

    def test_a_block_starting_late_moves_to_the_next_part(self):
        prose = " ".join(f"Sentence number {i} is here." for i in range(110))
        # One newline before the fence: no paragraph break to cut on.
        text = prose + "\n```python\n" + "\n".join(_CODE.splitlines()[:150]) + "\n```"
        parts = split_message(text, 4000)
        assert "```" not in parts[0]
        assert parts[1].startswith("```python")

    def test_a_part_ending_on_a_fence_keeps_the_marker_off_it(self):
        block = "```\n" + "x = 1\n" * 300 + "```"
        text = block + "\n\n" + "after " * 400
        parts = split_message(text, 2000)
        assert len(parts) > 1
        fence_lines = [
            line for p in parts for line in p.splitlines() if line.startswith("```")
        ]
        assert fence_lines and all(line == "```" for line in fence_lines), fence_lines

    def test_a_mid_line_cut_before_a_trailing_fence_run_is_not_a_closer(self):
        # A hard cut lands just before the ``` that ends a long code line.
        text = "```\n" + "a" * 982 + "```" + "\nmore code\n```\n\nafter prose"
        parts = split_message(text, 1000)
        assert [_fences(p) % 2 for p in parts] == [0] * len(parts)
        assert "more code" in parts[-1]
        assert parts[-1].splitlines()[0] == "```"

    def test_the_closing_line_is_inside_the_budget(self):
        # A newline at 98 leaves no room for "\n```" under a budget of 100.
        text = "```\n" + "x" * 94 + "\n" + "\n".join(["y" * 9] * 30) + "\n```"
        parts = split_message(text, 110)
        assert [_fences(p) % 2 for p in parts] == [0] * len(parts)
        for p in parts:
            body = p.rsplit("\n", 1)[0] if p.endswith(")") and "\n(" in p else p
            assert len(body) <= 100, body

    @pytest.mark.parametrize("limit", [1, 5, 10, 20, 30, 40])
    def test_a_tiny_limit_with_a_fence_terminates(self, limit):
        parts = split_message("```python\nprint(1)\nprint(2)\n```\ndone.", max_length=limit)
        assert parts
        assert "" not in parts


class TestSplitTail:
    def test_the_last_part_fits_with_its_marker(self):
        # The tail used to be kept whole up to max_length, then marked past it.
        for p in split_message("x" * 7985, 4000):
            assert len(p) <= 4000


class TestSendMessageReferenceId:
    @pytest.mark.asyncio
    async def test_reference_id_included_in_body(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {"id": 50}}}
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.send_message("room1", "Hello!", reference_id="istota:task:42:result")

        call_kwargs = mock_http.post.call_args
        assert call_kwargs.kwargs["json"] == {
            "message": "Hello!",
            "referenceId": "istota:task:42:result",
        }

    @pytest.mark.asyncio
    async def test_reference_id_omitted_when_none(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {"id": 51}}}
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.send_message("room1", "Hello!")

        call_kwargs = mock_http.post.call_args
        assert "referenceId" not in call_kwargs.kwargs["json"]

    @pytest.mark.asyncio
    async def test_reference_id_with_reply(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": {"id": 52}}}
        mock_http.post = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.send_message(
                "room1", "Reply!", reply_to=10, reference_id="istota:task:5:ack",
            )

        call_kwargs = mock_http.post.call_args
        assert call_kwargs.kwargs["json"] == {
            "message": "Reply!",
            "replyTo": 10,
            "referenceId": "istota:task:5:ack",
        }


class TestFetchChatHistory:
    @pytest.mark.asyncio
    async def test_returns_oldest_first(self, client):
        mock_http = _mock_httpx_client()
        # API returns newest-first
        messages = [
            {"id": 3, "message": "C"},
            {"id": 2, "message": "B"},
            {"id": 1, "message": "A"},
        ]
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": messages}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_chat_history("room1", limit=50)

        assert [m["id"] for m in result] == [1, 2, 3]
        call_kwargs = mock_http.get.call_args
        assert call_kwargs.kwargs["params"]["lookIntoFuture"] == 0
        assert call_kwargs.kwargs["params"]["limit"] == 50

    @pytest.mark.asyncio
    async def test_empty_room(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": []}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_chat_history("room1")

        assert result == []

    @pytest.mark.asyncio
    async def test_default_limit(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": []}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            await client.fetch_chat_history("room1")

        call_kwargs = mock_http.get.call_args
        assert call_kwargs.kwargs["params"]["limit"] == 100


class TestGetConversationInfo:
    @pytest.mark.asyncio
    async def test_returns_room_data(self, client):
        mock_http = _mock_httpx_client()
        room_data = {"token": "room1", "displayName": "Project Planning", "type": 2}
        mock_response = MagicMock()
        mock_response.json.return_value = {"ocs": {"data": room_data}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.get_conversation_info("room1")

        assert result == room_data
        call_kwargs = mock_http.get.call_args
        assert "/api/v4/room/room1" in call_kwargs.args[0]


class TestFetchFullHistory:
    @pytest.mark.asyncio
    async def test_single_batch(self, client):
        """When all messages fit in one batch, returns oldest-first."""
        mock_http = _mock_httpx_client()
        # API returns newest-first
        messages = [{"id": 3, "message": "C"}, {"id": 2, "message": "B"}, {"id": 1, "message": "A"}]
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"ocs": {"data": messages}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_full_history("room1", batch_size=200)

        assert [m["id"] for m in result] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_multiple_batches(self, client):
        """Paginates backwards to get full history."""
        mock_http = _mock_httpx_client()

        # First call (no lastKnownMessageId): newest batch (full batch_size)
        batch1 = [{"id": 4, "message": "D"}, {"id": 3, "message": "C"}]
        # Second call (lastKnownMessageId=3): older batch (less than batch_size = done)
        batch2 = [{"id": 1, "message": "A"}]

        resp1 = MagicMock(status_code=200)
        resp1.json.return_value = {"ocs": {"data": batch1}}
        resp2 = MagicMock(status_code=200)
        resp2.json.return_value = {"ocs": {"data": batch2}}

        mock_http.get = AsyncMock(side_effect=[resp1, resp2])

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_full_history("room1", batch_size=2)

        assert [m["id"] for m in result] == [1, 3, 4]
        assert mock_http.get.call_count == 2

    @pytest.mark.asyncio
    async def test_empty_room(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"ocs": {"data": []}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_full_history("room1")

        assert result == []

    @pytest.mark.asyncio
    async def test_304_stops_pagination(self, client):
        mock_http = _mock_httpx_client()
        batch1 = [{"id": 2, "message": "B"}, {"id": 1, "message": "A"}]
        resp1 = MagicMock(status_code=200)
        resp1.json.return_value = {"ocs": {"data": batch1}}
        resp2 = MagicMock(status_code=304)

        mock_http.get = AsyncMock(side_effect=[resp1, resp2])

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_full_history("room1", batch_size=2)

        assert [m["id"] for m in result] == [1, 2]


class TestFetchMessagesSince:
    @pytest.mark.asyncio
    async def test_single_batch(self, client):
        mock_http = _mock_httpx_client()
        messages = [{"id": 11, "message": "new1"}, {"id": 12, "message": "new2"}]
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {"ocs": {"data": messages}}
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_messages_since("room1", since_id=10)

        assert [m["id"] for m in result] == [11, 12]
        call_kwargs = mock_http.get.call_args
        params = call_kwargs.kwargs["params"]
        assert params["lookIntoFuture"] == 1
        assert params["timeout"] == 0
        assert params["lastKnownMessageId"] == 10

    @pytest.mark.asyncio
    async def test_no_new_messages(self, client):
        mock_http = _mock_httpx_client()
        mock_response = MagicMock(status_code=304)
        mock_http.get = AsyncMock(return_value=mock_response)

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_messages_since("room1", since_id=10)

        assert result == []

    @pytest.mark.asyncio
    async def test_multiple_batches(self, client):
        mock_http = _mock_httpx_client()
        batch1 = [{"id": 11, "message": "A"}, {"id": 12, "message": "B"}]
        batch2 = [{"id": 13, "message": "C"}]
        resp1 = MagicMock(status_code=200)
        resp1.json.return_value = {"ocs": {"data": batch1}}
        resp2 = MagicMock(status_code=200)
        resp2.json.return_value = {"ocs": {"data": batch2}}
        mock_http.get = AsyncMock(side_effect=[resp1, resp2])

        with patch("istota.nextcloud.talk.httpx.AsyncClient", return_value=mock_http):
            result = await client.fetch_messages_since("room1", since_id=10, batch_size=2)

        assert [m["id"] for m in result] == [11, 12, 13]


class TestPagingPastHiddenComments:
    """A page Talk returns short is not the end of the read (ISSUE-1235)."""

    @pytest.mark.asyncio
    async def test_fetch_messages_since_reads_past_a_page_with_a_hidden_comment(self, config):
        comments = list(range(101, 501))
        talk = client_over(config, comments, hidden={150})

        ids = [m["id"] for m in await talk.fetch_messages_since("room", since_id=100)]

        assert ids == [c for c in comments if c != 150]

    @pytest.mark.asyncio
    async def test_fetch_messages_since_reads_past_a_window_with_nothing_visible(self, config):
        comments = list(range(101, 305))
        hidden = set(range(101, 301))
        talk = client_over(config, comments, hidden=hidden)

        ids = [m["id"] for m in await talk.fetch_messages_since("room", since_id=100)]

        assert ids == [301, 302, 303, 304]

    @pytest.mark.asyncio
    async def test_fetch_full_history_reads_past_a_page_with_a_hidden_comment(self, config):
        comments = list(range(1, 451))
        talk = client_over(config, comments, hidden={400})

        ids = [m["id"] for m in await talk.fetch_full_history("room")]

        assert ids == [c for c in comments if c != 400]

    @staticmethod
    def _scripted(config, responses):
        """A client answering `responses` in order; returns (client, requests)."""
        import httpx

        requests = []

        def handler(request):
            requests.append(dict(request.url.params))
            return responses[len(requests) - 1]

        talk = TalkClient(config)
        talk._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return talk, requests

    @staticmethod
    def _page(ids, last_given):
        import httpx

        body = {"ocs": {"meta": {"status": "ok", "statuscode": 200}, "data": [
            {"id": i, "message": f"m{i}"} for i in ids
        ]}}
        return httpx.Response(200, json=body, headers={"X-Chat-Last-Given": last_given})

    @pytest.mark.asyncio
    async def test_a_header_that_does_not_move_forward_ends_the_read(self, config):
        talk, requests = self._scripted(config, [self._page([], "100")])

        assert await talk.fetch_messages_since("room", since_id=100) == []
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_a_header_that_does_not_move_back_ends_the_history_read(self, config):
        talk, requests = self._scripted(config, [
            self._page([12, 11], "10"), self._page([], "10"),
        ])

        ids = [m["id"] for m in await talk.fetch_full_history("room")]

        assert ids == [11, 12]
        assert len(requests) == 2

    @pytest.mark.asyncio
    async def test_max_pages_still_bounds_a_read_carrying_the_header(self, config):
        talk, requests = self._scripted(config, [self._page([101, 103], "103")])

        ids = [m["id"] for m in await talk.fetch_messages_since(
            "room", since_id=100, max_pages=1,
        )]

        assert ids == [101, 103]
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_a_header_that_is_not_a_plain_number_is_ignored(self, config):
        # Bytes, as a server sends them: httpx will not encode a non-ASCII str.
        talk, requests = self._scripted(config, [self._page([101], "²".encode())])

        ids = [m["id"] for m in await talk.fetch_messages_since("room", since_id=100)]

        assert ids == [101]
        assert len(requests) == 1


class TestCleanMessageContent:
    def test_basic_text(self):
        msg = {"message": "Hello world", "messageParameters": {}}
        assert clean_message_content(msg) == "Hello world"

    def test_file_placeholder(self):
        msg = {
            "message": "Check this {file0}",
            "messageParameters": {"file0": {"name": "photo.jpg"}},
        }
        assert clean_message_content(msg) == "Check this [photo.jpg]"

    def test_bot_mention_stripped(self):
        msg = {
            "message": "{mention-user0} do something",
            "messageParameters": {"mention-user0": {"type": "user", "id": "istota", "name": "Istota"}},
        }
        assert clean_message_content(msg, bot_username="istota") == "do something"

    def test_other_mention_replaced(self):
        msg = {
            "message": "Hey {mention-user0}",
            "messageParameters": {"mention-user0": {"type": "user", "id": "alice", "name": "Alice"}},
        }
        assert clean_message_content(msg, bot_username="istota") == "Hey @Alice"

    def test_empty_params_list(self):
        msg = {"message": "Hello {file0}", "messageParameters": []}
        assert clean_message_content(msg) == "Hello {file0}"

    # ISSUE-132 — generic messageParameters resolver. The old code only
    # resolved {fileN} and {mention-…N}; every other rich-object type and the
    # bare {file} (single-file share, no numeric suffix) leaked literally into
    # the web transcript.
    def test_bare_file_placeholder_no_suffix(self):
        msg = {
            "message": "{file}",
            "messageParameters": {"file": {"type": "file", "name": "report.pdf"}},
        }
        assert clean_message_content(msg) == "[report.pdf]"

    def test_talk_poll_object(self):
        msg = {
            "message": "{talk-poll}",
            "messageParameters": {"talk-poll": {"type": "talk-poll", "name": "Lunch?"}},
        }
        assert clean_message_content(msg) == "[poll: Lunch?]"

    def test_geo_location_object(self):
        msg = {
            "message": "here: {location}",
            "messageParameters": {"location": {"type": "geo-location", "name": "Targowa 5"}},
        }
        assert clean_message_content(msg) == "here: [location: Targowa 5]"

    def test_deck_card_object(self):
        msg = {
            "message": "{deck-card}",
            "messageParameters": {"deck-card": {"type": "deck-card", "name": "Ship it"}},
        }
        assert clean_message_content(msg) == "[card: Ship it]"

    def test_call_mention_all(self):
        msg = {
            "message": "{mention-call1} heads up",
            "messageParameters": {"mention-call1": {"type": "call", "name": "Room"}},
        }
        assert clean_message_content(msg, bot_username="istota") == "@all heads up"

    def test_guest_mention(self):
        msg = {
            "message": "Hi {mention-guest0}",
            "messageParameters": {"mention-guest0": {"type": "guest", "name": "Guest"}},
        }
        assert clean_message_content(msg) == "Hi @Guest"

    def test_unknown_object_falls_back_to_name(self):
        msg = {
            "message": "{circle1}",
            "messageParameters": {"circle1": {"type": "circle", "name": "Team A"}},
        }
        assert clean_message_content(msg) == "Team A"

    def test_unknown_object_no_name_stripped(self):
        msg = {
            "message": "x{highlight1}y",
            "messageParameters": {"highlight1": {"type": "highlight"}},
        }
        assert clean_message_content(msg) == "xy"

    def test_system_actor_token_resolved(self):
        # The {user1}/{actor} system-message tokens the issue flagged: even if
        # one reaches the resolver, it now renders @name instead of leaking.
        msg = {
            "message": "{actor} shared {file}",
            "messageParameters": {
                "actor": {"type": "user", "id": "alice", "name": "Alice"},
                "file": {"type": "file", "name": "a.txt"},
            },
        }
        assert clean_message_content(msg) == "@Alice shared [a.txt]"

    def test_mention_without_bot_username_still_resolved(self):
        # Bot's-own-message path passes bot_username=None; a non-bot mention
        # should still resolve rather than leak the literal placeholder.
        msg = {
            "message": "thanks {mention-user0}",
            "messageParameters": {"mention-user0": {"type": "user", "id": "alice", "name": "Alice"}},
        }
        assert clean_message_content(msg) == "thanks @Alice"
