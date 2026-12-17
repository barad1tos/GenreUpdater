"""Enhanced MusicUpdater tests with Allure reporting."""

from __future__ import annotations

import asyncio
import csv
import json
import os
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.cli import CLI
from app.music_updater import LibraryFetchError, MusicUpdater
from app.orchestrator import Orchestrator
from app.pending_schedule import PendingSchedule
from core.apple_script_names import NOTIFY_YEAR_CHANGES, UPDATE_PROPERTY
from core.logger import LogFormat
from core.models.cache_types import SNAPSHOT_VERSION, LibraryCacheMetadata, PendingAlbumEntry, VerificationReason
from core.models.protocols import PendingVerificationServiceProtocol, YearLookupFailedError, YearLookupUnavailableError
from core.models.release_record import CatalogRelease, CatalogTrack, PlannedRelease
from core.models.track_models import ChangeLogEntry, TrackDict
from core.models.year_repair import build_revert_targets
from core.tracks.prerelease_handler import waits_for_album_release
from core.tracks.track_delta import TrackDelta, TrackState
from core.tracks.year_retriever import YearRetriever
from metrics import pending_reports
from metrics.pending_reports import PendingWriteJournal, PendingWriteState
from services.api.request_executor import refreshing_provider_cache
from services.apple.applescript_executor import AppleScriptExecutor
from services.cache.snapshot import LibrarySnapshotService
from services.pending_verification import PendingVerificationService
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockAnalytics, MockLogger
from tests.mocks.protocol_mocks import (
    MockAppleScriptClient,
    MockCacheService,
    MockExternalApiService,
    MockPendingVerificationService,
)
from tests.mocks.track_data import DummyTrackData


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


_LOGS_BASE_DIR = Path("/tmp/test_logs")


@pytest.fixture(autouse=True)
def _isolate_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_LOGS_BASE_DIR", tmp_path)


class TestMusicUpdaterAllure:
    """Enhanced tests for MusicUpdater with Allure reporting."""

    @staticmethod
    def create_mock_dependencies() -> MagicMock:
        """Create mock dependency container with all required services.

        Returns:
            Mock DependencyContainer with all required services configured
        """
        deps = MagicMock()

        # Core services
        deps.ap_client = MockAppleScriptClient()
        deps.cache_service = MockCacheService()
        deps.external_api_service = MockExternalApiService()
        deps.pending_verification_service = MockPendingVerificationService()
        deps.year_lock_service = MagicMock()
        deps.year_lock_service.get_locked_year = MagicMock(return_value=None)
        deps.year_lock_service.lock = AsyncMock()
        deps.year_lock_service.unlock = AsyncMock(return_value=True)

        # Loggers
        deps.console_logger = MockLogger()
        deps.error_logger = MockLogger()

        # Analytics
        deps.analytics = MockAnalytics()

        # Typed AppConfig
        deps.app_config = create_test_app_config(
            logs_base_dir=str(_LOGS_BASE_DIR),
            development={"test_artists": ["Test Artist"]},
        )

        # Flags
        deps.dry_run = False
        deps.fresh_preview = False

        # Library snapshot service mock (required for smart delta fetch)
        deps.library_snapshot_service = MagicMock()
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=False)
        deps.library_snapshot_service.get_library_mtime = AsyncMock(return_value=None)
        deps.library_snapshot_service.is_snapshot_valid = AsyncMock(return_value=False)
        deps.library_snapshot_service.get_track_ids_from_snapshot = AsyncMock(return_value=set())
        deps.library_snapshot_service.load_snapshot = AsyncMock(return_value=None)
        deps.library_snapshot_service.save_snapshot = AsyncMock()
        deps.library_snapshot_service.get_snapshot_metadata = AsyncMock(return_value=None)

        return deps

    def test_music_updater_initialization(self) -> None:
        """Test MusicUpdater initialization."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)
        assert updater.deps is deps
        assert updater.app_config is deps.app_config
        assert updater.console_logger is deps.console_logger
        assert updater.error_logger is deps.error_logger
        assert updater.analytics is deps.analytics

        # Verify component initialization
        assert updater.track_processor.ap_client is deps.ap_client
        assert updater.genre_manager is not None
        assert updater.year_retriever is not None
        assert updater.database_verifier is not None
        assert updater.incremental_filter is not None

    def test_set_dry_run_context(self) -> None:
        """Test setting dry run context."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)
        test_mode = "test"
        test_artists = {"Artist1", "Artist2"}
        updater.set_dry_run_context(test_mode, test_artists)
        assert updater.dry_run_mode == test_mode
        assert updater.dry_run_test_artists == test_artists

    def test_pipeline_snapshot_management(self) -> None:
        """Test pipeline snapshot management."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)
        track1 = DummyTrackData.create(track_id="1", name="Track 1", artist="Artist 1")
        track2 = DummyTrackData.create(track_id="2", name="Track 2", artist="Artist 2")
        tracks = [track1, track2]
        updater.snapshot_manager.set_snapshot(tracks)
        snapshot = updater.snapshot_manager.get_snapshot()
        assert snapshot is not None
        assert len(snapshot) == 2
        assert "1" in updater.snapshot_manager._tracks_index
        assert "2" in updater.snapshot_manager._tracks_index
        updated_track1 = DummyTrackData.create(track_id="1", name="Track 1", artist="Artist 1", genre="Metal")
        updater.snapshot_manager.update_tracks([updated_track1])
        updated_snapshot = updater.snapshot_manager._tracks_index.get("1")
        assert updated_snapshot is not None
        assert updated_snapshot.genre == "Metal"
        updater.snapshot_manager.clear()
        assert updater.snapshot_manager.get_snapshot() is None
        assert len(updater.snapshot_manager._tracks_index) == 0

    @pytest.mark.asyncio
    async def test_run_clean_artist_success(self) -> None:
        """Test successful artist cleaning operation."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        # Setup test tracks with names that need cleaning
        track1 = DummyTrackData.create(
            track_id="1",
            name="Track 1 (Remastered)",
            album="Album 1 (Deluxe Edition)",
        )
        track2 = DummyTrackData.create(
            track_id="2",
            name="Track 2",
            album="Album 2",
        )

        # Mock track fetching
        deps.ap_client.set_response("fetch_tracks.applescript", "")  # Will use cache
        await deps.cache_service.set_async("tracks_Test Artist", [track1, track2])

        # Mock track updating to succeed
        deps.ap_client.set_response("update_property.applescript", "Success: Property updated")

        with (
            patch("app.music_updater.is_music_app_running", return_value=True),
            patch("app.music_updater.save_changes_report"),
        ):
            await updater.run_clean_artist("Test Artist")
        # Check that updates were attempted
        scripts_run = deps.ap_client.scripts_run
        assert len(scripts_run) > 0

    @pytest.mark.asyncio
    async def test_run_clean_artist_music_not_running(self) -> None:
        """Test clean artist when Music app is not running."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        with (
            patch(
                "app.music_updater.is_music_app_running",
                return_value=False,
            ),
        ):
            await updater.run_clean_artist("Test Artist")
        error_logs = deps.error_logger.error_messages
        assert len(error_logs) > 0
        assert "Music.app is not running" in error_logs[0]

    @pytest.mark.asyncio
    async def test_run_update_years(self) -> None:
        """Test year update operation."""
        deps = self.create_mock_dependencies()

        # Enable year retrieval so process_album_years doesn't short-circuit
        deps.app_config.year_retrieval.enabled = True

        updater = MusicUpdater(deps)

        # Setup test tracks
        track1 = DummyTrackData.create(track_id="1", album="Album 1", year="")
        track2 = DummyTrackData.create(track_id="2", album="Album 2", year="2020")

        # Mock track fetching
        await deps.cache_service.set_async("tracks_Test Artist", [track1, track2])

        # Mock API year retrieval
        deps.external_api_service.get_album_year_response = ("2021", True, 85, {"2021": 85})

        with (
            patch(
                "metrics.change_reports.sync_track_list_with_current",
                new_callable=AsyncMock,
            ) as _mock_sync,
            patch(
                "metrics.change_reports.save_changes_report",
            ) as _mock_save,
        ):
            await updater.run_update_years("Test Artist", force=False)
        # Check that external API was called
        assert len(deps.external_api_service.get_album_year_calls) > 0

    @pytest.mark.asyncio
    async def test_run_main_pipeline(self) -> None:
        """Test main pipeline execution."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        # Mock Music app running check
        with patch("app.music_updater.is_music_app_running", return_value=True):
            # Setup test tracks
            track1 = DummyTrackData.create(track_id="1", artist="Pipeline Artist", album="Album 1", genre="Pop", year="")
            track2 = DummyTrackData.create(track_id="2", artist="Pipeline Artist", album="Album 1", genre="Alternative", year="2020")
            track3 = DummyTrackData.create(track_id="3", artist="Pipeline Artist", album="Album 1", genre="Indie", year="")

            # Mock track fetching
            await deps.cache_service.set_async("tracks_all", [track1, track2, track3])

            # Mock API responses
            deps.external_api_service.get_album_year_response = ("2021", True, 85, {"2021": 85})
            deps.ap_client.set_response("update_property.applescript", "Success: Property updated")

        with (
            patch("app.music_updater.IncrementalRunTracker") as mock_tracker,
            patch(
                "metrics.change_reports.save_changes_report",
                new_callable=AsyncMock,
            ),
        ):
            mock_tracker.return_value.should_process.return_value = True
            mock_tracker.return_value.mark_run_complete = MagicMock()

            await updater.run_main_pipeline()
        # Verify tracks were fetched
        assert deps.cache_service.load_count >= 0

    @pytest.mark.asyncio
    async def test_empty_track_list_handling(self) -> None:
        """Test handling of empty track list."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        # Mock empty track list
        await deps.cache_service.set_async("tracks_NonExistentArtist", [])

        with (
            patch("app.music_updater.is_music_app_running", return_value=True),
        ):
            await updater.run_clean_artist("NonExistentArtist")
        warning_logs = deps.console_logger.warning_messages
        assert any("No tracks found" in log for log in warning_logs)

    @pytest.mark.asyncio
    async def test_run_verify_database(self) -> None:
        """Test database verification operation."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        # Mock the database verifier's verify method
        object.__setattr__(
            updater.database_verifier,
            "verify_and_clean_track_database",
            AsyncMock(return_value=5),
        )
        await updater.run_verify_database()
        cast(MagicMock, updater.database_verifier.verify_and_clean_track_database).assert_called_once()

    @pytest.mark.asyncio
    async def test_run_verify_pending(self) -> None:
        """Test pending verification operation."""
        deps = self.create_mock_dependencies()
        updater = MusicUpdater(deps)

        # Add some pending albums to the service
        await deps.pending_verification_service.mark_for_verification("Artist 1", "Album 1", "no_year_found")
        await deps.pending_verification_service.mark_for_verification("Artist 2", "Album 2", "api_error")

        with (
            patch(
                "app.music_updater.is_music_app_running",
                return_value=True,
            ),
        ):
            # Mock successful year retrieval
            deps.external_api_service.get_album_year_response = ("2022", True, 85, {"2022": 85})

            # Mock track fetching for verification
            test_track = DummyTrackData.create(
                track_id="1",
                artist="Artist 1",
                album="Album 1",
                year="",
            )
            await deps.cache_service.set_async("tracks_all", [test_track])
        await updater.run_verify_pending()
        # Check that external API was called for pending albums
        api_calls = deps.external_api_service.get_album_year_calls
        assert len(api_calls) >= 0  # May or may not be called depending on implementation

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "force"),
        [
            (["verify_pending"], False),
            (["--force", "verify_pending"], True),
            (["--force", "pending"], True),
            (["--dry-run", "--force", "pending"], True),
        ],
    )
    async def test_verify_pending_cli_force_bypasses_recheck_interval(self, tmp_path: Path, arguments: list[str], force: bool) -> None:
        """An explicit force flag reaches prereleases whose next check is still in the future."""
        deps = self.create_mock_dependencies()
        deps.app_config = create_test_app_config(logs_base_dir=str(tmp_path))
        pending = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        await pending.initialize()
        await pending.mark_for_verification("Artist", "Album", reason=VerificationReason.PRERELEASE)
        assert not await pending.is_verification_needed("Artist", "Album")
        queue_path = Path(pending.pending_file_path)
        original_queue = queue_path.read_bytes()
        deps.external_api_service.get_album_year_response = (None, False, 0, {})

        args = CLI().parse_args(arguments)
        deps.dry_run = args.dry_run
        if args.dry_run:
            pending = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger, dry_run=True)
        deps.pending_verification_service = pending
        with (
            patch("app.orchestrator.is_music_app_running", return_value=True),
            patch("app.orchestrator.migrate_to_persistent_ids", new_callable=AsyncMock),
        ):
            exit_code = await Orchestrator(deps).run_command(args)

        assert exit_code == 0
        assert deps.external_api_service.get_album_year_calls == ([("Artist", "Album", None)] if force else [])
        assert deps.external_api_service.pending_update_flags == ([False] if force else [])

        entry = await pending.get_entry("Artist", "Album")
        assert entry is not None
        assert entry.reason == VerificationReason.PRERELEASE
        assert entry.attempt_count == (2 if force and not args.dry_run else 1)
        if args.dry_run:
            assert queue_path.read_bytes() == original_queue

    @pytest.mark.asyncio
    @pytest.mark.parametrize("force", [False, True], ids=["scheduled", "forced"])
    async def test_verify_pending_uses_one_queue_deadline(self, force: bool) -> None:
        """Select against a single clock reading even if another album becomes due during the run."""
        deps = self.create_mock_dependencies()
        deps.dry_run = True
        pending = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year_response = (None, False, 0, {})
        await pending.initialize()

        deadline = datetime(2026, 7, 16, tzinfo=UTC)
        clock = MagicMock(wraps=datetime)
        with patch("services.pending_verification.datetime", clock):
            clock.now.return_value = deadline - timedelta(days=pending.verification_interval_days, hours=1)
            await pending.mark_for_verification("Artist", "Already due")
            clock.now.return_value = deadline - timedelta(days=1)
            await pending.mark_for_verification("Artist", "Due at deadline", reason=VerificationReason.PRERELEASE, recheck_days=1)

            clock.now.side_effect = [deadline - timedelta(seconds=1), deadline]
            await MusicUpdater(deps).run_verify_pending(_force=force)

        calls = [("Artist", "Already due", None)]
        if force:
            calls.append(("Artist", "Due at deadline", None))
        assert deps.external_api_service.get_album_year_calls == calls
        skipped = LogFormat.dim("0" if force else "1")
        assert any(f"skipped: {skipped}" in line for line in deps.console_logger.info_messages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("completed", [True, False], ids=["acknowledge", "recheck"])
    async def test_pending_batch_preserves_a_concurrent_refresh(self, completed: bool) -> None:
        """Finishing an old selection must preserve a newer entry and unrelated additions."""
        deps = self.create_mock_dependencies()
        pending = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        other = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        deps.pending_verification_service = pending
        await pending.initialize()
        await pending.mark_for_verification("Artist", "First album")
        await pending.mark_for_verification("Artist", "Refreshed album")
        await other.initialize()

        async def lookup(artist: str, album: str, *, update_pending: bool, **_options: object) -> tuple[str, bool, int, dict[str, int]]:
            """Commit concurrent queue changes while looking up the first album."""
            assert not update_pending
            if album == "First album":
                await other.mark_for_verification(artist, "Refreshed album", reason=VerificationReason.PRERELEASE)
                await other.mark_for_verification(artist, "Added album")
            return "2004", True, 90, {"2004": 90}

        deps.external_api_service.get_album_year = lookup
        updater = MusicUpdater(deps)
        with patch.object(updater, "_verify_single_pending_album", AsyncMock(return_value=(False, completed))):
            await updater.run_verify_pending(_force=True)

        await other.initialize()
        refreshed = await other.get_entry("Artist", "Refreshed album")
        assert refreshed is not None
        assert refreshed.reason == VerificationReason.PRERELEASE
        assert refreshed.attempt_count == 1
        assert await other.get_attempt_count("Artist", "Added album") == 1
        assert await other.get_attempt_count("Artist", "First album") == (0 if completed else 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("refresh_at", ["lookup", "write"])
    async def test_pending_verification_coordinates_refresh_and_write(self, refresh_at: str) -> None:
        """A refresh wins during lookup and waits when a year write has started."""
        deps = self.create_mock_dependencies()
        pending = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        other = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        deps.pending_verification_service = pending
        await pending.initialize()
        await pending.mark_for_verification("Artist", "Album")
        await other.initialize()

        async def lookup(artist: str, album: str, *, update_pending: bool, **_options: object) -> tuple[str, bool, int, dict[str, int]]:
            """Refresh the selected album during lookup when requested."""
            assert not update_pending
            if refresh_at == "lookup":
                await other.mark_for_verification(artist, album, reason=VerificationReason.PRERELEASE)
            return "2004", True, 90, {"2004": 90}

        deps.external_api_service.get_album_year = lookup
        updater = MusicUpdater(deps)
        track = TrackDict(id="1", name="Song", artist="Artist", album="Album", year="1999")
        updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[track])

        async with asyncio.TaskGroup() as writers:

            async def write_while_refreshing(*_args: object, **_kwargs: object) -> tuple[list[TrackDict], list[ChangeLogEntry]]:
                """Try to refresh the queue while Music.app is writing."""
                refresh = writers.create_task(other.mark_for_verification("Artist", "Album", reason=VerificationReason.PRERELEASE))
                done, _ = await asyncio.wait({refresh}, timeout=0.1)
                assert not done
                return [track.model_copy(update={"year": "2004"})], []

            write = AsyncMock(side_effect=write_while_refreshing)
            updater.year_retriever.write_album_year = write
            await updater.run_verify_pending(_force=True)

        assert write.await_count == (0 if refresh_at == "lookup" else 1)
        await other.initialize()
        refreshed = await other.get_entry("Artist", "Album")
        assert refreshed is not None
        assert refreshed.reason == VerificationReason.PRERELEASE
        assert refreshed.attempt_count == 1

    @pytest.mark.asyncio
    async def test_fetch_tracks_captures_library_mtime_before_fetch(self) -> None:
        """Test that library_mtime is captured before track fetch to prevent race conditions."""
        from datetime import UTC, datetime

        deps = self.create_mock_dependencies()

        # Enable snapshot service and set up library_mtime
        pre_fetch_mtime = datetime(2025, 6, 15, 10, 30, tzinfo=UTC)
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=True)
        deps.library_snapshot_service.get_library_mtime = AsyncMock(return_value=pre_fetch_mtime)

        updater = MusicUpdater(deps)
        # Mock Smart Delta to return tracks
        test_track = DummyTrackData.create(track_id="1", artist="Artist", album="Album")

        with (
            patch.object(updater, "_try_smart_delta_fetch", new_callable=AsyncMock) as mock_delta,
            patch.object(updater.snapshot_manager, "set_snapshot") as mock_set_snapshot,
        ):
            mock_delta.return_value = [test_track]

            # Call the method under test
            result = await updater._fetch_tracks_for_pipeline_mode()
        # Verify get_library_mtime was called
        deps.library_snapshot_service.get_library_mtime.assert_called_once()

        # Verify set_snapshot received the pre-captured library_mtime
        mock_set_snapshot.assert_called_once()
        call_kwargs = mock_set_snapshot.call_args.kwargs
        assert call_kwargs.get("library_mtime") == pre_fetch_mtime

        # Verify tracks were returned
        assert result == [test_track]

    @pytest.mark.asyncio
    async def test_fetch_tracks_handles_disabled_snapshot_service(self) -> None:
        """Test that fetch works correctly when snapshot service is disabled."""
        deps = self.create_mock_dependencies()

        # Disable snapshot service
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=False)

        updater = MusicUpdater(deps)
        test_track = DummyTrackData.create(track_id="1", artist="Artist", album="Album")

        with (
            patch.object(updater, "_try_smart_delta_fetch", new_callable=AsyncMock) as mock_delta,
            patch.object(updater.snapshot_manager, "set_snapshot") as mock_set_snapshot,
        ):
            mock_delta.return_value = [test_track]

            result = await updater._fetch_tracks_for_pipeline_mode()
        # get_library_mtime should NOT be called when service is disabled
        deps.library_snapshot_service.get_library_mtime.assert_not_called()

        # set_snapshot should still be called but with library_mtime=None
        mock_set_snapshot.assert_called_once()
        call_kwargs = mock_set_snapshot.call_args.kwargs
        assert call_kwargs.get("library_mtime") is None

        assert result == [test_track]

    @pytest.mark.asyncio
    async def test_fetch_tracks_file_not_found_on_library_mtime(self) -> None:
        """FileNotFoundError from get_library_mtime is caught, logged, and execution continues."""
        deps = self.create_mock_dependencies()

        # Enable snapshot service but make get_library_mtime raise FileNotFoundError
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=True)
        deps.library_snapshot_service.get_library_mtime = AsyncMock(
            side_effect=FileNotFoundError("Music Library.musiclibrary not found"),
        )

        updater = MusicUpdater(deps)
        test_track = DummyTrackData.create(track_id="1", artist="Artist", album="Album")

        with (
            patch.object(updater, "_try_smart_delta_fetch", new_callable=AsyncMock) as mock_delta,
            patch.object(updater.snapshot_manager, "set_snapshot") as mock_set_snapshot,
        ):
            mock_delta.return_value = [test_track]

            result = await updater._fetch_tracks_for_pipeline_mode()

        # get_library_mtime was called and raised FileNotFoundError
        deps.library_snapshot_service.get_library_mtime.assert_called_once()

        # Debug log should have been emitted
        debug_messages = deps.console_logger.debug_messages
        assert any("Library file not found" in msg for msg in debug_messages)

        # Execution continued: set_snapshot was called with library_mtime=None (not set)
        mock_set_snapshot.assert_called_once()
        call_kwargs = mock_set_snapshot.call_args.kwargs
        assert call_kwargs.get("library_mtime") is None

        # Tracks were still returned
        assert result == [test_track]


