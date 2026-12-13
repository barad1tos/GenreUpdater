"""Tests for BatchTrackFetcher analytics integration."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, call as expected_call, patch

import pytest

if TYPE_CHECKING:
    from core.models.protocols import CacheServiceProtocol
    from core.models.types import AppleScriptClientProtocol

from core.models.track_models import AppConfig, TrackDict
from core.tracks.batch_fetcher import BatchTrackFetcher, matches_track_index
from core.tracks.track_delta import TrackState
from metrics.analytics import Analytics, LoggerContainer
from tests.factories import create_test_app_config


@pytest.fixture
def mock_ap_client() -> MagicMock:
    """Create mock AppleScript client."""
    client = MagicMock()
    client.run_script = AsyncMock(return_value=None)
    client.fetch_all_track_ids = AsyncMock(return_value=[])
    client.fetch_all_track_states = AsyncMock(return_value={})
    return client


@pytest.fixture
def mock_cache_service() -> MagicMock:
    """Create mock cache service."""
    service = MagicMock()
    service.set_async = AsyncMock()
    return service


@pytest.fixture
def loggers() -> tuple[logging.Logger, logging.Logger]:
    """Create mock loggers."""
    console = MagicMock(spec=logging.Logger)
    error = MagicMock(spec=logging.Logger)
    return console, error


@pytest.fixture
def analytics_loggers() -> LoggerContainer:
    """Create LoggerContainer for Analytics."""
    return LoggerContainer(
        MagicMock(spec=logging.Logger),
        MagicMock(spec=logging.Logger),
        MagicMock(spec=logging.Logger),
    )


@pytest.fixture
def analytics(analytics_loggers: LoggerContainer) -> Analytics:
    """Create Analytics instance."""
    return Analytics(create_test_app_config(), analytics_loggers)


@pytest.fixture
def config() -> AppConfig:
    """Create test config."""
    return create_test_app_config()


def create_batch_fetcher(
    ap_client: MagicMock,
    cache_service: MagicMock,
    loggers: tuple[logging.Logger, logging.Logger],
    config: AppConfig,
    analytics: Analytics | None = None,
    *,
    missed_track_fetcher: AsyncMock | None = None,
) -> BatchTrackFetcher:
    """Factory to create BatchTrackFetcher with common dependencies."""
    console_logger, error_logger = loggers
    return BatchTrackFetcher(
        ap_client=cast("AppleScriptClientProtocol", cast(object, ap_client)),
        cache_service=cast("CacheServiceProtocol", cast(object, cache_service)),
        console_logger=console_logger,
        error_logger=error_logger,
        config=config,
        track_validator=lambda x: x,
        artist_processor=AsyncMock(),
        snapshot_loader=AsyncMock(return_value=None),
        snapshot_persister=AsyncMock(),
        can_use_snapshot=lambda x: False,
        missed_track_fetcher=missed_track_fetcher or AsyncMock(return_value=[]),
        analytics=analytics,
    )


class TestBatchFetcherInit:
    """Tests for BatchTrackFetcher initialization."""

    def test_init_without_analytics(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should initialize without analytics parameter."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)
        assert fetcher.analytics is None

    def test_init_with_analytics(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        analytics: Analytics,
    ) -> None:
        """Should initialize with analytics parameter."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, analytics=analytics)
        assert fetcher.analytics is analytics


def test_full_scan_matches_canonical_track_states() -> None:
    """The wire forms of an unset year and the prerelease enum match the normalized index."""
    track = TrackDict(id="A1", name="Track", artist="Artist", album="Album", year="0", track_status="«constant ****kPrR»")

    assert matches_track_index([track], {track.id: TrackState("", "prerelease")})


