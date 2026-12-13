"""Verify the report through the normal command dispatcher."""

from __future__ import annotations

import argparse
import csv
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.features.verify.database_verifier import DatabaseVerifier
from app.music_updater import MusicUpdater
from app.orchestrator import Orchestrator
from core.dry_run import DryRunAppleScriptClient
from core.models.protocols import AppleScriptClientProtocol
from core.tracks.track_processor import TrackProcessor
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _mock_music_library() -> Iterator[None]:
    with patch("app.orchestrator.is_music_app_running", return_value=True), patch("app.orchestrator.migrate_to_persistent_ids", AsyncMock()):
        yield


def _make_orchestrator(logs_dir: Path, report_file: str, *, dry_run: bool = True) -> Orchestrator:
    config = create_test_app_config(logs_base_dir=str(logs_dir))
    config.logging.dry_run_report_file = report_file
    logger = logging.getLogger(__name__)
    client = Mock(spec=AppleScriptClientProtocol)
    deps = Mock(app_config=config, console_logger=logger, error_logger=logger, dry_run=dry_run)
    deps.ap_client = DryRunAppleScriptClient(client, config, logger, logger) if dry_run else client
    return Orchestrator(deps)


def _genre_args(*, dry_run: bool = True) -> argparse.Namespace:
    return argparse.Namespace(command="genres", artist=None, force=False, dry_run=dry_run, test_mode=False, fresh=False)


async def test_dry_run_writes_escaped_html_after_dispatch(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    report_file = "reports/rehearsal.html"
    orchestrator = _make_orchestrator(logs_dir, report_file)
    dry_client = orchestrator.deps.ap_client
    assert isinstance(dry_client, DryRunAppleScriptClient)

    async def simulate_update(*, artist: str | None, force: bool) -> None:
        """Record a simulated AppleScript write during command dispatch."""
        assert artist is None
        assert not force
        await dry_client.run_script("update_property.applescript", ["C3", "year", "2001"])

    with (
        patch.object(MusicUpdater, "run_update_genres", side_effect=simulate_update),
        patch.object(
            TrackProcessor,
            "get_dry_run_actions",
            return_value=[{"action": "update_track", "track_id": "A1", "updates": {"name": "Пісня <Live>"}}],
        ),
        patch.object(
            DatabaseVerifier,
            "get_dry_run_actions",
            return_value=[{"action": "remove_invalid_tracks", "count": 1, "track_ids": ["B2"]}],
        ),
    ):
        assert await orchestrator.run_command(_genre_args()) == 0

    report = (logs_dir / report_file).read_text(encoding="utf-8")
    assert "Пісня &lt;Live&gt;" in report
    assert "<Live>" not in report
    assert "update_track" in report
    assert "remove_invalid_tracks" in report
    assert "update_property.applescript" in report


@pytest.mark.parametrize("extension", ["json", "csv"])
async def test_dry_run_uses_configured_absolute_path_and_format(tmp_path: Path, extension: str) -> None:
    report_path = tmp_path / "exports" / f"preview.{extension}"
    orchestrator = _make_orchestrator(tmp_path / "logs", str(report_path))
    action = {"action": "update_track", "track_id": "A1", "updates": {"genre": "Рок"}}
    with patch.object(MusicUpdater, "run_update_genres", AsyncMock()), patch.object(TrackProcessor, "get_dry_run_actions", return_value=[action]):
        assert await orchestrator.run_command(_genre_args()) == 0

    if extension == "json":
        assert json.loads(report_path.read_text(encoding="utf-8")) == [action]
    else:
        with report_path.open(encoding="utf-8", newline="") as csv_file:
            assert [json.loads(row["details"]) for row in csv.DictReader(csv_file)] == [action]


async def test_empty_dry_run_replaces_previous_preview(tmp_path: Path) -> None:
    report = tmp_path / "preview.html"
    report.write_text("previous preview", encoding="utf-8")
    orchestrator = _make_orchestrator(tmp_path, report.name)

    with patch.object(MusicUpdater, "run_update_genres", AsyncMock()):
        assert await orchestrator.run_command(_genre_args()) == 0

    assert "No changes to report" in report.read_text(encoding="utf-8")


@pytest.mark.parametrize(("locked", "exit_status"), [(True, 0), (False, 1)])
async def test_lock_year_reports_only_successful_previews(tmp_path: Path, locked: bool, exit_status: int) -> None:
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name)
    args = argparse.Namespace(command="lock_year", artist="Artist", album="Album", year="2001", dry_run=True, test_mode=False, fresh=False)
    action = {"action": "update_track", "track_id": "A1", "updates": {"year": "2001"}}

    with (
        patch.object(MusicUpdater, "run_lock_year", AsyncMock(return_value=locked)),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=[action]),
    ):
        assert await orchestrator.run_command(args) == exit_status

    assert report.exists() is locked
    if locked:
        assert json.loads(report.read_text(encoding="utf-8")) == [action]


@pytest.mark.parametrize("dry_run", [False, True], ids=["live-success", "failed-preview"])
async def test_only_successful_dry_runs_write_a_preview(tmp_path: Path, dry_run: bool) -> None:
    report = tmp_path / "preview.html"
    orchestrator = _make_orchestrator(tmp_path, report.name, dry_run=dry_run)
    error = RuntimeError("update failed") if dry_run else None

    with patch.object(MusicUpdater, "run_update_genres", AsyncMock(side_effect=error)):
        if dry_run:
            with pytest.raises(RuntimeError, match="update failed"):
                await orchestrator.run_command(_genre_args())
        else:
            assert await orchestrator.run_command(_genre_args(dry_run=False)) == 0

    assert not report.exists()


async def test_report_write_failure_is_visible_and_preserves_existing_files(tmp_path: Path) -> None:
    report = tmp_path / "preview.html"
    report.mkdir()
    existing = report / "existing.txt"
    existing.write_text("keep", encoding="utf-8")
    orchestrator = _make_orchestrator(tmp_path, report.name)

    with patch.object(MusicUpdater, "run_update_genres", AsyncMock()), pytest.raises(RuntimeError, match=r"preview\.html"):
        await orchestrator.run_command(_genre_args())

    assert existing.read_text(encoding="utf-8") == "keep"
    assert list(tmp_path.iterdir()) == [report]