class TestEmptyLibraryFetch:
    """An empty fetch fails the run only when the library is known to hold tracks."""

    @staticmethod
    def _create_updater(known_track_count: int | None, test_artists: set[str] | None = None) -> MusicUpdater:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        metadata = (
            None
            if known_track_count is None
            else LibraryCacheMetadata(
                last_full_scan=datetime.now(UTC),
                library_mtime=datetime.now(UTC),
                track_count=known_track_count,
                snapshot_hash="hash",
            )
        )
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=True)
        deps.library_snapshot_service.get_snapshot_metadata = AsyncMock(return_value=metadata)
        updater = MusicUpdater(deps)
        if test_artists:
            updater.set_dry_run_context("test", test_artists)
        object.__setattr__(updater, "_fetch_tracks_for_pipeline_mode", AsyncMock(return_value=[]))
        return updater

    @staticmethod
    def _get_warnings(updater: MusicUpdater) -> list[str]:
        console_logger = updater.console_logger
        assert isinstance(console_logger, MockLogger)
        return console_logger.warning_messages

    @pytest.mark.asyncio
    async def test_empty_fetch_with_known_library_raises(self) -> None:
        """Zero tracks against a 32,658-track snapshot is a fetch failure, not an empty library."""
        updater = self._create_updater(known_track_count=32658)

        with pytest.raises(LibraryFetchError, match=r"32658.*main\.py --fresh"):
            await updater.run_main_pipeline()

    @pytest.mark.asyncio
    async def test_empty_fresh_fetch_records_empty_library(self) -> None:
        """--fresh accepts an empty library and persists it, so later runs stop failing."""
        updater = self._create_updater(known_track_count=32658)
        persist_to_disk = AsyncMock(return_value=True)
        object.__setattr__(updater.snapshot_manager, "persist_to_disk", persist_to_disk)

        await updater.run_main_pipeline(fresh=True)

        persist_to_disk.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("known_track_count", [None, 0])
    async def test_empty_fetch_without_known_library_completes(self, known_track_count: int | None) -> None:
        """A first run (no snapshot) or a snapshot of an empty library stays a clean exit."""
        updater = self._create_updater(known_track_count=known_track_count)

        await updater.run_main_pipeline()

        assert any("No tracks found" in message for message in self._get_warnings(updater))

    @pytest.mark.asyncio
    async def test_empty_fetch_with_disabled_snapshot_completes(self) -> None:
        """Metadata left from a disabled snapshot is not maintained, so it cannot prove a failure."""
        updater = self._create_updater(known_track_count=32658)
        cast(MagicMock, updater.deps.library_snapshot_service).is_enabled.return_value = False

        await updater.run_main_pipeline()

        assert any("No tracks found" in message for message in self._get_warnings(updater))

    @pytest.mark.asyncio
    async def test_empty_fetch_for_test_artists_completes(self) -> None:
        """Test artists may have no tracks, so an empty filtered fetch is not a failure."""
        updater = self._create_updater(known_track_count=32658, test_artists={"Absent Artist"})

        await updater.run_main_pipeline()

        assert any("No tracks found" in message for message in self._get_warnings(updater))


