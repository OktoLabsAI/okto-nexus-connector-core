"""Events that were read never stop a session, however long it runs."""
import asyncio
import sqlite3

import pytest

from nexus_connector_core import CoreError, EventCursor, OperationKey, RuntimeEvent
from nexus_connector_core.journal import JournalLimits, SQLiteJournal

CURSOR = EventCursor("srv", "exe", "session", "epoch")
MEGABYTE = 1024 * 1024


async def read(journal, size, category="text_delta"):
    """One event that arrives and is acknowledged at once."""
    saved = await journal.record_event(RuntimeEvent(
        "srv", "exe", "session", "epoch", 0, category, "native.output", {"text": "x" * size}))
    assert await journal.acknowledge_events(CURSOR, saved.sequence) == saved.sequence


def test_a_large_event_fits_after_many_small_ones(tmp_path):
    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db", limits=JournalLimits(
            session_event_bytes=MEGABYTE, session_reserved_bytes=64 * 1024))
        for _ in range(4000):
            await read(journal, 200)
        for _ in range(4):
            await read(journal, 400_000)
        journal.close()
    asyncio.run(run())


@pytest.mark.parametrize("limits", [
    dict(session_event_rows=300, session_reserved_rows=20),
    dict(session_event_bytes=60_000, session_reserved_bytes=4_000),
])
def test_critical_events_fit_after_the_reserve_is_used(tmp_path, limits):
    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db", limits=JournalLimits(**limits))
        for _ in range(250):
            await read(journal, 40)
        for _ in range(400):
            await read(journal, 40, "turn_state")
        await read(journal, 40_000, "turn_state")
        journal.close()
    asyncio.run(run())


def test_critical_event_still_stops_when_nothing_was_read(tmp_path):
    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db", limits=JournalLimits(
            session_event_rows=5, session_reserved_rows=1))
        event = RuntimeEvent("srv", "exe", "session", "epoch", 0, "turn_state", "native", {})
        for _ in range(5):
            await journal.record_event(event)
        with pytest.raises(CoreError, match="JOURNAL_FULL"):
            await journal.record_event(event)
        assert [item.sequence async for item in journal.events(CURSOR)] == [1, 2, 3, 4, 5]
        journal.close()
    asyncio.run(run())


def test_the_file_of_removed_events_leaves_room_for_new_ones(tmp_path):
    """SQLite does not make the file smaller. Its free pages take the next events."""
    async def run():
        limits = JournalLimits(max_storage_bytes=8 * MEGABYTE, reserved_storage_bytes=MEGABYTE)
        journal = SQLiteJournal(tmp_path / "journal.db", limits=limits)
        for _ in range(100):
            await read(journal, 100_000)
        while (await journal.compact_acked(max_rows=4096))[0]:
            pass
        journal.close()
        journal = SQLiteJournal(tmp_path / "journal.db", limits=limits)
        status = await journal.storage_status()
        assert status.database_bytes > 5 * MEGABYTE
        assert status.free_pages > status.page_count * .9
        for _ in range(4):
            await read(journal, 2 * MEGABYTE)
        _, fresh = await journal.admit(OperationKey("srv", "exe", "new"), "hash", "session" * 100_000)
        assert fresh
        assert (await journal.storage_status()).database_bytes <= limits.max_storage_bytes
        journal.close()
    asyncio.run(run())


def test_removal_does_not_use_the_reserve_of_the_wal_while_a_reader_holds_it(tmp_path):
    """Each removal makes the WAL larger. Only a checkpoint makes it smaller, and the reader forbids it."""
    async def run():
        journal = SQLiteJournal(tmp_path / "journal.db")
        for _ in range(3000):
            await read(journal, 600)
        journal.close()
        journal = SQLiteJournal(tmp_path / "journal.db", limits=JournalLimits(
            max_wal_bytes=2 * MEGABYTE, reserved_wal_bytes=MEGABYTE))
        await journal.checkpoint_wal()
        reader = sqlite3.connect(tmp_path / "journal.db")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM events").fetchone()
        try:
            with pytest.raises(CoreError, match="JOURNAL_FULL"):
                for _ in range(100):
                    await read(journal, 40_000)
            assert (await journal.storage_status()).wal_bytes < 1.1 * MEGABYTE
            await read(journal, 600, "turn_state")
        finally:
            reader.close()
        await read(journal, 40_000)
        journal.close()
    asyncio.run(run())
