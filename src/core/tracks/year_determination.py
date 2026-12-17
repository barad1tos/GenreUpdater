"""Year determination logic for albums.

This module contains the core logic for determining album years
from various sources: local data, cache, and external APIs.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import NamedTuple, TYPE_CHECKING

from core.debug_utils import debug
from core.logger import PLAIN_TEXT
from core.models.cache_types import VerificationReason
from core.models.protocols import YearLookupFailedError
from core.models.release_record import CatalogTrack, PlannedRelease, tracklist_evidence
from core.models.track_status import is_prerelease_status
from core.models.validators import is_empty_year, is_valid_year

from .year_consistency import YearConsistencyChecker
from .year_utils import resolve_non_negative_float

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence

    from core.models.protocols import (
        CacheServiceProtocol,
        ExternalApiServiceProtocol,
        PendingVerificationServiceProtocol,
    )
    from core.models.track_models import AppConfig, TrackDict

    from .year_fallback import YearFallbackHandler


# Constants
SUSPICIOUS_ALBUM_MIN_LEN = 3  # Album names with length <= 3 are suspicious
SUSPICIOUS_MANY_YEARS = 3  # If >= 3 unique years present, skip auto updates
CACHE_TRUST_THRESHOLD = 90  # Only trust cached year if confidence >= this value
MIN_CONFIDENCE_TO_CACHE = 50  # Don't cache years with confidence below this (avoid BRITPOP→1987 bug)


class ProviderAnswer(NamedTuple):
    """What the providers said about an album, before the fallback rules judge it."""

    year: str
    is_definitive: bool
    confidence_score: int
    year_scores: dict[str, int]


class YearDeterminator:
    """Determines album year from various sources.

    Responsibilities:
    - Query cache for existing year data
    - Query external APIs when needed
    - Apply fallback logic for uncertain updates
    - Handle prerelease and suspicious albums
    - Skip albums that already have valid years

    Args:
        cache_service: Cache service for storing/retrieving years
        external_api: External API service for fetching years
        pending_verification: Service for managing pending verifications
        consistency_checker: Checker for year consistency
        fallback_handler: Handler for fallback logic
        console_logger: Logger for console output
        error_logger: Logger for error messages
        config: Typed application configuration
    """

    def __init__(
        self,
        *,
        cache_service: CacheServiceProtocol,
        external_api: ExternalApiServiceProtocol,
        pending_verification: PendingVerificationServiceProtocol,
        consistency_checker: YearConsistencyChecker,
        fallback_handler: YearFallbackHandler,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        config: AppConfig,
    ) -> None:
        self.cache_service = cache_service
        self.external_api = external_api
        self.pending_verification = pending_verification
        self.consistency_checker = consistency_checker
        self.fallback_handler = fallback_handler
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.config = config

        # Extract configuration from typed model
        processing = config.year_retrieval.processing

        self.skip_prerelease = processing.skip_prerelease
        self.future_year_threshold = processing.future_year_threshold
        self.prerelease_recheck_days = processing.prerelease_recheck_days

    async def _try_cached_year(self, artist: str, album: str) -> str | None:
        """Return the album's cached year when the entry is fresh and confident, else None."""
        cached_entry = await self.cache_service.get_album_year_entry_from_cache(artist, album)
        if cached_entry and cached_entry.confidence >= CACHE_TRUST_THRESHOLD:
            if debug.year:
                self.console_logger.debug(
                    "Using cached year %s for %s - %s (confidence %d%%)", cached_entry.year, artist, album, cached_entry.confidence
                )
            return cached_entry.year
        return None

    async def provider_year(self, artist: str, album: str, album_tracks: list[TrackDict]) -> str | None:
        """Return the providers' year for the album, judged by the fallback rules; no cache, no majority, no library hint.

        The year step calls it for an album whose year changed outside the tool: the cache may predate the change and the
        majority is the changed value itself, so neither is used. The fallback rules still read the album's existing year
        from its tracks, so they can keep the changed year when the providers are not sure. A lookup no provider answered,
        or one that failed, propagates YearLookupUnavailableError from the query, so the caller leaves the album for the next run.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks in the album

        Returns:
            The year to compare the change with, or None when no provider knows the album or the rules rejected the answer
        """
        # No library hint: for a drifted album the most common year is the change itself, and the score resolver sides with
        # a hint that scores within 90% of the best candidate, which would confirm the change
        answer = await self._query_providers(artist, album, None, album_tracks)
        return await self._validate_provider_year(artist, album, album_tracks, answer) if isinstance(answer, ProviderAnswer) else None

    async def _query_providers(
        self, artist: str, album: str, library_year: str | None, album_tracks: Sequence[TrackDict] = ()
    ) -> ProviderAnswer | PlannedRelease | None:
        """Ask the providers for the album's year.

        Returns None when no provider knows the album. A lookup that no provider answered raises
        YearLookupUnavailableError and one that failed with an error YearLookupFailedError, so the caller leaves the
        album for the next run.
        """
        evidence = tracklist_evidence(CatalogTrack(track.name, track.duration_ms) for track in album_tracks)
        try:
            year, is_definitive, confidence_score, year_scores = await self.external_api.get_album_year(
                artist, album, current_library_year=library_year, **evidence
            )
        except (OSError, ValueError, RuntimeError) as error:
            self.error_logger.exception("Year lookup failed for '%s - %s' (library year %s)", artist, album, library_year)
            self.console_logger.warning(
                "Year lookup failed for '%s - %s' (%s); traceback in the error log", artist, album, type(error).__name__, extra=PLAIN_TEXT
            )
            message = f"Year lookup failed for '{artist} - {album}'"
            raise YearLookupFailedError(message) from error
        if not year:
            return None
        if isinstance(year, PlannedRelease):
            return year
        return ProviderAnswer(year, is_definitive, confidence_score, year_scores)

    async def _validate_provider_year(self, artist: str, album: str, album_tracks: list[TrackDict], answer: ProviderAnswer) -> str | None:
        """Run the fallback rules over a provider answer, cache a confident result, and return the year to apply or None."""
        validated_year = await self.fallback_handler.apply_year_fallback(
            proposed_year=answer.year,
            album_tracks=album_tracks,
            is_definitive=answer.is_definitive,
            confidence_score=answer.confidence_score,
            artist=artist,
            album=album,
            year_scores=answer.year_scores,
            release_year=self.consistency_checker.get_consensus_release_year(album_tracks),
        )
        if validated_year is None:
            return None
        if validated_year != answer.year:
            # The fallback kept another year (the library's, or Apple's date): the providers' confidence does not vouch for it
            self.console_logger.info(
                "Not caching '%s - %s': the fallback kept %s over the providers' %s", artist, album, validated_year, answer.year, extra=PLAIN_TEXT
            )
        elif answer.confidence_score >= MIN_CONFIDENCE_TO_CACHE:
            await self.cache_service.store_album_year_in_cache(artist, album, answer.year, confidence=answer.confidence_score)
        else:
            self.console_logger.warning(
                "Skipping cache for '%s - %s': confidence %d < %d threshold",
                artist,
                album,
                answer.confidence_score,
                MIN_CONFIDENCE_TO_CACHE,
                extra=PLAIN_TEXT,
            )
        return validated_year

    async def determine_album_year(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
        force: bool = False,
    ) -> str | PlannedRelease | None:
        """Determine the album's year.

        Order: cached year (fresh, confident) → providers, judged by the fallback rules → majority of the album's
        tracks when the providers have no year for it, unless that majority is this year and the earliest track was added in
        another year or carries no date. `force` skips the cache.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks in the album
            force: If True, bypass the cache and always query the providers

        Returns:
            Year string or a confirmed planned release if found, None otherwise

        """
        if debug.year:
            self.console_logger.info("determine_album_year called: artist='%s' album='%s' force=%s", artist, album, force, extra=PLAIN_TEXT)

        # A fresh, confident cache entry is the only local answer: the most common library year goes to the providers as
        # a hint and Apple's release date to the fallback rules, since Apple rewrites both without notice
        if not force and (cached_year := await self._try_cached_year(artist, album)):
            return cached_year
        library_year = self.consistency_checker.get_most_common_year(album_tracks)
        answer = await self._query_providers(artist, album, library_year, album_tracks)
        if isinstance(answer, PlannedRelease):
            return answer
        if answer is None:
            # No provider year (none knows the album, or none scored a usable year): the majority of its tracks is the best year its outliers can get
            majority = self.consistency_checker.get_majority_year(album_tracks)
            if majority and self._is_placeholder_current_year(majority, album_tracks):
                self.console_logger.info(
                    "No provider year for '%s - %s'; majority %s is this year but its earliest track is older or undated (Apple's placeholder)",
                    artist,
                    album,
                    majority,
                    extra=PLAIN_TEXT,
                )
                return None
            if majority:
                self.console_logger.info(
                    "No provider year for '%s - %s'; using the majority year %s of its tracks", artist, album, majority, extra=PLAIN_TEXT
                )
            return majority
        return await self._validate_provider_year(artist, album, album_tracks, answer)

    async def should_skip_album(
        self,
        album_tracks: list[TrackDict],
        artist: str,
        album: str,
        force: bool = False,
    ) -> tuple[bool, str]:
        """Check pre-conditions BEFORE any API call.

        Guard clauses prevent wasted API calls by checking inexpensive conditions first.
        Trusts cache (API data) over Music.app data.

        Args:
            album_tracks: List of tracks in the album
            artist: Artist name for logging
            album: Album name for logging
            force: If True, never skip - always process the album

        Returns:
            Tuple of (should_skip, reason) where reason is empty if not skipping.

        """
        # Force mode bypasses all skip logic
        if force:
            self.console_logger.debug(
                "Force mode: processing '%s - %s' regardless of cache state",
                artist,
                album,
            )
            return False, ""

        # Pre-check 1: Already processed via year_set_by_mgu tracking
        if result := self._check_already_processed(album_tracks, artist, album):
            return result

        # Pre-check 2: Recently rejected by FALLBACK
        rejection_reason = await self._check_recent_rejection(artist, album)
        if rejection_reason:
            self.console_logger.debug(
                "[PRE-CHECK] Skip %s - %s: recently rejected (%s)",
                artist,
                album,
                rejection_reason,
            )
            return True, f"recently_rejected:{rejection_reason}"

        # Check cache and year consistency - API data is more reliable than Music.app
        return await self._check_cache_skip(album_tracks, artist, album)

    def _check_already_processed(
        self,
        album_tracks: list[TrackDict],
        artist: str,
        album: str,
    ) -> tuple[bool, str] | None:
        """Check if album was already processed via year_set_by_mgu tracking.

        Args:
            album_tracks: List of tracks in the album
            artist: Artist name
            album: Album name

        Returns:
            Tuple (True, "already_processed") if should skip, None otherwise.

        Note: Checks ALL tracks in album, not just the first one. This prevents
        skipping albums where only some tracks have been processed (e.g., after
        a partial update or library sync issue).
        """
        if not album_tracks:
            return None

        # Get the year_set_by_mgu from first track as reference
        first_mgu = album_tracks[0].year_set_by_mgu
        if not first_mgu:
            return None

        # BUG FIX: Check ALL tracks have consistent year_set_by_mgu,
        # not just the first track. This prevents skipping albums with
        # inconsistent track states (e.g., partial updates, library syncs).
        all_match = all(t.year_set_by_mgu == first_mgu and str(t.year or "") == first_mgu for t in album_tracks)

        if all_match:
            self.console_logger.debug(
                "[PRE-CHECK] Skip %s - %s: already processed (year_set_by_mgu=%s, all %d tracks match)",
                artist,
                album,
                first_mgu,
                len(album_tracks),
            )
            return True, "already_processed"
        return None

    async def _check_cache_skip(
        self,
        album_tracks: list[TrackDict],
        artist: str,
        album: str,
    ) -> tuple[bool, str]:
        """Check cache and determine if album should be skipped.

        Args:
            album_tracks: List of tracks in the album
            artist: Artist name
            album: Album name

        Returns:
            Tuple of (should_skip, reason).

        """
        cached_year = await self.cache_service.get_album_year_from_cache(artist, album)
        non_empty_years = [
            str(year_value)
            for track in album_tracks
            if (year_value := track.get("year", "")) and str(year_value).strip() and is_valid_year(year_value)
        ]

        if cached_year:
            return self._evaluate_cached_year(cached_year, non_empty_years, artist, album)

        # No cache - need to query API
        return self._evaluate_no_cache(album_tracks, non_empty_years, artist, album)

    def _evaluate_cached_year(
        self,
        cached_year: str,
        non_empty_years: list[str],
        artist: str,
        album: str,
    ) -> tuple[bool, str]:
        """Evaluate skip decision when cache exists."""
        if non_empty_years:
            year_counts = Counter(non_empty_years)
            library_year = year_counts.most_common(1)[0][0]

            if cached_year != library_year:
                self.console_logger.info(
                    "Year mismatch for '%s - %s': cache=%s, library=%s - will update from cache",
                    artist,
                    album,
                    cached_year,
                    library_year,
                )
                return False, ""

            self.console_logger.debug(
                "Skipping '%s - %s' (cache=%s matches library)",
                artist,
                album,
                cached_year,
            )
            return True, "cache_matches_library"

        self.console_logger.info(
            "Album '%s - %s' has no valid years but cache has %s - will apply from cache",
            artist,
            album,
            cached_year,
        )
        return False, ""

    def _evaluate_no_cache(
        self,
        album_tracks: list[TrackDict],
        non_empty_years: list[str],
        artist: str,
        album: str,
    ) -> tuple[bool, str]:
        """Evaluate skip decision when no cache exists.

        When no cache, check year consistency - if all tracks have the same
        valid year, we can skip without querying API.
        """
        # Check year consistency when no cache - can skip API if years are uniform
        if self._has_consistent_year(album_tracks):
            shared_year = self._get_consistent_year(album_tracks)

            # Reissue detection: current year without release_year validation is suspicious
            # iTunes returns reissue/catalog dates, not original release dates
            if shared_year is not None:
                try:
                    shared_year_int = int(shared_year)
                except (ValueError, TypeError):
                    self.console_logger.warning(
                        "[PRE-CHECK] Cannot parse the shared year '%s' for the reissue check - forcing API verification for %s - %s",
                        shared_year,
                        artist,
                        album,
                        extra=PLAIN_TEXT,
                    )
                    return False, "invalid_year_format"
                is_recent_year = shared_year_int >= datetime.now(UTC).year - 1
                has_no_release_year = not any(t.get("release_year") for t in album_tracks)
                if is_recent_year and has_no_release_year:
                    self.console_logger.info(
                        "[PRE-CHECK] %s - %s: year %s needs API verification (no release_year)", artist, album, shared_year, extra=PLAIN_TEXT
                    )
                    return False, "needs_api_verification"  # Don't skip, force API query
            self.console_logger.debug(
                "[PRE-CHECK] Skip %s - %s: year consistent (%s)",
                artist,
                album,
                shared_year,
            )
            return True, "year_consistent"

        empty_year_count = sum(bool(is_empty_year(track.get("year"))) for track in album_tracks)
        if empty_year_count > 0:
            self.console_logger.info(
                "Album '%s - %s' has %d tracks with empty year - will process",
                artist,
                album,
                empty_year_count,
            )
        elif not non_empty_years:
            self.console_logger.debug("Album '%s - %s' has no valid years - will process", artist, album)
        else:
            self.console_logger.debug(
                "Album '%s - %s' not in cache - will query API to verify year",
                artist,
                album,
            )
        return False, ""

    async def _check_recent_rejection(self, artist: str, album: str) -> str | None:
        """Verify if FALLBACK has recently declined the album.

        Args:
            artist: The name of the artist.
            album: The name of the album.

        Returns:
            The reason for rejection if the album was recently rejected, otherwise returns None.

        """
        # Rejection reasons that indicate FALLBACK rejected the year update
        # These match the actual reasons set in year_fallback.py
        rejection_reasons = {
            VerificationReason.SUSPICIOUS_YEAR_CHANGE,
            VerificationReason.IMPLAUSIBLE_EXISTING_YEAR,
            VerificationReason.ABSURD_YEAR_NO_EXISTING,
            VerificationReason.SPECIAL_ALBUM_COMPILATION,
            VerificationReason.SPECIAL_ALBUM_SPECIAL,
            VerificationReason.SPECIAL_ALBUM_REISSUE,
        }

        pending_entry = await self.pending_verification.get_entry(artist, album)
        if pending_entry and pending_entry.reason in rejection_reasons:
            verification_needed = await self.pending_verification.is_verification_needed(artist, album)
            if not verification_needed:
                return pending_entry.reason.value

        return None

    @staticmethod
    def _has_consistent_year(tracks: list[TrackDict]) -> bool:
        """Check if all tracks have the same non-empty valid year.

        A single track agrees with itself, so a single-track album with a valid year is consistent too.

        Args:
            tracks: List of tracks to check

        Returns:
            True if all tracks have the same valid year, False otherwise.

        """
        years = [str(track_year or "") for t in tracks if (track_year := t.year) and is_valid_year(track_year)]
        return len(years) == len(tracks) and len(set(years)) == 1 if years else False

    @staticmethod
    def _is_placeholder_current_year(year: str, album_tracks: list[TrackDict]) -> bool:
        """Tell whether a year is this year on an album whose earliest track was not added this year.

        Apple stamps the current year on tracks it has no date for; a real release from this year reaches the
        library this year.

        Args:
            year: The year to judge
            album_tracks: The album's tracks, whose date_added decides

        Returns:
            True when the year is this year and the earliest track was added in another year or no track carries a usable date

        """
        this_year = datetime.now(UTC).year
        if year != str(this_year):
            return False
        return YearConsistencyChecker.get_earliest_track_added_year(album_tracks) != this_year

    @staticmethod
    def _get_consistent_year(tracks: list[TrackDict]) -> str | None:
        """Get the year the tracks share, as the most common valid year.

        Args:
            tracks: List of tracks to analyze

        Returns:
            Most common year string, or None if no valid years found.

        """
        years = [str(track_year or "") for t in tracks if (track_year := t.year) and is_valid_year(track_year)]
        if not years:
            return None
        most_common = Counter(years).most_common(1)
        return most_common[0][0] if most_common else None

    async def check_prerelease_status(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
    ) -> bool:
        """Check if the album should be skipped due to prerelease status.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks on the album

        Returns:
            True if the album should be skipped, False otherwise

        """
        if not self.skip_prerelease:
            return False

        prerelease_tracks = [
            track for track in album_tracks if is_prerelease_status(track.track_status if isinstance(track.track_status, str) else None)
        ]

        if prerelease_tracks:
            self.console_logger.info(
                "Skipping album '%s - %s': %d of %d tracks are prerelease (read-only)",
                artist,
                album,
                len(prerelease_tracks),
                len(album_tracks),
            )
            await self.pending_verification.mark_for_verification(
                artist,
                album,
                reason="prerelease",
                metadata={
                    "track_count": str(len(album_tracks)),
                    "prerelease_count": str(len(prerelease_tracks)),
                },
                recheck_days=self.prerelease_recheck_days,
            )
            return True

        return False

    async def check_suspicious_album(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
    ) -> bool:
        """Check if the album is suspicious and should be skipped.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: List of tracks

        Returns:
            True if album should be skipped, False otherwise

        """
        try:
            album_str = album or ""
            non_empty_years = [str(year_value) for track in album_tracks if (year_value := track.get("year", "")) and str(year_value).strip()]
            unique_years = set(non_empty_years) if non_empty_years else set()

            if len(album_str) <= SUSPICIOUS_ALBUM_MIN_LEN and len(unique_years) >= SUSPICIOUS_MANY_YEARS:
                self.console_logger.warning(
                    "Safety check: Suspicious album '%s - %s' detected (%d unique years, name length=%d). "
                    "Skipping automatic updates and marking for verification.",
                    artist,
                    album,
                    len(unique_years),
                    len(album_str),
                )
                await self.pending_verification.mark_for_verification(
                    artist,
                    album,
                    reason=VerificationReason.SUSPICIOUS_ALBUM_NAME,
                    metadata={
                        "unique_years": str(len(unique_years)),
                        "album_name_length": str(len(album_str)),
                    },
                )
                return True
        except (AttributeError, TypeError, ValueError) as e:
            self.error_logger.exception(
                "Error during suspicious album safety check for '%s - %s': %s",
                artist,
                album,
                e,
            )

        return False

    async def handle_future_years(
        self,
        artist: str,
        album: str,
        album_tracks: list[TrackDict],
        future_years: list[int],
    ) -> bool:
        """Handle case when future years are found in tracks.

        Args:
            artist: Artist name
            album: Album name
            album_tracks: Album tracks
            future_years: List of future years found

        Returns:
            True if album should be skipped

        """
        if not self.skip_prerelease or not future_years:
            return False

        current_year = datetime.now(UTC).year
        max_future_year = max(future_years)

        if max_future_year - current_year <= self.future_year_threshold:
            self.console_logger.debug(
                "Detected future year %s for '%s - %s' but within configured threshold (%d year(s)); continuing processing",
                max_future_year,
                artist,
                album,
                self.future_year_threshold,
            )
            return False

        self.console_logger.info(
            "Skipping prerelease album '%s - %s' with future year(s): %s",
            artist,
            album,
            max_future_year,
        )
        metadata = {
            "expected_year": str(max_future_year),
            "track_count": str(len(album_tracks)),
        }
        await self.pending_verification.mark_for_verification(
            artist,
            album,
            reason="prerelease",
            metadata=metadata,
            recheck_days=self.prerelease_recheck_days,
        )
        return True

    @staticmethod
    def extract_future_years(album_tracks: list[TrackDict]) -> list[int]:
        """Extract future years from album tracks with finite year values.

        Args:
            album_tracks: List of tracks from the album

        Returns:
            List of years that are in the future

        """
        current_year = datetime.now(UTC).year
        future_years: list[int] = []

        for track in album_tracks:
            year = int(resolve_non_negative_float(track.get("year"), default=0.0))
            if year > current_year:
                future_years.append(year)

        return future_years

    @staticmethod
    def extract_release_years(album_tracks: list[TrackDict]) -> list[str]:
        """Extract valid release years from album tracks.

        Args:
            album_tracks: List of tracks from the album

        Returns:
            List of valid release years from track metadata

        """
        release_years: list[str] = []
        for track in album_tracks:
            release_year_value = track.get("release_year")
            if release_year_value and is_valid_year(release_year_value):
                release_years.append(str(release_year_value))
        return release_years
