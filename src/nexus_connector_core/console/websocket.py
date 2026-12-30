"""A connection of the ``websockets`` package as a ``Wire``. The application installs that package."""

from __future__ import annotations

import asyncio
import json
import ssl

from websockets.exceptions import WebSocketException

from .link import MAX_MESSAGE, LinkLost
from .pairing import fingerprint

#: Until both sides know each other, nothing long is necessary.
FIRST_MESSAGES = 16 * 1024
#: A longer message goes out in parts, so the other side sees that it still arrives.
PART = 64 * 1024


class WrongCertificate(Exception):
    """Another Nexus answered, or somebody between."""


async def dial(host: str, port: int, *, certificate: str | None = None, **options) -> tuple[WebSocketWire, str]:
    """Connect to Nexus. ``(wire, fingerprint of its certificate)``

    No authority signs that certificate, so the caller decides whom it trusts:
    ``certificate`` is the only fingerprint to accept.
    """
    from websockets.asyncio.client import connect

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
    address = f"[{host}]" if ":" in host else host
    try:
        connection = await connect(f"wss://{address}:{port}/", ssl=context, compression=None, max_size=FIRST_MESSAGES,
                                   open_timeout=10, close_timeout=2, ping_interval=None, user_agent_header=None, **options)
    except (WebSocketException, OSError, TimeoutError, EOFError) as error:
        raise LinkLost(str(error) or type(error).__name__) from error
    found = fingerprint(connection.transport.get_extra_info("ssl_object").getpeercert(binary_form=True))
    if certificate is not None and found != certificate:
        connection.transport.abort()
        raise WrongCertificate("The Nexus that answers is not the one that this computer knows.")
    return WebSocketWire(connection), found


class WebSocketWire:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._sending: set[asyncio.Task] = set()

    async def send(self, text: str) -> None:
        try:
            if len(text) <= PART:
                await self._connection.send(text)
                return
            # A question that nobody waits for any more must not stop in the middle: that ends the connection.
            whole = asyncio.ensure_future(self._connection.send(text[at:at + PART] for at in range(0, len(text), PART)))
            self._sending.add(whole)
            whole.add_done_callback(self._sent)
            await asyncio.shield(whole)
        except (WebSocketException, OSError) as error:
            raise LinkLost(str(error)) from error

    def _sent(self, whole: asyncio.Task) -> None:
        self._sending.discard(whole)
        if not whole.cancelled():
            whole.exception()  # The next step on this connection tells the same.

    async def receive(self, silence: float | None = None) -> str:
        parts = []
        try:
            async with asyncio.timeout(silence) as limit:
                async for part in self._connection.recv_streaming():
                    if not isinstance(part, str):
                        raise LinkLost("The other side sent data that is not text.")
                    parts.append(part)
                    if silence is not None:
                        limit.reschedule(asyncio.get_running_loop().time() + silence)
        except (WebSocketException, OSError) as error:
            if isinstance(error, TimeoutError):
                raise
            raise LinkLost(str(error)) from error
        return "".join(parts)

    def abort(self) -> None:
        self._connection.transport.abort()

    async def close(self) -> None:
        """Also sends what still waits."""
        await self._connection.close()

    def trust(self) -> None:
        """Both sides know each other now, so a message can be large."""
        protocol = self._connection.protocol
        setattr(protocol, "max_message_size" if hasattr(protocol, "max_message_size") else "max_size", MAX_MESSAGE)

    # -- before the link starts --------------------------------------------

    async def send_object(self, message: dict) -> None:
        await self.send(json.dumps(message))

    async def receive_object(self) -> dict:
        try:
            message = json.loads(await self.receive())
        except (ValueError, RecursionError) as error:
            raise LinkLost("The other side sent a message that is not valid.") from error
        if not isinstance(message, dict):
            raise LinkLost("The other side sent a message that is not valid.")
        return message
