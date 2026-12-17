"""Shared fixtures for integration tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.app_config import Config
from core.models.album_type import reset_patterns
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from pathlib import Path

    from core.models.track_models import AppConfig


@pytest.fixture
def live_app_config(tmp_path: Path) -> AppConfig:
    """Keep live inputs from the real config and use test paths for every output."""
    config = Config().load()
    test_paths = create_test_app_config()
    return config.model_copy(
        update={
            "logs_base_dir": str(tmp_path / "live"),
            "api_cache_file": test_paths.api_cache_file,
            "album_years_cache_file": test_paths.album_years_cache_file,
            "logging": test_paths.logging.model_copy(update={"levels": config.logging.levels, "max_runs": config.logging.max_runs}),
            "caching": config.caching.model_copy(
                update={
                    "api_result_cache_path": test_paths.caching.api_result_cache_path,
                    "library_snapshot": config.caching.library_snapshot.model_copy(
                        update={"cache_file": test_paths.caching.library_snapshot.cache_file}
                    ),
                }
            ),
            "reporting": config.reporting.model_copy(update={"problematic_albums_path": test_paths.reporting.problematic_albums_path}),
        }
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Reset album type patterns before each test.

    Prevents xdist global state pollution from tests that call
    configure_patterns() with custom patterns on the same worker.
    """
    _ = item
    reset_patterns()


def pytest_runtest_teardown(item: pytest.Item) -> None:
    """Reset album type patterns after each test."""
    _ = item
    reset_patterns()
