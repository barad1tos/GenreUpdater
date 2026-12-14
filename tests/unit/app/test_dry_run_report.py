"""Verify the report through the normal command dispatcher."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.cli import CLI
from app.features.verify.database_verifier import DatabaseVerifier
from app.music_updater import MusicUpdater
from app.orchestrator import Orchestrator
from core.dry_run import DryRunAppleScriptClient
from core.models.cache_types import LockSource
from core.models.protocols import AppleScriptClientProtocol
from core.models.track_models import TrackDict
from core.retry_handler import DatabaseRetryHandler
from core.tracks.track_processor import TrackProcessor
from core.tracks.year_retriever import YearRetriever
from services.api.orchestrator import ExternalApiOrchestrator
from services.apple.applescript_client import AppleScriptClient
from services.dependency_container import DependencyContainer
from services.pending_verification import PendingVerificationService
from services.year_locks import YearLockService
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _mock_music_library() -> Iterator[None]:
    with patch("app.orchestrator.is_music_app_running", return_value=True), patch("app.orchestrator.migrate_to_persistent_ids", AsyncMock()):
        yield


def _make_orchestrator(logs_dir: Path, report_file: str, *, dry_run: bool = True, year_locks: YearLockService | None = None) -> Orchestrator:
    config = create_test_app_config(logs_base_dir=str(logs_dir))
    config.logging.dry_run_report_file = report_file
    logger = logging.getLogger(__name__)
    client = Mock(spec=AppleScriptClientProtocol)
    deps = Mock(app_config=config, console_logger=logger, error_logger=logger, dry_run=dry_run)
    deps.retry_handler = DatabaseRetryHandler(logger)
    deps.ap_client = DryRunAppleScriptClient(client, config, logger, logger) if dry_run else client
    deps.pending_verification_service = PendingVerificationService(config, logger, logger, dry_run=dry_run)
    if year_locks is not None:
        deps.year_lock_service = year_locks
    return Orchestrator(deps)


def _genre_args(*, dry_run: bool = True, artist: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(command="genres", artist=artist, force=False, dry_run=dry_run, test_mode=False, fresh=False)


async def test_dry_run_writes_escaped_html_after_dispatch(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    report_file = "reports/rehearsal.html"
    orchestrator = _make_orchestrator(logs_dir, report_file)
    dry_client = orchestrator.deps.ap_client
    assert isinstance(dry_client, DryRunAppleScriptClient)
    track_actions: list[dict[str, object]] = []
    verification_actions: list[dict[str, object]] = []

    async def simulate_update(*, artist: str | None, force: bool) -> None:
        """Record a simulated AppleScript write during command dispatch."""
        assert artist is None
        assert not force
        track_actions.append({"action": "update_track", "track_id": "A1", "updates": {"name": "Пісня <Live>"}})
        verification_actions.append({"action": "remove_invalid_tracks", "count": 1, "track_ids": ["B2"]})
        await dry_client.run_script("update_property.applescript", ["C3", "year", "2001"])

    with (
        patch.object(MusicUpdater, "run_update_genres", side_effect=simulate_update),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=track_actions),
        patch.object(DatabaseVerifier, "get_dry_run_actions", return_value=verification_actions),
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
    action: dict[str, object] = {"action": "update_track", "track_id": "A1", "updates": {"genre": "Рок"}}
    track_actions: list[dict[str, object]] = []

    async def simulate_update(**_kwargs: object) -> None:
        """Record a track update during command dispatch."""
        track_actions.append(action)

    with (
        patch.object(MusicUpdater, "run_update_genres", side_effect=simulate_update),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=track_actions),
    ):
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

    contents = report.read_text(encoding="utf-8")
    assert "No changes to report" in contents
    assert "previous preview" not in contents


async def test_year_retriever_updates_reach_the_report(tmp_path: Path) -> None:
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name)
    retriever = orchestrator.music_updater.year_retriever
    track = TrackDict(id="AABBCCDDEEFF0011", name="Track", artist="Artist", album="Album", year="1999", track_status="subscription")

    async def simulate_year_update(**_kwargs: object) -> None:
        """Feed a known year to the real album update path."""
        await retriever.write_album_year("Artist", "Album", album_tracks=[track], year="2001", reason="pipeline")

    args = argparse.Namespace(command="years", artist="Artist", dry_run=True, force=False, test_mode=False, fresh=False)
    with patch.object(MusicUpdater, "run_update_years", side_effect=simulate_year_update):
        assert await orchestrator.run_command(args) == 0

    actions = json.loads(report.read_text(encoding="utf-8"))
    assert [(action["track_id"], action["updates"]["year"]) for action in actions] == [(track.id, "2001")]


@pytest.mark.parametrize(
    ("command_line", "lookup_year"),
    [
        (["--dry-run", "update_years", "--artist", "Artist"], None),
        (["update_years", "--artist", "Artist"], None),
        (["--force", "--dry-run", "verify_pending"], None),
        (["--force", "--dry-run", "verify_pending"], "2001"),
    ],
    ids=["prerelease-preview", "prerelease-live", "forced-recheck-preview", "forced-removal-preview"],
)
async def test_pending_queue_and_snapshot_after_year_command(tmp_path: Path, command_line: list[str], lookup_year: str | None) -> None:
    """Run the year commands against a real queue, snapshot and report without Music.app or providers."""
    args = CLI().parse_args(command_line)
    config = create_test_app_config(logs_base_dir=str(tmp_path), apple_scripts_dir=str(tmp_path))
    config.year_retrieval.enabled = True
    config.year_retrieval.processing.prerelease_recheck_days = 7
    config.logging.pending_verification_file = "pending.csv"
    config.logging.dry_run_report_file = "preview.json"
    snapshot_path = tmp_path / "library.json"
    config.caching.library_snapshot.cache_file = str(snapshot_path)
    config.caching.library_snapshot.compress = False
    logger = logging.getLogger(__name__)
    seed_queue = PendingVerificationService(config, logger, logger)
    await seed_queue.mark_for_verification("Seed artist", "Seed album")
    queue_path = tmp_path / "pending.csv"
    original_queue = queue_path.read_bytes()
    problematic_report = tmp_path / config.reporting.problematic_albums_path
    problematic_report.parent.mkdir(parents=True)
    original_problematic_report = b"Existing report\n"
    problematic_report.write_bytes(original_problematic_report)
    deps = DependencyContainer("test.yaml", logger, logger, logger, logger, dry_run=args.dry_run, skip_api_validation=True)
    external_api = Mock(spec=ExternalApiOrchestrator)
    external_api.get_album_year = AsyncMock(return_value=(lookup_year, False, 0, {}))
    track = TrackDict(
        id="AABBCCDDEEFF0011", name="Track", artist="Artist", album="Album", year=str(datetime.now(UTC).year), track_status="prerelease"
    )
    if lookup_year is not None:
        track = track.copy(artist="Seed artist", album="Seed album", year="1999", track_status="subscription")

    with (
        patch("services.dependency_container.load_config", return_value=config),
        patch("services.dependency_container.create_external_api_orchestrator", return_value=external_api),
        patch.object(AppleScriptClient, "initialize"),
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[track]),
    ):
        await deps.initialize()
        try:
            await deps.library_snapshot_service.save_snapshot([track])
            original_snapshot = snapshot_path.read_bytes()
            assert await Orchestrator(deps).run_command(args) == 0
            pending = await deps.pending_verification_service.get_all_pending_albums()
        finally:
            await deps.close()

    assert snapshot_path.read_bytes() == original_snapshot
    report_path = tmp_path / "preview.json"
    if not args.dry_run:
        assert [(entry.album, entry.reason.value) for entry in pending] == [("Seed album", "no_year_found"), ("Album", "prerelease")]
        assert queue_path.read_bytes() != original_queue
        assert problematic_report.read_bytes() != original_problematic_report
        assert not report_path.exists()
        return

    assert queue_path.read_bytes() == original_queue
    assert problematic_report.read_bytes() == original_problematic_report
    assert [entry.album for entry in pending] == ["Seed album"]
    actions = json.loads(report_path.read_text(encoding="utf-8"))
    if args.command == "verify_pending":
        external_api.get_album_year.assert_awaited_once_with("Seed artist", "Seed album", update_pending=False)
        if lookup_year is None:
            assert len(actions) == 1
            assert actions[0]["action"] == "record_recheck"
            assert actions[0]["attempt_count"] == 2
            assert datetime.fromisoformat(actions[0]["timestamp"]).tzinfo is not None
        else:
            assert any(action.get("track_id") == track.id and action.get("updates", {}).get("year") == lookup_year for action in actions)
            assert {"action": "remove_from_pending", "artist": "Seed artist", "album": "Seed album"} in actions
    else:
        external_api.get_album_year.assert_not_awaited()
        assert actions == [
            {
                "action": "mark_for_verification",
                "artist": "Artist",
                "album": "Album",
                "reason": "prerelease",
                "recheck_days": 7,
                "attempt_count": 1,
                "metadata": {"all_prerelease": "true", "prerelease_count": "1", "recheck_days": 7, "track_count": "1"},
            }
        ]


async def test_repeated_previews_on_one_orchestrator_report_only_current_actions(tmp_path: Path) -> None:
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name)
    recorded: list[dict[str, str]] = []

    async def simulate_update(*, artist: str, force: bool) -> None:
        """Interleave if possible and retain simulated actions even on failure."""
        assert force is False
        await asyncio.sleep(0)
        recorded.append({"action": "update_track", "artist": artist})
        if artist == "Failed":
            message = "update failed"
            raise RuntimeError(message)

    with (
        patch.object(MusicUpdater, "run_update_genres", side_effect=simulate_update),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=recorded),
    ):
        with pytest.raises(RuntimeError, match="update failed"):
            await orchestrator.run_command(_genre_args(artist="Failed"))

        assert await asyncio.gather(
            orchestrator.run_command(_genre_args(artist="First")),
            orchestrator.run_command(_genre_args(artist="Second")),
        ) == [0, 0]

    assert json.loads(report.read_text(encoding="utf-8")) == [{"action": "update_track", "artist": "Second"}]


@pytest.mark.parametrize(("locked", "exit_status"), [(True, 0), (False, 1)])
async def test_lock_year_reports_only_successful_previews(tmp_path: Path, locked: bool, exit_status: int) -> None:
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name)
    args = argparse.Namespace(command="lock_year", artist="Artist", album="Album", year="2001", dry_run=True, test_mode=False, fresh=False)
    action: dict[str, object] = {"action": "update_track", "track_id": "A1", "updates": {"year": "2001"}}
    track_actions: list[dict[str, object]] = []

    async def simulate_lock(*_args: object) -> bool:
        """Record a pending track update and return the lock command status."""
        track_actions.append(action)
        return locked

    with (
        patch.object(MusicUpdater, "run_lock_year", side_effect=simulate_lock),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=track_actions),
    ):
        assert await orchestrator.run_command(args) == exit_status

    assert report.exists() is locked
    if locked:
        assert json.loads(report.read_text(encoding="utf-8")) == [action]


async def test_lock_preview_records_lock_even_when_track_year_is_unchanged(tmp_path: Path) -> None:
    config = create_test_app_config(logs_base_dir=str(tmp_path / "state"))
    logger = logging.getLogger(__name__)
    locks = YearLockService(config, logger, logger)
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name, year_locks=locks)
    args = argparse.Namespace(command="lock_year", artist="Artist", album="Album", year="2001", dry_run=True, test_mode=False, fresh=False)
    track = TrackDict(id="A1", name="Track", artist="Artist", album="Album", year="2001")

    with (
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[track]),
        patch.object(YearRetriever, "write_album_year", return_value=([], [])),
    ):
        assert await orchestrator.run_command(args) == 0

    assert not Path(locks.locks_file_path).exists()
    assert json.loads(report.read_text(encoding="utf-8")) == [{"action": "lock_year", "artist": "Artist", "album": "Album", "year": "2001"}]


@pytest.mark.parametrize(("album", "exit_status"), [("Album", 0), ("Removed", 1)])
async def test_unlock_preview_reads_external_edits_and_preserves_lock_file(tmp_path: Path, album: str, exit_status: int) -> None:
    config = create_test_app_config(logs_base_dir=str(tmp_path / "state"))
    logger = logging.getLogger(__name__)
    locks = YearLockService(config, logger, logger)
    await locks.lock("Artist", "Removed", "2001", source=LockSource.COMMAND)
    external_locks = YearLockService(config, logger, logger)
    await external_locks.lock("Artist", "Album", "2001", source=LockSource.COMMAND)
    assert await external_locks.unlock("Artist", "Removed")
    locks_path = Path(locks.locks_file_path)
    original = locks_path.read_bytes()
    report = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, report.name, year_locks=locks)
    args = argparse.Namespace(command="unlock_year", artist="Artist", album=album, dry_run=True, test_mode=False, fresh=False)

    assert await orchestrator.run_command(args) == exit_status
    assert locks_path.read_bytes() == original
    if exit_status == 0:
        assert json.loads(report.read_text(encoding="utf-8")) == [{"action": "unlock_year", "artist": "Artist", "album": "Album"}]
    else:
        assert not report.exists()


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


async def test_serialization_failure_preserves_previous_report(tmp_path: Path) -> None:
    report = tmp_path / "preview.json"
    original = b'[{"action": "previous"}]\n'
    report.write_bytes(original)
    orchestrator = _make_orchestrator(tmp_path, report.name)
    track_actions: list[dict[str, object]] = []

    async def simulate_update(**_kwargs: object) -> None:
        """Record a value that causes JSON encoding to fail mid-write."""
        track_actions.append({"action": "update_track", "updates": object()})

    with (
        patch.object(MusicUpdater, "run_update_genres", side_effect=simulate_update),
        patch.object(TrackProcessor, "get_dry_run_actions", return_value=track_actions),
        pytest.raises(RuntimeError, match=r"preview\.json") as failure,
    ):
        await orchestrator.run_command(_genre_args())

    assert isinstance(failure.value.__cause__, TypeError)
    assert report.read_bytes() == original
    assert list(tmp_path.iterdir()) == [report]
