"""Batch processing for album year updates.

This module handles batch processing of album year updates,
including concurrency control and progress tracking.

Track-level update operations are delegated to TrackUpdater,
and prerelease handling is delegated to PrereleaseHandler.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)

from core.logger import PLAIN_TEXT, get_shared_console
from core.models.cache_types import LockSource, is_lock_year
from core.models.protocols import YearLookupUnavailableError
from core.models.release_record import PlannedRelease
from core.models.track_status import (
    can_edit_metadata,
    filter_available_tracks,
    is_prerelease_status,
)
from core.tracks.track_delta import year_text

from .prerelease_handler import PrereleaseHandler
from .track_updater import TrackUpdater
from .update_executor import FillMissingYear
from .year_determination import YearDeterminator
from .year_drift import DriftDecision, OutsideYearChange, YearDriftDecider, find_outside_changes, summarize_outside_changes
from .year_utils import album_group_artist

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Mapping

    from core.models.protocols import AnalyticsProtocol
    from core.models.track_models import AppConfig, ChangeLogEntry, TrackDict
    from core.retry_handler import DatabaseRetryHandler
    from core.tracks.track_processor import TrackProcessor
    from services.year_locks import YearLockService


_PROGRESS_DESCRIPTION = "Processing albums"


def _create_album_progress() -> Progress:
    """Create a configured Rich Progress instance for album processing."""
    return Progress(
        SpinnerColumn(),
        TextColumn("[cyan]{task.description}[/cyan]"),
        BarColumn(bar_width=30),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=get_shared_console(),
    )


class YearBatchProcessor:
    """Handles batch processing of album years.

    Responsibilities:
    - Batch album processing with rate limiting
    - Sequential and concurrent processing modes
    - Progress tracking and reporting
    - Orchestration of prerelease handling and track updates

    Args:
        year_determinator: Component for determining album years
        track_processor: Processor for track updates
        retry_handler: Retry handler for transient error recovery
        console_logger: Logger for console output
        error_logger: Logger for error messages
        config: Typed application configuration
        analytics: Service for performance tracking
        dry_run: Whether to run in dry-run mode
        year_locks: Albums whose year a person chose; restored, never queried
        drift_decider: Decides a disputed outside change (dialog when someone is at the Mac)
        extract_future_years: Extractor for the year precheck, using YearDeterminator by default
    """

    def __init__(
        self,
        *,
        year_determinator: YearDeterminator,
        track_processor: TrackProcessor,
        retry_handler: DatabaseRetryHandler,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        config: AppConfig,
        analytics: AnalyticsProtocol,
        dry_run: bool = False,
        year_locks: YearLockService,
        drift_decider: YearDriftDecider,
        extract_future_years: Callable[[list[TrackDict]], list[int]] | None = None,
    ) -> None:
        self.year_determinator = year_determinator
        self._extract_future_years = extract_future_years if extract_future_years is not None else YearDeterminator.extract_future_years
        self._year_locks = year_locks
        self._drift_decider = drift_decider
        # Outside changes the run could not judge (providers unreachable): copies at the snapshot's year, so the baseline
        # does not move and the next run sees the change again
        self._held_back_tracks: list[TrackDict] = []
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.config = config
        self.analytics = analytics
        self.dry_run = dry_run
        self._dry_run_actions: list[dict[str, Any]] = []

        self._prerelease_handler = PrereleaseHandler(
            console_logger=console_logger,
            config=config,
            pending_verification=year_determinator.pending_verification,
            prerelease_recheck_days=year_determinator.prerelease_recheck_days,
        )

        self._track_updater = TrackUpdater(
            track_processor=track_processor,
            retry_handler=retry_handler,
            console_logger=console_logger,
            error_logger=error_logger,
            config=config,
        )

    @property
    def held_back_tracks(self) -> list[TrackDict]:
        """Tracks the last run could not judge (providers unreachable), at the snapshot's year; valid right after a run."""
        return list(self._held_back_tracks)

    # Batch strategy

    async def process_albums_in_batches(
        self,
        grouped_albums: dict[tuple[str, str], list[TrackDict]],
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        force: bool = False,
        previous_years: Mapping[str, str] | None = None,
    ) -> None:
        """Process albums in batches with rate limiting.

        Args:
            grouped_albums: Dictionary mapping (artist, album) tuples to lists of tracks.
            updated_tracks: List to append updated tracks to.
            changes_log: List to append change entries to.
            force: If True, bypass skip checks and re-query API for all albums.
            previous_years: Track id → the year the last snapshot held, for tracks whose year changed since (outside changes).

        """
        processing = self.config.year_retrieval.processing
        self._held_back_tracks = []

        batch_size = processing.batch_size
        delay_between_batches = int(processing.delay_between_batches)
        adaptive_delay = processing.adaptive_delay

        album_items = list(grouped_albums.items())
        total_albums = len(album_items)
        if total_albums == 0:
            return

        concurrency_limit = self._determine_concurrency_limit()

        if self._should_use_sequential_processing(adaptive_delay, concurrency_limit):
            await self._process_batches_sequentially(
                album_items,
                batch_size=batch_size,
                delay_between_batches=delay_between_batches,
                total_albums=total_albums,
                updated_tracks=updated_tracks,
                changes_log=changes_log,
                force=force,
                previous_years=previous_years,
            )
            return

        await self._process_batches_concurrently(
            album_items,
            batch_size=batch_size,
            total_albums=total_albums,
            concurrency_limit=concurrency_limit,
            updated_tracks=updated_tracks,
            changes_log=changes_log,
            force=force,
            previous_years=previous_years,
        )

    def _determine_concurrency_limit(self) -> int:
        """Compute concurrency limit based on AppleScript and API limits."""
        api_concurrency = self.config.year_retrieval.rate_limits.concurrent_api_calls
        apple_script_concurrency = self.config.apple_script_concurrency
        return max(1, min(apple_script_concurrency, api_concurrency))

    @staticmethod
    def _should_use_sequential_processing(adaptive_delay: bool, concurrency_limit: int) -> bool:
        """Return True when the legacy sequential mode should remain active."""
        return not adaptive_delay and concurrency_limit == 1

    async def _process_batches_sequentially(
        self,
        album_items: list[tuple[tuple[str, str], list[TrackDict]]],
        *,
        batch_size: int,
        delay_between_batches: int,
        total_albums: int,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        force: bool = False,
        previous_years: Mapping[str, str] | None = None,
    ) -> None:
        """Process albums strictly sequentially with explicit pauses."""
        progress = _create_album_progress()
        with progress:
            task_id = progress.add_task(_PROGRESS_DESCRIPTION, total=total_albums)

            for batch_start in range(0, total_albums, batch_size):
                batch_end = min(batch_start + batch_size, total_albums)

                for album_key, album_tracks in album_items[batch_start:batch_end]:
                    artist_name, album_name = album_key
                    self.console_logger.debug("Processing album '%s - %s'", artist_name, album_name)
                    await self._process_single_album(
                        artist_name,
                        album_name,
                        album_tracks=album_tracks,
                        updated_tracks=updated_tracks,
                        changes_log=changes_log,
                        force=force,
                        previous_years=previous_years,
                    )
                    progress.update(task_id, advance=1)

                if batch_end < total_albums and delay_between_batches > 0:
                    progress.update(task_id, description=f"Waiting {delay_between_batches}s...")
                    await asyncio.sleep(delay_between_batches)
                    progress.update(task_id, description=_PROGRESS_DESCRIPTION)

    async def _process_album_entry(
        self,
        album_entry: tuple[tuple[str, str], list[TrackDict]],
        *,
        semaphore: asyncio.Semaphore,
        progress: Progress,
        task_id: Any,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        force: bool = False,
        previous_years: Mapping[str, str] | None = None,
    ) -> None:
        """Process a single album within concurrency limits and update progress.

        Uses try/finally to ensure progress is always updated, even if
        processing fails. Exceptions are allowed to propagate so they can
        be caught by asyncio.gather in the caller.

        Args:
            album_entry: Tuple of ((artist, album), tracks).
            semaphore: Concurrency limiting semaphore.
            progress: Rich progress instance for UI updates.
            task_id: Progress task ID for this batch.
            updated_tracks: Shared list to append updated tracks to.
            changes_log: Shared list to append change log entries to.
            force: If True, bypass skip checks and re-query APIs.
            previous_years: Track id → the year the last snapshot held, for tracks whose year changed since.

        Raises:
            BaseException: Whatever the album raised, once its outside change is held back for the next run.

        """
        album_key, album_tracks = album_entry
        artist_name, album_name = album_key

        try:
            async with semaphore:
                self.console_logger.debug("Processing album '%s - %s'", artist_name, album_name)
                await self._process_single_album(
                    artist_name,
                    album_name,
                    album_tracks=album_tracks,
                    updated_tracks=updated_tracks,
                    changes_log=changes_log,
                    force=force,
                    previous_years=previous_years,
                )
        except BaseException:
            # The batch carries on without this album; an outside change it had must not be adopted by the snapshot on the way
            self._hold_back(find_outside_changes(album_tracks, previous_years))
            raise
        finally:
            progress.update(task_id, advance=1)

    async def _process_batches_concurrently(
        self,
        album_items: list[tuple[tuple[str, str], list[TrackDict]]],
        *,
        batch_size: int,
        total_albums: int,
        concurrency_limit: int,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        force: bool = False,
        previous_years: Mapping[str, str] | None = None,
    ) -> None:
        """Process albums concurrently with error resilience.

        Uses asyncio.gather with return_exceptions=True so that one album
        failure doesn't crash the entire batch. Failed albums are logged
        but processing continues for remaining albums.

        Args:
            album_items: List of (album_key, tracks) tuples to process.
            batch_size: Number of albums to process in each batch.
            total_albums: Total number of albums for progress tracking.
            concurrency_limit: Maximum concurrent album processing tasks.
            updated_tracks: Shared list to append updated tracks to.
            changes_log: Shared list to append change log entries to.
            force: If True, bypass skip checks and re-query APIs.
            previous_years: Track id → the year the last snapshot held, for tracks whose year changed since.

        """
        semaphore = asyncio.Semaphore(concurrency_limit)

        progress = _create_album_progress()
        with progress:
            task_id = progress.add_task(_PROGRESS_DESCRIPTION, total=total_albums)

            for batch_start in range(0, total_albums, batch_size):
                batch_end = min(batch_start + batch_size, total_albums)
                batch_slice = album_items[batch_start:batch_end]

                # Create tasks for all albums in this batch
                tasks = [
                    self._process_album_entry(
                        album_entry,
                        semaphore=semaphore,
                        progress=progress,
                        task_id=task_id,
                        updated_tracks=updated_tracks,
                        changes_log=changes_log,
                        force=force,
                        previous_years=previous_years,
                    )
                    for album_entry in batch_slice
                ]

                # Use gather with return_exceptions for resilience
                results = await asyncio.gather(*tasks, return_exceptions=True)

                # Log every album that failed, a cancelled one included: shutdown cancels this coroutine,
                # and gather then raises instead of returning, so a CancelledError here is lost work
                for album_entry, result in zip(batch_slice, results, strict=True):
                    if isinstance(result, BaseException):
                        album_key, _ = album_entry
                        artist_name, album_name = album_key
                        album_key, album_tracks = album_entry
                        self.error_logger.warning(
                            "Failed to process album %s/%s (%d tracks, force=%s): %s: %s",
                            artist_name,
                            album_name,
                            len(album_tracks),
                            force,
                            type(result).__name__,
                            result,
                            exc_info=result,
                        )
                        # The error log is a file the console never shows, so the console hears about the album here
                        self.console_logger.warning(
                            "Year processing failed for '%s - %s' (%s); traceback in the error log",
                            artist_name,
                            album_name,
                            type(result).__name__,
                            extra=PLAIN_TEXT,
                        )

    # Album processing pipeline

    async def _process_single_album(
        self,
        artist: str,
        album: str,
        *,
        album_tracks: list[TrackDict],
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        force: bool = False,
        previous_years: Mapping[str, str] | None = None,
    ) -> None:
        """Process a single album for year updates.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks in the album
            updated_tracks: List to append updated tracks to
            changes_log: List to append change entries to
            force: If True, bypass skip checks and re-query API
            previous_years: Track id → the year the last snapshot held, for tracks whose year changed since (outside changes)

        """
        # Handle prerelease tracks: check mode, filter, and mark for verification if needed
        should_continue, editable_tracks = await self._prerelease_handler.handle_prerelease_tracks(artist, album, album_tracks)
        if not should_continue:
            return

        # For albums without prerelease, filter to editable tracks
        if not editable_tracks:
            editable_tracks = [track for track in album_tracks if can_edit_metadata(track.track_status)]

        if not editable_tracks:
            self.console_logger.debug(
                "Skipping album '%s - %s': no editable tracks",
                artist,
                album,
            )
            return

        has_prerelease = any(is_prerelease_status(track.track_status) for track in album_tracks)
        album_tracks = editable_tracks

        self.console_logger.debug("Processing album '%s - %s' with %d tracks", artist, album, len(album_tracks))

        # A person's lock, then a year changed outside the tool, settle the album before any other rule
        if await self._settle_lock_or_outside_change(
            artist, album, album_tracks, previous_years=previous_years, updated_tracks=updated_tracks, changes_log=changes_log
        ):
            return

        # Safety checks (never bypassed by force - these are data integrity guards)
        if await self.year_determinator.check_suspicious_album(artist, album, album_tracks):
            return

        # Check for future years
        future_years = self._extract_future_years(album_tracks)
        if future_years and await self.year_determinator.handle_future_years(artist, album, album_tracks, future_years):
            return

        # Check if we should skip this album (force=True bypasses this)
        should_skip, skip_reason = await self.year_determinator.should_skip_album(album_tracks, artist, album, force=force)
        if should_skip:
            self.console_logger.info("[SKIP] %s - %s: %s", artist, album, skip_reason)
            return

        # Force API query if reissue detection triggered
        force_api = force or skip_reason == "needs_api_verification"

        # Determine the year for this album
        try:
            year = await self.year_determinator.determine_album_year(artist, album, album_tracks, force=force_api)
        except YearLookupUnavailableError:
            # Nothing is known about the album yet, so nothing is recorded; the next run asks the providers again
            self.console_logger.warning("Year lookup unavailable for '%s - %s'; it is retried on the next run", artist, album, extra=PLAIN_TEXT)
            return

        if not year:
            self._handle_no_year_found(artist, album, album_tracks)
            return

        write_year = FillMissingYear(year.year, saw_prerelease=has_prerelease) if isinstance(year, PlannedRelease) else year
        if isinstance(write_year, str) or not write_year.saw_prerelease:
            await self._track_updater.update_tracks_for_album(
                artist,
                album,
                album_tracks=album_tracks,
                year=write_year,
                updated_tracks=updated_tracks,
                changes_log=changes_log,
                reason="pipeline",
            )
        if isinstance(year, PlannedRelease) and isinstance(write_year, FillMissingYear) and write_year.saw_prerelease:
            await self.year_determinator.pending_verification.mark_for_verification(
                artist, album, reason="prerelease", metadata={"planned_release_date": year.release_date.isoformat()}
            )

    async def _settle_lock_or_outside_change(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
        *,
        previous_years: Mapping[str, str] | None,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
    ) -> bool:
        """Restore a locked album, or judge a year changed outside the tool; return True when the album is settled.

        A person's lock wins over every other rule and never goes to the providers. An outside change bypasses the pre-checks:
        an album Apple flipped wholesale has agreeing tracks, which the consistent-skip would hide.
        """
        if (locked_year := self._year_locks.get_locked_year(artist, album)) is not None:
            await self._restore_locked_year(artist, album, album_tracks, locked_year, updated_tracks=updated_tracks, changes_log=changes_log)
            return True
        if outside_changes := find_outside_changes(album_tracks, previous_years):
            await self._judge_outside_changes(artist, album, album_tracks, outside_changes, updated_tracks=updated_tracks, changes_log=changes_log)
            return True
        return False

    async def _restore_locked_year(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
        locked_year: str,
        *,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
    ) -> None:
        """Write the locked year back to the tracks that lost it (reason `lock_restore`); a locked album never goes to the providers."""
        if all(year_text(track.year) == locked_year for track in album_tracks):
            self.console_logger.debug("'%s - %s' is locked at %s and holds it", artist, album, locked_year, extra=PLAIN_TEXT)
            return
        self.console_logger.info("'%s - %s' is locked at %s; restoring it", artist, album, locked_year, extra=PLAIN_TEXT)
        await self._track_updater.update_tracks_for_album(
            artist, album, album_tracks=album_tracks, year=locked_year, updated_tracks=updated_tracks, changes_log=changes_log, reason="lock_restore"
        )

    async def _judge_outside_changes(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
        outside_changes: list[OutsideYearChange],
        *,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
    ) -> None:
        """Ask the providers about a year changed outside the tool.

        Agreement or no answer leaves it, an unreachable or failed lookup holds it back for the next run, and a disagreement goes
        to the decider (a year that cannot be locked goes straight to the providers' year).
        """
        old_year, new_year = summarize_outside_changes(outside_changes)
        self.console_logger.info(
            "Year of '%s - %s' changed outside the tool: %s -> %s on %d of %d tracks",
            artist,
            album,
            old_year or "none",
            new_year or "none",
            len(outside_changes),
            len(album_tracks),
            extra=PLAIN_TEXT,
        )
        try:
            provider_year = await self._providers_verdict(artist, album, album_tracks, new_year)
        except YearLookupUnavailableError:
            # Keep the snapshot at the old year, or the next run would see no change and accept this one silently
            self._hold_back(outside_changes)
            self.console_logger.warning(
                "Year lookup unavailable for '%s - %s'; the outside change is judged on the next run", artist, album, extra=PLAIN_TEXT
            )
            return
        if provider_year is None:
            return
        if not is_lock_year(new_year):
            # A year cleared or mangled outside the tool cannot be kept: a lock at it could never be read back
            self.console_logger.info(
                "The year of '%s - %s' became '%s' outside the tool; writing the providers' %s",
                artist,
                album,
                new_year,
                provider_year,
                extra=PLAIN_TEXT,
            )
            decision = DriftDecision.APPLY
        else:
            decision = await self._drift_decider.decide(artist, album, old_year=old_year, new_year=new_year, provider_year=provider_year)
        if decision is DriftDecision.KEEP:
            try:
                await self._year_locks.lock(artist, album, new_year, source=LockSource.DIALOG)
            except OSError:
                # Without the lock the choice would be forgotten: the snapshot keeps the old year, so the next run asks again
                self._hold_back(outside_changes)
                self.error_logger.exception("The lock on '%s - %s' could not be written", artist, album)
                self.console_logger.warning(
                    "The lock on '%s - %s' could not be written; the change is judged again on the next run", artist, album, extra=PLAIN_TEXT
                )
            return
        await self._track_updater.update_tracks_for_album(
            artist,
            album,
            album_tracks=album_tracks,
            year=provider_year,
            updated_tracks=updated_tracks,
            changes_log=changes_log,
            reason="outside_change",
        )

    def _hold_back(self, outside_changes: list[OutsideYearChange]) -> None:
        """Keep the snapshot at the old year for these tracks, so the next run sees the outside change again."""
        self._held_back_tracks.extend(change.track.copy(year=change.old_year) for change in outside_changes)

    async def _providers_verdict(self, artist: str, album: str, album_tracks: list[TrackDict], new_year: str) -> str | None:
        """Return the providers' year when it disputes `new_year`; None when there is nothing to decide (and say why).

        A lookup no provider could be reached for propagates YearLookupUnavailableError from provider_year.
        """
        provider_year = await self.year_determinator.provider_year(artist, album, album_tracks)
        if provider_year is None:
            self.console_logger.info("No provider year for '%s - %s'; the outside change stands", artist, album, extra=PLAIN_TEXT)
            return None
        if provider_year == new_year:
            self.console_logger.info("Provider verdict matches the new year %s of '%s - %s'", new_year, artist, album, extra=PLAIN_TEXT)
            return None
        return provider_year

    async def write_album_year(
        self,
        artist: str,
        album: str,
        *,
        album_tracks: list[TrackDict],
        year: str | FillMissingYear,
        reason: str,
        before_write: Callable[[list[ChangeLogEntry]], None] | None = None,
    ) -> tuple[list[TrackDict], list[ChangeLogEntry]]:
        """Write `year` to the album's tracks through the pipeline's write path (commands and the pending check use it).

        Args:
            artist: Album artist
            album: Album name
            album_tracks: The album's tracks
            year: The year to write, or a scheduled release whose year can fill blanks
            reason: The changes_report.csv reason
            before_write: Optional callback to persist candidate changes before writing them

        Returns:
            The tracks as written, carrying their year record, and one change entry per track written
        """
        updated_tracks: list[TrackDict] = []
        changes_log: list[ChangeLogEntry] = []
        await self._track_updater.update_tracks_for_album(
            artist,
            album,
            album_tracks=album_tracks,
            year=year,
            updated_tracks=updated_tracks,
            changes_log=changes_log,
            reason=reason,
            before_write=before_write,
        )
        return updated_tracks, changes_log

    def _handle_no_year_found(self, artist: str, album: str, album_tracks: list[TrackDict]) -> None:
        """Handle case when no year could be determined for the album."""
        if available_tracks := filter_available_tracks(album_tracks):
            self.console_logger.warning(
                "Album '%s - %s' has %d available tracks (of %d total) but no year could be determined. "
                "Check API responses or provide year manually.",
                artist,
                album,
                len(available_tracks),
                len(album_tracks),
            )
        else:
            self.console_logger.debug(
                "Skipping '%s - %s' - no year found and no available tracks",
                artist,
                album,
            )

    # Utilities

    @staticmethod
    def group_tracks_by_album(
        tracks: list[TrackDict],
    ) -> dict[tuple[str, str], list[TrackDict]]:
        """Group tracks by album (album_artist, album) key.

        Uses album_artist instead of artist to properly handle collaboration tracks
        where multiple artists appear on the same album.

        Args:
            tracks: List of tracks to group

        Returns:
            Dictionary mapping (album_artist, album) tuples to lists of tracks

        """
        albums: dict[tuple[str, str], list[TrackDict]] = defaultdict(list)
        for track in tracks:
            album_key = (album_group_artist(track), str(track.get("album", "")))
            albums[album_key].append(track)

        return albums

    def get_dry_run_actions(self) -> list[dict[str, Any]]:
        """Get a list of dry-run actions that would have been performed."""
        return self._dry_run_actions

    # Backward compatibility delegation

    async def update_album_tracks_bulk_async(
        self,
        tracks: list[TrackDict],
        year: str,
        artist: str,
        album: str,
    ) -> tuple[int, int]:
        """Update year for multiple tracks. Delegates to TrackUpdater."""
        return await self._track_updater.update_album_tracks_bulk_async(
            tracks=tracks,
            year=year,
            artist=artist,
            album=album,
        )
