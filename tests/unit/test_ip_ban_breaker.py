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
    banned_at = now - timedelta(seconds=ban_age)
    await breaker.restore_state(level, banned_at, now if has_probe_lease else None, 2)
    assert breaker.get_remaining_time() == remaining_before_extension
    await getattr(breaker, extend_method)(additional_duration)

    remaining = remaining_before_extension + additional_duration
    deadline = now + timedelta(seconds=remaining)
    assert breaker.get_remaining_time() == remaining
    assert breaker.get_estimated_recovery_time() == deadline
    assert breaker.get_time_since_ban() == ban_age
    assert breaker.banned_at == banned_at
    retry_anchor = deadline - timedelta(seconds=test_settings.ip_ban_max_retry_interval)
    assert breaker.last_attempt_at == retry_anchor

    # 直接读取 Worker 真实回调写入的 SQLite 时间文本，避免仅测试内存快照。
    cursor = await test_db.execute(
        "SELECT CAST(banned_at AS TEXT), CAST(last_attempt_at AS TEXT) "
        "FROM ip_ban_status WHERE id = 1"
    )
    assert tuple(await cursor.fetchone()) == (
        banned_at.astimezone(timezone.utc).isoformat(),
        retry_anchor.astimezone(timezone.utc).isoformat(),
    )

    restarted_worker = make_worker()
    await restarted_worker.restore_persisted_state()
    restored = restarted_worker.ip_ban_breaker
    assert restored.get_estimated_recovery_time() == deadline
    assert restored.get_current_level() == level

    # 覆盖值仍以真实封禁时间起算，不会给共享冷却再叠一段等待。
    override = 2 * test_settings.ip_ban_min_wait_before_retry
    override_deadline = max(deadline, banned_at + timedelta(seconds=override))
    assert restored.get_estimated_recovery_time(min_wait_override=override) == override_deadline
    now = deadline - timedelta(seconds=1)
    assert restored.get_remaining_time() == 1
    assert not restored.should_allow_attempt("audio")[0]
    now = deadline
    assert restored.should_allow_attempt("audio")[0]
    now = override_deadline - timedelta(seconds=1)
    assert not restored.should_allow_attempt("audio", min_wait_override=override)[0]
    now = override_deadline
    assert restored.should_allow_attempt("audio", min_wait_override=override)[0]


async def test_full_ban_extension_shares_cooldown_and_preserves_start_after_reopen(
    monkeypatch, test_db, test_settings,
):
    banned_at = datetime(2026, 7, 1, 9)
    now = banned_at

    class Clock(datetime):
        @classmethod
        def now(cls):
            return now

    monkeypatch.setattr(ip_ban_breaker, "datetime", Clock)
    test_settings.ip_ban_min_wait_before_retry = 3600
    test_settings.ip_ban_max_retry_interval = 1800
    mixed_min_wait = 7200
    worker = DownloadWorker(
        test_db, test_settings, Mock(), Mock(), Mock(), Mock(), downloader_manager=Mock()
    )
    breaker = worker.ip_ban_breaker
    await breaker.trigger_full_ban()
    now = banned_at + timedelta(hours=2)
    assert (await breaker.try_acquire_probe("mixed", mixed_min_wait))[0]
    await breaker.record_failed_attempt()

    before_deadline = banned_at + timedelta(hours=2, minutes=30)
    before_transcript = breaker.get_estimated_recovery_time()
    before_mixed = breaker.get_estimated_recovery_time(mixed_min_wait)
    assert before_transcript == before_mixed == before_deadline
    now += timedelta(minutes=1)
    await breaker.extend_ban(3600)

    extension = timedelta(seconds=3600)
    deadline = before_deadline + extension
    assert breaker.get_estimated_recovery_time() == before_transcript + extension == deadline
    assert breaker.get_estimated_recovery_time(mixed_min_wait) == before_mixed + extension == deadline
    assert breaker.banned_at == banned_at
    assert breaker.get_time_since_ban() == 7260
    retry_anchor = deadline - timedelta(minutes=30)
    assert breaker.last_attempt_at == retry_anchor > now
    assert breaker.get_time_since_last_attempt() == 0

    cursor = await test_db.execute(
        "SELECT CAST(banned_at AS TEXT), CAST(last_attempt_at AS TEXT) "
        "FROM ip_ban_status WHERE id = 1"
    )
    banned_at_text = banned_at.astimezone(timezone.utc).isoformat()
    assert tuple(await cursor.fetchone()) == (
        banned_at_text, retry_anchor.astimezone(timezone.utc).isoformat()
    )

    await test_db.disconnect()
    await test_db.connect()
    restarted_worker = DownloadWorker(
        test_db, test_settings, Mock(), Mock(), Mock(), Mock(), downloader_manager=Mock()
    )
    await restarted_worker.restore_persisted_state()
    restored = restarted_worker.ip_ban_breaker
    assert restored.get_current_level() == IPBanLevel.FULLY_BANNED
    assert restored.banned_at == banned_at
    assert restored.last_attempt_at == retry_anchor
    assert restored.get_estimated_recovery_time() == deadline
    assert restored.get_estimated_recovery_time(mixed_min_wait) == deadline
    cursor = await test_db.execute(
        "SELECT CAST(banned_at AS TEXT) FROM ip_ban_history WHERE event_type = 'restored'"
    )
    assert [row[0] for row in await cursor.fetchall()] == [banned_at_text]

    now = deadline - timedelta(seconds=1)
    assert restored.get_remaining_time(mixed_min_wait) == 1
    assert not restored.should_allow_attempt("mixed", min_wait_override=mixed_min_wait)[0]
    now = deadline
    assert restored.should_allow_attempt("mixed", min_wait_override=mixed_min_wait)[0]
