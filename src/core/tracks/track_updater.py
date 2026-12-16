"""Track-level year update operations.

Handles applying year values to tracks with validation, deduplication,
retry logic, and bulk update batching.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.models.track_models import ChangeLogEntry
from core.models.track_status import can_edit_metadata, is_prerelease_status
from core.models.validators import is_empty_year
from core.tracks.track_delta import year_text
from core.tracks.update_executor import FillMissingYear
from core.tracks.year_utils import album_group_artist

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable, Coroutine

    from core.models.track_models import AppConfig
    from core.models.types import TrackDict
    from core.retry_handler import DatabaseRetryHandler
    from core.tracks.track_processor import TrackProcessor


class TrackUpdater:
    """Applies year values to tracks with validation and retry.

    Responsibilities:
    - Collect and validate tracks that need year updates
    - Execute bulk updates with batching and retry
    - Record successful updates in change log
    """

    def __init__(
        self,
        *,
        track_processor: TrackProcessor,
        retry_handler: DatabaseRetryHandler,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        config: AppConfig,
    ) -> None:
        self.track_processor = track_processor
        self.retry_handler = retry_handler
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.config = config

    async def update_tracks_for_album(
        self,
        artist: str,
        album: str,
        *,
        album_tracks: list[TrackDict],
        year: str | FillMissingYear,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        reason: str,
        before_write: Callable[[list[ChangeLogEntry]], None] | None = None,
    ) -> None:
        """Update tracks for a specific album and record changes.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks in the album
            year: Year to set, or a scheduled release whose year can fill blanks
            updated_tracks: List to append updated tracks to
            changes_log: List to append change entries to
            reason: Why the year is written: pipeline, outside_change, lock_restore or recheck (changes_report.csv column)
            before_write: Optional callback to persist candidate changes before writing them

        """
        year_fill = year if isinstance(year, FillMissingYear) else None
        if isinstance(year, FillMissingYear):
            blank_ids = {track.id for track in album_tracks if track.id and not year_text(track.year) and can_edit_metadata(track.track_status)}
            if not blank_ids:
                return
            fresh_tracks = await self.track_processor.fetch_tracks_by_ids(sorted(blank_ids))
            if any(is_prerelease_status(track.track_status) for track in fresh_tracks if track.id in blank_ids):
                year.saw_prerelease = True
                return
            album_tracks = [
                track
                for track in fresh_tracks
                if track.id in blank_ids and not year_text(track.year) and track.album == album and album_group_artist(track) == artist
            ]
            year = year.year
        track_ids, tracks_needing_update = self._collect_tracks_for_update(album_tracks, year)

        if not track_ids:
            self.console_logger.info(
                "All tracks for '%s - %s' already have year %s, skipping update",
                artist,
                album,
                year,
            )
            return

        if before_write is not None and year_fill is None:
            before_write([self._describe_year_change(track, year, artist=artist, album=album, reason=reason) for track in tracks_needing_update])
        updated_ids, _ = await self._apply_year(
            tracks_needing_update, year=year, artist=artist, album=album, year_fill=year_fill, before_write=before_write, reason=reason
        )

        if updated_ids:
            updated = set(updated_ids)
            self.record_successful_updates(
                [track for track in tracks_needing_update if str(track.get("id", "")) in updated],
                year=year,
                artist=artist,
                album=album,
                updated_tracks=updated_tracks,
                changes_log=changes_log,
                reason=reason,
            )

    def _collect_tracks_for_update(
        self,
        album_tracks: list[TrackDict],
        year: str,
    ) -> tuple[list[str], list[TrackDict]]:
        """Collect tracks that need year updates.

        Args:
            album_tracks: List of tracks in the album
            year: Target year to set

        Returns:
            Tuple of (track_ids, tracks_needing_update)

        """
        seen_ids: set[str] = set()
        track_ids: list[str] = []
        tracks_needing_update: list[TrackDict] = []

        for track in album_tracks:
            track_id = self._get_valid_track_id(track, seen_ids)
            if not track_id:
                continue

            seen_ids.add(track_id)

            if not self._can_update_track(track, track_id):
                continue

            current_year = track.get("year", "")
            if self._track_needs_year_update(current_year, year):
                track_ids.append(track_id)
                tracks_needing_update.append(track)
                self.console_logger.debug(
                    "Track %s needs year update from '%s' to '%s'",
                    track_id,
                    current_year or "empty",
                    year,
                )
            else:
                self.console_logger.debug("Track %s already has correct year %s, skipping", track_id, year)

        return track_ids, tracks_needing_update

    @staticmethod
    def _get_valid_track_id(track: TrackDict, seen_ids: set[str]) -> str | None:
        """Get a valid track ID if not already seen.

        Args:
            track: Track to get ID from
            seen_ids: Set of already seen IDs

        Returns:
            Track ID string or None if invalid/duplicate

        """
        track_id_value = track.get("id", "")
        if not track_id_value:
            return None

        track_id = str(track_id_value)
        return None if track_id in seen_ids else track_id

    def _can_update_track(self, track: TrackDict, track_id: str) -> bool:
        """Check if the track can be updated based on its status.

        Args:
            track: Track to check
            track_id: Track ID for logging

        Returns:
            True if track can be updated

        """
        track_status = track.track_status if isinstance(track.track_status, str) else None

        if not can_edit_metadata(track_status):
            self.console_logger.debug(
                "Skipping read-only track %s (status: %s)",
                track_id,
                track_status or "unknown",
            )
            return False

        return True

    @staticmethod
    def _describe_year_change(track: TrackDict, year: str, *, artist: str, album: str, reason: str) -> ChangeLogEntry:
        return ChangeLogEntry(
            timestamp=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"),
            change_type="year_update",
            track_id=track.id,
            artist=artist,
            album_name=album,
            album_artist=artist,
            track_name=track.name,
            year_before_mgu=track.year or "",
            year_set_by_mgu=year,
            reason=reason,
        )

    @classmethod
    def record_successful_updates(
        cls,
        tracks: list[TrackDict],
        *,
        year: str,
        artist: str,
        album: str,
        updated_tracks: list[TrackDict],
        changes_log: list[ChangeLogEntry],
        reason: str = "pipeline",
    ) -> None:
        """Record successful track updates.

        Args:
            tracks: Tracks that were updated
            year: New year value
            artist: Artist name
            album: Album name
            updated_tracks: List to append updated tracks to
            changes_log: List to append change entries to
            reason: Why the year was written (changes_report.csv column)

        """
        for track in tracks:
            change = cls._describe_year_change(track, year, artist=artist, album=album, reason=reason)
            changes_log.append(change)

            # Preserve original year in year_before_mgu (only if not already set)
            if not track.year_before_mgu:
                track.year_before_mgu = change.year_before_mgu

            # Keep the in-memory snapshot aligned
            track.year = year
            track.year_set_by_mgu = year
            # The snapshot update writes every field of the copy back onto the track, so the copy carries the record
            updated_tracks.append(track.copy())

    @staticmethod
    def _track_needs_year_update(current_year: str | int | None, target_year: str) -> bool:
        """Check if a track needs its year updated.

        Args:
            current_year: Current year value (may be None, empty, or string/int)
            target_year: Target year to set

        Returns:
            True if track needs update, False otherwise

        """
        if current_year is None or is_empty_year(current_year):
            return True
        return str(current_year) != target_year

    async def update_album_tracks_bulk_async(
        self,
        tracks: list[TrackDict],
        year: str,
        artist: str,
        album: str,
    ) -> tuple[int, int]:
        """Update year for multiple tracks in bulk.

        Args:
            tracks: List of tracks to update
            year: Year to set
            artist: Artist name for contextual logging
            album: Album name for contextual logging

        Returns:
            Tuple of (successful_count, failed_count)

        """
        updated_ids, failed = await self._apply_year(tracks, year=year, artist=artist, album=album)
        return len(updated_ids), failed

    async def _apply_year(
        self,
        tracks: list[TrackDict],
        *,
        year: str,
        artist: str,
        album: str,
        year_fill: FillMissingYear | None = None,
        before_write: Callable[[list[ChangeLogEntry]], None] | None = None,
        reason: str = "pipeline",
    ) -> tuple[list[str], int]:
        """Write the year to the tracks in concurrent batches.

        Args:
            tracks: Tracks to update
            year: Year to set
            artist: Artist name for contextual logging
            album: Album name for contextual logging
            year_fill: Require Music.app to still report an empty Year and acknowledge any refusal
            before_write: Journal each conditional request before sending it to Music.app
            reason: Reason to record in the changes report

        Returns:
            The ID of each track updated, once per successful update, and the number of updates that failed

        """
        # Extract and validate track IDs
        track_ids = [str(track.get("id", "")) for track in tracks if track.get("id")]
        valid_track_ids = self._validate_track_ids(track_ids, artist=artist, album=album)
        if not valid_track_ids:
            self.console_logger.warning(
                "No valid track IDs to update for %s - %s (input: %d tracks, all IDs empty or invalid)",
                artist,
                album,
                len(tracks),
            )
            return [], len(tracks)

        # Build mapping from track_id to track name for logging
        track_by_id = {track.id: track for track in tracks if track.id}

        # Process in batches
        batch_size = 1 if year_fill is not None else self.config.apple_script_concurrency
        updated_ids: list[str] = []
        failed = 0

        for i in range(0, len(valid_track_ids), batch_size):
            if year_fill is not None and year_fill.saw_prerelease:
                break
            batch = valid_track_ids[i : i + batch_size]
            if year_fill is not None and before_write is not None:
                before_write([self._describe_year_change(track_by_id[batch[0]], year, artist=artist, album=album, reason=reason)])

            # Create update tasks with retry logic
            tasks: list[Coroutine[Any, Any, bool]] = []
            for track_id in batch:
                task = self._update_track_with_retry(
                    track_id=track_id,
                    new_year=year,
                    original_artist=artist,
                    original_album=album,
                    original_track=track_by_id[track_id].name,
                    year_fill=year_fill,
                )
                tasks.append(task)

            # Execute batch
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # BaseException: a cancelled update comes back as a CancelledError, which is truthy and would count as a success
            for index, result in enumerate(results):
                if isinstance(result, BaseException):
                    failed += 1
                    track_id_in_batch = batch[index] if index < len(batch) else "unknown"
                    self.error_logger.error(
                        "Failed to update track %s (artist=%s, album=%s, year=%s): %s: %s",
                        track_id_in_batch,
                        artist,
                        album,
                        year,
                        type(result).__name__,
                        result,
                        exc_info=result,
                    )
                elif result:
                    updated_ids.append(batch[index])
                else:
                    failed += 1

        # Log summary
        self.console_logger.info(
            "Year update results: %d successful, %d failed",
            len(updated_ids),
            failed,
        )

        return updated_ids, failed

    async def _update_track_with_retry(
        self,
        track_id: str,
        new_year: str,
        *,
        original_artist: str | None = None,
        original_album: str | None = None,
        original_track: str | None = None,
        year_fill: FillMissingYear | None = None,
    ) -> bool:
        """Update a track's year with retry logic via DatabaseRetryHandler.

        A non-boolean retry result raises TypeError before the batch counts the update.

        Args:
            track_id: Track ID to update
            new_year: Year to set
            original_artist: Artist name for contextual logging
            original_album: Album name for contextual logging
            original_track: Track name for contextual logging
            year_fill: Require Music.app to still report an empty Year and acknowledge any refusal

        Returns:
            True if successful, False otherwise

        """

        async def _do_update() -> bool:
            if year_fill is not None:
                update_success = await self.track_processor.update_executor.update_track_async(
                    track_id=track_id,
                    new_year=new_year,
                    original_artist=original_artist,
                    original_album=original_album,
                    original_track=original_track,
                    year_fill=year_fill,
                )
            else:
                update_success = await self.track_processor.update_track_async(
                    track_id=track_id,
                    new_year=new_year,
                    original_artist=original_artist,
                    original_album=original_album,
                    original_track=original_track,
                )
            if not update_success:
                self.console_logger.debug(
                    "Update returned False for track %s (no-change or unsupported)",
                    track_id,
                )
                return False
            return True

        try:
            retry_result = await self.retry_handler.execute_with_retry(
                _do_update,
                f"track_update:{track_id}",
            )
            return self._validate_retry_result(retry_result, track_id=track_id)
        except (OSError, ValueError, RuntimeError):
            # All retries exhausted
            self.error_logger.exception(
                "Failed to update year for track %s (artist=%s, album=%s, year=%s) after all retry attempts",
                track_id,
                original_artist or "unknown",
                original_album or "unknown",
                new_year,
            )
            return False
        finally:
            if year_fill is not None and track_id in year_fill.refused_ids and year_fill.acknowledge_skip is not None:
                year_fill.acknowledge_skip(track_id)

    @staticmethod
    def _validate_retry_result(result: object, *, track_id: str) -> bool:
        """Reject invalid retry results before the batch counts an update as successful."""
        if not isinstance(result, bool):
            message = f"execute_with_retry returned {type(result).__name__}, expected bool (track_id={track_id})"
            raise TypeError(message)
        return result

    def _validate_track_ids(
        self,
        track_ids: list[str],
        *,
        artist: str,
        album: str,
    ) -> list[str]:
        """Validate track IDs before bulk update.

        Args:
            track_ids: List of track IDs to validate
            artist: Artist name for contextual logging
            album: Album name for contextual logging

        Returns:
            List of valid track IDs

        """
        if not track_ids:
            return []

        valid_ids = [track_id for track_id in track_ids if track_id and str(track_id).strip()]

        if len(valid_ids) < len(track_ids):
            self.console_logger.warning(
                "Filtered out %d invalid track IDs for %s - %s (empty or whitespace)",
                len(track_ids) - len(valid_ids),
                artist,
                album,
            )

        return valid_ids
