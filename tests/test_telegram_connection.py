import httpcore
import pytest
from telegram.error import NetworkError

from bot.services import Services
from main import TELEGRAM_CONNECT_RETRIES, build_application

SENT = b'{"ok":true,"result":{"message_id":1,"date":1,"chat":{"id":1,"type":"private"},"text":"hi"}}'
REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(SENT) + SENT


class FlakyNetwork(httpcore.AsyncNetworkBackend):
    """Refuses the first `refusals` connections. With broken=True, connections open but are then reset."""

    def __init__(self, refusals: int = 0, broken: bool = False) -> None:
        self.refusals, self.broken, self.attempts = refusals, broken, 0

    async def connect_tcp(self, *args, **kwargs):
        self.attempts += 1
        if self.attempts <= self.refusals:
            raise httpcore.ConnectError("All connection attempts failed")
        if self.broken:
            return ResetStream([])
        return httpcore.AsyncMockStream([REPLY])

    async def sleep(self, seconds: float) -> None:
        pass


class ResetStream(httpcore.AsyncMockStream):
    async def read(self, *args, **kwargs):
        raise httpcore.ReadError("connection reset")


def bot_on(network: FlakyNetwork):
    app = build_application(Services(db=None, provider=None, resolver=None, timezone=None), token="1:x")
    for request in app.bot._request:
        request._client._transport._pool._network_backend = network
    return app.bot


async def test_a_message_survives_connections_that_cannot_be_opened():
    network = FlakyNetwork(refusals=TELEGRAM_CONNECT_RETRIES)
    assert (await bot_on(network).send_message(1, "hi")).message_id == 1
    assert network.attempts == TELEGRAM_CONNECT_RETRIES + 1


async def test_it_gives_up_when_telegram_stays_unreachable():
    with pytest.raises(NetworkError):
        await bot_on(FlakyNetwork(refusals=99)).send_message(1, "hi")


async def test_a_message_that_may_have_arrived_is_not_sent_again():
    network = FlakyNetwork(broken=True)
    with pytest.raises(NetworkError):
        await bot_on(network).send_message(1, "hi")
    assert network.attempts == 1
