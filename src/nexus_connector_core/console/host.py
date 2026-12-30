"""The console operations of one computer.

Every argument and every result can be written as JSON, except the output of a
terminal. Times are seconds of the clock of this computer. ``remote.RemoteHost``
has the same operations for another computer.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Protocol

from .activity import IDLE, OFF, OPEN, WORKING, terminal_state
from .errors import CONFLICT, VALIDATION_ERROR, ConsoleError
from .folders import list_folders
from .harness import (
    HARNESS_LABELS,
    WITH_COMPANION,
    Launch,
    harness_arguments,
    harness_models,
    model_questions,
    turn_answer,
    turn_session,
    validate_harness,
)
from .inboxes import PosixConsoleInboxes
from .installed import InstalledHarnesses
from .questions import PosixHarnessQuestions
from .reports import ReportedConversations
from .sessions import StoredSessions
from .terminals import PosixTerminals, Viewer
from .turns import PosixHarnessTurns

_CHECK_SECONDS = 1.0
_PLACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_NAME_BYTES = 200


class ToolKeys(Protocol):
    """How a harness reaches the Nexus tools as its agent."""

    def issue(self, agent_id: str) -> tuple[str, str]:
        """``(address, key)`` for one process."""

    def revoke(self, key: str | None) -> None: ...


class ConsoleHost:
    def __init__(self, home: Path, *, tools: ToolKeys) -> None:
        folder = Path(home) / "consoles"
        self.installed = InstalledHarnesses()
        self.terminals = PosixTerminals()
        self.reports = ReportedConversations(folder)
        self.inboxes = PosixConsoleInboxes(folder)
        self.questions = PosixHarnessQuestions()
        self.stored = StoredSessions()
        self.turns = PosixHarnessTurns()
        self._files = Path(home) / "files"
        self._tools = tools
        self._changed: Callable[[], None] = lambda: None
        # The last message that entered each open terminal, and when.
        self._entered: dict[str, tuple[Any, float]] = {}
        # The messages that each open terminal has. After a lost answer, Nexus sends the same one again.
        self._marks: dict[str, set[Any]] = {}
        self._delivering: dict[str, asyncio.Lock] = {}
        # Open terminals that can receive a message. Other threads read it.
        self._live: frozenset[str] = frozenset()

    # -- what is installed -----------------------------------------------

    async def harnesses(self) -> dict[str, dict[str, Any]]:
        def read():
            return {harness: {"available": self.installed.executable(harness) is not None,
                              "version": self.installed.version(harness)} for harness in HARNESS_LABELS}

        return await asyncio.to_thread(read)

    def _program(self, harness: str) -> str:
        program = self.installed.executable(harness)
        if program is None:
            raise ConsoleError(CONFLICT, f"{HARNESS_LABELS[harness]} was not found on this machine. Install it and "
                               "try again.")
        return program

    async def models(self, harness: str) -> dict[str, Any]:
        """What the installed harness offers now, for this person's account."""
        harness = validate_harness(harness)
        program = await asyncio.to_thread(self._program, harness)
        arguments, requests = model_questions(harness)
        # The companion is only for an agent. A question goes to the program itself.
        answers = await self.questions.ask(command=(program, *arguments), requests=requests)
        try:
            return harness_models(harness, answers)
        except (KeyError, TypeError, AttributeError) as error:
            raise ConsoleError(CONFLICT, f"{HARNESS_LABELS[harness]} did not list its models.") from error

    async def folders(self, path: str | None = None, *, hidden: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(list_folders, path, hidden=hidden)

    async def folder(self, path: str | None) -> str:
        """The real path of a project folder that exists."""
        def read():
            folder = os.path.expanduser(str(path or "").strip())
            if not os.path.isabs(folder) or "\0" in folder:
                raise ConsoleError(VALIDATION_ERROR, "Enter the full path of the project folder.")
            if not os.path.isdir(folder):
                raise ConsoleError(VALIDATION_ERROR, "The project folder does not exist.")
            return os.path.realpath(folder)

        return await asyncio.to_thread(read)

    # -- sessions that the person started ---------------------------------

    async def sessions(self, harness: str) -> dict[str, Any]:
        harness = validate_harness(harness)

        def read():
            found, more = self.stored.recent(harness)
            opened = self.stored.open_now(harness)
            return {"more": more, "sessions": [
                asdict(session) | {"used_at": used, "open": None if opened is None else session.session_id in opened}
                for session, used in found]}

        return await asyncio.to_thread(read)

    async def session(self, harness: str, session_id: str) -> dict[str, Any] | None:
        harness = validate_harness(harness)

        def read():
            found = self.stored.find(harness, session_id)
            return None if found is None else asdict(found) | {
                "open": found.session_id in (self.stored.open_now(harness) or ())}

        return await asyncio.to_thread(read)

    # -- conversations of an agent -----------------------------------------

    async def inspect(self, agent_id: str, harness: str, folder: str, conversations: list[str]) -> dict[str, Any]:
        """What Nexus must know before it chooses a conversation.

        ``report`` is ``[conversation, time]`` that the harness told last in this
        folder. ``kept``: the harness has the history. ``spent``: it refuses this
        identity for a new conversation.
        """
        harness = validate_harness(harness)

        def read():
            report = self.reports.read(agent_id)
            if report is not None and os.path.realpath(report[1]) != folder:
                report = None
            known = dict.fromkeys([*conversations, *([report[0]] if report else [])])
            return {"program": self.installed.executable(harness) is not None, "folder": os.path.isdir(folder),
                    "report": [report[0], report[2]] if report else None,
                    "kept": [item for item in known if self.installed.has_history(harness, item, folder)],
                    "spent": [item for item in known if self.installed.spent(harness, item)]}

        return await asyncio.to_thread(read)

    async def overview(self, agents: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """The terminal and the kept conversations of each agent: ``{agent: {harness, folder, conversations}}``."""
        def read():
            return {agent_id: self._state(agent_id) | {
                        "kept": [item for item in agent["conversations"]
                                 if self.installed.has_history(agent["harness"], item, agent["folder"])]}
                    for agent_id, agent in agents.items()}

        return await asyncio.to_thread(read)

    def _state(self, agent_id: str) -> dict[str, Any]:
        signals = self.terminals.signals(agent_id)
        state, since, typed, entered = OFF, None, None, None
        if signals is not None:
            entered, told = self._entered.get(agent_id), self.reports.state(agent_id)
            reports = ([told] if told else []) + ([(WORKING, entered[1])] if entered else [])
            state, since = terminal_state(reports, output_at=signals[0], input_at=signals[1], now=time.time())
            typed = self.reports.request(agent_id) if state not in (IDLE, OPEN) else None
        return {"open": self.current(agent_id), "state": state, "since": since,
                "typed": list(typed) if typed else None, "entered": list(entered) if entered else None}

    # -- terminal --------------------------------------------------------

    def on_change(self, callback: Callable[[], None]) -> None:
        """Called when a terminal opened or ended."""
        self._changed = callback

    def live(self) -> frozenset[str]:
        """Agents whose open terminal can receive a message."""
        return self._live

    def running(self) -> frozenset[str]:
        return self.terminals.running()

    def current(self, agent_id: str) -> str | None:
        """The conversation in the live terminal. The person can change it there."""
        opened = self.terminals.current(agent_id)
        report = self.reports.read(agent_id) if opened is not None else None
        return report[0] if report is not None else opened

    async def opened(self, agent_id: str) -> str | None:
        return await asyncio.to_thread(self.current, agent_id)

    def _prepare(self, launch: Launch) -> tuple[tuple[str, ...], dict[str, str], str | None]:
        """``(command, environment, key)``"""
        program = self._program(launch.harness)
        if not os.path.isdir(launch.folder):
            raise ConsoleError(CONFLICT, "The project folder of this agent is unavailable.")
        if launch.session is not None:
            self.reports.forget(launch.agent_id)
        if launch.received is not None:
            launch = replace(launch, readable=(*launch.readable, self.received(launch.received)))
        arguments = harness_arguments(launch, extension=self.installed.extension(launch.harness))
        environment = {} if launch.turn else {"OKTO_CONSOLE_SESSION": self.reports.prepare(launch.agent_id)}
        if launch.harness in WITH_COMPANION and launch.session is not None:
            environment["OKTO_CONSOLE_FOLDER"] = self.reports.folder(launch.agent_id)
        key = None
        if launch.tools:
            address, key = self._tools.issue(launch.agent_id)
            environment |= {"OKTO_CONSOLE_URL": address, "OKTO_CONSOLE_KEY": key}
            if launch.only_nexus:
                environment["OKTO_CONSOLE_ONLY"] = "1"
            if not launch.turn:
                environment |= self.inboxes.prepare(launch.agent_id)
        return (*self.installed.command(launch.harness, program), *arguments), environment, key

    async def open(self, launch: Launch, *, columns: int, rows: int) -> None:
        """Start a terminal. It replaces the one that this agent has open."""
        agent_id = launch.agent_id
        await self.terminals.close(agent_id)
        command, environment, key = await asyncio.to_thread(self._prepare, launch)

        def ended():
            self._live -= {agent_id}
            self._entered.pop(agent_id, None)
            self._marks.pop(agent_id, None)
            self.reports.end(agent_id)
            self.inboxes.release(agent_id)
            self._tools.revoke(key)
            self._changed()

        try:
            if key is not None:
                self._live |= {agent_id}
            await self.terminals.start(agent_id, launch.session, command=command, directory=launch.folder,
                                       columns=columns, rows=rows, environment=environment, on_end=ended)
        except BaseException:
            self._live -= {agent_id}
            self._tools.revoke(key)
            raise
        self._changed()

    async def reported(self, agent_id: str, session: str) -> list | None:
        """Wait until the harness of this terminal tells its conversation: ``[conversation, folder]``."""
        while self.terminals.current(agent_id) == session:
            report = await asyncio.to_thread(self.reports.read, agent_id)
            if report is not None:
                return [report[0], os.path.realpath(report[1])]
            await asyncio.sleep(_CHECK_SECONDS)
        return None

    async def close(self, agent_id: str) -> bool:
        return await self.terminals.close(agent_id)

    def attach(self, agent_id: str, *, after: int | None = None, key: str | None = None) -> Viewer | None:
        return self.terminals.attach(agent_id, after=after, key=key)

    async def deliver(self, agent_id: str, text: str, mark: Any = None) -> bool:
        """``False`` when the harness cannot receive now, for example while it starts.
        ``mark`` tells later which message entered last. A terminal takes the same mark once."""
        async with self._delivering.setdefault(agent_id, asyncio.Lock()):
            if mark is not None and mark in self._marks.get(agent_id, ()):
                return True
            since = time.time()
            sent = agent_id in self._live and await asyncio.to_thread(self.inboxes.send, agent_id, text)
            if sent and agent_id in self._live:
                self._entered[agent_id] = (mark, since)
                if mark is not None:
                    self._marks.setdefault(agent_id, set()).add(mark)
            return bool(sent)

    # -- one request without a terminal -----------------------------------

    async def run_turn(self, launch: Launch, prompt: str) -> dict[str, Any]:
        """``session`` is the identity that the harness gave. Then there is an ``answer`` or an ``error``."""
        command, environment, key = await asyncio.to_thread(self._prepare, launch)
        try:
            output, code = await self.turns.run(command=command, directory=launch.folder, prompt=prompt,
                                                environment=environment)
        finally:
            self._tools.revoke(key)
        result = {"session": turn_session(launch.harness, output)}
        try:
            return result | {"answer": turn_answer(launch.harness, output, code)}
        except ConsoleError as error:
            return result | {"error": [error.code, error.message, error.details]}

    # -- files that came with a message ------------------------------------

    def received(self, place: str) -> str:
        """The folder of the files that came for one project. A harness can read all of it."""
        if not _PLACE.fullmatch(place):
            raise ConsoleError(VALIDATION_ERROR, "The place of the file is not valid.")
        return str(self._files / place) + os.sep

    def _received(self, place: str, item: str, name: str) -> Path:
        clean = re.sub(r"[\x00-\x1f/\\:]", "_", name).strip(" .") or "file"
        while len(clean.encode()) > _NAME_BYTES:
            stem, suffix = os.path.splitext(clean)
            clean = stem[:-1] + suffix if len(stem) > 1 else clean[:-1]
        if not _PLACE.fullmatch(item):
            raise ConsoleError(VALIDATION_ERROR, "The identity of the file is not valid.")
        return Path(self.received(place)) / item / clean

    async def has_file(self, place: str, item: str, name: str, size: int) -> str | None:
        """The path of a file that arrived complete before."""
        def read():
            path = self._received(place, item, name)
            return str(path) if path.is_file() and path.stat().st_size == size else None

        return await asyncio.to_thread(read)

    async def put_file(self, place: str, item: str, name: str, offset: int, data: bytes, *, last: bool) -> str | None:
        """One part, in order. The path arrives with the last one."""
        def write():
            path = self._received(place, item, name)
            part = path.with_name(path.name + ".part")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if offset == 0 else 0) | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(part, flags, 0o600), "wb") as stream:
                if stream.seek(0, os.SEEK_END) != offset:
                    raise ConsoleError(CONFLICT, "The file did not arrive in order.")
                stream.write(data)
            if last:
                os.replace(part, path)
            return str(path) if last else None

        return await asyncio.to_thread(write)

    async def shutdown(self) -> None:
        await self.terminals.shutdown()
