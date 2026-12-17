"""Pending Verification Module.

This module maintains a list of albums that need re-verification in the future.
When an album's year cannot be definitely determined from external sources,
it is added to this list with a timestamp. On future runs, albums whose
verification period has elapsed will be checked again.

File operations are asynchronous
using asyncio's run_in_executor to avoid blocking the event loop.

Refactored: Initial asynchronous loading handled in a separate async initialize method,
called by DependencyContainer after service instantiation.

Usage:
    service = PendingVerificationService(config, console_logger, error_logger)
    await service.initialize() # IMPORTANT: Call this after creating the instance

    # Mark album for future verification (now an async method)
    await service.mark_for_verification("Pink Floyd", "The Dark Side of the Moon")

    # Check if album needs verification now (now an async method)
    if await service.is_verification_needed("Pink Floyd", "The Dark Side of the Moon"):
        # Perform verification
        pass

    # Get all pending albums (now an async method)
    pending_list = await service.get_all_pending_albums()

    # Get verified album keys (now an async method)
    verified_keys = await service.get_verified_album_keys()

"""

from __future__ import annotations

import asyncio
import csv
import fcntl
import json
import os
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from shutil import copymode
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from core.logger import LogFormat, get_full_log_path
from core.models.cache_types import PendingAlbumEntry, VerificationReason
from core.models.metadata_utils import clean_names
from core.tracks.year_utils import resolve_positive_int
from services.cache.hash_service import UnifiedHashService

if TYPE_CHECKING:
    from datetime import date
    import logging
    from collections.abc import AsyncGenerator, Iterator
    from contextlib import AbstractAsyncContextManager

    from core.models.track_models import AppConfig

# Suffix for the file that tracks the last auto-verification timestamp
PENDING_LAST_VERIFY_SUFFIX: str = "_last_verify.txt"
_LEGACY_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_PRERELEASE_DATE_CHECKED_ON = "prerelease_date_checked_on"


# Type alias for error callback used in blocking I/O operations
ErrorCallback = Callable[[str], None]
type PendingQueue = dict[str, PendingAlbumEntry]


