"""Verify the report through the normal command dispatcher."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import ANY, AsyncMock, Mock, PropertyMock, patch

import pytest

import main
from app.app_config import Config
from app.cli import CLI
from app.features.verify.database_verifier import DatabaseVerifier
from app.music_updater import MusicUpdater
from app.orchestrator import Orchestrator
from core.dry_run import DryRunAppleScriptClient
from core.apple_script_names import FETCH_TRACKS
from core.models.cache_types import LockSource
from core.models.protocols import AppleScriptClientProtocol
from core.models.track_models import ChangeLogEntry, TrackDict
from core.retry_handler import DatabaseRetryHandler
from core.run_tracking import IncrementalRunTracker
from core.tracks.genre_manager import GenreManager
from core.tracks.track_processor import TrackProcessor
from core.tracks.track_delta import FIELD_SEPARATOR, TrackState
from core.tracks.year_retriever import YearRetriever
from services.api.orchestrator import ExternalApiOrchestrator
from services.apple.applescript_client import AppleScriptClient
from services.cache.orchestrator import CacheOrchestrator
from services.cache.snapshot import LibrarySnapshotService
from services.dependency_container import DependencyContainer
from services.pending_verification import PendingVerificationService
from services.year_locks import YearLockService
from tests.factories import create_test_app_config, release_record
from tests.mocks.csv_mock import MockAnalytics

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _mock_music_library() -> Iterator[None]:
    with patch("app.orchestrator.is_music_app_running", return_value=True), patch("app.orchestrator.migrate_to_persistent_ids", AsyncMock()):
        yield


def _make_orchestrator(
    logs_dir: Path,
    report_file: str,
    *,
    dry_run: bool = True,
    year_locks: YearLockService | None = None,
    fresh_preview: bool = False,
    rename_config: Path | None = None,
) -> Orchestrator:
    config = create_test_app_config(logs_base_dir=str(logs_dir))
    config.logging.dry_run_report_file = report_file
    if rename_config is not None:
        config.artist_renamer.config_path = str(rename_config)
    logger = logging.getLogger(__name__)
    client = Mock(spec=AppleScriptClientProtocol)
    deps = Mock(
        app_config=config, console_logger=logger, error_logger=logger, analytics=MockAnalytics(), dry_run=dry_run, fresh_preview=fresh_preview
    )
    deps.cache_service.clear = AsyncMock()
    deps.library_snapshot_service.load_snapshot = AsyncMock(return_value=None)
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


async def test_dry_run_reports_both_artist_fields(tmp_path: Path) -> None:
    """Run the configured renamer through CLI dispatch and read the promised fields from the report."""
    rename_config = tmp_path / "renames.yaml"
    rename_config.write_text("Old Artist: New Artist\n", encoding="utf-8")
    orchestrator = _make_orchestrator(tmp_path, "preview.json", rename_config=rename_config)
    dry_client = orchestrator.deps.ap_client
    assert isinstance(dry_client, DryRunAppleScriptClient)
    track = TrackDict(id="AABBCCDDEEFF0011", name="Track", artist="Old Artist", album="Album", album_artist="Old Artist", track_status="purchased")

    with (
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[track]),
        patch.object(GenreManager, "update_genres_by_artist_async", new_callable=AsyncMock),
    ):
        assert await orchestrator.run_command(CLI().parse_args(["--dry-run", "genres", "--artist", "Old Artist"])) == 0

    (action,) = json.loads((tmp_path / "preview.json").read_text(encoding="utf-8"))
    assert action == {"action": "update_track", "track_id": track.id, "updates": {"artist": "New Artist", "album_artist": "New Artist"}}
    assert dry_client.get_actions() == []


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
        external_api.get_album_year.assert_awaited_once_with("Seed artist", "Seed album", update_pending=False, tracklist=ANY)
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


@pytest.mark.parametrize("mode", ["manual", "automatic", "preview"])
async def test_pending_verification_refreshes_attempts_report(tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture) -> None:
    """Publish the saved attempts from scheduled and explicit checks while leaving previews read-only."""
    dry_run = mode == "preview"
    orchestrator = _make_orchestrator(tmp_path, "preview.json", dry_run=dry_run)
    config = orchestrator.config
    config.reporting.min_attempts_for_report = 2
    config.pending_verification.auto_verify_days = 1
    logger = logging.getLogger(__name__)
    seed_queue = PendingVerificationService(config, logger, logger)
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=60)
        await seed_queue.mark_for_verification("Checked artist", "Checked album")
    queue_path = Path(seed_queue.pending_file_path)
    original_queue = queue_path.read_bytes()
    report = tmp_path / config.reporting.problematic_albums_path
    report.parent.mkdir(parents=True)
    report.write_bytes(b"Previous report\n")

    pending = orchestrator.deps.pending_verification_service
    await pending.initialize()
    flags = [] if mode == "automatic" else ["--force", "verify_pending"]
    if dry_run:
        flags.insert(0, "--dry-run")
    lookup = AsyncMock(return_value=(None, False, 0, {}))

    with (
        patch.object(orchestrator.deps.year_lock_service, "get_locked_year", return_value=None),
        patch.object(orchestrator.deps.external_api_service, "get_album_year", lookup),
        patch.object(DatabaseVerifier, "should_auto_verify", return_value=False),
        patch.object(MusicUpdater, "run_main_pipeline"),
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[]),
        caplog.at_level(logging.INFO),
    ):
        assert await orchestrator.run_command(CLI().parse_args(flags)) == 0

    lookup.assert_awaited_once_with("Checked artist", "Checked album", update_pending=False, tracklist=ANY)
    if dry_run:
        assert queue_path.read_bytes() == original_queue
        assert report.read_bytes() == b"Previous report\n"
        assert "Generated problematic albums report" not in caplog.text
        return

    await seed_queue.initialize()
    entry = await seed_queue.get_entry("Checked artist", "Checked album")
    assert entry is not None
    assert entry.attempt_count == 2
    with report.open(encoding="utf-8", newline="") as stream:
        (row,) = csv.DictReader(stream, strict=True)
    assert (row["Artist"], row["Album"]) == (entry.artist, entry.album)
    assert row["Total Attempts"] == str(entry.attempt_count)
    assert row["Last Attempt"] == entry.timestamp.date().isoformat()
    assert "Generated problematic albums report" in caplog.text


async def test_pending_report_retries_without_another_lookup(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A failed report publication preserves the previous CSV and can retry after the album is rescheduled."""
    orchestrator = _make_orchestrator(tmp_path, "preview.json", dry_run=False)
    config = orchestrator.config
    config.reporting.min_attempts_for_report = 2
    config.pending_verification.auto_verify_days = 14
    pending = orchestrator.deps.pending_verification_service
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=60)
        await pending.mark_for_verification("Checked artist", "Checked album")
    await pending.mark_for_verification("Next artist", "Next album", reason="prerelease", recheck_days=1)
    report = tmp_path / config.reporting.problematic_albums_path
    report.parent.mkdir(parents=True)
    previous_report = b"Previous report\n"
    report.write_bytes(previous_report)
    replace = Path.replace

    def fail_report_replace(path: Path, target: Path | str) -> Path:
        """Fail only the report publication after the queue has been saved."""
        if target == report:
            msg = "Report destination temporarily unavailable"
            raise OSError(msg)
        return replace(path, target)

    lookup = AsyncMock(return_value=(None, False, 0, {}))
    with (
        patch.object(orchestrator.deps.year_lock_service, "get_locked_year", return_value=None),
        patch.object(orchestrator.deps.external_api_service, "get_album_year", lookup),
        patch.object(DatabaseVerifier, "should_auto_verify", return_value=False),
        patch.object(MusicUpdater, "run_main_pipeline"),
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[]),
        caplog.at_level(logging.INFO),
    ):
        with patch.object(Path, "replace", fail_report_replace):
            assert await orchestrator.run_command(CLI().parse_args([])) == 0

        assert report.read_bytes() == previous_report
        assert "Report destination temporarily unavailable" in caplog.text
        assert "Generated problematic albums report" not in caplog.text
        assert await pending.should_auto_verify()
        assert await pending.get_attempt_count("Checked artist", "Checked album") == 2
        due, _ = await pending.get_verification_batch()
        assert not due

        assert await orchestrator.run_command(CLI().parse_args([])) == 0
        with report.open(encoding="utf-8", newline="") as stream:
            (row,) = csv.DictReader(stream, strict=True)
        assert (row["Album"], row["Total Attempts"]) == ("Checked album", "2")
        assert "Generated problematic albums report" in caplog.text
        report_mtime = report.stat().st_mtime_ns

        assert await orchestrator.run_command(CLI().parse_args([])) == 0
        assert report.stat().st_mtime_ns == report_mtime
        lookup.assert_awaited_once_with("Checked artist", "Checked album", update_pending=False, tracklist=ANY)

        with patch("services.pending_verification.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(days=2)
            assert await orchestrator.run_command(CLI().parse_args([])) == 0

    assert lookup.await_count == 2
    lookup.assert_awaited_with("Next artist", "Next album", update_pending=False, tracklist=ANY)


@pytest.mark.parametrize(
    ("flags", "music_running", "expected_album"),
    [
        pytest.param([], True, "Live album", id="incremental"),
        pytest.param(["--force"], True, "Live album", id="forced"),
        pytest.param(["update_years", "--artist", "Artist"], True, "Cached album", id="cached-artist"),
        pytest.param([], False, None, id="music-closed"),
        pytest.param(["--fresh"], True, "Live album", id="fresh-pipeline"),
        pytest.param(["--fresh", "update_years", "--artist", "Artist"], True, "Live album", id="fresh-artist"),
        pytest.param(["--fresh"], False, None, id="fresh-music-closed"),
    ],
)
async def test_preview_writes_only_report(
    tmp_path: Path, flags: list[str], music_running: bool, expected_album: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise the real preview lifecycle and check that the next incremental run is still due."""
    config = create_test_app_config(logs_base_dir=str(tmp_path), apple_scripts_dir=str(tmp_path))
    config.year_retrieval.enabled = True
    config.analytics.enabled = True
    config.logging.dry_run_report_file = "preview.json"
    config.caching.library_snapshot.compress = False
    snapshot_path = tmp_path / "cache/library_snapshot.json"
    config.caching.library_snapshot.cache_file = str(snapshot_path)
    logger = logging.getLogger(__name__)

    now = datetime.now(UTC)
    live_year = str(now.year)
    cached_track = TrackDict(
        id="0011223344556677", name="Old track", artist="Artist", album="Cached album", year=live_year, track_status="prerelease"
    )
    cache = CacheOrchestrator(config, logger)
    await cache.initialize()
    try:
        await cache.set_async("tracks_Artist", [cached_track])
        await cache.store_album_year("Artist", "Live album", "1995")
        await cache.set_cached_api_result("Artist", "Live album", source="musicbrainz", records=[release_record()])
        await cache.save_cache()
    finally:
        await cache.shutdown()
    snapshot = LibrarySnapshotService(config, logger)
    await snapshot.save_snapshot([cached_track])
    alternate_snapshot = snapshot_path.with_suffix(".json.gz")
    alternate_snapshot.write_bytes(b"Alternate format from a previous run")
    queue = PendingVerificationService(config, logger, logger)
    await queue.mark_for_verification("Seed artist", "Seed album")
    main_log = tmp_path / "main/main.log"
    main_log.parent.mkdir(parents=True, exist_ok=True)
    main_log.write_text("Previous live run\n", encoding="utf-8")
    marker = Path(IncrementalRunTracker(config).get_last_run_file_path())
    marker.write_text((now - timedelta(days=1)).isoformat(), encoding="utf-8")
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.rglob("*") if path.is_file()}
    verifier = DatabaseVerifier(
        ap_client=Mock(spec=AppleScriptClientProtocol),
        config=config,
        analytics=Mock(),
        console_logger=logger,
        error_logger=logger,
        db_verify_logger=logger,
    )
    assert await verifier.can_run_incremental()

    live_id = "1122334455667788"
    date_added = now.strftime("%Y-%m-%d %H:%M:%S")
    output = FIELD_SEPARATOR.join(
        [live_id, "Live track", "Artist", "Artist", "Live album", "Rock", date_added, "", "prerelease", live_year, "", ""],
    )
    external_api = Mock(spec=ExternalApiOrchestrator)
    external_api.get_album_year = AsyncMock(return_value=(None, False, 0, {}))
    config_path = str(tmp_path / "test.yaml")
    args = CLI().parse_args(["--config", config_path, "--dry-run", *flags])
    attempted_deletions: list[Path] = []
    unlink = Path.unlink

    def preserve_alternate(path: Path, *, missing_ok: bool = False) -> None:
        """Observe startup cleanup while preserving the alternate snapshot fixture."""
        if path == alternate_snapshot:
            attempted_deletions.append(path)
        else:
            unlink(path, missing_ok=missing_ok)

    with (
        caplog.at_level(logging.INFO, logger=logger.name),
        patch.object(CLI, "parse_args", return_value=args),
        patch.object(Config, "load", return_value=config),
        patch.object(Config, "resolved_path", new_callable=PropertyMock, return_value=config_path),
        patch("core.logger.create_console_logger", return_value=logger),
        patch("app.orchestrator.is_music_app_running", return_value=music_running),
        patch("services.dependency_container.load_config", return_value=config),
        patch("services.dependency_container.create_external_api_orchestrator", return_value=external_api),
        patch.object(AppleScriptClient, "initialize"),
        patch.object(AppleScriptClient, "run_script", return_value=output) as read_music,
        patch.object(AppleScriptClient, "fetch_all_track_states", return_value={live_id: TrackState(live_year, "prerelease")}),
        patch.object(DatabaseVerifier, "should_auto_verify", return_value=False),
        patch.object(PendingVerificationService, "should_auto_verify", return_value=False),
        patch.object(Path, "unlink", autospec=True, side_effect=preserve_alternate),
    ):
        if music_running:
            await main.main_async()
        else:
            with pytest.raises(SystemExit) as exit_info:
                await main.main_async()
            assert exit_info.value.code == 75

    report = tmp_path / "preview.json"
    assert await verifier.can_run_incremental()
    assert not attempted_deletions
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.rglob("*") if path.is_file() and path != report} == before
    assert "Analytics HTML report generated" not in caplog.text
    if not music_running:
        read_music.assert_not_awaited()
        assert not report.exists()
        return

    if expected_album == "Cached album":
        read_music.assert_not_awaited()
    else:
        assert any(call.args[0] == FETCH_TRACKS for call in read_music.await_args_list)
    actions = json.loads(report.read_bytes())
    assert [(action["artist"], action["album"]) for action in actions if action["action"] == "mark_for_verification"] == [("Artist", expected_album)]


@pytest.mark.parametrize("flags", [[], ["--fresh"]], ids=["ordinary", "fresh"])
@pytest.mark.parametrize("command", ["rotate_keys", "rotate-keys"])
async def test_preview_refuses_key_rotation(tmp_path: Path, flags: list[str], command: str) -> None:
    """Keep a command with no simulation from writing during the preview."""
    orchestrator = _make_orchestrator(tmp_path, "preview.json")
    args = CLI().parse_args(["--dry-run", *flags, command])
    with patch.object(Orchestrator, "_run_rotate_encryption_keys") as rotate:
        with pytest.raises(ValueError, match="Key rotation cannot run with --dry-run"):
            await orchestrator.run_command(args)
        rotate.assert_not_called()
    assert not (tmp_path / "preview.json").exists()


async def test_fresh_preview_requires_an_isolated_cache(tmp_path: Path) -> None:
    """An in-process caller cannot clear the working cache by combining both flags."""
    orchestrator = _make_orchestrator(tmp_path, "preview.json")
    with (
        patch.object(orchestrator.deps.cache_service, "clear") as clear,
        pytest.raises(RuntimeError, match="Fresh dry runs require an isolated preview cache"),
    ):
        await orchestrator.run_command(CLI().parse_args(["--dry-run", "--fresh"]))
    clear.assert_not_awaited()
    assert not (tmp_path / "preview.json").exists()


@pytest.mark.parametrize("command", ["revert_years", "restore_release_years", "lock_year"])
@pytest.mark.parametrize("fresh", [False, True], ids=["ordinary", "fresh"])
async def test_preview_reports_year_locks_without_writing_them(tmp_path: Path, command: str, fresh: bool) -> None:
    config = create_test_app_config(logs_base_dir=str(tmp_path))
    logger = logging.getLogger(__name__)
    locks = YearLockService(config, logger, logger)
    await locks.lock("Seed", "Existing album", "1995", source=LockSource.COMMAND)
    locks_path = Path(locks.locks_file_path)
    report_path = tmp_path / "csv/changes_report.csv"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("change_type,artist,album,track_name,year_before_mgu\nyear,Artist,Album,Track,2004\n", encoding="utf-8")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    preview = tmp_path / "preview.json"
    orchestrator = _make_orchestrator(tmp_path, preview.name, year_locks=locks, fresh_preview=fresh)
    orchestrator.config.logging.changes_report_file = "csv/changes_report.csv"
    track = TrackDict(
        id="AABBCCDDEEFF0011", name="Track", artist="Artist", album="Album", year="2010", release_year="2004", track_status="subscription"
    )
    change = ChangeLogEntry(
        timestamp="2026-01-01T00:00:00Z", change_type="year_update", track_id=track.id, artist="Artist", album_name="Album", year_set_by_mgu="2004"
    )
    year_flag = ["--year", "2004"] if command == "lock_year" else []
    flags = ["--fresh"] if fresh else []
    args = CLI().parse_args(["--dry-run", *flags, command, "--artist", "Artist", "--album", "Album", *year_flag])
    with (
        patch.object(TrackProcessor, "fetch_tracks_async", return_value=[track]),
        patch.object(YearRetriever, "write_album_year", return_value=([track.copy(year="2004")], [change])),
    ):
        assert await orchestrator.run_command(args) == 0

    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file() and path != preview} == before
    assert locks.get_locked_year("Artist", "Album") is None
    assert locks_path.read_bytes() == before[locks_path]
    assert {"action": "lock_year", "artist": "Artist", "album": "Album", "year": "2004"} in json.loads(preview.read_bytes())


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
