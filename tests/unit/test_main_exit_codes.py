"""Exit code tests for the main entry point."""

from __future__ import annotations

import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from app.orchestrator import MusicAppNotRunningError


@pytest.mark.asyncio
async def test_music_app_not_running_exits_with_tempfail() -> None:
    """A run skipped because Music.app is closed exits with EX_TEMPFAIL, not as a critical error."""
    logger_error = MagicMock()
    environment = (MagicMock(), None, MagicMock(), logger_error)
    with (
        patch.object(sys, "argv", ["main.py"]),
        patch.object(main, "_setup_environment", AsyncMock(return_value=environment)),
        patch.object(main, "_generate_analytics_report"),
        patch.object(main, "_cleanup_resources", AsyncMock()) as cleanup_mock,
        patch.object(main.Orchestrator, "run_command", AsyncMock(side_effect=MusicAppNotRunningError("default"))),
        pytest.raises(SystemExit) as exit_info,
    ):
        await main.main_async()

    assert exit_info.value.code == os.EX_TEMPFAIL
    logger_error.critical.assert_not_called()
    cleanup_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_op_command_exits_after_cleanup() -> None:
    """Forward a command failure and still clean up the application's resources."""
    environment = (MagicMock(), None, MagicMock(), MagicMock())
    with (
        patch.object(sys, "argv", ["main.py", "unlock_year", "--artist", "A", "--album", "B"]),
        patch.object(main, "_setup_environment", AsyncMock(return_value=environment)),
        patch.object(main, "_generate_analytics_report"),
        patch.object(main, "_cleanup_resources", AsyncMock()) as cleanup,
        patch.object(main.Orchestrator, "run_command", AsyncMock(return_value=1)),
        pytest.raises(SystemExit) as exit_info,
    ):
        await main.main_async()

    assert exit_info.value.code == 1
    cleanup.assert_awaited_once()
