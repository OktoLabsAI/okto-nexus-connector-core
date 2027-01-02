"""The side of the link that has the harnesses.

Terminals, answers and the address for the tools live here, so a lost connection
or a new Nexus process does not touch them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import re
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

from .errors import CONFLICT, NOT_FOUND, VALIDATION_ERROR, ConsoleError
from .harness import Launch
from .host import ConsoleHost, ToolKeys
from .link import Peer, Wire

#: Nothing asks for an answer or for a copied file after this time.
_KEEP_SECONDS = 30 * 24 * 3600
_TURN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
#: Nexus knows its own stop by this text. An earlier Connector has the same one.
STOPPED = "The answer was stopped on the other computer."
#: ``only_nexus`` stays on the computer of Nexus. An earlier Connector would also refuse a name that it does not know.
_LAUNCH = {item.name for item in fields(Launch)} - {"only_nexus"}


def launch_values(launch: Launch) -> dict[str, Any]:
    if launch.only_nexus:
        raise ConsoleError(VALIDATION_ERROR, "This session runs only on the computer of Nexus.")
    values = asdict(launch) | {"readable": list(launch.readable)}
    return {name: values[name] for name in values if name in _LAUNCH}


def read_launch(values: dict[str, Any]) -> Launch:
    if set(values) != _LAUNCH:
        raise ConsoleError(VALIDATION_ERROR, "Nexus and the Connector have different versions. Update both.")
    return Launch(**values | {"readable": tuple(values["readable"])})


class Machine:
    """Lends one ``ConsoleHost`` to one Nexus."""

    def __init__(self, home: Path, *, tools: ToolKeys) -> None:
        self.host = ConsoleHost(home, tools=tools)
        self.host.on_change(self._tell_terminals)
        #: The person removed this computer in Nexus.
        self.removed = asyncio.Event()
        #: ``False`` while the Connector stops: no terminal and no answer starts any more.
        self.accepts = True
        self.peer = Peer(self._serve, told=self._told, joined=self._tell_terminals, lost=self._end_streams)
        self._answers = Path(home) / "answers"
        self._turns: dict[str, asyncio.Task] = {}
        #: Nexus asked for them and did not stop them since.
        self._wanted: set[str] = set()
        self._streams: dict[int, asyncio.Task] = {}
        self._operations = {
            "harnesses": self.host.harnesses, "models": self.host.models, "folders": self.host.folders,
            "folder": self.host.folder, "sessions": self.host.sessions, "session": self.host.session,
            "inspect": self.host.inspect, "overview": self.host.overview, "opened": self.host.opened,
            "open": self._open, "reported": self.host.reported, "close": self.host.close,
            "deliver": self.host.deliver, "input": self._input, "resize": self._resize,
            "turn": self._turn, "turn_taken": self._turn_taken, "turn_stop": self._turn_stop,
            "has_file": self.host.has_file, "put_file": self._put_file}

    async def run(self, wire: Wire, other: str) -> None:
        await self.peer.run(wire, other)

    async def _serve(self, op: str, given: dict[str, Any]) -> Any:
        operation = self._operations.get(op)
        if operation is None:
            raise ConsoleError(CONFLICT, "This Connector cannot do that yet. Update it.")
        return await operation(**given)

    # -- terminals -------------------------------------------------------

    def _tell_terminals(self) -> None:
        self.peer.tell({"terminals": {agent_id: agent_id in self.host.live() for agent_id in self.host.running()}})

    def _check_accepts(self) -> None:
        if not self.accepts:
            raise ConsoleError(CONFLICT, "The Connector on that computer is stopping. Try again after it starts.")

    def busy(self) -> bool:
        """An answer is in work."""
        return any(not turn.done() for turn in self._turns.values())

    async def _open(self, launch: dict, columns: int, rows: int) -> None:
        self._check_accepts()
        await self.host.open(read_launch(launch), columns=columns, rows=rows)

    async def _input(self, agent_id: str, key: str, data: str) -> None:
        self.host.terminals.write(agent_id, key, base64.b64decode(data))

    async def _resize(self, agent_id: str, key: str, columns: int, rows: int) -> None:
        self.host.terminals.resize(agent_id, key, columns, rows)

    def _end_streams(self) -> None:
        for stream in self._streams.values():
            stream.cancel()
        self._streams.clear()

    def _told(self, message: dict) -> None:
        if "removed" in message:
            self.removed.set()
            self.peer.drop()
        elif "watch" in message:
            number = message["watch"]
            self._streams[number] = stream = asyncio.create_task(
                self._stream(number, message["agent"], message.get("after"), message.get("key")), name="console-stream")
            stream.add_done_callback(lambda task: self._streams.pop(number, None) if self._streams.get(number) is task else None)
        elif "leave" in message and (stream := self._streams.pop(message["leave"], None)) is not None:
            stream.cancel()

    async def _stream(self, number: int, agent_id: str, after: int | None, key: str | None) -> None:
        viewer = self.host.attach(agent_id, after=after, key=key)
        if viewer is None:
            await self.peer.tell_now({"stream": number, "event": {"type": "gone"}})
            return
        try:
            while True:
                item = await viewer.read()
                sent = {"data": base64.b64encode(item).decode()} if isinstance(item, bytes) else {"event": item}
                if not await self.peer.tell_now({"stream": number, **sent}):
                    return
                if isinstance(item, dict) and item["type"] in ("ended", "lagged"):
                    return
        finally:
            viewer.detach()

    # -- answers ---------------------------------------------------------

    def _answer_file(self, turn: str) -> Path:
        if not _TURN.fullmatch(turn):
            raise ConsoleError(VALIDATION_ERROR, "The answer has no valid identity.")
        return self._answers / f"{turn}.json"

    def _write(self, turn: str, answer: dict | None) -> None:
        self._answers.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._answer_file(turn)
        part = path.with_suffix(".part")
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as stream:
            json.dump(answer, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(part, path)

    def _saved(self, turn: str) -> tuple[bool, dict | None]:
        """Whether it started here before, and its answer."""
        try:
            return True, json.loads(self._answer_file(turn).read_text("utf-8"))
        except OSError:
            return False, None
        except ValueError:
            return True, None

    async def _turn(self, turn: str, launch: dict | None, prompt: str) -> dict[str, Any]:
        """It runs once for each identity, also when Nexus asks again. The answer stays until Nexus has it.
        Without a launch, Nexus only asks for one that it may have started before."""
        running = self._turns.get(turn)
        if running is None:
            self._wanted.add(turn)
            started, answer = await asyncio.to_thread(self._saved, turn)
            running = self._turns.get(turn)
            if running is None and answer is not None:
                return answer
            if running is None and started:
                raise ConsoleError(CONFLICT, "The Connector stopped before the harness finished.")
            if running is None and launch is None:
                raise ConsoleError(NOT_FOUND, "This answer did not start here.")
            if running is None:
                if turn not in self._wanted:  # The stop came together with the question.
                    raise ConsoleError(CONFLICT, STOPPED)
                self._check_accepts()
                running = self._turns[turn] = asyncio.create_task(self._run_turn(turn, read_launch(launch), prompt),
                                                                  name="console-turn")
        return await asyncio.shield(running)

    async def _run_turn(self, turn: str, launch: Launch, prompt: str) -> dict[str, Any]:
        try:
            await asyncio.to_thread(self._write, turn, None)
            answer = await self.host.run_turn(launch, prompt)
        except ConsoleError as error:
            answer = {"session": None, "error": [error.code, error.message, error.details]}
        except asyncio.CancelledError:
            answer = {"session": None, "error": [CONFLICT, STOPPED, {}]}
        await asyncio.to_thread(self._write, turn, answer)
        return answer

    async def _turn_taken(self, turn: str) -> None:
        """Nexus wrote down its end. One that still runs would do so for nobody, and nobody could stop it."""
        await self._turn_stop(turn)
        self._turns.pop(turn, None)
        with contextlib.suppress(OSError):
            self._answer_file(turn).unlink()

    async def _turn_stop(self, turn: str) -> None:
        self._wanted.discard(turn)
        running = self._turns.get(turn)
        if running is not None and not running.done():
            await asyncio.sleep(0)  # One that did not begin yet could not say that it was stopped.
            running.cancel()
            await asyncio.wait({running})

    # -- files -----------------------------------------------------------

    async def _put_file(self, place: str, item: str, name: str, offset: int, data: str, last: bool) -> str | None:
        return await self.host.put_file(place, item, name, offset, base64.b64decode(data), last=last)

    def clean(self) -> None:
        """Remove what Nexus never asked for again. Call it before the first connection."""
        oldest = time.time() - _KEEP_SECONDS
        for pattern in ("answers/*", "files/*/*/*"):
            for path in self._answers.parent.glob(pattern):
                with contextlib.suppress(OSError):
                    if path.is_file() and path.stat().st_mtime < oldest:
                        path.unlink()
                        if pattern.startswith("files"):
                            path.parent.rmdir()

    async def shutdown(self) -> None:
        for turn in list(self._turns):
            await self._turn_stop(turn)
        self.peer.forget()
        await self.host.shutdown()
