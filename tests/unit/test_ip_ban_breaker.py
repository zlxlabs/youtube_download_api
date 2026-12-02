from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from src.core import ip_ban_breaker
from src.core.ip_ban_models import IPBanLevel
from src.core.worker import DownloadWorker


@pytest.mark.parametrize(
    ("level", "extend_method"),
    [
        (IPBanLevel.AUDIO_BANNED, "extend_audio_ban"),
        (IPBanLevel.FULLY_BANNED, "extend_full_ban"),
    ],
)
@pytest.mark.parametrize("additional_duration", [600, 3600])
@pytest.mark.parametrize(
    ("ban_age", "has_probe_lease", "remaining_before_extension"),
    [(900, False, 900), (3600, True, 300), (3600, False, 0)],
    ids=["minimum-wait-active", "probe-lease-active", "expired"],
)
async def test_extend_ban_adds_duration_and_persists_deadline(
    monkeypatch, test_db, test_settings, level, extend_method, additional_duration,
    ban_age, has_probe_lease, remaining_before_extension,
):
    now = datetime(2026, 7, 1, 12)

    class Clock(datetime):
        @classmethod
        def now(cls):
            return now

    monkeypatch.setattr(ip_ban_breaker, "datetime", Clock)
    test_settings.ip_ban_min_wait_before_retry = 1800
    test_settings.ip_ban_max_retry_interval = 300

    def make_worker():
        return DownloadWorker(
            test_db, test_settings, Mock(), Mock(), Mock(), Mock(),
            downloader_manager=Mock(),
        )

    breaker = make_worker().ip_ban_breaker
    await breaker.restore_state(
        level, now - timedelta(seconds=ban_age), now if has_probe_lease else None, 2
    )
    assert breaker.get_remaining_time() == remaining_before_extension
    await getattr(breaker, extend_method)(additional_duration)

    remaining = remaining_before_extension + additional_duration
    deadline = now + timedelta(seconds=remaining)
    assert breaker.get_remaining_time() == remaining
    assert breaker.get_estimated_recovery_time() == deadline
    assert breaker.get_time_since_ban() >= 0
    assert breaker.last_attempt_at is None

    # 直接读取 Worker 真实回调写入的 SQLite 时间文本，避免仅测试内存快照。
    cursor = await test_db.execute(
        "SELECT CAST(banned_at AS TEXT), last_attempt_at FROM ip_ban_status WHERE id = 1"
    )
    row = await cursor.fetchone()
    expected_anchor = deadline - timedelta(seconds=test_settings.ip_ban_min_wait_before_retry)
    assert row[0] == expected_anchor.astimezone(timezone.utc).isoformat()
    assert row[1] is None

    restarted_worker = make_worker()
    await restarted_worker.restore_persisted_state()
    restored = restarted_worker.ip_ban_breaker
    assert restored.get_estimated_recovery_time() == deadline
    assert restored.get_current_level() == level

    # 任务自己的最小等待覆盖仍作用在同一时间锚上；截止前后与剩余时间一致。
    override = 2 * test_settings.ip_ban_min_wait_before_retry
    override_deadline = deadline + timedelta(seconds=test_settings.ip_ban_min_wait_before_retry)
    assert restored.get_estimated_recovery_time(min_wait_override=override) == override_deadline
    now = deadline - timedelta(seconds=1)
    assert restored.get_remaining_time() == 1
    assert not restored.should_allow_attempt("audio")[0]
    now = deadline
    assert restored.should_allow_attempt("audio")[0]
    assert not restored.should_allow_attempt("audio", min_wait_override=override)[0]
    now = override_deadline
    assert restored.should_allow_attempt("audio", min_wait_override=override)[0]