class PendingVerificationService:
    """Service to track albums needing future verification of their release year.

    Uses hash-based keys for album data. File operations are asynchronous.
    Initializes asynchronously. Does NOT perform file loading in the constructor;
    call the async initialize method after instantiation.

    Args:
        config: Typed application configuration
        console_logger: Logger for console output
        error_logger: Logger for error logging.
        dry_run: Record proposed queue edits for the preview instead of writing the CSV.

    """

    def __init__(
        self,
        config: AppConfig,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        *,
        dry_run: bool = False,
    ) -> None:
        self.config = config
        self.console_logger = console_logger
        self.error_logger = error_logger
        self._dry_run = dry_run
        self._dry_run_actions: list[dict[str, object]] = []
        self._preview_baseline: PendingQueue = {}

        # Get verification interval from config or use default (30 days)
        processing_config = config.year_retrieval.processing
        self.verification_interval_days = processing_config.pending_verification_interval_days
        self.prerelease_recheck_days = self._normalize_recheck_days(processing_config.prerelease_recheck_days) or self.verification_interval_days

        # Set up the pending file path using the utility function
        self.pending_file_path = get_full_log_path(
            config,
            "pending_verification_file",
            "csv/pending_year_verification.csv",
        )
        # The CSV itself is atomically replaced, so its inode cannot carry the lock.
        self._queue_lock_path = Path(f"{self.pending_file_path}.lock")
        # In-memory cache: key -> PendingAlbumEntry
        self.pending_albums: PendingQueue = {}

        # asyncio.Lock for thread-safe access to pending_albums cache
        self._lock = asyncio.Lock()

        # Error callback for blocking operations (bridges sync code to logger)
        self._error_callback: ErrorCallback = self.error_logger.warning

    @staticmethod
    def _normalize_recheck_days(value: Any) -> int | None:
        """Convert value to a positive integer suitable for recheck interval."""
        return resolve_positive_int(value, 0) or None

    @staticmethod
    def _parse_metadata(metadata_str: str) -> dict[str, Any]:
        """Safely parse metadata JSON string into a dictionary."""
        if not metadata_str:
            return {}
        try:
            parsed = json.loads(metadata_str)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def initialize(self) -> None:
        """Asynchronously initializes the PendingVerificationService by loading data from the disk.

        This method must be called after instantiation.
        """
        self.console_logger.info(
            "Initializing PendingVerificationService asynchronously...",
        )
        await self._load_pending_albums()

        # Normalize keys to ensure compatibility with cleaned album names
        await self._normalize_pending_album_keys()

        self.console_logger.info(
            "PendingVerificationService asynchronous initialization complete.",
        )

    @staticmethod
    def _generate_album_key(artist: str, album: str) -> str:
        """Hash the ordered artist and album pair for pending verification."""
        album_identity = json.dumps([artist.strip(), album.strip()], separators=(",", ":"))
        return UnifiedHashService.hash_pending_key(album_identity)

    def generate_album_key(self, artist: str, album: str) -> str:
        """Public method to generate a unique hash key for an album."""
        return self._generate_album_key(artist, album)

    def _ensure_pending_file_directory(self) -> None:
        """Ensure pending file directory exists."""
        Path(self.pending_file_path).parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_csv_headers(fieldnames: list[str] | None) -> bool:
        """Validate that CSV has required headers.

        Args:
            fieldnames: List of CSV header field names

        Returns:
            True if headers are valid, False otherwise

        """
        if not fieldnames:
            return False

        required_fields = {"artist", "album", "timestamp"}
        return all(field in fieldnames for field in required_fields)

    def _parse_timestamp(self, timestamp_str: str, artist: str, album: str) -> datetime | None:
        """Parse a timestamp string with fallback handling.

        Args:
            timestamp_str: The timestamp string to parse
            artist: Artist name for error reporting
            album: Album name for error reporting

        Returns:
            datetime | None: Parsed timestamp or None if parsing failed

        """
        try:
            timestamp_format = _UTC_TIMESTAMP_FORMAT if timestamp_str.endswith("Z") else _LEGACY_TIMESTAMP_FORMAT
            return datetime.strptime(timestamp_str, timestamp_format).replace(tzinfo=UTC)
        except ValueError:
            try:
                # Fallback to date-only format
                timestamp = datetime.strptime(timestamp_str, "%Y-%m-%d").replace(tzinfo=UTC)
                self.error_logger.warning(
                    "Pending file timestamp had date-only format for '%s - %s': %s. Parsed as date only.",
                    artist,
                    album,
                    timestamp_str,
                )
                return timestamp
            except ValueError:
                self._error_callback(f"WARNING: Invalid timestamp format in pending file for '{artist} - {album}': {timestamp_str}")
                return None

    def _process_csv_row(self, row: dict[str, str], *, for_update: bool = False) -> tuple[str, PendingAlbumEntry] | None:
        """Process a single CSV row into album data.

        Args:
            row: Dictionary representing a CSV row
            for_update: Reject invalid current-format attempt counts or deferral dates before changing the queue.

        Returns:
            Tuple of (key_hash, PendingAlbumEntry) or None if row invalid

        Raises:
            csv.Error: If a current-format attempt count or deferral date is invalid during an update.

        """
        artist = (row.get("artist") or "").strip()
        album = (row.get("album") or "").strip()
        timestamp_str = (row.get("timestamp") or "").strip()
        reason_str = (row.get("reason") or "").strip()
        metadata = (row.get("metadata") or "").strip()
        # verification_attempts counts rechecks; the attempt_count column it replaced counted every run
        per_recheck = "verification_attempts" in row
        attempt_count_str = (row.get("verification_attempts") if per_recheck else row.get("attempt_count")) or ""
        attempt_count_str = attempt_count_str.strip()

        if not (artist and album and timestamp_str):
            self._error_callback(f"WARNING: Skipping malformed row in pending file: {row}")
            return None

        timestamp = self._parse_timestamp(timestamp_str, artist, album)
        if timestamp is None:
            return None

        deferred_at_str = (row.get("deferred_at") or "").strip()
        deferred_at = self._parse_timestamp(deferred_at_str, artist, album) if deferred_at_str else None
        if deferred_at_str and deferred_at is None:
            if for_update:
                message = f"Invalid deferred_at for '{artist} - {album}'"
                raise csv.Error(message)
            return None

        # Parse attempt_count with fallback for legacy CSVs without this column
        try:
            attempt_count = int(attempt_count_str) if attempt_count_str or (for_update and per_recheck) else 0
        except ValueError as error:
            if for_update and per_recheck:
                message = f"Invalid verification_attempts for '{artist} - {album}'"
                raise csv.Error(message) from error
            attempt_count = 0
        # A per-run count says nothing about how often the album was rechecked, so it restarts at the first attempt
        if not per_recheck:
            attempt_count = min(attempt_count, 1)

        try:
            key_hash = self.generate_album_key(artist, album)
            entry = PendingAlbumEntry(
                timestamp=timestamp,
                artist=artist,
                album=album,
                reason=VerificationReason.from_string(reason_str),
                metadata=metadata,
                attempt_count=attempt_count,
                deferred_at=deferred_at,
            )
            return key_hash, entry
        except (ValueError, TypeError) as row_e:
            self._error_callback(f"WARNING: Error processing row in pending file for '{artist} - {album}': {row_e}")
            return None

    def _read_csv_data(self, *, for_update: bool = False) -> PendingQueue:
        """Read and parse CSV data from the pending file.

        Args:
            for_update: Require a complete, readable queue before changing it.

        Returns:
            Dictionary mapping hash keys to PendingAlbumEntry objects

        Raises:
            csv.Error: If the queue cannot be fully parsed for an update.
            OSError: If the queue cannot be read for an update.
            UnicodeDecodeError: If the queue cannot be decoded for an update.

        """
        pending_data: PendingQueue = {}

        try:
            with Path(self.pending_file_path).open(encoding="utf-8") as f:
                reader = csv.DictReader(f, strict=for_update)
                fieldnames = list(reader.fieldnames) if reader.fieldnames else None

                if not self._validate_csv_headers(fieldnames):
                    message = (
                        f"WARNING: Pending verification CSV header missing expected fields in "
                        f"{self.pending_file_path}. Found: {fieldnames}. Skipping load."
                    )
                    if for_update:
                        raise csv.Error(message)
                    self._error_callback(message)
                    return pending_data

                albums_data = list(reader)

            # Process data after closing the file
            for row in albums_data:
                mismatched_cells = None in row or None in row.values()
                result = None if for_update and mismatched_cells else self._process_csv_row(row, for_update=for_update)
                if result is not None:
                    key_hash, entry = result
                    pending_data[key_hash] = entry
                elif for_update:
                    message = f"Cannot update pending verification file {self.pending_file_path}: it contains an invalid row"
                    raise csv.Error(message)

            return pending_data

        except FileNotFoundError as csv_error:
            if for_update:
                return {}
            self._error_callback(f"ERROR reading pending verification file {self.pending_file_path}: {csv_error}")
            return {}
        except (OSError, csv.Error, UnicodeDecodeError) as csv_error:
            if for_update:
                raise
            self._error_callback(f"UNEXPECTED ERROR during CSV read from {self.pending_file_path}: {csv_error}")
            return {}

    def _blocking_load(self) -> dict[str, PendingAlbumEntry]:
        """Blocking file operation to load pending albums. Run in executor."""
        self._ensure_pending_file_directory()

        if not os.path.exists(self.pending_file_path):
            self.console_logger.info("Pending verification file not found, will create at: %s", self.pending_file_path)
            return {}

        self.console_logger.debug("Reading pending verification file: %s", self.pending_file_path)
        return self._read_csv_data()

    async def _load_pending_albums(self) -> None:
        """Load the list of pending albums from the CSV file into memory asynchronously.

        Uses loop.run_in_executor for blocking file operations.
        """
        loop = asyncio.get_running_loop()

        async with self._lock:
            self.pending_albums = await loop.run_in_executor(None, self._blocking_load)
            if self._dry_run:
                self._preview_baseline = self.pending_albums.copy()

        if self.pending_albums:
            self.console_logger.info("Loaded %d pending albums for verification", len(self.pending_albums))
        else:
            self.console_logger.info("No pending albums loaded (file not found or empty).")

    def _blocking_save(self, entries: list[PendingAlbumEntry]) -> None:
        """Blocking save operation to write pending albums to CSV.
        Run in executor.

        Args:
            entries: List of PendingAlbumEntry objects to save

        Raises:
            OSError: If writing or renaming the pending verification file fails.
            csv.Error: If writing a CSV row fails.
        """
        pending_path = Path(self.pending_file_path)
        legacy_keys = {f"{entry.artist.strip()}|{entry.album.strip()}" for entry in entries}
        # Older queue writers reject the UTC form before rewriting two entries that share a legacy key.
        timestamp_format = _UTC_TIMESTAMP_FORMAT if len(legacy_keys) < len(entries) else _LEGACY_TIMESTAMP_FORMAT
        try:
            self._ensure_pending_file_directory()
            with TemporaryDirectory(dir=pending_path.parent, prefix=f".{pending_path.name}.") as staging_dir:
                temp_file = Path(staging_dir) / pending_path.name
                with temp_file.open("w", newline="", encoding="utf-8") as f:
                    fieldnames = ["artist", "album", "timestamp", "reason", "metadata", "verification_attempts", "deferred_at"]
                    writer = csv.DictWriter(f, fieldnames=fieldnames)
                    writer.writeheader()

                    for entry in entries:
                        writer.writerow(
                            {
                                "artist": entry.artist,
                                "album": entry.album,
                                "timestamp": entry.timestamp.strftime(timestamp_format),
                                "reason": entry.reason.value,
                                "metadata": entry.metadata,
                                "verification_attempts": str(entry.attempt_count),
                                "deferred_at": entry.deferred_at.strftime(_LEGACY_TIMESTAMP_FORMAT) if entry.deferred_at is not None else "",
                            }
                        )

                temp_file.replace(pending_path)
        except (OSError, csv.Error) as save_error:
            self._error_callback(f"ERROR during blocking save of pending verification file: {save_error}")
            raise

    def _update_csv(self, change: Callable[[PendingQueue], bool]) -> tuple[PendingQueue, bool]:
        """Read, modify, and replace the CSV under an exclusive file lock.

        Args:
            change: Apply an edit to the current entries and report whether they changed.

        Returns:
            The current entries and whether the update wrote them to disk.

        """
        self._ensure_pending_file_directory()
        with self._queue_lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            entries = self._read_csv_data(for_update=True)
            changed = change(entries)
            if changed:
                self._blocking_save(list(entries.values()))
            return entries, changed

    @asynccontextmanager
    async def preview_queue(self) -> AsyncGenerator[None]:
        """Simulate edits from a fresh queue snapshot for one dry-run command."""
        await self._load_pending_albums()
        try:
            await self._normalize_pending_album_keys()
            yield
        finally:
            async with self._lock:
                self.pending_albums = self._preview_baseline.copy()

    async def _preview_entry_is_current(self, key: str) -> bool:
        """Check whether the persisted entry changed since the preview began."""
        try:
            current_entries = await asyncio.to_thread(self._read_csv_data, for_update=True)
        except (OSError, csv.Error, UnicodeDecodeError):
            self.error_logger.exception("Cannot check pending verification file %s for a previewed edit", self.pending_file_path)
            return False
        return current_entries.get(key) == self._preview_baseline.get(key)

    async def _apply_pending_change(
        self, change: Callable[[PendingQueue], bool], *, strict: bool = False, preview_entry_key: str | None = None
    ) -> bool:
        """Apply a queue edit against disk or the dry-run snapshot.

        Args:
            change: Apply an edit to the current entries and report whether they changed.
            strict: Propagate save errors when a caller needs durable acknowledgement.
            preview_entry_key: Verify that this persisted entry has not changed since the preview began.

        Returns:
            Whether the persisted or simulated queue changed.

        Raises:
            asyncio.CancelledError: If the save is cancelled; raised after the write ends.
            OSError: If strict mode is enabled and the queue cannot be saved.
        """
        loop = asyncio.get_running_loop()

        async with self._lock:
            if self._dry_run:
                if preview_entry_key is not None and not await self._preview_entry_is_current(preview_entry_key):
                    return False
                return change(self.pending_albums)

            save_future = loop.run_in_executor(None, self._update_csv, change)
            try:
                self.pending_albums, changed = await asyncio.shield(save_future)
            except asyncio.CancelledError:
                await self._finish_cancelled_save(save_future)
                raise
            except (OSError, csv.Error, UnicodeDecodeError) as e:
                if strict:
                    msg = f"Cannot save pending verification file {self.pending_file_path}"
                    raise OSError(msg) from e
                self.error_logger.exception("Error updating pending verification file %s: %s", self.pending_file_path, e)
                return False
            else:
                if changed:
                    self.console_logger.info("Saved %d pending albums for verification", len(self.pending_albums))
                return changed

    async def _finish_cancelled_save(self, save_future: asyncio.Future[tuple[PendingQueue, bool]]) -> None:
        """Wait for a cancelled save's executor write and report how it ended."""
        await asyncio.wait({save_future})
        if (save_error := save_future.exception()) is not None:
            self.error_logger.error(
                "Error saving pending verification file %s after the save was cancelled: %s",
                self.pending_file_path,
                save_error,
                exc_info=save_error,
            )
        else:
            self.pending_albums, _ = save_future.result()

    async def mark_for_verification(
        self,
        artist: str,
        album: str,
        reason: VerificationReason | str = VerificationReason.NO_YEAR_FOUND,
        metadata: dict[str, Any] | None = None,
        recheck_days: int | None = None,
    ) -> None:
        """Mark an album for future verification with reason and optional metadata.

        Uses a hash key for storage. Saves asynchronously or records the proposed mark in dry-run mode.
        If the album is already pending and its recheck is not due yet, the reason and metadata are replaced but the
        attempt count and the time of the attempt stay; otherwise the attempt counter goes up and the recheck restarts.

        Args:
            artist: Artist name
            album: Album name
            reason: Reason for verification (default: NO_YEAR_FOUND, can be PRERELEASE, etc.)
            metadata: Optional metadata dictionary to store additional information
            recheck_days: Optional override for verification interval in days

        """
        # Normalize reason to enum
        reason_enum = VerificationReason.from_string(reason) if isinstance(reason, str) else reason

        interval_override = self._normalize_recheck_days(recheck_days)
        if interval_override is None and reason_enum == VerificationReason.PRERELEASE:
            interval_override = self.prerelease_recheck_days
        effective_interval = interval_override if interval_override is not None else self.verification_interval_days

        key_hash = self._generate_album_key(artist, album)
        metadata_payload: dict[str, Any] = {}
        if metadata:
            metadata_payload |= metadata
        if interval_override is not None:
            metadata_payload["recheck_days"] = interval_override
        metadata_str = json.dumps(metadata_payload) if metadata_payload else ""

        def mark_album(entries: PendingQueue) -> bool:
            """Mark the album against the current persisted queue."""
            existing_entry = entries.get(key_hash)
            if existing_entry and (planned_day := existing_entry.planned_release_date) is not None:
                if reason_enum != VerificationReason.PRERELEASE:
                    return False  # A scheduled release still belongs to the prerelease recheck.
                updated_metadata = self._parse_metadata(existing_entry.metadata) | metadata_payload
                updated_metadata.setdefault("planned_release_date", planned_day.isoformat())
                entries[key_hash] = replace(existing_entry, metadata=json.dumps(updated_metadata))
                return entries[key_hash] != existing_entry
            # Use the same precision in memory and in the CSV when comparing queued entries.
            now = datetime.now(UTC).replace(microsecond=0)
            # The year search and its fallback mark a pending album on every run, each under its own reason; until the
            # recheck is due that is the same attempt, so the reason and metadata are refreshed and the count and time kept
            if existing_entry and now < self._recheck_time(existing_entry):
                marked_at, attempt_count, deferred_at = existing_entry.timestamp, existing_entry.attempt_count, existing_entry.deferred_at
            else:
                marked_at, attempt_count, deferred_at = now, (existing_entry.attempt_count + 1) if existing_entry else 1, None

            existing_metadata = self._parse_metadata(existing_entry.metadata) if existing_entry else {}
            refreshed_metadata = metadata_str
            if checked_on := existing_metadata.get(_PRERELEASE_DATE_CHECKED_ON):
                refreshed_metadata = json.dumps(metadata_payload | {_PRERELEASE_DATE_CHECKED_ON: checked_on})
            entries[key_hash] = PendingAlbumEntry(
                timestamp=marked_at,
                artist=artist.strip(),
                album=album.strip(),
                reason=reason_enum,
                metadata=refreshed_metadata,
                attempt_count=attempt_count,
                deferred_at=deferred_at,
            )
            return True

        if not await self._apply_pending_change(mark_album):
            return

        saved_attempts = self.pending_albums[key_hash].attempt_count
        if self._dry_run:
            self._dry_run_actions.append(
                {
                    "action": "mark_for_verification",
                    "artist": artist.strip(),
                    "album": album.strip(),
                    "reason": reason_enum.value,
                    "recheck_days": effective_interval,
                    "attempt_count": saved_attempts,
                    "metadata": self._parse_metadata(metadata_str),
                }
            )
            return

        if reason_enum == VerificationReason.PRERELEASE:
            self.console_logger.info(
                "Marked prerelease album '%s - %s' for future verification in %d days (attempt #%d)",
                artist,
                album,
                effective_interval,
                saved_attempts,
            )
        else:
            self.console_logger.info(
                "Marked '%s - %s' for verification in %d days (reason: %s, attempt #%d)",
                artist,
                album,
                effective_interval,
                reason_enum.value,
                saved_attempts,
            )

    def get_dry_run_actions(self) -> list[dict[str, object]]:
        """Return queue edits recorded for the dry-run report."""
        return self._dry_run_actions

    def prerelease_date_candidates(self, entries: list[PendingAlbumEntry]) -> list[PendingAlbumEntry]:
        """Select undated prereleases that have yet to look for a date today.

        Args:
            entries: The latest pending queue in file order.

        Returns:
            Undated prerelease entries eligible for a catalogue lookup on this UTC day.

        """
        today = datetime.now(UTC).date().isoformat()
        return [
            entry
            for entry in entries
            if entry.reason == VerificationReason.PRERELEASE
            and entry.planned_release_date is None
            and self._parse_metadata(entry.metadata).get(_PRERELEASE_DATE_CHECKED_ON) != today
        ]

    async def record_prerelease_date_check(self, expected_entry: PendingAlbumEntry, release_day: date | None) -> bool:
        """Save the date lookup in the current queue row while preserving its ordinary verification history.

        Args:
            expected_entry: The undated prerelease row observed before contacting the catalogs.
            release_day: A confirmed upcoming date, when the catalogs supplied one.

        Returns:
            Whether the observed row was still current and the lookup was persisted.

        """
        key = self._generate_album_key(expected_entry.artist, expected_entry.album)
        checked_on = datetime.now(UTC).date().isoformat()

        def save_date_check(entries: PendingQueue) -> bool:
            """Compare the queue row under the same lock that saves the lookup."""
            if entries.get(key) != expected_entry:
                return False
            metadata = self._parse_metadata(expected_entry.metadata)
            metadata[_PRERELEASE_DATE_CHECKED_ON] = checked_on
            if release_day is not None:
                metadata["planned_release_date"] = release_day.isoformat()
            entries[key] = replace(expected_entry, metadata=json.dumps(metadata))
            return True

        return await self._apply_pending_change(save_date_check, strict=True, preview_entry_key=key)

    async def record_recheck(
        self,
        artist: str,
        album: str,
        *,
        strict: bool = False,
        expected_entry: PendingAlbumEntry | None = None,
        count_attempt: bool = True,
        planned_release_date: date | None = None,
    ) -> None:
        """Record a completed recheck for an album that is still pending.

        Args:
            artist: Artist name
            album: Album name
            strict: Raise OSError if the queue update cannot reach disk.
            expected_entry: Entry to compare with disk, defaulting to the cached entry.
            count_attempt: Increment the count as well as scheduling the next check.
            planned_release_date: Confirmed date to persist for a read-only prerelease.

        """
        key = self._generate_album_key(artist, album)

        def recheck_album(entries: PendingQueue) -> bool:
            """Record a recheck of the selected entry if it is current."""
            entry = entries.get(key)
            selected = expected_entry if expected_entry is not None else self.pending_albums.get(key)
            if entry != selected or entry is None:
                return False
            checked = entry.after_recheck(datetime.now(UTC).replace(microsecond=0), count_attempt=count_attempt)
            if planned_release_date is not None:
                metadata = self._parse_metadata(entry.metadata) | {"planned_release_date": planned_release_date.isoformat()}
                checked = replace(checked, reason=VerificationReason.PRERELEASE, metadata=json.dumps(metadata))
            entries[key] = checked
            return True

        if await self._apply_pending_change(recheck_album, strict=strict, preview_entry_key=key) and self._dry_run:
            rechecked = self.pending_albums[key]
            self._dry_run_actions.append(
                {
                    "action": "record_recheck",
                    "artist": rechecked.artist,
                    "album": rechecked.album,
                    "attempt_count": rechecked.attempt_count,
                    "timestamp": rechecked.last_check_at.isoformat(),
                }
            )

    async def get_entry(self, artist: str, album: str) -> PendingAlbumEntry | None:
        """Get pending entry for artist/album if exists.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            PendingAlbumEntry if found, None otherwise.

        """
        async with self._lock:
            album_key = self._generate_album_key(artist, album)
            return self.pending_albums.get(album_key)

    def hold_current_entry(self, entry: PendingAlbumEntry) -> AbstractAsyncContextManager[bool]:
        """Keep a selected entry current for the duration of a Music.app write.

        Args:
            entry: The pending album selected before looking up its year.

        Returns:
            A context manager yielding whether the entry is current and queue updates are blocked.
        """
        return self._hold_entry(entry)

    @asynccontextmanager
    async def _hold_entry(self, entry: PendingAlbumEntry) -> AsyncGenerator[bool]:
        """Acquire the queue lock and reload the entry before yielding.

        Args:
            entry: The pending album selected by the verification run.

        Yields:
            bool: Whether the persisted entry still matches the selection under the lock.
        """
        async with self._lock:
            with ExitStack() as queue_lock:
                is_current = False
                try:
                    self._ensure_pending_file_directory()
                    lock_file = queue_lock.enter_context(self._queue_lock_path.open("a+b"))
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.pending_albums = await asyncio.to_thread(self._read_csv_data, for_update=True)
                except BlockingIOError:
                    self.console_logger.debug("Pending queue is busy at %s", self.pending_file_path)
                except (OSError, csv.Error, UnicodeDecodeError):
                    self.error_logger.exception("Cannot read pending entry for '%s - %s' from %s", entry.artist, entry.album, self.pending_file_path)
                else:
                    key = self._generate_album_key(entry.artist, entry.album)
                    is_current = self.pending_albums.get(key) == entry
                yield is_current

    async def get_attempt_count(self, artist: str, album: str) -> int:
        """Get current verification attempt count for an album.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Number of verification attempts made (0 if not in pending list).

        """
        async with self._lock:
            album_key = self._generate_album_key(artist, album)
            entry = self.pending_albums.get(album_key)
            return entry.attempt_count if entry else 0

    # is_verification_needed is now an async method because it acquires the lock
    async def is_verification_needed(self, artist: str, album: str) -> bool:
        """Check if an album needs verification now.

        Uses the hash key for lookup. Reads from an in-memory cache (async with lock).

        Args:
            artist: Artist name
            album: Album name

        Returns:
            True if the verification period has elapsed, False otherwise

        """
        # Acquire lock before reading from the in-memory cache
        async with self._lock:
            # Generate the hash key for the album
            key_hash = self._generate_album_key(artist, album)

            # Check if the hash key exists in the in-memory cache
            if key_hash not in self.pending_albums:
                return False

            # Get the entry
            entry = self.pending_albums[key_hash]

            if datetime.now(UTC) >= self._recheck_time(entry):
                # Verification period has elapsed
                self.console_logger.info(
                    "Verification period elapsed for '%s - %s'",
                    entry.artist,
                    entry.album,
                )
                return True

            return False

    def _recheck_time(self, entry: PendingAlbumEntry) -> datetime:
        """Return when a pending entry is due for its next verification."""
        interval_days = self.verification_interval_days
        if entry.reason == VerificationReason.PRERELEASE:
            override = self._normalize_recheck_days(self._parse_metadata(entry.metadata).get("recheck_days"))
            interval_days = override if override is not None else self.prerelease_recheck_days
        if (planned_day := entry.planned_release_date) is not None:
            release_at = datetime.combine(planned_day, datetime.min.time(), tzinfo=UTC)
            if entry.last_check_at < release_at:
                return release_at
            if entry.reason == VerificationReason.PRERELEASE and entry.last_check_at.date() == planned_day:
                # Preview tracks can remain read-only for several hours after the start of release day.
                return entry.last_check_at + timedelta(hours=1)
        return entry.last_check_at + timedelta(days=interval_days)

    async def remove_confirmed_aliases(
        self, aliases: tuple[PendingAlbumEntry] | tuple[PendingAlbumEntry, PendingAlbumEntry], *, absent_title: str | None = None
    ) -> bool:
        """Remove confirmed names in one update if the queue entries still match.

        Args:
            aliases: The entries observed before checking the release.
            absent_title: Another title of the first entry's release that must still be outside the queue.

        Returns:
            Whether all the selected pending entries were removed.

        """
        expected = {self._generate_album_key(alias.artist, alias.album): alias for alias in aliases}
        absent_key = self._generate_album_key(aliases[0].artist, absent_title) if absent_title is not None else None

        def remove_aliases(entries: PendingQueue) -> bool:
            """Keep the selection when a record changed during verification."""
            if (absent_key is not None and absent_key in entries) or any(entries.get(key) != alias for key, alias in expected.items()):
                return False
            for key in expected:
                del entries[key]
            return True

        removed = await self._apply_pending_change(remove_aliases)
        if removed and self._dry_run:
            for alias in aliases:
                self._dry_run_actions.append({"action": "remove_from_pending", "artist": alias.artist, "album": alias.album})
        return removed

    async def remove_from_pending(self, artist: str, album: str, *, expected_entry: PendingAlbumEntry | None = None) -> None:
        """Remove an album from the pending list or preview its removal in dry-run mode.

        Args:
            artist: Artist name
            album: Album name
            expected_entry: Entry to compare with disk, defaulting to the cached entry.

        """
        key = self._generate_album_key(artist, album)

        def remove_album(entries: PendingQueue) -> bool:
            """Remove the selected album if its persisted entry matches."""
            entry = entries.get(key)
            selected = expected_entry if expected_entry is not None else self.pending_albums.get(key)
            if entry is None or entry != selected:
                return False
            del entries[key]
            return True

        if not await self._apply_pending_change(remove_album, preview_entry_key=key):
            return
        if self._dry_run:
            self._dry_run_actions.append({"action": "remove_from_pending", "artist": artist.strip(), "album": album.strip()})
        else:
            self.console_logger.info("Removed '%s - %s' from pending verification", artist, album)

    # get_all_pending_albums is now an async method because it needs to acquire the lock
    # to safely access the in-memory cache.
    async def get_all_pending_albums(self) -> list[PendingAlbumEntry]:
        """Get a list of all pending albums with their verification data.

        Retrieves all PendingAlbumEntry objects from the in-memory cache.
        Accesses the in-memory cache asynchronously with a lock.

        Returns:
            List of PendingAlbumEntry objects

        """
        # Acquire lock before accessing the in-memory cache
        async with self._lock:
            # Return all values from the cache
            return list(self.pending_albums.values())

    async def get_verification_batch(self, *, force: bool = False) -> tuple[list[PendingAlbumEntry], int]:
        """Select albums and count the queue at the same point in time.

        Args:
            force: Include albums whose recheck date is in the future.

        Returns:
            Selected entries in queue order and the total number of pending entries.

        """
        if force:
            entries = await self.get_all_pending_albums()
            return entries, len(entries)

        async with self._lock:
            now = datetime.now(UTC)
            return [entry for _, entry in self._due_albums(now)], len(self.pending_albums)

    def _due_albums(self, now: datetime) -> Iterator[tuple[str, PendingAlbumEntry]]:
        """Iterate over due albums while the caller holds the queue lock.

        Args:
            now: Time used to evaluate the whole queue.

        Returns:
            An iterator of due album keys and entries in queue order.

        """
        return ((key, entry) for key, entry in self.pending_albums.items() if now >= self._recheck_time(entry))

    async def get_pending_albums_by_reason(
        self,
        reason: VerificationReason | str,
    ) -> list[PendingAlbumEntry]:
        """Get pending albums filtered by reason.

        Args:
            reason: The reason to filter by (e.g., PRERELEASE, NO_YEAR_FOUND)

        Returns:
            List of PendingAlbumEntry objects matching the reason

        """
        # Normalize reason to enum
        reason_enum = VerificationReason.from_string(reason) if isinstance(reason, str) else reason

        async with self._lock:
            return [entry for entry in self.pending_albums.values() if entry.reason == reason_enum]

    # get_verified_album_keys is now an async method because it needs to acquire the lock
    # to safely access the in-memory cache.
    async def get_verified_album_keys(self) -> set[str]:
        """Get the set of album hash keys that need verification now.

        Uses the same recheck date as the per-album verification check.
        Accesses the in-memory cache asynchronously with a lock.

        Returns:
            Set of album hash keys needing verification

        """
        verified_keys: set[str] = set()

        # Acquire lock before accessing the in-memory cache
        async with self._lock:
            for key_hash, entry in self._due_albums(datetime.now(UTC)):
                self.console_logger.info(
                    "Album '%s - %s' needs verification",
                    entry.artist,
                    entry.album,
                )
                verified_keys.add(key_hash)
                # self.console_logger.debug(

        return verified_keys

    async def _normalize_pending_album_keys(self) -> None:
        """Ensure all in-memory pending keys use cleaned album names.

        Converts legacy keys that still contain raw album names with suffixes.
        After migration, saves the updated pending list to disk.
        """

        def normalize_entries(entries: PendingQueue) -> bool:
            """Normalize any legacy keys in the persisted queue."""
            # Collect updates first, then apply them to avoid modifying dict during iteration
            pending_updates: dict[str, PendingAlbumEntry] = {}
            keys_to_delete: list[str] = []

            for old_key, entry in entries.items():
                new_key = self._generate_album_key(entry.artist, entry.album)
                if new_key != old_key:
                    # Clean album name for storage as well
                    _, cleaned_album = clean_names(
                        entry.artist,
                        "",
                        entry.album,
                        config=self.config,
                        console_logger=self.console_logger,
                        error_logger=self.error_logger,
                    )
                    # Stage the update
                    pending_updates[new_key] = replace(entry, album=cleaned_album)
                    keys_to_delete.append(old_key)

            # Apply all updates
            for new_key, new_entry in pending_updates.items():
                entries[new_key] = new_entry
            for key_to_delete in keys_to_delete:
                del entries[key_to_delete]

            if pending_updates:
                self.console_logger.info(
                    "Normalized %d pending album keys by removing suffixes.",
                    len(pending_updates),
                )
            return bool(pending_updates)

        async with self._lock:
            needs_normalization = any(key != self._generate_album_key(entry.artist, entry.album) for key, entry in self.pending_albums.items())
        if needs_normalization:
            await self._apply_pending_change(normalize_entries)

    async def generate_problematic_albums_report(
        self,
        min_attempts: int = 3,
        report_path: str | None = None,
    ) -> int | None:
        """Count pending albums with enough attempts and export them during a live run.

        The queue stores the latest attempt date. For multiple attempts the
        first attempt date and its elapsed days are unknown.

        Args:
            min_attempts: Minimum number of verification attempts to include in the report
            report_path: Path to save the report (uses config default if None)

        Returns:
            Number of problematic albums found, or None if the report could not be saved.

        """
        async with self._lock:
            report_entries = [entry for entry in self.pending_albums.values() if entry.attempt_count >= min_attempts]

        if self._dry_run:
            return len(report_entries)

        if report_path is None:
            report_path = get_full_log_path(
                self.config,
                "reporting",
                self.config.reporting.problematic_albums_path,
            )

        report_entries.sort(key=lambda entry: entry.attempt_count, reverse=True)
        reported_at = datetime.now(UTC)
        configured_path = Path(report_path)

        def _write_report() -> bool:
            """Replace the report only if its CSV contents have changed."""
            target = configured_path.resolve()
            content = self._format_attempts_report(report_entries, reported_at)
            has_report = target.is_file()
            if has_report and target.read_bytes() == content:
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=target.parent, prefix=f".{target.name}.") as staging_dir:
                staged = Path(staging_dir) / target.name
                staged.write_bytes(content)
                if has_report:
                    copymode(target, staged)
                staged.replace(target)
            return True

        try:
            written = await asyncio.to_thread(_write_report)
        except (OSError, csv.Error):
            self.error_logger.exception(
                "Failed to save problematic albums report to %s (%d albums)",
                report_path,
                len(report_entries),
            )
            return None

        if written:
            self.console_logger.info("Generated problematic albums report: %s (%d albums)", report_path, len(report_entries))
        return len(report_entries)

    @staticmethod
    def _format_attempts_report(entries: list[PendingAlbumEntry], reported_at: datetime) -> bytes:
        """Render the configured report with the dates the queue can substantiate.

        Args:
            entries: Selected albums in report order.
            reported_at: Time used to compute elapsed days.

        Returns:
            The CSV encoded as UTF-8.

        """
        with StringIO(newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["Artist", "Album", "First Attempt", "Last Attempt", "Total Attempts", "Days Since First Attempt", "Status"])
            for entry in entries:
                last_attempt = entry.timestamp.strftime("%Y-%m-%d") if entry.attempt_count > 0 else ""
                first_attempt = last_attempt if entry.attempt_count == 1 else ""
                days_since_first = (reported_at - entry.timestamp).days if first_attempt else ""
                writer.writerow(
                    [entry.artist, entry.album, first_attempt, last_attempt, entry.attempt_count, days_since_first, "Pending verification"]
                )
            return stream.getvalue().encode()

    async def should_auto_verify(self) -> bool:
        """Check if automatic pending verification should run.

        Returns True if:
        - auto_verify_days has passed since last verification
        - No previous verification exists
        - auto_verify_days > 0 (feature enabled)

        Returns:
            True if auto-verify should run, False otherwise

        """
        auto_verify_days = self.config.pending_verification.auto_verify_days

        if auto_verify_days <= 0:
            return False

        pending_path = Path(self.pending_file_path)
        last_verify_path = pending_path.with_name(pending_path.stem + PENDING_LAST_VERIFY_SUFFIX)

        if not last_verify_path.exists():
            self.console_logger.debug("No previous pending verification found, auto-verify needed")
            return True

        try:
            loop = asyncio.get_running_loop()

            def _read_last_verify() -> str:
                with last_verify_path.open(encoding="utf-8") as f:
                    return f.read().strip()

            last_verify_str = await loop.run_in_executor(None, _read_last_verify)
            last_verify = datetime.fromisoformat(last_verify_str)

            if last_verify.tzinfo is None:
                last_verify = last_verify.replace(tzinfo=UTC)

            days_since = (datetime.now(tz=UTC) - last_verify).days

            if days_since >= auto_verify_days:
                self.console_logger.info(
                    "%s needed: %s days since last check %s",
                    LogFormat.label("AUTO-VERIFY-PENDING"),
                    LogFormat.number(days_since),
                    LogFormat.dim(f"(threshold: {auto_verify_days})"),
                )
                return True

            self.console_logger.debug(
                "Auto-verify pending not needed: %d days since last check (threshold: %d)",
                days_since,
                auto_verify_days,
            )
            return False

        except (OSError, ValueError, RuntimeError) as e:
            self.error_logger.warning(
                "Error checking auto-verify pending status for %s; auto-verify fallback due to error: %s",
                last_verify_path,
                e,
            )
            return True  # Run verification if we can't determine last run

    async def update_verification_timestamp(self) -> None:
        """Update the last pending verification timestamp file."""
        pending_path = Path(self.pending_file_path)
        last_verify_path = pending_path.with_name(pending_path.stem + PENDING_LAST_VERIFY_SUFFIX)

        try:
            loop = asyncio.get_running_loop()

            def _write_last_verify() -> None:
                with last_verify_path.open("w", encoding="utf-8") as f:
                    f.write(datetime.now(tz=UTC).isoformat())

            await loop.run_in_executor(None, _write_last_verify)
        except (OSError, ValueError, RuntimeError) as e:
            self.error_logger.warning(
                "Error updating last pending verification date at %s: %s",
                last_verify_path,
                e,
            )
