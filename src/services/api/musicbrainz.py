"""MusicBrainz API client for music metadata retrieval.

This module provides the MusicBrainz-specific implementation for fetching
and scoring music releases from the MusicBrainz database.
"""

from __future__ import annotations

import asyncio
import re
import urllib.parse
from datetime import UTC, datetime
from typing import Any, TypedDict, cast, TYPE_CHECKING

from core.analytics_decorator import track_instance_method
from core.models.normalization import normalize_for_matching, search_names
from core.models.release_record import CatalogRelease, CatalogTrack, has_released_year, released_catalog_year
from core.models.script_detection import ScriptType, detect_primary_script
from core.models.track_models import MBArtist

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
    from collections.abc import Awaitable, Callable
    import logging

    from metrics import Analytics
    from services.api.year_scoring import ArtistContext

# Type alias for MusicBrainz API response data
MBApiData = dict[str, Any]

# MusicBrainz Web Service v2 base URL
MUSICBRAINZ_BASE_URL: str = "https://musicbrainz.org/ws/2"
_MBID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


# MusicBrainz Type Definitions


def _require_list(response: dict[str, Any] | None, field: str, url: str) -> None:
    """Check that a MusicBrainz answer carries its list, which MusicBrainz always sends, empty when nothing matched.

    Args:
        response: The parsed answer, or None when MusicBrainz has no such resource (HTTP 404)
        field: The list the answer must carry
        url: The request URL, for the error

    Raises:
        ApiRequestError: The answer has no such list, so it is not an answer to the query
    """
    if response is not None and not isinstance(response.get(field), list):
        api_name, reason = "musicbrainz", f'answer without a "{field}" list'
        raise ApiRequestError(api_name, url, reason)


def _release_artist_credit(rows: object) -> str:
    """Read MusicBrainz's full artist credit with its original join phrases."""
    if not isinstance(rows, list):
        return ""
    parts: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            return ""
        name, joinphrase = row.get("name"), row.get("joinphrase", "")
        if not isinstance(name, str) or not name.strip() or not isinstance(joinphrase, str):
            return ""
        parts.extend((name, joinphrase))
    return "".join(parts)


def _release_tracks(media: object) -> tuple[CatalogTrack, ...] | None:
    """Read all MusicBrainz media and reject missing or repeated track rows."""
    if not isinstance(media, list):
        return None
    by_id: dict[str, CatalogTrack] = {}
    for medium in media:
        if not isinstance(medium, dict) or not isinstance(tracks := medium.get("tracks"), list) or medium.get("track-count") != len(tracks):
            return None
        for track in tracks:
            if not isinstance(track, dict):
                return None
            track_id, title = track.get("id"), track.get("title")
            if not isinstance(track_id, str) or not _MBID.fullmatch(track_id) or track_id in by_id or not isinstance(title, str) or not title.strip():
                return None
            duration = track.get("length")
            by_id[track_id] = CatalogTrack(title, duration if type(duration) is int and duration > 0 else None)
    return tuple(by_id.values())


class LifeSpan(TypedDict, total=False):
    """Type definition for artist life span data from MusicBrainz."""

    begin: str | None
    end: str | None
    ended: bool | None


class Area(TypedDict, total=False):
    """Type definition for area data from MusicBrainz."""

    type: str | None
    name: str | None
    sort_name: str | None


class Alias(TypedDict, total=False):
    """Type definition for artist alias from MusicBrainz."""

    name: str | None
    sort_name: str | None
    type: str | None
    primary: bool | None
    locale: str | None


# Use unified artist type from models
Artist = MBArtist


class ArtistCredit(TypedDict, total=False):
    """Type definition for artist credit from MusicBrainz."""

    artist: Artist
    name: str | None
    joinphrase: str | None  # MusicBrainz API field name (e.g., " feat. ", " & ")


class TextRepresentation(TypedDict, total=False):
    """Type definition for text representation from MusicBrainz."""

    language: str | None
    script: str | None


class ReleaseEvent(TypedDict, total=False):
    """Type definition for release event from MusicBrainz."""

    date: str | None
    area: Area | None


