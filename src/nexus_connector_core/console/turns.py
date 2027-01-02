"""Run one harness request without a terminal."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

from .errors import CONFLICT, CONTENT_TOO_LARGE, ConsoleError
from .installed import terminal_environment

_OUTPUT_BYTES = 8 * 1024 * 1024
_ERROR_BYTES = 2000
_STOP_SECONDS = 3.0
#: How long the end of the harness can stay unseen while another program keeps its output open.
_LOOK_SECONDS = 1.0


class PosixHarnessTurns:
    def __init__(self, seconds: float | None = None) -> None:
        #: ``None``: an answer takes as long as it needs. Who waits for it can cancel it.
        self._seconds = seconds

    async def run(self, *, command, directory, prompt, environment):
        if os.name != "posix":
            raise ConsoleError(CONFLICT, "Agents do not answer messages on Windows yet.", {})
        try:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=directory, env=terminal_environment() | environment, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except OSError as error:
            raise ConsoleError(CONFLICT, "The harness could not start on this machine.",
                                 {"reason": error.strerror}) from error
        output = bytearray()
        errors = asyncio.create_task(_last_words(process.stderr))
        reading = asyncio.create_task(_read(process.stdout, output))
        writing = asyncio.create_task(_write(process.stdin, prompt))
        try:
            async with asyncio.timeout(self._seconds):
                code = await _end(process, reading)
                await stop_group(process)
                await asyncio.wait({reading}, timeout=_STOP_SECONDS)
                if reading.done():
                    reading.result()
                text = output.decode("utf-8", "replace")
                if code and not text.strip():  # A harness that cannot start says why only here.
                    with contextlib.suppress(TimeoutError):
                        text = await asyncio.wait_for(asyncio.shield(errors), _STOP_SECONDS)
                return text, code
        except TimeoutError as error:
            raise ConsoleError(CONFLICT, "The harness did not finish in time.", {}) from error
        finally:
            await asyncio.shield(stop_group(process))
            for task in (errors, reading, writing):
                task.cancel()


async def _write(stream, prompt: str) -> None:
    """A harness can end before it read a long prompt, and a program that it left can keep the input open."""
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        stream.write(prompt.encode("utf-8", "replace"))
        await stream.drain()
    stream.close()


async def _read(stream, output: bytearray) -> None:
    while data := await stream.read(64 * 1024):
        output += data
        if len(output) > _OUTPUT_BYTES:
            raise ConsoleError(CONTENT_TOO_LARGE, "The harness printed too much text.", {})


async def _end(process, reading: asyncio.Task) -> int:
    """The exit code. The end of the output does not tell enough: a program that the harness started and left,
    for example a server, can keep it open for ever. Before Python 3.13, ``wait`` waits for that too."""
    waiting = asyncio.create_task(process.wait())
    try:
        while process.returncode is None:
            await asyncio.wait({waiting}, timeout=_LOOK_SECONDS)
            if reading.done():
                reading.result()  # Raises when it was too much.
        return process.returncode
    finally:
        waiting.cancel()


async def _last_words(stream) -> str:
    """The end of what the harness wrote as errors. It always reads, so the harness never waits."""
    kept = b""
    while data := await stream.read(64 * 1024):
        kept = (kept + data)[-_ERROR_BYTES:]
    return kept.decode("utf-8", "replace")


async def stop_group(process) -> None:
    """The harness leads its own process group, so its tools stop too."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, number)
        if process.returncode is not None:
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_STOP_SECONDS):
                await process.wait()
