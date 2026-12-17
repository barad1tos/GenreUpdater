"""Discogs API client for music metadata retrieval.

This module provides the Discogs-specific implementation for fetching
and scoring music releases from the Discogs database.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypedDict, cast

from core.analytics_decorator import track_instance_method
from core.models.normalization import normalize_for_matching, search_names
from core.models.release_record import CatalogRelease, CatalogTrack, has_released_year, released_catalog_year
from core.models.script_detection import ScriptType, detect_primary_script

from .api_base import BaseApiClient, ScoredRelease
from .request_executor import ApiRequestError
from .year_scoring import (
    artist_search_terms,
    confirm_catalog_releases,
    is_transliterated_artist,
    matches_catalog_titles,
    matches_lookup_release,
    record_for_alias_scoring,
    release_lookup_query,
)

if TYPE_CHECKING:
    from core.models.release_record import ReleaseRecord
    import logging
    from collections.abc import Awaitable, Callable

    from metrics import Analytics
    from services.api.year_scoring import ArtistContext


# Discogs API v2 base URL
DISCOGS_BASE_URL: str = "https://api.discogs.com"
_RELEASE_ID = re.compile(r"[1-9][0-9]{0,19}")
_TRACK_DURATION = re.compile(r"([0-9]{1,2}):([0-5][0-9])")


# Discogs Type Definitions
class DiscogsFormat(TypedDict, total=False):
    """Type definition for Discogs format information."""

    name: str
    descriptions: list[str]
    qty: str | None
    text: str | None


class DiscogsRelease(TypedDict, total=False):
    """Type definition for Discogs release from search results."""

    id: int | str
    title: str
    year: int | str | None
    formats: list[DiscogsFormat]
    released: str | None
    country: str | None
    genre: list[str]
    style: list[str]
    label: list[str]
    type: str
    thumb: str | None
    cover_image: str | None
    resource_url: str
    uri: str
    master_id: int | None
    master_url: str | None


class DiscogsSearchResponse(TypedDict, total=False):
    """Type definition for Discogs search API response."""

    results: list[DiscogsRelease]
    pagination: dict[str, Any]


class DiscogsMasterRelease(TypedDict, total=False):
    """Type definition for Discogs master release response."""

    id: int
    title: str
    year: int | None
    main_release: int
    main_release_url: str
    resource_url: str
    uri: str
    genres: list[str]
    styles: list[str]
    data_quality: str


def _get_format_details(formats: list[DiscogsFormat]) -> str:
    """Extract format details from a Discogs format list.

    Args:
        formats: List of format information

    Returns:
        Formatted string of format details

    """
    if not formats:
        return ""

    format_parts: list[str] = []
    for fmt in formats:
        name = fmt.get("name", "")
        descriptions = fmt.get("descriptions", [])
        if name:
            format_parts.append(f"{name} ({', '.join(descriptions)})" if descriptions else name)

    return ", ".join(format_parts)


def _release_artist_credit(rows: object) -> str:
    """Read the complete Discogs credit, including variations and joining text."""
    if not isinstance(rows, list):
        return ""
    parts: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            return ""
        name, join = row.get("anv") or row.get("name"), row.get("join")
        if join is None:
            join = ""
        if not isinstance(name, str) or not name.strip() or not isinstance(join, str):
            return ""
        parts.extend((name.strip(), join.strip()))
    return " ".join(filter(None, parts))


def _duration_ms(value: object) -> int | None:
    """Read a positive M:SS or MM:SS duration without assuming missing timings."""
    match = _TRACK_DURATION.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        return None
    minutes, seconds = map(int, match.groups())
    return (minutes * 60 + seconds) * 1000 or None


def _release_tracks(rows: object) -> tuple[CatalogTrack, ...] | None:
    """Read every playable track, descending into side or work indexes."""
    if not isinstance(rows, list):
        return None
    tracks: list[CatalogTrack] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        match row.get("type_"):
            case "heading":
                continue
            case "index":
                if not (indexed_tracks := _release_tracks(row.get("sub_tracks"))):
                    return None
                tracks.extend(indexed_tracks)
            case "track":
                if not isinstance(title := row.get("title"), str) or not title.strip() or row.get("sub_tracks"):
                    return None
                tracks.append(CatalogTrack(title, _duration_ms(row.get("duration"))))
            case _:
                return None
    return tuple(tracks)


class DiscogsClient(BaseApiClient):
    """Discogs API client for fetching music metadata.

    Args:
        token: Discogs API token
        console_logger: Logger for console output
        error_logger: Logger for error messages
        analytics: Analytics service for performance tracking
        make_api_request_func: Function to make API requests with rate-limiting
        score_release_func: Function to score releases for originality

    """

    def __init__(
        self,
        token: str,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        analytics: Analytics,
        make_api_request_func: Callable[..., Awaitable[dict[str, Any] | None]],
        *,
        score_release_func: Callable[..., float],
    ) -> None:
        super().__init__(console_logger, error_logger)
        self.analytics = analytics
        self.token = token
        self._make_api_request = make_api_request_func
        self._score_original_release = score_release_func

    async def get_catalog_release(self, artist: str, titles: tuple[str, str]) -> CatalogRelease | None:
        """Find both titles under one concrete Discogs release and read its track list."""
        matched_ids: set[int] = set()
        queries = dict.fromkeys(release_lookup_query(title, normalize_editions=False) for title in titles)
        for query in queries:
            search = await self._perform_primary_search(artist, query)
            if not (release_ids := self._catalog_release_ids(search, artist, titles)):
                return None
            matched_ids.update(release_ids)
        if len(matched_ids) != 1:
            return None
        (release_id,) = matched_ids
        details = await self._fetch_discogs_release_details(release_id)
        return self._read_catalog_release(details, release_id, artist, titles)

    async def get_release_tracklist(self, release: ReleaseRecord) -> tuple[CatalogTrack, ...] | None:
        """Read the playable tracklist for the concrete Discogs edition in a search result."""
        catalog_id = release.get("catalog_release_id")
        if not isinstance(catalog_id, str) or not _RELEASE_ID.fullmatch(catalog_id):
            return None
        release_id = int(catalog_id)
        details = await self._fetch_discogs_release_details(release_id)
        if not details or type(details.get("id")) is not int or details["id"] != release_id:
            return None
        return _release_tracks(details.get("tracklist")) or None

    @staticmethod
    def _catalog_release_ids(response: dict[str, Any] | None, artist: str, titles: tuple[str, str]) -> set[int]:
        """Collect release IDs from a complete search, excluding master records."""
        if not response or not isinstance(pagination := response.get("pagination"), dict) or pagination.get("pages") != 1:
            return set()
        if not isinstance(results := response.get("results"), list):
            return set()
        target_artist = DiscogsClient._normalize_artist_for_matching(artist)
        ids: set[int] = set()
        for item in results:
            if not isinstance(item, dict) or item.get("type") != "release" or not isinstance(title := item.get("title"), str):
                continue
            credit, album = DiscogsClient._extract_artist_from_title(title)
            if not credit or not album or DiscogsClient._normalize_artist_for_matching(credit) != target_artist:
                continue
            if any(matches_lookup_release(album, requested, normalize_editions=False) for requested in titles):
                if type(release_id := item.get("id")) is not int or release_id <= 0:
                    return set()
                ids.add(release_id)
        return ids

    def _read_catalog_release(self, details: dict[str, Any] | None, release_id: int, artist: str, titles: tuple[str, str]) -> CatalogRelease | None:
        """Validate the exact Discogs credit, released year and full edition track list."""
        if (
            not details
            or details.get("id") != release_id
            or self._normalize_artist_for_matching(_release_artist_credit(details.get("artists"))) != self._normalize_artist_for_matching(artist)
        ):
            return None
        formats = details.get("formats", [])
        if not isinstance(formats, list) or any(not isinstance(fmt, dict) for fmt in formats):
            return None
        if not isinstance(title := details.get("title"), str) or not matches_catalog_titles(
            title, titles, discogs_format=_get_format_details(formats)
        ):
            return None
        year = released_catalog_year(details.get("released"), datetime.now(UTC).date(), stated_year=self._extract_year_from_detail_data(details))
        tracks = _release_tracks(details.get("tracklist"))
        if year is None or not tracks:
            return None
        return CatalogRelease("discogs", str(release_id), year, tuple(track.name for track in tracks), tracklist=tracks)

    @track_instance_method("discogs_release_details")
    async def _fetch_discogs_release_details(self, release_id: int) -> dict[str, Any] | None:
        """Fetch detailed information for a specific Discogs release.

        Args:
            release_id: Discogs release ID

        Returns:
            Release details, or None when Discogs has no such release (HTTP 404); a failed request raises ApiRequestError

        """
        detail_url = f"{DISCOGS_BASE_URL}/releases/{release_id}"
        self.console_logger.debug("[discogs] Fetching details for release ID %s", release_id)
        # Auth is handled in headers
        detail_data = await self._make_api_request("discogs", detail_url, params={})
        if detail_data:
            return detail_data

        self.console_logger.warning("[discogs] No details for release %s", release_id)
        return None

    @track_instance_method("discogs_master_release")
    async def _fetch_master_release_year(self, master_id: int) -> int | None:
        """Fetch the original release year from a Discogs master release.

        Master releases in Discogs contain the original release year,
        analogous to MusicBrainz release groups.

        Args:
            master_id: Discogs master release ID

        Returns:
            Original release year, or None when the master has no year or does not exist (HTTP 404); a failed request raises ApiRequestError

        """
        master_url = f"{DISCOGS_BASE_URL}/masters/{master_id}"
        self.console_logger.debug("[discogs] Fetching master release ID %s", master_id)
        master_data = await self._make_api_request("discogs", master_url, params={})
        if not master_data:
            return None

        # A year Discogs cannot give as a number is no year, the same on every lookup, so it is not an error
        year = master_data.get("year")
        if isinstance(year, int) or (isinstance(year, str) and year.isdigit()):
            self.console_logger.debug("[discogs] Master release %s year: %s", master_id, year)
            return int(year)

        self.console_logger.debug("[discogs] Master release %s has no year", master_id)
        return None

    @staticmethod
    def _extract_artist_from_title(title: str) -> tuple[str | None, str | None]:
        """Extract artist and album from Discogs title format.

        Discogs titles are often in the format "Artist - Album."

        Args:
            title: Title string from Discogs

        Returns:
            Tuple of (artist, album) or (None, None) if it cannot parse

        """
        if " - " in title:
            parts = title.split(" - ", 1)
            expected_parts = 2
            if len(parts) == expected_parts:
                return parts[0].strip(), parts[1].strip()
        return None, None

    @staticmethod
    def _normalize_artist_for_matching(artist: str) -> str:
        """Normalize artist name for flexible Discogs matching.

        Extends the base normalize_for_matching() with Discogs-specific handling:
        - "Beatles, The" -> "the beatles" (Discogs format to standard)
        - "Artist (2)" -> "artist" (numbered suffix removal)

        Args:
            artist: Artist name to normalize

        Returns:
            Normalized artist name for matching

        """
        # Use centralized normalization as base (strip + lowercase)
        normalized = normalize_for_matching(artist)
        if not normalized:
            return ""

        # Handle "X, The" -> "the x" (normalize Discogs format to standard)
        if normalized.endswith(", the"):
            normalized = f"the {normalized[:-5]}"

        # Remove trailing numbered suffix like "(2)", "(3)"; the search is anchored on "(" so it stays linear
        stripped = normalized.rstrip()
        if suffix := re.search(r"\(\d+\)$", stripped):
            return stripped[: suffix.start()].rstrip()
        return normalized

    def _is_artist_match(
        self,
        item: DiscogsRelease,
        artist_norm: str,
    ) -> bool:
        """Check if a Discogs release matches the target artist.

        Uses flexible matching to handle variations like:
        - "The Beatles" vs "Beatles, The"
        - "Artist (2)" vs "Artist"
        - Substring matching as fallback

        Args:
            item: Discogs release item
            artist_norm: Normalized artist name

        Returns:
            True if the artist matches

        """
        # Prepare normalized target for matching
        target_normalized = self._normalize_artist_for_matching(artist_norm)
        target_no_the = target_normalized.removeprefix("the ")

        # Try to extract artist from title
        title_artist, _ = DiscogsClient._extract_artist_from_title(item.get("title", ""))

        if title_artist:
            item_artist_normalized = self._normalize_artist_for_matching(title_artist)
            item_artist_no_the = item_artist_normalized.removeprefix("the ")

            # Exact match
            if item_artist_normalized == target_normalized:
                return True

            # Match without "The" prefix (handles "The Beatles" vs "Beatles")
            if item_artist_no_the == target_no_the:
                return True

        # Fallback: Check if artist appears anywhere in title (substring match)
        title_full = item.get("title", "")
        title_normalized = self._normalize_artist_for_matching(title_full)

        # Check both with and without "The" prefix
        return target_normalized in title_normalized or target_no_the in title_normalized

    async def _execute_search(
        self,
        params: dict[str, str],
        strategy_name: str,
    ) -> dict[str, Any] | None:
        """Execute a single search request to Discogs API.

        Args:
            params: Search parameters
            strategy_name: Name of the search strategy (for logging)

        Returns:
            Discogs search response dict, or None when nothing matched

        Raises:
            ApiRequestError: The search answered with an error body instead of results

        """
        search_url = f"{DISCOGS_BASE_URL}/database/search"
        log_url = f"{search_url}?{urllib.parse.urlencode(params, safe=':/')}"
        self.console_logger.debug("[discogs] %s URL: %s", strategy_name, log_url)

        data = await self._make_api_request("discogs", search_url, params=params)

        # No such resource (HTTP 404) is an answer; a body that is not a search result is not
        if data is None:
            return None
        if "message" in data or "results" not in data:
            api_name, reason = "discogs", f"search answered without results: {data.get('message', 'no results field')}"
            raise ApiRequestError(api_name, log_url, reason)

        results = data.get("results", [])
        if not results:
            return None

        self.console_logger.debug("[discogs] %s: found %s results", strategy_name, len(results))
        return data

    async def _perform_primary_search(
        self,
        artist_norm: str,
        album_norm: str,
    ) -> dict[str, Any] | None:
        """Perform primary fielded search using artist and release_title parameters.

        This is more precise than generic query search as it uses Discogs API
        field-specific parameters.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name

        Returns:
            Discogs search response dict or None if no results

        """
        params = {
            "artist": artist_norm,
            "release_title": album_norm,
            "type": "release",
            "per_page": "25",
        }
        return await self._execute_search(params, "Primary search (fielded)")

    async def _perform_fallback_searches(
        self,
        artist_norm: str,
        album_norm: str,
        artist_orig: str | None,
        album_orig: str | None,
    ) -> dict[str, Any] | None:
        """Perform fallback searches with broader queries.

        Fallback 1: Generic query with artist and album concatenation
        Fallback 2: Album-only search (will need post-filtering by artist)

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_orig: Original artist name
            album_orig: Original album name

        Returns:
            Discogs search response dict or None if no results

        """
        # Use original names for fallback if available (better matching)
        artist_fb = artist_orig or artist_norm
        album_fb = album_orig or album_norm

        # Fallback 1: Generic concatenated query (current approach)
        self.console_logger.debug("[discogs] Primary search failed, trying fallback 1 (generic query)")
        search_query = f"{artist_fb} {album_fb}"
        params_generic = {"q": search_query, "type": "release", "per_page": "25"}
        result = await self._execute_search(params_generic, "Fallback 1 (generic)")
        if result:
            return result

        # Fallback 2: Album-only search with post-filtering
        self.console_logger.debug("[discogs] Fallback 1 failed, trying fallback 2 (album-only)")
        params_album_only = {"release_title": album_fb, "type": "release", "per_page": "25"}
        return await self._execute_search(params_album_only, "Fallback 2 (album-only)")

    async def _make_discogs_search_request(
        self,
        artist_norm: str,
        album_norm: str,
        artist_orig: str | None = None,
        album_orig: str | None = None,
    ) -> dict[str, Any] | None:
        """Make search request to Discogs API with fallback strategies.

        Uses multiple search strategies similar to MusicBrainz:
        1. Primary: Fielded search with artist= and release_title= parameters
        2. Fallback 1: Generic query with artist and album concatenation
        3. Fallback 2: Album-only search with artist post-filtering

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_orig: Original artist name (for logging and fallbacks)
            album_orig: Original album name (for logging and fallbacks)

        Returns:
            Discogs search response dict, or None when no strategy matched; a failed request raises ApiRequestError

        """
        self.console_logger.debug(
            "[discogs] Start search | artist_orig='%s' artist_norm='%s', album_orig='%s', album_norm='%s'",
            artist_orig or artist_norm,
            artist_norm,
            album_orig or album_norm,
            album_norm,
        )

        # Try primary fielded search first
        result = await self._perform_primary_search(artist_norm, album_norm)

        # If primary fails, try fallback strategies
        if result is None:
            result = await self._perform_fallback_searches(artist_norm, album_norm, artist_orig, album_orig)

        if result is None:
            self.console_logger.warning(
                "[discogs] All search strategies failed for: '%s' - '%s'", artist_orig or artist_norm, album_orig or album_norm
            )
            return None

        results_count = len(result.get("results", []))
        self.console_logger.debug("[discogs] Found %s potential matches", results_count)
        return result

    def _should_fetch_details(self, year_str: str, detail_fetch_count: int, detail_fetch_limit: int) -> bool:
        """Check if details should be fetched based on year validity and fetch limits."""
        return not self._is_valid_year(year_str) and detail_fetch_count < detail_fetch_limit

    @staticmethod
    def _get_validated_release_id(item: DiscogsRelease) -> int | None:
        """Safely extract and validate release ID from item."""
        release_id_raw = item.get("id")
        if release_id_raw is None:
            return None

        try:
            return int(release_id_raw)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _parse_year_from_released_field(released_value: str) -> str | None:
        """Parse year from the released field using regex."""
        match = re.match(r"^(\d{4})", released_value)
        return match[1] if match else None

    def _extract_year_from_detail_data(self, detail_data: dict[str, Any]) -> str | None:
        """Extract valid year from detail data."""
        year_from_detail = detail_data.get("year")

        # If no direct year, try parsing from released field
        if not year_from_detail:
            released_value = detail_data.get("released")
            if isinstance(released_value, str):
                year_from_detail = self._parse_year_from_released_field(released_value)

        # Validate and return
        if year_from_detail and self._is_valid_year(str(year_from_detail)):
            return str(year_from_detail)

        return None

    async def _fetch_missing_year_details(self, item: DiscogsRelease, detail_fetch_count: int, detail_fetch_limit: int) -> tuple[str, int]:
        """Fetch missing year details from Discogs release details API.

        Args:
            item: Discogs release item
            detail_fetch_count: Current number of detail fetches performed
            detail_fetch_limit: Maximum number of detail fetches allowed

        Returns:
            Tuple of (year_string, updated_detail_fetch_count)

        """
        year_value: Any = item.get("year", "")
        year_str = str(year_value)

        # Early return if no need to fetch details
        if not self._should_fetch_details(year_str, detail_fetch_count, detail_fetch_limit):
            return year_str, detail_fetch_count

        # Get validated release ID
        release_id = self._get_validated_release_id(item)
        if release_id is None:
            return year_str, detail_fetch_count

        # Fetch detail data
        detail_data = await self._fetch_discogs_release_details(release_id)
        detail_fetch_count += 1

        # Extract year from detail data
        if detail_data and (extracted_year := self._extract_year_from_detail_data(detail_data)):
            self.console_logger.debug("[discogs] Filled missing year via detail fetch: %s", extracted_year)
            year_str = extracted_year

        return year_str, detail_fetch_count

    @staticmethod
    def _build_release_record(
        item: DiscogsRelease,
        artist_norm: str,
        *,
        year_str: str,
        master_year: int | None = None,
    ) -> ReleaseRecord:
        """Build a release record from a Discogs item, the way the scorer reads it, without scoring.

        The record holds the ScoredRelease fields except the score, plus the master year as the release-group date.
        Nothing in it depends on the artist context or the clock.

        Args:
            item: Discogs release item
            artist_norm: Normalized artist name, used when the title names no artist
            year_str: Year string for the release
            master_year: Original release year from Discogs master release

        Returns:
            The release record
        """
        title_artist, title_album = DiscogsClient._extract_artist_from_title(item.get("title", ""))

        # The master year is the original release year; the release's own year is the fallback
        record: ReleaseRecord = {
            "title": title_album if title_album is not None else item.get("title", ""),
            "year": str(master_year) if master_year else year_str,
            "artist": title_artist if title_artist is not None else artist_norm,
            "album_type": item.get("type", "Album"),
            "country": item.get("country"),
            "status": "Official",  # Discogs doesn't provide status
            "format": _get_format_details(item.get("formats", [])),
            "label": ", ".join(item.get("label", [])) if item.get("label") else None,
            "source": "discogs",
        }
        # The master year as the release-group date, so the year-difference penalty applies as for MusicBrainz
        if master_year is not None:
            record["releasegroup_first_date"] = str(master_year)
        release_id = str(item.get("id", ""))
        if item.get("type") == "release" and _RELEASE_ID.fullmatch(release_id):
            record["catalog_release_id"] = release_id
        return record

    def score_records(
        self,
        records: list[ReleaseRecord],
        artist_norm: str,
        album_norm: str,
        artist_context: ArtistContext,
    ) -> list[ScoredRelease]:
        """Score release records with this search's artist context.

        Args:
            records: Release records from fetch_release_records
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_context: Region and activity period of the artist, used in scoring

        Returns:
            Releases with a positive score, highest first
        """
        scored_releases: list[ScoredRelease] = []
        for record in records:
            scoring_record = record_for_alias_scoring(record, artist_norm, album_norm)
            score = self._score_original_release(scoring_record, artist_norm, album_norm, artist_context=artist_context, source="discogs")
            if score > 0:
                release = {key: value for key, value in record.items() if key != "releasegroup_first_date"}
                scored_releases.append(cast("ScoredRelease", {**release, "score": score}))
                self.console_logger.info("Scored Discogs Release: '%s' (%s) Score: %.2f", release["title"], release["year"], score)
        return sorted(scored_releases, key=lambda scored: scored["score"], reverse=True)

    async def _process_single_discogs_item(
        self,
        item: DiscogsRelease,
        artist_norm: str,
        *,
        detail_fetch_count: int,
        detail_fetch_limit: int,
        master_years: dict[int, int | None],
    ) -> tuple[ReleaseRecord | None, int]:
        """Turn one Discogs search result into a release record.

        Args:
            item: Discogs release item to process
            artist_norm: Normalized artist name
            detail_fetch_count: Current number of detail fetches performed
            detail_fetch_limit: Maximum number of detail fetches allowed
            master_years: Master years this search already fetched, by master ID; filled in here

        Returns:
            Tuple of (release record or None, updated_detail_fetch_count)

        """
        # Fetch missing year details if needed
        year_str, updated_detail_fetch_count = await self._fetch_missing_year_details(item, detail_fetch_count, detail_fetch_limit)

        # Check artist match
        if not self._is_artist_match(item, artist_norm):
            self.console_logger.debug("[discogs] Skipping '%s' - artist mismatch", item.get("title"))
            return None, updated_detail_fetch_count

        # Skip if no valid year
        if not self._is_valid_year(year_str):
            return None, updated_detail_fetch_count

        # The master release year, analogous to the MusicBrainz release-group first date; Discogs gives master_id 0 to a
        # release outside any master
        master_id = item.get("master_id")
        master_year: int | None = None
        if master_id:
            # Pressings share their master; a missing one (HTTP 404) is not in the request cache, so ask once per search
            if master_id not in master_years:
                master_years[master_id] = await self._fetch_master_release_year(master_id)
            master_year = master_years[master_id]

        record = self._build_release_record(item, artist_norm, year_str=year_str, master_year=master_year)
        return record, updated_detail_fetch_count

    async def _process_discogs_results(
        self,
        results: list[DiscogsRelease],
        artist_norm: str,
    ) -> list[ReleaseRecord]:
        """Turn Discogs search results into release records.

        Args:
            results: List of Discogs release items
            artist_norm: Normalized artist name

        Returns:
            Release records for the items that match the artist and have a valid year

        """
        records: list[ReleaseRecord] = []
        detail_fetch_count = 0
        detail_fetch_limit = 10
        master_years: dict[int, int | None] = {}

        for item in results:
            record, detail_fetch_count = await self._process_single_discogs_item(
                item,
                artist_norm,
                detail_fetch_count=detail_fetch_count,
                detail_fetch_limit=detail_fetch_limit,
                master_years=master_years,
            )
            if record:
                records.append(record)

        return records

    async def _lookup_alias_artists(self, artist: str) -> dict[int, tuple[str, bool]]:
        """Find candidate IDs from Discogs names, name variations and explicit alias links."""
        candidates: dict[int, tuple[str, bool]] = {}
        target = self._normalize_artist_for_matching(artist)
        for term in artist_search_terms(artist):
            search = await self._execute_search({"q": term, "type": "artist", "per_page": "10"}, "Artist name search")
            if search and search.get("pagination", {}).get("pages", 1) > 1:
                return {}
            for entry in (search or {}).get("results", []):
                artist_id, name = entry.get("id"), entry.get("title")
                if type(artist_id) is not int or artist_id <= 0 or not isinstance(name, str) or artist_id in candidates:
                    continue
                url = f"{DISCOGS_BASE_URL}/artists/{artist_id}"
                response = await self._make_api_request("discogs", url, params={})
                profile = response if response and response.get("id") == artist_id else {}
                aliases: dict[int, str] = {}
                for alias in profile.get("aliases", []):
                    alias_id, alias_name = alias.get("id"), alias.get("name")
                    if type(alias_id) is int and alias_id > 0 and isinstance(alias_name, str):
                        aliases[alias_id] = alias_name
                names = [name, profile.get("name"), *profile.get("namevariations", []), *aliases.values()]
                exact_name = any(isinstance(variant, str) and self._normalize_artist_for_matching(variant) == target for variant in names)
                if exact_name:
                    candidates.update({alias_id: (alias_name, True) for alias_id, alias_name in aliases.items()})
                if exact_name or is_transliterated_artist(self._normalize_artist_for_matching(name), target):
                    candidates[artist_id] = name, exact_name
        return candidates

    async def _lookup_alias_records(self, artist: str, album: str) -> list[ReleaseRecord]:
        """Confirm a uniquely credited Discogs artist and release before accepting a name variant."""
        candidates = await self._lookup_alias_artists(artist)
        target = self._normalize_artist_for_matching(artist)
        items: dict[int, DiscogsRelease] = {}
        for name in dict.fromkeys(name for name, _ in candidates.values()):
            response = await self._perform_primary_search(name, release_lookup_query(album))
            if response and response.get("pagination", {}).get("pages", 1) > 1:
                return []
            for item in (response or {}).get("results", []):
                _, title = self._extract_artist_from_title(item.get("title", ""))
                release_id = self._get_validated_release_id(item)
                if release_id is not None and release_id > 0 and title and matches_lookup_release(title, album):
                    items[release_id] = item

        records: list[ReleaseRecord] = []
        master_years: dict[int, int | None] = {}
        for release_id, item in items.items():
            detail = await self._fetch_discogs_release_details(release_id)
            if not detail or detail.get("id") != release_id or not matches_lookup_release(detail.get("title") or "", album):
                continue
            for credit in detail.get("artists", []):
                artist_id = credit.get("id")
                if type(artist_id) is not int or artist_id not in candidates:
                    continue
                name, exact_name = candidates[artist_id]
                if not exact_name and self._normalize_artist_for_matching(credit.get("anv") or "") != target:
                    continue
                year = self._extract_year_from_detail_data(detail) or str(item.get("year", ""))
                album_item: DiscogsRelease = {
                    **item,
                    "title": f"{credit.get('anv') or credit.get('name') or name} - {detail['title']}",
                    "formats": detail.get("formats", []),
                }
                master_id = detail.get("master_id")
                if master_id and master_id not in master_years:
                    master_years[master_id] = await self._fetch_master_release_year(master_id)
                master_year = master_years.get(master_id) if master_id else None
                record = self._build_release_record(album_item, artist, year_str=year, master_year=master_year)
                record["catalog_artist_id"] = artist_id
                if not master_id and isinstance(released := detail.get("released"), str):
                    record["release_date"] = released
                records.append(record)
        return confirm_catalog_releases(records, artist, album)

    @track_instance_method("discogs_release_search")
    async def fetch_release_records(
        self,
        artist_norm: str,
        album_norm: str,
        *,
        artist_orig: str | None = None,
        album_orig: str | None = None,
    ) -> list[ReleaseRecord]:
        """Fetch Discogs release records for an album.

        Any error propagates: a failed lookup must not read as an album Discogs does not know.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_orig: Original artist name (before normalization)
            album_orig: Original album name (before normalization)

        Returns:
            Release records, empty when nothing matched
        """
        if detect_primary_script(artist_norm) == ScriptType.MIXED:
            return await self._lookup_alias_records(artist_norm, album_norm)
        query_album = search_names(artist_norm, album_norm)[1] if " / " in album_norm else album_norm
        discogs_response = await self._make_discogs_search_request(artist_norm, query_album, artist_orig, album_orig)
        records = await self._process_discogs_results((discogs_response or {}).get("results", []), artist_norm)
        records = [record for record in records if not is_transliterated_artist(record["artist"] or "", artist_norm)]
        today = datetime.now(UTC).date()
        return (
            records
            if any(has_released_year(record, today) for record in records)
            else await self._lookup_alias_records(artist_norm, album_norm) or records
        )
