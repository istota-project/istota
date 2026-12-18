"""What the send seam handed its SMTP backend.

`capture_sends` replaces the seam's `smtp` backend, so everything above it in
`mail.send.deliver` (the bot-address refusal, the policy, the draft row) is the
real code and only the wire is faked. Each send is recorded as the `Sender`
and `OutboundMail` the backend was given.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator
from unittest.mock import patch

from istota.mail.send import OutboundMail, Sender, Sent


@dataclass(frozen=True)
class Captured:
    sender: Sender
    mail: OutboundMail


class Sends:
    """The recorded sends, in order."""

    def __init__(self, message_id: str | None, side_effect) -> None:
        self.calls: list[Captured] = []
        self._message_id = message_id
        self._side_effect = side_effect

    def __call__(self, config, sender: Sender, mail: OutboundMail) -> Sent:
        self.calls.append(Captured(sender, mail))
        if isinstance(self._side_effect, BaseException):
            raise self._side_effect
        if callable(self._side_effect):
            self._side_effect(sender, mail)
        message_id = self._message_id or mail.message_id or f"<sent-{len(self.calls)}@test.invalid>"
        return Sent(message_id, None, "saved")

    def __len__(self) -> int:
        return len(self.calls)

    @property
    def mail(self) -> OutboundMail:
        """The one mail sent; fails when there was not exactly one."""
        assert len(self.calls) == 1, f"expected one send, got {len(self.calls)}"
        return self.calls[0].mail

    @property
    def sender(self) -> Sender:
        assert len(self.calls) == 1, f"expected one send, got {len(self.calls)}"
        return self.calls[0].sender


@contextmanager
def capture_sends(
    *, message_id: str | None = None,
    side_effect: BaseException | Callable[[Sender, OutboundMail], None] | None = None,
) -> Iterator[Sends]:
    """Record every send instead of making it.

    ``message_id`` is what each send returns (otherwise the mail's own, or a
    numbered one). ``side_effect`` is raised, or called with the sender and
    the mail before the send returns.
    """
    sends = Sends(message_id, side_effect)
    with patch.dict("istota.mail.send._BACKENDS", {"smtp": sends}):
        yield sends
