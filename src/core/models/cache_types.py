"""Pure data types for caching and verification.

These types are defined in core/ because they represent domain data structures
used across multiple layers. Moving them here eliminates layer violations where
core/ was importing from services/.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from core.models.release_record import parse_release_date

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date

# Snapshot versioning
SNAPSHOT_VERSION: str = "2.0"  # 2.0: tracks keyed by Music.app persistent ID

# Delta cache limits
DELTA_MAX_TRACKED_IDS: int = 50_000
DELTA_MAX_AGE: timedelta = timedelta(days=7)


def _utc_now() -> datetime:
    """Return naive UTC datetime for consistency."""
    utc_now = datetime.now(UTC)
    return utc_now.replace(tzinfo=None)


class VerificationReason(StrEnum):
    """Reasons why an album is pending verification."""

    # Original reasons
    NO_YEAR_FOUND = "no_year_found"
    PRERELEASE = "prerelease"

    # Rejection reasons from FALLBACK (Issue #75)
    SUSPICIOUS_YEAR_CHANGE = "suspicious_year_change"
    IMPLAUSIBLE_EXISTING_YEAR = "implausible_existing_year"
    ABSURD_YEAR_NO_EXISTING = "absurd_year_no_existing"
    SPECIAL_ALBUM_COMPILATION = "special_album_compilation"
    SPECIAL_ALBUM_SPECIAL = "special_album_special"
    SPECIAL_ALBUM_REISSUE = "special_album_reissue"
    SUSPICIOUS_ALBUM_NAME = "suspicious_album_name"

    # Additional rejection reasons from year_fallback.py
    VERY_LOW_CONFIDENCE_NO_EXISTING = "very_low_confidence_no_existing"
    IMPLAUSIBLE_MATCHING_YEAR = "implausible_matching_year"
    IMPLAUSIBLE_PROPOSED_YEAR = "implausible_proposed_year"
    STALE_API_DATA_FOR_FRESH_ALBUM = "stale_api_data_for_fresh_album"
    API_CONFLICTS_WITH_RELEASE_YEAR = "api_conflicts_with_release_year"

    @classmethod
    def from_string(cls, value: str) -> VerificationReason:
        """Convert string to VerificationReason, defaulting to NO_YEAR_FOUND."""
        try:
            return cls(value.strip().lower())
        except ValueError:
            return cls.NO_YEAR_FOUND


@dataclass(frozen=True, slots=True)
class PendingAlbumEntry:
    """Immutable entry representing a pending album verification.

    Attributes:
        timestamp: When the last verification attempt was recorded
        artist: Artist name
        album: Album name
        reason: Why the album needs verification
        metadata: JSON-encoded metadata string
        attempt_count: Number of verification attempts made
        deferred_at: When the latest check was deferred without an attempt
    """

    timestamp: datetime
    artist: str
    album: str
    reason: VerificationReason
    metadata: str = ""
    attempt_count: int = 0
    deferred_at: datetime | None = None

    def __post_init__(self) -> None:
        """Keep deferrals at or after the last counted attempt.

        Raises:
            ValueError: If the deferral predates the last attempt.

        """
        if self.deferred_at is not None and self.deferred_at < self.timestamp:
            message = f"Deferral predates the last verification attempt for '{self.artist} - {self.album}'"
            raise ValueError(message)

    @property
    def last_check_at(self) -> datetime:
        """Return the time used to schedule the next check."""
        return self.deferred_at or self.timestamp

    @property
    def planned_release_date(self) -> date | None:
        """Read the day recorded in the queue metadata, including for CSV rows written by older versions."""
        if not self.metadata:
            return None
        try:
            metadata = json.loads(self.metadata)
        except json.JSONDecodeError:
            return None  # Legacy rows may have free-form metadata.
        return parse_release_date(metadata.get("planned_release_date")) if isinstance(metadata, dict) else None

    def after_recheck(self, checked_at: datetime, *, count_attempt: bool) -> PendingAlbumEntry:
        """Apply the completed or deferred check to this entry.

        Args:
            checked_at: When the check occurred.
            count_attempt: Whether a verification attempt took place.

        Returns:
            The entry with its schedule and, for an attempt, its verification history updated.

        """
        if count_attempt:
            return replace(self, timestamp=checked_at, attempt_count=self.attempt_count + 1, deferred_at=None)
        return replace(self, deferred_at=max(checked_at, self.last_check_at))


YEAR_LENGTH = 4


def is_lock_year(year: str) -> bool:
    """Return True when `year` can be written to and read back from the lock file: exactly four digits."""
    return len(year) == YEAR_LENGTH and year.isdigit()


class LockSource(StrEnum):
    """How an album's year came to be locked."""

    DIALOG = "dialog"
    COMMAND = "command"


