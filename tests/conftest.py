"""
Pytest fixtures and configuration.
"""

import os

# gate CI 用通用 `uv run pytest` 起跑,不带本仓 ci.yml 里的 env(API_KEY=ci-test-api-key)。
# Settings 声明 api_key 必填,缺省时 test_config_is_public 在 gate CI 上必挂;
# 这里给默认值,显式设置的环境值优先。
os.environ.setdefault("API_KEY", "ci-test-api-key")

import asyncio
import tempfile
from pathlib import Path
from typing import AsyncGenerator, Generator

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from src.config import Settings
from src.db.database import Database
from src.db.models import Task, TaskStatus
from src.services.file_service import FileService


@pytest.fixture(autouse=True)
def fast_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid durability syncs on disposable test databases, without changing storage."""
    original = Database._create_tables

    async def create_tables(db: Database) -> None:
        assert db._connection is not None
        await db._connection.execute("PRAGMA synchronous=OFF")
        await original(db)

    monkeypatch.setattr(Database, "_create_tables", create_tables)


@pytest.fixture(scope="session")
def event_loop() -> Generator[asyncio.AbstractEventLoop, None, None]:
    """Create event loop for async tests."""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Create temporary directory for tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def test_settings(temp_dir: Path) -> Settings:
    """Create test settings."""
    return Settings(
        api_key="test-api-key-12345",
        wecom_webhook_url="",
        debug=True,
        pot_server_url="http://localhost:4416",
        data_dir=temp_dir,
        file_retention_days=1,
        task_interval_min=5,
        task_interval_max=10,
        dry_run=True,
    )


@pytest_asyncio.fixture
async def test_db(temp_dir: Path) -> AsyncGenerator[Database, None]:
    """Create test database."""
    db_path = temp_dir / "test.sqlite"
    db = Database(db_path)
    await db.connect()
    yield db
    await db.disconnect()


@pytest_asyncio.fixture
async def file_service(
    test_db: Database, test_settings: Settings
) -> FileService:
    """Create file service for testing."""
    return FileService(test_db, test_settings)


@pytest.fixture
def sample_task() -> Task:
    """Create sample task for testing."""
    return Task(
        id="550e8400-e29b-41d4-a716-446655440000",
        video_id="dQw4w9WgXcQ",
        video_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        status=TaskStatus.PENDING,
    )
