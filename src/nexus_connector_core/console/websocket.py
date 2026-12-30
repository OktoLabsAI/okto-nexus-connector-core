"""A connection of the ``websockets`` package as a ``Wire``. The application installs that package."""

from __future__ import annotations

import json
import ssl

from websockets.exceptions import WebSocketException

from .link import MAX_MESSAGE, LinkLost
from .pairing import fingerprint

#: Until both sides know each other, nothing long is necessary.
FIRST_MESSAGES = 16 * 1024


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

    async def send(self, text: str) -> None:
        try:
            await self._connection.send(text)
        except (WebSocketException, OSError) as error:
            raise LinkLost(str(error)) from error

    async def receive(self) -> str:
        try:
            text = await self._connection.recv()
        except (WebSocketException, OSError) as error:
            raise LinkLost(str(error)) from error
        if not isinstance(text, str):
            raise LinkLost("The other side sent data that is not text.")
        return text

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
        except ValueError as error:
            raise LinkLost("The other side sent a message that is not valid.") from error
        if not isinstance(message, dict):
            raise LinkLost("The other side sent a message that is not valid.")
        return message
