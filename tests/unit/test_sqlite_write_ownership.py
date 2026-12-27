"""SQLite transaction ownership and cancellation against a real database."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from src.db.models import FileRecord, FileType

VIDEO = "video000123"


async def test_conflicting_writer_waits_and_nested_create_reuses_owner(test_db):
    await test_db.get_or_create_video_resource(VIDEO)
    written, competing, release = (asyncio.Event() for _ in range(3))
    audio = FileRecord("first", VIDEO, FileType.AUDIO, "audio.m4a", "audio.m4a")

    async def owner():
        async with test_db.transaction():
            await test_db.create_file(audio)
            written.set()
            await release.wait()

    async def contender():
        competing.set()
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint"):
            async with test_db.transaction():
                assert release.is_set()
                await test_db.create_file(replace(audio, id="second", quality="320"))

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        group.create_task(owner())
        await written.wait()
        # The nested create must not have committed on the shared connection.
        with closing(sqlite3.connect(test_db.db_path, timeout=0)) as observer:
            assert observer.execute("SELECT id FROM files").fetchall() == []
        group.create_task(contender())
        await competing.wait()
        release.set()

    assert [row.id for row in await test_db.get_files_by_video(VIDEO)] == [audio.id]


async def test_transaction_reserves_sqlite_writer_before_first_statement(test_db):
    with closing(sqlite3.connect(test_db.db_path, timeout=0)) as other:
        async with test_db.transaction():
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                other.execute("BEGIN IMMEDIATE")
        other.execute("BEGIN IMMEDIATE")
        other.rollback()


@pytest.mark.parametrize("boundary", ["commit", "rollback", "rollback_after_exception"])
async def test_repeated_cancellation_does_not_interrupt_transaction_end(test_db, monkeypatch, boundary):
    connection = test_db._connection
    assert connection is not None
    operation = "commit" if boundary == "commit" else "rollback"
    original = getattr(connection, operation)
    written, ending, release, finished = (asyncio.Event() for _ in range(4))
    ready_to_write = asyncio.Event()
    hold_body = asyncio.Event()
    failure = ValueError("body failed")

    async def pause_transaction_end():
        ending.set()
        await release.wait()
        await original()
        finished.set()

    async def writer():
        async with test_db.transaction():
            # Nested commits must not run before the outer boundary.
            await test_db.get_or_create_video_resource(VIDEO)
            written.set()
            if boundary == "rollback":
                await hold_body.wait()
            elif boundary == "rollback_after_exception":
                raise failure

    async def next_writer():
        ready_to_write.set()
        async with test_db.transaction():
            assert finished.is_set()
            await test_db.get_or_create_video_resource("next-writer")

    monkeypatch.setattr(connection, operation, pause_transaction_end)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        # Catch the result in this task so a body exception is asserted explicitly.
        async def check_result():
            if boundary == "rollback_after_exception":
                with pytest.raises(ValueError) as raised:
                    await writer()
                assert raised.value is failure
            else:
                with pytest.raises(asyncio.CancelledError):
                    await writer()

        owner = group.create_task(check_result())
        await written.wait()
        if boundary == "rollback":
            owner.cancel()
        await ending.wait()
        group.create_task(next_writer())
        await ready_to_write.wait()
        try:
            for _ in range(2):
                assert owner.cancel()
                await asyncio.sleep(0)  # Deliver each cancellation at the gated boundary.
                assert not owner.done()
        finally:
            release.set()

    assert not connection.in_transaction
    assert (await test_db.get_video_resource(VIDEO) is not None) == (boundary == "commit")
    assert await test_db.get_video_resource("next-writer") is not None


@pytest.mark.parametrize("fetch_kind", ["fetchone", "fetchall"])
async def test_read_consumes_cursor_before_next_write(test_db, monkeypatch, fetch_kind):
    resource = await test_db.get_or_create_video_resource(VIDEO)
    connection = test_db._connection
    assert connection is not None
    execute = connection.execute
    fetching, release = asyncio.Event(), asyncio.Event()
    statements = []

    class PausedCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        async def fetchone(self):
            fetching.set()
            await release.wait()
            return await self.cursor.fetchone()

        async def fetchall(self):
            fetching.set()
            await release.wait()
            return await self.cursor.fetchall()

    async def observe_statement(sql, params=()):
        statements.append(sql)
        cursor = await execute(sql, params)
        if sql.startswith("SELECT * FROM video_resources") or sql.startswith("SELECT * FROM files"):
            return PausedCursor(cursor)
        return cursor

    async def read():
        if fetch_kind == "fetchone":
            return await test_db.get_video_resource(VIDEO)
        return await test_db.get_files_by_video(VIDEO)

    async def write():
        async with test_db.transaction():
            await test_db.update_video_resource(VIDEO, has_native_transcript=True)

    monkeypatch.setattr(connection, "execute", observe_statement)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        reader = group.create_task(read())
        await fetching.wait()
        group.create_task(write())
        try:
            await asyncio.sleep(0)  # Let the writer reach the transaction boundary.
            assert "BEGIN IMMEDIATE" not in statements
        finally:
            release.set()

    assert "BEGIN IMMEDIATE" in statements
    assert reader.result() == (resource if fetch_kind == "fetchone" else [])
    assert (await test_db.get_video_resource(VIDEO)).has_native_transcript is True
