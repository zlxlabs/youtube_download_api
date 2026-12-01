"""Regression test for the Admin queue's status-filtered task queries."""

import json
import subprocess
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes import get_task_service, router
from src.config import get_settings
from src.db.models import TaskStatus
from src.services.task_service import TaskService


@pytest.mark.asyncio
async def test_admin_queue_keeps_old_pending_visible(
    test_db, test_settings, file_service, sample_task,
):
    app_js = Path(__file__).resolve().parents[2] / "src/static/admin/app.js"
    result = subprocess.run(
        ["node", "-e", """
        const fs = require('node:fs');
        const vm = require('node:vm');
        const source = fs.readFileSync(process.argv[1], 'utf8');
        async function runQueue(failStatus) {
          const urls = [], rendered = {}, toasts = [];
          const browser = vm.createContext({
            localStorage: { getItem() {} },
            window: { addEventListener() {} },
            document: { addEventListener() {} },
            async fetch(url) {
              urls.push(url);
              const status = new URL(url, 'http://test').searchParams.get('status');
              return status === failStatus
                ? { ok: false, json: async () => ({ detail: 'queue request failed' }) }
                : { ok: true, json: async () => ({ tasks: [status] }) };
            },
          });
          vm.runInContext(source, browser);
          browser.renderDownloadingTasks = tasks => { rendered.downloading = tasks; };
          browser.renderPendingTasks = tasks => { rendered.pending = tasks; };
          browser.showToast = (...args) => toasts.push(args);
          await browser.loadQueue();
          return { urls, rendered, toasts };
        }
        Promise.all(['', 'downloading', 'pending'].map(runQueue))
          .then(results => console.log(JSON.stringify(results)));
        """, str(app_js)],
        check=True, capture_output=True, encoding="utf-8", timeout=10,
    )
    success, *failures = json.loads(result.stdout)

    old = datetime(2025, 1, 1, tzinfo=timezone.utc)
    await test_db.create_task(replace(sample_task, created_at=old))
    for i in range(105):
        await test_db.create_task(replace(
            sample_task, id=f"completed-{i}", status=TaskStatus.COMPLETED,
            created_at=old + timedelta(seconds=i + 1),
        ))

    app = FastAPI()
    app.include_router(router)
    service = TaskService(test_db, test_settings, file_service)
    app.dependency_overrides[get_task_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: test_settings
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"X-API-Key": test_settings.api_key},
    ) as client:
        unfiltered = (await client.get("/api/v1/tasks?limit=100")).raise_for_status().json()
        assert unfiltered["total"] == 106
        assert len(unfiltered["tasks"]) == 100
        assert {task["status"] for task in unfiltered["tasks"]} == {"completed"}

        expected_urls = [
            "/api/v1/tasks?status=downloading&limit=100",
            "/api/v1/tasks?status=pending&limit=100",
        ]
        assert sorted(success["urls"]) == expected_urls
        assert success["rendered"] == {"downloading": ["downloading"], "pending": ["pending"]}
        assert success["toasts"] == []
        for failure in failures:
            assert sorted(failure["urls"]) == expected_urls
            assert failure["rendered"] == {}
            assert failure["toasts"] == [["加载任务队列失败: queue request failed", "error"]]

        for url in success["urls"]:
            data = (await client.get(url)).raise_for_status().json()
            expected = [] if "status=downloading" in url else [(sample_task.id, "pending")]
            assert data["total"] == len(expected)
            assert [(task["task_id"], task["status"]) for task in data["tasks"]] == expected
