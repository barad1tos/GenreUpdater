"""Refactored Music Updater core class.

This is a streamlined version that uses the new modular components.
"""

from __future__ import annotations

import subprocess
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from app.features.verify.database_verifier import DatabaseVerifier
from app.genre_update import GenreUpdateService
from app.pending_schedule import PendingSchedule
from app.pipeline_snapshot import PipelineSnapshotManager
from app.track_cleaning import TrackCleaningService
from app.year_update import YearUpdateService
from core.apple_script_names import NOTIFY_YEAR_CHANGES
from core.logger import LogFormat, get_full_log_path
from core.models.cache_types import SNAPSHOT_VERSION, VerificationReason
from core.models.metadata_utils import is_music_app_running
from core.models.track_status import can_edit_metadata, is_available_status, is_prerelease_status
from core.models.validators import is_valid_year
from core.models.protocols import YearLookupFailedError, YearLookupUnavailableError
from core.models.release_record import CatalogTrack, PlannedRelease, tracklist_bonus, tracklist_evidence
from core.run_tracking import IncrementalRunTracker
from core.tracks.artist_renamer import ArtistRenamer
from core.tracks.genre_manager import GenreManager
from core.tracks.incremental_filter import IncrementalFilterService
from core.tracks.prerelease_handler import requires_album_release, waits_for_album_release
from core.tracks.track_delta import carry_tool_record, find_changed_years, has_identity_changed, year_text
from core.tracks.track_processor import TrackProcessor
from core.tracks.update_executor import FillMissingYear
from core.tracks.year_retriever import YearRetriever
from core.tracks.year_utils import album_group_artist
from metrics.change_reports import (
    load_track_list,
    save_changes_report,
    sync_track_list_with_current,
)
from metrics.pending_reports import PendingReports
from services.api.request_executor import refresh_provider_cache
from services.api.year_scoring import matches_lookup_release
from services.apple.applescript_executor import inherit_script_lock

if TYPE_CHECKING:
    from datetime import datetime
    from typing import Literal

    from core.models.cache_types import PendingAlbumEntry
    from core.models.track_models import ChangeLogEntry, TrackDict
    from metrics.pending_reports import PendingWriteJournal
    from services.cache.api_cache import ApiCacheService
    from services.dependency_container import DependencyContainer


NOTIFIED_ALBUMS = 3
NOTIFY_TIMEOUT_SECONDS = 15


def _settled_album(tracks: list[TrackDict], artist: str, titles: tuple[str, str]) -> list[TrackDict]:
    """Find one current library group whose year agrees with its release dates.

    Args:
        tracks: Current Music.app tracks for the artist.
        artist: Exact album artist used in the queue.
        titles: The two names under consideration.
    Returns:
        The matching group with a complete set of distinct persistent IDs, if its year is settled.

    """
    album_tracks = [track for track in tracks if album_group_artist(track) == artist and track.album in titles]
    if len({track.album for track in album_tracks}) != 1:
        return []
    track_ids = {track.id.strip() for track in album_tracks}
    if "" in track_ids or len(track_ids) != len(album_tracks):
        return []
    year = year_text(album_tracks[0].year)
    return (
        album_tracks
        if is_valid_year(year)
        and all(is_available_status(track.track_status) and year_text(track.year) == year_text(track.release_year) == year for track in album_tracks)
        else []
    )


def _same_track_ids(previous: list[TrackDict], current: list[TrackDict], artist: str, previous_title: str) -> bool:
    """Confirm a renamed album against the snapshot's complete persistent ID set.

    Args:
        previous: Tracks in the saved snapshot.
        current: The settled Music.app group.
        artist: Album artist common to both names.
        previous_title: The name absent from the current group.

    Returns:
        Whether every track of the old group belongs to the current group and vice versa.

    """
    prior_ids = [track.id for track in previous if album_group_artist(track) == artist and track.album == previous_title]
    return len(prior_ids) == len(current) and set(prior_ids) == {track.id for track in current}


def _settled_alias(tracks: list[TrackDict], previous: list[TrackDict], entry: PendingAlbumEntry, queued_titles: set[str]) -> list[TrackDict]:
    """Find one settled library group with a compatible title or the original persistent IDs."""
    artist, title = entry.artist, entry.album
    groups: dict[str, list[TrackDict]] = {}
    for track in tracks:
        if album_group_artist(track) == artist:
            groups.setdefault(track.album, []).append(track)
    if title in groups:
        return []
    original = [track for track in previous if track.album == title and album_group_artist(track) == artist]
    overlapping = [rows for rows in groups.values() if _same_track_ids(original, rows, artist, title)]
    compatible = overlapping or [rows for alias, rows in groups.items() if matches_lookup_release(title, alias, normalize_editions=False)]
    if len(compatible) != 1:
        return []
    (candidate,) = compatible
    if original and not overlapping and not tracklist_bonus(_catalog_tracks(original), _catalog_tracks(candidate), whole_seconds=False):
        return []
    alias = candidate[0].album
    return [] if alias in queued_titles else _settled_album(candidate, artist, (alias, alias))


def _catalog_tracks(tracks: list[TrackDict]) -> tuple[CatalogTrack, ...]:
    """Project library rows to the names and timings understood by catalogs."""
    return tuple(CatalogTrack(track.name, track.duration_ms) for track in tracks)


def _alias_evidence(tracks: list[TrackDict]) -> set[tuple[str, str, str, str, int | None]]:
    """Capture the library fields that must agree across two reads of a settled alias."""
    return {(track.id, track.album, year_text(track.year), track.name, track.duration_ms) for track in tracks}


def _unique_pending_tracks(tracks: list[TrackDict]) -> list[TrackDict]:
    """Use the first library row for each persistent ID, as the year writer does."""
    unique: dict[str, TrackDict] = {}
    for track in tracks:
        if track.id.strip():
            unique.setdefault(track.id, track)
    return list(unique.values())


class LibraryFetchError(RuntimeError):
    """Music.app returned no tracks for a library known to hold tracks.

    Not retryable within the run: the AppleScript fetch path is broken and needs fixing.
    """


