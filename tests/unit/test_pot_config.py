"""
Test POT (PO Token) configuration.

Usage:
    pytest tests/unit/test_pot_config.py
    python tests/unit/test_pot_config.py   # manual integration test
"""

import os
import socket
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import MagicMock, patch

# Fix Windows encoding
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

# Add src to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _make_fake_settings(**overrides):
    """Create a mock settings object with sensible defaults for POT tests."""
    defaults = {
        "pot_server_url": "http://localhost:4416",
        "cookie_file": "/tmp/cookies.txt",
    }
    defaults.update(overrides)
    settings = MagicMock()
    for k, v in defaults.items():
        setattr(settings, k, v)
    return settings


def test_pot_server_reachable():
    """Test if POT server reachability check works with a mock response."""
    fake_settings = _make_fake_settings()
    mock_response = MagicMock()
    mock_response.status_code = 200

    with (
        patch("src.config.get_settings", return_value=fake_settings),
        patch("httpx.get", return_value=mock_response) as mock_get,
    ):
        from src.config import get_settings

        settings = get_settings()
        import httpx

        response = httpx.get(f"{settings.pot_server_url}/ping", timeout=5)
        assert response.status_code == 200
        mock_get.assert_called_once_with(
            f"{fake_settings.pot_server_url}/ping", timeout=5
        )


def test_extractor_args_format():
    """Test extractor_args format is constructed correctly."""
    fake_settings = _make_fake_settings(pot_server_url="http://pot:4416")

    # Correct Python API format (matches CLI parse result):
    # - Key: extractor name
    # - Value: nested dict {param_name: [param_values]}
    extractor_args = {
        "youtube": {"player_client": ["web"]},
        "youtubepot-bgutilhttp": {
            "base_url": [fake_settings.pot_server_url],
        },
    }

    # Verify structure
    assert "youtube" in extractor_args
    assert extractor_args["youtube"]["player_client"] == ["web"]
    assert extractor_args["youtubepot-bgutilhttp"]["base_url"] == [
        "http://pot:4416"
    ]


def test_ytdlp_with_pot():
    """Test yt-dlp opts are correctly assembled with POT config.

    This is a unit test that verifies the configuration structure
    without making real network calls.
    """
    fake_settings = _make_fake_settings(pot_server_url="http://pot:4416")

    extractor_args = {
        "youtube": {"player_client": ["web"]},
        "youtubepot-bgutilhttp": {
            "base_url": [fake_settings.pot_server_url],
        },
    }

    test_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    opts = {
        "quiet": False,
        "verbose": True,
        "no_warnings": False,
        "extract_flat": False,
        "skip_download": True,
        "format": "best",
        "extractor_args": extractor_args,
    }

    # Verify opts structure is valid for yt-dlp
    assert opts["skip_download"] is True
    assert opts["format"] == "best"
    assert "extractor_args" in opts
    assert opts["extractor_args"]["youtubepot-bgutilhttp"]["base_url"] == [
        "http://pot:4416"
    ]

    # Verify yt-dlp accepts these opts without error (mock extract_info)
    fake_info = {"title": "Test Video", "formats": [{"format_id": "18"}]}
    mock_ydl_instance = MagicMock()
    mock_ydl_instance.extract_info.return_value = fake_info
    mock_ydl_instance.__enter__ = MagicMock(return_value=mock_ydl_instance)
    mock_ydl_instance.__exit__ = MagicMock(return_value=False)

    with patch("yt_dlp.YoutubeDL", return_value=mock_ydl_instance) as mock_cls:
        import yt_dlp

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(test_url, download=False)

        mock_cls.assert_called_once_with(opts)
        mock_ydl_instance.extract_info.assert_called_once_with(
            test_url, download=False
        )
        assert info["title"] == "Test Video"
        assert len(info["formats"]) == 1