class TestCompleteLibraryRead:
    """Accept a checked bulk response before processing it in batches."""

    @pytest.fixture
    def bulk_fetcher(
        self, mock_ap_client: MagicMock, mock_cache_service: MagicMock, loggers: tuple[logging.Logger, logging.Logger], config: AppConfig
    ) -> BatchTrackFetcher:
        """Provide three rows with a matching index and a usable snapshot."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)
        fetcher._can_use_snapshot = MagicMock(return_value=True)
        mock_ap_client.run_script.return_value = self.rows()
        mock_ap_client.fetch_all_track_states.return_value = {
            "A1": TrackState("2020", "purchased"),
            "A2": TrackState("2020", "prerelease"),
            "A3": TrackState("2020", "purchased"),
        }
        return fetcher

    @staticmethod
    def rows(ids: tuple[str, ...] = ("A1", "A2", "A3"), *, middle_year: str = "2020", middle_status: str = "prerelease") -> str:
        """Serialize the requested order using the full AppleScript format."""
        return "\x1d".join(
            "\x1e".join(
                (
                    track_id,
                    "Song",
                    "Artist",
                    "",
                    "Album",
                    "Rock",
                    "",
                    "",
                    middle_status if track_id == "A2" else "purchased",
                    middle_year if track_id == "A2" else "2020",
                    "",
                    "",
                )
            )
            for track_id in ids
        )

    @pytest.mark.asyncio
    async def test_verified_bulk_read_uses_one_metadata_call_and_processes_chunks(
        self, bulk_fetcher: BatchTrackFetcher, mock_ap_client: MagicMock
    ) -> None:
        """A verified scan preserves the prerelease and saves exactly one full snapshot."""
        fetcher = bulk_fetcher
        fetcher.config.applescript_timeouts.default = 5
        fetcher.config.applescript_timeouts.full_library_fetch = 60
        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock()) as fallback:
            tracks = await fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        assert [track.id for track in tracks] == ["A1", "A2", "A3"]
        assert tracks[1].track_status == "prerelease"
        artist_processor = fetcher._artist_processor
        snapshot_persister = fetcher._snapshot_persister
        assert isinstance(artist_processor, AsyncMock)
        assert isinstance(snapshot_persister, AsyncMock)
        assert [len(call.args[0]) for call in artist_processor.await_args_list] == [2, 1]
        mock_ap_client.run_script.assert_awaited_once_with("fetch_tracks.applescript", timeout=fetcher.config.applescript_timeouts.full_library_fetch)
        assert mock_ap_client.fetch_all_track_states.await_args_list == [expected_call(timeout=60), expected_call(timeout=60)]
        snapshot_persister.assert_awaited_once_with(tracks, ["A1", "A2", "A3"], full_scan=True, library_mtime_override=None)
        fallback.assert_not_awaited()

    @pytest.mark.parametrize(
        "defect",
        [
            "missing",
            "duplicate",
            "order",
            "year",
            "status",
            "malformed",
            "missing-status",
            "index",
            "index-timeout",
            "timeout",
            "script-error",
            "empty",
        ],
    )
    @pytest.mark.asyncio
    async def test_unverified_bulk_read_falls_back_without_processing_candidate(
        self, bulk_fetcher: BatchTrackFetcher, mock_ap_client: MagicMock, defect: str
    ) -> None:
        """The page path owns processing and snapshot completeness when the bulk read cannot be verified."""
        fetcher = bulk_fetcher
        safe_track = TrackDict(id="B1", name="Recovered", artist="Artist", album="Album")
        mock_ap_client.fetch_all_track_ids.return_value = [safe_track.id]
        if defect == "index":
            mock_ap_client.fetch_all_track_states.return_value = {}
        elif defect == "index-timeout":
            mock_ap_client.fetch_all_track_states.side_effect = TimeoutError("Music.app index not responding")
        elif defect == "missing-status":
            mock_ap_client.fetch_all_track_states.return_value["A2"] = TrackState("2020")
        elif defect == "timeout":
            mock_ap_client.run_script.side_effect = TimeoutError("Music.app not responding")
        else:
            mock_ap_client.run_script.return_value = {
                "missing": self.rows(("A1", "A3")),
                "duplicate": self.rows(("A1", "A2", "A2")),
                "order": self.rows(("A2", "A1", "A3")),
                "year": self.rows(middle_year="2021"),
                "status": self.rows(middle_status="subscription"),
                "malformed": self.rows().removesuffix("\x1e"),
                "script-error": "ERROR:LIBRARY_CHANGED_DURING_READ\n",
                "empty": "NO_TRACKS_FOUND\n",
            }[defect]
        with (
            patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[safe_track])) as fallback,
            patch.object(fetcher, "_fetch_missed_tracks", AsyncMock(return_value=([], False))) as recover,
        ):
            assert await fetcher.fetch_all_tracks(2, skip_snapshot_check=True) == [safe_track]

        mock_ap_client.run_script.assert_awaited_once()
        fallback.assert_awaited_once_with(2)
        recover.assert_awaited_once_with([safe_track], [safe_track.id])
        artist_processor = fetcher._artist_processor
        snapshot_persister = fetcher._snapshot_persister
        assert isinstance(artist_processor, AsyncMock)
        assert isinstance(snapshot_persister, AsyncMock)
        artist_processor.assert_not_awaited()
        snapshot_persister.assert_awaited_once_with([safe_track], ["B1"], full_scan=False, library_mtime_override=None)

    @pytest.mark.asyncio
    async def test_cancelled_bulk_read_stops_without_fallback(self, bulk_fetcher: BatchTrackFetcher, mock_ap_client: MagicMock) -> None:
        """Cancellation must not trigger a second library read or persist a snapshot."""
        fetcher = bulk_fetcher
        mock_ap_client.run_script.side_effect = asyncio.CancelledError()
        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[])) as fallback, pytest.raises(asyncio.CancelledError):
            await fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        fallback.assert_not_awaited()
        snapshot_persister = fetcher._snapshot_persister
        assert isinstance(snapshot_persister, AsyncMock)
        snapshot_persister.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_processing_failure_does_not_retry(self, bulk_fetcher: BatchTrackFetcher) -> None:
        """A failure during processing must not repeat the actions from the first batch."""
        processor = bulk_fetcher._artist_processor
        persister = bulk_fetcher._snapshot_persister
        assert isinstance(processor, AsyncMock)
        assert isinstance(persister, AsyncMock)
        processor.side_effect = [None, OSError("Second batch failed")]

        with patch.object(bulk_fetcher, "_fetch_tracks_in_batches", AsyncMock()) as fallback, pytest.raises(OSError, match="Second batch failed"):
            await bulk_fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        assert [len(call.args[0]) for call in processor.await_args_list] == [2, 1]
        fallback.assert_not_awaited()
        persister.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_verified_bulk_read_keeps_rejected_ids_without_rereading_them(self, bulk_fetcher: BatchTrackFetcher) -> None:
        """Rejecting a row after verification does not make the scan incomplete."""
        fetcher = bulk_fetcher
        fetcher._track_validator = lambda rows: [row for row in rows if row.id != "A2"]
        with patch.object(fetcher, "_fetch_missed_tracks", AsyncMock()) as recover:
            tracks = await fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        assert [track.id for track in tracks] == ["A1", "A3"]
        assert fetcher.rejected_ids == {"A2"}
        snapshot_persister = fetcher._snapshot_persister
        assert isinstance(snapshot_persister, AsyncMock)
        snapshot_persister.assert_awaited_once_with(tracks, ["A1", "A3"], full_scan=True, library_mtime_override=None)
        recover.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_library_changes_during_processing_retry_with_pages(self, bulk_fetcher: BatchTrackFetcher, mock_ap_client: MagicMock) -> None:
        """Recheck before saving and use fresh paged results if the index changed during processing."""
        fetcher = bulk_fetcher
        initial_index = mock_ap_client.fetch_all_track_states.return_value
        current_index = {**initial_index, "A2": TrackState("2020", "subscription")}
        mock_ap_client.fetch_all_track_ids.return_value = list(current_index)
        fetcher._track_validator = lambda rows: [row for row in rows if row.track_status != "prerelease"]
        processor = fetcher._artist_processor
        assert isinstance(processor, AsyncMock)

        def change_library(_tracks: list[TrackDict]) -> None:
            """Publish the newer track state while the initial rows are processed."""
            mock_ap_client.fetch_all_track_states.return_value = current_index

        processor.side_effect = change_library
        fresh_tracks = [
            TrackDict(id=track_id, name="Song", artist="Artist", album="Album", track_status=state.status)
            for track_id, state in current_index.items()
        ]
        persister = fetcher._snapshot_persister
        assert isinstance(persister, AsyncMock)
        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=fresh_tracks)) as fallback:
            tracks = await fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        fallback.assert_awaited_once_with(2)
        assert tracks == fresh_tracks
        assert not fetcher.rejected_ids
        persister.assert_awaited_once_with(fresh_tracks, list(current_index), full_scan=True, library_mtime_override=None)


class TestMissedTracks:
    """Recover tracks missed by a failed batch or a change in the live library."""

    @pytest.mark.asyncio
    async def test_tracks_the_batches_missed_are_fetched_by_id(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        batched = TrackDict(id="00000000000000A1", name="Song", artist="A", album="B")
        missed = TrackDict(id="00000000000000B2", name="Tail", artist="A", album="B")
        mock_ap_client.fetch_all_track_ids = AsyncMock(return_value=[batched.id, missed.id])
        missed_fetcher = AsyncMock(return_value=[missed])
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, missed_track_fetcher=missed_fetcher)

        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[batched])):
            tracks = await fetcher.fetch_all_tracks(1000, skip_snapshot_check=True)

        assert [track.id for track in tracks] == [batched.id, missed.id]
        missed_fetcher.assert_awaited_once_with([missed.id])

    @pytest.mark.asyncio
    async def test_complete_batches_fetch_nothing_more(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        batched = TrackDict(id="00000000000000A1", name="Song", artist="A", album="B")
        mock_ap_client.fetch_all_track_ids = AsyncMock(return_value=[batched.id])
        missed_fetcher = AsyncMock(return_value=[])
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, missed_track_fetcher=missed_fetcher)

        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[batched])):
            tracks = await fetcher.fetch_all_tracks(1000, skip_snapshot_check=True)

        assert tracks == [batched]
        missed_fetcher.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_name", "second_name", "expected_name"),
        [("Original", "Updated", "Updated"), ("Original", "Rejected", None), ("Rejected", "Updated", "Updated")],
        ids=["updated", "latest-row-rejected", "valid-after-rejection"],
    )
    async def test_reconciles_pages_after_live_library_changes(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        *,
        first_name: str,
        second_name: str,
        expected_name: str | None,
    ) -> None:
        """Keep the latest live rows in index order and fetch a track skipped between pages."""
        missed = TrackDict(id="3", name="Missed", artist="Artist", album="Album")
        missed_fetcher = AsyncMock(return_value=[missed])
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, missed_track_fetcher=missed_fetcher)
        fetcher._track_validator = lambda candidates: [track for track in candidates if track.name != "Rejected"]
        mock_ap_client.fetch_all_track_ids = AsyncMock(return_value=["2", "1", missed.id])
        first_page = f"1\x1e{first_name}\x1eArtist\x1e\x1eAlbum\x1eRock\x1e2024-01-01\x1d2\x1eOther\x1eArtist\x1e\x1eAlbum\x1eRock\x1e2024-01-01"
        second_page = f"1\x1e{second_name}\x1eArtist\x1e\x1eAlbum\x1eRock\x1e2024-01-01\x1d4\x1eGone\x1eArtist\x1e\x1eAlbum\x1eRock\x1e2024-01-01"
        mock_ap_client.run_script = AsyncMock(side_effect=[None, first_page, second_page, "ERROR:OFFSET_OUT_OF_BOUNDS:offset=5:total=3"])

        tracks = await fetcher.fetch_all_tracks(2, skip_snapshot_check=True)

        expected = [("2", "Other"), ("3", "Missed")]
        if expected_name is not None:
            expected.insert(1, ("1", expected_name))
        assert [(track.id, track.name) for track in tracks] == expected
        assert fetcher.rejected_ids == ({"1"} if expected_name is None else set())
        missed_fetcher.assert_awaited_once_with([missed.id])
        mock_cache_service.set_async.assert_awaited_once_with("tracks_all", tracks)


class TestRejectedTracks:
    """A track the scripts return but validation rejects is read; re-reading it by id cannot change that."""

    @pytest.mark.asyncio
    async def test_rejected_tracks_count_as_read(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        kept = TrackDict(id="00000000000000A1", name="Song", artist="A", album="B")
        rejected = TrackDict(id="00000000000000C3", name="x" * 2000, artist="A", album="B")
        mock_ap_client.fetch_all_track_ids = AsyncMock(return_value=[kept.id, rejected.id])
        missed_fetcher = AsyncMock(return_value=[])
        persister = AsyncMock()
        console_logger, error_logger = loggers
        fetcher = BatchTrackFetcher(
            ap_client=cast("AppleScriptClientProtocol", cast(object, mock_ap_client)),
            cache_service=cast("CacheServiceProtocol", cast(object, mock_cache_service)),
            console_logger=console_logger,
            error_logger=error_logger,
            config=config,
            track_validator=lambda candidates: [track for track in candidates if track.id != rejected.id],
            artist_processor=AsyncMock(),
            snapshot_loader=AsyncMock(return_value=None),
            snapshot_persister=persister,
            can_use_snapshot=lambda _artist: True,
            missed_track_fetcher=missed_fetcher,
        )
        raw = f"{kept.id}\x1eSong\x1eA\x1eA\x1eB\x1d{rejected.id}\x1e{rejected.name}\x1eA\x1eA\x1eB"

        with patch("core.tracks.batch_fetcher.parse_tracks", return_value=[kept, rejected]):
            mock_ap_client.run_script = AsyncMock(side_effect=[None, raw, None])
            tracks = await fetcher.fetch_all_tracks(1000, skip_snapshot_check=True)

        assert tracks == [kept]
        assert fetcher.rejected_ids == {rejected.id}
        missed_fetcher.assert_not_awaited()
        persister.assert_awaited_once_with([kept], [kept.id], full_scan=True, library_mtime_override=None)


class TestRejectedMissedTracks:
    """A missed track read by id goes through the same validation as a batch, so its rejection is recorded too."""

    @pytest.mark.asyncio
    async def test_a_missed_track_validation_rejects_counts_as_read(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        kept = TrackDict(id="00000000000000A1", name="Song", artist="A", album="B")
        rejected = TrackDict(id="00000000000000C3", name="x" * 2000, artist="A", album="B")
        mock_ap_client.fetch_all_track_ids = AsyncMock(return_value=[kept.id, rejected.id])
        persister = AsyncMock()
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, missed_track_fetcher=AsyncMock(return_value=[rejected]))
        fetcher._track_validator = lambda candidates: [track for track in candidates if track.id != rejected.id]
        fetcher._snapshot_persister = persister
        fetcher._can_use_snapshot = lambda _artist: True

        with patch.object(fetcher, "_fetch_tracks_in_batches", AsyncMock(return_value=[kept])):
            tracks = await fetcher.fetch_all_tracks(1000, skip_snapshot_check=True)

        assert tracks == [kept]
        assert fetcher.rejected_ids == {rejected.id}
        persister.assert_awaited_once_with([kept], [kept.id], full_scan=True, library_mtime_override=None)


class TestFetchTracksInBatchesRouting:
    """Tests for _fetch_tracks_in_batches routing logic."""

    @pytest.mark.asyncio
    async def test_uses_analytics_method_when_analytics_available(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        analytics: Analytics,
    ) -> None:
        """Should use analytics batch mode when analytics is available."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, analytics=analytics)

        # Mock to return empty to stop loop
        mock_ap_client.run_script = AsyncMock(return_value=None)

        with patch.object(fetcher, "_fetch_tracks_in_batches_with_analytics", new_callable=AsyncMock) as mock_with_analytics:
            mock_with_analytics.return_value = []
            await fetcher._fetch_tracks_in_batches(100)
            mock_with_analytics.assert_called_once_with(100)

    @pytest.mark.asyncio
    async def test_uses_raw_method_when_no_analytics(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should use raw method when analytics is not available."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        with patch.object(fetcher, "_fetch_tracks_in_batches_raw", new_callable=AsyncMock) as mock_raw:
            mock_raw.return_value = []
            await fetcher._fetch_tracks_in_batches(100)
            mock_raw.assert_called_once_with(100)


class TestFetchTracksWithAnalytics:
    """Tests for batch fetching with analytics batch_mode."""

    @pytest.mark.asyncio
    async def test_uses_batch_mode_context(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        analytics: Analytics,
    ) -> None:
        """Should use analytics.batch_mode context manager."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, analytics=analytics)

        # Track suppress state changes
        suppress_states_during_run: list[bool] = []

        async def capture_suppress_state(*_args: Any, **_kwargs: Any) -> None:
            """Capture console logging suppression state during run_script call."""
            suppress_states_during_run.append(analytics._suppress_console_logging)

        mock_ap_client.run_script = AsyncMock(side_effect=capture_suppress_state)

        # Before: should be False
        assert analytics._suppress_console_logging is False

        await fetcher._fetch_tracks_in_batches_with_analytics(100)

        # After: should be False again
        assert analytics._suppress_console_logging is False

        # During run_script call, it should have been True
        if suppress_states_during_run:
            assert suppress_states_during_run[0] is True

    @pytest.mark.asyncio
    async def test_suppresses_console_logging_during_fetch(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        analytics: Analytics,
    ) -> None:
        """Should suppress console logging while fetching."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config, analytics=analytics)

        suppress_states: list[bool] = []

        async def capture_state(*_args: Any, **_kwargs: Any) -> None:
            """Capture console logging suppression state during execution."""
            suppress_states.append(analytics._suppress_console_logging)

        mock_ap_client.run_script = AsyncMock(side_effect=capture_state)
        await fetcher._fetch_tracks_in_batches_with_analytics(100)

        # During execution, suppression should have been True
        if suppress_states:
            assert all(suppress_states), "Console logging should be suppressed during batch fetch"


class TestAnalyticsGuard:
    """Tests for the analytics None guard in _fetch_tracks_in_batches_with_analytics."""

    @pytest.mark.asyncio
    async def test_raises_when_analytics_is_none(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Guard raises RuntimeError when analytics is None."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)
        assert fetcher.analytics is None

        with pytest.raises(RuntimeError, match="analytics must be initialized"):
            await fetcher._fetch_tracks_in_batches_with_analytics(100)


class TestFetchTracksRawFallback:
    """Tests for batch fetching without analytics (raw fallback)."""

    @pytest.mark.asyncio
    async def test_works_without_analytics(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should work correctly without analytics."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        mock_ap_client.run_script = AsyncMock(return_value=None)

        # Should not raise
        result = await fetcher._fetch_tracks_in_batches_raw(100)
        assert result == []

    @pytest.mark.asyncio
    async def test_uses_rich_console_status(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should use Rich Console status for progress display."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        mock_ap_client.run_script = AsyncMock(return_value=None)

        with patch("core.tracks.batch_fetcher.get_shared_console") as mock_get_console:
            mock_console = MagicMock()
            mock_status = MagicMock()
            mock_status.__enter__ = MagicMock(return_value=mock_status)
            mock_status.__exit__ = MagicMock(return_value=None)
            mock_console.status.return_value = mock_status
            mock_get_console.return_value = mock_console

            await fetcher._fetch_tracks_in_batches_raw(100)

            mock_console.status.assert_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", ["", "\n", "\r\n"])
    async def test_continues_past_filtered_page(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        suffix: str,
    ) -> None:
        """A filtered page advances to the next live positions until the offset reaches the end."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)
        mock_ap_client.run_script = AsyncMock(
            side_effect=[
                *[f"EMPTY_TRACK_PAGE{suffix}"] * 5,
                "501\x1eTrack\x1eArtist\x1e\x1eAlbum\x1eRock\x1e2024-01-01",
                "ERROR:OFFSET_OUT_OF_BOUNDS:offset=601:total=501",
            ],
        )

        tracks = await fetcher._fetch_tracks_in_batches_raw(100)

        assert [track.id for track in tracks] == ["501"]
        expected = [[str(offset), "100"] for offset in range(1, 602, 100)]
        assert [call.args[1][1:] for call in mock_ap_client.run_script.await_args_list] == expected


class TestProcessSingleBatch:
    """Tests for _process_single_batch helper."""

    @pytest.mark.parametrize("reply", ["EMPTY_TRACK_PAGE", "EMPTY_TRACK_PAGE\n"])
    @pytest.mark.asyncio
    async def test_an_empty_live_page_advances_to_the_next_offset(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
        reply: str,
    ) -> None:
        """A page containing only filtered tracks is distinct from the end of the library."""
        mock_ap_client.run_script.return_value = reply
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        result = await fetcher._process_single_batch(batch_number=2, offset=101, batch_size=100, consecutive_failures=1)

        assert result == ([], 201, 0, True)

    @pytest.mark.asyncio
    async def test_returns_none_on_empty_result(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should return None when batch returns no results."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        mock_ap_client.run_script = AsyncMock(return_value=None)

        result = await fetcher._process_single_batch(1, 1, 100, 0)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should return None and log error on exception."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        mock_ap_client.run_script = AsyncMock(side_effect=OSError("Test error"))

        result = await fetcher._process_single_batch(1, 1, 100, 0)
        assert result is None

        # Error should be logged
        _console_logger, error_logger = loggers
        exception_mock = cast(MagicMock, error_logger.exception)
        exception_mock.assert_called()

    @pytest.mark.asyncio
    async def test_returns_tuple_on_success(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should return (tracks, new_offset, failures, continue) on success."""
        fetcher = create_batch_fetcher(mock_ap_client, mock_cache_service, loggers, config)

        # Create valid track output with all required fields
        # Fields: ID, NAME, ARTIST, ALBUM_ARTIST, ALBUM, GENRE, DATE_ADDED
        # Note: \x1e is field separator, \x1d is line/record separator (required to avoid splitlines bug)
        track_output = "1\x1eTrack 1\x1eArtist 1\x1eAlbum Artist 1\x1eAlbum 1\x1eRock\x1e2024-01-01 12:00:00\x1d"
        mock_ap_client.run_script = AsyncMock(return_value=track_output)

        result = await fetcher._process_single_batch(1, 1, 100, 0)

        assert result is not None
        tracks, new_offset, new_failures, should_continue = result
        assert isinstance(tracks, list)
        assert new_offset == 101  # 1 + 100
        # new_failures should be 0 since parse succeeded (not a parse failure)
        assert new_failures == 0
        assert should_continue is True


class TestCacheAndPersistResults:
    """Tests for _cache_and_persist_results snapshot error handling."""

    @pytest.mark.asyncio
    async def test_snapshot_persist_error_is_logged(
        self,
        mock_ap_client: MagicMock,
        mock_cache_service: MagicMock,
        loggers: tuple[logging.Logger, logging.Logger],
        config: AppConfig,
    ) -> None:
        """Should log warning when snapshot persistence raises OSError."""
        failing_persister = AsyncMock(side_effect=OSError("Disk full"))
        fetcher = BatchTrackFetcher(
            ap_client=cast("AppleScriptClientProtocol", cast(object, mock_ap_client)),
            cache_service=cast("CacheServiceProtocol", cast(object, mock_cache_service)),
            console_logger=loggers[0],
            error_logger=loggers[1],
            config=config,
            track_validator=lambda x: x,
            artist_processor=AsyncMock(),
            snapshot_loader=AsyncMock(return_value=None),
            snapshot_persister=failing_persister,
            can_use_snapshot=lambda _x: True,
            missed_track_fetcher=AsyncMock(return_value=[]),
        )

        track = MagicMock()
        track.id = "1"
        tracks_arg = cast(Any, [track])
        await fetcher._cache_and_persist_results(tracks_arg, full_scan=True)

        cast(MagicMock, loggers[1]).warning.assert_called_once()
        assert "Disk full" in str(cast(MagicMock, loggers[1]).warning.call_args)
