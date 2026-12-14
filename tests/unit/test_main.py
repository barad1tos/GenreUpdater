"""Behavior tests for the main entry point."""

from __future__ import annotations

import argparse
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from app.cli import CLI
from app.music_updater import LibraryFetchError
from metrics.analytics import Analytics, LoggerContainer
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_library_fetch_error_exits_non_zero() -> None:
    """A failed library fetch must exit non-zero so the daemon wrapper reports an error."""
    environment = (MagicMock(), None, MagicMock(), MagicMock())
    with (
        patch.object(CLI, "parse_args", return_value=argparse.Namespace()),
        patch.object(main, "_setup_environment", AsyncMock(return_value=environment)),
        patch.object(main, "_generate_analytics_report"),
        patch.object(main, "_cleanup_resources", AsyncMock()),
        patch.object(main.Orchestrator, "run_command", AsyncMock(side_effect=LibraryFetchError("no tracks"))),
        pytest.raises(SystemExit) as exit_info,
    ):
        await main.main_async()

    assert exit_info.value.code == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["disabled", "no_data", "write_error", "saved"])
async def test_logs_analytics_after_save(scenario: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The CLI confirms an analytics report only when the HTML file was written."""
    config = create_test_app_config(logs_base_dir=str(tmp_path))
    config.analytics.enabled = scenario != "disabled"
    logger = logging.getLogger(__name__)
    analytics = Analytics(config, LoggerContainer(logger, logger, logger))
    if scenario in {"write_error", "saved"}:
        analytics.call_counts["load_tracks"] = 1

    report_file = tmp_path / "analytics" / "analytics_incremental.html"
    if scenario == "write_error":
        report_file.mkdir(parents=True)

    environment = (MagicMock(analytics=analytics), None, logger, logger)
    with (
        caplog.at_level(logging.INFO, logger=logger.name),
        patch.object(CLI, "parse_args", return_value=argparse.Namespace(force=False)),
        patch.object(main, "_setup_environment", AsyncMock(return_value=environment)),
        patch.object(main.Orchestrator, "run_command", AsyncMock(return_value=0)),
        patch.object(main, "_cleanup_resources", AsyncMock()),
    ):
        await main.main_async()

    saved = scenario == "saved"
    assert report_file.is_file() is saved
    assert ("Analytics HTML report generated" in caplog.text) is saved
    if scenario == "write_error":
        assert "Failed to save HTML report" in caplog.text
