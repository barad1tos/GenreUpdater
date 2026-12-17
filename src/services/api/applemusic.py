"""iTunes Search API client for retrieving album release information.

This module provides access to Apple's iTunes Search API, which offers:
- Album release dates and metadata
- Artist information
- No authentication required (public API)
- Useful for new releases that may not be in other databases yet

The iTunes Search API is particularly valuable for:
- Recent releases (Apple gets data directly from labels)
- Albums available on Apple Music/iTunes Store
- Official release dates and metadata validation

API Reference: https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, TYPE_CHECKING

from core.analytics_decorator import track_instance_method

from core.models.normalization import normalize_for_matching, normalize_split_title, search_names
from core.models.release_record import CatalogRelease, CatalogTrack, has_released_year, parse_release_date, tracklist_bonus
from core.models.script_detection import has_cyrillic
from core.tracks.year_utils import normalize_collaboration_artist
from services.api.api_base import BaseApiClient, ScoredRelease
from services.api.request_executor import ApiRequestError
from services.api.year_scoring import ArtistContext, artist_search_terms, is_transliterated_artist, matches_lookup_release, record_for_alias_scoring

if TYPE_CHECKING:
    from datetime import date
    from core.models.release_record import ReleaseRecord
    import logging

    from metrics.analytics import Analytics
    from collections.abc import Callable, Coroutine

# iTunes Search API base URL
ITUNES_BASE_URL: str = "https://itunes.apple.com"


def itunes_storefronts(*names: str, primary: str = "US") -> tuple[str, ...]:
    """Return the primary storefront and, for Cyrillic names, the Ukrainian fallback."""
    return (primary, "UA") if primary.upper() != "UA" and any(map(has_cyrillic, names)) else (primary,)


def _collection_ids(results: list[dict[str, Any]], artist: str, titles: tuple[str, str]) -> set[int]:
    """Collect IDs with the expected credit that could be either title.

    Args:
        results: iTunes album search or ID-lookup rows.
        artist: Full credited artist.
        titles: The two possible release titles.

    Returns:
        Distinct matching iTunes collection IDs.

    """
    ids: set[int] = set()
    credit = normalize_for_matching(artist)
    for result in results:
        if not isinstance(result, dict) or result.get("wrapperType") != "collection":
            continue
        collection_id = result.get("collectionId")
        if type(collection_id) is not int or collection_id <= 0 or normalize_for_matching(str(result.get("artistName") or "")) != credit:
            continue
        catalog_title = str(result.get("collectionName") or "")
        if any(matches_lookup_release(catalog_title, title, normalize_editions=False) for title in titles):
            ids.add(collection_id)
    return ids


def _read_catalog_release(
    results: list[dict[str, Any]], collection_id: str, artist: str, titles: tuple[str, str], today: date
) -> CatalogRelease | None:
    """Confirm the release returned by an ID lookup and require its entire track list.

    Args:
        results: iTunes collection and song rows from the ID lookup.
        collection_id: Collection ID requested.
        artist: Full credited artist.
        titles: Both titles the collection must account for.
        today: Date used to exclude unreleased collections.

    Returns:
        Collection ID, confirmed year, and tracks when the evidence is complete.

    """
    if {str(match) for match in _collection_ids(results, artist, titles)} != {collection_id}:
        return None
    collections = [item for item in results if isinstance(item, dict) and item.get("wrapperType") == "collection"]
    if len(collections) != 1:
        return None
    (collection,) = collections
    if not all(matches_lookup_release(str(collection.get("collectionName") or ""), title, normalize_editions=False) for title in titles):
        return None
    released = parse_release_date(str(collection.get("releaseDate") or "").partition("T")[0])
    track_count = collection.get("trackCount")
    if released is None or released > today or type(track_count) is not int or track_count <= 0:
        return None
    songs: dict[int, CatalogTrack] = {}
    for item in results:
        if not isinstance(item, dict) or item.get("wrapperType") != "track":
            continue
        track_id, name = item.get("trackId"), item.get("trackName")
        song_collection = item.get("collectionId")
        if (
            type(song_collection) is not int
            or str(song_collection) != collection_id
            or type(track_id) is not int
            or track_id <= 0
            or not isinstance(name, str)
            or not name.strip()
            or item.get("kind", "song") != "song"
        ):
            return None
        if track_id in songs:
            return None
        duration = item.get("trackTimeMillis")
        songs[track_id] = CatalogTrack(name, duration if type(duration) is int and duration > 0 else None)
    if len(songs) != track_count:
        return None
    return CatalogRelease("itunes", collection_id, str(released.year), tuple(song.name for song in songs.values()), tuple(songs.values()))


def _results_of(response: dict[str, Any], url: str) -> list[dict[str, Any]]:
    """Return the results list of an iTunes answer, which iTunes always sends, empty when nothing matched.

    Args:
        response: The parsed answer
        url: The request URL, for the error

    Returns:
        The results list

    Raises:
        ApiRequestError: The answer has no results list, so it is not an answer to the query
    """
    results = response.get("results")
    if not isinstance(results, list):
        api_name, reason = "itunes", "answer without a results list"
        raise ApiRequestError(api_name, url, reason)
    return results


class AppleMusicClient(BaseApiClient):
    """Client for iTunes Search API operations.

    Provides album search and metadata retrieval using Apple's public iTunes Search API.
    No authentication required - this is a public API service.

    Args:
        console_logger: Logger for console output
        error_logger: Logger for error messages
        make_api_request_func: Injected function for making API requests
        score_release_func: Injected function for scoring releases
        analytics: Analytics service for performance tracking
        country_code: Country code for search results (default: US)
        entity: Type of content to search for (default: album)
        limit: Maximum number of results to return (default: 50)
        edition_markers: Configured edition labels also recognized when matching catalog titles

    """

    def __init__(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        make_api_request_func: Callable[..., Coroutine[Any, Any, dict[str, Any] | None]],
        score_release_func: Callable[..., float],
        analytics: Analytics,
        *,
        country_code: str = "US",
        entity: str = "album",
        limit: int = 50,
        edition_markers: list[str] | None = None,
    ) -> None:
        super().__init__(console_logger, error_logger)
        self.analytics = analytics
        self.make_api_request_func = make_api_request_func
        self.score_release_func = score_release_func
        self.edition_markers = edition_markers

        # iTunes Search API configuration
        self.base_url = f"{ITUNES_BASE_URL}/search"
        self.country_code = country_code
        self.entity = entity
        # Ensure limit is positive and within iTunes API bounds [1, 200]
        validated_limit = max(1, limit)
        self.limit = min(validated_limit, 200)

        self.console_logger.debug(
            "iTunes Search API client initialized (country=%s, entity=%s, limit=%d)",
            self.country_code,
            self.entity,
            self.limit,
        )

    async def get_catalog_release(self, artist: str, titles: tuple[str, str]) -> CatalogRelease | None:
        """Confirm one iTunes collection ID and track list for both titles.

        Provider request errors are handled by the API orchestrator.

        Args:
            artist: Full catalog credit to match.
            titles: The two pending titles under consideration.

        Returns:
            Release evidence from iTunes, when exactly one collection matches.

        """
        lead_artist = normalize_collaboration_artist(artist)
        for region in itunes_storefronts(*titles, primary=self.country_code):
            ids: set[int] = set()
            for title in dict.fromkeys(titles):
                search = await self.make_api_request_func(
                    api_name="itunes",
                    url=self.base_url,
                    params={"term": f"{lead_artist} {title}", "country": region, "entity": "album", "limit": str(self.limit)},
                )
                matches = _collection_ids(_results_of(search, self.base_url) if search is not None else [], artist, titles)
                if not matches:
                    break
                ids.update(matches)
            else:
                if len(ids) != 1:
                    return None
                (collection_id,) = ids
                if evidence := await self._lookup_catalog_release(str(collection_id), artist, titles, region):
                    return evidence
            if len(ids) > 1:
                return None
        return None

    async def confirm_catalog_tracklist(
        self, artist: str, titles: tuple[str, str], *, year: str, tracks: tuple[CatalogTrack, ...]
    ) -> CatalogRelease | None:
        """Confirm the complete settled tracklist against releases in the lead artist's catalog."""
        lead = normalize_collaboration_artist(artist)
        for name in dict.fromkeys((lead, lead.partition(", ")[0])):
            artists, alternate_error = await self._find_artist_ids(name)
            if not artists:
                continue
            albums = await self._lookup_artist_albums(list(artists))
            candidates = [
                album for album in albums if str(album.get("releaseDate", "")).startswith(f"{year}-") and album.get("trackCount") == len(tracks)
            ]
            for collection_id in sorted(_collection_ids(candidates, artist, titles)):
                release = await self._lookup_catalog_release(str(collection_id), artist, titles, self.country_code)
                if release and release.year == year and tracklist_bonus(tracks, release.tracklist, whole_seconds=False):
                    return release
            if alternate_error is not None:
                raise alternate_error
        return None

    async def get_release_tracklist(self, release: ReleaseRecord) -> tuple[CatalogTrack, ...] | None:
        """Read the complete tracklist for the scored collection in its search storefront."""
        release_id = release.get("catalog_release_id")
        artist = release["artist"] or ""
        if not artist or not isinstance(release_id, str) or not release_id.isascii() or not release_id.isdecimal() or release_id.startswith("0"):
            return None
        title = release["title"]
        storefront = release.get("catalog_storefront", self.country_code)
        if not isinstance(storefront, str) or len(storefront) != 2 or not storefront.isascii() or not storefront.isalpha():
            return None
        evidence = await self._lookup_catalog_release(release_id, artist, (title, title), storefront)
        return evidence.tracklist if evidence is not None and evidence.year == release["year"] else None

    async def _lookup_catalog_release(self, collection_id: str, artist: str, titles: tuple[str, str], storefront: str) -> CatalogRelease | None:
        """Look up the songs of one iTunes collection and verify the returned edition."""
        lookup_url = f"{ITUNES_BASE_URL}/lookup"
        response = await self.make_api_request_func(
            api_name="itunes", url=lookup_url, params={"id": collection_id, "country": storefront, "entity": "song", "limit": "200"}
        )
        if response is None:
            return None
        return _read_catalog_release(_results_of(response, lookup_url), collection_id, artist, titles, datetime.now(UTC).date())

    @track_instance_method("itunes_release_search")
    async def fetch_release_records(self, artist_norm: str, album_norm: str) -> list[ReleaseRecord]:
        """Fetch iTunes release records, widening the search when it finds no usable candidate.

        Try the regional storefront when the primary search lacks an exact released match. Preserve upcoming records
        for planned-date checks. If the regional request fails, the primary artist lookup must confirm a released
        match before the search can return results.

        Args:
            artist_norm: Normalized artist name
            album_norm: Normalized album name

        Returns:
            Release records, empty when iTunes has nothing for the album

        Raises:
            ApiRequestError: A provider request failed and no released match could be confirmed.

        """
        # iTunes Search works best with "artist album"; aiohttp encodes the parameters
        album_norm = normalize_split_title(album_norm)
        split_release = " / " in album_norm
        query_title = search_names(artist_norm, album_norm)[1] if split_release else album_norm
        search_term = f"{artist_norm} {query_title}".strip()
        primary, *fallbacks = itunes_storefronts(artist_norm, album_norm, primary=self.country_code)
        records = await self._search_album_storefront(search_term, primary, artist_norm, album_norm)
        if fallbacks and self._has_candidate(self._exact_releases(records, artist_norm, album_norm), artist_norm, album_norm):
            return records
        for storefront in fallbacks:
            try:
                regional_records = await self._search_album_storefront(search_term, storefront, artist_norm, album_norm)
            except ApiRequestError as error:
                self.error_logger.warning(
                    "[itunes] Storefront %s failed for '%s'; trying the %s artist lookup: %s", storefront, search_term, primary, error
                )
                lookup_records = await self._try_lookup_fallback(artist_norm, album_norm, search_term)
                confirmed = self._exact_releases(lookup_records, artist_norm, album_norm)
                if self._has_candidate(confirmed, artist_norm, album_norm):
                    return confirmed
                raise
            exact = self._exact_releases(regional_records, artist_norm, album_norm)
            if self._has_candidate(exact, artist_norm, album_norm):
                return exact
            records.extend(record for record in exact if record not in records)
        if not self._has_candidate(records, artist_norm, album_norm):
            records.extend(await self._try_lookup_fallback(artist_norm, album_norm, search_term))
        if not records:
            self.console_logger.info("[itunes] No results found for query: '%s'", search_term)
        return records

    def _exact_releases(self, records: list[ReleaseRecord], artist: str, album: str) -> list[ReleaseRecord]:
        """Match the full artist credit and release title, preserving edition distinctions."""
        credit = self._normalize_name(artist)
        exact: list[ReleaseRecord] = []
        for record in records:
            if not matches_lookup_release(record["title"], album, normalize_editions=False):
                continue
            credited = record_for_alias_scoring(record, artist, album, edition_markers=self.edition_markers)["artist"]
            if self._normalize_name(credited or "") == credit:
                exact.append(record)
        return exact

    async def _search_album_storefront(self, search_term: str, storefront: str, artist: str, album: str) -> list[ReleaseRecord]:
        """Search one storefront, leaving split-title and artist alias checks in place."""
        params = {
            "term": search_term,
            "country": storefront,
            "entity": self.entity,
            "limit": str(self.limit),
        }
        self.console_logger.debug("[itunes] Searching for: '%s' (country=%s)", search_term, storefront)
        response_data = await self.make_api_request_func(
            api_name="itunes",
            url=self.base_url,
            params=params,
            max_retries=2,
            base_delay=0.5,
        )

        search_results = _results_of(response_data, self.base_url) if response_data is not None else []
        records = [
            record
            for record in self._build_release_records(search_results, search_term)
            if (" / " not in album or matches_lookup_release(record["title"], album, edition_markers=self.edition_markers))
            and not is_transliterated_artist(record["artist"] or "", artist)
        ]
        if storefront != self.country_code:
            for record in records:
                record["catalog_storefront"] = storefront
        return records

    def _has_candidate(self, records: list[ReleaseRecord], artist: str, album: str) -> bool:
        """Check whether the records could supply a year without any artist context.

        Args:
            records: Raw release records from the album search
            artist: Normalized artist name
            album: Normalized album name

        Returns:
            Whether a record passes the shared scorer without context
        """
        today = datetime.now(UTC).date()
        released = [record for record in records if has_released_year(record, today)]
        return bool(self.score_records(released, artist, album, ArtistContext()))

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
            Releases with a positive score, in iTunes order
        """
        scored_releases: list[ScoredRelease] = []
        for record in records:
            scoring_record = record_for_alias_scoring(record, artist_norm, album_norm, edition_markers=self.edition_markers)
            score = self.score_release_func(
                release=scoring_record, artist_norm=artist_norm, album_norm=album_norm, artist_context=artist_context, source="itunes"
            )
            if score <= 0:
                self.console_logger.debug(
                    "[itunes] Filtered out '%s - %s' (%s): score %.2f <= 0", record["artist"], record["title"], record["year"], score
                )
                continue
            self.console_logger.debug("Scored iTunes Release: '%s' (%s) Score: %.2f", record["title"], record["year"], score)
            scored_releases.append(ScoredRelease(**{**record, "score": score}))
        return scored_releases

    async def _try_lookup_fallback(
        self,
        artist_norm: str,
        album_norm: str,
        search_term: str,
    ) -> list[ReleaseRecord]:
        """Try artist lookup when the album search yields no usable candidate.

        An incomplete artist search can use a confirmed release from the original search. If no release is
        confirmed, the error propagates so the caller can distinguish an incomplete search from a cache miss.

        Args:
            artist_norm: Normalized artist name
            album_norm: Album title to confirm artist matches
            search_term: Original search term for logging

        Returns:
            List of album results, empty when no matching artist or album was found

        Raises:
            ApiRequestError: The incomplete lookup could not confirm the release

        """
        self.console_logger.debug(
            "[itunes] Search returned no usable candidates for '%s', trying artist lookup fallback",
            search_term,
        )
        artists, alternate_error = await self._find_artist_ids(artist_norm)
        if not artists:
            self.console_logger.debug("[itunes] Could not find an artist ID for '%s', no fallback possible", artist_norm)
            return []

        results = await self._lookup_artist_albums(list(artists))
        if results:
            self.console_logger.info(
                "[itunes] Lookup fallback found %d albums for artist '%s'",
                len(results),
                artist_norm,
            )
        else:
            self.console_logger.debug("[itunes] Lookup fallback found no albums for '%s' (artist IDs %s)", artist_norm, list(artists))
        records = self._confirm_lookup_artist(results, artists, artist_norm, album_norm, search_term, allow_related=alternate_error is None)
        if alternate_error is not None:
            if not self.score_records(records, artist_norm, album_norm, ArtistContext()):
                reason = f"alternate search for '{artist_norm}' failed and no release matched '{album_norm}'"
                raise ApiRequestError(alternate_error.api_name, alternate_error.url, reason, status=alternate_error.status) from alternate_error
            self.error_logger.warning(
                "[itunes] Alternate search for '%s' failed, using a confirmed catalog release: %s", artist_norm, alternate_error
            )
        return records

    def _confirm_lookup_artist(
        self, results: list[dict[str, Any]], artists: dict[int, str], artist: str, album: str, search_term: str, *, allow_related: bool
    ) -> list[ReleaseRecord]:
        """Require a unique release match and a catalog credit linking the alternate spelling to its artist ID."""
        target = self._normalize_name(artist)
        confirmed = [
            result
            for result in results
            if isinstance(title := result.get("collectionName"), str) and matches_lookup_release(title, album, edition_markers=self.edition_markers)
        ]
        allow_related = allow_related and " / " not in album
        # A literal title can identify the artist even if a namesake has a similarly titled edition.
        literal = [result for result in confirmed if matches_lookup_release(result["collectionName"], album, normalize_editions=False)]
        identity_matches = literal or confirmed
        if len({result["artistId"] for result in identity_matches}) > 1:
            self.console_logger.debug("[itunes] Multiple candidate artist IDs have release '%s' for '%s'", album, artist)
            return []
        if not confirmed:
            # Only exact names may use the scorer's broader release-title matching.
            if not allow_related:
                return []
            exact = [result for result in results if self._normalize_name(artists[result["artistId"]]) == target]
            return self._build_release_records(exact, search_term)

        confirmed_id = identity_matches[0]["artistId"]
        editions = [result for result in results if result["artistId"] == confirmed_id]
        exact_name = self._normalize_name(artists[confirmed_id]) == target
        if not exact_name and not any(
            isinstance(name := result.get("artistName"), str) and self._normalize_name(name) == target for result in editions
        ):
            return []
        # An exact artist may also have dated editions under a longer title.
        accepted = editions if exact_name and allow_related else [result for result in confirmed if result["artistId"] == confirmed_id]
        records = self._build_release_records(accepted, search_term)
        for record in records:
            if (artist_id := record.get("itunes_artist_id")) and matches_lookup_release(record["title"], album, normalize_editions=False):
                record["catalog_artist_id"] = artist_id
            if self._normalize_name(record["artist"] or "") != target and matches_lookup_release(
                record["title"], album, edition_markers=self.edition_markers
            ):
                record["artist_alias"] = artist
        return records

    def _build_release_records(self, results: list[dict[str, Any]], search_term: str) -> list[ReleaseRecord]:
        """Turn iTunes results into release records, skipping results that cannot be read.

        Args:
            results: Raw API results to process
            search_term: Original search term for logging

        Returns:
            Release records for the results with an artist, an album and a release year
        """
        records: list[ReleaseRecord] = []
        for result in results:
            try:
                if record := self._build_release_record(result):
                    records.append(record)
            except (KeyError, ValueError, TypeError, AttributeError) as e:
                # A malformed result reads the same on every lookup, so it is skipped rather than failing the provider
                self.error_logger.warning("[itunes] Skipping unreadable result for '%s': %s: %s", search_term, type(e).__name__, e)

        self.console_logger.debug("[itunes] Built %d records from %d results", len(records), len(results))
        return records

    def _build_release_record(self, result: dict[str, Any]) -> ReleaseRecord | None:
        """Build a release record from one iTunes result: its raw fields, nothing that depends on the clock or context.

        Args:
            result: Raw result from iTunes Search API

        Returns:
            The release record, or None when the result has no artist, album or release year
        """
        artist_name = result.get("artistName", "").strip()
        collection_name = result.get("collectionName", "").strip()
        if not artist_name or not collection_name:
            self.console_logger.debug("[itunes] Skipping result: missing artist or album name")
            return None

        release_date = result.get("releaseDate", "").strip()
        release_year = self._extract_year_from_date(release_date)
        if not release_year:
            self.console_logger.debug("[itunes] Skipping '%s - %s': no valid release year", artist_name, collection_name)
            return None

        # iTunes has no label field, so the copyright text stands in for it; the storefront searched is not where
        # the release came from, so it carries no country
        record: ReleaseRecord = {
            "title": collection_name,
            "year": release_year,
            "artist": artist_name,
            "album_type": result.get("collectionType", ""),
            "country": None,
            "status": "official",  # iTunes only has official releases
            "format": "Digital",
            "label": result.get("copyright", "") or None,
            "source": "itunes",
            "genre": result.get("primaryGenreName", ""),
            "release_date": release_date.partition("T")[0],
        }
        artist_id = result.get("artistId")
        if type(artist_id) is int and artist_id > 0:
            record["itunes_artist_id"] = artist_id
        collection_id = result.get("collectionId")
        if type(collection_id) is int and collection_id > 0:
            record["catalog_release_id"] = str(collection_id)
        return record

    @track_instance_method("itunes_artist_period")
    async def get_artist_start_year(self, artist_norm: str) -> int | None:
        """Get artist's earliest release year from iTunes.

        iTunes doesn't have an explicit artist start date, so we use
        the earliest album release year as a proxy.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Earliest release year found, or None if no releases found

        """
        self.console_logger.debug(
            "[itunes] get_artist_start_year called for artist='%s'",
            artist_norm,
        )

        try:
            response_data = await self._fetch_artist_albums(artist_norm)
            if not response_data:
                return None

            results = response_data.get("results", [])
            if not results:
                self.console_logger.debug(
                    "[itunes] No albums found for artist: '%s'",
                    artist_norm,
                )
                return None

            years = self._extract_release_years(results, artist_norm)
            if not years:
                self.console_logger.debug(
                    "[itunes] No valid release years found for artist: '%s'",
                    artist_norm,
                )
                return None

            earliest_year = min(years)
            self.console_logger.debug(
                "[itunes] Artist '%s' earliest release year: %d (from %d albums)",
                artist_norm,
                earliest_year,
                len(years),
            )
            return earliest_year

        except (OSError, ValueError, RuntimeError) as e:
            self.error_logger.warning(
                "[itunes] Error fetching artist start year for '%s': %s",
                artist_norm,
                e,
            )
            return None

    async def _fetch_artist_albums(self, artist_norm: str) -> dict[str, Any] | None:
        """Fetch all albums for an artist from iTunes API.

        Args:
            artist_norm: Normalized artist name

        Returns:
            API response data, or None when nothing was found (HTTP 404); a failed request raises ApiRequestError

        """
        params = {
            "term": artist_norm,
            "country": self.country_code,
            "entity": "album",
            "limit": "200",
        }

        response_data = await self.make_api_request_func(
            api_name="itunes",
            url=self.base_url,
            params=params,
            max_retries=2,
            base_delay=0.5,
        )

        if not response_data:
            self.console_logger.debug(
                "[itunes] No response data for artist albums query: '%s'",
                artist_norm,
            )
            return None

        return response_data

    async def _find_artist_ids(self, artist_norm: str) -> tuple[dict[int, str], ApiRequestError | None]:
        """Find IDs for exact names and plausible alternate spellings in iTunes.

        A failed alternate request is returned with the original matches so they can still be verified.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Positive artist IDs mapped to their best available name match, and any alternate request error

        Raises:
            ApiRequestError: The primary request failed or an alternate request failed without any original matches

        """
        results = await self._search_artist_names(artist_norm)
        for alternate in artist_search_terms(artist_norm)[1:]:
            try:
                alternate_results = await self._search_artist_names(alternate)
            except ApiRequestError as error:
                if not (original_matches := self._matching_artist_names(results, artist_norm)):
                    raise
                return original_matches, error
            results = [*results, *alternate_results]
        artists = self._matching_artist_names(results, artist_norm)
        self.console_logger.debug("[itunes] Found %d candidate artist IDs for '%s'", len(artists), artist_norm)
        return artists, None

    async def _search_artist_names(self, term: str) -> list[dict[str, Any]]:
        """Search iTunes for one spelling of the artist name."""
        params = {
            "term": term,
            "country": self.country_code,
            "media": "music",
            "entity": "musicArtist",
            "attribute": "artistTerm",
            "limit": "25",
        }

        response_data = await self.make_api_request_func(
            api_name="itunes",
            url=self.base_url,
            params=params,
            max_retries=2,
            base_delay=0.5,
        )

        if response_data is None:
            self.console_logger.debug("[itunes] Artist search returned HTTP 404 for '%s'", term)
            return []

        return _results_of(response_data, self.base_url)

    def _matching_artist_names(self, results: list[dict[str, Any]], artist: str) -> dict[int, str]:
        """Collect distinct IDs from an iTunes search answer in result order.

        Args:
            results: Artist search results
            artist: Artist name to match after normalization

        Returns:
            Catalog names by ID, with exact spellings preferred when an ID has more than one name
        """
        target = self._normalize_name(artist)
        if not target:
            return {}
        artists: dict[int, str] = {}
        for result in results:
            name = result.get("artistName")
            artist_id = result.get("artistId")
            if not isinstance(name, str) or type(artist_id) is not int or artist_id <= 0:
                continue
            if self._normalize_name(name) == target or (artist_id not in artists and is_transliterated_artist(name, artist)):
                artists[artist_id] = name
        return artists

    async def _lookup_artist_albums(self, artist_ids: list[int]) -> list[dict[str, Any]]:
        """Look up albums for all matching artist IDs in one request.

        A failed request or a malformed answer propagates as ApiRequestError.

        Args:
            artist_ids: iTunes artist IDs from name matches

        Returns:
            Albums credited to one of the requested artists

        """
        lookup_url = f"{ITUNES_BASE_URL}/lookup"
        params = {
            "id": ",".join(map(str, artist_ids)),
            "country": self.country_code,
            "entity": "album",
            "limit": "200",
        }

        response_data = await self.make_api_request_func(
            api_name="itunes",
            url=lookup_url,
            params=params,
            max_retries=2,
            base_delay=0.5,
        )

        if response_data is None:
            self.console_logger.debug("[itunes] Lookup returned HTTP 404 for artist IDs %s", artist_ids)
            return []

        # Lookup can include collections credited to another artist, such as a compilation featuring a match.
        results = _results_of(response_data, lookup_url)
        albums = [
            result
            for result in results
            if result.get("wrapperType") == "collection" and type(result.get("artistId")) is int and result.get("artistId") in artist_ids
        ]

        self.console_logger.debug("[itunes] Lookup found %d albums for artist IDs %s", len(albums), artist_ids)
        return albums

    def _extract_release_years(self, results: list[dict[str, Any]], artist_norm: str) -> list[int]:
        """Extract valid release years from iTunes search results.

        Args:
            results: List of iTunes API result dictionaries
            artist_norm: Normalized artist name for filtering

        Returns:
            List of valid release years

        """
        years: list[int] = []
        artist_normalized = self._normalize_name(artist_norm)

        for result in results:
            year = self._extract_year_from_result(result, artist_normalized)
            if year is not None:
                years.append(year)

        return years

    @classmethod
    def _extract_year_from_result(cls, result: dict[str, Any], artist_normalized: str) -> int | None:
        """Extract release year from a single iTunes result if it matches artist.

        Args:
            result: Single iTunes API result dictionary
            artist_normalized: Normalized artist name for matching

        Returns:
            Release year as int, or None if not valid/matching

        """
        artist_name = cls._normalize_name(result.get("artistName", ""))
        # An empty name is a substring of every name, so it cannot tell artists apart
        if not artist_name or not artist_normalized:
            return None
        release_date = result.get("releaseDate", "").strip()

        # Filter by artist name (fuzzy match)
        if artist_normalized not in artist_name and artist_name not in artist_normalized:
            return None

        year = cls._extract_year_from_date(release_date)
        return int(year) if year else None