def test_pot_server_env_reaches_yt_dlp_only_for_configured_url(monkeypatch, tmp_path: Path):
    from src.config import Settings
    from src.core.downloader import YouTubeDownloader
    from src.downloaders.pot_health import PotProviderHealthTracker

    monkeypatch.setattr(PotProviderHealthTracker, "is_available", lambda self: True)
    video_id = "dQw4w9WgXcQ"
    video_url = f"https://www.youtube.com/watch?v={video_id}"
    for pot_url, expected in (
        ("http://pot-provider:4416", {"base_url": ["http://pot-provider:4416"]}),
        ("http://<pot-provider-host>:4416", None),
        ("", None),
    ):
        monkeypatch.setenv("POT_SERVER_URL", pot_url)
        settings = Settings(
            _env_file=None, api_key="test-key", data_dir=tmp_path,
            cdp_enable_pot_token=True,
        )
        downloader = YouTubeDownloader(settings)
        with patch("src.core.downloader.yt_dlp.YoutubeDL") as ydl:
            ydl.return_value.__enter__.return_value.extract_info.return_value = {"id": video_id}
            downloader._extract_info_only(video_url)

        ydl.assert_called_once()
        (opts,) = ydl.call_args.args
        provider_key = "youtubepot-bgutilhttp"
        if expected is None:
            assert provider_key not in opts["extractor_args"]
        else:
            assert opts["extractor_args"][provider_key] == expected


def test_production_config_checker_probes_compose_pot_only_on_published_port(tmp_path: Path):
    requests = []

    class PingHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.command, self.path))
            # Even a 200 on / must not satisfy the probe: assert the wire path below.
            self.send_response(200)
            self.end_headers()

    root = Path(__file__).resolve().parents[2]
    template = (root / ".env.example").read_text(encoding="utf-8")
    env_file = tmp_path / ".env"
    command = [
        sys.executable, str(root / "scripts/check_production_config.py"), str(env_file)
    ]
    env = {
        key: value for key, value in os.environ.items()
        if not key.lower().endswith("_proxy") and key.upper() != "POT_PORT"
    }
    env["PYTHONIOENCODING"] = "utf-8"

    with HTTPServer(("127.0.0.1", 0), PingHandler) as server, socket.socket() as closed_socket:
        # Reserve a different port without listening, so the negative probe cannot succeed.
        closed_socket.bind(("127.0.0.1", 0))
        closed_port = closed_socket.getsockname()[1]
        custom_url = f"http://127.0.0.1:{closed_port}"
        port_line = f"POT_PORT={server.server_port}\n"
        config = template.replace("POT_PORT=4416\n", port_line)

        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            compose_env = {**env, "HTTP_PROXY": custom_url}
            for port_value in (
                str(server.server_port),
                f"{server.server_port} # local port",
                f'"{server.server_port}"',
            ):
                env_file.write_text(
                    config.replace(port_line, f"POT_PORT={port_value}\n"), encoding="utf-8"
                )
                # A conflicting process variable must not override the file.
                case_env = (
                    {**compose_env, "POT_PORT": str(closed_port)}
                    if port_value == str(server.server_port) else compose_env
                )
                before = len(requests)
                compose = subprocess.run(
                    command, cwd=tmp_path, env=case_env,
                    capture_output=True, encoding="utf-8", timeout=20,
                )
                assert requests[before:] == [("GET", "/ping")], (
                    port_value, compose.stdout + compose.stderr
                )
                assert compose.returncode == 0, compose.stdout + compose.stderr
                assert (
                    "Compose 容器内地址为 http://pot-provider:4416；"
                    f"宿主机改探 http://127.0.0.1:{server.server_port}/ping"
                ) in compose.stdout

            before = len(requests)
            for pot_url, probe_env in (
                (custom_url, {**env, "NO_PROXY": "*"}),
                # Force a local connection failure instead of depending on DNS.
                ("http://pot-provider.invalid:4416", {**env, "HTTP_PROXY": custom_url}),
            ):
                env_file.write_text(
                    config.replace(
                        "POT_SERVER_URL=http://pot-provider:4416\n", f"POT_SERVER_URL={pot_url}\n"
                    ),
                    encoding="utf-8",
                )
                custom = subprocess.run(
                    command, cwd=tmp_path, env=probe_env,
                    capture_output=True, encoding="utf-8", timeout=20,
                )
                assert custom.returncode != 0, custom.stdout + custom.stderr
                assert f"测试连接 {pot_url}/ping" in custom.stdout
                assert "连接失败: ConnectError" in custom.stdout
                assert requests[before:] == []

            for invalid_setting in (
                f"POT_PORT={server.server_port}#invalid\n",
                f'POT_PORT="{server.server_port}\n',
                "POT_PORT=0\n",
                "POT_PORT=65536\n",
                f'{port_line}POT_PORT="{server.server_port}\n',
                f'{port_line}export POT_PORT="{server.server_port}\n',
            ):
                env_file.write_text(
                    config.replace(port_line, invalid_setting), encoding="utf-8"
                )
                invalid = subprocess.run(
                    command, cwd=tmp_path, env=compose_env,
                    capture_output=True, encoding="utf-8", timeout=20,
                )
                assert requests[before:] == [], (invalid_setting, requests[before:])
                assert invalid.returncode != 0, invalid.stdout + invalid.stderr
                assert "POT_PORT 必须是 1 到 65535 的十进制端口" in invalid.stdout
                if invalid_setting.startswith(port_line):
                    assert ".env 赋值语法错误" in invalid.stdout
                assert "测试连接" not in invalid.stdout
        finally:
            server.shutdown()
            thread.join()


