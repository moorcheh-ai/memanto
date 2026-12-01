"""memanto-mcp on the Memanto Cloud backend (``memanto login``)."""

from __future__ import annotations

from pathlib import Path

import pytest
from memanto.cli.client.hosted_client import HostedClient

from memanto_mcp.config import MCPServerSettings
from memanto_mcp.lifecycle import MemantoLifecycle


@pytest.fixture
def memanto_cloud_home(tmp_path: Path) -> Path:
    """A ~/.memanto signed in to Memanto Cloud, with no Moorcheh key."""
    config_dir = tmp_path / ".memanto"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("memanto:\n  backend: memanto-cloud\n")
    (config_dir / ".env").write_text("MEMANTO_API_KEY=mk_test_fake_key\n")
    return config_dir


def test_settings_valid_without_moorcheh_key_on_memanto_cloud(
    memanto_cloud_home: Path,
) -> None:
    settings = MCPServerSettings()  # type: ignore[call-arg]
    assert settings.api_key_value() == ""


def test_lifecycle_uses_hosted_client_on_memanto_cloud(
    memanto_cloud_home: Path,
) -> None:
    lifecycle = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert isinstance(lifecycle.client, HostedClient)
    assert lifecycle.client.api_key == "mk_test_fake_key"


def test_lifecycle_uses_hosted_client_from_memanto_api_key_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEMANTO_API_KEY", "mk_env_cloud_key")
    monkeypatch.setenv("MEMANTO_API_URL", "https://custom.memanto.test")
    lifecycle = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert isinstance(lifecycle.client, HostedClient)
    assert lifecycle.client.api_key == "mk_env_cloud_key"
    assert lifecycle.client.base_url == "https://custom.memanto.test"


def test_lifecycle_preserves_caller_api_url_over_saved_env(
    memanto_cloud_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (memanto_cloud_home / ".env").write_text(
        "MEMANTO_API_KEY=mk_saved_key\nMEMANTO_API_URL=https://saved.memanto.test\n"
    )
    monkeypatch.setenv("MEMANTO_API_URL", "https://caller.memanto.test")
    lifecycle = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert isinstance(lifecycle.client, HostedClient)
    assert lifecycle.client.api_key == "mk_saved_key"
    assert lifecycle.client.base_url == "https://caller.memanto.test"


def test_on_prem_valid_and_ignores_dormant_saved_cloud_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / ".memanto"
    config_dir.mkdir()
    (config_dir / "config.yaml").write_text("memanto:\n  backend: on-prem\n")
    (config_dir / ".env").write_text("MEMANTO_API_KEY=mk_dormant_key\n")

    # Without env var: settings validates and builds local on-prem SdkClient.
    lifecycle = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert not isinstance(lifecycle.client, HostedClient)

    # Even if ~/.memanto/.env leaked the dormant key into os.environ, on-prem still wins.
    monkeypatch.setenv("MEMANTO_API_KEY", "mk_dormant_key")
    lifecycle_with_leaked = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert not isinstance(lifecycle_with_leaked.client, HostedClient)


def test_mk_prefixed_moorcheh_key_routes_to_local_sdk_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOORCHEH_API_KEY", "mk_moorcheh_local_key")
    lifecycle = MemantoLifecycle(MCPServerSettings())  # type: ignore[call-arg]
    assert not isinstance(lifecycle.client, HostedClient)
    assert lifecycle.client.api_key == "mk_moorcheh_local_key"
