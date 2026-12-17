"""Regression coverage for state written by live integration fixtures."""

from __future__ import annotations

import logging
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from core.logger import get_log_file_paths
from services.cache.orchestrator import CacheOrchestrator
from services.pending_verification import PendingVerificationService
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


@pytest.fixture(autouse=True)
def working_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[Path, bytes]:
    """Stage a fake working profile with relative and absolute output overrides."""
    working = tmp_path / "working"
    working.mkdir()
    protected = {working / filename: b"existing work\n" for filename in ("pending.csv", "cache.json", "album_years.csv", "main.log", "analytics.log")}
    for path, content in protected.items():
        path.write_bytes(content)

    config = create_test_app_config(logs_base_dir=str(working), api_cache_file=str(working / "cache.json"))
    config.album_years_cache_file = str(working / "album_years.csv")
    config.logging.pending_verification_file = str(working / "pending.csv")
    config.logging.main_log_file = str(working / "main.log")
    config.logging.analytics_log_file = "../working/analytics.log"
    config_path = tmp_path / "my-config.yaml"
    config_path.write_text(config.model_dump_json(), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CONFIG_PATH", str(config_path))
    monkeypatch.setenv("DISCOGS_TOKEN", "non-network-fixture")
    monkeypatch.setenv("CONTACT_EMAIL", "test@example.com")
    return protected


@pytest.mark.integration
@pytest.mark.asyncio
async def test_live_fixture_isolates_queue_cache_and_logs(live_app_config: AppConfig, tmp_path: Path, working_files: dict[Path, bytes]) -> None:
    """Write real service files in the test output tree and preserve working bytes."""
    output = tmp_path / "live"
    logger = logging.Logger("test.live.isolation")
    pending = PendingVerificationService(live_app_config, logger, logger)
    cache = CacheOrchestrator(live_app_config, logger)
    log_files = get_log_file_paths(live_app_config)
    queue_path = Path(pending.pending_file_path)
    cache_files = (cache.api_service.api_cache_file, cache.album_service.album_years_cache_file, cache.generic_service.cache_file)
    assert all(path.resolve().is_relative_to(output) for path in (queue_path, *cache_files, *map(Path, log_files.values())))

    await pending.initialize()
    await pending.mark_for_verification("Test Artist", "Test Album")
    await cache.initialize()
    try:
        await cache.set_cached_api_result("Test Artist", "Test Album", source="musicbrainz", records=[])
        await cache.album_service.store_album_year("Test Artist", "Test Album", "2024")
        cache.set("test-key", "test-value")
        await cache.save_cache()
    finally:
        await cache.shutdown()

    with closing(logging.FileHandler(log_files["main"], encoding="utf-8")) as handler:
        logger.addHandler(handler)
        logger.warning("Live integration output")

    assert "Test Album" in queue_path.read_text(encoding="utf-8")
    assert all(path.stat().st_size for path in cache_files)
    assert "Live integration output" in Path(log_files["main"]).read_text(encoding="utf-8")
    assert {path: path.read_bytes() for path in working_files} == working_files