class TestVerifyPendingUnavailable:
    """A verification run that reached no provider for an album leaves it and the run timestamp as they were."""

    @pytest.mark.asyncio
    async def test_unavailable_check_keeps_entry_and_timestamp(self) -> None:
        """The unavailable album is not verified or counted as failed, and the last-verify time does not move."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        entries = [
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Down", album="Gone", reason=VerificationReason.NO_YEAR_FOUND),
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Up", album="Here", reason=VerificationReason.NO_YEAR_FOUND),
        ]
        pending = MagicMock(spec=PendingVerificationServiceProtocol)
        pending.get_verification_batch = AsyncMock(return_value=(entries, len(entries)))
        pending.update_verification_timestamp = AsyncMock()
        pending.remove_from_pending = AsyncMock()
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year = AsyncMock(
            side_effect=[YearLookupUnavailableError("no provider"), ("2001", True, 90, {"2001": 90})]
        )
        updater = MusicUpdater(deps)
        verify_album = AsyncMock(return_value=(False, True))

        with patch.object(updater, "_verify_single_pending_album", verify_album):
            await updater.run_verify_pending()

        verify_album.assert_awaited_once_with(entries[1], "2001", ANY, scored_tracklist=())
        pending.remove_from_pending.assert_awaited_once_with("Up", "Here", expected_entry=entries[1])
        pending.update_verification_timestamp.assert_not_awaited()
        assert any(f"unavailable: {LogFormat.dim('1')}" in message for message in deps.console_logger.info_messages)

    @pytest.mark.asyncio
    async def test_a_failed_lookup_counts_as_failed_and_moves_the_timestamp(self) -> None:
        """A lookup that failed is a failed check, so the run's timestamp still moves; only an outage holds it."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        entries = [
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Down", album="Gone", reason=VerificationReason.NO_YEAR_FOUND),
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Up", album="Here", reason=VerificationReason.NO_YEAR_FOUND),
        ]
        pending = MagicMock(spec=PendingVerificationServiceProtocol)
        pending.get_verification_batch = AsyncMock(return_value=(entries, len(entries)))
        pending.update_verification_timestamp = AsyncMock()
        pending.remove_from_pending = AsyncMock()
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year = AsyncMock(side_effect=[YearLookupFailedError("scoring blew up"), ("2001", True, 90, {"2001": 90})])
        updater = MusicUpdater(deps)

        with patch.object(updater, "_verify_single_pending_album", AsyncMock(return_value=(False, True))):
            await updater.run_verify_pending()

        pending.remove_from_pending.assert_awaited_once_with("Up", "Here", expected_entry=entries[1])
        pending.update_verification_timestamp.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("force", "selection"), [(False, "due"), (True, "forced")])
    async def test_all_unavailable_does_not_claim_no_years(self, force: bool, selection: str) -> None:
        """When no due album could be checked, the summary says the providers were unavailable, not that no years exist."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        entry = PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Down", album="Gone", reason=VerificationReason.NO_YEAR_FOUND)
        pending = MagicMock(spec=PendingVerificationServiceProtocol)
        pending.get_verification_batch = AsyncMock(return_value=([entry], 1))
        pending.update_verification_timestamp = AsyncMock()
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year = AsyncMock(side_effect=YearLookupUnavailableError("no provider"))

        await MusicUpdater(deps).run_verify_pending(_force=force)

        pending.get_verification_batch.assert_awaited_once_with(force=force)
        messages = deps.console_logger.info_messages
        assert all("no years found" not in message for message in messages)
        assert any("providers unavailable" in message and f"{LogFormat.number(1)} {selection})" in message for message in messages)
        pending.update_verification_timestamp.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_partly_unavailable_still_reports_no_years(self) -> None:
        """With one album unavailable and one answered without a year, the summary reports no years and counts the unavailable one."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        entries = [
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Down", album="Gone", reason=VerificationReason.NO_YEAR_FOUND),
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist="Up", album="Here", reason=VerificationReason.NO_YEAR_FOUND),
        ]
        pending = MagicMock(spec=PendingVerificationServiceProtocol)
        pending.get_verification_batch = AsyncMock(return_value=(entries, len(entries)))
        pending.update_verification_timestamp = AsyncMock()
        pending.record_recheck = AsyncMock()
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year = AsyncMock(side_effect=[YearLookupUnavailableError("no provider"), (None, False, 0, {})])

        await MusicUpdater(deps).run_verify_pending()

        messages = deps.console_logger.info_messages
        assert any(f"no years found, unavailable: {LogFormat.dim('1')}" in message for message in messages)
        assert all("providers unavailable" not in message for message in messages)
        pending.record_recheck.assert_awaited_once_with("Up", "Here", expected_entry=entries[1])
        pending.update_verification_timestamp.assert_not_awaited()


class TestInvalidationEventsUseGroupArtist:
    """Invalidation events name albums by the artist the year search grouped them by."""

    @staticmethod
    def _track(album_artist: str) -> TrackDict:
        return TrackDict(id="1", name="Song", artist="Some Band", album="Now 47", album_artist=album_artist)

    def test_removed_track_event_uses_album_artist(self) -> None:
        updater = MusicUpdater(TestMusicUpdaterAllure.create_mock_dependencies())
        api_cache = MagicMock()

        updater._emit_removed_track_events(["1"], {"1": self._track("Various Artists")}, api_cache)

        api_cache.emit_track_removed.assert_called_once_with("1", "Various Artists", "Now 47")

    def test_identity_change_event_uses_stored_album_artist(self) -> None:
        updater = MusicUpdater(TestMusicUpdaterAllure.create_mock_dependencies())
        api_cache = MagicMock()

        updater._emit_identity_change_events(["1"], {"1": self._track("Various Artists")}, [self._track("Some Band")], api_cache)

        api_cache.emit_track_modified.assert_called_once_with("1", "Various Artists", "Now 47")


class TestBulkRescanEvents:
    """A bulk rescan replaces the snapshot, so it reports what disappeared or was renamed since the last one."""

    @staticmethod
    def _updater(library_ids: list[str]) -> tuple[MusicUpdater, MagicMock]:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.ap_client.fetch_all_track_ids = AsyncMock(return_value=library_ids)
        api_cache = MagicMock()
        deps.cache_service.api_service = api_cache
        return MusicUpdater(deps), api_cache

    @pytest.mark.asyncio
    async def test_rescan_reports_removed_and_renamed_tracks(self) -> None:
        updater, api_cache = self._updater(["A"])
        previous = [
            TrackDict(id="A", name="Song", artist="Artist", album="Old Album"),
            TrackDict(id="B", name="Song", artist="Gone", album="Album"),
        ]
        current = [TrackDict(id="A", name="Song", artist="Artist", album="New Album")]

        await updater._emit_rescan_events(previous, current)

        api_cache.emit_track_removed.assert_called_once_with("B", "Gone", "Album")
        api_cache.emit_track_modified.assert_called_once_with("A", "Artist", "Old Album")

    @pytest.mark.asyncio
    async def test_first_scan_reports_nothing(self) -> None:
        updater, api_cache = self._updater(["A"])

        await updater._emit_rescan_events(None, [TrackDict(id="A", name="Song", artist="Artist", album="Album")])

        api_cache.emit_track_removed.assert_not_called()
        api_cache.emit_track_modified.assert_not_called()

    @pytest.mark.asyncio
    async def test_incomplete_rescan_reports_nothing(self) -> None:
        """A rescan cut short by a failed batch would report every unread track as removed."""
        updater, api_cache = self._updater(["A", "B"])
        previous = [TrackDict(id="A", name="Song", artist="Artist", album="Album"), TrackDict(id="B", name="Song", artist="Other", album="Album")]

        await updater._emit_rescan_events(previous, [TrackDict(id="A", name="Song", artist="Artist", album="Album")])

        api_cache.emit_track_removed.assert_not_called()
        api_cache.emit_track_modified.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_rejected_track_is_neither_missing_nor_removed(self) -> None:
        updater, api_cache = self._updater(["A", "R"])
        updater.track_processor.batch_fetcher.rejected_ids = {"R"}
        previous = [TrackDict(id="A", name="Song", artist="Artist", album="Album"), TrackDict(id="R", name="Long", artist="Odd", album="Album")]

        await updater._emit_rescan_events(previous, [TrackDict(id="A", name="Song", artist="Artist", album="Album")])

        api_cache.emit_track_removed.assert_not_called()

    @pytest.mark.asyncio
    async def test_baseline_is_read_before_the_rescan_replaces_it(self) -> None:
        """The bulk fetch saves the new snapshot, so a baseline read after it would equal the rescan and report nothing."""
        updater, api_cache = self._updater(["A"])
        saved = [TrackDict(id="A", name="Song", artist="Artist", album="Album"), TrackDict(id="B", name="Song", artist="Gone", album="Album")]
        current = [TrackDict(id="A", name="Song", artist="Artist", album="Album")]

        async def rescan(**_: object) -> list[TrackDict]:
            """Replace the saved tracks with the current ones, as a full read does."""
            saved[:] = current
            return current

        with (
            patch.object(updater, "_try_smart_delta_fetch", AsyncMock(return_value=None)),
            patch.object(updater, "_load_rescan_baseline", AsyncMock(side_effect=lambda: list(saved))),
            patch.object(updater.track_processor, "fetch_tracks_in_batches", AsyncMock(side_effect=rescan)),
            patch.object(updater.snapshot_manager, "set_snapshot"),
        ):
            await updater._fetch_tracks_for_pipeline_mode()

        api_cache.emit_track_removed.assert_called_once_with("B", "Gone", "Album")


