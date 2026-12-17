"""Additional TrackProcessor tests for full coverage."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from core.apple_script_names import FETCH_TRACK_LOCATIONS, FETCH_TRACKS
from core.models.metadata_utils import parse_tracks
from core.models.track_models import TrackDict
from core.models.validators import SecurityValidationError, SecurityValidator
from core.tracks.track_delta import TrackState
from core.tracks.track_processor import TrackProcessor, parse_track_locations
from metrics.analytics import Analytics, LoggerContainer
from services.cache.cache_config import CacheEventType
from services.cache.fingerprint import FingerprintGenerator
from services.cache.orchestrator import CacheOrchestrator
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockAnalytics

if TYPE_CHECKING:
    from core.models.cache_types import LibraryCacheMetadata
    from core.models.protocols import AppleScriptClientProtocol, CacheServiceProtocol, LibrarySnapshotServiceProtocol
    from core.models.track_models import AppConfig
    from services.cache.cache_config import CacheEvent


@pytest.fixture
def mock_ap_client() -> AsyncMock:
    """Create a mock AppleScript client."""
    client = AsyncMock()
    client.run_script = AsyncMock(return_value="")
    client.fetch_all_track_ids = AsyncMock(return_value=[])
    client.fetch_all_track_states = AsyncMock(return_value={})
    return client


@pytest.fixture
def mock_cache_service() -> AsyncMock:
    """Create a mock cache service."""
    service = AsyncMock()
    service.get_async = AsyncMock(return_value=None)
    service.set_async = AsyncMock()
    return service


@pytest.fixture
def mock_snapshot_service() -> AsyncMock:
    """Create a mock snapshot service."""
    service = AsyncMock()
    service.is_enabled = MagicMock(return_value=True)
    service.load_snapshot = AsyncMock(return_value=None)
    service.is_snapshot_valid = AsyncMock(return_value=True)
    service.is_delta_enabled = MagicMock(return_value=False)
    service.save_snapshot = AsyncMock()
    service.get_snapshot_metadata = AsyncMock(return_value=None)
    service.load_delta = AsyncMock(return_value=None)
    return service


@pytest.fixture
def logger() -> logging.Logger:
    """Create a test logger."""
    return logging.getLogger("test.track_processor")


@pytest.fixture
def config() -> AppConfig:
    """Create a test config."""
    return create_test_app_config(
        development={"test_artists": []},
    )


@pytest.fixture
def processor(
    mock_ap_client: AsyncMock,
    mock_cache_service: AsyncMock,
    config: AppConfig,
    logger: logging.Logger,
    error_logger: logging.Logger,
) -> TrackProcessor:
    """Create a TrackProcessor instance for testing."""
    security_validator = SecurityValidator(logger)
    return TrackProcessor(
        ap_client=cast("AppleScriptClientProtocol", cast(object, mock_ap_client)),
        cache_service=cast("CacheServiceProtocol", cast(object, mock_cache_service)),
        console_logger=logger,
        error_logger=error_logger,
        config=config,
        analytics=MockAnalytics(),
        security_validator=security_validator,
    )


@pytest.fixture
def sample_track() -> TrackDict:
    """Create a sample track."""
    return TrackDict(
        id="123",
        name="Test Track",
        artist="Test Artist",
        album="Test Album",
        genre="Rock",
        year="2020",
    )


class TestSetArtistRenamer:
    """Tests for set_artist_renamer method."""

    def test_sets_artist_renamer(self, processor: TrackProcessor) -> None:
        """Test sets artist renamer."""
        mock_renamer = MagicMock()
        processor.set_artist_renamer(mock_renamer)
        assert processor.artist_renamer is mock_renamer


class TestCurrentTime:
    """Tests for _current_time static method."""

    def test_returns_utc_datetime(self) -> None:
        """Test _current_time returns naive UTC datetime."""
        result = TrackProcessor._current_time()
        assert isinstance(result, datetime)
        assert result.tzinfo is None  # Naive datetime


class TestProcessTestArtists:
    """Tests for _process_test_artists method."""

    @pytest.mark.asyncio
    async def test_uses_dry_run_test_artists(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test uses dry run test artists when available."""
        processor.dry_run_mode = "test"
        processor.dry_run_test_artists = {"Test Artist 1"}
        mock_ap_client.run_script.return_value = "123\x1eTest Track\x1eTest Artist 1\x1eTest Artist 1\x1eAlbum\x1eRock\x1e2020-01-01\x1d"

        result = await processor._process_test_artists(False)
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_uses_config_test_artists(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test uses config test artists when dry run not set."""
        processor.config.development.test_artists = ["Config Artist"]
        mock_ap_client.run_script.return_value = "456\x1eTrack\x1eConfig Artist\x1eConfig Artist\x1eAlbum\x1eRock\x1e2021-01-01\x1d"

        result = await processor._process_test_artists(False)
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_test_artists(self, processor: TrackProcessor) -> None:
        """Test returns empty list when no test artists configured."""
        processor.dry_run_test_artists = set()
        processor.config.development.test_artists = []

        result = await processor._process_test_artists(False)
        assert result == []


class TestApplyArtistRenames:
    """Tests for _apply_artist_renames method."""

    @pytest.mark.asyncio
    async def test_skips_when_no_renamer(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test does nothing when artist_renamer is None."""
        processor.artist_renamer = None
        original_artist = sample_track.artist
        await processor._apply_artist_renames([sample_track])
        assert sample_track.artist == original_artist

    @pytest.mark.asyncio
    async def test_handles_renamer_exception(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test handles exception from artist renamer."""
        mock_renamer = AsyncMock()
        mock_renamer.rename_tracks.side_effect = RuntimeError("Rename failed")
        processor.artist_renamer = mock_renamer

        # Should not raise, just log the error
        await processor._apply_artist_renames([sample_track])


class TestMaterializeCachedTracks:
    """Tests for _materialize_cached_tracks method."""

    @pytest.mark.asyncio
    async def test_returns_validated_cached_tracks(
        self,
        processor: TrackProcessor,
        sample_track: TrackDict,
    ) -> None:
        """Test returns validated cached tracks when cache hits."""
        # Mock cache_manager to return cached tracks
        processor.cache_manager = AsyncMock()
        processor.cache_manager.get_cached_tracks = AsyncMock(return_value=[sample_track])

        result = await processor._materialize_cached_tracks("cache_key", "Test Artist")
        assert result is not None
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_returns_none_when_cache_miss(
        self,
        processor: TrackProcessor,
    ) -> None:
        """Test returns None when cache misses."""
        # Mock cache_manager to return None
        processor.cache_manager = AsyncMock()
        processor.cache_manager.get_cached_tracks = AsyncMock(return_value=None)

        result = await processor._materialize_cached_tracks("cache_key", "Test Artist")
        assert result is None


class TestTryFetchTestTracks:
    """Tests for _try_fetch_test_tracks method."""

    @pytest.mark.asyncio
    async def test_returns_none_when_artist_specified(self, processor: TrackProcessor) -> None:
        """Test returns None when artist filter is specified."""
        result = await processor._try_fetch_test_tracks(False, False, "Some Artist")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_ignore_test_filter(self, processor: TrackProcessor) -> None:
        """Test returns None when ignore_test_filter is True."""
        result = await processor._try_fetch_test_tracks(False, True, None)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_no_test_artists(self, processor: TrackProcessor) -> None:
        """Test returns None when no test artists configured."""
        processor.config.development.test_artists = []
        result = await processor._try_fetch_test_tracks(False, False, None)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_empty_when_test_artists_configured_but_no_tracks(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test returns empty list when test artists configured but no tracks found."""
        processor.config.development.test_artists = ["Nonexistent Artist"]
        # AppleScript returns empty for nonexistent artist
        mock_ap_client.run_script.return_value = ""

        result = await processor._try_fetch_test_tracks(False, False, None)
        # Should return empty list (not None) because test_artists is configured
        assert result == []


class TestTryFetchSnapshotTracks:
    """Tests for _try_fetch_snapshot_tracks method."""

    @pytest.mark.asyncio
    async def test_returns_none_when_snapshot_disabled(self, processor: TrackProcessor) -> None:
        """Test returns None when use_snapshot is False."""
        result = await processor._try_fetch_snapshot_tracks("cache_key", False, False)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_force_refresh(self, processor: TrackProcessor) -> None:
        """Test returns None when force_refresh is True."""
        result = await processor._try_fetch_snapshot_tracks("cache_key", True, True)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_tracks_from_snapshot(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        mock_cache_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test returns tracks from snapshot when available."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = [sample_track]

        result = await processor._try_fetch_snapshot_tracks("cache_key", True, False)

        assert result is not None
        assert len(result) == 1
        mock_cache_service.set_async.assert_called_once()


class TestLoadTracksFromSnapshot:
    """Tests for _load_tracks_from_snapshot method."""

    @pytest.mark.asyncio
    async def test_returns_none_when_no_snapshot_service(self, processor: TrackProcessor) -> None:
        """Test returns None when snapshot_service is None."""
        processor.snapshot_service = None
        result = await processor._load_tracks_from_snapshot()
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_snapshot_missing(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
    ) -> None:
        """Test returns None when snapshot is not on disk."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = None

        result = await processor._load_tracks_from_snapshot()
        assert result is None

    @pytest.mark.asyncio
    async def test_snapshot_in_another_format_is_not_refreshed(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """A snapshot keyed by old ids must not be merged with a delta and saved again under the current format."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = [sample_track]
        mock_snapshot_service.is_snapshot_valid.return_value = False
        mock_snapshot_service.is_delta_enabled.return_value = True
        mock_snapshot_service.get_snapshot_metadata.return_value = MagicMock(version="1.0")

        with patch.object(processor, "_refresh_snapshot_from_delta", AsyncMock()) as refresh:
            assert await processor._load_tracks_from_snapshot() is None

        refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_tracks_when_snapshot_valid(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test returns tracks when snapshot is valid."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = [sample_track]
        mock_snapshot_service.is_snapshot_valid.return_value = True

        result = await processor._load_tracks_from_snapshot()
        assert result is not None
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_returns_none_when_snapshot_invalid_and_delta_disabled(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test returns None when snapshot invalid and delta disabled."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = [sample_track]
        mock_snapshot_service.is_snapshot_valid.return_value = False
        mock_snapshot_service.is_delta_enabled.return_value = False

        result = await processor._load_tracks_from_snapshot()
        assert result is None

    @pytest.mark.asyncio
    async def test_attempts_delta_refresh_when_enabled(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test attempts delta refresh when delta is enabled."""
        processor.snapshot_service = mock_snapshot_service
        mock_snapshot_service.load_snapshot.return_value = [sample_track]
        mock_snapshot_service.is_snapshot_valid.return_value = False
        mock_snapshot_service.is_delta_enabled.return_value = True
        mock_snapshot_service.get_snapshot_metadata.return_value = None
        mock_snapshot_service.load_delta.return_value = None

        result = await processor._load_tracks_from_snapshot()
        # Should return None because min_date cannot be determined
        assert result is None


class TestRefreshSnapshotFromDelta:
    """Tests for _refresh_snapshot_from_delta method."""

    @pytest.mark.asyncio
    async def test_returns_none_when_no_min_date(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test returns None when min_date cannot be determined."""
        mock_snapshot_service.get_snapshot_metadata.return_value = None
        mock_snapshot_service.load_delta.return_value = None

        result = await processor._refresh_snapshot_from_delta(
            [sample_track],
            cast("LibrarySnapshotServiceProtocol", cast(object, mock_snapshot_service)),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_delta_fetch_empty(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        mock_ap_client: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test returns None when delta fetch returns no tracks."""
        metadata = MagicMock()
        metadata.last_full_scan = datetime.now(UTC).replace(tzinfo=None)
        mock_snapshot_service.get_snapshot_metadata.return_value = metadata
        mock_snapshot_service.load_delta.return_value = None
        mock_ap_client.run_script.return_value = ""  # Empty result

        result = await processor._refresh_snapshot_from_delta(
            [sample_track],
            cast("LibrarySnapshotServiceProtocol", cast(object, mock_snapshot_service)),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_merges_tracks_when_delta_available(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        mock_ap_client: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test merges tracks when delta is available."""
        metadata = MagicMock()
        metadata.last_full_scan = datetime.now(UTC).replace(tzinfo=None)
        mock_snapshot_service.get_snapshot_metadata.return_value = metadata
        mock_snapshot_service.load_delta.return_value = None

        # Return a new track from the delta fetch (7 fields: ID|NAME|ARTIST|ALBUM_ARTIST|ALBUM|GENRE|DATE_ADDED)
        mock_ap_client.run_script.return_value = "456\x1eNew Track\x1eArtist\x1eArtist\x1eAlbum\x1eRock\x1e2021-01-01\x1d"

        result = await processor._refresh_snapshot_from_delta(
            [sample_track],
            cast("LibrarySnapshotServiceProtocol", cast(object, mock_snapshot_service)),
        )
        assert result is not None
        assert len(result) == 2  # Original + delta

    @pytest.mark.asyncio
    async def test_uses_max_date_from_delta_cache(
        self,
        processor: TrackProcessor,
        mock_snapshot_service: AsyncMock,
        mock_ap_client: AsyncMock,
        sample_track: TrackDict,
    ) -> None:
        """Test uses max date when delta cache has last_run."""
        # Set up metadata with earlier date
        metadata = MagicMock()
        metadata.last_full_scan = datetime(2021, 1, 1, tzinfo=UTC)
        mock_snapshot_service.get_snapshot_metadata.return_value = metadata

        # Set up delta cache with more recent last_run
        delta_cache = MagicMock()
        delta_cache.last_run = datetime(2021, 6, 1, tzinfo=UTC)
        mock_snapshot_service.load_delta.return_value = delta_cache

        # Return a new track from the delta fetch
        mock_ap_client.run_script.return_value = "456\x1eNew Track\x1eArtist\x1eArtist\x1eAlbum\x1eRock\x1e2021-01-01\x1d"

        result = await processor._refresh_snapshot_from_delta(
            [sample_track],
            cast("LibrarySnapshotServiceProtocol", cast(object, mock_snapshot_service)),
        )
        assert result is not None
        assert len(result) == 2  # Original + delta


class TestUpdateSnapshot:
    """Tests for _update_snapshot method."""

    @pytest.mark.asyncio
    async def test_delegates_to_cache_manager(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test delegates to cache_manager.update_snapshot."""
        processor.cache_manager = AsyncMock()
        processor.cache_manager.update_snapshot = AsyncMock()

        await processor._update_snapshot([sample_track], ["123"], full_scan=True)

        processor.cache_manager.update_snapshot.assert_called_once()


@pytest.mark.asyncio
async def test_full_scans_serialize_before_reading_metadata(processor: TrackProcessor) -> None:
    """A later request cannot overtake a full scan whose output will be persisted."""
    started: list[int] = []
    first_read = asyncio.Event()
    finish_first = asyncio.Event()
    second_requested = asyncio.Event()

    async def read_tracks(batch_size: int, **_options: object) -> list[TrackDict]:
        """Hold the first request at the real read-and-persist seam."""
        started.append(batch_size)
        if batch_size == 1:
            first_read.set()
            await finish_first.wait()
        return []

    async def request_second() -> list[TrackDict]:
        """Signal that the competing full scan has reached the same entry point."""
        second_requested.set()
        return await processor.fetch_tracks_in_batches(batch_size=2)

    with patch.object(processor.batch_fetcher, "fetch_all_tracks", AsyncMock(side_effect=read_tracks)):
        first = asyncio.create_task(processor.fetch_tracks_in_batches(batch_size=1))
        await asyncio.wait_for(first_read.wait(), timeout=3)
        second = asyncio.create_task(request_second())
        try:
            await asyncio.wait_for(second_requested.wait(), timeout=3)
            assert started == [1]
        finally:
            finish_first.set()
            await asyncio.gather(first, second)
    assert started == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    ["A1\x1e/Music/a.mp3\x1dA1\x1e/Music/b.mp3", "A1\x1eMusic/a.mp3", "ERROR:FILE_TRACKS_CHANGED_DURING_READ\n", "A1\x1e/Music/a\x1e.mp3"],
)
async def test_invalid_file_locations_are_unavailable(processor: TrackProcessor, mock_ap_client: AsyncMock, output: str) -> None:
    """An invalid projection must not publish a location for the wrong persistent ID."""
    mock_ap_client.run_script.return_value = output

    assert await processor._fetch_file_track_locations() is None


def test_location_projection_preserves_literal_escapes_and_delimiters() -> None:
    """Decode reserved characters without altering literal percent sequences in the path."""
    output = "A1\x1e/Music/a%251D%1D%1E.mp3 \n"

    assert parse_track_locations(output) == {"A1": "/Music/a%1D\x1d\x1e.mp3 "}


@pytest.mark.parametrize("bulk_read", [True, False], ids=["bulk", "pages"])
@pytest.mark.parametrize("missed_payload", ["", None], ids=["no-local-files", "unavailable-projection"])
@pytest.mark.asyncio
async def test_full_scan_invalidates_a_moved_file_before_saving_snapshot(
    config: AppConfig,
    logger: logging.Logger,
    mock_ap_client: AsyncMock,
    mock_snapshot_service: AsyncMock,
    *,
    bulk_read: bool,
    missed_payload: str | None,
) -> None:
    """Seed the first location, retain it through missed reads, and emit only for a changed location."""
    cache = CacheOrchestrator(config, logger)
    processor = TrackProcessor(
        ap_client=cast("AppleScriptClientProtocol", cast(object, mock_ap_client)),
        cache_service=cache,
        library_snapshot_service=mock_snapshot_service,
        console_logger=logger,
        error_logger=logger,
        config=config,
        analytics=Analytics(config, LoggerContainer(logger, logger, logger)),
    )
    track_row = "00000000000000A1\x1eSong\x1eArtist\x1eAlbum Artist\x1eAlbum\x1e\x1e\x1e\x1epurchased\x1e\x1e\x1e"
    [track] = parse_tracks(track_row, logger)
    seen_events: list[CacheEvent] = []
    cache.api_service.event_manager.register_event_handler(CacheEventType.FINGERPRINT_CHANGED, seen_events.append)
    mock_ap_client.fetch_all_track_ids.return_value = [track.id]
    mock_ap_client.fetch_all_track_states.return_value = {track.id: TrackState("", "purchased")}
    old_location = "/Music/Song.mp3"
    new_location = "/Music/Song.mp3 "
    location_rows = iter(
        (
            f"{track.id}\x1e{old_location}\n",
            missed_payload,
            f"{track.id}\x1e{new_location}\n",
            f"{track.id}\x1e{new_location}\n",
        )
    )

    def music_response(script_name: str, *, timeout: float) -> str | None:
        """Return independent payloads for metadata and the file location projection."""
        assert timeout > 0
        if script_name == FETCH_TRACK_LOCATIONS:
            return next(location_rows)
        assert script_name == FETCH_TRACKS
        return track_row if bulk_read else None

    mock_ap_client.run_script.side_effect = music_response
    cache.set("tracks_Artist", [track])
    cache.set("tracks_Album Artist", [track])
    cache.set("tracks_Other", [track])

    async def persist_metadata(metadata: LibraryCacheMetadata) -> None:
        """Make the next scan read the metadata this scan saved."""
        mock_snapshot_service.get_snapshot_metadata.return_value = metadata

    async def fetch_and_save() -> None:
        """Run the real batch orchestration with one Music.app result."""
        with patch.object(processor.batch_fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[track])) as fetch_pages:
            await processor.fetch_tracks_in_batches(skip_snapshot_check=True)
        assert fetch_pages.await_count == (0 if bulk_read else 1)

    mock_snapshot_service.update_snapshot_metadata.side_effect = persist_metadata
    await fetch_and_save()
    expected_fingerprints = {track.id: FingerprintGenerator().generate_track_fingerprint({"persistent_id": track.id, "location": old_location})}
    await processor.cache_manager.update_snapshot([track])
    assert mock_snapshot_service.get_snapshot_metadata.return_value.track_fingerprints == expected_fingerprints
    await fetch_and_save()
    assert mock_snapshot_service.get_snapshot_metadata.return_value.track_fingerprints == expected_fingerprints
    assert [event.track_id for event in seen_events] == [track.id]
    assert await cache.get_async("tracks_Artist") is None
    assert await cache.get_async("tracks_Album Artist") is None
    seen_events.clear()
    cache.set("tracks_Artist", [track])
    cache.set("tracks_Album Artist", [track])

    async def save_after_invalidation(_tracks: list[TrackDict]) -> str:
        """Check that consumers have handled the event before storage starts."""
        assert [event.track_id for event in seen_events] == [track.id]
        assert seen_events[0].fingerprint == FingerprintGenerator().generate_track_fingerprint({"persistent_id": track.id, "location": new_location})
        assert await cache.get_async("tracks_Artist") is None
        assert await cache.get_async("tracks_Album Artist") is None
        return "snapshot-hash"

    mock_snapshot_service.save_snapshot.side_effect = save_after_invalidation
    await fetch_and_save()
    await fetch_and_save()
    assert await cache.get_async("tracks_Other") == [track]
    assert await cache.get_async("tracks_all") == [track]


class TestValidateTracksSecurity:
    """Tests for _validate_tracks_security method."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("duration_fields", "expected_duration"),
        [(["219467"], 219467), ([], None), ([""], None), (["0"], None), (["-1000"], None), (["4:32"], None)],
    )
    async def test_fetch_by_ids_retains_duration(
        self, processor: TrackProcessor, mock_ap_client: AsyncMock, duration_fields: list[str], expected_duration: int | None
    ) -> None:
        """Keep valid timing through validation and accept rows from legacy or incomplete exports."""
        track_id = "00000000000000A1"
        fields = [track_id, "Song", "Artist", "Artist", "Album", "Rock", "2026-01-23", "", "purchased", "2024", "2023"]
        mock_ap_client.run_script.return_value = "\x1e".join([*fields, *duration_fields])

        (track,) = await processor.fetch_tracks_by_ids([track_id])

        assert track.id == track_id
        assert track.year == "2024"
        assert track.release_year == "2023"
        assert track.duration_ms == expected_duration
        assert TrackDict.model_validate_json(track.model_dump_json()).duration_ms == expected_duration

    def test_filters_invalid_tracks(self, processor: TrackProcessor) -> None:
        """Test filters out tracks that fail security validation."""
        mock_validator = MagicMock()
        error_message = "Invalid track"

        def validate_side_effect(track_dict: dict[str, Any]) -> dict[str, Any]:
            """Validate track and raise error for bad tracks."""
            if track_dict.get("id") == "bad_track":
                raise SecurityValidationError(error_message)
            return track_dict

        mock_validator.validate_track_data = MagicMock(side_effect=validate_side_effect)
        processor.security_validator = mock_validator

        tracks = [
            TrackDict(id="good_track", name="Good", artist="Artist", album="Album", genre="Rock", year="2020"),
            TrackDict(id="bad_track", name="Bad", artist="Artist", album="Album", genre="Rock", year="2020"),
        ]

        result = processor._validate_tracks_security(tracks)
        assert len(result) == 1
        assert result[0].id == "good_track"


class TestFetchTracksFromApplescript:
    """Tests for _fetch_tracks_from_applescript error handling."""

    @pytest.mark.asyncio
    async def test_handles_error_prefix(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test handles ERROR: prefix in output."""
        mock_ap_client.run_script.return_value = "ERROR: Something went wrong"

        result = await processor._fetch_tracks_from_applescript()
        assert result == []

    @pytest.mark.asyncio
    async def test_handles_no_tracks_found(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test handles NO_TRACKS_FOUND output."""
        mock_ap_client.run_script.return_value = "NO_TRACKS_FOUND"

        result = await processor._fetch_tracks_from_applescript()
        assert result == []

    @pytest.mark.asyncio
    async def test_handles_exception(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test handles exceptions from AppleScript execution."""
        mock_ap_client.run_script.side_effect = OSError("Script failed")

        result = await processor._fetch_tracks_from_applescript()
        assert result == []


class TestFetchTracksByIds:
    """Tests for fetch_tracks_by_ids method."""

    @pytest.mark.asyncio
    async def test_returns_empty_for_empty_ids(self, processor: TrackProcessor) -> None:
        """Test returns empty list for empty track IDs."""
        result = await processor.fetch_tracks_by_ids([])
        assert result == []

    @pytest.mark.asyncio
    async def test_fetches_tracks_by_ids(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test fetches tracks by IDs."""
        mock_ap_client.run_script.return_value = "123\x1eTrack\x1eArtist\x1eArtist\x1eAlbum\x1eRock\x1e2020-01-01\x1d"

        result = await processor.fetch_tracks_by_ids(["123"])
        assert len(result) == 1
        assert result[0].id == "123"

    @pytest.mark.asyncio
    async def test_handles_empty_batch_response(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test handles empty response for batch."""
        mock_ap_client.run_script.return_value = ""

        result = await processor.fetch_tracks_by_ids(["123", "456"])
        assert result == []

    @pytest.mark.asyncio
    async def test_processes_batches(self, processor: TrackProcessor, mock_ap_client: AsyncMock) -> None:
        """Test processes tracks in batches."""
        processor.config.batch_processing.ids_batch_size = 2
        mock_ap_client.run_script.return_value = "1\x1eT\x1eA\x1eA\x1eAl\x1eR\x1e2020-01-01\x1d"

        await processor.fetch_tracks_by_ids(["1", "2", "3", "4"])
        # Should make 2 calls (batch size 2, 4 tracks)
        assert mock_ap_client.run_script.call_count == 2


class TestFetchTracksAsync:
    """Tests for fetch_tracks_async method."""

    @pytest.mark.asyncio
    async def test_returns_dry_run_test_tracks(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test returns dry_run_test_tracks when provided."""
        result = await processor.fetch_tracks_async(dry_run_test_tracks=[sample_track])
        assert len(result) == 1
        assert result[0] == sample_track

    @pytest.mark.parametrize("artist", [None, ""])
    @pytest.mark.asyncio
    async def test_updates_snapshot_on_fetch(
        self,
        processor: TrackProcessor,
        mock_ap_client: AsyncMock,
        mock_cache_service: AsyncMock,
        mock_snapshot_service: AsyncMock,
        artist: str | None,
    ) -> None:
        """An unfiltered request recovers from an unverified full read before stamping its snapshot."""
        rows = "123\x1eTrack\x1eArtist\x1eArtist\x1eAlbum\x1eRock\x1e\x1e\x1epurchased\x1e2020\x1e\x1e"
        mock_ap_client.run_script.side_effect = [rows.replace("2020", "2022"), rows, "ERROR:OFFSET_OUT_OF_BOUNDS", None]
        mock_ap_client.fetch_all_track_states.return_value = {"123": TrackState("2020", "purchased")}
        mock_ap_client.fetch_all_track_ids.return_value = ["123"]
        processor.snapshot_service = cast("LibrarySnapshotServiceProtocol", cast(object, mock_snapshot_service))
        scan_start = datetime(2026, 12, 13, 1, tzinfo=UTC)
        mock_snapshot_service.get_library_mtime.return_value = scan_start
        read_order = MagicMock()
        read_order.attach_mock(mock_snapshot_service.get_library_mtime, "get_library_mtime")
        read_order.attach_mock(mock_ap_client.run_script, "run_script")

        with (
            patch.object(processor.cache_manager, "can_use_snapshot", return_value=True),
            patch.object(processor.cache_manager, "update_snapshot", new_callable=AsyncMock) as mock_update,
        ):
            result = await processor.fetch_tracks_async(artist)

        assert [(track.id, track.year) for track in result] == [("123", "2020")]
        mock_ap_client.fetch_all_track_states.assert_awaited_once()
        assert mock_ap_client.run_script.await_count >= 3
        assert read_order.mock_calls[0] == call.get_library_mtime()
        assert mock_update.await_args is not None
        assert mock_update.await_args.kwargs["full_scan"] is True
        assert mock_update.await_args.kwargs["library_mtime_override"] == scan_start
        mock_cache_service.set_async.assert_awaited_once_with("tracks_all", result)

    @pytest.mark.asyncio
    async def test_caches_fetched_tracks(
        self,
        processor: TrackProcessor,
        mock_ap_client: AsyncMock,
        mock_cache_service: AsyncMock,
    ) -> None:
        """Test caches tracks after fetching."""
        mock_ap_client.run_script.return_value = "123\x1eTrack\x1eArtist\x1eArtist\x1eAlbum\x1eRock\x1e2020-01-01\x1d"

        result = await processor.fetch_tracks_async(artist="Artist")

        assert len(result) == 1
        mock_cache_service.set_async.assert_called_once()

    @pytest.mark.asyncio
    async def test_logs_warning_when_no_tracks_fetched(
        self,
        processor: TrackProcessor,
        mock_ap_client: AsyncMock,
        mock_cache_service: AsyncMock,
    ) -> None:
        """Report an empty scan without caching a failed read."""
        mock_ap_client.run_script.return_value = ""

        with patch.object(processor.console_logger, "warning") as mock_warning:
            result = await processor.fetch_tracks_async()

            assert result == []
            mock_warning.assert_any_call("No tracks fetched for key: %s. This may indicate an empty library or an upstream issue.", "tracks_all")
            mock_cache_service.set_async.assert_not_awaited()


class TestUpdateArtistAsync:
    """Tests for update_artist_async method."""

    @pytest.mark.asyncio
    async def test_delegates_to_update_executor(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test delegates to update_executor.update_artist_async."""
        processor.update_executor = AsyncMock()
        processor.update_executor.update_artist_async = AsyncMock(return_value=True)

        result = await processor.update_artist_async(
            track=sample_track,
            new_artist_name="New Artist",
            original_artist="Old Artist",
            update_album_artist=True,
        )

        assert result is True
        processor.update_executor.update_artist_async.assert_called_once_with(
            track=sample_track,
            new_artist_name="New Artist",
            original_artist="Old Artist",
            update_album_artist=True,
        )

    @pytest.mark.asyncio
    async def test_returns_false_on_failure(self, processor: TrackProcessor, sample_track: TrackDict) -> None:
        """Test returns False when update fails."""
        processor.update_executor = AsyncMock()
        processor.update_executor.update_artist_async = AsyncMock(return_value=False)

        result = await processor.update_artist_async(
            track=sample_track,
            new_artist_name="New Artist",
        )

        assert result is False


def test_missed_tracks_are_read_parsed_for_the_fetcher_to_validate(processor: TrackProcessor) -> None:
    """The batch fetcher validates missed tracks itself, so it must get them before validation."""
    assert processor.batch_fetcher._missed_track_fetcher == processor._fetch_parsed_tracks_by_ids


@pytest.mark.parametrize(("missed_tracks_read", "full_scan"), [(True, True), (False, False)], ids=["whole-library", "tracks-missing"])
@pytest.mark.asyncio
async def test_batch_fetch_counts_as_a_full_scan_only_when_whole(
    processor: TrackProcessor, sample_track: TrackDict, *, missed_tracks_read: bool, full_scan: bool
) -> None:
    """Only a read of every listed track may stamp the scan times; a partial one would push the next full scan back a week."""
    missed = TrackDict(id="00000000000000B2", name="Tail", artist="A", album="B")
    fetcher = processor.batch_fetcher
    with (
        patch.object(processor.cache_manager, "update_snapshot", AsyncMock()) as update,
        patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[sample_track])),
        patch.object(fetcher, "_can_use_snapshot", return_value=True),
        patch.object(fetcher.ap_client, "fetch_all_track_ids", AsyncMock(return_value=[str(sample_track.id), str(missed.id)]), create=True),
        patch.object(fetcher, "_missed_track_fetcher", AsyncMock(return_value=[missed] if missed_tracks_read else [])),
    ):
        await processor.fetch_tracks_in_batches(1000, skip_snapshot_check=True)

    assert update.call_args.kwargs["full_scan"] is full_scan