@dataclass(frozen=True, slots=True)
class YearLock:
    """A year a person chose for an album; the year step defends it and never asks the providers about it.

    Attributes:
        artist: Album artist, as the year step groups albums
        album: Album name
        year: The locked year
        locked_at: When the lock was recorded
        source: Dialog answer or `lock_year` command
    """

    artist: str
    album: str
    year: str
    locked_at: datetime
    source: LockSource

    def __post_init__(self) -> None:
        """Refuse a lock that could not be read back from the file: blank names, a year that is not four digits, a naive time.

        Raises:
            ValueError: The lock would be dropped with a warning on the next start
        """
        if not self.artist.strip() or not self.album.strip():
            msg = "A lock needs an artist and album"
            raise ValueError(msg)
        if not is_lock_year(self.year):
            msg = f"A lock needs a four-digit year, got '{self.year}'"
            raise ValueError(msg)
        if self.locked_at.tzinfo is None:
            msg = "A lock's locked_at must be timezone-aware"
            raise ValueError(msg)


@dataclass(slots=True)
class AlbumCacheEntry:
    """Album cache entry with timestamp for TTL management."""

    artist: str
    album: str
    year: str
    timestamp: float
    confidence: int = 0  # 0-100, higher = more trustworthy


@dataclass
class LibraryCacheMetadata:
    """Metadata describing the stored snapshot."""

    last_full_scan: datetime
    library_mtime: datetime
    track_count: int
    snapshot_hash: str
    version: str = SNAPSHOT_VERSION
    last_force_scan_time: str | None = None  # ISO format datetime
    track_fingerprints: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize metadata to a JSON-friendly dict."""
        return {
            "version": self.version,
            "last_full_scan": self.last_full_scan.isoformat(),
            "library_mtime": self.library_mtime.isoformat(),
            "track_count": self.track_count,
            "snapshot_hash": self.snapshot_hash,
            "last_force_scan_time": self.last_force_scan_time,
            "track_fingerprints": self.track_fingerprints,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LibraryCacheMetadata:
        """Create metadata from stored json."""
        track_fingerprints = data.get("track_fingerprints", {})
        if not isinstance(track_fingerprints, dict) or not all(
            isinstance(track_id, str) and isinstance(fingerprint, str) for track_id, fingerprint in track_fingerprints.items()
        ):
            msg = "Invalid track fingerprints in snapshot metadata"
            raise ValueError(msg)
        return cls(
            version=data.get("version", SNAPSHOT_VERSION),
            last_full_scan=datetime.fromisoformat(data["last_full_scan"]),
            library_mtime=datetime.fromisoformat(data["library_mtime"]),
            track_count=int(data["track_count"]),
            snapshot_hash=str(data["snapshot_hash"]),
            last_force_scan_time=data.get("last_force_scan_time"),
            track_fingerprints=track_fingerprints,
        )


@dataclass
class LibraryDeltaCache:
    """Delta cache tracking incremental processing state."""

    last_run: datetime
    processed_track_ids: set[str] = field(default_factory=set)
    field_hashes: dict[str, str] = field(default_factory=dict)
    tracked_since: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to disk format."""
        return {
            "last_run": self.last_run.isoformat(),
            "processed_track_ids": sorted(self.processed_track_ids),
            "field_hashes": dict(self.field_hashes),
            "tracked_since": (self.tracked_since or self.last_run).isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LibraryDeltaCache:
        """Deserialize delta cache."""
        tracked_since_raw = data.get("tracked_since")
        tracked_since = datetime.fromisoformat(str(tracked_since_raw or "")) if tracked_since_raw else None
        raw_field_hashes: dict[str, str] = data.get("field_hashes", {})
        return cls(
            last_run=datetime.fromisoformat(data["last_run"]),
            processed_track_ids=set(map(str, data.get("processed_track_ids", []))),
            field_hashes=dict(raw_field_hashes),
            tracked_since=tracked_since,
        )

    def should_reset(self, *, now: datetime | None = None) -> bool:
        """Return True if delta should be cleared because of size or age limits."""
        current_time = now or _utc_now()
        if len(self.processed_track_ids) >= DELTA_MAX_TRACKED_IDS:
            return True
        tracked_ref = self.tracked_since or self.last_run
        return current_time - tracked_ref > DELTA_MAX_AGE

    def add_processed_ids(self, track_ids: Iterable[str]) -> None:
        """Add processed track identifiers while respecting limits."""
        current_time = _utc_now()
        if self.should_reset(now=current_time):
            self.processed_track_ids.clear()
            self.tracked_since = current_time

        self.processed_track_ids.update(track_ids)
        if self.tracked_since is None:
            self.tracked_since = current_time