class Label(TypedDict, total=False):
    """Type definition for a label from MusicBrainz."""

    id: str
    name: str
    disambiguation: str | None
    label_code: str | None


class LabelInfo(TypedDict, total=False):
    """Type definition for label info from MusicBrainz."""

    label: Label | None
    catalog_number: str | None


class CoverArtArchive(TypedDict, total=False):
    """Type definition for cover arts archive from MusicBrainz."""

    artwork: bool
    count: int
    front: bool
    back: bool


class Recording(TypedDict, total=False):
    """Type definition for recording from MusicBrainz."""

    id: str
    title: str
    length: int | None
    disambiguation: str | None
    artist_credit: list[ArtistCredit] | None


class Track(TypedDict, total=False):
    """Type definition for a track from MusicBrainz."""

    id: str
    number: str | None
    title: str
    recording: Recording | None
    length: int | None
    position: int | None


class Medium(TypedDict, total=False):
    """Type definition for medium from MusicBrainz."""

    format: str | None
    disc_count: int | None
    track_count: int | None
    tracks: list[Track] | None
    title: str | None
    position: int | None


class Release(TypedDict, total=False):
    """Type definition for release from MusicBrainz."""

    id: str
    title: str
    status: str | None
    status_id: str | None
    packaging: str | None
    barcode: str | None
    country: str | None
    date: str | None
    year: int | None
    disambiguation: str | None
    artist_credit: list[ArtistCredit] | None
    release_events: list[ReleaseEvent] | None
    label_info: list[LabelInfo] | None
    media: list[Medium] | None
    text_representation: TextRepresentation | None
    cover_art_archive: CoverArtArchive | None
    release_group: dict[str, Any] | None


class ReleaseGroup(TypedDict, total=False):
    """Type definition for a release group from MusicBrainz."""

    id: str
    title: str
    primary_type: str | None
    primary_type_id: str | None
    secondary_types: list[str] | None
    secondary_type_ids: list[str] | None
    artist_credit: list[ArtistCredit] | None
    releases: list[Release] | None
    first_release_date: str | None
    disambiguation: str | None


class MusicBrainzReleasesResponse(TypedDict, total=False):
    """Type definition for MusicBrainz releases API response."""

    releases: list[Release]
    release_count: int
    release_offset: int


