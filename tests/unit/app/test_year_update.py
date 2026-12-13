"""Tests for YearUpdateService."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.year_update import YearUpdateService
from core.models.cache_types import LockSource
from core.models.track_models import ChangeLogEntry, TrackDict
from core.models.year_repair import RevertTarget
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


@pytest.fixture
def mock_track_processor() -> MagicMock:
    """Create mock track processor."""
    return MagicMock()


@pytest.fixture
def mock_year_retriever() -> MagicMock:
    """Create mock year retriever."""
    retriever = MagicMock()
    retriever.held_back_tracks = []
    retriever.get_last_updated_tracks = MagicMock(return_value=[])
    return retriever


@pytest.fixture
def mock_snapshot_manager() -> MagicMock:
    """Create mock snapshot manager."""
    return MagicMock()


@pytest.fixture
def mock_config() -> AppConfig:
    """Create mock config."""
    return create_test_app_config(logs_base_dir="/tmp/logs")


@pytest.fixture
def mock_year_locks() -> MagicMock:
    """Create mock year lock service."""
    locks = MagicMock()
    locks.lock = AsyncMock()
    locks.unlock = AsyncMock(return_value=True)
    locks.get_locked_year = MagicMock(return_value=None)
    return locks


@pytest.fixture
def service(
    *,
    mock_track_processor: MagicMock,
    mock_year_retriever: MagicMock,
    mock_snapshot_manager: MagicMock,
    mock_config: AppConfig,
    mock_year_locks: MagicMock,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> YearUpdateService:
    """Create YearUpdateService instance."""
    return YearUpdateService(
        track_processor=mock_track_processor,
        year_retriever=mock_year_retriever,
        snapshot_manager=mock_snapshot_manager,
        config=mock_config,
        console_logger=console_logger,
        error_logger=error_logger,
        year_locks=mock_year_locks,
        dry_run=False,
    )


@pytest.fixture
def sample_tracks() -> list[TrackDict]:
    """Create sample tracks."""
    return [
        TrackDict(
            id="1",
            name="Track 1",
            artist="Artist",
            album="Album",
            genre="Rock",
            year="2020",
        ),
        TrackDict(
            id="2",
            name="Track 2",
            artist="Artist",
            album="Album",
            genre="Rock",
            year="2020",
        ),
    ]


class TestYearUpdateServiceInit:
    """Tests for YearUpdateService initialization."""

    def test_stores_track_processor(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should store track processor."""
        assert service._track_processor is mock_track_processor

    def test_stores_year_retriever(
        self,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
    ) -> None:
        """Should store year retriever."""
        assert service._year_retriever is mock_year_retriever

    def test_stores_snapshot_manager(
        self,
        service: YearUpdateService,
        mock_snapshot_manager: MagicMock,
    ) -> None:
        """Should store snapshot manager."""
        assert service._snapshot_manager is mock_snapshot_manager

    def test_stores_optional_cleaning_service(
        self,
        *,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        mock_config: AppConfig,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Should store optional cleaning service."""
        mock_cleaning = MagicMock()
        service = YearUpdateService(
            track_processor=mock_track_processor,
            year_retriever=mock_year_retriever,
            snapshot_manager=mock_snapshot_manager,
            config=mock_config,
            console_logger=console_logger,
            error_logger=error_logger,
            cleaning_service=mock_cleaning,
            year_locks=MagicMock(),
            dry_run=False,
        )
        assert service._cleaning_service is mock_cleaning

    def test_stores_optional_artist_renamer(
        self,
        *,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        mock_config: AppConfig,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Should store optional artist renamer."""
        mock_renamer = MagicMock()
        service = YearUpdateService(
            track_processor=mock_track_processor,
            year_retriever=mock_year_retriever,
            snapshot_manager=mock_snapshot_manager,
            config=mock_config,
            console_logger=console_logger,
            error_logger=error_logger,
            year_locks=MagicMock(),
            dry_run=False,
            artist_renamer=mock_renamer,
        )
        assert service._artist_renamer is mock_renamer

    def test_test_artists_defaults_to_none(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should default test_artists to None."""
        assert service._test_artists is None


class TestSetTestArtists:
    """Tests for set_test_artists method."""

    def test_set_test_artists_stores_set(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should store test artists set."""
        test_artists = {"Artist1", "Artist2"}
        service.set_test_artists(test_artists)
        assert service._test_artists == test_artists

    def test_set_test_artists_can_set_none(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should allow setting None to disable filtering."""
        service.set_test_artists({"Artist1"})
        service.set_test_artists(None)
        assert service._test_artists is None

    def test_set_test_artists_empty_set(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should handle empty set."""
        service.set_test_artists(set())
        assert service._test_artists == set()


class TestGetTracksForYearUpdate:
    """Tests for get_tracks_for_year_update method."""

    @pytest.mark.asyncio
    async def test_returns_tracks_when_found(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should return tracks when found."""
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=sample_tracks)

        result = await service.get_tracks_for_year_update(artist="Artist")

        assert result == sample_tracks

    @pytest.mark.asyncio
    async def test_returns_none_when_no_tracks(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should return None when no tracks found."""
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[])

        result = await service.get_tracks_for_year_update(artist="Unknown")

        assert result is None

    @pytest.mark.asyncio
    async def test_fetches_all_artists_when_none(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should fetch all artists when artist is None using batch fetcher."""
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=sample_tracks)

        await service.get_tracks_for_year_update(artist=None)

        mock_track_processor.fetch_tracks_in_batches.assert_called_once()

    @pytest.mark.asyncio
    async def test_filters_by_test_artists_when_set(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should filter tracks by test_artists when set."""
        all_tracks: list[TrackDict] = [
            TrackDict(id="1", name="Track 1", artist="Artist1", album="A", genre="Rock", year="2020"),
            TrackDict(id="2", name="Track 2", artist="Artist2", album="B", genre="Pop", year="2021"),
            TrackDict(id="3", name="Track 3", artist="OtherArtist", album="C", genre="Jazz", year="2019"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=all_tracks)

        service.set_test_artists({"Artist1", "Artist2"})
        result = await service.get_tracks_for_year_update(artist=None)

        assert result is not None
        assert len(result) == 2
        assert all(t.get("artist") in {"Artist1", "Artist2"} for t in result)

    @pytest.mark.asyncio
    async def test_does_not_filter_when_test_artists_none(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should not filter tracks when test_artists is None."""
        all_tracks: list[TrackDict] = [
            TrackDict(id="1", name="Track 1", artist="Artist1", album="A", genre="Rock", year="2020"),
            TrackDict(id="2", name="Track 2", artist="Artist2", album="B", genre="Pop", year="2021"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=all_tracks)

        service.set_test_artists(None)
        result = await service.get_tracks_for_year_update(artist=None)

        assert result is not None
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_returns_none_when_test_artists_filters_all(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should return None when test_artists filters all tracks."""
        all_tracks: list[TrackDict] = [
            TrackDict(id="1", name="Track 1", artist="OtherArtist", album="A", genre="Rock", year="2020"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=all_tracks)

        service.set_test_artists({"NonExistent"})
        result = await service.get_tracks_for_year_update(artist=None)

        assert result is None


class TestRunUpdateYears:
    """Tests for run_update_years method."""

    @pytest.mark.asyncio
    async def test_logs_success_when_completed(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should log success when update completes."""
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=sample_tracks)
        mock_year_retriever.process_album_years = AsyncMock(return_value=True)

        with caplog.at_level(logging.INFO):
            await service.run_update_years(artist=None, force=False)

        assert "Year update operation completed successfully" in caplog.text

    @pytest.mark.asyncio
    async def test_logs_error_when_failed(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should log error when update fails."""
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=sample_tracks)
        mock_year_retriever.process_album_years = AsyncMock(return_value=False)

        with caplog.at_level(logging.ERROR):
            await service.run_update_years(artist=None, force=False)

        assert "Year update operation failed" in caplog.text

    @pytest.mark.asyncio
    async def test_returns_early_when_no_tracks(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
    ) -> None:
        """Should return early when no tracks found (specific artist)."""
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[])

        await service.run_update_years(artist="Unknown", force=False)

        mock_year_retriever.process_album_years.assert_not_called()

    @pytest.mark.asyncio
    async def test_passes_force_flag(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should pass force flag to year retriever."""
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=sample_tracks)
        mock_year_retriever.process_album_years = AsyncMock(return_value=True)

        await service.run_update_years(artist=None, force=True)

        mock_year_retriever.process_album_years.assert_called_once_with(sample_tracks, force=True, fresh=False)


class TestRunRevertYears:
    """Tests for run_revert_years method."""

    @pytest.mark.asyncio
    async def test_returns_early_when_no_targets(
        self,
        service: YearUpdateService,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should return early when no revert targets found."""
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[]),
            caplog.at_level(logging.WARNING),
        ):
            await service.run_revert_years(artist="Artist", album=None)

        assert "No revert targets found" in caplog.text

    @pytest.mark.asyncio
    async def test_applies_reverts_when_targets_found(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should apply reverts when targets found."""
        targets = [{"track_id": "1", "year": 2019}]

        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=targets),
            patch("app.year_update.repair_utils.apply_year_reverts", new_callable=AsyncMock) as mock_apply,
        ):
            mock_apply.return_value = (1, 0, [])

            await service.run_revert_years(artist="Artist", album="Album")

            mock_apply.assert_called_once_with(
                track_processor=mock_track_processor,
                artist="Artist",
                targets=targets,
            )

    @pytest.mark.asyncio
    async def test_saves_changes_report_when_changes(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should save changes report when changes exist."""
        targets = [{"track_id": "1", "year": 2019}]
        changes = [MagicMock()]

        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=targets),
            patch("app.year_update.repair_utils.apply_year_reverts", new_callable=AsyncMock) as mock_apply,
            patch("app.year_update.save_changes_report") as mock_save,
            patch("app.year_update.get_full_log_path", return_value="/tmp/revert.csv"),
        ):
            mock_apply.return_value = (1, 0, changes)

            await service.run_revert_years(artist="Artist", album=None)

            mock_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_logs_revert_completion(
        self,
        service: YearUpdateService,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should log revert completion stats."""
        targets = [{"track_id": "1", "year": 2019}]

        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=targets),
            patch("app.year_update.repair_utils.apply_year_reverts", new_callable=AsyncMock) as mock_apply,
            caplog.at_level(logging.INFO),
        ):
            mock_apply.return_value = (5, 2, [])

            await service.run_revert_years(artist="Artist", album=None)

        assert "5 tracks updated" in caplog.text
        assert "2 not found" in caplog.text


class TestUpdateAllYearsWithLogs:
    """Tests for update_all_years_with_logs method."""

    @pytest.mark.asyncio
    async def test_returns_change_logs(
        self,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should return change logs."""
        changes = [
            ChangeLogEntry(
                timestamp="2024-01-01 12:00:00",
                change_type="year_update",
                track_id="1",
                artist="Artist",
                album_name="Album",
                track_name="Track 1",
                year_before_mgu="2019",
                year_set_by_mgu="2020",
            )
        ]
        mock_year_retriever.get_album_years_with_logs = AsyncMock(return_value=(sample_tracks, changes))

        result = await service.update_all_years_with_logs(tracks=sample_tracks, force=False)

        assert result == changes

    @pytest.mark.asyncio
    async def test_updates_last_updated_tracks(
        self,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should set last updated tracks."""
        mock_year_retriever.get_album_years_with_logs = AsyncMock(return_value=(sample_tracks, []))

        await service.update_all_years_with_logs(tracks=sample_tracks, force=False)

        mock_year_retriever.set_last_updated_tracks.assert_called_once_with(sample_tracks)

    @pytest.mark.asyncio
    async def test_updates_snapshot_on_success(
        self,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should update snapshot on success."""
        mock_year_retriever.get_album_years_with_logs = AsyncMock(return_value=(sample_tracks, []))

        await service.update_all_years_with_logs(tracks=sample_tracks, force=False)

        mock_snapshot_manager.update_tracks.assert_called_once_with(sample_tracks)

    @pytest.mark.asyncio
    async def test_returns_error_entry_on_exception(
        self,
        *,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
        console_logger: logging.Logger,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should return error entry on exception, and say on the console that the year update stopped."""
        mock_year_retriever.get_album_years_with_logs = AsyncMock(side_effect=RuntimeError("API failed"))

        with caplog.at_level(logging.WARNING):
            result = await service.update_all_years_with_logs(tracks=sample_tracks, force=False)

        console_warnings = [record for record in caplog.records if record.name == console_logger.name and record.levelno == logging.WARNING]
        assert [record.getMessage() for record in console_warnings] == ["Album year update stopped (RuntimeError); traceback in the error log"]
        assert console_warnings[0].exc_info is None
        assert len(result) == 1
        assert result[0].change_type == "year_update_error"
        assert result[0].artist == "ERROR"
        assert "RuntimeError" in result[0].album_name
        assert "API failed" in result[0].track_name

    @pytest.mark.asyncio
    async def test_passes_force_flag(
        self,
        service: YearUpdateService,
        mock_year_retriever: MagicMock,
        sample_tracks: list[TrackDict],
    ) -> None:
        """Should pass force flag to year retriever."""
        mock_year_retriever.get_album_years_with_logs = AsyncMock(return_value=(sample_tracks, []))

        await service.update_all_years_with_logs(tracks=sample_tracks, force=True)

        mock_year_retriever.get_album_years_with_logs.assert_called_once_with(sample_tracks, force=True, previous_years=None)


class TestFormatRestoreTarget:
    """Tests for _format_restore_target static method."""

    def test_returns_all_artists_when_no_artist(self) -> None:
        """Should return 'for all artists' when artist is None."""
        result = YearUpdateService._format_restore_target(None, None)
        assert result == " for all artists"

    def test_returns_artist_only_when_no_album(self) -> None:
        """Should return artist name when album is None."""
        result = YearUpdateService._format_restore_target("Crematory", None)
        assert result == " for 'Crematory'"

    def test_returns_artist_and_album_when_both(self) -> None:
        """Should return artist and album when both provided."""
        result = YearUpdateService._format_restore_target("Crematory", "Awake")
        assert result == " for 'Crematory' - Awake"


class TestShouldRestoreTrack:
    """Tests for _should_restore_track static method."""

    @staticmethod
    def _assert_no_restore(track: TrackDict, threshold: int) -> None:
        """Assert that a track should NOT be restored."""
        should_restore, release_year_result = YearUpdateService._should_restore_track(track, threshold)
        assert should_restore is False
        assert release_year_result is None

    @staticmethod
    def _assert_should_restore(track: TrackDict, threshold: int, expected_year: str) -> None:
        """Assert that a track SHOULD be restored with expected year."""
        should_restore, release_year_result = YearUpdateService._should_restore_track(track, threshold)
        assert should_restore is True
        assert release_year_result == expected_year

    def test_returns_false_when_no_release_year(self) -> None:
        """Should return False when track has no release_year."""
        track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2020")
        self._assert_no_restore(track, threshold=5)

    def test_returns_false_when_years_within_threshold(self) -> None:
        """Should return False when year difference is within threshold."""
        track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2020", release_year="2022")
        self._assert_no_restore(track, threshold=5)

    def test_returns_true_when_years_exceed_threshold(self) -> None:
        """Should return True when year difference exceeds threshold."""
        track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2025", release_year="1997")
        self._assert_should_restore(track, threshold=5, expected_year="1997")

    def test_returns_false_when_invalid_years(self) -> None:
        """Should return False when years cannot be parsed."""
        track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="invalid", release_year="also_invalid")
        self._assert_no_restore(track, threshold=5)

    def test_exact_threshold_does_not_trigger(self) -> None:
        """Should not restore when difference equals threshold exactly."""
        track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2020", release_year="2015")
        self._assert_no_restore(track, threshold=5)


class TestFindAlbumsNeedingRestoration:
    """Tests for _find_albums_needing_restoration method."""

    def test_finds_albums_with_year_discrepancy(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should find albums where year differs from release_year."""
        tracks = [
            TrackDict(id="1", name="Track 1", artist="Crematory", album="Awake", genre="Metal", year="2025", release_year="1997"),
            TrackDict(id="2", name="Track 2", artist="Crematory", album="Awake", genre="Metal", year="2025", release_year="1997"),
        ]

        result = service._find_albums_needing_restoration(tracks, threshold=5)

        assert ("Crematory", "Awake") in result
        assert len(result[("Crematory", "Awake")]) == 2

    def test_ignores_albums_within_threshold(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should ignore albums where year is close to release_year."""
        tracks = [
            TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2020", release_year="2019"),
        ]

        result = service._find_albums_needing_restoration(tracks, threshold=5)

        assert len(result) == 0

    def test_ignores_tracks_without_release_year(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should ignore tracks without release_year."""
        tracks = [
            TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2025"),
        ]

        result = service._find_albums_needing_restoration(tracks, threshold=5)

        assert len(result) == 0

    def test_groups_tracks_by_album(
        self,
        service: YearUpdateService,
    ) -> None:
        """Should group tracks by artist-album key."""
        tracks = [
            TrackDict(id="1", name="Track 1", artist="Artist1", album="Album1", genre="Rock", year="2025", release_year="1997"),
            TrackDict(id="2", name="Track 2", artist="Artist1", album="Album1", genre="Rock", year="2025", release_year="1997"),
            TrackDict(id="3", name="Track 3", artist="Artist2", album="Album2", genre="Pop", year="2025", release_year="2000"),
        ]

        result = service._find_albums_needing_restoration(tracks, threshold=5)

        assert len(result) == 2
        assert len(result[("Artist1", "Album1")]) == 2
        assert len(result[("Artist2", "Album2")]) == 1


class TestGetConsensusYear:
    """Tests for _get_consensus_year static method."""

    def test_returns_most_common_year(self) -> None:
        """Should return the most common release_year."""
        track_data: list[tuple[TrackDict, str]] = [
            (MagicMock(), "1997"),
            (MagicMock(), "1997"),
            (MagicMock(), "1998"),
        ]

        result = YearUpdateService._get_consensus_year(track_data)

        assert result == "1997"

    def test_returns_none_when_empty(self) -> None:
        """Should return None when no release years."""
        track_data: list[tuple[TrackDict, str]] = []

        result = YearUpdateService._get_consensus_year(track_data)

        assert result is None

    def test_returns_none_when_all_empty_strings(self) -> None:
        """Should return None when all release years are empty."""
        track_data: list[tuple[TrackDict, str]] = [
            (MagicMock(), ""),
            (MagicMock(), ""),
        ]

        result = YearUpdateService._get_consensus_year(track_data)

        assert result is None


class TestUpdateSingleTrackYear:
    """Tests for _update_single_track_year method."""

    @pytest.mark.asyncio
    async def test_returns_change_entry_on_success(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should return ChangeLogEntry on successful update."""
        track = TrackDict(id="123", name="Track Name", artist="Artist", album="Album", genre="Rock", year="2025")
        mock_track_processor.update_track_async = AsyncMock(return_value=True)

        result = await service._update_single_track_year(track, consensus_release_year="1997", artist="Artist", album="Album")

        assert result is not None
        assert result.track_id == "123"
        assert result.year_before_mgu == "2025"
        assert result.year_set_by_mgu == "1997"
        assert result.change_type == "year_restored_from_release_year"

    @pytest.mark.asyncio
    async def test_returns_none_when_update_fails(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should return None when update fails."""
        track = TrackDict(id="123", name="Track Name", artist="Artist", album="Album", genre="Rock", year="2025")
        mock_track_processor.update_track_async = AsyncMock(return_value=False)

        result = await service._update_single_track_year(track, consensus_release_year="1997", artist="Artist", album="Album")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_year_already_matches(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should return None when year already matches consensus."""
        track = TrackDict(id="123", name="Track Name", artist="Artist", album="Album", genre="Rock", year="1997")

        result = await service._update_single_track_year(track, consensus_release_year="1997", artist="Artist", album="Album")

        assert result is None
        mock_track_processor.update_track_async.assert_not_called()


class TestRunRestoreReleaseYears:
    """Tests for run_restore_release_years method."""

    @pytest.mark.asyncio
    async def test_returns_early_when_no_tracks(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should return early when no tracks found."""
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=[])

        with caplog.at_level(logging.WARNING):
            await service.run_restore_release_years()

        assert "No tracks found" in caplog.text

    @pytest.mark.asyncio
    async def test_returns_early_when_no_albums_need_restoration(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should return early when no albums need restoration."""
        # Tracks with matching years
        tracks = [
            TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2020", release_year="2020"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=tracks)

        with caplog.at_level(logging.INFO):
            await service.run_restore_release_years()

        assert "No albums found needing year restoration" in caplog.text

    @pytest.mark.asyncio
    async def test_processes_albums_with_year_discrepancy(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should process albums with year discrepancy."""
        tracks = [
            TrackDict(id="1", name="Track 1", artist="Crematory", album="Awake", genre="Metal", year="2025", release_year="1997"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=tracks)
        mock_track_processor.update_track_async = AsyncMock(return_value=True)

        with caplog.at_level(logging.INFO):
            await service.run_restore_release_years()

        assert "Found 1 albums needing year restoration" in caplog.text
        assert "Crematory - Awake" in caplog.text
        assert "1 tracks updated" in caplog.text

    @pytest.mark.asyncio
    async def test_filters_by_album_when_specified(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should filter tracks by album when specified."""
        tracks = [
            TrackDict(id="1", name="Track 1", artist="Crematory", album="Awake", genre="Metal", year="2025", release_year="1997"),
            TrackDict(id="2", name="Track 2", artist="Crematory", album="Illusions", genre="Metal", year="2025", release_year="2000"),
        ]
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=tracks)
        mock_track_processor.update_track_async = AsyncMock(return_value=True)

        await service.run_restore_release_years(artist="Crematory", album="Awake")

        # Should only update the Awake track
        assert mock_track_processor.update_track_async.call_count == 1

    @pytest.mark.asyncio
    async def test_saves_changes_report(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
    ) -> None:
        """Should save changes report after restoration."""
        tracks = [
            TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2025", release_year="1997"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=tracks)
        mock_track_processor.update_track_async = AsyncMock(return_value=True)

        with (
            patch("app.year_update.save_changes_report") as mock_save,
            patch("app.year_update.get_full_log_path", return_value="/tmp/restore.csv"),
        ):
            await service.run_restore_release_years()

            mock_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_counts_failed_updates(
        self,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Should count failed updates."""
        tracks = [
            TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year="2025", release_year="1997"),
        ]
        mock_track_processor.fetch_tracks_in_batches = AsyncMock(return_value=tracks)
        mock_track_processor.update_track_async = AsyncMock(return_value=False)

        with caplog.at_level(logging.INFO):
            await service.run_restore_release_years()

        assert "0 tracks updated, 1 failed" in caplog.text


class TestLockYear:
    """lock_year writes the year through the pipeline's write path and records the lock."""

    @pytest.mark.asyncio
    async def test_writes_the_year_and_records_the_lock(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_retriever: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        tracks = [
            TrackDict(id="1", name="T", artist="In Flames", album="Battles", year="2016"),
            TrackDict(id="2", name="U", artist="In Flames", album="Other", year="2016"),
        ]
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=tracks)
        mock_year_retriever.write_album_year = AsyncMock(return_value=([], []))

        assert await service.run_lock_year("In Flames", "Battles", "2019") is True

        call = mock_year_retriever.write_album_year.await_args
        assert call is not None
        kwargs = call.kwargs
        assert [t.id for t in kwargs["album_tracks"]] == ["1"]
        assert (kwargs["year"], kwargs["reason"]) == ("2019", "lock_restore")
        mock_year_locks.lock.assert_awaited_once_with("In Flames", "Battles", "2019", source=LockSource.COMMAND)

    @pytest.mark.asyncio
    async def test_a_bad_year_writes_nothing(self, service: YearUpdateService, mock_year_retriever: MagicMock, mock_year_locks: MagicMock) -> None:
        mock_year_retriever.write_album_year = AsyncMock()

        assert await service.run_lock_year("A", "B", "19x") is False

        mock_year_retriever.write_album_year.assert_not_awaited()
        mock_year_locks.lock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_album_without_tracks_writes_nothing(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[])

        assert await service.run_lock_year("A", "B", "2001") is False

        mock_year_locks.lock.assert_not_awaited()


class TestUnlockYear:
    """unlock_year removes the lock and says whether there was one."""

    @pytest.mark.asyncio
    async def test_unlock_reports_the_outcome(self, service: YearUpdateService, mock_year_locks: MagicMock, caplog: pytest.LogCaptureFixture) -> None:
        mock_year_locks.unlock = AsyncMock(return_value=False)
        with caplog.at_level(logging.WARNING):
            assert await service.run_unlock_year("A", "B") is False
        assert any("not locked" in record.message for record in caplog.records)

    @pytest.mark.asyncio
    async def test_unlock_returns_success(self, service: YearUpdateService, mock_year_locks: MagicMock) -> None:
        mock_year_locks.unlock = AsyncMock(return_value=True)

        assert await service.run_unlock_year("A", "B") is True

        mock_year_locks.unlock.assert_awaited_once_with("A", "B")


class TestCommandsLockWhatTheyWrite:
    """A command that writes a year is a person's decision; the next daemon run must not undo it."""

    @pytest.mark.asyncio
    async def test_revert_locks_the_reverted_albums(self, service: YearUpdateService, mock_year_locks: MagicMock) -> None:
        entries = [
            {"artist": "In Flames", "album": "Battles", "album_name": "Battles", "year_before_mgu": "2019", "year_set_by_mgu": "2016"},
            {"artist": "In Flames", "album": "Battles", "album_name": "Battles", "year_before_mgu": "2019", "year_set_by_mgu": "2016"},
        ]
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[object()]),
            patch("app.year_update.repair_utils.apply_year_reverts", AsyncMock(return_value=(2, 0, entries))),
            patch("app.year_update.save_changes_report"),
        ):
            await service.run_revert_years("In Flames", "Battles")

        mock_year_locks.lock.assert_awaited_once_with("In Flames", "Battles", "2016", source=LockSource.COMMAND)

    @pytest.mark.asyncio
    async def test_restore_locks_the_restored_albums(self, service: YearUpdateService, mock_year_locks: MagicMock) -> None:
        entry = ChangeLogEntry(
            timestamp="t",
            change_type="year_restored_from_release_year",
            track_id="1",
            artist="A",
            album_name="B",
            year_before_mgu="2010",
            year_set_by_mgu="2004",
        )
        service._get_filtered_tracks_for_restore = AsyncMock(return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2010")])
        service._find_albums_needing_restoration = MagicMock(
            return_value={("A", "B"): [(TrackDict(id="1", name="T", artist="A", album="B", year="2010"), "2004")]}
        )
        service._process_album_restorations = AsyncMock(return_value=([entry], 1, 0))
        service._save_restore_changes_report = MagicMock()

        await service.run_restore_release_years(artist="A", album="B")

        mock_year_locks.lock.assert_awaited_once_with("A", "B", "2004", source=LockSource.COMMAND)

    @pytest.mark.asyncio
    async def test_revert_saves_the_report_before_locking(self, service: YearUpdateService, mock_year_locks: MagicMock) -> None:
        """The report says what reached Music.app; a lock that cannot be written must not cost it."""
        entries = [{"artist": "In Flames", "album": "Battles", "album_name": "Battles", "year_before_mgu": "2019", "year_set_by_mgu": "2016"}]
        mock_year_locks.lock = AsyncMock(side_effect=OSError("disk full"))
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[object()]),
            patch("app.year_update.repair_utils.apply_year_reverts", AsyncMock(return_value=(1, 0, entries))),
            patch("app.year_update.save_changes_report") as mock_save,
            pytest.raises(OSError, match="disk full"),
        ):
            await service.run_revert_years("In Flames", "Battles")

        mock_save.assert_called_once()

    @pytest.mark.asyncio
    async def test_restore_saves_the_report_before_locking(self, service: YearUpdateService, mock_year_locks: MagicMock) -> None:
        entry = ChangeLogEntry(
            timestamp="t",
            change_type="year_restored_from_release_year",
            track_id="1",
            artist="A",
            album_name="B",
            year_before_mgu="2010",
            year_set_by_mgu="2004",
        )
        track = TrackDict(id="1", name="T", artist="A", album="B", year="2010")
        service._get_filtered_tracks_for_restore = AsyncMock(return_value=[track])
        service._find_albums_needing_restoration = MagicMock(return_value={("A", "B"): [(track, "2004")]})
        service._process_album_restorations = AsyncMock(return_value=([entry], 1, 0))
        service._save_restore_changes_report = MagicMock()
        mock_year_locks.lock = AsyncMock(side_effect=OSError("disk full"))

        with pytest.raises(OSError, match="disk full"):
            await service.run_restore_release_years(artist="A", album="B")

        service._save_restore_changes_report.assert_called_once()


class TestLockFailuresReachTheConsole:
    """The OSError goes to main's handler, which logs to the error log only; the person at the terminal must hear it too."""

    @pytest.mark.asyncio
    async def test_a_revert_whose_lock_failed_says_so(
        self, service: YearUpdateService, mock_year_locks: MagicMock, console_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> None:
        entries = [{"artist": "In Flames", "album": "Battles", "album_name": "Battles", "year_before_mgu": "2019", "year_set_by_mgu": "2016"}]
        mock_year_locks.lock = AsyncMock(side_effect=OSError("disk full"))
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[object()]),
            patch("app.year_update.repair_utils.apply_year_reverts", AsyncMock(return_value=(1, 0, entries))),
            patch("app.year_update.save_changes_report"),
            caplog.at_level(logging.WARNING, logger=console_logger.name),
            pytest.raises(OSError, match="disk full"),
        ):
            await service.run_revert_years("In Flames", "Battles")

        warnings = [record.getMessage() for record in caplog.records if record.name == console_logger.name and record.levelno == logging.WARNING]
        assert any("not locked" in message and "In Flames - Battles" in message for message in warnings)

    @pytest.mark.asyncio
    async def test_every_album_left_unlocked_is_named(
        self, service: YearUpdateService, mock_year_locks: MagicMock, console_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A restore over many albums: the person must learn which albums the next run may change back, not just the first."""
        entries = [
            {"artist": "A", "album": "B", "album_name": "B", "year_before_mgu": "2019", "year_set_by_mgu": "2016"},
            {"artist": "C", "album": "D", "album_name": "D", "year_before_mgu": "2019", "year_set_by_mgu": "2004"},
        ]
        mock_year_locks.lock = AsyncMock(side_effect=OSError("disk full"))
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[object()]),
            patch("app.year_update.repair_utils.apply_year_reverts", AsyncMock(return_value=(2, 0, entries))),
            patch("app.year_update.save_changes_report"),
            caplog.at_level(logging.WARNING, logger=console_logger.name),
            pytest.raises(OSError, match="disk full"),
        ):
            await service.run_revert_years("A", None)

        warnings = [record.getMessage() for record in caplog.records if record.name == console_logger.name and record.levelno == logging.WARNING]
        assert any("A - B" in message and "C - D" in message for message in warnings)

    @pytest.mark.asyncio
    async def test_a_lock_year_whose_lock_failed_says_nothing_was_written(
        self,
        *,
        service: YearUpdateService,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_year_locks: MagicMock,
        console_logger: logging.Logger,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2016")])
        mock_year_retriever.write_album_year = AsyncMock(return_value=([], []))
        mock_year_locks.lock = AsyncMock(side_effect=OSError("disk full"))

        with caplog.at_level(logging.WARNING, logger=console_logger.name), pytest.raises(OSError, match="disk full"):
            await service.run_lock_year("A", "B", "2019")

        mock_year_retriever.write_album_year.assert_not_awaited()
        assert any("nothing written" in record.getMessage() for record in caplog.records if record.name == console_logger.name)


class TestLockYearLocksFirst:
    """The lock goes on disk before Music.app is written: a write that fails after the lock is repaired by the next run's restore."""

    @pytest.mark.asyncio
    async def test_the_lock_is_recorded_before_the_write(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_retriever: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        mock_track_processor.fetch_tracks_async = AsyncMock(
            return_value=[TrackDict(id="1", name="T", artist="In Flames", album="Battles", year="2016")]
        )
        mock_year_retriever.write_album_year = AsyncMock(side_effect=OSError("Music.app gone"))

        with pytest.raises(OSError, match=r"Music\.app gone"):
            await service.run_lock_year("In Flames", "Battles", "2019")

        mock_year_locks.lock.assert_awaited_once_with("In Flames", "Battles", "2019", source=LockSource.COMMAND)


def _dry_service(
    mock_track_processor: MagicMock,
    mock_year_retriever: MagicMock,
    mock_snapshot_manager: MagicMock,
    mock_config: AppConfig,
    mock_year_locks: MagicMock,
) -> YearUpdateService:
    return YearUpdateService(
        track_processor=mock_track_processor,
        year_retriever=mock_year_retriever,
        snapshot_manager=mock_snapshot_manager,
        config=mock_config,
        console_logger=logging.getLogger("test.console"),
        error_logger=logging.getLogger("test.error"),
        year_locks=mock_year_locks,
        dry_run=True,
    )


class TestLocksFollowTheYearStepsKey:
    """A lock is only useful under the key the year step reads: the album artist, not the track artist."""

    @pytest.mark.asyncio
    async def test_revert_locks_the_album_artist_of_a_collaboration_track(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        track = TrackDict(id="1", name="T", artist="In Flames feat. Someone", album="Battles", year="2019", album_artist="In Flames")
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[track])
        mock_track_processor.update_track_async = AsyncMock(return_value=True)
        target = RevertTarget(track_id="1", track_name="T", album="Battles", year_before_mgu="2016")
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[target]),
            patch("app.year_update.save_changes_report"),
        ):
            await service.run_revert_years("In Flames feat. Someone", "Battles")

        mock_year_locks.lock.assert_awaited_once_with("In Flames", "Battles", "2016", source=LockSource.COMMAND)

    @pytest.mark.asyncio
    async def test_restore_locks_the_album_artist_of_a_collaboration_track(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        """Through the real grouping and write chain: the key the lock lands under is the album artist, not the track artist."""
        track = TrackDict(id="1", name="T", artist="A feat. B", album="X", album_artist="A", year="2010", release_year="2004")
        service._get_filtered_tracks_for_restore = AsyncMock(return_value=[track])
        service._save_restore_changes_report = MagicMock()
        mock_track_processor.update_track_async = AsyncMock(return_value=True)

        await service.run_restore_release_years(artist="A")

        mock_year_locks.lock.assert_awaited_once_with("A", "X", "2004", source=LockSource.COMMAND)

    @pytest.mark.asyncio
    async def test_lock_year_locks_the_written_tracks_album_artist(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_retriever: MagicMock, mock_year_locks: MagicMock
    ) -> None:
        tracks = [TrackDict(id="1", name="T", artist="In Flames feat. Someone", album="Battles", year="2016", album_artist="In Flames")]
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=tracks)
        mock_year_retriever.write_album_year = AsyncMock(return_value=([], []))

        await service.run_lock_year("In Flames", "Battles", "2019")

        mock_year_locks.lock.assert_awaited_once_with("In Flames", "Battles", "2019", source=LockSource.COMMAND)


class TestDryRunWritesNoLock:
    """A dry run writes nothing, locks included."""

    @pytest.mark.asyncio
    async def test_lock_year_in_a_dry_run_only_says_what_it_would_lock(
        self,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        mock_config: AppConfig,
        mock_year_locks: MagicMock,
    ) -> None:
        service = _dry_service(mock_track_processor, mock_year_retriever, mock_snapshot_manager, mock_config, mock_year_locks)
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2016")])
        mock_year_retriever.write_album_year = AsyncMock(return_value=([], []))

        await service.run_lock_year("A", "B", "2019")

        mock_year_locks.lock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_revert_in_a_dry_run_locks_nothing(
        self,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        mock_config: AppConfig,
        mock_year_locks: MagicMock,
    ) -> None:
        service = _dry_service(mock_track_processor, mock_year_retriever, mock_snapshot_manager, mock_config, mock_year_locks)
        entries = [{"artist": "A", "album": "B", "album_name": "B", "album_artist": "A", "year_before_mgu": "2019", "year_set_by_mgu": "2016"}]
        with (
            patch("app.year_update.repair_utils.build_revert_targets", return_value=[object()]),
            patch("app.year_update.repair_utils.apply_year_reverts", AsyncMock(return_value=(1, 0, entries))),
            patch("app.year_update.save_changes_report"),
        ):
            await service.run_revert_years("A", "B")

        mock_year_locks.lock.assert_not_awaited()


class TestHeldBackTracksKeepTheBaseline:
    """Tracks the year step could not judge keep their old year in the snapshot, so the next run sees them again."""

    @pytest.mark.asyncio
    async def test_held_back_tracks_reach_the_snapshot(
        self, service: YearUpdateService, mock_year_retriever: MagicMock, mock_snapshot_manager: MagicMock, mock_track_processor: MagicMock
    ) -> None:
        held = [TrackDict(id="1", name="T", artist="A", album="B", year="2016")]
        mock_year_retriever.get_album_years_with_logs = AsyncMock(return_value=([], []))
        mock_year_retriever.held_back_tracks = held
        mock_track_processor.cache_service = MagicMock()

        await service.update_all_years_with_logs([], force=False)

        mock_snapshot_manager.update_tracks.assert_any_call(held)


class TestUpdateYearsKeepsTheSnapshotInStep:
    """update_years writes years the pipeline never sees; without the snapshot update the next cycle judges them as outside changes."""

    @pytest.mark.asyncio
    async def test_written_tracks_are_persisted_into_the_snapshot(
        self, service: YearUpdateService, mock_track_processor: MagicMock, mock_year_retriever: MagicMock, mock_snapshot_manager: MagicMock
    ) -> None:
        tracks = [TrackDict(id="1", name="T", artist="A", album="B", year="2016")]
        written = [TrackDict(id="1", name="T", artist="A", album="B", year="2019", year_set_by_mgu="2019")]
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=tracks)
        mock_year_retriever.process_album_years = AsyncMock(return_value=True)
        mock_year_retriever.get_last_updated_tracks = MagicMock(return_value=written)
        mock_snapshot_manager.persist_updates = AsyncMock(return_value=True)

        await service.run_update_years("A", force=False)

        mock_snapshot_manager.persist_updates.assert_awaited_once_with(written)

    @pytest.mark.asyncio
    async def test_a_dry_run_persists_nothing(
        self,
        mock_track_processor: MagicMock,
        mock_year_retriever: MagicMock,
        mock_snapshot_manager: MagicMock,
        mock_config: AppConfig,
        mock_year_locks: MagicMock,
    ) -> None:
        service = _dry_service(mock_track_processor, mock_year_retriever, mock_snapshot_manager, mock_config, mock_year_locks)
        mock_track_processor.fetch_tracks_async = AsyncMock(return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2016")])
        mock_year_retriever.process_album_years = AsyncMock(return_value=True)
        mock_year_retriever.get_last_updated_tracks = MagicMock(return_value=[TrackDict(id="1", name="T", artist="A", album="B", year="2019")])
        mock_snapshot_manager.persist_updates = AsyncMock(return_value=True)

        await service.run_update_years("A", force=False)

        mock_snapshot_manager.persist_updates.assert_not_awaited()


class TestUnlockYearFindsTheLock:
    """unlock_year is typed by a person; it looks under the cleaned album name too and names the key a lock sits under."""

    @pytest.mark.asyncio
    async def test_names_the_album_artist_a_lock_sits_under(
        self, service: YearUpdateService, mock_year_locks: MagicMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        from datetime import UTC, datetime

        from core.models.cache_types import YearLock

        mock_year_locks.unlock = AsyncMock(return_value=False)
        mock_year_locks.all_locks = MagicMock(
            return_value=[YearLock(artist="In Flames", album="Battles", year="2019", locked_at=datetime.now(UTC), source=LockSource.DIALOG)]
        )

        with caplog.at_level(logging.WARNING):
            assert await service.run_unlock_year("In Flames feat. Someone", "Battles") is False

        assert any("locked under 'In Flames - Battles'" in record.message for record in caplog.records)
