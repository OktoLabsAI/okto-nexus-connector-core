"""One connection between Nexus and another computer, and what survives its loss.

Both sides run the same ``Peer``. A question has a number. After a lost
connection it goes out again with the same number, and the other side does the
work only once: it keeps each answer until it knows that the answer arrived.
When the other side is a new process, it knows none of that. A question that was
already sent then fails, because its work may have happened.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .errors import CONFLICT, CONTENT_TOO_LARGE, UNREACHABLE, ConsoleError

#: Two sides with different numbers do not understand each other.
PROTOCOL = 1
PING_SECONDS = 15.0
#: Nothing arrived for this long, not even a ping or a part of a message. The connection is gone.
SILENT_SECONDS = 30.0
#: How long a question of a person waits for the connection to return.
PATIENCE_SECONDS = 30.0
#: A longer one would end the connection, and again after each new one.
MAX_MESSAGE = 32 * 1024 * 1024
_LOG = logging.getLogger(__name__)


class LinkLost(Exception):
    """The connection ended."""


def _text(message: dict) -> str:
    text = json.dumps(message)
    if len(text) > MAX_MESSAGE:
        raise ConsoleError(CONTENT_TOO_LARGE, "This is too large for the connection between the two computers.")
    return text


class Wire(Protocol):
    """One connection that carries text messages in order."""

    async def send(self, text: str) -> None:
        """Raises ``LinkLost``."""

    async def receive(self, silence: float | None = None) -> str:
        """Raises ``LinkLost``, or ``TimeoutError`` when nothing arrived for ``silence`` seconds."""

    def abort(self) -> None:
        """End it now, without a farewell that could wait."""


@dataclass(eq=False)
class _Question:
    message: str
    answer: asyncio.Future
    patience: float | None
    sent: bool = False
    timer: asyncio.TimerHandle | None = field(default=None)

    def fail(self, error: ConsoleError) -> None:
        self.calm()
        if not self.answer.done():
            self.answer.set_exception(error)

    def calm(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


class Peer:
    """One side. It lives longer than a connection."""

    def __init__(self, serve: Callable[[str, dict], Awaitable[Any]], *, name: str = "Nexus",
                 told: Callable[[dict], None] = lambda message: None, joined: Callable[[], None] = lambda: None,
                 lost: Callable[[], None] = lambda: None) -> None:
        self.boot = secrets.token_hex(8)
        #: How the other side is called in an error.
        self.name = name
        #: Seconds that the clock of the other side is behind this one.
        self.behind = 0.0
        self.connected = asyncio.Event()
        self._serve = serve
        self._told = told
        self._joined = joined
        self._lost = lost
        self._other: str | None = None
        self._wire: Wire | None = None
        self._sending = asyncio.Lock()
        self._number = 0
        self._questions: dict[int, _Question] = {}
        self._work: dict[int, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    # -- the connection --------------------------------------------------

    async def run(self, wire: Wire, other: str) -> None:
        """Exchange messages until this connection ends. A newer one takes over."""
        if self._wire is not None:
            self._wire.abort()
            self._lost()
        if other != self._other:  # Another process: it does not know the numbers.
            self._other = other
            self._work.clear()
            for number, question in list(self._questions.items()):
                if question.sent:
                    del self._questions[number]
                    question.fail(ConsoleError(UNREACHABLE, f"{self.name} restarted before it answered.", {"restarted": True}))
        self._wire = wire
        for question in self._questions.values():
            question.calm()
        beat = asyncio.create_task(self._beat(wire), name="console-link-beat")
        try:
            await self._send({"open": list(self._questions)})
            waiting = list(self._questions.values())
            self.connected.set()  # From here, a new question goes out by itself.
            self._joined()
            for question in waiting:
                question.sent = True
                await self._send(question.message)
            while True:
                self._receive(json.loads(await wire.receive(SILENT_SECONDS)))
        except (LinkLost, TimeoutError):
            pass
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            _LOG.warning("%s sent a message that is not valid. The connection starts again.", self.name)
        finally:
            beat.cancel()
            wire.abort()
            if self._wire is wire:
                self._wire = None
                self.connected.clear()
                self._lost()
                for number, question in self._questions.items():
                    self._wait(number, question)

    async def _beat(self, wire: Wire) -> None:
        while self._wire is wire:
            await self._send({"now": time.time()})
            await asyncio.sleep(PING_SECONDS)

    def drop(self) -> None:
        if self._wire is not None:
            self._wire.abort()

    def forget(self) -> None:
        """Nobody comes back on the other side."""
        self.drop()
        for question in self._questions.values():
            question.fail(ConsoleError(UNREACHABLE, f"{self.name} is not connected any more."))
        self._questions.clear()
        for task in self._work.values():
            task.cancel()

    async def _send(self, message: dict | str) -> bool:
        wire = self._wire
        if wire is None:
            return False
        try:
            async with self._sending:
                await wire.send(message if isinstance(message, str) else json.dumps(message))
        except LinkLost:
            return False
        return True

    def _receive(self, message: dict) -> None:
        if "ask" in message:
            number = message["ask"]
            work = self._work.get(number)
            if work is None:
                self._work[number] = asyncio.create_task(self._do(number, message["op"], message["with"]),
                                                         name="console-link-work")
            elif work.done():
                self._later(self._send(work.result()))
        elif "answer" in message:
            question = self._questions.pop(message["answer"], None)
            if question is not None:
                question.calm()
                error = message.get("error")
                if question.answer.done():
                    pass
                elif error is not None:
                    question.answer.set_exception(ConsoleError(*error))
                else:
                    question.answer.set_result(message.get("result"))
            self._later(self._send({"thanks": message["answer"]}))
        elif "thanks" in message:
            self._work.pop(message["thanks"], None)
        elif "open" in message:  # The answers that nobody waits for any more.
            for number in self._work.keys() - set(message["open"]):
                del self._work[number]
        elif "now" in message:
            self.behind = time.time() - message["now"]
        else:
            self._told(message)

    def _later(self, sending) -> None:
        task = asyncio.create_task(sending)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _do(self, number: int, op: str, given: dict) -> dict:
        asked_by = self._other
        try:
            answer = {"answer": number, "result": await self._serve(op, given)}
            _text(answer)
        except ConsoleError as error:
            answer = {"answer": number, "error": [error.code, error.message, error.details]}
        except Exception:
            _LOG.exception("A question of %s failed: %s", self.name, op)
            answer = {"answer": number, "error": [CONFLICT, "The other computer had an internal error.", {}]}
        if asked_by == self._other:  # Another process uses the same numbers for its own questions.
            await self._send(answer)
        return answer

    # -- questions -------------------------------------------------------

    def _wait(self, number: int, question: _Question) -> None:
        if question.patience is not None and question.timer is None:
            question.timer = asyncio.get_running_loop().call_later(question.patience, self._give_up, number)

    def _give_up(self, number: int) -> None:
        question = self._questions.pop(number, None)
        if question is not None:
            question.fail(ConsoleError(UNREACHABLE, f"{self.name} does not answer now.", {"offline": True}))

    async def ask(self, op: str, given: dict[str, Any], *, patience: float | None = PATIENCE_SECONDS) -> Any:
        """``patience`` counts only without a connection. ``None`` waits for as long as it takes."""
        self._number += 1
        number = self._number
        question = _Question(_text({"ask": number, "op": op, "with": given}),
                             asyncio.get_running_loop().create_future(), patience)
        self._questions[number] = question
        try:
            if self.connected.is_set():
                question.sent = True
                await self._send(question.message)
            if self._wire is None:
                self._wait(number, question)
            return await question.answer
        finally:
            question.calm()
            self._questions.pop(number, None)

    def tell(self, message: dict) -> None:
        """It is lost without a connection."""
        self._later(self._send(message))

    async def tell_now(self, message: dict) -> bool:
        return await self._send(message)