class MusicBrainzClient(BaseApiClient):
    """MusicBrainz API client for fetching music metadata.

    Args:
        console_logger: Logger for console output
        error_logger: Logger for error messages
        make_api_request_func: Function to make API requests with rate limiting
        score_release_func: Function to score releases for originality
        analytics: Analytics instance for performance tracking

    """

    def __init__(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        make_api_request_func: Callable[..., Awaitable[dict[str, Any] | None]],
        score_release_func: Callable[..., float],
        analytics: Analytics,
    ) -> None:
        super().__init__(console_logger, error_logger)
        self._make_api_request = make_api_request_func
        self._score_original_release = score_release_func
        self.analytics = analytics

    async def get_catalog_release(self, artist: str, titles: tuple[str, str]) -> CatalogRelease | None:
        """Find both titles under one concrete MusicBrainz release and read all media."""
        search_url = f"{MUSICBRAINZ_BASE_URL}/release"
        escaped_artist = self._escape_lucene(artist)
        matched_ids: set[str] = set()
        release_titles = dict.fromkeys(release_lookup_query(title, normalize_editions=False) for title in titles)
        for release_title in release_titles:
            query = f'artist:"{escaped_artist}" AND release:"{self._escape_lucene(release_title)}"'
            search = await self._make_api_request("musicbrainz", search_url, params={"query": query, "fmt": "json", "limit": "25"})
            _require_list(search, "releases", search_url)
            if not (release_ids := self._catalog_release_ids(search, artist, titles)):
                return None
            matched_ids.update(release_ids)
        if len(matched_ids) != 1:
            return None
        (release_id,) = matched_ids
        details = await self._fetch_catalog_release(release_id)
        return self._read_catalog_release(details, release_id, artist, titles)

    async def get_release_tracklist(self, release: ReleaseRecord) -> tuple[CatalogTrack, ...] | None:
        """Read the entire tracklist for the concrete MusicBrainz edition in a search result."""
        release_id = release.get("catalog_release_id")
        if not isinstance(release_id, str) or not _MBID.fullmatch(release_id):
            return None
        details = await self._fetch_catalog_release(release_id)
        if not details or details.get("id") != release_id:
            return None
        return _release_tracks(details.get("media")) or None

    async def _fetch_catalog_release(self, release_id: str) -> MBApiData | None:
        """Fetch a concrete release with the recordings needed for its tracklist."""
        return await self._make_api_request(
            "musicbrainz", f"{MUSICBRAINZ_BASE_URL}/release/{release_id}", params={"inc": "recordings+artist-credits+release-groups", "fmt": "json"}
        )

    @staticmethod
    def _catalog_release_ids(response: MBApiData | None, artist: str, titles: tuple[str, str]) -> set[str]:
        """Read IDs only from the complete set of matching concrete release rows."""
        if not response:
            return set()
        results = response["releases"]
        if response.get("count") != len(results):
            return set()
        ids: set[str] = set()
        for item in results:
            if not isinstance(item, dict) or not isinstance(title := item.get("title"), str):
                continue
            if normalize_for_matching(_release_artist_credit(item.get("artist-credit"))) != normalize_for_matching(artist):
                continue
            if any(matches_lookup_release(title, requested, normalize_editions=False) for requested in titles):
                if not isinstance(release_id := item.get("id"), str) or not _MBID.fullmatch(release_id):
                    return set()
                ids.add(release_id)
        return ids

    @staticmethod
    def _read_catalog_release(details: MBApiData | None, release_id: str, artist: str, titles: tuple[str, str]) -> CatalogRelease | None:
        """Validate the requested edition and read its own date and complete track list."""
        if (
            not details
            or details.get("id") != release_id
            or normalize_for_matching(_release_artist_credit(details.get("artist-credit"))) != normalize_for_matching(artist)
        ):
            return None
        group = details.get("release-group")
        album_type = group.get("primary-type") if isinstance(group, dict) else None
        if not isinstance(title := details.get("title"), str) or not matches_catalog_titles(
            title, titles, album_type=album_type if isinstance(album_type, str) else ""
        ):
            return None
        year = released_catalog_year(details.get("date"), datetime.now(UTC).date())
        tracks = _release_tracks(details.get("media"))
        if year is None or not tracks:
            return None
        return CatalogRelease("musicbrainz", release_id, year, tuple(track.name for track in tracks), tracklist=tracks)

    @staticmethod
    def _escape_lucene(term: str) -> str:
        """Escape special characters for Lucene query syntax.

        Args:
            term: Search term to escape

        Returns:
            Escaped search term

        """
        term = term.replace("\\", "\\\\")
        # List of special characters to escape
        for char in r'+-&|!(){}[]^"~*?:\/':
            term = term.replace(char, f"\\{char}")
        return term

    def _filter_release_groups_by_artist(self, release_groups: list[dict[str, Any]], artist_norm: str) -> list[dict[str, Any]]:
        """Filter release groups to match the target artist.

        Args:
            release_groups: List of release groups from MusicBrainz
            artist_norm: Normalized artist name to match

        Returns:
            Filtered list of release groups matching the artist

        """
        matching_groups: list[dict[str, Any]] = []

        for rg in release_groups:
            artist_credits = rg.get("artist-credit", [])
            if not artist_credits:
                continue

            # Check if any artist credit matches our target artist
            if self._artist_matches_any_credit(artist_credits, artist_norm):
                matching_groups.append(rg)

        return matching_groups

    def _artist_matches_any_credit(self, artist_credits: list[dict[str, Any]], artist_norm: str) -> bool:
        """Check if artist matches any credit by name or alias.

        Args:
            artist_credits: List of artist credits from release group
            artist_norm: Normalized artist name to match

        Returns:
            True if artist matches any credit, False otherwise

        """
        # The search name keeps the library's case and punctuation, so it is normalized like the credited names
        target = self._normalize_name(artist_norm)
        if not target:
            return False
        for ac in artist_credits:
            artist_info = ac.get("artist", {})
            artist_name = artist_info.get("name", "")

            # Check direct name match
            if self._normalize_name(artist_name) == target:
                return True

            # Check aliases
            aliases = artist_info.get("aliases", [])
            for alias in aliases:
                alias_name = alias.get("name", "")
                if self._normalize_name(alias_name) == target:
                    return True

        return False

    @track_instance_method("musicbrainz_artist_search")
    async def get_artist_info(self, artist_norm: str, include_aliases: bool = False) -> dict[str, Any] | None:
        """Get artist information from MusicBrainz.

        Uses non-fielded search to match both canonical names and aliases.
        Combined with script_detection.detect_primary_script(), enables
        canonical name resolution for non-Latin artists. Issue #102.

        Args:
            artist_norm: Normalized artist name
            include_aliases: Whether to include aliases in the response

        Returns:
            Artist information or None if not found

        """
        search_url = f"{MUSICBRAINZ_BASE_URL}/artist/"
        # Non-fielded search matches aliases; see _perform_primary_search for script detection
        params = {
            "query": self._escape_lucene(artist_norm),
            "fmt": "json",
            "limit": "1",
        }

        if include_aliases:
            params["inc"] = "aliases"

        try:
            response = await self._make_api_request("musicbrainz", search_url, params=params)
            if response and response.get("artists"):
                return cast(MBApiData, response["artists"][0])
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as e:
            self.error_logger.exception("Failed to get artist info for '%s': %s", artist_norm, e)

        return None

    @track_instance_method("musicbrainz_artist_period")
    async def get_artist_activity_period(self, artist_norm: str) -> tuple[str | None, str | None]:
        """Get artist's activity period from MusicBrainz.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Tuple of (begin_year, end_year) or (None, None) if not found

        """
        artist_info = await self.get_artist_info(artist_norm)

        if not artist_info:
            return None, None

        life_span = artist_info.get("life-span", {})
        begin = life_span.get("begin")
        end = life_span.get("end")

        # Extract years from dates
        begin_year = self._extract_year_from_date(begin) if begin else None
        end_year = self._extract_year_from_date(end) if end else None

        return begin_year, end_year

    @track_instance_method("musicbrainz_artist_region")
    async def get_artist_region(self, artist_norm: str) -> str | None:
        """Get an artist's region/country from MusicBrainz.

        Args:
            artist_norm: Normalized artist name

        Returns:
            ISO 3166-1 country code, or None if MusicBrainz gives none

        """
        artist_info = await self.get_artist_info(artist_norm)

        if not artist_info:
            return None

        # Release countries are ISO codes, so only a code lets the scorer match them; an area name never would
        if country := artist_info.get("country"):
            return cast("str", country)
        for area_field in ["area", "begin-area", "end-area"]:
            area = artist_info.get(area_field)
            if area and (codes := area.get("iso-3166-1-codes")):
                return cast("str", codes[0])

        return None

    async def get_canonical_artist_name(self, artist_norm: str) -> str | None:
        """Get the canonical MusicBrainz artist name from an alias.

        Used by _perform_primary_search for non-Latin scripts (detected via
        script_detection.detect_primary_script). Issue #102.

        Args:
            artist_norm: Normalized artist name (may be alias)

        Returns:
            Canonical artist name or None if not found

        """
        artist_info = await self.get_artist_info(artist_norm)
        return artist_info.get("name") if artist_info else None

    async def _perform_primary_search(self, artist_norm: str, album_norm: str) -> list[MBApiData]:
        """Perform a precise fielded search for release groups.

        For non-Latin scripts (Cyrillic, CJK, etc.), attempts canonical name
        resolution when initial search fails. This handles cases where the
        library uses an alias but MusicBrainz uses the canonical name.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name

        Returns:
            List of release groups from primary search

        """
        base_search_url = f"{MUSICBRAINZ_BASE_URL}/release-group/"

        # Attempt 1: Search with provided artist name
        results = await self._fielded_release_group_search(base_search_url, artist_norm, album_norm, attempt_num=1)
        if results:
            return results

        # Attempt 1b: Try canonical name resolution for non-Latin scripts only (Issue #102)
        # Latin artists rarely have alias issues; non-Latin (Cyrillic, CJK) often do
        artist_script = detect_primary_script(artist_norm)
        if artist_script not in (ScriptType.LATIN, ScriptType.UNKNOWN):
            canonical_artist = await self.get_canonical_artist_name(artist_norm)
            if canonical_artist and canonical_artist.lower() != artist_norm.lower():
                self.console_logger.debug(
                    "[musicbrainz] Non-Latin artist '%s' (%s) resolved to canonical '%s'. Retrying.",
                    artist_norm,
                    artist_script.value,
                    canonical_artist,
                )
                results = await self._fielded_release_group_search(base_search_url, canonical_artist.lower(), album_norm, attempt_num=1)
                if results:
                    return results

        self.console_logger.debug("[musicbrainz] Primary search failed. Trying fallbacks.")
        return []

    async def _fielded_release_group_search(
        self,
        base_url: str,
        artist_name: str,
        album_name: str,
        attempt_num: int,
    ) -> list[MBApiData]:
        """Execute a fielded release group search.

        Args:
            base_url: MusicBrainz API base URL
            artist_name: Artist name to search (may be canonical or alias)
            album_name: Album name to search
            attempt_num: Attempt number for logging

        Returns:
            List of release groups or empty list

        """
        query = f'artist:"{self._escape_lucene(artist_name)}" AND releasegroup:"{self._escape_lucene(album_name)}"'
        params = {"fmt": "json", "limit": "10", "query": query}

        url = f"{base_url}?{urllib.parse.urlencode(params)}"
        self.console_logger.debug("[musicbrainz] Attempt %s URL: %s", attempt_num, url)

        rg_data = await self._make_api_request("musicbrainz", base_url, params=params)
        _require_list(rg_data, "release-groups", url)

        if rg_data and rg_data.get("count", 0) > 0 and rg_data.get("release-groups"):
            self.console_logger.debug("[musicbrainz] Attempt %s successful. Found %s release groups.", attempt_num, len(rg_data["release-groups"]))
            return cast("list[MBApiData]", rg_data["release-groups"])

        return []

    async def _search_release_groups(
        self,
        query: str,
        artist_norm: str,
        attempt_num: int,
    ) -> list[MBApiData]:
        """Search for release groups and filter by artist.

        Args:
            query: Search query string
            artist_norm: Normalized artist name for filtering
            attempt_num: Attempt number for logging

        Returns:
            List of filtered release groups

        """
        base_search_url = f"{MUSICBRAINZ_BASE_URL}/release-group/"
        params = {"fmt": "json", "limit": "10", "query": query}

        rg_data = await self._make_api_request("musicbrainz", base_search_url, params=params)
        _require_list(rg_data, "release-groups", f"{base_search_url}?{urllib.parse.urlencode(params)}")

        if rg_data and rg_data.get("count", 0) > 0 and rg_data.get("release-groups"):
            filtered_rgs = self._filter_release_groups_by_artist(rg_data["release-groups"], artist_norm)
            self.console_logger.debug(
                "[musicbrainz] Attempt %s successful. Found %s matching groups after filtering.", attempt_num, len(filtered_rgs)
            )
            return filtered_rgs

        return []

    async def _perform_fallback_searches(
        self,
        artist_norm: str,
        album_norm: str,
        artist_orig: str | None,
        album_orig: str | None,
    ) -> list[MBApiData]:
        """Perform fallback searches with broader queries.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_orig: Original artist name
            album_orig: Original album name

        Returns:
            List of release groups from fallback searches

        """
        artist_fb = artist_orig or artist_norm
        album_fb = album_orig or album_norm

        # Attempt 2: Broader search (artist + album), fallback to Attempt 3: Album title only
        return await self._search_release_groups(f"{artist_fb} {album_fb}", artist_norm, attempt_num=2) or await self._search_release_groups(
            album_fb, artist_norm, attempt_num=3
        )

    async def _fetch_releases_for_groups(
        self, release_groups: list[MBApiData], *, max_groups: int | None = 3
    ) -> list[tuple[MBApiData | None, MBApiData]]:
        """Fetch releases for given release groups.

        Args:
            release_groups: List of release groups
            max_groups: Limit for ordinary scoring, or None to check all groups for identity confirmation

        Returns:
            List of (release_data, group_info) tuples

        Raises:
            ApiRequestError: A release fetch failed, broke or was cancelled, so the list would be incomplete

        """
        release_fetch_tasks: list[tuple[Awaitable[MBApiData | None], MBApiData]] = []
        for rg_info in release_groups[:max_groups]:
            rg_id = str(rg_info.get("id") or "")
            if not rg_id:
                continue

            release_search_url = f"{MUSICBRAINZ_BASE_URL}/release/"
            release_params: dict[str, str] = {
                "release-group": rg_id,
                "inc": "media+artist-credits",  # Include artist-credits for scoring
                "fmt": "json",
                "limit": "100",
            }

            task = self._make_api_request("musicbrainz", release_search_url, params=release_params)
            release_fetch_tasks.append((task, rg_info))

        results = await asyncio.gather(*[t[0] for t in release_fetch_tasks], return_exceptions=True)
        # Any fetch that broke, failed or was cancelled leaves the list incomplete; a shorter list would pass for a real answer
        failure = next((result for result in results if isinstance(result, BaseException)), None)
        if isinstance(failure, ApiRequestError):
            raise ApiRequestError(failure.api_name, failure.url, "release fetch failed", status=failure.status) from failure
        if failure is not None:
            # The type names the failure, because gather returns a cancelled fetch as a CancelledError with an empty message
            api_name, reason = "musicbrainz", f"release fetch broke ({type(failure).__name__})"
            raise ApiRequestError(api_name, f"{MUSICBRAINZ_BASE_URL}/release/", reason) from failure

        processed_results: list[tuple[MBApiData | None, MBApiData]] = []
        for i, result in enumerate(results):
            rg_info = release_fetch_tasks[i][1]
            if not isinstance(result, dict):
                # No such release group (HTTP 404); an exception from the gather already raised above
                processed_results.append((None, rg_info))
                continue
            _require_list(result, "releases", f"{MUSICBRAINZ_BASE_URL}/release/?release-group={rg_info.get('id')}")

            processed_results.append((result, rg_info))

        return processed_results

    def _build_release_records(self, release_results: list[tuple[MBApiData | None, MBApiData]]) -> list[ReleaseRecord]:
        """Turn fetched release groups into release records, the way the scorer reads them, without scoring.

        Each record holds the ScoredRelease fields except the score, the credited artist for name matching, and the
        group's first date for the release-group match. Nothing in it depends on the artist context or the clock.

        Args:
            release_results: List of (release_data, group_info) tuples

        Returns:
            Release records, one per distinct release
        """
        records: list[ReleaseRecord] = []
        processed_release_ids: set[str] = set()

        for result, rg_info in release_results:
            if not result:
                continue

            releases_list = result.get("releases", []) if isinstance(result, dict) else []

            for release in releases_list:
                release_id = release.get("id")
                if not release_id or release_id in processed_release_ids:
                    continue
                processed_release_ids.add(release_id)

                # Credited artist from the release, else from the release group
                artist_name = self._extract_artist_from_credit(release) or self._extract_artist_from_credit(rg_info)
                records.append(self._build_release_record(release, rg_info, artist_name))

        return records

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
            score = self._score_original_release(scoring_record, artist_norm, album_norm, artist_context=artist_context, source="musicbrainz")
            if score > 0:
                release = {key: value for key, value in record.items() if key != "releasegroup_first_date"}
                credited_artist = record["artist"] if record.get("artist_alias") else artist_norm
                scored_releases.append(cast("ScoredRelease", {**release, "artist": credited_artist, "score": score}))
        return sorted(scored_releases, key=lambda scored: scored["score"], reverse=True)

    @staticmethod
    def _extract_artist_from_credit(data: dict[str, Any]) -> str:
        """Extract artist name from MusicBrainz artist-credit field.

        MusicBrainz uses artist-credit array instead of simple artist field.
        This extracts the primary artist name for scoring purposes.

        Args:
            data: Dictionary containing 'artist-credit' field

        Returns:
            Artist name string, or empty string if not found

        """
        artist_credits = data.get("artist-credit", [])
        if not artist_credits:
            return ""

        # Get the first (primary) artist from credit list
        first_credit = artist_credits[0]

        # artist-credit format: [{"name": "Artist Name", "artist": {"name": "Artist Name", ...}}]
        # Use 'name' from the credit first (respects credited-as), fall back to artist.name
        if name := first_credit.get("name"):
            return str(name)

        artist_info = first_credit.get("artist", {})
        return str(artist_info.get("name", ""))

    def _build_release_record(self, release: dict[str, Any], rg_info: dict[str, Any], artist_name: str) -> ReleaseRecord:
        """Build a release record from MusicBrainz release data.

        Invalid media formats fail record construction with TypeError.

        Args:
            release: MusicBrainz release data
            rg_info: Release group information
            artist_name: The credited artist, for name matching

        Returns:
            The release record, with the group's first date when MusicBrainz gives one
        """
        # Use release group's first-release-date as PRIMARY (original release year)
        # Fall back to individual release date only if RG date unavailable
        year_str = self._extract_year_from_date(
            rg_info.get("first-release-date"),
        ) or self._extract_year_from_date(release.get("date"))

        record: ReleaseRecord = {
            "title": release.get("title", "") or "",
            "year": year_str,
            "artist": artist_name,
            "album_type": rg_info.get("primary-type", "Album"),
            "country": release.get("country", "") or "",
            "status": release.get("status", "Official"),
            "format": self._get_format_from_media(release.get("media")),
            "label": self._get_label_name(release.get("label-info")),
            "source": "musicbrainz",
        }
        if rg_first_date := rg_info.get("first-release-date"):
            record["releasegroup_first_date"] = rg_first_date
            record["release_date"] = rg_first_date
        if isinstance(release_id := release.get("id"), str) and _MBID.fullmatch(release_id):
            record["catalog_release_id"] = release_id
        return record

    @staticmethod
    def _credit_ids(data: MBApiData) -> set[str]:
        """Read artist MBIDs from the credits of a release or release group."""
        return {artist_id for credit in data.get("artist-credit", []) if isinstance(artist_id := credit.get("artist", {}).get("id"), str)}

    async def _lookup_alias_records(self, artist: str, album: str) -> list[ReleaseRecord]:
        """Search for plausible artist MBIDs, then confirm the group and release against catalog credits."""
        terms = artist_search_terms(artist)
        artist_url = f"{MUSICBRAINZ_BASE_URL}/artist/"
        query = " OR ".join(f'"{self._escape_lucene(term)}"' for term in terms)
        response = await self._make_api_request("musicbrainz", artist_url, params={"query": query, "fmt": "json", "limit": "10"})
        _require_list(response, "artists", artist_url)
        artists = (response or {}).get("artists", [])
        if response and response.get("count", 0) > len(artists):
            return []
        target = self._normalize_name(artist)
        candidates: dict[str, bool] = {}
        for entry in artists:
            artist_id = entry.get("id")
            if not isinstance(artist_id, str) or not _MBID.fullmatch(artist_id):
                continue
            names = [entry.get("name"), *(alias.get("name") for alias in entry.get("aliases", []))]
            exact_name = any(isinstance(name, str) and self._normalize_name(name) == target for name in names)
            if exact_name or any(isinstance(name, str) and is_transliterated_artist(name, artist) for name in names):
                candidates[artist_id] = exact_name or candidates.get(artist_id, False)
        if not candidates:
            return []

        artist_filter = " OR ".join(f"arid:{artist_id}" for artist_id in candidates)
        title = self._escape_lucene(release_lookup_query(album))
        group_url = f"{MUSICBRAINZ_BASE_URL}/release-group/"
        query = f'({artist_filter}) AND releasegroup:"{title}"'
        response = await self._make_api_request("musicbrainz", group_url, params={"query": query, "fmt": "json", "limit": "10"})
        _require_list(response, "release-groups", group_url)
        matched_groups = (response or {}).get("release-groups", [])
        if response and response.get("count", 0) > len(matched_groups):
            return []
        groups = [group for group in matched_groups if matches_lookup_release(group.get("title", ""), album)]
        records: list[ReleaseRecord] = []
        for result, group in await self._fetch_releases_for_groups(groups, max_groups=None):
            releases = (result or {}).get("releases", [])
            if result and result.get("release-count", 0) > len(releases):
                return []
            for release in releases:
                release_ids = self._credit_ids(release) & self._credit_ids(group) & candidates.keys()
                for artist_id in release_ids:
                    release_credits = [credit for credit in release.get("artist-credit", []) if credit.get("artist", {}).get("id") == artist_id]
                    if not candidates[artist_id] and not any(self._normalize_name(credit.get("name") or "") == target for credit in release_credits):
                        continue
                    record = self._build_release_record(release, group, self._extract_artist_from_credit(release))
                    record["catalog_artist_id"] = artist_id
                    records.append(record)
        return confirm_catalog_releases(records, artist, album)

    @track_instance_method("musicbrainz_release_search")
    async def fetch_release_records(
        self,
        artist_norm: str,
        album_norm: str,
        *,
        artist_orig: str | None = None,
        album_orig: str | None = None,
    ) -> list[ReleaseRecord]:
        """Fetch MusicBrainz release records for an album, using fallback searches when the precise query finds nothing.

        Any error propagates: a failed lookup must not read as an album MusicBrainz does not know.
        A medium with a non-text format fails the lookup with TypeError.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name
            artist_orig: Original artist name (before normalization)
            album_orig: Original album name (before normalization)

        Returns:
            Release records, empty when MusicBrainz knows no matching release group
        """
        self.console_logger.debug(
            "[musicbrainz] Start search | artist_orig='%s' artist_norm='%s', album_orig='%s', album_norm='%s'",
            artist_orig or artist_norm,
            artist_norm,
            album_orig or album_norm,
            album_norm,
        )
        if detect_primary_script(artist_norm) == ScriptType.MIXED:
            return await self._lookup_alias_records(artist_norm, album_norm)
        query_album = search_names(artist_norm, album_norm)[1] if " / " in album_norm else album_norm
        all_release_groups = await self._perform_primary_search(artist_norm, query_album) or await self._perform_fallback_searches(
            artist_norm, query_album, artist_orig, album_orig
        )
        if not all_release_groups:
            self.console_logger.warning("[musicbrainz] All search attempts failed for '%s - %s'.", artist_norm, album_norm)
            return await self._lookup_alias_records(artist_norm, album_norm)
        records = self._build_release_records(await self._fetch_releases_for_groups(all_release_groups))
        records = [record for record in records if not is_transliterated_artist(record["artist"] or "", artist_norm)]
        today = datetime.now(UTC).date()
        if any(
            has_released_year(record, today) and self._normalize_name(record["artist"] or "") == self._normalize_name(artist_norm)
            for record in records
        ):
            return records
        return await self._lookup_alias_records(artist_norm, album_norm) or records

    @staticmethod
    def _get_format_from_media(media: list[Medium] | list[dict[str, Any]] | None) -> str | None:
        """Extract format information from a media list.

        Args:
            media: List of media information from MusicBrainz

        Returns:
            Format string or None

        Raises:
            TypeError: A medium has a non-text format value.
        """
        if not media:
            return None

        formats: list[str] = []
        for medium_index, medium in enumerate(media):
            format_value: object = medium.get("format")
            if format_value is not None and not isinstance(format_value, str):
                msg = f"Invalid MusicBrainz media[{medium_index}].format: expected text or null, got {type(format_value).__name__}"
                raise TypeError(msg)
            if format_value:
                formats.append(format_value)

        return ", ".join(formats) if formats else None

    @staticmethod
    def _get_label_name(label_info: list[LabelInfo] | list[dict[str, Any]] | None) -> str | None:
        """Extract a label name from label info.

        Args:
            label_info: List of label information

        Returns:
            Label name or None

        """
        if not label_info:
            return None

        for info in label_info:
            label = info.get("label")
            if label and "name" in label and label["name"]:
                return label["name"]

        return None