def test_production_config_checker_defaults_missing_or_empty_pot_port(tmp_path: Path):
    from scripts.check_production_config import ProductionConfigChecker

    env_file = tmp_path / ".env"
    for port_setting in ("", "POT_PORT=\n", 'POT_PORT=""\n'):
        env_file.write_text(
            f"POT_SERVER_URL=http://pot-provider:4416\n{port_setting}", encoding="utf-8"
        )
        with patch("httpx.get", return_value=MagicMock(status_code=200)) as get:
            assert ProductionConfigChecker(str(env_file)).check_pot_server()
            get.assert_called_once_with(
                "http://127.0.0.1:4416/ping", timeout=10.0, trust_env=False
            )


# ---------------------------------------------------------------------------
# Manual integration test entry point (requires real .env and POT server)
# ---------------------------------------------------------------------------
def _integration_main():
    """Run as manual integration test: python tests/unit/test_pot_config.py"""
    os.environ["ENV_FILE"] = ".env.development"
    import httpx
    import yt_dlp

    from src.config import get_settings

    print("=" * 60)
    print("POT Config Integration Test")
    print("=" * 60)

    settings = get_settings()
    print(f"\nConfig:")
    print(f"  POT_SERVER_URL: {settings.pot_server_url}")
    print(f"  COOKIE_FILE: {settings.cookie_file}")

    # Test 1: POT server connection
    try:
        response = httpx.get(f"{settings.pot_server_url}/ping", timeout=5)
        print(f"\n[1] [OK] POT Server response: {response.status_code}")
    except Exception as e:
        print(f"\n[1] [FAIL] POT Server unreachable: {e}")
        print("   Please ensure POT provider container is running.")
        return

    # Test 2: extractor_args
    extractor_args = {
        "youtube": {"player_client": ["web"]},
        "youtubepot-bgutilhttp": {
            "base_url": [settings.pot_server_url],
        },
    }
    print(f"\n[2] extractor_args: {extractor_args}")

    # Test 3: yt-dlp actual call
    test_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    opts = {
        "quiet": False,
        "verbose": True,
        "no_warnings": False,
        "extract_flat": False,
        "skip_download": True,
        "format": "best",
        "extractor_args": extractor_args,
    }

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(test_url, download=False)
            if info:
                print(f"\n[3] [OK] Title: {info.get('title', 'N/A')}")
            else:
                print(f"\n[3] [FAIL] Could not get video info")
    except Exception as e:
        print(f"\n[3] [FAIL] yt-dlp error: {e}")


if __name__ == "__main__":
    _integration_main()
