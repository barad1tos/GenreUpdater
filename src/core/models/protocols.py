"""Service Protocol Definitions.

This module defines protocols (interfaces) for all service classes to improve
type safety, enable better testing through mocking, and reduce coupling between
layers. These protocols define the public API contract that implementations must follow.

By using protocols instead of concrete classes, we achieve:
- Better decoupling between layers (core doesn't depend on service implementations)
- Easier testing through mock implementations
- Clear API contracts for each service
- Support for multiple implementations (e.g., DryRun variants)
"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    TypeVar,
    runtime_checkable,
)

from core.models.track_models import TrackDict

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Sequence
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

    from rich.console import Console
    from rich.status import Status

    from core.models.cache_types import (
        AlbumCacheEntry,
        LibraryCacheMetadata,
        LibraryDeltaCache,
        PendingAlbumEntry,
    )
    from core.models.release_record import LibraryTracklist, ReleaseRecord, YearLookupResult
    from core.models.track_models import CachedApiResult
    from core.tracks.track_delta import TrackState

# Type variable for generic cached values
T = TypeVar("T")

# Define cacheable types
CacheableValue = str | int | float | bool | dict[str, Any] | list[Any] | list[TrackDict] | TrackDict | None
CacheableKey = str | int


class YearLookupUnavailableError(Exception):
    """No year provider could be reached for an album, so the lookup says nothing about it.

    `get_album_year` raises it instead of answering "no year", so callers neither record the album as unknown nor
    fall back to its library year; the next run asks again. Derives from Exception, not OSError, so the broad
    ``except (OSError, ...)`` handlers along the way never read it as an album without a year.
    """


class YearLookupFailedError(YearLookupUnavailableError):
    """The lookup failed with an error, so it says nothing about the album either.

    Callers that leave an unavailable album for the next run treat a failure the same way; callers that keep a
    verification schedule count it as a failed check rather than as an outage.
    """


@runtime_checkable
class CacheServiceProtocol(Protocol):
    """Protocol defining the interface for cache services.

    This protocol defines methods for both in-memory caching with TTL support
    and persistent CSV-based caching for album information.
    """

    async def initialize(self) -> None:
        """Initialize the cache service, loading any persistent data."""
        ...

    def set(self, key_data: CacheableKey, value: CacheableValue, ttl: int | None = None) -> None:
        """Set a value in the cache with optional TTL.

        Args:
            key_data: Key for the cached value (will be hashed if needed)
            value: Value to cache
            ttl: Time-to-live in seconds (optional)

        """
        ...

    async def set_async(
        self,
        key_data: CacheableKey,
        value: CacheableValue,
        ttl: int | None = None,
    ) -> None:
        """Asynchronously set a value in the cache with optional TTL.

        Args:
            key_data: Key for the cached value (will be hashed if needed)
            value: Value to cache
            ttl: Time-to-live in seconds (optional)

        """
        ...

    async def get_async(
        self,
        key_data: CacheableKey,
        compute_func: Callable[[], asyncio.Future[CacheableValue]] | None = None,
    ) -> CacheableValue:
        """Get a value from cache, optionally computing it if not present.

        Args:
            key_data: Key for the cached value
            compute_func: Optional compute function to calculate value if not cached

        Returns:
            Cached value or computed value from factory, or None if not found

        """
        ...

    def invalidate(self, key_data: CacheableKey) -> None:
        """Invalidate (remove) a specific cache entry.

        Args:
            key_data: Key of the cache entry to invalidate

        """
        ...

    async def clear(self) -> None:
        """Clear all entries from the cache."""
        ...

    async def load_cache(self) -> None:
        """Load persistent cache data from disk once during startup."""
        ...

    async def save_cache(self) -> None:
        """Save cache data to disk for persistence."""
        ...

    async def get_last_run_timestamp(self) -> datetime:
        """Get the timestamp of the last cache run.

        Returns:
            DateTime of last run, or epoch if never run

        """
        ...

    async def get_album_year_from_cache(self, artist: str, album: str) -> str | None:
        """Get cached album year for an artist/album pair.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Cached year string or None if not found

        """
        ...

    async def get_album_year_entry_from_cache(self, artist: str, album: str) -> AlbumCacheEntry | None:
        """Get full album cache entry for an artist/album pair.

        Use this method when you need to check confidence level before trusting cached data.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Full AlbumCacheEntry or None if not found

        """
        ...

    async def store_album_year_in_cache(
        self,
        artist: str,
        album: str,
        year: str,
        confidence: int = 0,
    ) -> None:
        """Store album year in persistent cache.

        Args:
            artist: Artist name
            album: Album name
            year: Year to cache
            confidence: Confidence score 0-100 (higher = more trustworthy)

        """
        ...

    async def invalidate_album_cache(self, artist: str, album: str) -> None:
        """Invalidate cached data for a specific album.

        Args:
            artist: Artist name
            album: Album name

        """
        ...

    async def invalidate_all_albums(self) -> None:
        """Invalidate all album cache entries."""
        ...

    async def sync_cache(self) -> None:
        """Synchronize cache to persistent storage."""
        ...

    async def get_cached_api_result(
        self,
        artist: str,
        album: str,
        source: str,
    ) -> CachedApiResult | None:
        """Get cached API result for an artist/album from a specific source.

        Args:
            artist: Artist name
            album: Album name
            source: API source identifier

        Returns:
            Cached API result or None if not found

        """
        ...

    async def set_cached_api_result(self, artist: str, album: str, *, source: str, records: list[ReleaseRecord]) -> None:
        """Cache a provider's release records for an artist/album.

        Found records are kept for good; an empty list records that the provider found nothing and expires after the
        negative-result TTL. A failed request has no answer and must not be cached.

        Args:
            artist: Artist name
            album: Album name
            source: API source identifier
            records: The provider's release records before scoring, or an empty list
        """
        ...

    async def invalidate_for_track(self, track: TrackDict) -> None:
        """Invalidate caches impacted by a specific track update."""
        ...

    def refresh_track_fingerprints(
        self, tracks: Sequence[TrackDict], locations: dict[str, str], previous_fingerprints: dict[str, str], /
    ) -> dict[str, str]:
        """Compare local track locations and invalidate cached metadata before returning the new fingerprints."""
        ...

    @staticmethod
    def generate_album_key(artist: str, album: str) -> str:
        """Generate a unique key for an artist/album pair.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Unique key string (typically a hash)

        """
        ...


@runtime_checkable
class ExternalApiServiceProtocol(Protocol):
    """Protocol defining the interface for external API services.

    This protocol defines methods for fetching music metadata from external
    sources like MusicBrainz, Last.fm, and Discogs.
    """

    async def initialize(self, force: bool = False) -> None:
        """Initialize the external API service.

        Args:
            force: Force re-initialization even if already initialized

        """
        ...

    async def close(self) -> None:
        """Close all connections and clean up resources."""
        ...

    async def get_album_year(
        self,
        artist: str,
        album: str,
        current_library_year: str | None = None,
        *,
        update_pending: bool = True,
        tracklist: LibraryTracklist = (),
        planned_release_only: bool = False,
    ) -> YearLookupResult:
        """Determine the original release year for an album using optimized API calls and revised scoring.

        A lookup that no provider answered raises YearLookupUnavailableError, and one that failed with an error its
        subclass YearLookupFailedError: the year is unknown, so callers must not record the album as yearless or fall
        back to its library year.

        Args:
            artist: Artist name
            album: Album name
            current_library_year: Current year in library (optional)
            update_pending: Whether the lookup owns updates to the pending queue
            tracklist: Library tracks or an async reader used for competing years
            planned_release_only: Confirm a date on or after today without ranking released years or updating the queue.

        Returns:
            Tuple of (year_string, is_definitive, confidence_score, year_scores) where:
            - year_string: Best determined year, a confirmed planned release, or None
            - is_definitive: True if high confidence in the result
            - confidence_score: 0-100 confidence percentage
            - year_scores: Dict mapping each year to its max score from APIs

        """
        ...

    async def get_artist_activity_period(
        self,
        artist_norm: str,
    ) -> tuple[int | None, int | None]:
        """Retrieve the period of activity for an artist from MusicBrainz, with caching.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Tuple of (start_year, end_year) as integers or (None, None) if not found

        """
        ...

    async def get_artist_start_year(
        self,
        artist_norm: str,
    ) -> int | None:
        """Get artist's career start year with caching and fallback.

        Uses MusicBrainz as primary source, iTunes as fallback.
        Results are cached for performance.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Artist's career start year, or None if not found

        """
        ...


@runtime_checkable
class AppleScriptClientProtocol(Protocol):
    """Protocol defining the interface for AppleScript clients.

    This protocol allows both real and dry-run implementations to be used
    interchangeably for executing AppleScript commands.
    """

    apple_scripts_dir: str | None

    async def initialize(self) -> None:
        """Initialize the AppleScript client."""
        ...

    async def run_script(
        self,
        script_name: str,
        arguments: list[str] | None = None,
        *,
        timeout: float | None = None,
        context_artist: str | None = None,
        context_album: str | None = None,
        context_track: str | None = None,
        label: str | None = None,
    ) -> str | None:
        """Run an AppleScript file by name.

        Args:
            script_name: Name of the script file to execute
            arguments: Optional arguments to pass to the script
            timeout: Optional timeout in seconds
            context_artist: Artist name for contextual logging (optional)
            context_album: Album name for contextual logging (optional)
            context_track: Track name for contextual logging (optional)
            label: Custom label for logging (defaults to script_name)

        Returns:
            Script output or None if no output

        """
        ...

    async def fetch_tracks_by_ids(
        self,
        track_ids: list[str],
        batch_size: int = 1000,
        timeout: float | None = None,
    ) -> list[dict[str, str]]:
        """Fetch tracks by their IDs using fetch_tracks_by_ids.applescript.

        Args:
            track_ids: List of track IDs to fetch
            batch_size: Maximum number of IDs per batch (default: 1000)
            timeout: Timeout in seconds for script execution

        Returns:
            List of track dictionaries with metadata

        """
        ...

    async def fetch_all_track_states(self, timeout: float | None = None) -> dict[str, TrackState]:
        """Fetch the year and cloud status of each indexed track in one bulk read.

        Args:
            timeout: Timeout in seconds for script execution.

        Returns:
            Library-ordered mapping from persistent IDs to track states, or an empty mapping if the read failed.

        """
        ...

    async def fetch_all_track_years(self, timeout: float | None = None) -> dict[str, str]:
        """Fetch the persistent ID and year of each indexed track in one bulk read.

        Args:
            timeout: Timeout in seconds for script execution

        Returns:
            Persistent ID → year text ("" when the track has no year); empty when the read failed

        """
        ...

    async def fetch_all_track_ids(self, timeout: float | None = None) -> list[str]:
        """Fetch just track IDs from Music.app (lightweight operation).

        Rescans and cache invalidation use it to tell new and removed tracks apart without fetching full metadata.

        Args:
            timeout: Timeout in seconds for script execution

        Returns:
            List of track ID strings

        """
        ...


@runtime_checkable
class PendingVerificationServiceProtocol(Protocol):
    """Protocol defining the interface for pending verification services.

    This protocol defines methods for managing albums that need manual
    verification or have pending updates.
    """

    async def initialize(self) -> None:
        """Initialize the pending verification service."""
        ...

    async def mark_for_verification(
        self,
        artist: str,
        album: str,
        reason: str = "no_year_found",
        metadata: dict[str, Any] | None = None,
        recheck_days: int | None = None,
    ) -> None:
        """Mark an album for future verification.

        Args:
            artist: Artist name
            album: Album name
            reason: Reason for marking for verification
            metadata: Additional metadata to store
            recheck_days: Optional override for verification interval in days

        """
        ...

    async def remove_from_pending(
        self,
        artist: str,
        album: str,
        *,
        expected_entry: PendingAlbumEntry | None = None,
    ) -> None:
        """Remove an album from pending verification.

        Args:
            artist: Artist name
            album: Album name
            expected_entry: Entry to compare with disk, defaulting to the cached entry.

        """
        ...

    async def record_recheck(
        self, artist: str, album: str, *, strict: bool = False, expected_entry: PendingAlbumEntry | None = None, count_attempt: bool = True
    ) -> None:
        """Record a completed recheck for an album that is still pending.

        Args:
            artist: Artist name
            album: Album name
            strict: Require the queue update to reach disk before acknowledging the recheck.
            expected_entry: Entry to compare with disk, defaulting to the cached entry.
            count_attempt: Increment the count as well as scheduling the next check.

        """
        ...

    async def get_entry(
        self,
        artist: str,
        album: str,
    ) -> PendingAlbumEntry | None:
        """Get pending entry for artist/album if exists.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            PendingAlbumEntry if found, None otherwise.

        """
        ...

    def hold_current_entry(self, entry: PendingAlbumEntry) -> AbstractAsyncContextManager[bool]:
        """Block queue writes while the selected entry is current."""
        ...

    async def get_attempt_count(
        self,
        artist: str,
        album: str,
    ) -> int:
        """Get current verification attempt count for an album.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Number of verification attempts made (0 if not in pending list).

        """
        ...

    async def is_verification_needed(
        self,
        artist: str,
        album: str,
    ) -> bool:
        """Check if an album needs verification now.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            True if the verification period has elapsed, False otherwise.

        """
        ...

    async def get_all_pending_albums(
        self,
    ) -> list[PendingAlbumEntry]:
        """Get all pending albums.

        Returns:
            List of PendingAlbumEntry objects

        """
        ...

    async def get_verification_batch(self, *, force: bool = False) -> tuple[list[PendingAlbumEntry], int]:
        """Select albums from a single view of the queue.

        Args:
            force: Include albums whose recheck date is in the future.

        Returns:
            Selected entries in queue order and the total number of pending entries.

        """
        ...

    async def generate_problematic_albums_report(
        self,
        min_attempts: int = 3,
    ) -> int | None:
        """Generate report of albums that failed to get year after multiple attempts.

        Args:
            min_attempts: Minimum number of attempts to consider problematic

        Returns:
            Number of problematic albums found, or None if the report could not be saved.

        """
        ...

    async def should_auto_verify(self) -> bool:
        """Check if automatic pending verification should run.

        Returns True if:
        - auto_verify_days has passed since last verification
        - No previous verification exists
        - auto_verify_days > 0 (feature enabled)

        Returns:
            True if auto-verify should run, False otherwise.

        """
        ...

    async def update_verification_timestamp(self) -> None:
        """Update the last pending verification timestamp file."""
        ...


@runtime_checkable
class RateLimiterProtocol(Protocol):
    """Protocol defining the interface for rate limiting services.

    This protocol ensures API calls respect rate limits and prevent
    overwhelming external services.
    """

    async def acquire(self) -> float:
        """Acquire permission to make a request.

        Returns:
            Wait time before the request was allowed

        """
        ...

    def release(self) -> None:
        """Release a request slot (for cleanup/error cases)."""
        ...

    def get_stats(self) -> dict[str, Any]:
        """Get rate limiter statistics.

        Returns:
            Dictionary containing rate limit statistics

        """
        ...


@runtime_checkable
class LibrarySnapshotServiceProtocol(Protocol):
    """Protocol for library snapshot and delta cache operations.

    Defines the interface that core/ uses to interact with snapshot persistence,
    avoiding a direct dependency on the concrete LibrarySnapshotService in services/.
    """

    async def load_snapshot(self, *, strict: bool = False) -> list[TrackDict] | None:
        """Load tracks from persisted snapshot."""
        ...

    async def save_snapshot(self, tracks: Sequence[TrackDict]) -> str:
        """Persist snapshot and return its hash."""
        ...

    async def is_snapshot_valid(self) -> bool:
        """Check whether snapshot meets freshness and integrity requirements."""
        ...

    async def get_snapshot_metadata(self) -> LibraryCacheMetadata | None:
        """Load snapshot metadata."""
        ...

    async def update_snapshot_metadata(self, metadata: LibraryCacheMetadata) -> None:
        """Persist snapshot metadata."""
        ...

    async def load_delta(self) -> LibraryDeltaCache | None:
        """Load delta cache."""
        ...

    async def save_delta(self, delta: LibraryDeltaCache) -> None:
        """Persist delta cache."""
        ...

    async def get_library_mtime(self) -> datetime:
        """Return modification time of the music library file."""
        ...

    def is_enabled(self) -> bool:
        """Check if snapshot service is enabled."""
        ...

    def is_delta_enabled(self) -> bool:
        """Check if delta tracking is enabled."""
        ...


@runtime_checkable
class TrackProcessorProtocol(Protocol):
    """Protocol defining the interface for track processor operations.

    This protocol allows components like ArtistRenamer to depend on an abstract
    interface rather than the concrete TrackProcessor implementation, enabling
    easier testing with mock/stub implementations.
    """

    async def update_artist_async(
        self,
        track: TrackDict,
        new_artist_name: str,
        *,
        original_artist: str | None = None,
        update_album_artist: bool = True,
    ) -> bool:
        """Update the artist name for a track.

        Args:
            track: Track to update
            new_artist_name: New artist name to set
            original_artist: Original artist name for logging (optional)
            update_album_artist: Whether to also update album artist field

        Returns:
            True if the update was successful, False otherwise

        """
        ...


@runtime_checkable
class AnalyticsProtocol(Protocol):
    """Protocol for analytics services providing performance tracking.

    Defines the contract for executing wrapped function calls
    (sync and async) with analytics instrumentation, and batch mode
    for suppressing console output during heavy processing.
    """

    async def execute_async_wrapped_call(
        self,
        func: Callable[..., Any],
        event_type: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Execute an async function with analytics tracking.

        Args:
            func: Async function to execute
            event_type: Type of event for tracking
            *args: Function arguments
            **kwargs: Function keyword arguments

        Returns:
            Result of the wrapped function call

        """
        ...

    def execute_sync_wrapped_call(
        self,
        func: Callable[..., Any],
        event_type: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Execute a sync function with analytics tracking.

        Args:
            func: Sync function to execute
            event_type: Type of event for tracking
            *args: Function arguments
            **kwargs: Function keyword arguments

        Returns:
            Result of the wrapped function call

        """
        ...

    def batch_mode(
        self,
        message: str = "Processing...",
        console: Console | None = None,
    ) -> AbstractAsyncContextManager[Status]:
        """Context manager that suppresses console logging and shows a spinner.

        Args:
            message: Message to display next to the spinner
            console: Optional Rich Console instance

        Returns:
            Async context manager yielding a Rich Status object

        """
        ...
