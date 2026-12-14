"""Comprehensive unit tests for CacheOrchestrator."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, call, patch
import pytest

from core.models.track_models import TrackDict
from services.cache.album_cache import AlbumCacheService
from services.cache.api_cache import ApiCacheService
from services.cache.cache_config import CacheEvent, CacheEventType
from services.cache.generic_cache import GenericCacheService
from services.cache.orchestrator import CacheOrchestrator

from tests.factories import create_test_app_config, release_record

if TYPE_CHECKING:
    from typing import TextIO

    from core.models.protocols import CacheableValue
    from core.models.track_models import AppConfig


class TestCacheOrchestrator:
    """Comprehensive tests for CacheOrchestrator."""

    @staticmethod
    def create_orchestrator(config: AppConfig | None = None) -> CacheOrchestrator:
        """Create a CacheOrchestrator instance for testing."""
        if config is None:
            config = create_test_app_config()
        mock_logger = MagicMock(spec=logging.Logger)
        return CacheOrchestrator(config, mock_logger)

    # Initialization tests

    @pytest.mark.asyncio
    async def test_initialization_creates_services(self) -> None:
        """Test that initialization creates all required services."""
        orchestrator = self.create_orchestrator()

        assert isinstance(orchestrator._services.get("AlbumCacheService"), AlbumCacheService)
        assert isinstance(orchestrator._services.get("ApiCacheService"), ApiCacheService)
        assert isinstance(orchestrator._services.get("GenericCacheService"), GenericCacheService)
        assert len(orchestrator._services) == 3

    @pytest.mark.asyncio
    async def test_initialize_calls_all_services(self) -> None:
        """Concurrent startup calls share one initialization of each cache service."""
        orchestrator = self.create_orchestrator()

        with (
            patch.object(orchestrator.album_service, "initialize", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "initialize", new_callable=AsyncMock) as mock_api,
            patch.object(orchestrator.generic_service, "initialize", new_callable=AsyncMock) as mock_generic,
        ):
            await asyncio.gather(orchestrator.initialize(), orchestrator.load_cache(), orchestrator.initialize())

            mock_album.assert_awaited_once()
            mock_api.assert_awaited_once()
            mock_generic.assert_awaited_once()

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(Exception("Album init failed"), id="Exception"),
            pytest.param(asyncio.CancelledError(), id="CancelledError"),
        ],
    )
    @pytest.mark.asyncio
    async def test_initialize_handles_service_failure(self, error: BaseException) -> None:
        """Initialization logs the failure and can be retried after an error or a cancelled service."""
        logger = MagicMock(spec=logging.Logger)
        orchestrator = CacheOrchestrator(create_test_app_config(), logger)

        with (
            patch.object(orchestrator.album_service, "initialize", new_callable=AsyncMock, side_effect=error) as mock_album,
            patch.object(orchestrator.api_service, "initialize", new_callable=AsyncMock),
            patch.object(orchestrator.generic_service, "initialize", new_callable=AsyncMock),
        ):
            with pytest.raises(RuntimeError, match="Cache service initialization failed"):
                await orchestrator.initialize()

            mock_album.side_effect = None
            await orchestrator.load_cache()
            assert mock_album.await_count == 2

        logger.error.assert_called_once()
        assert "AlbumCacheService" in logger.error.call_args.args[1]
        # A cancelled task comes back from gather as a new CancelledError, so compare the type, not the object
        assert isinstance(logger.error.call_args.kwargs["exc_info"], type(error))

    # Album cache tests

    @pytest.mark.asyncio
    async def test_get_album_year_delegates(self) -> None:
        """Test that get_album_year delegates to album service."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.album_service, "get_album_year", new_callable=AsyncMock, return_value="1999") as mock_get:
            result = await orchestrator.get_album_year("Artist", "Album")

            assert result == "1999"
            mock_get.assert_called_once_with("Artist", "Album")

    @pytest.mark.asyncio
    async def test_store_album_year_delegates(self) -> None:
        """Test that store_album_year delegates to album service."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.album_service, "store_album_year", new_callable=AsyncMock) as mock_store:
            await orchestrator.store_album_year("Artist", "Album", "1999", 85)

            mock_store.assert_called_once_with("Artist", "Album", "1999", 85)

    # Generic cache tests

    @pytest.mark.asyncio
    async def test_get_returns_cached_value(self) -> None:
        """Test that get() returns cached value."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "get", return_value="cached_value") as mock_get:
            result = orchestrator.get("test_key")

            assert result == "cached_value"
            mock_get.assert_called_once_with("test_key")

    @pytest.mark.asyncio
    async def test_set_delegates_to_generic_service(self) -> None:
        """Test that set() delegates to generic service."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "set") as mock_set:
            orchestrator.set("test_key", "test_value", ttl=60)

            mock_set.assert_called_once_with("test_key", "test_value", 60)

    @pytest.mark.asyncio
    async def test_get_async_computes_on_miss(self) -> None:
        """Test that get_async computes value when not cached."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "get", return_value=None), patch.object(orchestrator.generic_service, "set") as mock_set:

            async def _compute_value() -> CacheableValue:
                """Compute the cached value."""
                return "computed"

            def compute_func() -> asyncio.Future[CacheableValue]:
                """Create compute future."""
                return asyncio.create_task(_compute_value())

            result = await orchestrator.get_async("missing_key", compute_func)

            assert result == "computed"
            mock_set.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_async_returns_cached_without_computing(self) -> None:
        """Test that get_async returns cached value without calling compute."""
        orchestrator = self.create_orchestrator()

        compute_called = False

        with patch.object(orchestrator.generic_service, "get", return_value="cached"):

            async def _compute_value() -> CacheableValue:
                """Compute the cached value."""
                nonlocal compute_called
                compute_called = True
                return "computed"

            def compute_func() -> asyncio.Future[CacheableValue]:
                """Create compute future."""
                return asyncio.create_task(_compute_value())

            result = await orchestrator.get_async("existing_key", compute_func)

            assert result == "cached"
            assert not compute_called

    @pytest.mark.asyncio
    async def test_set_async_delegates(self) -> None:
        """Test that set_async delegates to generic service."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "set") as mock_set:
            await orchestrator.set_async("key", "value", ttl=30)

            mock_set.assert_called_once_with("key", "value", 30)

    # Invalidation tests

    def test_rebinds_fingerprint_handler(self, tmp_path: Path) -> None:
        """Invalidate the artist view through the current API cache after a file moves."""
        config = create_test_app_config(logs_base_dir=str(tmp_path))
        orchestrator = self.create_orchestrator(config)
        initial_api = orchestrator.api_service
        track = TrackDict(id="1", name="Song", artist="Artist", album="Album")
        original_location = str(tmp_path / "original.m4a")
        moved_location = str(tmp_path / "moved.m4a")
        previous = orchestrator.refresh_track_fingerprints([track], {track.id: original_location}, {})

        orchestrator.api_service = ApiCacheService(config)
        orchestrator.set("tracks_Artist", "stale view")
        current = orchestrator.refresh_track_fingerprints([track], {track.id: moved_location}, previous)
        assert current[track.id] != previous[track.id]
        assert orchestrator.get("tracks_Artist") is None

        orchestrator.set("tracks_Artist", "refreshed view")
        initial_api.event_manager.emit_event(
            CacheEvent(CacheEventType.FINGERPRINT_CHANGED, track_id=track.id, fingerprint=current[track.id], metadata={"artist": "Artist"})
        )
        assert orchestrator.get("tracks_Artist") == "refreshed view"

        orchestrator.api_service = initial_api
        with patch.object(orchestrator.generic_service, "invalidate", wraps=orchestrator.generic_service.invalidate) as invalidate:
            orchestrator.refresh_track_fingerprints([track], {track.id: original_location}, current)
            invalidate.assert_called_once_with("tracks_Artist")

    @pytest.mark.asyncio
    async def test_invalidate_for_track(self) -> None:
        """A track write drops the generic and album-year entries, and leaves the provider results alone."""
        orchestrator = self.create_orchestrator()
        orchestrator.api_service.event_manager = MagicMock()

        with (
            patch.object(orchestrator.generic_service, "invalidate") as mock_invalidate,
            patch.object(orchestrator.album_service, "invalidate_album", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "invalidate_for_album", new_callable=AsyncMock) as mock_api,
        ):
            track = TrackDict(
                id="123",
                name="Test Track",
                artist="Test Artist",
                album="Test Album",
                genre="Rock",
            )

            await orchestrator.invalidate_for_track(track)

            # Should invalidate generic caches
            mock_invalidate.assert_any_call("tracks_all")
            mock_album.assert_called_once_with("Test Artist", "Test Album")
            mock_api.assert_not_called()

    @pytest.mark.asyncio
    async def test_own_track_write_keeps_provider_results(self) -> None:
        """Writing a year or genre to a track does not change what providers answered, so their records stay cached."""
        orchestrator = self.create_orchestrator()
        records = [release_record(title="Kid A", year="2000")]
        await orchestrator.set_cached_api_result("Radiohead", "Kid A", source="musicbrainz", records=records)

        await orchestrator.invalidate_for_track(TrackDict(id="123", name="Idioteque", artist="Radiohead", album="Kid A", genre="Rock"))
        await asyncio.sleep(0.05)  # let any invalidation the write scheduled run

        cached = await orchestrator.get_cached_api_result("Radiohead", "Kid A", "musicbrainz")
        assert cached is not None
        assert cached.api_response == {"records": records}

    @pytest.mark.asyncio
    async def test_invalidate_single_key(self) -> None:
        """Test that invalidate() invalidates a single key."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "invalidate") as mock_invalidate:
            orchestrator.invalidate("test_key")

            mock_invalidate.assert_called_once_with("test_key")

    @pytest.mark.asyncio
    async def test_invalidate_all(self) -> None:
        """Test that invalidate_all clears all caches."""
        orchestrator = self.create_orchestrator()

        with (
            patch.object(orchestrator.album_service, "invalidate_all", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "invalidate_all", new_callable=AsyncMock) as mock_api,
            patch.object(orchestrator.generic_service, "invalidate_all") as mock_generic,
        ):
            await orchestrator.invalidate_all()

            mock_album.assert_called_once()
            mock_api.assert_called_once()
            mock_generic.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_all_to_disk(self) -> None:
        """Save all services through the sync contract and report success."""
        logger = MagicMock(spec=logging.Logger)
        orchestrator = CacheOrchestrator(create_test_app_config(), logger)

        with (
            patch.object(orchestrator, "sync_cache", wraps=orchestrator.sync_cache) as sync_cache,
            patch.object(orchestrator.album_service, "save_to_disk", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "save_to_disk", new_callable=AsyncMock) as mock_api,
            patch.object(orchestrator.generic_service, "save_to_disk", new_callable=AsyncMock) as mock_generic,
        ):
            await orchestrator.save_all_to_disk()

            sync_cache.assert_awaited_once_with()
            mock_album.assert_awaited_once_with()
            mock_api.assert_awaited_once_with()
            mock_generic.assert_awaited_once_with()

        logger.info.assert_any_call("All caches saved to disk")

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(OSError("disk full"), id="OSError"),
            pytest.param(asyncio.CancelledError(), id="CancelledError"),
        ],
    )
    @pytest.mark.asyncio
    async def test_save_all_to_disk_reports_failed_save(self, error: BaseException) -> None:
        """A save that fails or is cancelled is logged and raised to the caller, and the other caches are still saved."""
        logger = MagicMock(spec=logging.Logger)
        orchestrator = CacheOrchestrator(create_test_app_config(), logger)

        with (
            patch.object(orchestrator.album_service, "save_to_disk", new_callable=AsyncMock, side_effect=error),
            patch.object(orchestrator.api_service, "save_to_disk", new_callable=AsyncMock) as mock_api,
            patch.object(orchestrator.generic_service, "save_to_disk", new_callable=AsyncMock) as mock_generic,
            pytest.raises(RuntimeError, match="AlbumCacheService"),
        ):
            await orchestrator.save_all_to_disk()

        mock_api.assert_called_once()
        mock_generic.assert_called_once()
        logger.error.assert_called_once()
        assert "AlbumCacheService" in logger.error.call_args.args[1]
        # A cancelled task comes back from gather as a new CancelledError, so compare the type, not the object
        assert isinstance(logger.error.call_args.kwargs["exc_info"], type(error))
        assert call("All caches saved to disk") not in logger.info.call_args_list

    @pytest.mark.asyncio
    async def test_save_all_to_disk_names_every_failed_cache(self, tmp_path: Path) -> None:
        """Every failed save is logged and named, including the generic cache's own write failure."""
        logger = MagicMock(spec=logging.Logger)
        orchestrator = CacheOrchestrator(create_test_app_config(), logger)
        blocker = tmp_path / "not_a_directory"
        blocker.write_text("", encoding="utf-8")
        orchestrator.generic_service.cache_file = blocker / "generic_cache.json"
        orchestrator.generic_service.set("persist_key", {"value": "data"}, ttl=60)

        with (
            patch.object(orchestrator.album_service, "save_to_disk", new_callable=AsyncMock, side_effect=OSError("disk full")),
            patch.object(orchestrator.api_service, "save_to_disk", new_callable=AsyncMock),
            pytest.raises(RuntimeError, match="AlbumCacheService, GenericCacheService"),
        ):
            await orchestrator.save_all_to_disk()

        logged_services = [error_call.args[1] for error_call in logger.error.call_args_list]
        assert len(logged_services) == 2
        assert "AlbumCacheService" in logged_services[0]
        assert "GenericCacheService" in logged_services[1]
        assert call("All caches saved to disk") not in logger.info.call_args_list

    # Backward compatibility tests

    @pytest.mark.asyncio
    async def test_cache_property(self) -> None:
        """Test that cache property returns generic service cache."""
        orchestrator = self.create_orchestrator()
        # Configure mock's cache attribute to return expected value
        orchestrator.generic_service.cache = OrderedDict({"key": ("value", 0.0)})

        # Access through property - the cache property delegates to generic_service.cache
        assert "key" in orchestrator.cache
        assert orchestrator.cache["key"] == ("value", 0.0)

    @pytest.mark.asyncio
    async def test_album_years_cache_property(self) -> None:
        """Test that album_years_cache property returns transformed data."""
        orchestrator = self.create_orchestrator()
        mock_entry = MagicMock()
        mock_entry.artist = "Artist"
        mock_entry.album = "Album"
        mock_entry.year = "1999"
        orchestrator.album_service.album_years_cache = {"key": mock_entry}

        result = orchestrator.album_years_cache

        assert "key" in result
        assert result["key"] == ("Artist", "Album", "1999")

    # Protocol methods tests

    @pytest.mark.asyncio
    async def test_loads_cache_once(self, tmp_path: Path) -> None:
        """Read the three persisted caches at startup and preserve later in-memory edits."""
        config = create_test_app_config(logs_base_dir=str(tmp_path))
        cache = self.create_orchestrator(config)
        records = [release_record(title="Album", year="2024", artist="Artist")]
        await cache.initialize()
        try:
            await cache.store_album_year("Artist", "Album", "2024", 90)
            await cache.set_cached_api_result("Artist", "Album", source="musicbrainz", records=records)
            cache.set("key", "saved")
            await cache.save_cache()
        finally:
            await cache.shutdown()

        reloaded = self.create_orchestrator(config)
        try:
            await reloaded.load_cache()
            assert await reloaded.get_album_year("Artist", "Album") == "2024"
            entry = await reloaded.get_cached_api_result("Artist", "Album", "musicbrainz")
            assert entry is not None
            assert entry.api_response == {"records": records}
            assert reloaded.get("key") == "saved"

            reloaded.set("key", "pending edit")
            await reloaded.initialize()
            await reloaded.load_cache()
            assert reloaded.get("key") == "pending edit"
        finally:
            await reloaded.shutdown()

    @pytest.mark.parametrize("filename", ["album_years.csv", "cache.json", "generic_cache.json"])
    @pytest.mark.asyncio
    async def test_retries_cache_read(self, tmp_path: Path, filename: str) -> None:
        """A failed read leaves files intact and the startup retry preserves live writes."""
        config = create_test_app_config(logs_base_dir=str(tmp_path))
        cache = self.create_orchestrator(config)
        saved = [release_record(title="Album", year="2024", artist="Artist")]
        await cache.initialize()
        try:
            for album in ("Album", "Disk only"):
                await cache.store_album_year("Artist", album, "2024", 90)
                await cache.set_cached_api_result("Artist", album, source="musicbrainz", records=saved)
                cache.set(album, "saved")
            await cache.save_cache()
        finally:
            await cache.shutdown()

        cache_dir = tmp_path / "cache"
        persisted = {path: path.read_bytes() for path in cache_dir.iterdir()}
        original_open = Path.open

        def read_cache(path: Path, *, encoding: str) -> TextIO:
            """Fail reads of the selected cache file during startup."""
            if path == cache_dir / filename:
                msg = "Temporary cache read failure"
                raise PermissionError(msg)
            return original_open(path, encoding=encoding)

        reader = self.create_orchestrator(config)
        try:
            with (
                patch.object(Path, "open", autospec=True, side_effect=read_cache),
                pytest.raises(RuntimeError, match="Cache service initialization failed"),
            ):
                await reader.load_cache()
            with pytest.raises(RuntimeError, match="Cache startup has not completed"):
                await reader.save_all_to_disk()
            assert {path: path.read_bytes() for path in cache_dir.iterdir()} == persisted

            edited = [release_record(title="Album", year="2025", artist="Artist")]
            await reader.store_album_year("Artist", "Album", "2025", 90)
            await reader.set_cached_api_result("Artist", "Album", source="musicbrainz", records=edited)
            reader.set("Album", "pending edit")
            await reader.load_cache()

            assert await reader.get_album_year("Artist", "Album") == "2025"
            entry = await reader.get_cached_api_result("Artist", "Album", "musicbrainz")
            assert entry is not None
            assert entry.api_response == {"records": edited}
            assert reader.get("Album") == "pending edit"
            assert await reader.get_album_year("Artist", "Disk only") == "2024"
            assert await reader.get_cached_api_result("Artist", "Disk only", "musicbrainz") is not None
            assert reader.get("Disk only") == "saved"
        finally:
            await reader.shutdown()

    @pytest.mark.parametrize("filename", ["album_years.csv", "cache.json", "generic_cache.json"])
    @pytest.mark.asyncio
    async def test_keeps_malformed_file(self, tmp_path: Path, filename: str) -> None:
        """A malformed cache file prevents startup and remains on disk after shutdown."""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        path = cache_dir / filename
        path.write_text("incomplete", encoding="utf-8")
        cache = self.create_orchestrator(create_test_app_config(logs_base_dir=str(tmp_path)))
        try:
            with pytest.raises(RuntimeError, match="Cache service initialization failed"):
                await cache.load_cache()
            with pytest.raises(RuntimeError, match="Cache startup has not completed"):
                await cache.save_all_to_disk()
        finally:
            await cache.shutdown()
        assert path.read_text(encoding="utf-8") == "incomplete"

    @pytest.mark.asyncio
    async def test_save_cache_persists_all_services(self) -> None:
        """Save each persistent cache through the cache service interface."""
        orchestrator = self.create_orchestrator()

        with (
            patch.object(orchestrator.album_service, "save_to_disk", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "save_to_disk", new_callable=AsyncMock) as mock_api,
            patch.object(orchestrator.generic_service, "save_to_disk", new_callable=AsyncMock) as mock_generic,
        ):
            await orchestrator.save_cache()

            mock_album.assert_awaited_once()
            mock_api.assert_awaited_once()
            mock_generic.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_uses_replacement_cache(self, tmp_path: Path) -> None:
        """Initialize and save the generic cache instance currently used for routing."""
        orchestrator = self.create_orchestrator(create_test_app_config(logs_base_dir=str(tmp_path)))
        generic_service = MagicMock(spec=GenericCacheService)

        with patch.object(orchestrator, "generic_service", generic_service):
            await orchestrator.initialize()
            await orchestrator.save_cache()
            await orchestrator.shutdown()

        generic_service.initialize.assert_awaited_once()
        generic_service.save_to_disk.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_last_run_timestamp(self) -> None:
        """Test that get_last_run_timestamp returns datetime."""
        orchestrator = self.create_orchestrator()

        with patch("services.cache.orchestrator.IncrementalRunTracker") as mock_tracker_class:
            mock_tracker = MagicMock()
            mock_tracker.get_last_run_timestamp = AsyncMock(return_value=datetime(2024, 1, 1, tzinfo=UTC))
            mock_tracker_class.return_value = mock_tracker

            result = await orchestrator.get_last_run_timestamp()

            assert result == datetime(2024, 1, 1, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_get_last_run_timestamp_never_run(self) -> None:
        """Test that get_last_run_timestamp returns epoch when never run."""
        orchestrator = self.create_orchestrator()

        with patch("services.cache.orchestrator.IncrementalRunTracker") as mock_tracker_class:
            mock_tracker = MagicMock()
            mock_tracker.get_last_run_timestamp = AsyncMock(return_value=None)
            mock_tracker_class.return_value = mock_tracker

            result = await orchestrator.get_last_run_timestamp()

            assert result == datetime(1970, 1, 1, tzinfo=UTC)

    @pytest.mark.asyncio
    async def test_generate_album_key(self) -> None:
        """Test that generate_album_key creates consistent keys."""
        key1 = CacheOrchestrator.generate_album_key("Artist", "Album")
        key2 = CacheOrchestrator.generate_album_key("Artist", "Album")
        key3 = CacheOrchestrator.generate_album_key("Other Artist", "Album")

        assert key1 == key2  # Same input -> same key
        assert key1 != key3  # Different input -> different key

    @pytest.mark.asyncio
    async def test_clear(self) -> None:
        """Test that clear() clears all caches."""
        orchestrator = self.create_orchestrator()

        with (
            patch.object(orchestrator.generic_service, "invalidate_all") as mock_generic,
            patch.object(orchestrator.album_service, "invalidate_all", new_callable=AsyncMock) as mock_album,
            patch.object(orchestrator.api_service, "invalidate_all", new_callable=AsyncMock) as mock_api,
        ):
            await orchestrator.clear()

            mock_generic.assert_called_once()
            mock_album.assert_called_once()
            mock_api.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown(self) -> None:
        """Test that shutdown stops cleanup tasks."""
        orchestrator = self.create_orchestrator()

        with patch.object(orchestrator.generic_service, "stop_cleanup_task", new_callable=AsyncMock) as mock_stop:
            await orchestrator.shutdown()

            mock_stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_cached_api_result(self) -> None:
        """Test that get_cached_api_result delegates to api service."""
        orchestrator = self.create_orchestrator()
        mock_result = MagicMock()

        with patch.object(orchestrator.api_service, "get_cached_result", new_callable=AsyncMock, return_value=mock_result) as mock_get:
            result = await orchestrator.get_cached_api_result("Artist", "Album", "source")

            assert result == mock_result
            mock_get.assert_called_once_with("Artist", "Album", "source")

    @pytest.mark.asyncio
    async def test_set_cached_api_result_round_trip(self) -> None:
        """Records stored through the orchestrator come back from the API cache, an empty answer included."""
        orchestrator = self.create_orchestrator()
        records = [release_record(title="Album", year="2020")]

        await orchestrator.set_cached_api_result("Artist", "Album", source="discogs", records=records)
        await orchestrator.set_cached_api_result("Artist", "Other", source="discogs", records=[])

        found = await orchestrator.get_cached_api_result("Artist", "Album", "discogs")
        empty = await orchestrator.get_cached_api_result("Artist", "Other", "discogs")
        assert found is not None
        assert found.api_response == {"records": records}
        assert empty is not None
        assert empty.api_response == {"records": []}
