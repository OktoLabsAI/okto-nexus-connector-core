"""Quiet sessions leave the shared threads of asyncio free. A small computer has only six of them."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from nexus_connector_core.mcp_owned_stdio import owned_stdio
from nexus_connector_core.native.runtime_bridge import CopiedAdapterSession
from test_native_runtime_bridge import FakeCopiedConnector, context


class Quiet(FakeCopiedConnector):
    """A harness that says nothing until its session ends."""

    def __init__(self):
        super().__init__()
        self.ended = threading.Event()

    def events(self):
        self.ended.wait(20)
        yield from ()

    def send(self, session, command):
        super().send(session, command)
        self.ended.set()


def test_open_sessions_can_be_closed_with_few_shared_threads():
    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        native = [Quiet() for _ in range(3)]
        sessions = [CopiedAdapterSession(item, SimpleNamespace(session_id="native", metadata={}, harness_kind="codex"),
                                         session_id="session", stream_epoch="epoch", context=context())
                    for item in native]

        async def read(session):
            async for _ in session.events():
                pass
        readers = [asyncio.create_task(read(session)) for session in sessions]
        await asyncio.sleep(.1)
        try:
            assert await asyncio.wait_for(asyncio.to_thread(int), 2) == 0
            await asyncio.wait_for(asyncio.gather(*(session.close() for session in sessions)), 5)
            await asyncio.wait_for(asyncio.gather(*readers), 5)
        finally:
            for item in native:
                item.ended.set()
    asyncio.run(run())


@pytest.mark.skipif(sys.platform not in ("darwin", "linux", "win32"), reason="Needs an owned process.")
def test_mcp_server_leaves_the_shared_threads_free(tmp_path):
    async def run():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(2))
        entry, owned = {"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]}, set()
        async with owned_stdio(entry, cwd=str(tmp_path), env=dict(os.environ), owned=owned):
            await asyncio.sleep(.1)
            try:
                assert await asyncio.wait_for(asyncio.to_thread(int), 2) == 0
            except TimeoutError:
                for process in owned:
                    process.kill()
                raise
        assert not owned
    asyncio.run(run())
