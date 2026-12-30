"""How another computer becomes known to Nexus, before ``link`` starts.

The connection is TLS with a certificate that Nexus made for itself, so nobody
vouches for it. At the first connection both sides show the same short code. The
person compares them, and confirms on both sides: a computer gives a terminal to
Nexus, so it must not trust a stranger that answers for Nexus. From then on the
computer accepts only that certificate, and Nexus accepts the token of that computer.

The code depends on the certificate, the token and one number of each side. The
computer binds itself to its number before it sees the one of Nexus, so somebody
between them has one try in 2^30 to show the same code twice.

Messages, each one a JSON object. A new computer:

    computer  {hello: 1, version, host, platform, name, pair, promise}    hashes only
    Nexus     {number}
    computer  {number}
    Nexus     {wait: name}             the person compares the code
    Nexus     {allowed: name}          the connection ends

A computer that Nexus knows:

    computer  {hello: 1, version, host, platform, name, boot, token}
    Nexus     {welcome: name, boot}    then ``link.Peer`` on both sides

At any point Nexus can say ``{refused: reason, message}``, and the connection ends.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from .link import PROTOCOL, LinkLost

DEFAULT_PORT = 8210
#: Reasons that a new try cannot change without the person.
REMOVED, NAME_TAKEN, OLD_VERSION, DENIED = "removed", "name_taken", "version", "denied"
#: Nexus does not expect a new computer now.
CLOSED = "closed"
#: One step of the other side. A person has more time.
STEP_SECONDS = 15.0
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
#: Without letters that look like a number.
_LETTERS = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "ABCDEFGHJKLMNPQRSTUVWXYZ23456789")


def valid_name(name: object) -> bool:
    return isinstance(name, str) and _NAME.fullmatch(name) is not None


def new_secret() -> str:
    return secrets.token_urlsafe(32)


def digest(*parts: str) -> str:
    """The length of each part counts, so two lists never look the same."""
    data = b"".join(len(part.encode()).to_bytes(4, "big") + part.encode() for part in parts)
    return hashlib.sha256(data).hexdigest()


def fingerprint(certificate: bytes) -> str:
    """Of the certificate in DER form."""
    return hashlib.sha256(certificate).hexdigest()


def pairing_code(*, certificate: str, token_hash: str, computer: str, nexus: str) -> str:
    data = bytes.fromhex(digest("okto-nexus pairing 1", certificate, token_hash, computer, nexus))
    letters = base64.b32encode(data[:5]).decode()[:6].translate(_LETTERS)
    return f"{letters[:3]}-{letters[3:]}"


class Refused(Exception):
    """Nexus does not accept this computer. ``reason`` tells whether a new try makes sense."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason, self.message = reason, message


# -- the side of the computer ----------------------------------------------


async def _step(wire, name: str, *, seconds: float | None = STEP_SECONDS) -> Any:
    try:
        async with asyncio.timeout(seconds):
            message = await wire.receive_object()
    except TimeoutError as error:
        raise LinkLost("Nexus did not answer.") from error
    if "refused" in message:
        raise Refused(str(message["refused"]), str(message.get("message")))
    if not isinstance(message.get(name), str):
        raise LinkLost("Nexus sent a message that is not valid.")
    return message


async def ask_to_join(wire, *, certificate: str, token: str, about: dict[str, Any], show: Callable[[str, str], Awaitable[None]]) -> str:
    """Wait until the person allows this computer. ``show`` gets its name and the code, and returns after the
    person confirmed the code here. Returns the name."""
    number = new_secret()
    await wire.send_object({"hello": PROTOCOL, **about, "pair": digest(token), "promise": digest(number)})
    theirs = (await _step(wire, "number"))["number"]
    await wire.send_object({"number": number})
    name = (await _step(wire, "wait"))["wait"]
    await show(name, pairing_code(certificate=certificate, token_hash=digest(token), computer=number, nexus=theirs))
    return (await _step(wire, "allowed", seconds=None))["allowed"]


async def enter(wire, *, token: str, boot: str, about: dict[str, Any]) -> tuple[str, str]:
    """``(the name of this computer, the boot of Nexus)``. Only for the certificate that this computer trusts."""
    await wire.send_object({"hello": PROTOCOL, **about, "boot": boot, "token": token})
    message = await _step(wire, "welcome")
    return message["welcome"], str(message.get("boot"))
