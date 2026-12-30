"""``ConsoleHost`` on another computer, as Nexus uses it."""

from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from .activity import OFF, OPEN, STATES
from .errors import UNREACHABLE, ConsoleError
from .harness import Launch
from .link import Peer, Wire
from .machine import launch_values
from .terminals import VIEWER_BYTES

#: One part of a file. A larger one would hold back what a person types.
FILE_PART = 256 * 1024
_LOOK_SECONDS = 3.0
#: The year 5138. Later ones, and those that are no number, are not a time.
_LAST_TIME = 1e11


class RemoteViewer:
    """A window on a terminal of the other computer. It stays while the connection is away."""

    def __init__(self, host: RemoteHost, number: int, agent_id: str) -> None:
        self._host = host
        self._number = number
        self.agent_id = agent_id
        self.key: str | None = None
        self.position: int | None = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._pending = 0
        self._away = False

    async def read(self) -> bytes | dict:
        item = await self._queue.get()
        if isinstance(item, bytes):
            self._pending -= len(item)
        return item

    def write(self, data: bytes) -> None:
        self._host.send(self, "input", data=base64.b64encode(data).decode())

    def resize(self, columns: int, rows: int) -> None:
        self._host.send(self, "resize", columns=columns, rows=rows)

    def detach(self) -> None:
        self._host.leave(self._number)

    # -- called by the host ----------------------------------------------

    def away(self) -> None:
        if not self._away:
            self._away = True
            self._queue.put_nowait({"type": "waiting"})

    def output(self, data: bytes) -> None:
        if self._pending + len(data) > VIEWER_BYTES:  # As for a window on this computer.
            self.detach()
            self._queue.put_nowait({"type": "lagged"})
            return
        self._pending += len(data)
        self.position += len(data)
        self._queue.put_nowait(data)

    def event(self, event: dict) -> None:
        if event["type"] != "start":
            self._queue.put_nowait(event)
            return
        self._away = False
        self.key, self.position = event["terminal"], event["position"]
        # The window already has everything before this position.
        self._queue.put_nowait({"type": "resumed"} if event["resumed"] else event)