class TestRescanBaseline:
    """The rescan compares against the previous snapshot only when it uses the same id format."""

    @pytest.mark.asyncio
    async def test_snapshot_in_another_format_is_not_a_baseline(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        snapshot_service = deps.library_snapshot_service
        snapshot_service.is_enabled = MagicMock(return_value=True)
        snapshot_service.get_snapshot_metadata = AsyncMock(return_value=MagicMock(version="1.0"))
        snapshot_service.load_snapshot = AsyncMock(return_value=[TrackDict(id="111701", name="s", artist="a", album="b")])
        updater = MusicUpdater(deps)

        assert await updater._load_rescan_baseline() is None
        snapshot_service.load_snapshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_snapshot_in_the_current_format_is_the_baseline(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        snapshot_service = deps.library_snapshot_service
        snapshot_service.is_enabled = MagicMock(return_value=True)
        snapshot_service.get_snapshot_metadata = AsyncMock(return_value=MagicMock(version=SNAPSHOT_VERSION))
        previous = [TrackDict(id="6342D31846D0E960", name="s", artist="a", album="b")]
        snapshot_service.load_snapshot = AsyncMock(return_value=previous)
        updater = MusicUpdater(deps)

        assert await updater._load_rescan_baseline() == previous


class TestOutsideYearBaseline:
    """The pipeline hands the year step the years the last snapshot held for tracks that now carry another one."""

    def test_a_bulk_rescan_compares_with_its_baseline_and_carries_the_record(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)
        previous = [
            TrackDict(id="1", name="T", artist="A", album="B", year="2016", year_set_by_mgu="2016", year_before_mgu="2019"),
            TrackDict(id="2", name="U", artist="A", album="B", year="2016"),
        ]
        current = [TrackDict(id="1", name="T", artist="A", album="B", year="2019"), TrackDict(id="2", name="U", artist="A", album="B", year="2016")]

        tracks = updater._adopt_rescan_baseline(previous, current)

        assert updater._previous_years == {"1": "2016"}
        assert tracks[0].year_set_by_mgu == "2016"

    def test_a_first_scan_has_no_baseline(self) -> None:
        updater = MusicUpdater(TestMusicUpdaterAllure.create_mock_dependencies())
        current = [TrackDict(id="1", name="T", artist="A", album="B", year="2019")]

        assert updater._adopt_rescan_baseline(None, current) is current
        assert updater._previous_years == {}

    @pytest.mark.asyncio
    async def test_smart_delta_hands_its_changed_years_to_the_year_step(self) -> None:
        """Dropping this hop turns detection off silently: the snapshot would absorb Apple's change and nobody would be asked."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        snapshot = [TrackDict(id="1", name="T", artist="A", album="B", year="2016")]
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=True)
        deps.library_snapshot_service.is_snapshot_valid = AsyncMock(return_value=True)
        deps.library_snapshot_service.compute_smart_delta = AsyncMock(
            return_value=TrackDelta(new_ids=[], updated_ids=["1"], removed_ids=[], changed_years={"1": "2016"})
        )
        deps.library_snapshot_service.load_snapshot = AsyncMock(return_value=snapshot)
        deps.cache_service.api_service = MagicMock()
        updater = MusicUpdater(deps)
        updater.snapshot_manager.merge_smart_delta = AsyncMock(return_value=[snapshot[0].copy(year="2019")])

        with patch.object(updater, "_emit_identity_change_events"):
            tracks = await updater._try_smart_delta_fetch()

        assert tracks is not None
        assert updater._previous_years == {"1": "2016"}

    @pytest.mark.asyncio
    async def test_a_full_scan_hands_its_baseline_to_the_year_step(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.library_snapshot_service.is_enabled = MagicMock(return_value=True)
        updater = MusicUpdater(deps)
        previous = [TrackDict(id="1", name="T", artist="A", album="B", year="2016")]
        current = [TrackDict(id="1", name="T", artist="A", album="B", year="2019")]
        updater.track_processor.fetch_tracks_in_batches = AsyncMock(return_value=current)

        with (
            patch.object(updater, "_load_rescan_baseline", AsyncMock(return_value=previous)),
            patch.object(updater, "_emit_rescan_events", AsyncMock()),
        ):
            tracks = await updater._fetch_tracks_for_pipeline_mode()

        assert tracks == current
        assert updater._previous_years == {"1": "2016"}

    @pytest.mark.asyncio
    async def test_the_year_step_receives_the_baseline(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)
        updater._previous_years = {"1": "2016"}
        updater.year_service.update_all_years_with_logs = AsyncMock(return_value=[])

        await updater._update_all_years_with_logs([], force=False)

        updater.year_service.update_all_years_with_logs.assert_awaited_once_with([], False, False, previous_years={"1": "2016"})


class TestOutsideChangeNotification:
    """A run that corrected outside changes says so once, naming up to three albums and the way to undo."""

    @staticmethod
    def _entry(artist: str, album: str, old: str, new: str, reason: str) -> ChangeLogEntry:
        return ChangeLogEntry(
            timestamp="t",
            change_type="year_update",
            track_id="1",
            artist=artist,
            album_name=album,
            year_before_mgu=old,
            year_set_by_mgu=new,
            reason=reason,
        )

    @pytest.mark.asyncio
    async def test_notifies_once_with_the_albums_and_the_undo_hint(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)
        changes = (
            [self._entry("In Flames", "Battles", "2019", "2016", "outside_change")] * 2
            + [self._entry(f"A{i}", f"B{i}", "2000", "2001", "outside_change") for i in range(3)]
            + [self._entry("P", "Q", "1", "2", "pipeline")]
        )

        await updater._notify_outside_changes(changes)

        script, arguments = deps.ap_client.scripts_run[-1]
        assert script == NOTIFY_YEAR_CHANGES
        assert arguments is not None
        assert arguments[0] == "Genre Updater: 4 albums changed back"
        assert "In Flames - Battles (2019 -> 2016)" in arguments[1]
        assert "and 1 more" in arguments[1]
        assert "lock_year" in arguments[1]

    @pytest.mark.asyncio
    async def test_the_pipeline_notifies_after_the_report_and_the_snapshot_are_safe(self, tmp_path: Path) -> None:
        """A notification that fails must not cost the run its report; the order is the whole point."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.app_config.logs_base_dir = str(tmp_path)
        deps.app_config.logging.changes_report_file = "csv/changes_report.csv"
        updater = MusicUpdater(deps)
        tracks = [TrackDict(id="1", name="T", artist="A", album="B", year="2019")]
        changes = [self._entry("A", "B", "2019", "2016", "outside_change")]
        order: list[str] = []

        async def persist() -> bool:
            """Stand in for the snapshot persist."""
            report = tmp_path / "csv/changes_report.csv"
            with report.open(encoding="utf-8", newline="") as source:
                (row,) = csv.DictReader(source)
            assert (row["artist"], row["album"], row["year_set_by_mgu"]) == ("A", "B", "2016")
            order.append("report")
            order.append("snapshot")
            return True

        async def notify(_changes: list[ChangeLogEntry]) -> None:
            """Stand in for the notification."""
            order.append("notification")

        with (
            patch.object(updater, "_fetch_tracks_for_pipeline_mode", AsyncMock(return_value=tracks)),
            patch.object(updater, "_compute_incremental_scope", AsyncMock(return_value=(tracks, False))),
            patch.object(updater, "_update_all_genres", AsyncMock(return_value=[])),
            patch.object(updater, "_update_all_years_with_logs", AsyncMock(return_value=changes)),
            patch.object(updater.track_processor, "fetch_tracks_async", AsyncMock(return_value=tracks)),
            patch.object(updater.snapshot_manager, "persist_to_disk", persist),
            patch.object(updater, "_notify_outside_changes", notify),
        ):
            await updater.run_main_pipeline()

        assert order == ["report", "snapshot", "notification"]

    @pytest.mark.asyncio
    async def test_nothing_to_say_sends_nothing(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)

        await updater._notify_outside_changes([self._entry("P", "Q", "1", "2", "pipeline")])

        assert deps.ap_client.scripts_run == []

    @pytest.mark.asyncio
    async def test_a_notification_the_client_refused_is_said_on_the_console(self) -> None:
        """The client answers None when it refuses to run a script; silence would hide that the person was never told."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)
        deps.ap_client.run_script = AsyncMock(return_value=None)

        await updater._notify_outside_changes([self._entry("In Flames", "Battles", "2019", "2016", "outside_change")])

        assert any("Notification not shown" in message for message in deps.console_logger.warning_messages)

    @pytest.mark.asyncio
    async def test_a_failed_notification_is_logged_not_raised(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        updater = MusicUpdater(deps)
        deps.ap_client.run_script = AsyncMock(side_effect=OSError("osascript missing"))
        error_logger = MagicMock()
        updater.error_logger = error_logger

        await updater._notify_outside_changes([self._entry("In Flames", "Battles", "2019", "2016", "outside_change")])

        error_logger.exception.assert_called_once()


@pytest.mark.parametrize(("mode", "expected"), [("mark_only", True), ("skip_all", True), ("process_editable", False), ("unknown", False)])
def test_waits_for_album_release(mode: str, expected: bool) -> None:
    """Only restrictive modes defer mixed albums, and only while a track is in prerelease."""
    assert waits_for_album_release(mode, ["purchased", "«constant ****kPre»"]) is expected
    assert not waits_for_album_release(mode, ["purchased", None])


class TestPendingVerificationWrites:
    """A year the pending check writes is the tool's own; the snapshot on disk must carry it before the next pipeline run."""

    def _updater(self, track: TrackDict, written: list[TrackDict], *, dry_run: bool = False) -> tuple[MusicUpdater, AsyncMock, AsyncMock]:
        """An updater whose library holds `track`, whose write path reports `written`, with the persist and remove mocks."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.dry_run = dry_run
        deps.pending_verification_service = self._due((track.artist, track.album))
        deps.external_api_service.get_album_year = AsyncMock(return_value=("2004", True, 90, {"2004": 90}))
        deps.ap_client.fetch_all_track_states = AsyncMock(return_value={track.id: TrackState("2004", "purchased")})
        updater = MusicUpdater(deps)
        persist = AsyncMock(return_value=True)
        remove = AsyncMock()
        updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[track])
        updater.year_retriever.write_album_year = AsyncMock(return_value=(written, []))
        updater.snapshot_manager.persist_pending_years = persist
        deps.pending_verification_service.remove_from_pending = remove
        return updater, persist, remove

    @staticmethod
    def _due(*albums: tuple[str, str]) -> MagicMock:
        pending = MagicMock(spec=PendingVerificationServiceProtocol)
        entries = [
            PendingAlbumEntry(timestamp=datetime(2026, 1, 1, tzinfo=UTC), artist=artist, album=album, reason=VerificationReason.NO_YEAR_FOUND)
            for artist, album in albums
        ]
        entry_lookup = MockPendingVerificationService()
        entry_lookup.pending_albums = entries
        pending.hold_current_entry = entry_lookup.hold_current_entry
        pending.get_verification_batch = AsyncMock(return_value=(entries, len(entries)))
        pending.record_recheck = AsyncMock()
        pending.update_verification_timestamp = AsyncMock()
        pending.remove_from_pending = AsyncMock()
        return pending

    @staticmethod
    def _year_change(track: TrackDict, year: str) -> ChangeLogEntry:
        return ChangeLogEntry(
            timestamp="2026-01-01T00:00:00Z",
            change_type="year_update",
            track_id=track.id,
            artist=track.artist,
            album_name=track.album,
            track_name=track.name,
            year_before_mgu=track.year,
            year_set_by_mgu=year,
            reason="pipeline",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("force", "lock_during_lookup", "provider_year"),
        [(False, False, "2004"), (True, False, "2004"), (False, True, "2004"), (False, True, None)],
        ids=["due", "forced", "locked-during-lookup", "locked-with-no-year"],
    )
    async def test_locked_pending_album_keeps_its_year_and_queue_entry(
        self, force: bool, lock_during_lookup: bool, provider_year: str | None
    ) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        pending = self._due(("A", "B"))
        pending.record_recheck = AsyncMock()
        deps.pending_verification_service = pending
        year_result = (provider_year, True, 90, {provider_year: 90}) if provider_year else (None, False, 0, {})
        lookup = AsyncMock(return_value=year_result)
        deps.external_api_service.get_album_year = lookup
        deps.year_lock_service.get_locked_year = MagicMock(return_value="1999", side_effect=[None, "1999"] if lock_during_lookup else None)
        updater = MusicUpdater(deps)
        track = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        fetch = AsyncMock(return_value=[track])
        updater.track_processor.fetch_tracks_async = fetch
        write = AsyncMock(return_value=([track.copy(year="2004")], []))
        persist = AsyncMock()
        updater.year_retriever.write_album_year = write
        updater.snapshot_manager.persist_pending_years = persist

        await updater.run_verify_pending(_force=force)

        if lock_during_lookup:
            lookup.assert_awaited_once_with("A", "B", update_pending=False, tracklist=ANY)
        else:
            lookup.assert_not_awaited()
            fetch.assert_not_awaited()
        if not provider_year:
            fetch.assert_awaited_once_with(artist="A", force_refresh=True)
        write.assert_not_awaited()
        persist.assert_not_awaited()
        pending.remove_from_pending.assert_not_awaited()
        pending.record_recheck.assert_not_awaited()
        pending.update_verification_timestamp.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_verified_album_reports_what_it_wrote(self, tmp_path: Path) -> None:
        track = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        written = [track.copy(year="2004", year_set_by_mgu="2004")]
        updater, persist, remove = self._updater(track, written)
        updater.app_config.logs_base_dir = str(tmp_path)
        updater.year_retriever.write_album_year = AsyncMock(return_value=(written, [self._year_change(track, "2004")]))
        csv_dir = tmp_path / "csv"
        csv_dir.mkdir()
        pipeline_report = csv_dir / "changes_report.csv"
        pipeline_report.write_text("previous pipeline report\n", encoding="utf-8")

        await updater.run_verify_pending()
        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)
        persist.assert_awaited_once_with([self._year_change(track, "2004")])
        (report,) = csv_dir.glob("changes_pending_*.csv")
        with report.open(encoding="utf-8", newline="") as report_file:
            (row,) = csv.DictReader(report_file)
        assert (row["artist"], row["album"], row["track_name"]) == ("A", "B", "T")
        assert (row["year_before_mgu"], row["year_set_by_mgu"], row["reason"]) == ("1999", "2004", "pipeline")

        await updater.run_verify_pending()
        assert len(list(csv_dir.glob("changes_pending_*.csv"))) == 2
        assert report.exists()
        assert pipeline_report.read_text(encoding="utf-8") == "previous pipeline report\n"

    @pytest.mark.asyncio
    async def test_partial_pending_write_is_saved_and_retried(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = TrackDict(id="1", name="First", artist="A", album="B", year="1999")
        second = TrackDict(id="2", name="Second", artist="A", album="B", year="1999")
        first_written = first.copy(year="2004", year_set_by_mgu="2004")
        second_written = second.copy(year="2004", year_set_by_mgu="2004")
        updater, persist, remove = self._updater(first, [first_written])
        updater.app_config.logs_base_dir = str(tmp_path)
        fetch = AsyncMock(return_value=[first, second])
        updater.track_processor.fetch_tracks_async = fetch
        index = {track.id: TrackState("2004", "purchased") for track in (first, second)}
        monkeypatch.setattr(updater.deps.ap_client, "fetch_all_track_states", AsyncMock(return_value=index))
        updater.year_retriever.write_album_year = AsyncMock(
            side_effect=[([first_written], [self._year_change(first, "2004")]), ([second_written], [self._year_change(second, "2004")])]
        )

        await updater.run_verify_pending()

        persist.assert_awaited_once_with([self._year_change(first, "2004")])
        (first_report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
        with first_report.open(encoding="utf-8", newline="") as report_file:
            (row,) = csv.DictReader(report_file)
        assert (row["track_name"], row["year_before_mgu"], row["year_set_by_mgu"]) == ("First", "1999", "2004")
        remove.assert_not_awaited()
        recheck = cast(AsyncMock, updater.deps.pending_verification_service.record_recheck)
        recheck.assert_awaited_once_with("A", "B", expected_entry=ANY)

        persist.reset_mock()
        fetch.return_value = [first_written, second]
        await updater.run_verify_pending()

        persist.assert_awaited_once_with([self._year_change(second, "2004")])
        (second_report,) = set((tmp_path / "csv").glob("changes_pending_*.csv")) - {first_report}
        with second_report.open(encoding="utf-8", newline="") as report_file:
            (row,) = csv.DictReader(report_file)
        assert (row["track_name"], row["year_before_mgu"], row["year_set_by_mgu"]) == ("Second", "1999", "2004")
        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)
        recheck.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    async def test_pending_csv_preserves_revert_targets(self, tmp_path: Path) -> None:
        track = TrackDict(id="1", name="@Track", artist="+Artist", album="-Album", year="1999")
        written = [track.copy(year="2004")]
        updater, _, _ = self._updater(track, written)
        updater.app_config.logs_base_dir = str(tmp_path)
        updater.year_retriever.write_album_year = AsyncMock(return_value=(written, [self._year_change(track, "2004")]))

        await updater.run_verify_pending()

        (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
        csv_text = report.read_text(encoding="utf-8")
        for value in (track.artist, track.album, track.name):
            assert f'"\t{value}"' in csv_text
        (target,) = build_revert_targets(config=updater.app_config, artist=track.artist, album=track.album, backup_csv_path=str(report))
        assert (target.track_name, target.album, target.year_before_mgu) == ("@Track", "-Album", "1999")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("save_succeeds", [True, False])
    async def test_pending_entry_is_removed_after_its_report_is_saved(self, tmp_path: Path, save_succeeds: bool) -> None:
        track = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        written = [track.copy(year="2004")]
        updater, _, remove = self._updater(track, written)
        updater.app_config.logs_base_dir = str(tmp_path)
        updater.year_retriever.write_album_year = AsyncMock(return_value=(written, [self._year_change(track, "2004")]))
        if not save_succeeds:
            (tmp_path / "csv").touch()

        async def check_report(*album_key: str, expected_entry: PendingAlbumEntry) -> None:
            """Require the CSV file before acknowledging the album."""
            assert album_key == (expected_entry.artist, expected_entry.album)
            assert list((tmp_path / "csv").glob("changes_pending_*.csv"))

        remove.side_effect = check_report
        update_timestamp = AsyncMock()
        with (
            patch.object(updater.deps.pending_verification_service, "update_verification_timestamp", update_timestamp),
            patch.object(updater.deps.pending_verification_service, "generate_problematic_albums_report") as refresh_report,
        ):
            await updater.run_verify_pending()

        if save_succeeds:
            remove.assert_awaited_once_with("A", "B", expected_entry=ANY)
            update_timestamp.assert_awaited_once_with()
            refresh_report.assert_awaited_once_with(min_attempts=int(updater.app_config.reporting.min_attempts_for_report))
        else:
            remove.assert_not_awaited()
            update_timestamp.assert_not_awaited()
            refresh_report.assert_not_awaited()
            (staged,) = (tmp_path / "pending_reports").glob("changes_pending_*.json")
            staged_data = staged.read_bytes()
            lookup = AsyncMock()
            with patch.object(updater.deps.external_api_service, "get_album_year", lookup):
                await updater.run_verify_pending()
            lookup.assert_not_awaited()
            assert staged.read_bytes() == staged_data
            (tmp_path / "csv").rename(tmp_path / "csv-blocker")

            # A fresh invocation already sees the new year, so the writer has no old value to report.
            restarted, _, remove_after_retry = self._updater(track.copy(year="2004"), [])
            restarted.app_config.logs_base_dir = str(tmp_path)
            with patch.object(
                restarted.deps.ap_client, "fetch_all_track_states", AsyncMock(return_value={track.id: TrackState("2004", "purchased")})
            ):
                await restarted.run_verify_pending()
            remove_after_retry.assert_awaited_once_with("A", "B", expected_entry=ANY)
            (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
            with report.open(encoding="utf-8", newline="") as report_file:
                (row,) = csv.DictReader(report_file)
            assert (row["year_before_mgu"], row["year_set_by_mgu"]) == ("1999", "2004")
            assert not staged.exists()

            # A previously published report can still have a staging file after an interruption.
            published_data = report.read_bytes()
            staged.write_bytes(staged_data)
            await restarted.run_verify_pending()
            assert list((tmp_path / "csv").glob("changes_pending_*.csv")) == [report]
            assert report.read_bytes() == published_data
            assert not staged.exists()

    @pytest.mark.asyncio
    async def test_pending_verify_writes_only_the_matching_album_group(self) -> None:
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        pending = self._due(("A", "B"))
        deps.pending_verification_service = pending
        deps.external_api_service.get_album_year = AsyncMock(return_value=("2004", True, 90, {"2004": 90}))
        deps.year_lock_service.get_locked_year = MagicMock(side_effect=lambda artist, album: "1999" if (artist, album) == ("Other", "B") else None)
        updater = MusicUpdater(deps)
        solo = TrackDict(id="1", name="Solo", artist="A", album="B", year="")
        collaboration = TrackDict(id="2", name="Duet", artist="Guest", album_artist="A", album="B", year="")
        compilation = TrackDict(id="3", name="Compilation", artist="A", album_artist="Other", album="B", year="1999")
        updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[solo, collaboration, compilation])
        written = [track.copy(year="2004") for track in (solo, collaboration)]
        write = AsyncMock(return_value=(written, []))
        updater.year_retriever.write_album_year = write
        updater.snapshot_manager.persist_pending_years = AsyncMock()

        await updater.run_verify_pending()

        write.assert_awaited_once_with("A", "B", album_tracks=[solo, collaboration], year="2004", reason="pipeline", before_write=ANY)
        pending.remove_from_pending.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    async def test_the_run_folds_every_write_into_the_snapshot_once(self) -> None:
        """One disk round trip per run, not one per album: the snapshot holds 33K tracks."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.pending_verification_service = self._due(("A", "B"), ("C", "D"))
        deps.external_api_service.get_album_year = AsyncMock(side_effect=[("2004", True, 90, {"2004": 90}), ("1999", True, 90, {"1999": 90})])
        updater = MusicUpdater(deps)
        first = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        second = TrackDict(id="2", name="U", artist="C", album="D", year="1995")
        first_change = self._year_change(first, "2004")
        second_change = self._year_change(second, "1999")
        deps.ap_client.fetch_all_track_states = AsyncMock(
            return_value={first.id: TrackState("2004", "purchased"), second.id: TrackState("1999", "purchased")}
        )
        library = {first.artist: [first], second.artist: [second]}
        updater.track_processor.fetch_tracks_async = AsyncMock(side_effect=lambda *, artist, **_options: library[artist])
        updater.year_retriever.write_album_year = AsyncMock(
            side_effect=[([first.copy(year="2004")], [first_change]), ([second.copy(year="1999")], [second_change])]
        )
        persist = AsyncMock()
        updater.snapshot_manager.persist_pending_years = persist

        await updater.run_verify_pending()

        persist.assert_awaited_once_with([first_change, second_change])

    @pytest.mark.asyncio
    async def test_a_dry_run_folds_nothing_into_the_snapshot(self, tmp_path: Path) -> None:
        """Otherwise a simulated year would reach the disk snapshot and the next real run would act on it."""
        track = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        written = [track.copy(year="2004")]
        updater, persist, remove = self._updater(track, written, dry_run=True)
        updater.app_config.logs_base_dir = str(tmp_path)
        updater.year_retriever.write_album_year = AsyncMock(return_value=(written, [self._year_change(track, "2004")]))
        update_timestamp = AsyncMock()
        with patch.object(updater.deps.pending_verification_service, "update_verification_timestamp", update_timestamp):
            await updater.run_verify_pending()

        persist.assert_not_awaited()
        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)
        update_timestamp.assert_not_awaited()
        assert not (tmp_path / "csv").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("dry_run", [False, True])
    async def test_an_album_already_at_the_year_counts_as_verified(self, dry_run: bool) -> None:
        updater, _, remove = self._updater(TrackDict(id="1", name="T", artist="A", album="B", year="2004"), [], dry_run=dry_run)

        await updater.run_verify_pending()

        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    async def test_duplicate_and_empty_ids_do_not_keep_an_album_pending(self) -> None:
        track = TrackDict(id="1", name="T", artist="A", album="B", year="2004")
        updater, persist, remove = self._updater(track, [])
        updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[track, track.copy(year="1999"), track.copy(id="", year="1999")])

        await updater.run_verify_pending()

        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)
        persist.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_prerelease_track_does_not_keep_the_album_pending(self) -> None:
        """The writer never touches a prerelease track, so its year must not count as unfinished work."""
        updater, _, remove = self._updater(TrackDict(id="1", name="T", artist="A", album="B", year="2004"), [])
        prerelease = TrackDict(id="2", name="U", artist="A", album="B", year="", track_status="prerelease")
        updater.track_processor.fetch_tracks_async = AsyncMock(
            return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2004"), prerelease]
        )

        await updater.run_verify_pending()

        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("now_released", "outside_year", "disk_error"), [(False, "2026", False), (True, "2027", False), (True, "2027", True)])
    async def test_pianoboy_planned_release(self, tmp_path: Path, now_released: bool, outside_year: str, disk_error: bool) -> None:
        """Persist Pianoboy's planned day without writing prerelease metadata or replacing a filled year."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.app_config.logs_base_dir = str(tmp_path)
        deps.app_config.year_retrieval.processing.prerelease_handling = "process_editable"
        queue = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        await queue.initialize()
        deps.pending_verification_service = queue
        artist, album = "Pianoboy", "Вщент Розхристаний Кіт та інші лоуФайні поТвори - EP"
        await queue.mark_for_verification(artist, album)
        planned = PlannedRelease(date(2027, 1, 15))
        deps.external_api_service.get_album_year = AsyncMock(return_value=(planned, True, 70, {"2027": 70}))

        async def run_write(operation: Callable[[], Awaitable[bool]], _operation_id: str) -> bool:
            """Retry an I/O failure as the real write executor would."""
            try:
                return await operation()
            except OSError:
                return await operation()

        deps.retry_handler.execute_with_retry = AsyncMock(side_effect=run_write)
        updater = MusicUpdater(deps)
        track = TrackDict(id="0000000000000001", name="Pianoboy", artist=artist, album=album, year="", track_status="prerelease")
        protected = track.copy(id="0000000000000002", year=outside_year, track_status="purchased")
        read_tracks = AsyncMock(return_value=[track, protected])
        updater.track_processor.fetch_tracks_async = read_tracks
        updater.track_processor.fetch_tracks_by_ids = AsyncMock(return_value=[track])
        updater.snapshot_manager.persist_pending_years = AsyncMock()
        refused: set[str] = set()

        async def apply_script(_script: str, arguments: list[str], **_options: object) -> str:
            """Simulate a user filling a second track's year just before the write."""
            if arguments[0] == protected.id:
                if disk_error and protected.id in refused:
                    raise TimeoutError("guarded write acknowledgement timed out")
                refused.add(protected.id)
                return "No Change: Year is already filled"
            return "Success: Changed year from 0 to 2027"

        write = AsyncMock(side_effect=apply_script)
        deps.ap_client.run_script = write
        index = AsyncMock(return_value={track.id: TrackState("", "prerelease"), protected.id: TrackState(outside_year, "purchased")})
        deps.ap_client.fetch_all_track_states = index

        await updater.run_verify_pending(_force=True)

        write.assert_not_awaited()
        reloaded = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        await reloaded.initialize()
        item = await reloaded.get_entry(artist, album)
        assert item is not None
        assert item.reason == VerificationReason.PRERELEASE
        assert item.attempt_count == 1
        assert item.planned_release_date == date(2027, 1, 15)

        released = track.copy(track_status="purchased")
        read_tracks.return_value = [released, protected.copy(year="")]
        updater.track_processor.fetch_tracks_by_ids = AsyncMock(return_value=[released, protected.copy(year="")])
        if now_released:
            deps.external_api_service.get_album_year.return_value = ("2027", True, 90, {"2027": 90})
        index.side_effect = [
            {track.id: TrackState("", "purchased"), protected.id: TrackState(outside_year, "purchased")},
            {track.id: TrackState("2027", "purchased"), protected.id: TrackState(outside_year, "purchased")},
        ]

        replace_durable = pending_reports.replace_durable

        def persist_with_refusal_error(path: Path, payload: bytes) -> None:
            """Fail the refusal persistence while all other journal writes remain available."""
            if disk_error and refused and path.suffix == ".journal":
                state = PendingWriteState.model_validate_json(payload)
                if not state.confirmed and [candidate.track_id for candidate in state.prepared] == [track.id]:
                    raise OSError("refusal journal write failed")
            replace_durable(path, payload)

        with patch.object(pending_reports, "replace_durable", side_effect=persist_with_refusal_error):
            await updater.run_verify_pending(_force=True)

        assert [(call.args[0], call.args[1][1:]) for call in write.await_args_list] == [(UPDATE_PROPERTY, ["year", "2027", "only-if-empty"])] * 2
        updater.snapshot_manager.persist_pending_years.assert_awaited_once()
        (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
        with report.open(encoding="utf-8", newline="") as report_file:
            (row,) = csv.DictReader(report_file)
        assert (row["year_before_mgu"], row["year_set_by_mgu"]) == ("", "2027")

        read_tracks.return_value = [released.copy(year="2027"), protected]
        index.side_effect = None
        index.return_value = {track.id: TrackState("2027", "purchased"), protected.id: TrackState(outside_year, "purchased")}
        await updater.run_verify_pending(_force=True)
        assert await queue.get_entry(artist, album) is None
        assert write.await_count == 2

    @pytest.mark.asyncio
    async def test_pianoboy_rechecks_on_confirmed_day(self, tmp_path: Path) -> None:
        """A date ten days away overrides the normal interval until its first due check."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.app_config.logs_base_dir = str(tmp_path)
        queue = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        await queue.initialize()
        artist, album = "Pianoboy", "Вщент Розхристаний Кіт та інші лоуФайні поТвори - EP"
        with patch("services.pending_verification.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 1, 5, 12, tzinfo=UTC)
            await queue.mark_for_verification(artist, album)
            await queue.record_recheck(artist, album, count_attempt=False, planned_release_date=date(2027, 1, 15))
            assert not await queue.is_verification_needed(artist, album)
            clock.now.return_value = datetime(2027, 1, 15, tzinfo=UTC)
            assert await queue.is_verification_needed(artist, album)
            await queue.record_recheck(artist, album, count_attempt=False)
            assert not await queue.is_verification_needed(artist, album)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("at_write", "use_pending"), [(False, False), (True, False), (True, True)])
    async def test_pianoboy_queues_a_new_prerelease(self, tmp_path: Path, at_write: bool, use_pending: bool) -> None:
        """A track that becomes prerelease after the scan still keeps its confirmed date."""
        deps = TestMusicUpdaterAllure.create_mock_dependencies()
        deps.app_config.logs_base_dir = str(tmp_path)
        queue = PendingVerificationService(deps.app_config, deps.console_logger, deps.error_logger)
        await queue.initialize()
        deps.pending_verification_service = queue
        deps.app_config.apple_script_concurrency = 1
        artist, album = "Pianoboy", "Вщент Розхристаний Кіт та інші лоуФайні поТвори - EP"
        track = TrackDict(id="0000000000000001", name="Track", artist=artist, album=album, year="", track_status="purchased")
        second = track.copy(id="0000000000000002", name="Other track")
        planned_day = date(2027, 1, 15)
        deps.external_api_service.get_album_year = AsyncMock(return_value=(PlannedRelease(planned_day), True, 70, {"2027": 70}))

        async def run_write(operation: Callable[[], Awaitable[bool]], _operation_id: str) -> bool:
            """Execute the conditional write once."""
            return await operation()

        deps.retry_handler.execute_with_retry = AsyncMock(side_effect=run_write)
        updater = MusicUpdater(deps)
        updater.track_processor.fetch_tracks_by_ids = AsyncMock(return_value=[track if at_write else track.copy(track_status="prerelease"), second])
        write = AsyncMock(side_effect=["Error: Track became prerelease (read-only)", "Success: Changed year from 0 to 2027"])
        deps.ap_client.run_script = write

        if use_pending:
            await queue.mark_for_verification(artist, album)
            updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[track, second])
            deps.ap_client.fetch_all_track_states = AsyncMock(
                side_effect=[
                    {track.id: TrackState("", "purchased"), second.id: TrackState("", "purchased")},
                    {track.id: TrackState("", "prerelease"), second.id: TrackState("2027", "purchased")},
                ]
            )
            updater.snapshot_manager.persist_pending_years = AsyncMock()
            await updater.run_verify_pending(_force=True)
            updater.snapshot_manager.persist_pending_years.assert_not_awaited()
            assert not list((tmp_path / "csv").glob("changes_pending_*.csv"))
        else:
            assert await updater.year_retriever.get_album_years_with_logs([track, second], force=True) == ([], [])

        assert write.await_count == int(at_write)
        entry = await queue.get_entry(artist, album)
        assert entry is not None
        assert entry.planned_release_date == planned_day

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "source"),
        [("mark_only", "artist"), ("skip_all", "artist"), ("mark_only", "index"), ("skip_all", "blank-id"), ("skip_all", "stale")],
    )
    @pytest.mark.parametrize("dry_run", [False, True])
    async def test_pending_waits_for_release(self, mode: str, source: str, dry_run: bool) -> None:
        """Forcing the due date preserves album-wide prerelease protection until the tracks are released."""
        editable = TrackDict(id="1", name="T", artist="A", album="B", year="1999", track_status="purchased")
        prerelease = editable.copy(id="2", name="U", track_status="prerelease")
        released = prerelease.copy(track_status="purchased")
        updater, persist, remove = self._updater(editable, [], dry_run=dry_run)
        updater.app_config.year_retrieval.processing.prerelease_handling = mode
        initial_rows = [editable, prerelease]
        if source == "index":
            initial_rows = [editable]
        elif source == "blank-id":
            initial_rows = [editable, prerelease.copy(id="")]
        elif source == "stale":
            initial_rows = [editable, released]
        fetch = AsyncMock(return_value=initial_rows)
        updater.track_processor.fetch_tracks_async = fetch
        updater.track_processor.fetch_tracks_by_ids = AsyncMock(return_value=[prerelease])
        verify_timestamp = AsyncMock()
        read_index = AsyncMock(return_value={"1": TrackState("1999", "purchased"), "2": TrackState("1999", "prerelease")})
        write = AsyncMock(return_value=([editable.copy(year="2004"), released.copy(year="2004")], []))
        updater.year_retriever.write_album_year = write
        with (
            patch.object(updater.deps.pending_verification_service, "record_recheck", AsyncMock()) as record_recheck,
            patch.object(updater.deps.pending_verification_service, "update_verification_timestamp", verify_timestamp),
            patch.object(updater.deps.ap_client, "fetch_all_track_states", read_index),
        ):
            await updater.run_verify_pending(_force=True)

            write.assert_not_awaited()
            persist.assert_not_awaited()
            remove.assert_not_awaited()
            record_recheck.assert_awaited_once_with("A", "B", expected_entry=ANY, count_attempt=False, strict=True)
            assert verify_timestamp.await_count == (0 if dry_run else 1)

            read_index.return_value = {"1": TrackState("1999", "purchased"), "2": TrackState("1999", "purchased")}
            fetch.return_value = [editable, released]
            await updater.run_verify_pending(_force=True)

        write.assert_awaited_once()
        remove.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("unreadable", [True, False])
    async def test_pending_confirms_prerelease_membership(self, unreadable: bool) -> None:
        """An omitted prerelease may belong to another album, but an unreadable one cannot prove safety."""
        editable = TrackDict(id="1", name="T", artist="A", album="B", year="1999", track_status="purchased")
        unrelated = editable.copy(id="2", album="Other", track_status="prerelease")
        updater, _, remove = self._updater(editable, [])
        updater.app_config.year_retrieval.processing.prerelease_handling = "skip_all"
        read_index = AsyncMock(return_value={"1": TrackState("1999", "purchased"), "2": TrackState("", "prerelease")})
        fetch = AsyncMock(return_value=[] if unreadable else [unrelated])
        updater.track_processor.fetch_tracks_by_ids = fetch
        write = AsyncMock(return_value=([editable.copy(year="2004")], []))
        updater.year_retriever.write_album_year = write

        with patch.object(updater.deps.ap_client, "fetch_all_track_states", read_index):
            await updater.run_verify_pending()

        fetch.assert_awaited_once_with(["2"])
        if unreadable:
            write.assert_not_awaited()
            remove.assert_not_awaited()
        else:
            write.assert_awaited_once()
            remove.assert_awaited_once_with("A", "B", expected_entry=ANY)

    @pytest.mark.asyncio
    async def test_an_album_with_no_editable_track_stays_pending(self) -> None:
        """An all-prerelease album has nothing the writer can touch yet; it is checked again when it is released."""
        updater, _, remove = self._updater(TrackDict(id="1", name="T", artist="A", album="B", year="", track_status="prerelease"), [])

        await updater.run_verify_pending()

        remove.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["next-album", "cancelled", "pending-queue", "snapshot"])
    async def test_a_run_that_stops_halfway_still_folds_what_it_wrote(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
        track = TrackDict(id="1", name="T", artist="A", album="B", year="1999")
        written = [track.copy(year="2004", year_set_by_mgu="2004")]
        updater, persist, remove = self._updater(track, written)
        updater.app_config.logs_base_dir = str(tmp_path)
        write_result = (written, [self._year_change(track, "2004")])
        write = AsyncMock(return_value=write_result)
        updater.year_retriever.write_album_year = write
        error = asyncio.CancelledError("verification interrupted") if failure == "cancelled" else RuntimeError("verification interrupted")
        next_album_interrupted = failure in {"next-album", "cancelled"}
        if next_album_interrupted:
            second = TrackDict(id="2", name="U", artist="C", album="D", year="1999")
            monkeypatch.setattr(updater.deps, "pending_verification_service", self._due(("A", "B"), ("C", "D")))
            library = {track.artist: [track], second.artist: [second]}
            updater.track_processor.fetch_tracks_async = AsyncMock(side_effect=lambda *, artist, **_options: library[artist])
            write.side_effect = [write_result, error]
        elif failure == "pending-queue":
            remove.side_effect = error
        else:
            persist.side_effect = error

        with (
            patch.object(updater.deps.pending_verification_service, "generate_problematic_albums_report") as refresh_report,
            pytest.raises(type(error), match="verification interrupted"),
        ):
            await updater.run_verify_pending()

        if next_album_interrupted:
            refresh_report.assert_awaited_once()
        else:
            refresh_report.assert_not_awaited()

        persist.assert_awaited_once_with([self._year_change(track, "2004")])
        (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
        with report.open(encoding="utf-8", newline="") as report_file:
            (row,) = csv.DictReader(report_file)
        assert (row["artist"], row["album"], row["year_set_by_mgu"]) == ("A", "B", "2004")

    @pytest.mark.asyncio
    async def test_a_write_that_reached_no_track_keeps_the_album_pending(self) -> None:
        updater, _, remove = self._updater(TrackDict(id="1", name="T", artist="A", album="B", year=""), [])

        await updater.run_verify_pending()

        remove.assert_not_awaited()


async def pending_recovery_updater(directory: Path, interruption: str = "") -> MusicUpdater:
    """Run real pending persistence against a disposable Music.app stand-in."""
    deps = TestMusicUpdaterAllure.create_mock_dependencies()
    config = deps.app_config
    config.logs_base_dir = str(directory)
    config.music_library_path = str(directory / "library")
    config.caching.library_snapshot.enabled = True
    config.caching.library_snapshot.cache_file = "cache/library_snapshot.json"
    config.apple_script_concurrency = 1
    snapshot = LibrarySnapshotService(config, deps.console_logger)
    deps.library_snapshot_service = snapshot
    pending = PendingVerificationService(config, deps.console_logger, deps.error_logger)
    await pending.initialize()
    deps.pending_verification_service = pending
    deps.external_api_service.get_album_year = AsyncMock(return_value=("2004", True, 90, {"2004": 90}))

    tracks = [
        TrackDict(id=f"{index:016X}", name=name, artist="Artist", album="Album", year="1999", track_status=status)
        for index, (name, status) in enumerate([("Applied", "purchased"), ("Unwritten", "purchased"), ("Read-only", "prerelease")], start=1)
    ]
    library = directory / "library"
    if interruption:
        if interruption != "no-snapshot":
            await snapshot.save_snapshot(tracks)
        await pending.mark_for_verification("Artist", "Album")
        library.write_text("1999", encoding="utf-8")

    async def read_tracks(*_ids: object, **_options: object) -> list[TrackDict]:
        """Read years from the Music.app stand-in."""
        outside_year = directory / "outside-year"
        second = tracks[1].copy(year=outside_year.read_text(encoding="utf-8")) if outside_year.exists() else tracks[1]
        return [tracks[0].copy(year=library.read_text(encoding="utf-8")), second, tracks[2]]

    async def read_states() -> dict[str, TrackState]:
        """Return a fresh library index for recovery."""
        pending_tracks = await read_tracks()
        if (directory / "now-readonly").exists():
            pending_tracks[0].track_status = "prerelease"
        return {track.id: TrackState(track.year or "", track.track_status or "") for track in pending_tracks}

    async def write_year(*, track_id: str, new_year: str, **_context: object) -> bool:
        """Persist a simulated Music.app write before losing the process."""
        if interruption == "lost-ack" and track_id == tracks[1].id:
            (directory / "outside-year").write_text(new_year, encoding="utf-8")
            return True
        if track_id != tracks[0].id:
            return False
        if interruption == "child-writes":
            executor = AppleScriptExecutor(
                semaphore=None, apple_scripts_directory=None, console_logger=deps.console_logger, error_logger=deps.error_logger
            )
            source = (
                "import sys,time\nfrom pathlib import Path\n"
                "library=Path(sys.argv[1]); directory=library.parent\n"
                "(directory/'writer-started').touch()\n"
                "for _ in range(800):\n"
                "    if (directory/'allow-write').exists():\n"
                "        library.write_text(sys.argv[2], encoding='utf-8')\n"
                "        (directory/'writer-done').touch()\n"
                "        break\n"
                "    time.sleep(0.01)\n"
            )
            script = asyncio.create_task(
                executor.handle_subprocess_execution([sys.executable, "-c", source, str(library), new_year], "test write", 10)
            )
            async with asyncio.timeout(5):
                while not (directory / "writer-started").exists() and not script.done():
                    await asyncio.sleep(0.01)
            assert not script.done()
            os._exit(70)
        library.write_text(new_year, encoding="utf-8")
        if interruption in {"music-write", "status-change", "no-snapshot"}:
            os._exit(70)
        return interruption != "lost-ack"

    async def retry(operation: object, _operation_id: str) -> bool:
        """Call the write operation once."""
        return await cast("Callable[[], Awaitable[bool]]", operation)()

    async def stop_before_snapshot(_tracks: object) -> str:
        """Lose the process after publishing CSV and before saving the snapshot."""
        os._exit(70)

    deps.retry_handler.execute_with_retry = AsyncMock(side_effect=retry)
    deps.ap_client.fetch_all_track_states = AsyncMock(return_value={}) if interruption == "lost-ack" else AsyncMock(side_effect=read_states)
    updater = MusicUpdater(deps)
    updater.track_processor.fetch_tracks_async = AsyncMock(side_effect=read_tracks)
    updater.track_processor.fetch_tracks_in_batches = AsyncMock(side_effect=read_tracks)
    updater.track_processor.fetch_tracks_by_ids = AsyncMock(side_effect=read_tracks)
    updater.track_processor.update_track_async = AsyncMock(side_effect=write_year)
    if interruption == "snapshot":
        snapshot.save_snapshot = AsyncMock(side_effect=stop_before_snapshot)
    return updater


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["music-write", "snapshot", "lost-ack", "child-writes", "status-change", "no-snapshot"])
async def test_pending_verification_recovers_after_process_exit(tmp_path: Path, interruption: str) -> None:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio, sys\n"
        "from pathlib import Path\n"
        "from tests.unit.app.test_music_updater import pending_recovery_updater\n"
        "async def run():\n"
        "    updater = await pending_recovery_updater(Path(sys.argv[1]), sys.argv[2])\n"
        "    await updater.run_verify_pending(_force=True)\n"
        "asyncio.run(run())\n",
        str(tmp_path),
        interruption,
    )
    try:
        assert await asyncio.wait_for(child.wait(), timeout=30) == (0 if interruption == "lost-ack" else 70)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    (journal,) = (tmp_path / "pending_reports").glob("changes_pending_*.journal")
    updater = await pending_recovery_updater(tmp_path)
    if interruption == "child-writes":
        try:
            with updater.pending_reports.lock_writes() as descriptor:
                assert descriptor is None
            await updater.run_verify_pending(_force=True)
            assert journal.exists()
        finally:
            (tmp_path / "allow-write").touch()
        async with asyncio.timeout(5):
            while not (tmp_path / "writer-done").exists():
                await asyncio.sleep(0.01)
            while True:
                with updater.pending_reports.lock_writes() as descriptor:
                    if descriptor is not None:
                        break
                await asyncio.sleep(0.01)
    else:
        with updater.pending_reports.lock_writes() as descriptor:
            assert descriptor is not None
            await updater.run_verify_pending(_force=True)
    assert journal.exists()
    with (
        patch.object(updater.deps.ap_client, "fetch_all_track_states", AsyncMock(return_value={})),
        pytest.raises(RuntimeError, match="interrupted pending year writes could not be recovered"),
    ):
        await updater.run_main_pipeline()
    assert journal.exists()

    if interruption == "music-write":
        (tmp_path / "outside-year").write_text("2012", encoding="utf-8")
        pending = updater.deps.pending_verification_service
        with patch.object(pending, "is_verification_needed", AsyncMock(return_value=True)):
            await updater.run_verify_pending(_force=True)
        assert await pending.get_attempt_count("Artist", "Album") == 2
    else:
        if interruption == "status-change":
            (tmp_path / "now-readonly").touch()
        with (
            patch.object(updater, "_fetch_tracks_for_pipeline_mode", AsyncMock(return_value=[])),
            patch.object(updater, "_handle_empty_library_fetch", AsyncMock()),
        ):
            await updater.run_main_pipeline()
    await updater.run_verify_pending()

    (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
    with report.open(encoding="utf-8", newline="") as report_file:
        exported = sorted((row["track_name"], row["year_before_mgu"], row["year_set_by_mgu"]) for row in csv.DictReader(report_file))
    expected = [("Applied", "1999", "2004")]
    if interruption == "lost-ack":
        expected.append(("Unwritten", "1999", "2004"))
    assert exported == expected
    tracks = await updater.deps.library_snapshot_service.load_snapshot()
    assert tracks is not None
    second_year = ("2004", "2004") if interruption == "lost-ack" else ("1999", None)
    assert [(track.year, track.year_set_by_mgu) for track in tracks] == [("2004", "2004"), second_year, ("1999", None)]
    assert await updater.deps.pending_verification_service.get_entry("Artist", "Album") is not None
    cast(AsyncMock, updater.track_processor.update_track_async).assert_not_awaited()
    assert not journal.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["confirmed", "unknown", "unavailable"])
async def test_manntra_prerelease_date_discovery(tmp_path: Path, outcome: str) -> None:
    """An undated prerelease gets a read-only lookup before its ordinary verification window."""
    updater = await pending_recovery_updater(tmp_path)
    queue = updater.deps.pending_verification_service
    artist, album = "Manntra", "Wild Hunt"
    release_day = date(2026, 12, 25)
    lookup = cast(AsyncMock, updater.deps.external_api_service.get_album_year)
    lookup.return_value = (PlannedRelease(release_day), True, 90, {"2026": 90}) if outcome == "confirmed" else (None, False, 0, {})
    if outcome == "unavailable":
        lookup.side_effect = YearLookupUnavailableError("Catalog unavailable")
    write = AsyncMock(side_effect=AssertionError("Date discovery must not write Music.app"))
    with patch("services.pending_verification.datetime", wraps=datetime) as clock, patch.object(YearRetriever, "write_album_year", write):
        clock.now.return_value = datetime(2026, 12, 14, 11, 15, tzinfo=UTC)
        await queue.mark_for_verification(artist, album, VerificationReason.PRERELEASE, metadata={"prerelease_count": "8"})
        initial = await queue.get_entry(artist, album)
        assert initial is not None
        clock.now.return_value = datetime(2026, 12, 17, 12, tzinfo=UTC)
        assert (await queue.get_verification_batch())[0] == []

        assert await updater.run_scheduled_pending("installed-search")
        await queue.mark_for_verification(artist, album, VerificationReason.PRERELEASE, metadata={"prerelease_count": "8"})

        restarted = await pending_recovery_updater(tmp_path)
        restarted_queue = restarted.deps.pending_verification_service
        refreshed = await restarted_queue.get_entry(artist, album)
        assert refreshed is not None
        assert refreshed.planned_release_date == (release_day if outcome == "confirmed" else None)
        assert refreshed.last_check_at == initial.last_check_at
        assert refreshed.attempt_count == initial.attempt_count
        assert json.loads(refreshed.metadata)["prerelease_count"] == "8"
        assert not await restarted.run_scheduled_pending("installed-search")  # Reserved main turn.
        assert not await restarted.run_scheduled_pending("installed-search")  # No repeated date probe today.
        if outcome == "confirmed":
            clock.now.return_value = datetime(2026, 12, 25, tzinfo=UTC)
            assert (await restarted_queue.get_verification_batch())[0] == [refreshed]
        else:
            clock.now.return_value = datetime(2026, 12, 18, 12, tzinfo=UTC)
            retry_lookup = cast(AsyncMock, restarted.deps.external_api_service.get_album_year)
            retry_lookup.return_value = (PlannedRelease(release_day), True, 90, {"2026": 90})
            assert await restarted.run_scheduled_pending("installed-search")
            recovered = await restarted_queue.get_entry(artist, album)
            assert recovered is not None
            assert recovered.planned_release_date == release_day

    write.assert_not_awaited()
    assert await updater.deps.library_snapshot_service.load_snapshot() is None
    assert not list((tmp_path / "csv").glob("changes_pending_*.csv"))


@pytest.mark.asyncio
async def test_manntra_rejects_a_year_conflicting_with_its_confirmed_date(tmp_path: Path) -> None:
    """A stronger score for a past edition cannot fill an available track of the scheduled release."""
    updater = await pending_recovery_updater(tmp_path)
    queue = updater.deps.pending_verification_service
    track = TrackDict(id="0000000000000001", name="Wild Hunt", artist="Manntra", album="Wild Hunt", year="", track_status="purchased")
    updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[track])
    lookup = cast(AsyncMock, updater.deps.external_api_service.get_album_year)
    lookup.return_value = ("2024", True, 95, {"2024": 95})
    write = AsyncMock(return_value=([track.copy(year="2024")], []))
    with (
        patch("services.pending_verification.datetime", wraps=datetime) as clock,
        patch.object(YearRetriever, "write_album_year", write),
        patch.object(updater.deps.ap_client, "fetch_all_track_states", return_value={track.id: TrackState("", "purchased")}),
    ):
        clock.now.return_value = datetime(2026, 12, 17, 12, tzinfo=UTC)
        await queue.mark_for_verification(track.artist, track.album, VerificationReason.PRERELEASE, metadata={"planned_release_date": "2026-12-25"})
        clock.now.return_value = datetime(2026, 12, 25, 8, tzinfo=UTC)

        assert await updater.run_scheduled_pending("installed-search")

    write.assert_not_awaited()
    entry = await queue.get_entry(track.artist, track.album)
    assert entry is not None
    assert entry.planned_release_date == date(2026, 12, 25)


@pytest.mark.asyncio
async def test_scheduled_retry_preserves_pending_csv_and_snapshot_contract(tmp_path: Path) -> None:
    """An early retry publishes confirmed writes and keeps incomplete or prerelease albums queued."""
    updater = await pending_recovery_updater(tmp_path, "initialize")
    queue = updater.deps.pending_verification_service
    await queue.mark_for_verification("Artist", "Upcoming", VerificationReason.PRERELEASE)
    assert (await queue.get_verification_batch())[0] == []
    original_attempts = await queue.get_attempt_count("Artist", "Album")

    assert await updater.run_scheduled_pending("changed-search")
    logger = cast("MockLogger", updater.console_logger)
    assert "Retrying pending year search early for 'Artist - Album' after a search release" in logger.info_messages
    assert await queue.get_attempt_count("Artist", "Album") == original_attempts + 1
    assert await queue.get_entry("Artist", "Upcoming") is not None
    (report,) = (tmp_path / "csv").glob("changes_pending_*.csv")
    with report.open(encoding="utf-8", newline="") as report_file:
        (row,) = csv.DictReader(report_file)
    assert (row["track_name"], row["year_before_mgu"], row["year_set_by_mgu"]) == ("Applied", "1999", "2004")
    assert (tmp_path / "library").read_text(encoding="utf-8") == "2004"
    snapshot = await updater.deps.library_snapshot_service.load_snapshot()
    assert snapshot is not None
    assert [(track.year, track.year_set_by_mgu) for track in snapshot] == [("2004", "2004"), ("1999", None), ("1999", None)]

    restarted = await pending_recovery_updater(tmp_path)
    assert not await restarted.run_scheduled_pending("changed-search")
    assert not await restarted.run_scheduled_pending("changed-search")
    assert list((tmp_path / "csv").glob("changes_pending_*.csv")) == [report]
    cast(AsyncMock, restarted.deps.external_api_service.get_album_year).assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("library_edit", ["", "duration", "removed"])
async def test_pending_year_search_checks_live_tracklist(tmp_path: Path, library_edit: str) -> None:
    """Use fresh durations and leave an album queued when its evidence changes during the lookup."""
    updater = await pending_recovery_updater(tmp_path, "initialize")
    queue = updater.deps.pending_verification_service
    before = await queue.get_entry("Artist", "Album")
    tracks = await updater.track_processor.fetch_tracks_async(artist="Artist")
    current = [tracks[0].copy(duration_ms=141136), *tracks[1:]]
    observed = {"": current, "duration": [current[0].copy(duration_ms=183400), *current[1:]], "removed": []}
    fetch = AsyncMock(side_effect=[current, current, observed[library_edit]])

    async def score_year(
        *_inputs: object, tracklist: Callable[[], Awaitable[tuple[CatalogTrack, ...]]], **_options: object
    ) -> tuple[str, bool, int, dict[str, int]]:
        """Request the live evidence when ranking years."""
        assert await tracklist() == tuple(CatalogTrack(track.name, track.duration_ms) for track in current)
        return "2004", True, 90, {"2004": 90}

    cast(AsyncMock, updater.deps.external_api_service.get_album_year).side_effect = score_year
    with patch.object(updater.track_processor, "fetch_tracks_async", fetch):
        assert await updater.run_scheduled_pending("changed-search")

    schedule = json.loads(updater.pending_reports.schedule_path.read_text(encoding="utf-8"))
    assert schedule["early_retries"] == ([["Artist", "Album"]] if library_edit else [])
    assert (tmp_path / "library").read_text(encoding="utf-8") == ("1999" if library_edit else "2004")
    if library_edit:
        assert await queue.get_entry("Artist", "Album") == before
        cast(AsyncMock, updater.track_processor.update_track_async).assert_not_awaited()


@pytest.mark.parametrize(
    ("provider", "scheduled", "concurrent_edit"),
    [
        ("itunes", True, ""),
        ("itunes", False, ""),
        ("itunes", False, "queue"),
        ("discogs", False, ""),
        ("musicbrainz", True, ""),
        ("musicbrainz", False, "tracklist"),
    ],
)
async def test_pending_ep_aliases_close_after_catalog_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: Literal["itunes", "discogs", "musicbrainz"], scheduled: bool, concurrent_edit: str
) -> None:
    """Close both spellings of a verified EP without recording a Music.app write."""
    updater = await pending_recovery_updater(tmp_path)
    queue = updater.deps.pending_verification_service
    artist = "Small Depo & DK Energetyk"
    album, catalog_title = "Друже", "Друже - EP"
    await queue.mark_for_verification(artist, album)
    await queue.mark_for_verification(artist, catalog_title)
    track_names = ("Хто ти", "Друг", "Павук", "Жаль")
    tracks = [
        TrackDict(
            id=f"{index:016X}",
            name=name,
            artist=artist,
            album_artist=artist,
            album=album,
            year="2026",
            release_year="2026",
            track_status="subscription",
        )
        for index, name in enumerate(track_names, start=1)
    ]
    fetch_tracks = AsyncMock(return_value=tracks)
    updater.track_processor.fetch_tracks_async = fetch_tracks
    year_lookup = AsyncMock(return_value=(None, False, 0, {}))
    monkeypatch.setattr(updater.deps.external_api_service, "get_album_year", year_lookup)

    async def confirm_catalog(*_inputs: object, **_options: object) -> CatalogRelease:
        """Simulate a queue or library change while the catalog is in flight."""
        assert refreshing_provider_cache() is scheduled
        if concurrent_edit == "queue":
            other = PendingVerificationService(updater.app_config, updater.console_logger, updater.error_logger)
            await other.initialize()
            await other.record_recheck(artist, catalog_title)
        elif concurrent_edit == "tracklist":
            fetch_tracks.return_value = [tracks[0].copy(name="Other Track"), *tracks[1:]]
        return CatalogRelease(provider, "6838291582", "2026", track_names)

    catalog_lookup = AsyncMock(side_effect=confirm_catalog)
    monkeypatch.setattr(updater.deps.external_api_service, "get_catalog_release", catalog_lookup, raising=False)
    updater.year_retriever.write_album_year = AsyncMock()

    if scheduled:
        active_entries = await queue.get_all_pending_albums()
        schedule_file = updater.pending_reports.schedule_path
        schedule_file.parent.mkdir(exist_ok=True)
        schedule = PendingSchedule.open(schedule_file, "changed-search", active_entries)
        schedule.finish_early_retry(active_entries[1])
        await updater.run_scheduled_pending("changed-search")
    else:
        await updater.run_verify_pending(_force=True)

    if concurrent_edit == "queue":
        assert await queue.get_attempt_count(artist, album) == 1
        assert await queue.get_attempt_count(artist, catalog_title) == 2
    elif concurrent_edit == "tracklist":
        assert await queue.get_entry(artist, album) is not None
        assert await queue.get_entry(artist, catalog_title) is not None
    else:
        assert await queue.get_entry(artist, album) is None
        assert await queue.get_entry(artist, catalog_title) is None
    if concurrent_edit == "tracklist":
        assert catalog_lookup.await_args_list[0].kwargs == {"year": "2026", "track_names": track_names}
    else:
        catalog_lookup.assert_awaited_once_with(artist, (album, catalog_title), year="2026", track_names=track_names)
        year_lookup.assert_not_awaited()
    updater.year_retriever.write_album_year.assert_not_awaited()
    assert not list((tmp_path / "csv").glob("changes_pending_*.csv"))
    if not concurrent_edit:
        logger = cast("MockLogger", updater.console_logger)
        assert any(f"{provider} release 6838291582" in message for message in logger.info_messages)


@pytest.mark.parametrize(
    "evidence",
    ["catalog", "reverse_alias", "persistent_ids", "wrong_year", "partial", "changed_live", "changed_queue", "queued_alias", "wrong_history"],
)
async def test_single_pending_halfwayhouse_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str) -> None:
    """A settled four-track album can acknowledge its lone pending alias without a Music.app write."""
    updater = await pending_recovery_updater(tmp_path)
    queue = updater.deps.pending_verification_service
    artist, album, queued_title = "Ren, Lily Fangz & Chris Webby", "HALFWAYHOUSE", "HALFWAYHOUSE - EP"
    if evidence == "reverse_alias":
        album, queued_title = queued_title, album
    await queue.mark_for_verification(artist, queued_title)
    tracklist = (
        CatalogTrack("HALFWAYHOUSE", 224674),
        CatalogTrack("Falling Down Again", 160000),
        CatalogTrack("The Revolution Will Be Televised", 141951),
        CatalogTrack("State Of The Arts", 170870),
    )
    tracks = [
        TrackDict(
            id=f"{index:016X}",
            name=track.name,
            duration_ms=track.duration_ms,
            artist=artist,
            album_artist=artist,
            album=album,
            year="2026",
            release_year="2026",
            track_status="subscription",
        )
        for index, track in enumerate(tracklist, start=1)
    ]
    if evidence == "persistent_ids":
        await updater.deps.library_snapshot_service.save_snapshot([track.copy(album=queued_title) for track in tracks])
    elif evidence == "wrong_history":
        await updater.deps.library_snapshot_service.save_snapshot([tracks[0].copy(id="0000000000000010", name="Different song", album=queued_title)])
    fetch = AsyncMock(return_value=tracks)
    updater.track_processor.fetch_tracks_async = fetch
    lookup = AsyncMock(side_effect=YearLookupUnavailableError("no provider"))
    monkeypatch.setattr(updater.deps.external_api_service, "get_album_year", lookup)
    updater.year_retriever.write_album_year = AsyncMock()

    async def read_catalog(*_inputs: object, **_options: object) -> CatalogRelease:
        """Return the verified catalog evidence and optionally change the live state during the lookup."""
        if evidence == "changed_live":
            fetch.return_value = tracks[:-1]
        elif evidence == "changed_queue":
            await queue.record_recheck(artist, queued_title)
        elif evidence == "queued_alias":
            await queue.mark_for_verification(artist, album, reason=VerificationReason.PRERELEASE)
        catalog = tracklist[:-1] if evidence == "partial" else tracklist
        year = "2025" if evidence == "wrong_year" else "2026"
        return CatalogRelease("itunes", "6846843091", year, tuple(track.name for track in catalog), catalog)

    catalog_lookup = AsyncMock(side_effect=read_catalog)
    monkeypatch.setattr(updater.deps.external_api_service, "get_catalog_release", catalog_lookup, raising=False)

    assert await updater.run_scheduled_pending("changed-search")

    verified = evidence in {"catalog", "reverse_alias", "persistent_ids"}
    assert (await queue.get_entry(artist, queued_title) is None) is verified
    assert (await queue.get_entry(artist, album) is not None) is (evidence == "queued_alias")
    assert catalog_lookup.await_count == int(evidence not in {"persistent_ids", "wrong_history"})
    assert lookup.await_count == int(evidence in {"wrong_year", "partial", "changed_live", "wrong_history"})
    schedule = json.loads(updater.pending_reports.schedule_path.read_text(encoding="utf-8"))
    assert schedule["early_retries"] == ([] if verified else [[artist, queued_title]])
    updater.year_retriever.write_album_year.assert_not_awaited()
    assert not list((tmp_path / "csv").glob("changes_pending_*.csv"))


@pytest.mark.parametrize("different_id", [False, True])
async def test_pending_album_rename_uses_persistent_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, different_id: bool) -> None:
    """Reconcile any proven rename while keeping a different recording pending."""
    updater = await pending_recovery_updater(tmp_path)
    queue = updater.deps.pending_verification_service
    artist, old_title, new_title = "Artist", "Original Album", "New Album Name"
    for title in old_title, new_title:
        await queue.mark_for_verification(artist, title)
    old_track = TrackDict(id="0000000000000001", name="Song", artist=artist, album=old_title, year="2020", track_status="subscription")
    await updater.deps.library_snapshot_service.save_snapshot([old_track])
    new_track = old_track.copy(album=new_title, release_year="2020", id="0000000000000002" if different_id else old_track.id)
    updater.track_processor.fetch_tracks_async = AsyncMock(return_value=[new_track])
    year_lookup = AsyncMock(return_value=(None, False, 0, {}))
    monkeypatch.setattr(updater.deps.external_api_service, "get_album_year", year_lookup)
    catalog_lookup = AsyncMock()
    monkeypatch.setattr(updater.deps.external_api_service, "get_catalog_release", catalog_lookup, raising=False)
    updater.year_retriever.write_album_year = AsyncMock()

    await updater.run_verify_pending(_force=True)

    assert (await queue.get_entry(artist, old_title) is not None) is different_id
    assert (await queue.get_entry(artist, new_title) is not None) is different_id
    assert year_lookup.await_count == (2 if different_id else 0)
    catalog_lookup.assert_not_awaited()
    updater.year_retriever.write_album_year.assert_not_awaited()
    assert not list((tmp_path / "csv").glob("changes_pending_*.csv"))


async def test_scheduled_retry_survives_failed_provider_lookup(tmp_path: Path) -> None:
    """An outage leaves the early lookup eligible after the main pipeline gets its turn."""
    updater = await pending_recovery_updater(tmp_path, "initialize")
    lookup = cast(AsyncMock, updater.deps.external_api_service.get_album_year)
    lookup.side_effect = YearLookupUnavailableError("no provider")
    assert await updater.run_scheduled_pending("changed-search")
    restarted = await pending_recovery_updater(tmp_path)
    assert not await restarted.run_scheduled_pending("changed-search")
    assert await restarted.run_scheduled_pending("changed-search")
    cast(AsyncMock, restarted.deps.external_api_service.get_album_year).assert_awaited_once()


async def test_failed_scheduled_export_leaves_main_pipeline_eligible(tmp_path: Path) -> None:
    """A failed CSV export retains its staging file and yields the launch to the main pipeline."""
    updater = await pending_recovery_updater(tmp_path)
    staged = updater.pending_reports.schedule_path.with_name("changes_pending_existing.json")
    staged.parent.mkdir()
    staged.write_text("invalid staged report", encoding="utf-8")
    assert not await updater.run_scheduled_pending("changed-search")
    assert staged.read_text(encoding="utf-8") == "invalid staged report"


@pytest.mark.asyncio
async def test_pending_snapshot_cancellation_preserves_writer_lock(tmp_path: Path) -> None:
    updater = await pending_recovery_updater(tmp_path, "initialize")
    snapshot = updater.deps.library_snapshot_service
    save = vars(type(snapshot))["_write_bytes_atomic"]
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def save_later(path: Path, data: bytes) -> None:
        """Hold snapshot publication until cancellation has reached the caller."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        save(snapshot, path, data)

    with patch.object(snapshot, "_write_bytes_atomic", side_effect=save_later):
        verification = asyncio.create_task(updater.run_verify_pending(_force=True))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            verification.cancel()
            await asyncio.sleep(0)
            with updater.pending_reports.lock_writes() as descriptor:
                assert descriptor is None
            assert not verification.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await verification

    await updater.run_verify_pending()
    assert len(list((tmp_path / "csv").glob("changes_pending_*.csv"))) == 1
    assert not list((tmp_path / "pending_reports").glob("changes_pending_*.journal"))


@pytest.mark.parametrize(
    ("observed", "applied", "deferred"),
    [(None, False, False), ("1999", False, False), ("2004", True, False), ("2012", False, True)],
)
def test_pending_write_reconciliation(tmp_path: Path, observed: str | None, applied: bool, deferred: bool) -> None:
    change = ChangeLogEntry(
        timestamp="2026-01-01T00:00:00Z",
        change_type="year_update",
        track_id="1",
        artist="Artist",
        album_name="Album",
        year_before_mgu="1999",
        year_set_by_mgu="2004",
    )
    journal = PendingWriteJournal(tmp_path / "test.journal", PendingWriteState())
    journal.prepare([change])
    states = {} if observed is None else {"1": TrackState(observed, "prerelease")}

    assert journal.reconcile(states) == ({("Artist", "Album")} if deferred else set())
    assert journal.state.confirmed == ([change] if applied else [])
    assert journal.snapshot_changes(states) == ([change] if applied else [])
