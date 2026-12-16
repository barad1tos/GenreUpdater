"""API Cache Service - Specialized cache for external API responses.

This module provides a dedicated cache service for storing and retrieving
each provider's release records per album, with JSON persistence.

Key Features:
- JSON-based persistence for API response data
- Outcome-aware TTL: found records are kept for good, an empty answer expires after the negative-result TTL
- Integration with SmartCacheConfig for intelligent caching policies
- Automatic cache invalidation when tracks are removed from library
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.logger import LogFormat, ensure_directory, get_full_log_path
from core.models.normalization import normalize_for_matching, normalize_split_title, search_names
from core.models.release_record import RELEASE_RECORD_REQUIRED_KEYS
from core.models.search_strategy import SearchStrategy, detect_search_strategy
from core.models.track_models import CachedApiResult
from services.cache.cache_config import CacheContentType, CacheEvent, CacheEventType, EventDrivenCacheManager, SmartCacheConfig
from services.cache.hash_service import UnifiedHashService

if TYPE_CHECKING:
    from core.models.release_record import ReleaseRecord
    from core.models.track_models import AppConfig


class ApiCacheService:
    """Specialized cache service for external API responses with JSON persistence.

    Args:
        config: Typed application configuration
        logger: Optional logger instance

    """

    def __init__(self, config: AppConfig, logger: logging.Logger | None = None) -> None:
        self.config = config
        self.logger = logger or logging.getLogger(__name__)
        self.cache_config = SmartCacheConfig(config)
        self.event_manager = EventDrivenCacheManager(self.cache_config)

        # API cache: {hash_key: CachedApiResult}
        self.api_cache: dict[str, CachedApiResult] = {}

        # Background tasks to prevent garbage collection
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False  # Flag to prevent new tasks during shutdown

        # Lock for thread-safe cache operations
        self._cache_lock = asyncio.Lock()

        # Cache file path
        self.api_cache_file = Path(get_full_log_path(config, "api_cache_file", "cache/cache.json"))

        # Register for cache events
        self._register_event_handlers()

    def _register_event_handlers(self) -> None:
        """Register event handlers for cache invalidation."""
        self.event_manager.register_event_handler(CacheEventType.TRACK_REMOVED, self._handle_track_removed)
        self.event_manager.register_event_handler(CacheEventType.TRACK_MODIFIED, self._handle_track_modified)

    def _schedule_invalidation(self, artist: str, album: str, log_message: str | None = None) -> bool:
        """Schedule a background cache invalidation task.

        Args:
            artist: Artist name for cache invalidation
            album: Album name for cache invalidation
            log_message: Optional message to log before scheduling

        Returns:
            True if task was scheduled, False if shutting down
        """
        # Prevent new tasks during shutdown to avoid race conditions
        if self._shutting_down:
            self.logger.debug(
                "Shutdown in progress, skipping invalidation for %s - %s",
                artist,
                album,
            )
            return False

        if log_message:
            self.logger.info(log_message)

        task = asyncio.create_task(self.invalidate_for_album(artist, album))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return True

    def _handle_track_removed(self, event: CacheEvent) -> None:
        """Handle track removal event by invalidating related API cache.

        Args:
            event: Cache event with track information
        """
        if event.track_id and event.metadata:
            artist = event.metadata.get("artist")
            album = event.metadata.get("album")

            if isinstance(artist, str) and isinstance(album, str) and artist and album:
                self._schedule_invalidation(artist, album)

    def _handle_track_modified(self, event: CacheEvent) -> None:
        """Handle track modification event by invalidating cache for old artist/album.

        When user changes artist/album in Music.app, the API cache for the OLD
        combination becomes stale and must be invalidated.

        Args:
            event: Cache event with old artist/album in metadata
        """
        if event.track_id and event.metadata:
            artist = event.metadata.get("artist")
            album = event.metadata.get("album")

            if isinstance(artist, str) and isinstance(album, str) and artist and album:
                self._schedule_invalidation(
                    artist,
                    album,
                    f"Track {event.track_id} identity changed, invalidating cache for: {artist} - {album}",
                )

    async def initialize(self) -> None:
        """Initialize API cache by loading data from disk."""
        self.logger.info("Initializing %s...", LogFormat.entity("ApiCacheService"))
        await self._load_api_cache()
        await self.cleanup_expired()
        self.logger.info("%s initialized with %d entries (after cleanup)", LogFormat.entity("ApiCacheService"), len(self.api_cache))

    async def get_cached_result(self, artist: str, album: str, source: str) -> CachedApiResult | None:
        """Get cached API result.

        Args:
            artist: The artist name for cache key generation.
            album: The album name for cache key generation.
            source: API source (musicbrainz, discogs, etc.)

        Returns:
            Cached API result if found and valid, None otherwise
        """
        async with self._cache_lock:
            key = UnifiedHashService.hash_api_key(artist, album, source)

            if key not in self.api_cache:
                self.logger.debug("API cache miss: %s - %s (%s)", artist, album, source)
                return None

            cached_result = self.api_cache[key]

            # Check TTL based on content type
            if self._is_cache_expired(cached_result):
                self.logger.debug("API cache expired: %s - %s (%s)", artist, album, source)
                del self.api_cache[key]
                return None

            self.logger.debug("API cache hit: %s - %s (%s)", artist, album, source)
            return cached_result

    @staticmethod
    def _is_cache_expired(cached_result: CachedApiResult) -> bool:
        """Tell whether an entry has outlived its outcome's TTL: found records never do, an empty answer after its TTL.

        Args:
            cached_result: Cached API result to check

        Returns:
            True if expired, False otherwise
        """
        if cached_result.ttl is None:
            return False
        age_seconds = datetime.now(UTC).timestamp() - cached_result.timestamp
        return age_seconds > cached_result.ttl

    async def set_cached_result(self, artist: str, album: str, *, source: str, records: list[ReleaseRecord]) -> None:
        """Store a provider's answer for an album: its release records, or an empty list for "nothing found".

        Found records are kept for good; an empty answer expires after the negative-result TTL, so the provider is asked
        again. A failed request has no answer and must not be stored.

        Args:
            artist: The artist name for cache key generation.
            album: The album name for cache key generation.
            source: API source identifier.
            records: The provider's release records before scoring; empty when the provider found nothing.
        """
        key = UnifiedHashService.hash_api_key(artist, album, source)
        ttl = None if records else self.cache_config.get_policy(CacheContentType.NEGATIVE_RESULT).ttl_seconds
        cached_result = CachedApiResult(
            artist=artist.strip(),
            album=album.strip(),
            year=None,
            source=source.strip(),
            timestamp=datetime.now(UTC).timestamp(),
            ttl=ttl,
            api_response={"records": list(records)},
        )

        async with self._cache_lock:
            self.api_cache[key] = cached_result

        self.logger.debug("Stored API result: %s - %s (%s) records=%d", artist, album, source, len(records))

    async def invalidate_for_album(self, artist: str, album: str) -> None:
        """Drop every provider's entries for an album named as the library names it.

        The year search stores entries under the names it asked for, which can differ from the library's: the search
        rewrites names (search_names), and the alternative search asks under other names again (a soundtrack by its
        title, Various Artists by the album alone). All of those are matched.

        Args:
            artist: The artist name as the library has it
            album: The album name as the library has it
        """
        targets = self._names_stored_for(artist, album)
        async with self._cache_lock:
            keys_to_remove = [
                key
                for key, cached_result in self.api_cache.items()
                if (normalize_for_matching(cached_result.artist), normalize_for_matching(cached_result.album)) in targets
            ]
            for key in keys_to_remove:
                del self.api_cache[key]

        if keys_to_remove:
            self.logger.info("Invalidated %d API cache entries for %s - %s", len(keys_to_remove), artist, album)

    def _names_stored_for(self, artist: str, album: str) -> set[tuple[str, str]]:
        """Return the (artist, album) pairs, normalized for matching, that the search may have stored an album under.

        Args:
            artist: The artist name as the library has it
            album: The album name as the library has it

        Returns:
            The library and search names, including iTunes split titles and any alternative search names
        """
        search_artist, search_album = search_names(artist, album)
        pairs = {(artist, album), (search_artist, search_album)}
        split_title = normalize_split_title(album)
        is_split_release = " / " in split_title
        if is_split_release:
            pairs.add((search_artist, split_title))
        alternative = detect_search_strategy(artist, album, self.config)
        if alternative.strategy is not SearchStrategy.NORMAL:
            # The same fallbacks the coordinator uses when it asks under the alternative names
            alternative_artist = alternative.modified_artist or ""
            pairs.add((alternative_artist, alternative.modified_album or search_album))
            if is_split_release:
                pairs.add((alternative_artist, split_title))
                pairs.add((alternative_artist, normalize_split_title(alternative.modified_album or album)))
        return {(normalize_for_matching(pair_artist), normalize_for_matching(pair_album)) for pair_artist, pair_album in pairs}

    async def invalidate_all(self) -> None:
        """Clear all API cache entries."""
        async with self._cache_lock:
            count = len(self.api_cache)
            self.api_cache.clear()
        self.logger.info("Cleared all API cache entries (%d items)", count)

    async def cleanup_expired(self) -> int:
        """Remove expired entries from API cache.

        Returns:
            Number of entries removed
        """
        async with self._cache_lock:
            expired_keys: list[str] = []

            expired_keys.extend(key for key, cached_result in self.api_cache.items() if self._is_cache_expired(cached_result))
            # Remove expired entries
            for key in expired_keys:
                del self.api_cache[key]

        if expired_keys:
            self.logger.info("Cleaned up %d expired API cache entries", len(expired_keys))

        return len(expired_keys)

    async def save_to_disk(self) -> None:
        """Save API cache to JSON file."""
        if not self.api_cache:
            self.logger.debug("API cache is empty, deleting cache file if exists")
            # Delete cache file to prevent loading stale data on next initialization
            if self.api_cache_file.exists():
                self.api_cache_file.unlink()
                self.logger.info("Deleted empty API cache file: %s", self.api_cache_file)
            return

        def blocking_save() -> None:
            """Synchronous save operation for thread executor."""
            try:
                # Ensure directory exists
                ensure_directory(str(self.api_cache_file.parent))

                # Serialize cache data
                def serialize_model(model: CachedApiResult) -> dict[str, Any]:
                    """Convert CachedApiResult to JSON-serializable dict."""
                    return {
                        "artist": model.artist,
                        "album": model.album,
                        "year": model.year,
                        "source": model.source,
                        "timestamp": model.timestamp,
                        "ttl": model.ttl,
                        "metadata": model.metadata,
                        "api_response": model.api_response,
                    }

                cache_data = {key: serialize_model(result) for key, result in self.api_cache.items()}

                # Write a temporary file beside the cache and swap it in, so a write that breaks halfway leaves the
                # previous file whole: found records are kept for good and live only here
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(self.api_cache_file.parent), suffix=".tmp", delete=False) as tmp_file:
                    temp_path = Path(tmp_file.name)
                try:
                    with temp_path.open("w", encoding="utf-8") as temp_file:
                        json.dump(cache_data, temp_file, indent=2, ensure_ascii=False)
                    temp_path.replace(self.api_cache_file)
                except (OSError, TypeError, ValueError):
                    temp_path.unlink(missing_ok=True)
                    raise

                self.logger.info("API cache saved to %s (%d entries)", self.api_cache_file, len(cache_data))

            except (OSError, TypeError, ValueError) as e:
                self.logger.exception("Failed to save API cache: %s", e)
                raise

        # Run in thread to avoid blocking
        await asyncio.to_thread(blocking_save)

    def _parse_cache_entry(self, key: str, item: Any) -> CachedApiResult | None:
        """Build a cached result from one saved API cache entry.

        Args:
            key: Cache key of the entry
            item: Saved entry

        Returns:
            The cached result, or None when the entry is unusable and is dropped
        """
        # An entry without a records list would fail every lookup of its album, so it is dropped
        response = item.get("api_response") if isinstance(item, dict) else None
        if not isinstance(response, dict) or not isinstance(response.get("records"), list):
            self.logger.warning("Skipping API cache entry %s without records", key)
            return None
        # A record without the shared release fields is from an older format; dropping it fetches it again
        if not all(isinstance(record, dict) and record.keys() >= RELEASE_RECORD_REQUIRED_KEYS for record in response["records"]):
            self.logger.info("Skipping API cache entry %s with records in an older format", key)
            return None
        try:
            return CachedApiResult(
                artist=item["artist"],
                album=item["album"],
                year=item.get("year"),
                source=item["source"],
                timestamp=item.get("timestamp", 0.0),
                ttl=item.get("ttl"),
                metadata=item.get("metadata", {}),
                api_response=response,
            )
        except (KeyError, ValueError, TypeError) as e:
            self.logger.warning("Skipping invalid API cache entry %s: %s", key, e)
            return None

    async def _load_api_cache(self) -> None:
        """Load API cache from JSON file."""

        def blocking_load() -> dict[str, CachedApiResult]:
            """Synchronous load operation for thread executor."""
            try:
                with self.api_cache_file.open(encoding="utf-8") as file:
                    cache_data = json.load(file)

                cache_entries: dict[str, CachedApiResult] = {}
                for entry_key, item in cache_data.items():
                    if (cached_result := self._parse_cache_entry(entry_key, item)) is not None:
                        cache_entries[entry_key] = cached_result

                self.logger.info("Loaded %d API cache entries from %s", len(cache_entries), self.api_cache_file)
                return cache_entries

            except FileNotFoundError:
                self.logger.info("API cache file does not exist, starting with empty cache")
                return {}
            except (OSError, ValueError) as e:
                self.logger.exception("Error loading API cache file %s: %s", self.api_cache_file, e)
                raise

        # Run in thread to avoid blocking
        loaded_cache = await asyncio.to_thread(blocking_load)
        for key, entry in loaded_cache.items():
            self.api_cache.setdefault(key, entry)

    def emit_track_removed(self, track_id: str, artist: str, album: str) -> None:
        """Emit track removed event for cache invalidation.

        Args:
            track_id: Unique track identifier
            artist: Artist name
            album: Album name
        """
        event = CacheEvent(event_type=CacheEventType.TRACK_REMOVED, track_id=track_id, metadata={"artist": artist, "album": album})
        self.event_manager.emit_event(event)

    def emit_track_modified(self, track_id: str, old_artist: str, old_album: str) -> None:
        """Emit track modified event for cache invalidation.

        Called when user changes artist/album in Music.app. Invalidates cache
        for the OLD artist/album combination since it's now stale.

        Args:
            track_id: Unique track identifier
            old_artist: Previous artist name (before user edit)
            old_album: Previous album name (before user edit)
        """
        event = CacheEvent(event_type=CacheEventType.TRACK_MODIFIED, track_id=track_id, metadata={"artist": old_artist, "album": old_album})
        self.event_manager.emit_event(event)

    async def shutdown(self) -> None:
        """Gracefully shutdown background tasks.

        Waits for all pending background tasks to complete, handling
        any exceptions that may occur during task execution.
        """
        # Set flag first to prevent new tasks from being scheduled during shutdown
        self._shutting_down = True

        if not self._background_tasks:
            self.logger.debug("ApiCacheService shutdown complete (no pending tasks)")
            return

        self.logger.debug(
            "Shutting down ApiCacheService with %d pending tasks",
            len(self._background_tasks),
        )

        # Wait for all tasks, capturing exceptions
        await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()

        self.logger.debug("ApiCacheService shutdown complete")

    def get_stats(self) -> dict[str, Any]:
        """Get API cache statistics.

        Returns:
            Dictionary containing cache statistics
        """
        found_count = sum(result.ttl is None for result in self.api_cache.values())

        return {
            "total_entries": len(self.api_cache),
            "found": found_count,
            "not_found": len(self.api_cache) - found_count,
            "cache_file": str(self.api_cache_file),
            "cache_file_exists": self.api_cache_file.exists(),
            "not_found_policy": self.cache_config.get_policy(CacheContentType.NEGATIVE_RESULT).ttl_seconds,
        }
