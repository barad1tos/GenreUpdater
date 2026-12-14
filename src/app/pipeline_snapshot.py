"""Pipeline Snapshot Manager.

Manages track snapshots during pipeline execution for efficient delta processing.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from core.tracks.track_delta import carry_tool_record, year_text

if TYPE_CHECKING:
    import logging
    from collections.abc import Iterable
    from datetime import datetime

    from core.models.protocols import LibrarySnapshotServiceProtocol
    from core.models.track_models import ChangeLogEntry, TrackDict
    from core.tracks.track_delta import TrackDelta
    from core.tracks.track_processor import TrackProcessor


class PipelineSnapshotManager:
    """Manages track snapshots during pipeline execution.

    Maintains an in-memory cache of tracks for efficient updates during
    the pipeline run, avoiding repeated fetches from Music.app.

    Args:
        track_processor: Processor for fetching tracks by ID.
        console_logger: Logger for console output.

    """

    def __init__(
        self,
        track_processor: TrackProcessor,
        console_logger: logging.Logger,
    ) -> None:
        self._track_processor = track_processor
        self._console_logger = console_logger
        self._tracks_snapshot: list[TrackDict] | None = None
        self._tracks_index: dict[str, TrackDict] = {}
        self._captured_library_mtime: datetime | None = None

    def _reset_state(
        self,
        tracks: list[TrackDict] | None,
        library_mtime: datetime | None,
    ) -> None:
        """Reset internal state with new values.

        Args:
            tracks: New tracks snapshot or None to clear.
            library_mtime: Library modification time or None to clear.
        """
        self._tracks_snapshot = tracks
        self._tracks_index = {}
        self._captured_library_mtime = library_mtime

    def reset(self) -> None:
        """Reset cached pipeline tracks before a fresh run."""
        self._reset_state(None, None)

    def set_snapshot(
        self,
        tracks: list[TrackDict],
        *,
        library_mtime: datetime | None = None,
    ) -> None:
        """Store the current pipeline track snapshot for downstream reuse.

        Args:
            tracks: List of tracks to cache.
            library_mtime: Library modification time captured BEFORE fetching tracks.
                This prevents race conditions where new tracks added during fetch
                would be missed but metadata would incorrectly show library as unchanged.
        """
        self._reset_state(tracks, library_mtime)
        for track in tracks:
            if track_id := str(track.get("id", "")):
                self._tracks_index[track_id] = track

    def update_tracks(self, updated_tracks: Iterable[TrackDict]) -> None:
        """Apply field updates from processed tracks to the cached snapshot."""
        if not self._tracks_index:
            return

        for updated in updated_tracks:
            track_id = str(updated.get("id", ""))
            if not track_id:
                continue

            current_track = self._tracks_index.get(track_id)
            if current_track is None:
                continue

            for field, value in updated.model_dump().items():
                try:
                    setattr(current_track, field, value)
                except (AttributeError, TypeError, ValueError):
                    object.__setattr__(current_track, field, value)

    def get_snapshot(self) -> list[TrackDict] | None:
        """Return the currently cached pipeline track snapshot."""
        return self._tracks_snapshot

    def clear(self) -> None:
        """Release cached pipeline track data after finishing the run."""
        self._reset_state(None, None)

    async def persist_to_disk(self) -> bool:
        """Persist the current in-memory snapshot to disk.

        This should be called at the end of the pipeline to ensure
        that genre/year changes are reflected in the disk snapshot.

        Returns:
            True if snapshot was persisted, False if no snapshot available.
        """
        if self._tracks_snapshot is None:
            self._console_logger.debug("No snapshot to persist")
            return False

        try:
            await self._track_processor.cache_manager.update_snapshot(
                self._tracks_snapshot,
                processed_track_ids=[str(t.id) for t in self._tracks_snapshot if t.id],
                library_mtime_override=self._captured_library_mtime,
            )
            self._console_logger.info(
                "Persisted pipeline snapshot to disk (%d tracks)",
                len(self._tracks_snapshot),
            )
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._console_logger.warning("Failed to persist snapshot: %s", exc)
            return False

    async def persist_updates(self, updated_tracks: list[TrackDict]) -> bool:
        """Fold tracks a command wrote into the snapshot on disk, so the next pipeline run does not see them as outside changes.

        Loads the disk snapshot, replaces the written tracks by id and persists; the library mtime is read afresh, since the
        writes are part of the library now.

        Args:
            updated_tracks: Tracks as written, carrying their year record

        Returns:
            True when a snapshot existed and was updated, False when there was none to update
        """
        snapshot_service = self._track_processor.cache_manager.snapshot_service
        on_disk = await snapshot_service.load_snapshot() if snapshot_service is not None else None
        if not on_disk:
            self._console_logger.debug("No disk snapshot to fold %d written tracks into", len(updated_tracks))
            return False
        self.set_snapshot(on_disk)
        self.update_tracks(updated_tracks)
        persisted = await self.persist_to_disk()
        self.clear()
        return persisted

    async def persist_pending_years(self, changes: list[ChangeLogEntry]) -> None:
        """Fold pending year records into an existing snapshot without advancing its library scan time."""
        snapshot_service = self._track_processor.cache_manager.snapshot_service
        if not changes or snapshot_service is None or not snapshot_service.is_enabled():
            return
        write = asyncio.create_task(self._save_pending_snapshot(snapshot_service, changes))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # The caller holds the journal lock. Wait for the disk writer before releasing it.
            while not write.done():
                try:
                    await asyncio.wait({write})
                except asyncio.CancelledError:
                    continue
            if not write.cancelled() and (error := write.exception()) is not None:
                self._console_logger.exception("Pending year snapshot write failed during cancellation", exc_info=error)
            raise

    async def _save_pending_snapshot(self, snapshot: LibrarySnapshotServiceProtocol, changes: list[ChangeLogEntry]) -> None:
        tracks = await snapshot.load_snapshot(strict=True) or []
        by_id = {change.track_id: change for change in changes}
        refreshed = not by_id.keys() <= {track.id for track in tracks}
        if refreshed:
            tracks = await self._track_processor.fetch_tracks_in_batches(skip_snapshot_check=True)
            if not by_id.keys() <= {track.id for track in tracks}:
                msg = "Cannot persist pending year changes: refreshed snapshot is missing written tracks"
                raise OSError(msg)
        for track in tracks:
            if (change := by_id.get(track.id)) is not None and (not refreshed or year_text(track.year) == change.year_set_by_mgu):
                track.year_before_mgu = track.year_before_mgu or change.year_before_mgu
                track.year_set_by_mgu = change.year_set_by_mgu
                track.year = change.year_set_by_mgu
        snapshot_hash = await snapshot.save_snapshot(tracks)
        if metadata := await snapshot.get_snapshot_metadata():
            await snapshot.update_snapshot_metadata(replace(metadata, snapshot_hash=snapshot_hash))

    async def merge_smart_delta(
        self,
        snapshot_tracks: list[TrackDict],
        delta: TrackDelta,
    ) -> list[TrackDict] | None:
        """Merge snapshot with Smart Delta changes.

        Args:
            snapshot_tracks: Current snapshot tracks.
            delta: Delta containing new, updated, and removed track IDs.

        Returns:
            Updated list of tracks if successful, otherwise None to indicate
            fallback should be used.
        """
        removed_ids = {str(track_id) for track_id in delta.removed_ids if track_id}
        updated_ids = [str(track_id) for track_id in delta.updated_ids if track_id]
        new_ids = [str(track_id) for track_id in delta.new_ids if track_id]

        # Fetch updated tracks first (these MUST exist - they're in both snapshot and current)
        # Then fetch new tracks (may have been deleted between ID fetch and now)
        fetch_order: list[str] = list(dict.fromkeys(updated_ids + new_ids))

        fetched_map: dict[str, TrackDict]
        if fetch_order:
            fetched_tracks = await self._track_processor.fetch_tracks_by_ids(fetch_order)
            fetched_map = {str(track.id): track for track in fetched_tracks}

            if missing_updated := [track_id for track_id in updated_ids if track_id not in fetched_map]:
                self._console_logger.warning(
                    "Smart Delta missing %d updated tracks (%s); falling back to batch scan",
                    len(missing_updated),
                    ", ".join(missing_updated[:5]),
                )
                return None

            if missing_new := [track_id for track_id in new_ids if track_id not in fetched_map]:
                self._console_logger.info(
                    "Smart Delta: %d new tracks no longer exist (deleted?), skipping them",
                    len(missing_new),
                )
        else:
            fetched_map = {}

        merged_tracks: list[TrackDict] = []
        seen_ids: set[str] = set()

        for track in snapshot_tracks:
            track_id = str(track.id)
            if track_id in removed_ids:
                continue
            fetched = fetched_map.get(track_id)
            merged_tracks.append(carry_tool_record(fetched, track) if fetched is not None else track)
            seen_ids.add(track_id)

        for track_id, track in fetched_map.items():
            if track_id not in seen_ids:
                merged_tracks.append(track)
                seen_ids.add(track_id)

        self._console_logger.info(
            "Smart Delta merged: %d updated, %d new, %d removed tracks",
            len(updated_ids),
            len(new_ids),
            len(removed_ids),
        )

        return merged_tracks
