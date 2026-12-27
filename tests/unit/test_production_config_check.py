import os
import subprocess
import sys
from pathlib import Path
from secrets import token_hex

import pytest


_HTTP, _HTTPS = "http", "https"
_HTTP_USER, _HTTP_PW = "http-user", "http-password"
_HTTPS_USER, _HTTPS_PW = "https-user", "https-password"
_BAD_USER, _BAD_PW = "bad-user", "bad-password"


@pytest.mark.parametrize("key,http,https,intervals,audio,transcript,legacy,advice", [
    (f"zK{token_hex(1)[0]}", f"{_HTTP}://{_HTTP_USER}:{_HTTP_PW}@proxy.invalid:8080",
     f"{_HTTPS}://{_HTTPS_USER}:{_HTTPS_PW}@proxy.invalid:8443",
     "TASK_INTERVAL_MIN=300\nTASK_INTERVAL_MAX=900\n", "60-600", "20-40", True,
     ["AUDIO_INTERVAL_MIN=600", "TRANSCRIPT_INTERVAL_MAX=60"]),
    (f"Q7w-{token_hex(16)}", f"{_HTTP}://[{_BAD_USER}:{_BAD_PW}@invalid", "",
     "BASE=720\nexport audio_interval_min='${BASE}' # comment\n"
     'AUDIO_INTERVAL_MAX="1800" # comment\nTRANSCRIPT_INTERVAL_MIN=20 # comment\n'
     "TRANSCRIPT_INTERVAL_MAX=50\nTASK_INTERVAL_MAX=600\n", "720-1800", "20-50", False,
     ["TRANSCRIPT_INTERVAL_MIN=30", "TRANSCRIPT_INTERVAL_MAX=60"]),
    ("", "", "", "TRANSCRIPT_INTERVAL_MIN=30\nTRANSCRIPT_INTERVAL_MAX=60\n",
     "60-600", "30-60", False, ["AUDIO_INTERVAL_MIN=600", "AUDIO_INTERVAL_MAX=1800"]),
], ids=["authenticated-proxies", "invalid-proxy", "no-proxy"])
def test_production_checker_stdout(tmp_path, key, http, https, intervals, audio, transcript, legacy, advice):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f'API_KEY=test-only\nHTTP_PROXY="{http}"\nHTTPS_PROXY="{https}"\n'
        f'TIKHUB_API_KEY="{key}" # synthetic\n{intervals}', encoding="utf-8",
    )
    code = """
import sys
from scripts.check_production_config import ProductionConfigChecker
from src.config import Settings

settings = Settings(_env_file=sys.argv[1])
assert f'{settings.audio_interval_min}-{settings.audio_interval_max}' == sys.argv[2]
assert f'{settings.transcript_interval_min}-{settings.transcript_interval_max}' == sys.argv[3]
checker = ProductionConfigChecker(sys.argv[1])
checker.check_task_interval()
checker.check_proxy()
checker.check_tikhub_api()
checker.analyze_rate_limit_pattern()
checker.generate_recommendations()
checker.print_summary()
"""
    env = {name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", code, str(env_file), audio, transcript],
        cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    for secret in (http, https, _HTTP_USER, _HTTP_PW, _HTTPS_USER, _HTTPS_PW, _BAD_USER, _BAD_PW,
                   key, key[:20], key[:3]):
        if secret:
            assert secret.encode() not in result.stdout
    output = result.stdout.decode()
    for name, value in (("AUDIO", audio), ("TRANSCRIPT", transcript)):
        assert f"{name}_INTERVAL_MIN/MAX: {value} 秒" in output
    for name, value in (("HTTP_PROXY", http), ("HTTPS_PROXY", https)):
        assert f"{name}: " + ("已配置" if value else "未配置") in output
    assert ("已配置 TikHub API Key" in output) is bool(key)
    assert ("未配置 TikHub API" in output) is not bool(key)
    assert ("TASK_INTERVAL_MIN/MAX 已废弃" in output) is legacy
    assert "TASK_INTERVAL_MIN=" not in output and "TASK_INTERVAL_MAX=" not in output
    for section in (output.split("RATE_LIMITED 问题分析")[1].split("修复建议")[0],
                    output.split("修复建议")[1].split("检查摘要")[0]):
        for setting in advice:
            assert setting in section
        for kind in ("AUDIO", "TRANSCRIPT"):
            if not any(setting.startswith(kind) for setting in advice):
                assert f"{kind}_INTERVAL_MIN=" not in section


def test_checker_does_not_echo_proxy_error_details(tmp_path):
    root = Path(__file__).resolve().parents[2]
    env_file = tmp_path / ".env"
    user, pw = "proxy-user", "proxy-password"
    invalid_port = "invalid-secret-port"
    proxy = f"{_HTTP}://{user}:{pw}@proxy.invalid:{invalid_port}"
    env_file.write_text(
        f"HTTP_PROXY={proxy}\nPOT_SERVER_URL=http://pot.invalid:4416\n", encoding="utf-8"
    )
    env = {name: os.environ[name] for name in ("SYSTEMROOT",) if name in os.environ}
    env.update(HTTP_PROXY=proxy, PYTHONIOENCODING="utf-8")
    result = subprocess.run(
        [sys.executable, str(root / "scripts/check_production_config.py"), str(env_file)],
        cwd=tmp_path, env=env, capture_output=True, timeout=10,
    )
    assert result.returncode == 1
    assert b"InvalidURL" in result.stdout
    for secret in (proxy, user, pw, invalid_port):
        assert secret.encode() not in result.stdout
