"""Cache Orchestrator - Coordinates all specialized cache services.

This module provides a unified interface for interacting with multiple
specialized cache services while maintaining the existing API contract.

Key Features:
- Coordinates AlbumCacheService, ApiCacheService, and GenericCacheService
- Maintains backward compatibility with existing CacheService API
- Intelligent routing based on operation type and content
- Centralized configuration management and metrics
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar

from core.logger import LogFormat
from core.models.protocols import CacheableKey, CacheableValue, CacheServiceProtocol
from core.run_tracking import IncrementalRunTracker
from services.cache.album_cache import AlbumCacheService
from services.cache.api_cache import ApiCacheService
from services.cache.cache_config import CacheContentType, CacheEvent, CacheEventType
from services.cache.fingerprint import FingerprintGenerator
from services.cache.generic_cache import GenericCacheService
from services.cache.hash_service import UnifiedHashService

if TYPE_CHECKING:
    from core.models.release_record import ReleaseRecord
    from collections.abc import Callable, Sequence

    from core.models.cache_types import AlbumCacheEntry
    from core.models.track_models import AppConfig, CachedApiResult, TrackDict

T = TypeVar("T")


class CacheOrchestrator(CacheServiceProtocol):
    """Orchestrates multiple specialized cache services with unified interface.

    Args:
        config: Typed application configuration
        logger: Optional logger instance
    """

    def __init__(self, config: AppConfig, logger: logging.Logger | None = None) -> None:
        self.config = config
        self.logger = logger or logging.getLogger(__name__)
        self._load_lock = asyncio.Lock()
        self._load_attempted = False
        self._loaded = False
        # Initialize configuration manager later when needed
        self.config_manager = None

        # Initialize specialized services
        self.album_service: AlbumCacheService = AlbumCacheService(config, logger)
        self.api_service: ApiCacheService = ApiCacheService(config, logger)
        self.generic_service: GenericCacheService = GenericCacheService(config, logger)
        self._fingerprint_generator = FingerprintGenerator(self.logger)
        self._fingerprint_events = self.api_service.event_manager
        self._fingerprint_events.register_event_handler(CacheEventType.FINGERPRINT_CHANGED, self._handle_fingerprint_changed)

    @property
    def _services(self) -> dict[str, AlbumCacheService | ApiCacheService | GenericCacheService]:
        """Return the current persistent services in lifecycle order, keyed by diagnostic name."""
        return {
            "AlbumCacheService": self.album_service,
            "ApiCacheService": self.api_service,
            "GenericCacheService": self.generic_service,
        }

    async def initialize(self) -> None:
        """Initialize all cache services."""
        await self.load_cache()

    async def load_cache(self) -> None:
        """Initialize the registered caches once, preserving in-memory changes after startup.

        Raises:
            RuntimeError: If any cache service could not initialize

        """
        async with self._load_lock:
            if self._loaded:
                return

            self._load_attempted = True
            self.logger.info("Initializing %s...", LogFormat.entity("CacheOrchestrator"))
            service_tasks = [(name, service.initialize()) for name, service in self._services.items()]
            results = await asyncio.gather(*(task for _, task in service_tasks), return_exceptions=True)

            failed_services: list[str] = []
            for (service_name, _), result in zip(service_tasks, results, strict=True):
                # BaseException, so a cancelled initialization fails startup instead of passing as done
                if isinstance(result, BaseException):
                    self.logger.error("Failed to initialize %s: %s", LogFormat.entity(service_name), result, exc_info=result)
                    failed_services.append(service_name)

            if failed_services:
                failed_list = ", ".join(failed_services)
                msg = f"Cache service initialization failed for: {failed_list}"
                raise RuntimeError(msg)

            self._loaded = True
            self.logger.info("%s initialized successfully", LogFormat.entity("CacheOrchestrator"))

    # Album Cache API

    async def get_album_year(self, artist: str, album: str) -> str | None:
        """Get album release year from cache.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Album release year if found, None otherwise
        """
        return await self.album_service.get_album_year(artist, album)

    async def store_album_year(self, artist: str, album: str, year: str, confidence: int = 0) -> None:
        """Store album release year in cache.

        Args:
            artist: Artist name
            album: Album name
            year: Album release year
            confidence: Confidence score 0-100 (higher = more trustworthy)
        """
        await self.album_service.store_album_year(artist, album, year, confidence)

    # Generic Cache API

    async def get_async(
        self,
        key_data: CacheableKey,
        compute_func: Callable[[], asyncio.Future[CacheableValue]] | None = None,
    ) -> CacheableValue:
        """Asynchronous get with optional compute function.

        Args:
            key_data: Cache key
            compute_func: Optional compute function to calculate value if not cached

        Returns:
            Cached or computed value
        """
        if compute_func:
            result = self.generic_service.get(key_data)
            if result is None:
                future = compute_func()
                computed = await future
                self.generic_service.set(key_data, computed)
                return computed
            return result
        return self.generic_service.get(key_data)

    def set(self, key_data: CacheableKey, value: CacheableValue, ttl: int | None = None) -> None:
        """Set value in generic cache.

        Args:
            key_data: Cache key
            value: Value to cache
            ttl: Optional TTL in seconds
        """
        self.generic_service.set(key_data, value, ttl)

    async def set_async(self, key_data: CacheableKey, value: CacheableValue, ttl: int | None = None) -> None:
        """Async alias for set method (backward compatibility).

        Args:
            key_data: Cache key
            value: Value to cache
            ttl: Optional TTL in seconds
        """
        self.generic_service.set(key_data, value, ttl)

    def get(self, key_data: CacheableKey) -> CacheableValue | None:
        """Get value from generic cache.

        Args:
            key_data: Cache key

        Returns:
            Cached value if found, None otherwise
        """
        return self.generic_service.get(key_data)

    # Unified Cache Operations

    def refresh_track_fingerprints(
        self, tracks: Sequence[TrackDict], locations: dict[str, str], previous_fingerprints: dict[str, str]
    ) -> dict[str, str]:
        """Publish new and changed local path fingerprints to the track metadata cache.

        Args:
            tracks: Tracks from the completed scan
            locations: POSIX paths returned by Music.app, keyed by persistent ID
            previous_fingerprints: Last observed local fingerprints, keyed by persistent ID

        Returns:
            Fingerprints to persist, including prior values for tracks with an unavailable path
        """
        if not self.api_service.cache_config.should_use_fingerprint_validation(CacheContentType.TRACK_METADATA):
            return previous_fingerprints

        event_manager = self.api_service.event_manager
        if event_manager is not self._fingerprint_events:
            self._fingerprint_events.unregister_event_handler(CacheEventType.FINGERPRINT_CHANGED, self._handle_fingerprint_changed)
            event_manager.register_event_handler(CacheEventType.FINGERPRINT_CHANGED, self._handle_fingerprint_changed)
            self._fingerprint_events = event_manager

        fingerprints: dict[str, str] = {}
        for track in tracks:
            previous = previous_fingerprints.get(track.id, "")
            if previous and not self._fingerprint_generator.validate_fingerprint(previous):
                self.logger.warning("Invalid fingerprint in snapshot metadata for track %s", track.id)
                previous = ""
            location = locations.get(track.id)
            if not location:
                if previous:
                    fingerprints[track.id] = previous
                continue
            fingerprint = self._fingerprint_generator.generate_track_fingerprint({"persistent_id": track.id, "location": location})
            fingerprints[track.id] = fingerprint
            if fingerprint != previous:
                event_manager.emit_event(
                    CacheEvent(
                        CacheEventType.FINGERPRINT_CHANGED,
                        track_id=track.id,
                        fingerprint=fingerprint,
                        metadata={"artist": track.artist, "original_artist": track.original_artist, "album_artist": track.album_artist},
                    )
                )
        return fingerprints

    def _handle_fingerprint_changed(self, event: CacheEvent) -> None:
        """Invalidate artist views of a moved file; the current scan supplies the full-library view."""
        if not event.metadata or not self.api_service.event_manager.should_invalidate_for_event(CacheContentType.TRACK_METADATA, event):
            return
        artists = {artist for key in ("artist", "original_artist", "album_artist") if isinstance(artist := event.metadata.get(key), str) and artist}
        for artist in artists:
            self.generic_service.invalidate(f"tracks_{artist}")

    async def invalidate_for_track(self, track: TrackDict) -> None:
        """Invalidate all cache entries related to a track.

        Args:
            track: Track dictionary with artist and album information
        """
        track_payload = track.model_dump()

        artist = str(track_payload.get("artist", "") or "").strip()
        original_artist = str(track_payload.get("original_artist", "") or "").strip()
        album = str(track_payload.get("album", "") or "").strip()

        # Invalidate generic caches (full snapshot + per artist variants)
        self.generic_service.invalidate("tracks_all")

        artist_candidates = {candidate for candidate in (artist, original_artist) if candidate}
        for candidate in artist_candidates:
            self.generic_service.invalidate(f"tracks_{candidate}")

        if artist and album:
            await self.invalidate_album_cache(artist, album)
            # The provider result cache stays: writing a year or genre to a track does not change what the providers
            # answered for its album. A renamed or removed track invalidates it through the library delta instead
            self.logger.debug("Invalidated caches for track: %s - %s", artist, album)

    async def save_all_to_disk(self) -> None:
        """Save all persistent caches through the cache service interface."""
        await self.save_cache()

    async def save_cache(self) -> None:
        """Save all persistent caches to disk.

        Raises:
            RuntimeError: If startup has not completed after a load attempt or if a cache could not be saved

        """
        if self._load_attempted and not self._loaded:
            msg = "Cache startup has not completed; preserving the persisted cache files"
            raise RuntimeError(msg)

        self.logger.info("Saving all caches to disk...")

        # Save services that have disk persistence
        save_tasks = [(name, service.save_to_disk()) for name, service in self._services.items()]

        results = await asyncio.gather(*(task for _, task in save_tasks), return_exceptions=True)

        failed_services: list[str] = []
        for (service_name, _), result in zip(save_tasks, results, strict=True):
            # BaseException, so a cancelled save is logged instead of lost silently
            if isinstance(result, BaseException):
                failed_services.append(service_name)
                self.logger.error("Failed to save %s to disk: %s", LogFormat.entity(service_name), result, exc_info=result)

        if failed_services:
            msg = f"Could not save {', '.join(failed_services)} to disk"
            raise RuntimeError(msg)

        self.logger.info("All caches saved to disk")

    def invalidate(self, key_data: CacheableKey) -> None:
        """Invalidate specific cache entry.

        Args:
            key_data: Cache key to invalidate

        """
        self.generic_service.invalidate(key_data)

    async def invalidate_all(self) -> None:
        """Clear all cache entries across all services."""
        self.logger.info("Invalidating all cache entries...")

        # Album and API services have async invalidate_all methods
        await self.album_service.invalidate_all()
        await self.api_service.invalidate_all()
        self.generic_service.invalidate_all()

        self.logger.info("All cache entries invalidated")

    # Backward Compatibility

    @property
    def cache(self) -> dict[str, Any]:
        """Generic cache for backward compatibility."""
        return self.generic_service.cache

    @property
    def album_years_cache(self) -> dict[str, tuple[str, str, str]]:
        """Album years cache for backward compatibility."""
        return {key: (entry.artist, entry.album, entry.year) for key, entry in self.album_service.album_years_cache.items()}

    @property
    def api_cache(self) -> dict[str, Any]:
        """API cache for backward compatibility."""
        return {k: v.model_dump() for k, v in self.api_service.api_cache.items()}

    # Missing Protocol Methods

    async def get_last_run_timestamp(self) -> datetime:
        """Get the timestamp of the last cache run.

        Returns:
            Last run timestamp, or epoch (1970-01-01) if never run
        """
        tracker = IncrementalRunTracker(self.config)
        timestamp = await tracker.get_last_run_timestamp()
        # Protocol requires datetime, return epoch if None (never run)
        return timestamp or datetime(1970, 1, 1, tzinfo=UTC)

    async def get_album_year_from_cache(self, artist: str, album: str) -> str | None:
        """Get cached album year for an artist/album pair."""
        return await self.get_album_year(artist, album)

    async def get_album_year_entry_from_cache(self, artist: str, album: str) -> AlbumCacheEntry | None:
        """Get full album cache entry for an artist/album pair."""
        return await self.album_service.get_album_year_entry(artist, album)

    async def store_album_year_in_cache(self, artist: str, album: str, year: str, confidence: int = 0) -> None:
        """Store album year in persistent cache."""
        await self.store_album_year(artist, album, year, confidence)

    async def invalidate_album_cache(self, artist: str, album: str) -> None:
        """Invalidate cached data for a specific album."""
        await self.album_service.invalidate_album(artist, album)

    async def invalidate_all_albums(self) -> None:
        """Invalidate all album cache entries."""
        await self.album_service.invalidate_all()

    async def sync_cache(self) -> None:
        """Synchronize cache to persistent storage."""
        await self.save_all_to_disk()

    async def get_cached_api_result(
        self,
        artist: str,
        album: str,
        source: str,
    ) -> CachedApiResult | None:
        """Get cached API result for an artist/album from a specific source."""
        return await self.api_service.get_cached_result(artist, album, source)

    async def set_cached_api_result(self, artist: str, album: str, *, source: str, records: list[ReleaseRecord]) -> None:
        """Cache a provider's release records for an artist/album; an empty list records that it found nothing."""
        await self.api_service.set_cached_result(artist, album, source=source, records=records)

    @staticmethod
    def generate_album_key(artist: str, album: str) -> str:
        """Generate a unique key for an artist/album pair."""
        # Use the same key generation as the album service
        hash_service = UnifiedHashService()
        return hash_service.hash_album_key(artist, album)

    async def clear(self) -> None:
        """Clear all entries from all caches (generic, album, and API caches)."""
        self.generic_service.invalidate_all()
        await self.album_service.invalidate_all()
        await self.api_service.invalidate_all()

    async def shutdown(self) -> None:
        """Gracefully shutdown background tasks for cache services.

        Shuts down:
        1. ApiCacheService background tasks (cache invalidation, etc.)
        2. GenericCacheService cleanup task
        """
        await self.api_service.shutdown()
        await self.generic_service.stop_cleanup_task()
