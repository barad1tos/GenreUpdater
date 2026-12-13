"""Batch track fetching module.

This module handles fetching tracks from Music.app in batches to avoid
timeouts when processing large libraries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from core.logger import get_shared_console
from core.models.metadata_utils import parse_tracks
from core.tracks.track_delta import LINE_SEPARATOR
from core.apple_script_names import EMPTY_TRACK_PAGE, FETCH_TRACKS, NO_TRACKS_FOUND

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Sequence

    from core.models.protocols import AnalyticsProtocol, AppleScriptClientProtocol, CacheServiceProtocol
    from core.models.track_models import AppConfig, TrackDict


class SnapshotPersister(Protocol):
    """Saves fetched tracks as the library snapshot; a full scan also stamps the snapshot's scan times."""

    async def __call__(self, tracks: list[TrackDict], processed_track_ids: Sequence[str] | None = None, *, full_scan: bool) -> None:
        """Persist the tracks."""


# Maximum consecutive parse failures before aborting batch processing
MAX_CONSECUTIVE_PARSE_FAILURES = 3


class BatchTrackFetcher:
    """Fetches tracks from Music.app in batches.

    This class handles:
    - Batch-based track fetching to avoid AppleScript timeouts
    - Parse failure tracking and recovery
    - Caching and snapshot persistence of fetched tracks

    Args:
        ap_client: AppleScript client for Music.app communication
        cache_service: Cache service for storing fetched tracks
        console_logger: Logger for info/debug messages
        error_logger: Logger for error messages
        config: Typed application configuration
        track_validator: Callback to validate tracks for security
        artist_processor: Async callback to process artist renames
        snapshot_loader: Async callback to load tracks from snapshot
        snapshot_persister: Async callback to persist tracks to snapshot; `full_scan` says the whole library was read
        can_use_snapshot: Callback to check if snapshot can be used
        missed_track_fetcher: Async callback to fetch parsed, not yet validated tracks by persistent ID
        dry_run: Whether running in dry-run mode
        analytics: Optional analytics instance for batch mode logging
    """

    def __init__(
        self,
        ap_client: AppleScriptClientProtocol,
        cache_service: CacheServiceProtocol,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        config: AppConfig,
        *,
        track_validator: Callable[[list[TrackDict]], list[TrackDict]],
        artist_processor: Callable[[list[TrackDict]], Awaitable[None]],
        snapshot_loader: Callable[[], Awaitable[list[TrackDict] | None]],
        snapshot_persister: SnapshotPersister,
        can_use_snapshot: Callable[[str | None], bool],
        missed_track_fetcher: Callable[[list[str]], Awaitable[list[TrackDict]]],
        dry_run: bool = False,
        analytics: AnalyticsProtocol | None = None,
    ) -> None:
        self.ap_client = ap_client
        self.cache_service = cache_service
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.config = config
        self._track_validator = track_validator
        self._artist_processor = artist_processor
        self._snapshot_loader = snapshot_loader
        self._snapshot_persister = snapshot_persister
        self._can_use_snapshot = can_use_snapshot
        self._missed_track_fetcher = missed_track_fetcher
        # Ids the last library read returned but validation rejected: read, though not usable
        self.rejected_ids: set[str] = set()
        self.dry_run = dry_run
        self.analytics = analytics

    async def fetch_all_tracks(
        self,
        batch_size: int = 500,
        *,
        skip_snapshot_check: bool = False,
    ) -> list[TrackDict]:
        """Fetch all tracks from Music.app in batches.

        Args:
            batch_size: Number of tracks to fetch per batch
            skip_snapshot_check: Skip snapshot validation (used when already validated upstream)

        Returns:
            List of all track dictionaries
        """
        # Try loading from snapshot first
        if not skip_snapshot_check and self._can_use_snapshot(None):
            snapshot_tracks = await self._snapshot_loader()
            if snapshot_tracks is not None:
                self.console_logger.info(
                    "\u2713 Loaded %d tracks from snapshot cache; skipping batch fetch",
                    len(snapshot_tracks),
                )
                return snapshot_tracks

        # Snapshot not available - proceed with batch processing
        self.rejected_ids = set()
        all_tracks = await self._fetch_tracks_in_batches(batch_size)
        library_ids = await self.ap_client.fetch_all_track_ids()
        missed_tracks, whole_library = await self._fetch_missed_tracks(all_tracks, library_ids)
        all_tracks += missed_tracks
        if self.rejected_ids:
            all_tracks = [track for track in all_tracks if str(track.id) not in self.rejected_ids]
        if library_ids:
            # Pages span separate reads. Keep one current row per ID in live order.
            tracks_by_id = {str(track.id): track for track in all_tracks}
            all_tracks = [tracks_by_id[track_id] for track_id in library_ids if track_id in tracks_by_id]

        # Cache and persist results
        await self._cache_and_persist_results(all_tracks, full_scan=whole_library)

        return all_tracks

    async def _fetch_missed_tracks(self, batched_tracks: list[TrackDict], library_ids: list[str]) -> tuple[list[TrackDict], bool]:
        """Fetch the tracks Music.app lists that no batch returned.

        The library can change between pages, and a failed page can leave tracks unread.
        Reading those tracks by persistent ID recovers missing rows before saving the snapshot.

        Args:
            batched_tracks: Tracks the batches returned
            library_ids: Current library IDs in native order

        Returns:
            The missed tracks, and whether every track Music.app lists was read
        """
        if not library_ids:
            self.error_logger.warning(
                "Music.app listed no track ids, so the library read cannot be checked; its snapshot does not count as a full scan"
            )
            return [], False
        read_ids = {str(track.id) for track in batched_tracks} | self.rejected_ids
        missed_ids = [track_id for track_id in library_ids if track_id not in read_ids]
        missed_tracks: list[TrackDict] = []
        if missed_ids:
            self.console_logger.info("Batches missed %d tracks Music.app lists; fetching them by persistent ID", len(missed_ids))
            missed_tracks = await self._validate_and_process(await self._missed_track_fetcher(missed_ids))
        read_ids = {str(track.id) for track in missed_tracks} | self.rejected_ids
        unread_ids = sorted(set(missed_ids) - read_ids)
        if unread_ids:
            self.error_logger.warning(
                "Library read is incomplete (%d of %d listed tracks unread, e.g. %s); its snapshot does not count as a full scan",
                len(unread_ids),
                len(library_ids),
                ", ".join(unread_ids[:10]),
            )
        return missed_tracks, not unread_ids

    async def _validate_and_process(self, tracks: list[TrackDict]) -> list[TrackDict]:
        """Validate tracks, remember each ID's latest validation result, and process accepted rows."""
        validated_tracks = self._track_validator(tracks)
        self.rejected_ids.update(str(track.id) for track in tracks)
        self.rejected_ids.difference_update(str(track.id) for track in validated_tracks)
        await self._artist_processor(validated_tracks)
        return validated_tracks

    async def _fetch_tracks_in_batches(self, batch_size: int) -> list[TrackDict]:
        """Execute the batch fetching loop.

        Args:
            batch_size: Number of tracks per batch

        Returns:
            List of all fetched and validated tracks
        """
        # Use analytics batch_mode if available (suppresses per-call logging)
        if self.analytics is not None:
            return await self._fetch_tracks_in_batches_with_analytics(batch_size)
        return await self._fetch_tracks_in_batches_raw(batch_size)

    async def _fetch_tracks_in_batches_with_analytics(self, batch_size: int) -> list[TrackDict]:
        """Batch fetch with analytics batch_mode (suppresses per-call console logs)."""
        if self.analytics is None:
            msg = "analytics must be initialized before batch track fetching"
            raise RuntimeError(msg)

        all_tracks: list[TrackDict] = []
        offset = 1
        batch_number = 0
        consecutive_failures = 0

        async with self.analytics.batch_mode("Fetching library...") as status:
            while True:
                batch_number += 1
                status.update(f"[cyan]Fetching library... (batch {batch_number}, {len(all_tracks)} tracks)[/cyan]")

                result = await self._process_single_batch(batch_number, offset, batch_size, consecutive_failures)
                if result is None:
                    break

                tracks, new_offset, new_failures, should_continue = result
                all_tracks.extend(tracks)
                offset = new_offset
                consecutive_failures = new_failures

                status.update(f"[cyan]Fetching library... (batch {batch_number}, {len(all_tracks)} tracks)[/cyan]")

                if not should_continue:
                    break

        self.console_logger.info(
            "Batch processing completed: %d batches processed, %d total tracks fetched",
            batch_number,
            len(all_tracks),
        )
        return all_tracks

    async def _fetch_tracks_in_batches_raw(self, batch_size: int) -> list[TrackDict]:
        """Batch fetch with raw Rich status (fallback when analytics unavailable)."""
        all_tracks: list[TrackDict] = []
        offset = 1
        batch_number = 0
        consecutive_failures = 0

        console = get_shared_console()
        with console.status("[cyan]Fetching library...[/cyan]") as status:
            while True:
                batch_number += 1
                status.update(f"[cyan]Fetching library... (batch {batch_number}, {len(all_tracks)} tracks)[/cyan]")

                result = await self._process_single_batch(batch_number, offset, batch_size, consecutive_failures)
                if result is None:
                    break

                tracks, new_offset, new_failures, should_continue = result
                all_tracks.extend(tracks)
                offset = new_offset
                consecutive_failures = new_failures

                status.update(f"[cyan]Fetching library... (batch {batch_number}, {len(all_tracks)} tracks)[/cyan]")

                if not should_continue:
                    break

        self.console_logger.info(
            "Batch processing completed: %d batches processed, %d total tracks fetched",
            batch_number,
            len(all_tracks),
        )
        return all_tracks

    async def _process_single_batch(
        self,
        batch_number: int,
        offset: int,
        batch_size: int,
        consecutive_failures: int,
    ) -> tuple[list[TrackDict], int, int, bool] | None:
        """Process a single batch and return results.

        Args:
            batch_number: Current batch number for logging
            offset: Starting offset for this batch
            batch_size: Number of tracks to fetch per batch
            consecutive_failures: Count of consecutive parse failures before this batch

        Returns:
            Tuple of (tracks, new_offset, new_failures, should_continue) or None to stop
        """
        try:
            batch_result = await self._fetch_and_validate_batch(batch_number, offset, batch_size)
            if batch_result is None:
                return None

            validated_tracks, should_continue, parse_failed = batch_result

            new_failures, should_continue_loop = self._update_failure_counter(
                consecutive_failures,
                parse_failed,
                batch_number,
            )
            if not should_continue_loop:
                return None

            new_offset = offset + batch_size
            return validated_tracks, new_offset, new_failures, should_continue

        except (OSError, ValueError, RuntimeError) as error:
            self.error_logger.exception(
                "Error in batch %d (offset=%d): %s",
                batch_number,
                offset,
                error,
            )
            return None

    async def _fetch_and_validate_batch(
        self,
        batch_number: int,
        offset: int,
        batch_size: int,
    ) -> tuple[list[TrackDict], bool, bool] | None:
        """Fetch and validate a single batch of tracks.

        Args:
            batch_number: Current batch number for logging
            offset: Starting offset for this batch
            batch_size: Number of tracks to fetch

        Returns:
            Tuple of (validated_tracks, should_continue, parse_failed) or None if end/error
        """
        args = ["", str(offset), str(batch_size)]  # empty artist, offset, limit

        raw_output = (
            await self.ap_client.run_script(
                FETCH_TRACKS,
                args,
                timeout=300,  # 5 minutes per batch
            )
            or ""
        )

        if not raw_output:
            self.console_logger.info("Batch %d returned empty result, assuming end of tracks", batch_number)
            return None

        # Check for AppleScript status codes
        if raw_output.startswith("ERROR:"):
            if "OFFSET_OUT_OF_BOUNDS" in raw_output:
                self.console_logger.debug(
                    "Batch %d: offset exceeds library size, all tracks fetched (%s)",
                    batch_number,
                    raw_output,
                )
                return None
            self.error_logger.error("Batch %d AppleScript error: %s", batch_number, raw_output)
            return None
        marker = raw_output.rstrip("\r\n")
        if marker == NO_TRACKS_FOUND:
            self.console_logger.info("Batch %d: no tracks found", batch_number)
            return None
        if marker == EMPTY_TRACK_PAGE:
            self.console_logger.debug("Batch %d: page has no eligible tracks, continuing", batch_number)
            return [], True, False

        # Parse the batch
        batch_tracks = parse_tracks(raw_output, self.error_logger)

        if not batch_tracks:
            raw_row_count = self._count_raw_track_rows(raw_output)
            if raw_row_count == 0:
                self.console_logger.info("Batch %d contained no raw track rows, assuming end", batch_number)
                return None

            self.error_logger.warning(
                "Batch %d produced %d raw rows but none parsed successfully",
                batch_number,
                raw_row_count,
            )
            return [], True, True  # Empty tracks, should continue, parse failed

        # Validate and process tracks
        validated_tracks = await self._validate_and_process(batch_tracks)

        self.console_logger.info(
            "Batch %d: fetched %d tracks, validated %d/%d",
            batch_number,
            len(batch_tracks),
            len(validated_tracks),
            len(batch_tracks),
        )

        # Check if we should continue (batch might be smaller due to filtering)
        should_continue = True
        if len(batch_tracks) < batch_size:
            self.console_logger.info(
                "Batch %d returned %d < %d tracks (some tracks filtered by AppleScript), continuing...",
                batch_number,
                len(batch_tracks),
                batch_size,
            )

        return validated_tracks, should_continue, False

    @staticmethod
    def _count_raw_track_rows(raw_output: str) -> int:
        """Count the number of raw track rows in AppleScript output.

        Args:
            raw_output: Raw AppleScript output string

        Returns:
            Number of track rows (separated by record separator)
        """
        if not raw_output:
            return 0
        rows = raw_output.strip().split(LINE_SEPARATOR)
        return len([row for row in rows if row.strip()])

    def _update_failure_counter(
        self,
        consecutive_failures: int,
        parse_failed: bool,
        batch_number: int,
    ) -> tuple[int, bool]:
        """Update parse failure tracking and determine if processing should continue.

        Args:
            consecutive_failures: Current count of consecutive failures
            parse_failed: Whether the current batch failed to parse
            batch_number: Current batch number for logging

        Returns:
            Tuple of (updated_failure_count, should_continue)
        """
        if not parse_failed:
            return 0, True

        updated_failures = consecutive_failures + 1
        self.error_logger.warning(
            "Parse failure %d/%d for batch %d",
            updated_failures,
            MAX_CONSECUTIVE_PARSE_FAILURES,
            batch_number,
        )

        if updated_failures >= MAX_CONSECUTIVE_PARSE_FAILURES:
            self.error_logger.error(
                "Aborting batch processing: %d consecutive parse failures indicate systematic issue",
                updated_failures,
            )
            return updated_failures, False

        return updated_failures, True

    async def _cache_and_persist_results(self, tracks: list[TrackDict], *, full_scan: bool) -> None:
        """Cache fetched tracks in memory and persist to snapshot on disk.

        Args:
            tracks: List of fetched tracks to cache and persist
            full_scan: Whether the tracks are the whole library, which stamps the snapshot's scan times
        """
        await self.cache_service.set_async("tracks_all", tracks)
        self.console_logger.info("Cached %d tracks for key: tracks_all", len(tracks))

        should_persist = tracks and self._can_use_snapshot(None) and not self.dry_run
        if not should_persist:
            return

        try:
            track_ids = [track.id for track in tracks]
            await self._snapshot_persister(tracks, track_ids, full_scan=full_scan)
        except (OSError, TypeError, ValueError) as error:
            self.error_logger.warning("Failed to persist library snapshot after batch fetch: %s", error)