class RemoteHost:
    """The operations of ``ConsoleHost``. Each error says which computer did not answer."""

    def __init__(self, name: str, serve: Callable[[str, dict], Any]) -> None:
        self.peer = Peer(serve, name=name, told=self._told, joined=self._joined, lost=self._lost)
        self._changed: Callable[[], None] = lambda: None
        self._terminals: dict[str, bool] = {}
        self._viewers: dict[int, RemoteViewer] = {}
        self._number = 0
        self._sending: set[asyncio.Task] = set()
        self._copying: WeakValueDictionary[tuple[str, str, str], asyncio.Lock] = WeakValueDictionary()

    @property
    def name(self) -> str:
        return self.peer.name

    @property
    def online(self) -> bool:
        return self.peer.connected.is_set()

    async def run(self, wire: Wire, other: str) -> None:
        await self.peer.run(wire, other)

    def _joined(self) -> None:
        for number, viewer in self._viewers.items():
            self._watch(number, viewer)
        self._changed()

    def _lost(self) -> None:
        for viewer in self._viewers.values():
            viewer.away()
        self._changed()

    def _told(self, message: dict) -> None:
        if "terminals" in message:
            self._terminals = {str(agent_id): receives is True for agent_id, receives in message["terminals"].items()}
            self._changed()
        elif "stream" in message and (viewer := self._viewers.get(message["stream"])) is not None:
            if "event" in message:
                viewer.event(message["event"])
            else:
                viewer.output(base64.b64decode(message["data"]))

    # -- what ConsoleHost has --------------------------------------------

    def on_change(self, callback: Callable[[], None]) -> None:
        self._changed = callback

    def live(self) -> frozenset[str]:
        """What the other computer told last. The terminals stay open while it is away."""
        return frozenset(agent_id for agent_id, receives in self._terminals.items() if receives)

    def running(self) -> frozenset[str]:
        return frozenset(self._terminals)

    async def _look(self, op: str, **given) -> Any:
        """For a page that asks again soon. It does not wait for a computer that is away."""
        if not self.online:
            raise ConsoleError(UNREACHABLE, f"{self.name} is not connected now.", {"offline": True})
        try:
            async with asyncio.timeout(_LOOK_SECONDS):
                return await self.peer.ask(op, given)
        except TimeoutError as error:
            raise ConsoleError(UNREACHABLE, f"{self.name} does not answer now.", {"offline": True}) from error

    def _here(self, epoch: float | None) -> float | None:
        """A time of the other clock, on this one."""
        if epoch is None:
            return None
        if not isinstance(epoch, (int, float)) or not 0 <= epoch + self.peer.behind < _LAST_TIME:
            raise self._strange()
        return epoch + self.peer.behind

    def _strange(self) -> ConsoleError:
        return ConsoleError(UNREACHABLE, f"{self.name} sent an answer that is not valid.", {"offline": True})

    async def harnesses(self):
        return await self._look("harnesses") if self.online else {}

    async def models(self, harness):
        return await self.peer.ask("models", {"harness": harness})

    async def folders(self, path=None, *, hidden=False):
        return await self.peer.ask("folders", {"path": path, "hidden": hidden})

    async def folder(self, path):
        return await self.peer.ask("folder", {"path": path})

    async def sessions(self, harness):
        found = await self.peer.ask("sessions", {"harness": harness})
        for session in found["sessions"]:
            session["used_at"] = self._here(session["used_at"])
        return found

    async def session(self, harness, session_id):
        return await self.peer.ask("session", {"harness": harness, "session_id": session_id})

    async def inspect(self, agent_id, harness, folder, conversations):
        facts = await self.peer.ask("inspect", {"agent_id": agent_id, "harness": harness, "folder": folder,
                                                "conversations": conversations})
        if facts["report"]:
            facts["report"][1] = self._here(facts["report"][1])
        return facts

    async def overview(self, agents):
        told = await self._look("overview", agents=agents)
        try:  # This goes into one list with the agents of the other computers.
            found = {agent_id: told[agent_id] for agent_id in agents if agent_id in told}
            for state in found.values():
                if (state["state"] not in (*STATES, OPEN, OFF) or not isinstance(state["open"], (str, type(None)))
                        or not all(isinstance(item, str) for item in state["kept"])):
                    raise self._strange()
                state["since"] = self._here(state["since"])
                for item in (state["typed"], state["entered"]):
                    if item:
                        item[0], item[1] = str(item[0]), self._here(item[1])
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            raise self._strange() from error
        return found

    async def opened(self, agent_id):
        return await self.peer.ask("opened", {"agent_id": agent_id})

    async def open(self, launch: Launch, *, columns, rows):
        await self.peer.ask("open", {"launch": launch_values(launch), "columns": columns, "rows": rows})

    async def reported(self, agent_id, session):
        return await self.peer.ask("reported", {"agent_id": agent_id, "session": session}, patience=None)

    async def close(self, agent_id):
        return await self.peer.ask("close", {"agent_id": agent_id})

    async def deliver(self, agent_id, text, mark=None):
        return await self.peer.ask("deliver", {"agent_id": agent_id, "text": text, "mark": mark})

    # -- windows ---------------------------------------------------------

    def attach(self, agent_id: str) -> RemoteViewer:
        """The first event tells whether there is a terminal: ``start`` or ``gone``."""
        self._number += 1
        viewer = self._viewers[self._number] = RemoteViewer(self, self._number, agent_id)
        if self.online:
            self._watch(self._number, viewer)
        else:
            viewer.away()
        return viewer

    def _watch(self, number: int, viewer: RemoteViewer) -> None:
        self.peer.tell({"watch": number, "agent": viewer.agent_id, "after": viewer.position, "key": viewer.key})

    def leave(self, number: int) -> None:
        if self._viewers.pop(number, None) is not None:
            self.peer.tell({"leave": number})

    def send(self, viewer: RemoteViewer, op: str, **given) -> None:
        """What a person types. Without a connection it is not kept, because they do not see it."""
        if self.online and viewer.key is not None:
            task = asyncio.create_task(self._typed(op, {"agent_id": viewer.agent_id, "key": viewer.key, **given}))
            self._sending.add(task)
            task.add_done_callback(self._sending.discard)

    async def _typed(self, op: str, given: dict) -> None:
        try:
            await self.peer.ask(op, given)
        except ConsoleError:
            pass

    # -- answers ---------------------------------------------------------

    async def turn(self, turn: str, launch: Launch | None, prompt: str) -> dict[str, Any]:
        """It waits for as long as it takes. The other computer runs it once and keeps the answer."""
        given = {"turn": turn, "launch": launch and launch_values(launch), "prompt": prompt}
        while True:
            try:
                return await self.peer.ask("turn", given, patience=None)
            except ConsoleError as error:
                if not error.details.get("restarted"):
                    raise

    async def turn_taken(self, turn: str) -> None:
        await self.peer.ask("turn_taken", {"turn": turn}, patience=None)

    async def turn_stop(self, turn: str) -> None:
        """A computer that is away stops it when it returns."""
        await self.peer.ask("turn_stop", {"turn": turn}, patience=None)

    # -- files -----------------------------------------------------------

    async def send_file(self, place: str, item: str, name: str, path: str) -> str:
        """Copy a file of this computer. Returns its path on the other one."""
        lock = self._copying.setdefault((place, item, name), asyncio.Lock())
        async with lock:  # Two agents can receive the same file at the same time.
            return await self._copy({"place": place, "item": item, "name": name}, path)

    async def _copy(self, where: dict[str, str], path: str) -> str:
        size = await asyncio.to_thread(lambda: os.stat(path).st_size)
        known = await self.peer.ask("has_file", {**where, "size": size})
        if known is not None:
            return known
        for offset in range(0, max(size, 1), FILE_PART):
            data = await asyncio.to_thread(_part, path, offset)
            arrived = await self.peer.ask("put_file", {**where, "offset": offset, "last": offset + FILE_PART >= size,
                                                       "data": base64.b64encode(data).decode()})
        return arrived


def _part(path: str, offset: int) -> bytes:
    with Path(path).open("rb") as stream:
        stream.seek(offset)
        return stream.read(FILE_PART)
