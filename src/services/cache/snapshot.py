"""Persistent library snapshot and delta cache management."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.models.protocols import AppleScriptClientProtocol
    from core.models.track_models import AppConfig, LibrarySnapshotConfig

from core.logger import ensure_directory
from core.models.cache_types import SNAPSHOT_VERSION, LibraryCacheMetadata, LibraryDeltaCache
from core.models.track_models import TrackDict
from core.tracks.track_delta import TrackDelta, find_changed_years, has_status_changed
from services.cache.json_utils import dumps_json, loads_json, loads_json_object

JSON_SUFFIX: str = ".json"
GZIP_SUFFIX: str = ".json.gz"
FORCE_SCAN_INTERVAL_DAYS: int = 7


def _utc_now_naive() -> datetime:
    """Return naive UTC datetime for consistent comparisons.

    Intentionally naive: all snapshot timestamps use naive UTC so that
    comparisons with library mtime (also stripped to naive UTC) are consistent.
    """
    return datetime.now(UTC).replace(tzinfo=None)


class LibrarySnapshotService:
    """Service providing persistent library snapshot and delta caching."""

    def __init__(self, config: AppConfig, logger: logging.Logger | None = None, *, enabled: bool = True) -> None:
        self.config = config
        self.logger = logger or logging.getLogger(__name__)

        snapshot_cfg = config.caching.library_snapshot
        self.enabled = enabled and snapshot_cfg.enabled
        self.delta_enabled = snapshot_cfg.delta_enabled
        self.compress = snapshot_cfg.compress
        self.max_age = timedelta(hours=snapshot_cfg.max_age_hours)
        self.compress_level = min(max(snapshot_cfg.compress_level, 1), 9)

        self._base_cache_path = self._resolve_cache_file_path(config, snapshot_cfg)
        self._metadata_path = self._base_cache_path.with_suffix(".meta.json")
        self._delta_path = self._base_cache_path.parent / "library_delta.json"
        self._music_library_path = self._resolve_music_library_path(config)

        # Lock to prevent concurrent snapshot writes
        self._write_lock = asyncio.Lock()

    async def initialize(self) -> None:
        """Ensure directories exist and clean up stale formats."""
        ensure_directory(str(self._base_cache_path.parent), self.logger)
        await asyncio.to_thread(self._ensure_single_cache_format)

    async def load_snapshot(self, *, strict: bool = False) -> list[TrackDict] | None:
        """Load snapshot from disk, optionally propagating read and validation failures."""
        snapshot_path = self._snapshot_path
        if not snapshot_path.exists():
            return None

        try:
            raw_bytes = await asyncio.to_thread(snapshot_path.read_bytes)
            if self.compress:
                raw_bytes = await asyncio.to_thread(gzip.decompress, raw_bytes)
            payload = loads_json(raw_bytes)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as snapshot_error:
            if strict:
                raise
            self.logger.exception("Failed to load library snapshot: %s", snapshot_error)
            return None

        try:
            return self._deserialize_tracks(payload)
        except ValueError as validation_error:
            if strict:
                raise
            self.logger.exception("Snapshot payload validation failed: %s", validation_error)
            return None

    async def save_snapshot(self, tracks: Sequence[TrackDict]) -> str:
        """Persist snapshot and return its hash."""
        async with self._write_lock:
            payload = self._prepare_snapshot_payload(tracks)
            serialized = dumps_json(payload)
            if self.compress:
                serialized = await asyncio.to_thread(gzip.compress, serialized, self.compress_level)

            snapshot_hash = self.compute_snapshot_hash(payload)
            snapshot_path = self._snapshot_path

            await self._write_snapshot_file(snapshot_path, serialized)
            await asyncio.to_thread(self._ensure_single_cache_format)
            self.logger.info("Saved library snapshot (%d tracks)", len(payload))
            return snapshot_hash

    async def is_snapshot_valid(self) -> bool:
        """Check whether snapshot meets freshness and integrity requirements.

        Priority logic:
        1. If library_mtime unchanged → snapshot valid (ignore age)
        2. If library_mtime changed → check age and other constraints
        """
        # Check metadata existence and version
        metadata = await self.get_snapshot_metadata()
        if not metadata:
            self.logger.warning(
                "Snapshot metadata not found at %s; treating snapshot as invalid",
                self._metadata_path,
            )
            return False

        if metadata.version != SNAPSHOT_VERSION:
            self.logger.warning("Snapshot version mismatch (found %s, expected %s)", metadata.version, SNAPSHOT_VERSION)
            return False

        # Check library modification time (PRIMARY CHECK)
        try:
            library_mtime = await self.get_library_mtime()
        except FileNotFoundError:
            self.logger.warning("Music library path not found; treating snapshot as stale")
            return False

        # If library hasn't changed since snapshot → snapshot is valid regardless of age
        library_unchanged = library_mtime <= metadata.library_mtime
        if library_unchanged:
            self.logger.info(
                "Library unchanged since snapshot; using cached snapshot (age: %s)",
                _utc_now_naive() - metadata.last_full_scan,
            )
        else:
            # Library has changed - log it and proceed with additional checks
            time_diff = library_mtime - metadata.library_mtime
            self.logger.warning(
                "Music library was modified %.1f seconds after snapshot creation",
                time_diff.total_seconds(),
            )

            # Check age limit (only relevant if library changed)
            if self.max_age.total_seconds() > 0:
                age = _utc_now_naive() - metadata.last_full_scan
                if age > self.max_age:
                    self.logger.warning("Snapshot expired: age %s exceeds %s", age, self.max_age)
                    return False

        # Final check: snapshot file exists
        if not self._snapshot_path.exists():
            self.logger.warning("Snapshot file not found at %s", self._snapshot_path)
            return False

        return True

    async def get_snapshot_metadata(self) -> LibraryCacheMetadata | None:
        """Load snapshot metadata."""
        if not self._metadata_path.exists():
            return None

        try:
            raw_bytes = await asyncio.to_thread(self._metadata_path.read_bytes)
            data = loads_json_object(raw_bytes)
            return LibraryCacheMetadata.from_dict(data)
        except (OSError, KeyError, TypeError, ValueError) as metadata_error:
            self.logger.warning("Failed to parse snapshot metadata: %s", metadata_error)
            return None

    async def update_snapshot_metadata(self, metadata: LibraryCacheMetadata) -> None:
        """Persist snapshot metadata."""
        data = dumps_json(metadata.to_dict(), indent=True)
        await self._write_snapshot_file(self._metadata_path, data)

    async def load_delta(self) -> LibraryDeltaCache | None:
        """Load delta cache."""
        if not self.delta_enabled or not self._delta_path.exists():
            return None

        try:
            raw_bytes = await asyncio.to_thread(self._delta_path.read_bytes)
            data = loads_json_object(raw_bytes)
            delta = LibraryDeltaCache.from_dict(data)
        except (OSError, KeyError, TypeError, ValueError) as delta_error:
            self.logger.warning("Failed to load delta cache: %s", delta_error)
            return None

        if delta.should_reset():
            self.logger.info("Delta cache exceeded limits; resetting")
            return None

        return delta

    async def save_delta(self, delta: LibraryDeltaCache) -> None:
        """Persist delta cache."""
        if not self.delta_enabled:
            return

        if delta.should_reset():
            delta.processed_track_ids.clear()
            delta.tracked_since = _utc_now_naive()

        delta_dict = delta.to_dict()
        data = dumps_json(delta_dict, indent=True)
        await asyncio.to_thread(self._write_bytes_atomic, self._delta_path, data)

    async def get_library_mtime(self) -> datetime:
        """Return modification time of the music library file.

        Returns a naive UTC datetime for consistency with snapshot comparisons.
        Uses UTC to prevent false positives on non-UTC local timezones.
        """
        if not self._music_library_path:
            msg = "music_library_path not configured"
            raise FileNotFoundError(msg)

        try:
            stat_result = await asyncio.to_thread(self._music_library_path.stat)
        except OSError as stat_error:
            raise FileNotFoundError(str(stat_error)) from stat_error

        # BUG FIX: Convert to UTC, then strip timezone to match naive datetime format
        # Without tz=UTC, fromtimestamp returns local time (e.g., EET +2), causing
        # false "library changed" detections when compared to UTC-saved snapshots
        return datetime.fromtimestamp(stat_result.st_mtime, tz=UTC).replace(tzinfo=None)

    async def compute_smart_delta(
        self,
        applescript_client: AppleScriptClientProtocol,
        force: bool = False,
    ) -> TrackDelta | None:
        """Compute the track delta by comparing persistent IDs with the snapshot (about 1-2 s).

        A due full scan (--force, no full scan recorded, or 7+ days since the last one) is not computed here: the
        method returns None, and the caller's bulk fetch reads the whole library.

        Args:
            applescript_client: AppleScriptClient instance for fetching tracks
            force: CLI --force flag

        Returns:
            Tracks added, removed or changed in year or cloud status, with the previous years in changed_years.
            None when a full scan is due or the snapshot or track index is unavailable.

        """
        is_force, reason = await self.should_force_scan(force)
        if is_force:
            # A full scan reads the whole library in bulk, which the caller's fallback already does
            self.logger.info("Full scan due (%s); handing over to the bulk fetch", reason)
            return None
        self.logger.info("Smart Delta [cyan]fast[/cyan] mode: %s", reason)

        # Load snapshot
        snapshot_tracks = await self.load_snapshot()
        if not snapshot_tracks:
            self.logger.warning("No snapshot available for Smart Delta")
            return None

        snapshot_map = {str(track.id): track for track in snapshot_tracks}
        snapshot_ids = set(snapshot_map.keys())

        self.logger.info(
            "Loaded snapshot with %d tracks, fetching current IDs...",
            len(snapshot_ids),
        )

        current_tracks = await applescript_client.fetch_all_track_states()
        if not current_tracks:
            self.logger.warning("Failed to fetch the track index from Music.app")
            return None

        current_ids = set(current_tracks)
        new_ids = sorted(current_ids - snapshot_ids)
        removed_ids = sorted(snapshot_ids - current_ids)
        changed_years = find_changed_years(
            {track_id: track.year for track_id, track in snapshot_map.items()},
            {track_id: state.year for track_id, state in current_tracks.items()},
        )
        status_changes = {
            track_id
            for track_id in current_ids & snapshot_ids
            if has_status_changed(current_tracks[track_id].status, snapshot_map[track_id].track_status)
        }
        updated_ids = sorted(changed_years.keys() | status_changes)

        self.logger.info("Smart Delta (fast): %d new, %d removed, %d with a changed year or status", len(new_ids), len(removed_ids), len(updated_ids))
        return TrackDelta(new_ids=new_ids, updated_ids=updated_ids, removed_ids=removed_ids, changed_years=changed_years)

    def is_enabled(self) -> bool:
        """Check whether snapshot caching is enabled."""
        return self.enabled

    def is_delta_enabled(self) -> bool:
        """Return whether delta caching is enabled."""
        return self.enabled and self.delta_enabled

    def clear_delta(self) -> None:
        """Delete the delta state, which records track ids."""
        self._delta_path.unlink(missing_ok=True)

    def clear_snapshot(self) -> bool:
        """Delete the snapshot file to force fresh data fetch from Music.app.

        Returns:
            True if snapshot was deleted, False if it didn't exist.
        """
        snapshot_path = self._snapshot_path
        if snapshot_path.exists():
            snapshot_path.unlink()
            self.logger.info("Cleared library snapshot: %s", snapshot_path)
            return True
        return False

    async def should_force_scan(self, force_flag: bool = False) -> tuple[bool, str]:
        """Decide whether a full library scan is due.

        Due for --force, when the snapshot records no full scan, or 7+ days after the last one. Not due when there is
        no snapshot metadata yet (the caller reads the whole library anyway) or the last full scan was within 7 days.

        Args:
            force_flag: CLI --force flag value

        Returns:
            Tuple of (should_force, reason) explaining the decision

        """
        if force_flag:
            return True, "CLI --force flag"

        metadata = await self.get_snapshot_metadata()

        # No snapshot yet: the caller reads the whole library anyway
        if not metadata:
            return False, "no snapshot yet"

        # A snapshot that never had a full scan gets one
        if not metadata.last_force_scan_time:
            return True, "no full scan recorded"

        last_scan = datetime.fromisoformat(metadata.last_force_scan_time)
        # Normalize to naive (strip timezone if present) for comparison with UTC now.
        if last_scan.tzinfo is not None:
            last_scan = last_scan.replace(tzinfo=None)
        now = _utc_now_naive()
        days_since = (now - last_scan).days

        # Weekly auto-force for manual edit detection
        if days_since >= FORCE_SCAN_INTERVAL_DAYS:
            return True, f"weekly scan ({days_since} days since last force)"

        return False, f"fast mode ({days_since}d since last force scan)"

    @staticmethod
    def compute_snapshot_hash(payload: Sequence[dict[str, Any]]) -> str:
        """Compute deterministic hash for snapshot payload."""
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    # Internal helpers

    @staticmethod
    def _prepare_snapshot_payload(tracks: Sequence[TrackDict]) -> list[dict[str, Any]]:
        return [track.model_dump(mode="json") for track in tracks]

    @staticmethod
    def _deserialize_tracks(payload: Any) -> list[TrackDict]:
        if not isinstance(payload, list):
            msg = "Snapshot payload must be a list"
            raise TypeError(msg)

        tracks: list[TrackDict] = []
        for item in payload:
            if isinstance(item, TrackDict):
                tracks.append(item)
                continue
            if isinstance(item, Mapping):
                try:
                    tracks.append(TrackDict(**dict(item)))
                except (TypeError, ValueError) as exc:
                    message = "Invalid snapshot entry"
                    raise TypeError(message) from exc
                continue
            msg = f"Invalid snapshot entry type: {type(item)}"
            raise TypeError(msg)
        return tracks

    async def _write_snapshot_file(self, path: Path, data: bytes) -> None:
        write = asyncio.create_task(asyncio.to_thread(self._write_bytes_atomic, path, data))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # A caller may hold a library write lock. Wait until the worker can no longer replace the file.
            while not write.done():
                try:
                    await asyncio.wait({write})
                except asyncio.CancelledError:
                    continue
            if not write.cancelled() and (error := write.exception()) is not None:
                self.logger.exception("Snapshot write failed during cancellation at %s", path, exc_info=error)
            raise

    def _write_bytes_atomic(self, target_path: Path, data: bytes) -> None:
        ensure_directory(str(target_path.parent), self.logger)
        temp_file_name = ""
        success = False
        try:
            with tempfile.NamedTemporaryFile("wb", delete=False, dir=target_path.parent) as temp_file:
                temp_file.write(data)
            temp_file_name = temp_file.name
            Path(temp_file_name).replace(target_path)
            success = True
        finally:
            if not success and temp_file_name:
                Path(temp_file_name).unlink(missing_ok=True)

    def _ensure_single_cache_format(self) -> None:
        plain = self._base_cache_path.with_suffix(JSON_SUFFIX)
        compressed = self._base_cache_path.with_suffix(GZIP_SUFFIX)

        if self.compress:
            if plain.exists():
                try:
                    plain.unlink()
                except OSError as removal_error:
                    self.logger.warning("Failed to remove plain snapshot file %s: %s", plain, removal_error)
        elif compressed.exists():
            try:
                compressed.unlink()
            except OSError as removal_error:
                self.logger.warning("Failed to remove compressed snapshot file %s: %s", compressed, removal_error)

    @property
    def _snapshot_path(self) -> Path:
        return self._base_cache_path.with_suffix(GZIP_SUFFIX) if self.compress else self._base_cache_path.with_suffix(JSON_SUFFIX)

    @staticmethod
    def _resolve_cache_file_path(config: AppConfig, snapshot_cfg: LibrarySnapshotConfig) -> Path:
        raw_path = str(snapshot_cfg.cache_file)
        expanded = Path(os.path.expandvars(raw_path)).expanduser()
        if not expanded.is_absolute():
            logs_base = config.logs_base_dir or os.getenv("LOGS_BASE_DIR") or ""
            expanded = Path(logs_base).expanduser() / expanded if logs_base else Path.cwd() / expanded
        if expanded.suffix == ".gz":
            expanded = expanded.with_suffix(JSON_SUFFIX)
        if expanded.suffix != JSON_SUFFIX:
            expanded = expanded.with_suffix(JSON_SUFFIX)
        return expanded

    @staticmethod
    def _resolve_music_library_path(config: AppConfig) -> Path | None:
        library_path = config.music_library_path
        if not library_path:
            return None
        resolved = Path(os.path.expandvars(str(library_path))).expanduser()
        if not resolved.is_absolute():
            try:
                resolved = resolved.resolve()
            except OSError:
                resolved = resolved.absolute()
        return resolved