class MusicUpdater:
    """Orchestrates music library updates using modular components.

    Args:
        deps: Dependency container with all required services

    """

    def __init__(self, deps: DependencyContainer) -> None:
        self.deps = deps
        self.app_config = deps.app_config
        self.console_logger = deps.console_logger
        self.error_logger = deps.error_logger
        self.analytics = deps.analytics
        self.pending_reports = PendingReports(self.app_config, self.console_logger, self.error_logger)

        # Initialize components
        self.track_processor: TrackProcessor = TrackProcessor(
            ap_client=deps.ap_client,
            cache_service=deps.cache_service,
            library_snapshot_service=deps.library_snapshot_service,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            config=deps.app_config,
            analytics=deps.analytics,
            dry_run=deps.dry_run,
        )

        rename_config_path = self._resolve_artist_rename_config_path(deps)
        self.artist_renamer = ArtistRenamer(
            track_processor=self.track_processor,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            config_path=rename_config_path,
        )
        self.track_processor.set_artist_renamer(self.artist_renamer)

        self.genre_manager = GenreManager(
            track_processor=self.track_processor,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            analytics=deps.analytics,
            config=deps.app_config,
            dry_run=deps.dry_run,
        )

        self.year_retriever = YearRetriever(
            track_processor=self.track_processor,
            cache_service=deps.cache_service,
            external_api=deps.external_api_service,
            pending_verification=deps.pending_verification_service,
            retry_handler=deps.retry_handler,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            analytics=deps.analytics,
            config=deps.app_config,
            dry_run=deps.dry_run,
            year_locks=deps.year_lock_service,
        )

        self.database_verifier = DatabaseVerifier(
            ap_client=deps.ap_client,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            db_verify_logger=deps.db_verify_logger,
            analytics=deps.analytics,
            config=deps.app_config,
            dry_run=deps.dry_run,
        )

        self.incremental_filter = IncrementalFilterService(
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            analytics=deps.analytics,
            config=deps.app_config,
            dry_run=deps.dry_run,
            track_list_loader=load_track_list,
        )

        # Pipeline snapshot manager
        self.snapshot_manager: PipelineSnapshotManager = PipelineSnapshotManager(
            track_processor=self.track_processor,
            console_logger=deps.console_logger,
        )

        # Track cleaning service
        self.cleaning_service = TrackCleaningService(
            track_processor=self.track_processor,
            config=deps.app_config,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
        )

        # Year update service
        self.year_service = YearUpdateService(
            track_processor=self.track_processor,
            year_retriever=self.year_retriever,
            snapshot_manager=self.snapshot_manager,
            config=deps.app_config,
            console_logger=deps.console_logger,
            error_logger=deps.error_logger,
            cleaning_service=self.cleaning_service,
            artist_renamer=self.artist_renamer,
            year_locks=deps.year_lock_service,
            dry_run=deps.dry_run,
        )

        # Genre update service
        self.genre_service = GenreUpdateService(
            track_processor=self.track_processor,
            genre_manager=self.genre_manager,
            config=deps.app_config,
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            cleaning_service=self.cleaning_service,
            artist_renamer=self.artist_renamer,
        )

        # Track id → the year the last snapshot held, for tracks whose year now differs; the year step reads it
        self._previous_years: dict[str, str] = {}

        # Dry run context
        self.dry_run_mode = ""
        self.dry_run_test_artists: set[str] = set()

    def set_dry_run_context(self, mode: str, test_artists: set[str]) -> None:
        """Set the dry-run context for the updater.

        Args:
            mode: The dry-run mode
            test_artists: Set of test artists for filtering

        """
        self.dry_run_mode = mode
        self.dry_run_test_artists = test_artists
        # Also set context on track_processor
        self.track_processor.set_dry_run_context(mode, test_artists)
        # Propagate test artists to year_service for filtering
        self.year_service.set_test_artists(test_artists)
        # Propagate test artists to genre_service for filtering
        self.genre_service.set_test_artists(test_artists)

    def _resolve_artist_rename_config_path(self, deps: DependencyContainer) -> Path:
        """Resolve absolute path to artist rename configuration file.

        Handles both absolute and relative paths from config. For relative paths,
        resolves against the parent directory of the main config file.

        Args:
            deps: Dependency container with config_path attribute.

        Returns:
            Absolute Path to the artist rename YAML configuration file.

        """
        config_entry = self.app_config.artist_renamer.config_path
        candidate = Path(config_entry)
        if candidate.is_absolute():
            return candidate
        base_path = getattr(deps, "config_path", None)
        if isinstance(base_path, Path):
            config_root = base_path.parent
        elif isinstance(base_path, str):
            config_root = Path(base_path).expanduser().resolve().parent
        else:
            config_root = Path.cwd()
        return config_root / candidate

    async def run_clean_artist(self, artist: str) -> None:
        """Clean track names for a specific artist.

        Args:
            artist: Artist name to process

        """
        self.console_logger.info("Starting clean operation for artist: %s", artist)

        # Check if Music app is running
        if not is_music_app_running(self.error_logger):
            self.error_logger.error(
                "Music.app is not running - cannot perform clean_artist for '%s'. Please start Music.app before running this script.",
                artist,
            )
            return

        # Fetch tracks for artist
        tracks = await self.track_processor.fetch_tracks_async(artist=artist)
        if not tracks:
            self.console_logger.warning("No tracks found for artist: %s", artist)
            return

        self.console_logger.info("Found %d tracks for artist %s", len(tracks), artist)

        # Process tracks and collect results
        updated_tracks, changes_log = await self.cleaning_service.process_all_tracks(tracks, artist)

        # Save results if any tracks were updated
        if updated_tracks and not self.deps.dry_run:
            await self._save_clean_results(changes_log)

        self.console_logger.info(
            "Clean operation complete. Updated %d tracks for artist %s",
            len(updated_tracks),
            artist,
        )

    async def run_revert_years(self, artist: str, album: str | None, backup_csv: str | None = None) -> None:
        """Revert year updates for an artist (optionally per album).

        Uses backup CSV if provided; otherwise uses the latest changes_report.csv.
        """
        await self.year_service.run_revert_years(artist, album, backup_csv)

    async def run_restore_release_years(
        self,
        artist: str | None = None,
        album: str | None = None,
        threshold: int = 5,
    ) -> None:
        """Restore year from Apple Music's release_year field.

        Finds albums where 'year' differs dramatically from 'release_year'
        and updates year to match release_year.

        Args:
            artist: Optional artist name filter.
            album: Optional album name filter (requires artist).
            threshold: Year difference threshold (default: 5 years).

        """
        await self.year_service.run_restore_release_years(artist, album, threshold)

    async def run_lock_year(self, artist: str, album: str, year: str) -> bool:
        """Return whether the album's year was locked."""
        return await self.year_service.run_lock_year(artist, album, year)

    async def run_unlock_year(self, artist: str, album: str) -> bool:
        """Return whether an existing album year lock was removed."""
        return await self.year_service.run_unlock_year(artist, album)

    async def _save_clean_results(self, changes_log: list[ChangeLogEntry]) -> None:
        """Save cleaning results to CSV and changes report.

        Args:
            changes_log: List of change log entries

        """
        # Sync with the database
        csv_path = get_full_log_path(self.app_config, "csv_output_file", "csv/track_list.csv")
        # Fetch ALL current tracks for complete synchronization
        all_current_tracks = await self.track_processor.fetch_tracks_async()

        await sync_track_list_with_current(
            all_current_tracks,
            csv_path,
            console_logger=self.console_logger,
            error_logger=self.error_logger,
        )

        # Save changes report
        if changes_log:
            changes_path = get_full_log_path(self.app_config, "changes_report_file", "csv/changes_report.csv")
            save_changes_report(
                changes_log,
                changes_path,
                console_logger=self.console_logger,
                error_logger=self.error_logger,
                compact_mode=self.app_config.reporting.change_display_mode == "compact",
            )

    async def run_update_years(self, artist: str | None, force: bool, fresh: bool = False) -> None:
        """Update album years for all or specific artist.

        Args:
            artist: Optional artist filter
            force: Force update even if year exists
            fresh: Fresh mode - invalidate cache before processing, implies force
        """
        await self.year_service.run_update_years(artist, force, fresh)

    async def run_update_genres(self, artist: str | None, force: bool) -> None:
        """Update genres for all or specific artist.

        Args:
            artist: Optional artist filter.
            force: Force update even if genre exists.
        """
        await self.genre_service.run_update_genres(artist, force)

    def _skip_locked_pending_album(self, artist: str, album: str) -> bool:
        """Log and return whether a year lock prevents pending verification."""
        locked_year = self.deps.year_lock_service.get_locked_year(artist, album)
        if locked_year is None:
            return False
        self.console_logger.info(
            "%s %s | %s - %s is locked at %s",
            LogFormat.label("PENDING"),
            LogFormat.dim("SKIP"),
            artist,
            album,
            locked_year,
        )
        return True

    async def _close_pending_aliases(
        self,
        entry: PendingAlbumEntry,
        siblings: list[PendingAlbumEntry],
        previous: list[TrackDict],
        queued_titles: set[str],
    ) -> tuple[tuple[PendingAlbumEntry, ...], bool] | None:
        """Close records for a release whose identity and year are already established.

        Args:
            entry: The currently selected queue entry.
            siblings: Other current entries for the same artist eligible for alias matching.
            previous: Snapshot loaded before checking the batch.
            queued_titles: The same artist's queued names, including other reasons.

        Returns:
            The confirmed entries and whether they were removed, or None when the identity is unconfirmed.

        """
        artist = entry.artist
        tracks = await self.track_processor.fetch_tracks_async(artist=artist, force_refresh=True)
        for sibling in siblings:
            titles = entry.album, sibling.album
            if self._skip_locked_pending_album(artist, sibling.album):
                continue
            current = _settled_album(tracks, artist, titles)
            if not current:
                continue
            former_title = sibling.album if current[0].album == entry.album else entry.album
            if _same_track_ids(previous, current, artist, former_title):
                identity = "matching Music.app persistent IDs"
            elif matches_lookup_release(*titles, normalize_editions=False):
                evidence = await self.deps.external_api_service.get_catalog_release(
                    artist, titles, year=year_text(current[0].year), track_names=tuple(track.name for track in current)
                )
                if evidence is None:
                    continue
                tracks = await self.track_processor.fetch_tracks_async(artist=artist, force_refresh=True)
                current = _settled_album(tracks, artist, titles)
                if not current or not evidence.matches_library(year_text(current[0].year), (track.name for track in current)):
                    continue
                identity = f"{evidence.provider} release {evidence.release_id} and its complete track list"
            else:
                continue
            if any(self._skip_locked_pending_album(artist, title) for title in titles):
                continue
            aliases = entry, sibling
            removed = await self.deps.pending_verification_service.remove_confirmed_aliases(aliases)
            if removed:
                self.console_logger.info("Verified pending titles '%s' and '%s' for '%s' using %s", *titles, artist, identity)
            else:
                self.console_logger.warning(
                    "Deferred verified titles '%s' and '%s' for '%s' because the queue update could not be applied", *titles, artist
                )
            return aliases, removed
        return await self._close_single_pending_alias(entry, queued_titles, previous, tracks)

    async def _close_single_pending_alias(
        self, entry: PendingAlbumEntry, queued_titles: set[str], previous: list[TrackDict], tracks: list[TrackDict]
    ) -> tuple[tuple[PendingAlbumEntry], bool] | None:
        """Acknowledge one queued name after its live library alias is independently confirmed."""
        artist = entry.artist
        if not (current := _settled_alias(tracks, previous, entry, queued_titles)):
            return None
        alias = current[0].album
        titles = (entry.album, alias)
        if self._skip_locked_pending_album(artist, alias):
            return None

        if _same_track_ids(previous, current, artist, entry.album):
            identity = "matching Music.app persistent IDs"
        else:
            year = year_text(current[0].year)
            observed = _alias_evidence(current)
            library_tracks = _catalog_tracks(current)
            track_names = tuple(track.name for track in library_tracks)
            evidence = await self.deps.external_api_service.get_catalog_release(
                artist, titles, year=year, track_names=track_names, library_tracks=library_tracks
            )
            if evidence is None or not evidence.matches_library(year, track_names):
                return None
            live = await self.track_processor.fetch_tracks_async(artist=artist, force_refresh=True)
            if _alias_evidence(_settled_alias(live, previous, entry, queued_titles)) != observed:
                return None
            identity = f"{evidence.provider} release {evidence.release_id} and its complete track list"

        if any(self._skip_locked_pending_album(artist, title) for title in titles):
            return None
        aliases = (entry,)
        removed = await self.deps.pending_verification_service.remove_confirmed_aliases(aliases, absent_title=alias)
        if removed:
            self.console_logger.info("Verified pending title '%s' as '%s' for '%s' using %s", *titles, artist, identity)
        else:
            self.console_logger.warning(
                "Deferred verified title '%s' as '%s' for '%s' because the queue update could not be applied", *titles, artist
            )
        return aliases, removed

    async def _pending_release_state(
        self, entry: PendingAlbumEntry, album_rows: list[TrackDict], mode: str
    ) -> Literal["prerelease", "unconfirmed"] | None:
        """Check fresh index statuses, including prerelease tracks absent from the artist read."""
        artist, album = entry.artist, entry.album
        if waits_for_album_release(mode, (track.track_status for track in album_rows if not track.id.strip())):
            return "prerelease"

        try:
            index = await self.deps.ap_client.fetch_all_track_states()
            album_ids = {track.id for track in album_rows if track.id.strip()}
            if not index or not album_ids.issubset(index):
                return "unconfirmed"
            if waits_for_album_release(mode, (index[track_id].status for track_id in album_ids)):
                return "prerelease"
            if waits_for_album_release(mode, (track.track_status for track in album_rows)):
                return "unconfirmed"  # The album read and the live index disagree.

            prerelease_ids = {track_id for track_id, state in index.items() if is_prerelease_status(state.status)}
            prereleases = await self.track_processor.fetch_tracks_by_ids(sorted(prerelease_ids)) if prerelease_ids else []
        except (OSError, ValueError, RuntimeError):
            self.error_logger.exception("Could not confirm live prerelease tracks for '%s - %s'", artist, album)
            return "unconfirmed"

        if {track.id for track in prereleases if is_prerelease_status(track.track_status)} != prerelease_ids:
            return "unconfirmed"
        if any(track.album == album and album_group_artist(track) == artist for track in prereleases):
            return "prerelease"
        return None

    async def _lookup_pending_year(self, entry: PendingAlbumEntry) -> tuple[str | PlannedRelease | None, tuple[CatalogTrack, ...]]:
        """Capture the evidence used to rank a pending album from its current tracks."""
        scored_tracklist: tuple[CatalogTrack, ...] = ()

        async def read_tracklist() -> tuple[CatalogTrack, ...]:
            """Read Music.app once the catalogs offer competing years."""
            nonlocal scored_tracklist
            tracks = await self.track_processor.fetch_tracks_async(artist=entry.artist, force_refresh=True)
            album_tracks = _unique_pending_tracks(
                [track for track in tracks if track.album == entry.album and album_group_artist(track) == entry.artist]
            )
            scored_tracklist = tracklist_evidence(CatalogTrack(track.name, track.duration_ms) for track in album_tracks).get("tracklist", ())
            return scored_tracklist

        year, _, _, _ = await self.deps.external_api_service.get_album_year(entry.artist, entry.album, update_pending=False, tracklist=read_tracklist)
        return year, scored_tracklist

    async def _verify_single_pending_album(
        self,
        entry: PendingAlbumEntry,
        year: str | PlannedRelease | None,
        journal: PendingWriteJournal | None,
        *,
        scored_tracklist: tuple[CatalogTrack, ...] = (),
    ) -> tuple[bool, bool] | Literal["locked", "prerelease", "stale", "tracklist_changed", "unconfirmed"] | None:
        """Apply the providers' year to the editable tracks of a pending album.

        Args:
            entry: Pending entry selected for this run
            year: Year found by providers, if available
            journal: Write-ahead journal for a real verification run
            scored_tracklist: Track evidence provided to the year lookup

        Returns:
            Whether any tracks were written and whether all editable tracks have the target year.
            Returns a reason string when writes are deferred, or None if no year or tracks were found.

        """
        artist, album = entry.artist, entry.album
        recorded_day = entry.planned_release_date
        fill_only = isinstance(year, PlannedRelease) or recorded_day is not None
        prerelease_mode = "mark_only" if fill_only else self.app_config.year_retrieval.processing.prerelease_handling
        confirm_release = requires_album_release(prerelease_mode)
        refresh = journal is not None or confirm_release or bool(scored_tracklist)
        tracks = await self.track_processor.fetch_tracks_async(artist=artist, force_refresh=refresh) if year else []
        if self._skip_locked_pending_album(artist, album):
            return "locked"
        if recorded_day is not None and isinstance(year, str) and year != str(recorded_day.year):
            self.console_logger.warning("Catalog year %s for '%s - %s' disagrees with its recorded release day %s", year, artist, album, recorded_day)
            return None
        album_rows = [track for track in tracks if track.album == album and album_group_artist(track) == artist]
        album_tracks = _unique_pending_tracks(album_rows)
        if year and scored_tracklist and not isinstance(year, PlannedRelease):
            observed = Counter(CatalogTrack(track.name, track.duration_ms) for track in album_tracks)
            if observed != Counter(scored_tracklist):
                self.console_logger.info("Deferred year update for '%s - %s': its tracklist changed since the lookup", artist, album)
                return "tracklist_changed"
        if not year or not album_tracks:
            return None
        queue_guard = self.deps.pending_verification_service.hold_current_entry(entry) if journal is not None else nullcontext(True)
        async with queue_guard as is_current:
            if not is_current:
                self.console_logger.info("Deferred year update for '%s - %s' because its pending entry could not be held current", artist, album)
                return "stale"
            if confirm_release and (release_state := await self._pending_release_state(entry, album_rows, prerelease_mode)) is not None:
                if release_state == "prerelease":
                    self.console_logger.info("Deferred year update for '%s - %s': tracks in prerelease (%s mode)", artist, album, prerelease_mode)
                else:
                    self.console_logger.warning("Deferred year update for '%s - %s': unconfirmed track statuses in Music.app", artist, album)
                return release_state
            target_year = year.year if isinstance(year, PlannedRelease) else year
            write_year = FillMissingYear(target_year, acknowledge_skip=journal.skip if journal is not None else None) if fill_only else target_year
            pending_tracks = [track for track in album_tracks if not year_text(track.year)] if fill_only else album_tracks
            written, changes = await self.year_retriever.write_album_year(
                artist,
                album,
                album_tracks=pending_tracks,
                year=write_year,
                reason="pipeline",
                before_write=journal.prepare if journal is not None else None,
            )
        if journal is not None:
            journal.confirm(changes)
        if isinstance(write_year, FillMissingYear) and write_year.saw_prerelease:
            return "prerelease"
        # Wait for at least one editable track and include confirmed writes returned as copies.
        editable = [track for track in album_tracks if can_edit_metadata(track.track_status)]
        confirmed_ids = {track.id for track in written if year_text(track.year) == target_year}
        complete = bool(editable) and all(
            track.id in confirmed_ids or (bool(year_text(track.year)) if fill_only else year_text(track.year) == target_year) for track in editable
        )

        if complete:
            self.console_logger.debug(
                "  %s %s - %s",
                LogFormat.success(target_year),
                artist,
                album,
            )
        return bool(written), complete

    async def _persist_pending_results(self, verified: list[PendingAlbumEntry], journal: PendingWriteJournal | None) -> bool:
        """Acknowledge completed albums after publishing live writes, or record the dry-run removal."""
        outside_edits: set[tuple[str, str]] = set()
        if journal is not None and (journal.state.prepared or journal.state.confirmed):
            observed = await self.deps.ap_client.fetch_all_track_states()
            if not observed:
                self.error_logger.error("Pending year writes remain staged in %s: Music.app returned no track index", journal.path)
                return False
            outside_edits = journal.reconcile(observed)
            if not await self._publish_pending_writes(journal, journal.snapshot_changes(observed)):
                return False
        elif journal is not None and journal.path.exists():
            journal.finish()
        verified[:] = [entry for entry in verified if (entry.artist, entry.album) not in outside_edits]
        for entry in verified:
            await self.deps.pending_verification_service.remove_from_pending(entry.artist, entry.album, expected_entry=entry)
        return True

    async def _publish_pending_writes(self, journal: PendingWriteJournal, snapshot_changes: list[ChangeLogEntry]) -> bool:
        changes = journal.state.confirmed
        try:
            report_saved = not changes or self.pending_reports.save(changes, journal=journal)
        finally:
            if snapshot_changes:
                await self.snapshot_manager.persist_pending_years(snapshot_changes)
        if report_saved:
            pending = self.deps.pending_verification_service
            for artist, album in sorted(journal.state.outside_edits):
                entry = await pending.get_entry(artist, album)
                if entry is not None and await pending.is_verification_needed(artist, album):
                    await pending.record_recheck(artist, album, strict=True, expected_entry=entry)
            journal.finish()
        return report_saved

    async def _recover_pending_writes(self) -> set[tuple[str, str]] | None:
        """Recover interrupted writes while holding the pending write lock."""
        paths = self.pending_reports.journal_paths()
        if not paths:
            return set()
        observed = await self.deps.ap_client.fetch_all_track_states()
        if not observed:
            self.error_logger.error("Cannot recover pending year writes: Music.app returned no track index")
            return None

        outside_edits: set[tuple[str, str]] = set()
        for path in paths:
            try:
                journal = self.pending_reports.load_journal(path)
                outside_edits.update(journal.reconcile(observed))
                if not await self._publish_pending_writes(journal, journal.snapshot_changes(observed)):
                    return None
            except (OSError, ValueError):
                self.error_logger.exception("Cannot recover pending year writes from %s", path)
                return None
        if outside_edits:
            self.console_logger.info("Deferred %d pending albums with separately edited years during recovery", len(outside_edits))
        return outside_edits

    async def run_scheduled_pending(self, revision: str) -> bool:
        """Run pending verification as its own LaunchAgent invocation when needed.

        Args:
            revision: The deployed year search revision.

        Returns:
            Whether this launch was used to process the pending queue.
        """
        with self.pending_reports.lock_writes() as descriptor:
            if descriptor is None:
                return False
            queue = self.deps.pending_verification_service
            entries = await queue.get_all_pending_albums()
            schedule = PendingSchedule.open(self.pending_reports.schedule_path, revision, entries)
            recovering = self.pending_reports.has_unfinished_writes()
            if schedule.take_main_turn():
                self.console_logger.info("LaunchAgent selected the main pipeline after pending verification")
                return False
            due, _ = await queue.get_verification_batch()
            candidates = schedule.select(entries, due)
            date_checks = queue.prerelease_date_candidates(entries)
            if not candidates and not date_checks and not recovering:
                self.console_logger.info("LaunchAgent found no pending albums due for verification")
                return False
            if not self.pending_reports.retry():
                return False
            schedule.start_pending()
            self.console_logger.info(
                "LaunchAgent selected pending verification (%d eligible albums, recovery=%s)", len(set(candidates) | set(date_checks)), recovering
            )
            await self._run_locked_pending(False, descriptor, selection=(candidates, len(entries)), schedule=schedule, date_checks=date_checks)
            return True

    async def _confirm_prerelease_dates(self, entries: list[PendingAlbumEntry], outside_edits: set[tuple[str, str]]) -> None:
        """Look up dates for the pending rows while leaving Music.app untouched."""
        for entry in entries:
            if (entry.artist, entry.album) in outside_edits:
                continue
            try:
                with refresh_provider_cache():
                    planned, _, _, _ = await self.deps.external_api_service.get_album_year(entry.artist, entry.album, planned_release_only=True)
            except YearLookupUnavailableError:
                # The catalog reports the failure. Keep the original year verification due time and retry date discovery tomorrow.
                planned = None
            release_day = planned.release_date if isinstance(planned, PlannedRelease) else None
            saved = await self.deps.pending_verification_service.record_prerelease_date_check(entry, release_day)
            if saved and release_day is not None:
                self.console_logger.info("Scheduled prerelease verification for '%s - %s' on %s", entry.artist, entry.album, release_day.isoformat())

    async def run_verify_pending(self, _force: bool = False) -> None:
        """Re-verify albums that are pending year verification.

        Interrupted writes must be recovered before starting a live verification.

        Args:
            _force: Recheck pending albums before their scheduled date

        """
        if self.deps.dry_run:
            await self._run_verify_pending(_force, None, set())
            return
        with self.pending_reports.lock_writes() as descriptor:
            if descriptor is not None and self.pending_reports.retry():
                await self._run_locked_pending(_force, descriptor)

    async def _run_locked_pending(
        self,
        force: bool,
        descriptor: int,
        *,
        selection: tuple[list[PendingAlbumEntry], int] | None = None,
        schedule: PendingSchedule | None = None,
        date_checks: list[PendingAlbumEntry] | None = None,
    ) -> None:
        """Recover prior writes and run verification under the inherited lock."""
        outside_edits = await self._recover_pending_writes()
        if outside_edits is None:
            msg = "Pending year verification stopped because interrupted writes could not be recovered"
            raise RuntimeError(msg)
        if date_checks and schedule is not None:
            await self._confirm_prerelease_dates(date_checks, outside_edits)
            queue = self.deps.pending_verification_service
            entries = await queue.get_all_pending_albums()
            due, _ = await queue.get_verification_batch()
            selection = schedule.select(entries, due), len(entries)
        with inherit_script_lock(descriptor):
            await self._run_verify_pending(force, self.pending_reports.new_journal(), outside_edits, selection=selection, schedule=schedule)

    async def _run_verify_pending(
        self,
        force: bool,
        journal: PendingWriteJournal | None,
        outside_edits: set[tuple[str, str]],
        *,
        selection: tuple[list[PendingAlbumEntry], int] | None = None,
        schedule: PendingSchedule | None = None,
    ) -> None:
        """Verify either the selected scheduled batch or the ordinary CLI batch."""
        start_time = time.time()
        pending_verification = self.deps.pending_verification_service
        candidates, pending_count = selection if selection is not None else await pending_verification.get_verification_batch(force=force)
        albums_to_verify = [entry for entry in candidates if (entry.artist, entry.album) not in outside_edits]
        skipped_count = pending_count - len(albums_to_verify)

        if not albums_to_verify:
            if pending_count:
                self.console_logger.info(
                    "%s %s | %s pending, none due yet",
                    LogFormat.label("PENDING"),
                    LogFormat.dim("SKIP"),
                    LogFormat.number(pending_count),
                )
            else:
                self.console_logger.info("%s %s | no albums pending", LogFormat.label("PENDING"), LogFormat.dim("SKIP"))
            await self._refresh_pending_attempts_report()
            return

        selection_label = "scheduled" if schedule is not None else "forced" if force else "due"
        self.console_logger.info(
            "%s %s | %s: %s (skipped: %s)",
            LogFormat.label("PENDING"),
            LogFormat.success("START"),
            selection_label,
            LogFormat.number(len(albums_to_verify)),
            LogFormat.dim(str(skipped_count)),
        )

        verified: list[PendingAlbumEntry] = []
        aliases_closed: set[PendingAlbumEntry] = set()
        aliases_deferred: set[PendingAlbumEntry] = set()
        check_aliases = any(entry.reason == VerificationReason.NO_YEAR_FOUND for entry in albums_to_verify)
        possible_aliases = await pending_verification.get_all_pending_albums() if pending_count > 1 and check_aliases else []
        previous = (await self.deps.library_snapshot_service.load_snapshot() or []) if check_aliases else []
        failed_count = 0
        unavailable_count = 0
        deferred_count = 0
        prerelease_count = 0
        wrote_tracks = False
        try:
            for entry in albums_to_verify:
                if entry in aliases_closed or entry in aliases_deferred:
                    continue
                if self._skip_locked_pending_album(entry.artist, entry.album):
                    deferred_count += 1
                    continue
                if entry.reason == VerificationReason.NO_YEAR_FOUND:
                    queued_titles = {pending.album for pending in possible_aliases if pending.artist == entry.artist}
                    siblings = [
                        sibling
                        for sibling in possible_aliases
                        if sibling.artist == entry.artist
                        and sibling.album != entry.album
                        and sibling.reason == VerificationReason.NO_YEAR_FOUND
                        and sibling not in aliases_closed
                        and sibling not in aliases_deferred
                        and sibling not in verified
                        and (sibling.artist, sibling.album) not in outside_edits
                    ]
                    early_pair = schedule is not None and any(schedule.is_early_retry(item) for item in (entry, *siblings))
                    with refresh_provider_cache() if early_pair else nullcontext():
                        result = await self._close_pending_aliases(entry, siblings, previous, queued_titles)
                    if result is not None:
                        matched, removed = result
                        if removed:
                            aliases_closed.update(matched)
                            if schedule is not None:
                                for alias in matched:
                                    if schedule.is_early_retry(alias):
                                        schedule.finish_early_retry(alias)
                        else:
                            aliases_deferred.update(matched)
                            deferred_count += sum(alias in albums_to_verify for alias in matched)
                        continue
                try:
                    refresh_records = schedule is not None and schedule.is_early_retry(entry)
                    refresh_context = refresh_provider_cache() if refresh_records or entry.planned_release_date is not None else nullcontext()
                    with refresh_context:
                        if refresh_records:
                            self.console_logger.info(
                                "Retrying pending year search early for '%s - %s' after a search release", entry.artist, entry.album
                            )
                        year, scored_tracklist = await self._lookup_pending_year(entry)
                except YearLookupFailedError:
                    # The lookup failed: a failed check, logged by the orchestrator; the entry waits for its next turn
                    failed_count += 1
                    continue
                except YearLookupUnavailableError:
                    # No provider answered: the entry stays as it was and is checked again on the next run
                    unavailable_count += 1
                    continue
                result = await self._verify_single_pending_album(entry, year, journal, scored_tracklist=scored_tracklist)
                if refresh_records and schedule is not None and result != "tracklist_changed":
                    schedule.finish_early_retry(entry)
                if result == "prerelease":
                    prerelease_count += 1
                    planned_date = {"planned_release_date": year.release_date} if isinstance(year, PlannedRelease) else {}
                    await pending_verification.record_recheck(
                        entry.artist, entry.album, expected_entry=entry, count_attempt=False, strict=True, **planned_date
                    )
                    continue
                if isinstance(result, str):
                    deferred_count += 1
                    continue
                if result is not None:
                    album_written, complete = result
                    wrote_tracks |= album_written
                    if complete:
                        verified.append(entry)
                        continue
                failed_count += 1
                await pending_verification.record_recheck(entry.artist, entry.album, expected_entry=entry)

        finally:
            # Keep completed writes even if verification stopped before checking every album.
            report_saved = await self._persist_pending_results(verified, journal)
            attempts_saved = report_saved and await self._refresh_pending_attempts_report()

        if not report_saved:
            self.console_logger.warning("Pending verification did not finish publishing its writes; retry to recover the journal")
            return
        if not attempts_saved:
            return

        checked_count = len(albums_to_verify) - deferred_count
        if checked_count == 0:
            return  # Each deferral was already logged. Leave the schedule alone so the next run can recheck.

        # A provider outage must not postpone the next run
        if unavailable_count == 0 and not self.deps.dry_run:
            await pending_verification.update_verification_timestamp()

        duration = time.time() - start_time
        if verified or aliases_closed or wrote_tracks or (journal is not None and journal.state.confirmed):
            self.console_logger.info(
                "%s %s | verified: %s failed: %s unavailable: %s %s",
                LogFormat.label("PENDING"),
                LogFormat.success("DONE"),
                LogFormat.success(str(len(verified) + len(aliases_closed))),
                LogFormat.dim(str(failed_count)),
                LogFormat.dim(str(unavailable_count)),
                LogFormat.duration(duration),
            )
        elif unavailable_count == checked_count:
            self.console_logger.info(
                "%s %s | providers unavailable, nothing verified (%s %s) %s",
                LogFormat.label("PENDING"),
                LogFormat.warning("DONE"),
                LogFormat.number(unavailable_count),
                selection_label,
                LogFormat.duration(duration),
            )
        elif prerelease_count and not failed_count and not unavailable_count:
            self.console_logger.info("Pending verification left %d prerelease album(s) read-only", prerelease_count)
        else:
            self.console_logger.info(
                "%s %s | no years found, unavailable: %s %s",
                LogFormat.label("PENDING"),
                LogFormat.warning("DONE"),
                LogFormat.dim(str(unavailable_count)),
                LogFormat.duration(duration),
            )

    async def _refresh_pending_attempts_report(self) -> bool:
        """Refresh the live attempts report while leaving previews read-only."""
        if self.deps.dry_run:
            return True
        min_attempts = int(self.app_config.reporting.min_attempts_for_report)
        reported_count = await self.deps.pending_verification_service.generate_problematic_albums_report(min_attempts=min_attempts)
        if reported_count is None:
            self.console_logger.warning("Cannot save the pending album attempts report. Check its path and retry pending verification.")
            return False
        return True

    async def run_verify_database(self, force: bool = False) -> None:
        """Verify track database against Music.app.

        Args:
            force: Force verification even if recently done

        """
        self.console_logger.info("Starting database verification")

        removed_count = await self.database_verifier.verify_and_clean_track_database(
            force=force,
            apply_test_filter=self._should_apply_test_filter(),
        )

        self.console_logger.info(
            "Database verification complete. Removed %d invalid tracks",
            removed_count,
        )

    async def prepare_fresh_run(self) -> bool:
        """Reset the run's caches, keeping any working snapshot needed for recovery."""
        if self.deps.dry_run:
            if not self.deps.fresh_preview:
                msg = "Fresh dry runs require an isolated preview cache"
                raise RuntimeError(msg)
            await self.deps.cache_service.clear()
            return True

        with self.pending_reports.lock_writes() as descriptor:
            if descriptor is None:
                return False
            await self.deps.cache_service.clear()
            if not self.pending_reports.journal_paths():
                self.deps.library_snapshot_service.clear_snapshot()
            return True

    async def run_main_pipeline(self, force: bool = False, fresh: bool = False) -> None:
        """Run the main update pipeline: clean names, update genres, update years.

        Args:
            force: Force all operations (bypass incremental filtering)
            fresh: Fresh mode - implies force, also invalidates caches

        Raises:
            RuntimeError: If interrupted pending writes cannot be recovered before running the pipeline

        """
        if self.deps.dry_run:
            await self._run_main_pipeline(force=force, fresh=fresh)
            return
        with self.pending_reports.lock_writes() as descriptor:
            if descriptor is None:
                return
            if await self._recover_pending_writes() is None:
                msg = "Main pipeline stopped because interrupted pending year writes could not be recovered"
                raise RuntimeError(msg)
            with inherit_script_lock(descriptor):
                await self._run_main_pipeline(force=force, fresh=fresh)

    async def _run_main_pipeline(self, *, force: bool, fresh: bool) -> None:
        # fresh implies force
        if fresh:
            force = True
        self.console_logger.info("Starting main update pipeline")
        self.snapshot_manager.reset()
        self._previous_years = {}

        # Fetch tracks based on mode (test or normal)
        tracks = await self._fetch_tracks_for_pipeline_mode(force=force)
        if not tracks:
            await self._handle_empty_library_fetch(force=force, fresh=fresh)
            self.console_logger.warning("No tracks found in Music.app (force=%s)", force)
            return

        self.console_logger.info("Found %d tracks in Music.app", len(tracks))

        # Compute incremental scope - filter tracks that need processing
        incremental_tracks, should_skip_pipeline = await self._compute_incremental_scope(tracks, force)

        if should_skip_pipeline:
            self.console_logger.info("No new tracks to process, skipping pipeline")
            return

        self.console_logger.info("Processing %d tracks (%s mode)", len(incremental_tracks), "full" if force else "incremental")

        # Get last run time for incremental updates
        last_run_time = await self._get_last_run_time(force)

        # Execute the main steps with incremental scope and collect changes
        all_changes: list[ChangeLogEntry] = []

        # Step 1: Clean metadata
        cleaning_changes = await self.cleaning_service.clean_all_metadata_with_logs(incremental_tracks)
        all_changes.extend(cleaning_changes)

        # Step 2: Rename artists (if configured)
        if self.artist_renamer.has_mapping:
            self.console_logger.info("Step 2/4: Renaming artists based on configuration")
            renamed_tracks = await self.artist_renamer.rename_tracks(incremental_tracks)
            if renamed_tracks:
                self.console_logger.info("Renamed artists for %d tracks", len(renamed_tracks))
                # Artist renames create their own change log entries via track_processor
        else:
            self.console_logger.debug("No artist rename mappings configured, skipping rename step")

        # Step 3: Update genres (use ALL tracks - GenreManager handles incremental logic internally)
        genre_changes = await self._update_all_genres(tracks, last_run_time, force, fresh)
        all_changes.extend(genre_changes)

        # Step 4: Update years (use ALL tracks - YearBatchProcessor handles internal skip logic)
        year_changes = await self._update_all_years_with_logs(tracks, force, fresh)
        all_changes.extend(year_changes)

        # Save combined results including all changes
        await self._save_pipeline_results(all_changes)

        # Update last run timestamp if pipeline completed successfully
        if self._should_update_run_timestamp(force, incremental_tracks):
            await self.database_verifier.update_last_incremental_run()

        # Persist updated snapshot to disk (prevents stale data on next run)
        if not self.deps.dry_run:
            await self.snapshot_manager.persist_to_disk()

        self.snapshot_manager.clear()
        # After the report and the snapshot are safe: a failed notification must not cost the run its state
        if not self.deps.dry_run:
            await self._notify_outside_changes(year_changes)
        self.console_logger.info("Main update pipeline completed successfully")

    async def _handle_empty_library_fetch(self, *, force: bool, fresh: bool) -> None:
        """Fail an empty full-library fetch when the last snapshot recorded tracks.

        A test-artist fetch can legitimately be empty, and without maintained snapshot
        metadata (snapshots disabled, or a first run) an empty library cannot be told
        apart from a failed fetch. A ``--fresh`` run accepts the empty library as the
        new truth and persists it, which is the supported way out of the failure.

        Args:
            force: Whether the fetch ran in force mode, reported in the error
            fresh: Whether the run was started with ``--fresh``

        Raises:
            LibraryFetchError: The snapshot metadata records a non-empty library.

        """
        if self.dry_run_test_artists:
            return
        snapshot_service = self.deps.library_snapshot_service
        if not snapshot_service or not snapshot_service.is_enabled():
            return
        if fresh:
            if not self.deps.dry_run:
                await self.snapshot_manager.persist_to_disk()
            return
        metadata = await snapshot_service.get_snapshot_metadata()
        if metadata is None or metadata.track_count == 0:
            return
        msg = (
            f"Music.app returned no tracks (force={force}), but the library snapshot "
            f"from {metadata.last_full_scan.isoformat()} recorded {metadata.track_count} tracks; "
            "treating this as a failed fetch. If the library really is empty now, record it with "
            "`uv run python main.py --fresh` (add the same --config if the run used one)"
        )
        raise LibraryFetchError(msg)

    @staticmethod
    def _should_update_run_timestamp(force: bool, incremental_tracks: list[TrackDict]) -> bool:
        """Determine whether to update the last run timestamp.

        Args:
            force: Whether the pipeline ran in force mode
            incremental_tracks: List of tracks processed in incremental mode

        Returns:
            True if timestamp should be updated

        Logic:
            - Force mode: Always update timestamp because the full pipeline ran
            - Incremental mode: Only update if tracks were actually processed
            - This prevents marking empty runs as successful in incremental mode
        """
        return force or bool(incremental_tracks)

    def _should_apply_test_filter(self) -> bool:
        """Check if the test artist filter should be applied."""
        return bool(self.dry_run_test_artists) and self.deps.dry_run

    # noinspection PyUnusedLocal
    async def _try_smart_delta_fetch(self, force: bool = False) -> list[TrackDict] | None:
        """Attempt to use Smart Delta to fetch only changed tracks."""
        snapshot_service = self.deps.library_snapshot_service
        ap_client = self.deps.ap_client

        if not snapshot_service or not snapshot_service.is_enabled():
            self.console_logger.debug("Snapshot service not enabled, skipping Smart Delta")
            return None

        if not await snapshot_service.is_snapshot_valid():
            self.console_logger.info("Snapshot invalid or expired, skipping Smart Delta")
            return None

        self.console_logger.info("Attempting Smart Delta approach...")

        result: list[TrackDict] | None = None
        try:
            delta = await snapshot_service.compute_smart_delta(
                ap_client,
                force=force,
            )
            if delta is None:
                self.console_logger.info("Smart Delta handed over to a full library scan")
                return None
            self._previous_years = dict(delta.changed_years)

            snapshot_tracks = await snapshot_service.load_snapshot()
            if snapshot_tracks is None:
                self.console_logger.warning("Smart Delta snapshot unavailable, falling back to batch scan")
                return None

            if delta.is_empty():
                self.console_logger.info("Smart Delta: No changes detected, reusing snapshot")
                self.console_logger.info("Loaded %d tracks from snapshot", len(snapshot_tracks))
                result = snapshot_tracks
            else:
                self.console_logger.info(
                    "Smart Delta detected: %d new, %d updated, %d removed",
                    len(delta.new_ids),
                    len(delta.updated_ids),
                    len(delta.removed_ids),
                )

                # Build lookup maps for cache invalidation (needed for both removed and updated)
                snapshot_map = {str(t.id): t for t in snapshot_tracks if t.id}
                api_cache = self.deps.cache_service.api_service

                # Emit cache invalidation for removed tracks
                self._emit_removed_track_events(delta.removed_ids, snapshot_map, api_cache)

                result = await self.snapshot_manager.merge_smart_delta(snapshot_tracks, delta)

                # Emit cache invalidation for identity changes (artist/album renamed)
                if result:
                    self._emit_identity_change_events(delta.updated_ids, snapshot_map, result, api_cache)
        except (OSError, RuntimeError, ValueError, KeyError) as smart_delta_error:
            # Broad catch intentional: Smart Delta is an optimization, not critical path.
            # Any failure should gracefully fall back to full batch scan.
            self.console_logger.exception("Smart Delta failed during library sync: %s", smart_delta_error)
            self.error_logger.exception("Smart Delta error during library sync: %s", smart_delta_error)
            result = None

        return result

    async def _load_rescan_baseline(self) -> list[TrackDict] | None:
        """Return the previous snapshot to compare a bulk rescan with, when it uses the current id format.

        A snapshot from another format names tracks by other ids, so comparing with it would report the whole library
        as removed and wipe the provider result cache.
        """
        snapshot_service = self.deps.library_snapshot_service
        if not snapshot_service or not snapshot_service.is_enabled():
            return None
        metadata = await snapshot_service.get_snapshot_metadata()
        if metadata is None or metadata.version != SNAPSHOT_VERSION:
            return None
        return await snapshot_service.load_snapshot()

    def _adopt_rescan_baseline(self, previous: list[TrackDict] | None, current: list[TrackDict]) -> list[TrackDict]:
        """Compare a bulk rescan with the last snapshot: note the years that changed and carry the tool's record onto re-read tracks.

        Args:
            previous: The last snapshot, or None on a first run or after a format change
            current: The tracks the rescan read

        Returns:
            The rescan's tracks, those the tool once wrote carrying their `year_set_by_mgu`/`year_before_mgu`

        """
        if not previous:
            return current
        previous_map = {str(track.id): track for track in previous if track.id}
        self._previous_years = find_changed_years(
            {track_id: track.year for track_id, track in previous_map.items()}, {str(track.id): track.year for track in current if track.id}
        )
        return [carry_tool_record(track, previous_map[str(track.id)]) if str(track.id) in previous_map else track for track in current]

    async def _emit_rescan_events(self, previous: list[TrackDict] | None, current: list[TrackDict]) -> None:
        """Emit cache invalidation for tracks a bulk rescan no longer finds, or finds renamed, since the last snapshot.

        A rescan cut short by a failed batch would report every unread track as removed, so the events go out only when
        the rescan holds every id Music.app lists.
        """
        if not previous:
            return
        current_ids = {str(track.id) for track in current if track.id}
        # Tracks validation rejected were read and are still in the library, so they are neither missing nor removed
        rejected_ids = self.track_processor.rejected_track_ids
        library_ids = set(await self.deps.ap_client.fetch_all_track_ids()) - rejected_ids
        if current_ids != library_ids:
            self.console_logger.warning(
                "Bulk rescan read %d of %d tracks; not reporting removed or renamed tracks from it", len(current_ids), len(library_ids)
            )
            return
        previous_map = {str(track.id): track for track in previous if track.id}
        api_cache = self.deps.cache_service.api_service
        self._emit_removed_track_events(sorted(set(previous_map) - current_ids - rejected_ids), previous_map, api_cache)
        self._emit_identity_change_events(sorted(current_ids & set(previous_map)), previous_map, current, api_cache)

    def _emit_removed_track_events(
        self,
        removed_ids: list[str],
        snapshot_map: dict[str, TrackDict],
        api_cache: ApiCacheService,
    ) -> None:
        """Emit cache invalidation events for removed tracks."""
        if not removed_ids:
            return

        for track_id in removed_ids:
            if stored := snapshot_map.get(track_id):
                api_cache.emit_track_removed(track_id, album_group_artist(stored), stored.album or "")

        self.console_logger.info("Emitted cache invalidation for %d removed tracks", len(removed_ids))

    def _emit_identity_change_events(
        self,
        updated_ids: list[str],
        snapshot_map: dict[str, TrackDict],
        current_tracks: list[TrackDict],
        api_cache: ApiCacheService,
    ) -> None:
        """Emit cache invalidation for tracks with identity changes (artist/album renamed)."""
        if not updated_ids:
            return

        result_map = {str(t.id): t for t in current_tracks if t.id}
        identity_changed_count = 0

        for track_id in updated_ids:
            stored = snapshot_map.get(track_id)
            current = result_map.get(track_id)
            if stored and current and has_identity_changed(current, stored):
                api_cache.emit_track_modified(track_id, album_group_artist(stored), stored.album or "")
                identity_changed_count += 1

        if identity_changed_count:
            self.console_logger.info(
                "Emitted cache invalidation for %d tracks with identity changes",
                identity_changed_count,
            )

    async def _fetch_tracks_for_pipeline_mode(self, force: bool = False) -> list[TrackDict]:
        """Fetch tracks based on the current mode (test or normal).

        Args:
            force: Force full metadata scan in Smart Delta

        Returns:
            List of tracks to process

        """
        # Capture library_mtime BEFORE any fetch operations to prevent race conditions.
        # If tracks are added to the library during fetch, they won't be in our snapshot,
        # but without this fix the metadata would show library_mtime as including those
        # changes, causing the next run to incorrectly skip them.
        pre_fetch_library_mtime: datetime | None = None
        snapshot_service = self.deps.library_snapshot_service
        if snapshot_service and snapshot_service.is_enabled():
            try:
                pre_fetch_library_mtime = await snapshot_service.get_library_mtime()
            except FileNotFoundError as exc:
                self.console_logger.debug("Library file not found when reading mtime for snapshot: %s", exc)
        # Fetch all tracks if not in test mode
        if not self.dry_run_test_artists:
            # Try Smart Delta first
            smart_delta_tracks = await self._try_smart_delta_fetch(force=force)
            if smart_delta_tracks is not None:
                self.snapshot_manager.set_snapshot(
                    smart_delta_tracks,
                    library_mtime=pre_fetch_library_mtime,
                )
                return smart_delta_tracks

            # Full scan: Smart Delta found the snapshot unusable or a full scan due, so read the whole library in bulk
            self.console_logger.info("Using batch processing for full library fetch")
            previous_tracks = await self._load_rescan_baseline()
            batch_size = self.app_config.batch_processing.batch_size
            tracks: list[TrackDict] = await self.track_processor.fetch_tracks_in_batches(
                batch_size=batch_size,
                skip_snapshot_check=True,  # Smart Delta already declined the snapshot
            )
            tracks = self._adopt_rescan_baseline(previous_tracks, tracks)
            await self._emit_rescan_events(previous_tracks, tracks)
            self.snapshot_manager.set_snapshot(tracks, library_mtime=pre_fetch_library_mtime)
            return tracks

        # In test artist mode, fetch tracks only for test artists
        self.console_logger.info(
            "Test mode: fetching tracks only for test artists: %s",
            list(self.dry_run_test_artists),
        )
        # Use dict to deduplicate by track ID (handles collaborations appearing for multiple artists)
        unique_tracks: dict[str, TrackDict] = {}
        for artist in self.dry_run_test_artists:
            artist_tracks = await self.track_processor.fetch_tracks_async(artist=artist)
            for current_track in artist_tracks:
                if track_id := current_track.get("id"):
                    unique_tracks[str(track_id)] = current_track
        collected_tracks = list(unique_tracks.values())
        self.snapshot_manager.set_snapshot(collected_tracks, library_mtime=pre_fetch_library_mtime)
        return collected_tracks

    async def _get_last_run_time(self, force: bool) -> datetime | None:
        """Get the last run time for incremental updates.

        Args:
            force: If True, skip getting last run time

        Returns:
            Last run time or None if not available or force is True

        """
        if force:
            return None

        tracker = IncrementalRunTracker(self.app_config)
        return await tracker.get_last_run_timestamp()

    async def _update_all_genres(
        self, tracks: list[TrackDict], last_run_time: datetime | None, force: bool, fresh: bool = False
    ) -> list[ChangeLogEntry]:
        """Update genres for all tracks (Step 2 of pipeline).

        Note: This method receives ALL tracks, not just incremental ones.
        This is required for correct dominant genre calculation which needs
        the full discography of each artist. GenreManager handles internal
        filtering to determine which tracks actually need updating.

        Args:
            tracks: List of ALL tracks (for accurate genre calculation)
            last_run_time: Last run time for incremental updates
            force: Force all operations
            fresh: Fresh mode - recalculate all genres

        Returns:
            List of genre change log entries

        """
        self.console_logger.info("Step 3/4: Updating genres")
        updated_genre_tracks, genre_changes = await self.genre_manager.update_genres_by_artist_async(
            tracks, last_run_time=last_run_time, force=force, fresh=fresh
        )
        self.snapshot_manager.update_tracks(updated_genre_tracks)
        self.console_logger.info("Updated genres for %d tracks (%d changes)", len(updated_genre_tracks), len(genre_changes))
        return genre_changes

    async def _update_all_years_with_logs(self, tracks: list[TrackDict], force: bool, fresh: bool = False) -> list[ChangeLogEntry]:
        """Update years for all tracks and return change logs (Step 4 of pipeline).

        Args:
            tracks: List of tracks to process
            force: Force update - bypass cache/skip checks and re-query API for all albums
            fresh: Fresh mode - invalidate cache before processing, implies force

        Returns:
            List of change log entries
        """
        return await self.year_service.update_all_years_with_logs(tracks, force, fresh, previous_years=self._previous_years)

    async def _notify_outside_changes(self, changes: list[ChangeLogEntry]) -> None:
        """Tell the person at the Mac which years the run changed back after they changed outside the tool, and how to undo.

        One notification per run, through `notify_year_changes.applescript` (the text travels as arguments). The changes report
        holds every row with reason `outside_change`; `lock_year` with the old year undoes one album and locks it.

        Args:
            changes: The year step's change log entries
        """
        applied = [change for change in changes if change.reason == "outside_change"]
        if not applied:
            return
        albums: dict[tuple[str, str], tuple[str, str]] = {}
        for change in applied:
            albums.setdefault((change.artist, change.album_name), (change.year_before_mgu or "none", change.year_set_by_mgu or "none"))
        named = "; ".join(f"{artist} - {album} ({old} -> {new})" for (artist, album), (old, new) in list(albums.items())[:NOTIFIED_ALBUMS])
        more = f" and {len(albums) - NOTIFIED_ALBUMS} more" if len(albums) > NOTIFIED_ALBUMS else ""
        title = f"Genre Updater: {len(albums)} album{'s' if len(albums) != 1 else ''} changed back"
        message = f"{named}{more}. Undo one with: main.py lock_year --artist … --album … --year <old> (rows in changes_report.csv)"
        try:
            shown = await self.deps.ap_client.run_script(NOTIFY_YEAR_CHANGES, [title, message], timeout=NOTIFY_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError) as error:
            # The writes and the report are already safe; the person still has the changes report
            self.error_logger.exception("The notification about %d changed-back albums could not be shown: %s", len(albums), error)
            self.console_logger.warning("Notification not shown (%s); the changes report has the rows", type(error).__name__)
            return
        if shown is None:
            # The client answers None when it refuses to run a script or its retries are spent; nothing is raised
            self.console_logger.warning("Notification not shown (the script did not run); the changes report has the rows")

    async def _save_pipeline_results(self, changes: list[ChangeLogEntry]) -> None:
        """Save the combined results of the pipeline with full track synchronization and changes report.

        Args:
            changes: List of all changes collected during pipeline execution
        """
        # Always display changes report (shows "No changes" message if empty)
        changes_report_path = None
        if changes and not self.deps.dry_run:
            changes_report_path = get_full_log_path(self.app_config, "changes_report_file", "csv/changes_report.csv")

        save_changes_report(
            changes=changes,
            file_path=changes_report_path,
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            compact_mode=self.app_config.reporting.change_display_mode == "compact",
        )

        if changes_report_path is not None:
            self.console_logger.info("Saved %d changes to report", len(changes))

        if changes:
            # Validation: log change breakdown by type
            change_types: dict[str, int] = {}
            for change in changes:
                change_type = change.change_type
                change_types[change_type] = change_types.get(change_type, 0) + 1

            self.console_logger.info("Change breakdown: %s", ", ".join(f"{k}: {v}" for k, v in sorted(change_types.items())))

        if self.deps.dry_run:
            return

        # Use cached snapshot when available to avoid a second AppleScript fetch
        snapshot_tracks = self.snapshot_manager.get_snapshot()
        if snapshot_tracks is not None:
            all_current_tracks = snapshot_tracks
        else:
            # Fetch ALL current tracks from Music.app for complete synchronization
            all_current_tracks = await self.track_processor.fetch_tracks_async()

        if all_current_tracks:
            csv_path = get_full_log_path(self.app_config, "csv_output_file", "csv/track_list.csv")
            await sync_track_list_with_current(
                all_current_tracks,
                csv_path,
                console_logger=self.console_logger,
                error_logger=self.error_logger,
            )

    async def _compute_incremental_scope(self, tracks: list[TrackDict], force: bool) -> tuple[list[TrackDict], bool]:
        """Compute which tracks need processing in incremental mode.

        Args:
            tracks: All tracks from Music.app
            force: If True, process all tracks

        Returns:
            Tuple of (filtered_tracks, should_skip_pipeline)
            - filtered_tracks: Tracks that need processing
            - should_skip_pipeline: True if pipeline should be skipped (no work needed)

        """
        if force:
            # Force mode - process all tracks
            return tracks, False

        # Check if enough time has passed for any processing
        can_run = await self.database_verifier.can_run_incremental()
        if not can_run:
            return [], True

        # Get last run time for filtering
        last_run_time = await self._get_last_run_time(force=False)

        # Use dedicated incremental filter service
        incremental_tracks = self.incremental_filter.filter_tracks_for_incremental_update(tracks, last_run_time)

        # Early exit if no tracks need processing
        if not incremental_tracks:
            self.console_logger.info("No new tracks since last run, skipping pipeline")
            return [], True

        return incremental_tracks, False
