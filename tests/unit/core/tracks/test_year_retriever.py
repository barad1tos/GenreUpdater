"""Enhanced YearRetriever tests with Allure reporting."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.models.protocols import AnalyticsProtocol
from core.models.track_models import ChangeLogEntry, TrackDict
from core.models.validators import is_empty_year
from core.retry_handler import DatabaseRetryHandler, RetryPolicy
from core.tracks import year_consistency as year_consistency_module
from core.tracks.track_updater import TrackUpdater
from core.tracks.year_retriever import YearRetriever
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockLogger
from tests.mocks.protocol_mocks import (
    MockCacheService,
    MockExternalApiService,
    MockPendingVerificationService,
)

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


def _year_locks_mock() -> MagicMock:
    """No album is locked."""
    locks = MagicMock()
    locks.get_locked_year = MagicMock(return_value=None)
    locks.lock = AsyncMock()
    return locks


class _MockLogger:
    """Mock logger for testing."""

    def __init__(self) -> None:
        """Initialize mock logger."""
        self._logger = logging.getLogger("test.mock")

    def info(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log info message."""

    def debug(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log debug message."""

    def warning(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log warning message."""

    def error(self, msg: object, *args: object, **kwargs: Any) -> None:
        """Log error message."""


class _MockAnalytics:
    """Mock analytics for testing."""

    def record_timing(self, name: str, duration: float) -> None:
        """Record timing metric."""

    def record_count(self, name: str, count: int = 1) -> None:
        """Record count metric."""


class _DummyTrackData:
    """Factory for creating test track data."""

    @staticmethod
    def create(
        track_id: str = "1",
        name: str = "Test Track",
        *,
        artist: str = "Test Artist",
        album: str = "Test Album",
        genre: str = "Rock",
        year: str = "2020",
    ) -> TrackDict:
        """Create a test track."""
        return TrackDict(
            id=track_id,
            name=name,
            artist=artist,
            album=album,
            genre=genre,
            year=year,
        )


class TestYearRetrieverAllure:
    """Enhanced tests for YearRetriever with Allure reporting."""

    @staticmethod
    def _create_retry_handler() -> DatabaseRetryHandler:
        """Create a retry handler for testing."""
        policy = RetryPolicy(
            max_retries=2,
            base_delay_seconds=0.01,
            max_delay_seconds=0.1,
            jitter_range=0.0,
            operation_timeout_seconds=30.0,
        )
        return DatabaseRetryHandler(logger=logging.getLogger("test"), default_policy=policy)

    @staticmethod
    def create_year_retriever(
        *,
        track_processor: Any = None,
        cache_service: Any = None,
        external_api: Any = None,
        pending_verification: Any = None,
        config: AppConfig | None = None,
        dry_run: bool = False,
        retry_handler: DatabaseRetryHandler | None = None,
    ) -> YearRetriever:
        """Create a YearRetriever instance for testing."""
        if track_processor is None:
            track_processor = MagicMock()
            track_processor.update_track_async = AsyncMock(return_value=True)

        if cache_service is None:
            cache_service = MockCacheService()

        if external_api is None:
            external_api = MockExternalApiService()

        if pending_verification is None:
            pending_verification = MockPendingVerificationService()

        if retry_handler is None:
            retry_handler = TestYearRetrieverAllure._create_retry_handler()

        console_logger = _MockLogger()
        error_logger = _MockLogger()
        mock_analytics = _MockAnalytics()

        test_config = config or create_test_app_config()

        return YearRetriever(
            track_processor=track_processor,
            cache_service=cache_service,
            external_api=external_api,
            pending_verification=pending_verification,
            retry_handler=retry_handler,
            console_logger=cast("logging.Logger", cast(object, console_logger)),
            error_logger=cast("logging.Logger", cast(object, error_logger)),
            analytics=cast(AnalyticsProtocol, cast(object, mock_analytics)),
            config=test_config,
            dry_run=dry_run,
            year_locks=_year_locks_mock(),
        )

    @pytest.mark.parametrize(
        ("year_value", "expected"),
        [
            (None, True),
            ("", True),
            ("   ", True),
            ("0", False),
            ("1990", False),
            ("2024", False),
            (1990, False),
            # Note: integer 0 becomes "0" when stringified, which is not empty
        ],
    )
    def test_is_empty_year_parametrized(self, year_value: Any, expected: bool) -> None:
        """Test empty year detection with various inputs."""
        result = is_empty_year(year_value)

        assert result is expected

    @pytest.mark.parametrize(
        ("year", "expected"),
        [
            ("1899", False),  # Too old
            ("1900", True),  # Minimum valid
            ("1990", True),  # Normal year
            ("2024", True),  # Current era
            ("2025", True),  # Near future (allowed for new releases)
            ("2030", False),  # Too far in future
            ("abc", False),  # Non-numeric
            ("", False),  # Empty string
            ("0", False),  # Invalid zero
        ],
    )
    def test_is_reasonable_year_parametrized(self, year: str, expected: bool) -> None:
        """Test reasonable year validation with various inputs."""
        # Access the private function through the imported module
        result = year_consistency_module._is_reasonable_year(year)

        _current_year = datetime.now(UTC).year
        _min_year = YearRetriever.MIN_VALID_YEAR
        _max_year = _current_year + 1

        assert result is expected

    def test_year_retriever_initialization_comprehensive(self) -> None:
        """Test comprehensive YearRetriever initialization."""
        mock_track_processor = MagicMock()
        mock_cache_service = MockCacheService()
        mock_external_api = MockExternalApiService()
        mock_pending_verification = MockPendingVerificationService()
        mock_retry_handler = self._create_retry_handler()

        config = create_test_app_config()
        retriever = YearRetriever(
            track_processor=mock_track_processor,
            cache_service=mock_cache_service,
            external_api=mock_external_api,
            pending_verification=mock_pending_verification,
            retry_handler=mock_retry_handler,
            console_logger=cast("logging.Logger", cast(object, _MockLogger())),
            error_logger=cast("logging.Logger", cast(object, _MockLogger())),
            analytics=cast(AnalyticsProtocol, cast(object, _MockAnalytics())),
            config=config,
            dry_run=True,
            year_locks=_year_locks_mock(),
        )
        assert retriever.track_processor is mock_track_processor
        assert retriever.cache_service is mock_cache_service
        assert retriever.external_api is mock_external_api
        assert retriever.pending_verification is mock_pending_verification
        assert retriever.dry_run is True
        assert retriever.config is config

        # Verify constants
        assert YearRetriever.MIN_VALID_YEAR == 1900
        assert YearRetriever.DOMINANCE_MIN_SHARE == 0.6

    def test_extract_future_years_comprehensive(self) -> None:
        """Test future years extraction with various scenarios."""
        current_year = datetime.now(UTC).year
        future_year_1 = current_year + 2
        future_year_2 = current_year + 3

        album_tracks = [
            _DummyTrackData.create(name="Track 1", year=str(current_year)),
            _DummyTrackData.create(track_id="2", name="Track 2", year=str(future_year_1)),
            _DummyTrackData.create(track_id="3", name="Track 3", year=str(future_year_2)),
            _DummyTrackData.create(track_id="4", name="Track 4", year=str(current_year - 1)),
            _DummyTrackData.create(track_id="5", name="Track 5", year=""),  # Empty year
        ]
        future_years = YearRetriever._extract_future_years(album_tracks)
        assert isinstance(future_years, list)
        assert len(future_years) == 2  # Two future years
        assert future_year_1 in future_years
        assert future_year_2 in future_years
        assert current_year not in future_years  # Current year should not be included

    @pytest.mark.parametrize("invalid_year", ["inf", "-inf", "1e309", "NaN"])
    @pytest.mark.asyncio
    async def test_future_year_survives_non_finite_album_metadata(self, invalid_year: str) -> None:
        """Queue a valid future year when another track's stored year is non-finite."""
        pending = MockPendingVerificationService()
        config = create_test_app_config()
        retriever = self.create_year_retriever(pending_verification=pending, config=config)
        # Keep the year above the threshold even if UTC rolls over during the test.
        future_year = datetime.now(UTC).year + config.year_retrieval.processing.future_year_threshold + 2
        tracks = [
            _DummyTrackData.create(track_id="bad-year", year=invalid_year).copy(track_status="subscription"),
            _DummyTrackData.create(track_id="future", year=f"{future_year}.0").copy(track_status="subscription"),
        ]

        updates, changes = await retriever.get_album_years_with_logs(tracks, force=True)

        assert not updates
        assert not changes
        assert pending.marked_albums == [
            (
                tracks[0].artist,
                tracks[0].album,
                "prerelease",
                {"expected_year": str(future_year), "track_count": "2"},
                config.year_retrieval.processing.prerelease_recheck_days,
            )
        ]

    def test_extract_release_years_comprehensive(self) -> None:
        """Test release years extraction with filtering."""
        album_tracks = [
            TrackDict(id="1", name="Track 1", artist="Test", album="Test", release_year="1990"),
            TrackDict(id="2", name="Track 2", artist="Test", album="Test", release_year="1990"),
            TrackDict(id="3", name="Track 3", artist="Test", album="Test", release_year="2000"),
            TrackDict(id="4", name="Track 4", artist="Test", album="Test", release_year=""),  # Empty
            TrackDict(id="5", name="Track 5", artist="Test", album="Test", release_year="   "),  # Whitespace
            TrackDict(id="6", name="Track 6", artist="Test", album="Test", release_year=None),  # None
        ]
        release_years = YearRetriever._extract_release_years(album_tracks)
        assert isinstance(release_years, list)
        assert len(release_years) == 3  # Only valid years
        assert "1990" in release_years
        assert "2000" in release_years
        # Should contain two "1990" entries (not deduplicated)
        assert release_years.count("1990") == 2

    def test_group_tracks_by_album_comprehensive(self) -> None:
        """Test track grouping by album with various scenarios."""
        retriever = self.create_year_retriever()
        tracks = [
            _DummyTrackData.create(name="Song 1", artist="Artist A", album="Album 1"),
            _DummyTrackData.create(track_id="2", name="Song 2", artist="Artist A", album="Album 1"),
            _DummyTrackData.create(track_id="3", name="Song 3", artist="Artist A", album="Album 2"),
            _DummyTrackData.create(track_id="4", name="Song 4", artist="Artist B", album="Album 1"),
            _DummyTrackData.create(track_id="5", name="Song 5", artist="Artist B", album="Album 1"),
        ]
        grouped_albums = retriever._group_tracks_by_album(tracks)
        assert isinstance(grouped_albums, dict)
        assert len(grouped_albums) == 3  # 3 unique artist-album combinations

        # Verify specific groups
        assert ("Artist A", "Album 1") in grouped_albums
        assert ("Artist A", "Album 2") in grouped_albums
        assert ("Artist B", "Album 1") in grouped_albums

        # Verify track counts in groups
        assert len(grouped_albums[("Artist A", "Album 1")]) == 2
        assert len(grouped_albums[("Artist A", "Album 2")]) == 1
        assert len(grouped_albums[("Artist B", "Album 1")]) == 2

        # Create summary for attachment
        _summary = "\n".join([f"{artist} - {album}: {len(tracks)} tracks" for (artist, album), tracks in grouped_albums.items()])

    @pytest.mark.asyncio
    async def test_determine_album_year_from_api(self) -> None:
        """Test album year determination from external API."""
        mock_external_api = MockExternalApiService()
        expected_year = "1995"
        mock_external_api.get_album_year_response = (expected_year, True, 85, {expected_year: 85})
        retriever = self.create_year_retriever(external_api=mock_external_api)
        album_tracks = [
            _DummyTrackData.create(name="Song 1", year=""),
            _DummyTrackData.create(track_id="2", name="Song 2", year=""),
        ]
        determined_year = await retriever._year_determinator.determine_album_year("Test Artist", "Test Album", album_tracks)
        assert determined_year == expected_year

        # Verify API was called correctly
        assert len(mock_external_api.get_album_year_calls) == 1
        assert mock_external_api.get_album_year_calls[0] == ("Test Artist", "Test Album", None)

    @pytest.mark.asyncio
    async def test_determine_album_year_force_mode_passes_the_library_year(self) -> None:
        """Test that force mode still passes the library year for year-match comparison.

        Regression test: When force=True, the orchestrator needs to know the existing
        year to apply the year-match rule (skip verification if API year == existing year).
        Previously, force mode would set current_library_year=None, breaking this check.
        """
        mock_external_api = MockExternalApiService()
        expected_year = "1999"
        mock_external_api.get_album_year_response = (expected_year, True, 85, {expected_year: 85})
        retriever = self.create_year_retriever(external_api=mock_external_api)

        # Tracks with existing year (dominant year = 1999)
        album_tracks = [
            _DummyTrackData.create(name="Song 1", year="1999"),
            _DummyTrackData.create(track_id="2", name="Song 2", year="1999"),
            _DummyTrackData.create(track_id="3", name="Song 3", year="1999"),
        ]

        # Call with force=True
        determined_year = await retriever._year_determinator.determine_album_year("Test Artist", "Test Album", album_tracks, force=True)
        assert determined_year == expected_year

        # Verify API was called with dominant_year (not None!)
        assert len(mock_external_api.get_album_year_calls) == 1
        call_args = mock_external_api.get_album_year_calls[0]
        assert call_args[0] == "Test Artist"
        assert call_args[1] == "Test Album"
        # KEY: current_library_year should be "1999", not None
        assert call_args[2] == "1999", f"Force mode should pass dominant_year for year-match check, got: {call_args[2]}"

    @pytest.mark.parametrize(
        ("artist_input", "expected_output"),
        [
            ("Artist A feat. Artist B", "Artist A"),
            ("Artist A ft. Artist B", "Artist A"),
            ("Artist A feat Artist B", "Artist A"),  # Without dot
            ("Artist A & Artist B", "Artist A"),
            ("Artist A and Artist B", "Artist A"),
            ("Simple Artist", "Simple Artist"),
            ("Artist A with Artist B", "Artist A"),  # "with" is supported
        ],
    )
    def test_normalize_collaboration_artist(self, artist_input: str, expected_output: str) -> None:
        """Test collaboration artist normalization."""
        result = YearRetriever.normalize_collaboration_artist(artist_input)
        assert result == expected_output

    @pytest.mark.asyncio
    async def test_update_album_tracks_bulk_async_success(self) -> None:
        """Test successful bulk update of album tracks."""
        mock_track_processor = MagicMock()
        mock_track_processor.update_track_async = AsyncMock(return_value=True)
        retriever = self.create_year_retriever(track_processor=mock_track_processor)
        tracks = [
            _DummyTrackData.create(track_id="track_001", name="Song 1", artist="Artist", album="Album", year=""),
            _DummyTrackData.create(track_id="track_002", name="Song 2", artist="Artist", album="Album", year=""),
            _DummyTrackData.create(track_id="track_003", name="Song 3", artist="Artist", album="Album", year=""),
        ]
        success_count, failed_count = await retriever._batch_processor.update_album_tracks_bulk_async(
            tracks=tracks, year="1990", artist="Artist", album="Album"
        )
        assert success_count == 3  # All tracks should succeed
        assert failed_count == 0  # No failures expected

        # Verify all tracks were updated
        assert mock_track_processor.update_track_async.call_count == 3

    @pytest.mark.asyncio
    async def test_update_album_tracks_with_failures(self) -> None:
        """Test handling of track update failures."""
        mock_track_processor = MagicMock()
        # First update succeeds, second fails, third succeeds
        mock_track_processor.update_track_async = AsyncMock(side_effect=[True, False, True])
        retriever = self.create_year_retriever(track_processor=mock_track_processor)
        tracks = [
            _DummyTrackData.create(track_id="success_001", name="Success 1"),
            _DummyTrackData.create(track_id="failure_001", name="Failure 1"),
            _DummyTrackData.create(track_id="success_002", name="Success 2"),
        ]
        success_count, failed_count = await retriever._batch_processor.update_album_tracks_bulk_async(
            tracks=tracks, year="2000", artist="Test Artist", album="Test Album"
        )
        assert success_count == 2  # Two successful updates
        assert failed_count == 1  # One failed update

        # Verify all tracks were attempted
        assert mock_track_processor.update_track_async.call_count == 3

    @pytest.mark.asyncio
    async def test_update_album_tracks_counts_cancelled_update_as_failed(self) -> None:
        """A track update cancelled on its own counts as failed and is logged with its exception type."""
        mock_track_processor = MagicMock()
        mock_track_processor.update_track_async = AsyncMock(side_effect=[True, asyncio.CancelledError(), True])
        error_logger = MockLogger()
        track_updater = TrackUpdater(
            track_processor=mock_track_processor,
            retry_handler=DatabaseRetryHandler(logger=logging.getLogger("test.retry")),
            console_logger=MockLogger(),
            error_logger=error_logger,
            config=create_test_app_config(),
        )
        tracks = [
            _DummyTrackData.create(track_id="success_001", name="Success 1"),
            _DummyTrackData.create(track_id="cancelled_001", name="Cancelled 1"),
            _DummyTrackData.create(track_id="success_002", name="Success 2"),
        ]

        success_count, failed_count = await track_updater.update_album_tracks_bulk_async(
            tracks=tracks, year="2000", artist="Test Artist", album="Test Album"
        )

        assert (success_count, failed_count) == (2, 1)
        assert len(error_logger.error_messages) == 1
        assert "cancelled_001" in error_logger.error_messages[0]
        assert "CancelledError" in error_logger.error_messages[0]

    @pytest.mark.asyncio
    async def test_update_album_tracks_counts_each_successful_update(self) -> None:
        """The success count is the number of updates that went through, even when a track ID repeats."""
        mock_track_processor = MagicMock()
        mock_track_processor.update_track_async = AsyncMock(return_value=True)
        track_updater = TrackUpdater(
            track_processor=mock_track_processor,
            retry_handler=DatabaseRetryHandler(logger=logging.getLogger("test.retry")),
            console_logger=MockLogger(),
            error_logger=MockLogger(),
            config=create_test_app_config(),
        )
        tracks = [
            _DummyTrackData.create(track_id="repeated_001", name="Repeated 1"),
            _DummyTrackData.create(track_id="repeated_001", name="Repeated 1"),
        ]

        success_count, failed_count = await track_updater.update_album_tracks_bulk_async(
            tracks=tracks, year="2000", artist="Test Artist", album="Test Album"
        )

        assert (success_count, failed_count) == (2, 0)
        assert mock_track_processor.update_track_async.await_count == 2

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(False, id="update-failed"),
            pytest.param(asyncio.CancelledError(), id="update-cancelled"),
        ],
    )
    @pytest.mark.asyncio
    async def test_update_tracks_for_album_records_only_updated_tracks(self, failure: bool | BaseException) -> None:
        """A track whose update failed stays out of the updated tracks and the change log, and keeps its year."""

        async def update_track(*, track_id: str, **_kwargs: object) -> bool:
            """Fail the track under test by its ID, so the result does not depend on call order."""
            if track_id != "failed_001":
                return True
            if isinstance(failure, BaseException):
                raise failure
            return failure

        mock_track_processor = MagicMock()
        mock_track_processor.update_track_async = AsyncMock(side_effect=update_track)
        track_updater = TrackUpdater(
            track_processor=mock_track_processor,
            retry_handler=DatabaseRetryHandler(logger=logging.getLogger("test.retry")),
            console_logger=MockLogger(),
            error_logger=MockLogger(),
            config=create_test_app_config(),
        )
        failed_track = _DummyTrackData.create(track_id="failed_001", name="Failed 1", year="1999")
        updated_tracks: list[TrackDict] = []
        changes_log: list[ChangeLogEntry] = []

        await track_updater.update_tracks_for_album(
            "Test Artist",
            "Test Album",
            # The failed track comes first, so recording the first N tracks by count would record it
            album_tracks=[failed_track, _DummyTrackData.create(track_id="success_001", name="Success 1", year="1999")],
            year="2000",
            updated_tracks=updated_tracks,
            changes_log=changes_log,
            reason="pipeline",
        )

        assert [track.id for track in updated_tracks] == ["success_001"]
        assert [entry.track_id for entry in changes_log] == ["success_001"]
        assert failed_track.year == "1999"
