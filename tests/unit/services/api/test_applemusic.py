"""Tests for AppleMusicClient - iTunes Search API client."""

from __future__ import annotations

from tests.factories import create_test_app_config, fetch_and_score, release_record

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.models.release_record import CatalogTrack
from metrics.analytics import Analytics
from services.api.applemusic import AppleMusicClient
from services.api.request_executor import ApiRequestError
from services.api.year_scoring import ArtistContext, ReleaseScorer, matches_lookup_release
from services.cache.api_cache import ApiCacheService
from tests.mocks.csv_mock import MockAnalytics

if TYPE_CHECKING:
    from pathlib import Path

    from core.models.release_record import ReleaseRecord
    from services.api.api_base import ScoredRelease


@pytest.fixture
def mock_api_request_func() -> AsyncMock:
    """Create mock API request function."""
    return AsyncMock(return_value=None)


@pytest.fixture
def mock_score_func() -> MagicMock:
    """Create mock score release function."""
    return MagicMock(return_value=85.0)


@pytest.fixture
def client(
    console_logger: logging.Logger,
    error_logger: logging.Logger,
    mock_api_request_func: AsyncMock,
    mock_score_func: MagicMock,
) -> AppleMusicClient:
    """Create an AppleMusicClient instance."""
    return AppleMusicClient(
        console_logger=console_logger,
        error_logger=error_logger,
        make_api_request_func=mock_api_request_func,
        score_release_func=mock_score_func,
        analytics=MagicMock(),
    )


@pytest.fixture
def sample_itunes_result() -> dict[str, Any]:
    """Create a sample iTunes API result."""
    return {
        "artistName": "Pink Floyd",
        "collectionName": "The Dark Side of the Moon",
        "releaseDate": "1973-03-01T12:00:00Z",
        "collectionType": "Album",
        "primaryGenreName": "Rock",
        "copyright": "℗ 1973 Pink Floyd Records",
        "collectionCensoredName": "The Dark Side of the Moon",
    }


@pytest.mark.parametrize("primary_result", ["radio-edit", "released-original", "future-original"])
async def test_cyrillic_album_search_tries_ukrainian_storefront_without_exact_match(
    console_logger: logging.Logger, mock_api_request_func: AsyncMock, primary_result: str
) -> None:
    """Use the regional search when the US result is a different edition or not yet released."""
    artist = "Kate Soul and Олексій Копилов"
    title = "Поламана любов"
    original = {
        "wrapperType": "collection",
        "collectionId": 1878102263,
        "artistId": 1469660799,
        "artistName": "Kate Soul & Олексій Копилов",
        "collectionName": f"{title} - Single",
        "releaseDate": "2026-02-26T08:00:00Z",
    }
    radio_edit = {
        **original,
        "collectionId": 1882005731,
        "artistId": 1155477244,
        "artistName": "Pivovarov Prod, Kate Soul & Олексій Копилов",
        "collectionName": f"{title} (Radio Edit) - Single",
        "releaseDate": "2026-03-06T08:00:00Z",
    }
    primary = {
        "radio-edit": radio_edit,
        "released-original": original,
        "future-original": {**original, "releaseDate": "2099-02-26T08:00:00Z"},
    }

    async def request(*, params: dict[str, str], **_options: Any) -> dict[str, Any]:
        """Return the releases listed by the requested storefront."""
        if params["entity"] == "album":
            return {"results": [primary[primary_result]] if params["country"] == "US" else [original, radio_edit]}
        return {"results": []}

    mock_api_request_func.side_effect = request
    client = AppleMusicClient(console_logger, console_logger, mock_api_request_func, ReleaseScorer().score_original_release, MockAnalytics())

    releases = await fetch_and_score(client, artist, title, ArtistContext())

    assert [(release["title"], release["release_date"]) for release in releases] == [(f"{title} - Single", "2026-02-26")]
    assert releases[0].get("catalog_release_id") == "1878102263"
    assert releases[0].get("catalog_storefront", "US") == ("US" if primary_result == "released-original" else "UA")
    storefronts = [request.kwargs["params"]["country"] for request in mock_api_request_func.await_args_list]
    assert storefronts == (["US"] if primary_result == "released-original" else ["US", "UA"])
    assert all(request.kwargs["params"]["entity"] == "album" for request in mock_api_request_func.await_args_list)


@pytest.mark.parametrize(
    ("regional_failed", "primary_has_release"),
    [(True, True), (True, False), (False, True)],
    ids=["regional-error-primary-match", "regional-error-no-match", "regional-future-primary-match"],
)
async def test_storefront_fallback_preserves_primary_artist_lookup(
    console_logger: logging.Logger, mock_api_request_func: AsyncMock, regional_failed: bool, primary_has_release: bool
) -> None:
    """Keep a confirmed US year, and propagate an incomplete search when no release can be verified."""
    artist = "Go_A"
    album = "Шум"
    credit = {"artistId": 123, "artistName": artist}
    release = {**credit, "wrapperType": "collection", "collectionName": f"{album} - EP", "releaseDate": "2020-01-01T08:00:00Z"}
    outage = ApiRequestError("itunes", "https://itunes.apple.com/search", "HTTP 503", status=503)

    async def request(*, url: str, params: dict[str, str], **_options: Any) -> dict[str, Any]:
        """Give the alternate storefront a future release or an outage."""
        if params["country"] == "UA":
            if regional_failed:
                raise outage
            return {"results": [{**release, "releaseDate": "2099-01-01T08:00:00Z"}]}
        if params["entity"] == "musicArtist":
            return {"results": [credit]}
        return {"results": [release] if url.endswith("/lookup") and primary_has_release else []}

    mock_api_request_func.side_effect = request
    client = AppleMusicClient(console_logger, console_logger, mock_api_request_func, ReleaseScorer().score_original_release, MockAnalytics())

    if primary_has_release:
        releases = await client.fetch_release_records(artist, album)
        assert [record["year"] for record in releases if record.get("catalog_artist_id") == 123] == ["2020"]
    else:
        with pytest.raises(ApiRequestError) as failure:
            await client.fetch_release_records(artist, album)
        assert failure.value is outage
    assert mock_api_request_func.await_args_list[-1].kwargs["url"].endswith("/lookup")


@pytest.mark.parametrize("defect", ["", "different_collection", "missing_track", "wrong_credit", "duplicate_song", "foreign_song"])
async def test_catalog_release_requires_unambiguous_identity(client: AppleMusicClient, mock_api_request_func: AsyncMock, defect: str) -> None:
    """Use the regional collection by ID only when both searches agree and its songs are complete."""
    artist = "Small Depo & DK Energetyk"
    titles = "Друже", "Друже - EP"
    collection: dict[str, Any] = {
        "wrapperType": "collection",
        "collectionId": 6838291582,
        "collectionName": titles[1],
        "artistName": artist,
        "releaseDate": "2020-12-04T08:00:00Z",
        "trackCount": 2,
    }
    other = collection | {"collectionId": 111} if defect == "different_collection" else collection
    lookup_collection = collection | {"artistName": "Another Artist"} if defect == "wrong_credit" else collection
    songs: list[dict[str, Any]] = [
        {"wrapperType": "track", "collectionId": collection["collectionId"], "trackId": 1, "trackName": "Хто ти", "trackTimeMillis": 141136},
        {"wrapperType": "track", "collectionId": collection["collectionId"], "trackId": 2, "trackName": "Друг", "trackTimeMillis": True},
    ]
    if defect == "missing_track":
        songs.pop()
    if defect == "duplicate_song":
        songs[1]["trackId"] = 1
    if defect == "foreign_song":
        songs[1]["collectionId"] = 111
    mock_api_request_func.side_effect = [
        {"results": []},
        {"results": [collection]},
        {"results": [other]},
        {"results": [lookup_collection, *songs]},
    ]

    result = await client.get_catalog_release(artist, titles)

    if defect:
        assert result is None
    else:
        assert result is not None
        assert (result.provider, result.release_id, result.year, result.track_names) == ("itunes", "6838291582", "2020", ("Хто ти", "Друг"))
        assert [(track.name, track.duration_ms) for track in result.tracklist] == [("Хто ти", 141136), ("Друг", None)]
    calls = [request.kwargs["params"] for request in mock_api_request_func.await_args_list]
    assert [params["country"] for params in calls] == (["US", "UA", "UA"] if defect == "different_collection" else ["US", "UA", "UA", "UA"])
    if not defect:
        assert calls[-1]["id"] == "6838291582"


@pytest.mark.parametrize("year", ["2026", "2025"])
async def test_load_release_tracklist_by_collection_id(client: AppleMusicClient, mock_api_request_func: AsyncMock, year: str) -> None:
    """Read comparison evidence without a title search and from the original storefront."""
    record = release_record(
        title="Поламана любов - Single", artist="Kate Soul & Олексій Копилов", year=year, catalog_release_id="1878102263", catalog_storefront="UA"
    )
    collection = {
        "wrapperType": "collection",
        "collectionId": 1878102263,
        "collectionName": record["title"],
        "artistName": record["artist"],
        "releaseDate": "2026-02-26T08:00:00Z",
        "trackCount": 1,
    }
    song = {"wrapperType": "track", "collectionId": 1878102263, "trackId": 1878102264, "trackName": "Поламана любов", "trackTimeMillis": 141136}
    mock_api_request_func.return_value = {"results": [collection, song]}

    tracks = await client.get_release_tracklist(record)

    if year == "2026":
        assert tracks is not None
        assert [(track.name, track.duration_ms) for track in tracks] == [("Поламана любов", 141136)]
    else:
        assert tracks is None
    mock_api_request_func.assert_awaited_once_with(
        api_name="itunes", url="https://itunes.apple.com/lookup", params={"id": "1878102263", "country": "UA", "entity": "song", "limit": "200"}
    )


@pytest.mark.parametrize("bad_fields", [{"catalog_release_id": 1878102263}, {"catalog_storefront": ["UA"]}, {"catalog_storefront": "U A"}])
async def test_tracklist_ignores_invalid_cached_fields(
    client: AppleMusicClient, mock_api_request_func: AsyncMock, bad_fields: dict[str, object]
) -> None:
    """Malformed optional provider fields in a cached record cannot interrupt a year lookup."""
    record: ReleaseRecord = json.loads(json.dumps({**release_record(catalog_release_id="1878102263"), **bad_fields}))
    assert await client.get_release_tracklist(record) is None
    mock_api_request_func.assert_not_awaited()


@pytest.mark.parametrize("matching", [True, False])
async def test_confirm_halfwayhouse_from_artist_catalog(client: AppleMusicClient, mock_api_request_func: AsyncMock, matching: bool) -> None:
    """Confirm a full tracklist from the lead artist's catalog even if album search misses it."""
    artist = "Ren, Lily Fangz & Chris Webby"
    titles = ("HALFWAYHOUSE - EP", "HALFWAYHOUSE")
    tracks = (
        CatalogTrack("HALFWAYHOUSE", 224674),
        CatalogTrack("Falling Down Again", 160000),
        CatalogTrack("The Revolution Will Be Televised", 141951),
        CatalogTrack("State Of The Arts", 170870),
    )
    albums = [
        {
            "wrapperType": "collection",
            "collectionId": release_id,
            "collectionName": titles[0],
            "artistId": 1410768470,
            "artistName": artist,
            "releaseDate": "2026-12-11",
            "trackCount": len(tracks),
        }
        for release_id in (6845791361, 6846843091)
    ]

    def release_details(album: dict[str, Any], *, wrong_recording: bool) -> dict[str, Any]:
        """Return the edition and all its song rows, optionally with a contradictory duration."""
        songs = [
            {
                "wrapperType": "track",
                "collectionId": album["collectionId"],
                "trackId": position,
                "trackName": track.name,
                "trackTimeMillis": 180000 if wrong_recording and position == 2 else track.duration_ms,
            }
            for position, track in enumerate(tracks, start=1)
        ]
        return {"results": [album, *songs]}

    mock_api_request_func.side_effect = [
        {"results": []},
        {"results": [{"wrapperType": "artist", "artistId": 1410768470, "artistName": "Ren"}]},
        {"results": albums},
        release_details(albums[0], wrong_recording=True),
        release_details(albums[1], wrong_recording=not matching),
    ]

    result = await client.confirm_catalog_tracklist(artist, titles, year="2026", tracks=tracks)

    assert (result.release_id if result else None) == ("6846843091" if matching else None)
    assert [call.kwargs["params"].get("id") for call in mock_api_request_func.await_args_list] == [
        None,
        None,
        "1410768470",
        "6845791361",
        "6846843091",
    ]


@pytest.mark.parametrize("catalog_title", ["Home / Else (Deluxe Edition)", "Home / Other (Live)"])
def test_lookup_match_preserves_meaningful_split_title_parts(catalog_title: str) -> None:
    """Edition normalization must preserve the other side of a split and non-edition qualifiers."""
    assert not matches_lookup_release(catalog_title, "Home / Other")


def test_lookup_matches_a_split_with_an_embedded_slash() -> None:
    """A separator with different spacing must preserve a slash within a component's name."""
    assert matches_lookup_release("24/7/Other", "24/7 / Other")
    assert not matches_lookup_release("24/7/Else", "24/7 / Other")
    assert not matches_lookup_release("24 / 7/Other", "24/7 / Other")
    assert matches_lookup_release("24/7", "24 7")


class TestInitialization:
    """Tests for AppleMusicClient initialization."""

    def test_init_with_defaults(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test initialization with default values."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=mock_api_request_func,
            score_release_func=mock_score_func,
            analytics=MagicMock(),
        )

        assert client.country_code == "US"
        assert client.entity == "album"
        assert client.limit == 50
        assert client.base_url == "https://itunes.apple.com/search"

    def test_init_with_custom_values(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test initialization with custom values."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=mock_api_request_func,
            score_release_func=mock_score_func,
            country_code="GB",
            entity="song",
            limit=100,
            analytics=MagicMock(),
        )

        assert client.country_code == "GB"
        assert client.entity == "song"
        assert client.limit == 100

    def test_limit_capped_at_200(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test limit is capped at 200 (iTunes API maximum)."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=mock_api_request_func,
            score_release_func=mock_score_func,
            limit=500,
            analytics=MagicMock(),
        )

        assert client.limit == 200

    def test_limit_minimum_is_1(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test limit minimum is 1."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=mock_api_request_func,
            score_release_func=mock_score_func,
            limit=0,
            analytics=MagicMock(),
        )

        assert client.limit == 1

    def test_negative_limit_becomes_1(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test negative limit becomes 1."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=mock_api_request_func,
            score_release_func=mock_score_func,
            limit=-10,
            analytics=MagicMock(),
        )

        assert client.limit == 1


class TestFetchAndScore:
    """Fetching and scoring iTunes releases."""

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_response(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns empty list when API returns None."""
        mock_api_request_func.return_value = None

        result = await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_results(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns empty list when API returns empty results."""
        mock_api_request_func.return_value = {"results": []}

        result = await fetch_and_score(client, "unknown artist", "unknown album", artist_context=ArtistContext())

        assert result == []

    @pytest.mark.asyncio
    async def test_returns_scored_releases(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """Test returns scored releases from API response."""
        mock_api_request_func.return_value = {"results": [sample_itunes_result]}
        mock_score_func.return_value = 90.0

        result = await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

        assert len(result) == 1
        assert result[0]["title"] == "The Dark Side of the Moon"
        assert result[0]["artist"] == "Pink Floyd"
        assert result[0]["year"] == "1973"
        assert result[0]["score"] == 90.0
        assert result[0]["source"] == "itunes"

    @pytest.mark.asyncio
    async def test_makes_correct_api_call(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """Test makes correct API call with parameters."""
        # Return valid results to avoid triggering the lookup fallback
        mock_api_request_func.return_value = {"results": [sample_itunes_result]}

        await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

        mock_api_request_func.assert_called_once()
        call_kwargs = mock_api_request_func.call_args[1]
        assert call_kwargs["api_name"] == "itunes"
        assert call_kwargs["url"] == "https://itunes.apple.com/search"
        assert "pink floyd dark side" in call_kwargs["params"]["term"]
        assert call_kwargs["params"]["country"] == "US"
        assert call_kwargs["params"]["entity"] == "album"

    @pytest.mark.asyncio
    async def test_lookup_fallback_when_search_empty(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test fallback to artist lookup when search returns no results."""
        # First call: search returns empty
        # Second call: artist search returns artist ID
        # Third call: lookup returns albums
        album_result = {
            "wrapperType": "collection",
            "artistId": 466532,
            "artistName": "Korn",
            "collectionName": "Issues",
            "releaseDate": "1999-11-16T08:00:00Z",
        }
        mock_api_request_func.side_effect = [
            {"results": []},  # Search: no results
            {"results": [{"artistId": 466532, "artistName": "Korn"}]},  # Artist search
            {"results": [{"wrapperType": "artist"}, album_result]},  # Lookup: artist + album
        ]
        mock_score_func.return_value = 85.0

        result = await fetch_and_score(client, "korn", "issues", artist_context=ArtistContext())

        # Should have made 3 API calls
        assert mock_api_request_func.call_count == 3
        # Should return the album from lookup
        assert len(result) == 1
        assert result[0]["title"] == "Issues"
        assert result[0]["year"] == "1999"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_unrelated_result", [False, True])
    async def test_lookup_batches_exact_artist_names(
        self, client: AppleMusicClient, mock_api_request_func: AsyncMock, mock_score_func: MagicMock, has_unrelated_result: bool
    ) -> None:
        """An album by a later homonym is readable without accepting a different artist's collection."""
        album = {
            "wrapperType": "collection",
            "artistId": 1872715744,
            "artistName": "Noumena",
            "collectionName": "Crystallized - EP",
            "releaseDate": "2025-10-23T07:00:00Z",
        }
        other = {**album, "artistId": 580547988, "artistName": "Various Artists", "releaseDate": "2026-02-16T07:00:00Z"}
        unrelated = {**album, "artistId": 1896326484, "collectionName": "Unrelated title"}
        artists = [
            {"artistId": 1896326484, "artistName": "Noumena"},
            {"artistId": 580547988, "artistName": "Noumena Remixes"},
            {"artistName": "Noumena"},
            {"artistId": True, "artistName": "Noumena"},
            {"artistId": -1, "artistName": "Noumena"},
            {"artistId": 1872715744, "artistName": "NOUmena"},
            {"artistId": 1872715744, "artistName": "Noumena"},
        ]

        async def request(*, api_name: str, url: str, params: dict[str, str], **_options: Any) -> dict[str, Any]:
            """Respect the artist search's limit and return both matched and unrelated collections."""
            assert api_name == "itunes"
            if url.endswith("/lookup"):
                assert params == {"id": "1896326484,1872715744", "country": "US", "entity": "album", "limit": "200"}
                return {"results": [{"wrapperType": "artist"}, other, album]}
            if params["entity"] == "musicArtist":
                assert params == {
                    "term": "noumena",
                    "country": "US",
                    "media": "music",
                    "entity": "musicArtist",
                    "attribute": "artistTerm",
                    "limit": "25",
                }
                return {"results": artists[: int(params["limit"])]}
            return {"results": [unrelated] if has_unrelated_result else []}

        mock_api_request_func.side_effect = request
        mock_score_func.side_effect = lambda *, release, **_options: 85.0 if release["title"] == "Crystallized - EP" else 0.0
        records = await fetch_and_score(client, "noumena", "crystallized", ArtistContext())
        assert mock_api_request_func.await_count == 3
        assert [(record["title"], record["year"]) for record in records] == [("Crystallized - EP", "2025")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("artist", "catalog_name", "album"),
        [
            ("Pianoboy", "Piano\u0431\u043e\u0439", "Вщент Розхристаний Кіт та інші лоуФайні поТвори - EP"),
            ("Go_A", "Go_\N{CYRILLIC CAPITAL LETTER A}", "Шум - EP"),
            ("M\u0423\u0420", "\u041c\u0423\u0420", "Ти [Романтика] - EP"),
        ],
        ids=["pianoboy", "cyrillic-at-end", "latin-at-start"],
    )
    async def test_lookup_confirms_mixed_artist_alias(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        *,
        artist: str,
        catalog_name: str,
        album: str,
    ) -> None:
        """Use a mixed spelling only when the artist ID owns the requested release."""
        release = {
            "wrapperType": "collection",
            "artistId": 337476584,
            "artistName": catalog_name,
            "collectionName": album,
            "collectionType": "Album",
            "releaseDate": "2027-01-15T08:00:00Z",
        }

        async def request(*, url: str, params: dict[str, str], **_options: Any) -> dict[str, Any]:
            """Return both the target release and another catalog credit linking the two spellings."""
            if url.endswith("/lookup"):
                return {
                    "results": [
                        {**release, "artistId": 1604072534},
                        {**release, "artistId": 928455196, "collectionName": "Another album"},
                        {**release, "collectionName": album.replace(" - EP", " - Single")},
                        {**release, "artistName": artist, "collectionName": "A different release by the confirmed artist"},
                        release,
                    ]
                }
            if params["entity"] == "musicArtist":
                return {"results": [{"artistId": 928455196, "artistName": artist}, {"artistId": 337476584, "artistName": catalog_name}]}
            return {"results": []}

        mock_api_request_func.side_effect = request
        mock_score_func.return_value = 85.0

        records = await fetch_and_score(client, artist, album, ArtistContext())

        assert mock_api_request_func.await_args_list[-1].kwargs["params"]["id"] == "928455196,337476584"
        assert [(record["artist"], record["title"], record["year"]) for record in records] == [(catalog_name, album, "2027")]
        assert [(record.get("catalog_artist_id"), record.get("release_date")) for record in records] == [(337476584, "2027-01-15")]
        assert mock_score_func.call_args.kwargs["release"]["artist"] == artist

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("second_name", "second_date", "titles"),
        [
            ("Go_A", "2021-01-01T00:00:00Z", ("Home - EP", "Home - EP")),
            ("Go_\N{CYRILLIC CAPITAL LETTER A}", "", ("Home - EP", "Home - EP")),
            ("Go_A", "2021-01-01T00:00:00Z", ("Home (Deluxe Edition) - EP", "Home (2022 Remaster) - EP")),
        ],
        ids=["exact-homonyms", "mixed-homonyms-without-date", "ambiguous-editions"],
    )
    async def test_lookup_cannot_confirm_an_alias_shared_by_two_artists(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        *,
        second_name: str,
        second_date: str,
        titles: tuple[str, str],
    ) -> None:
        """The same release title under two matching IDs leaves the artist unresolved."""
        release = {
            "wrapperType": "collection",
            "collectionType": "Album",
            "releaseDate": "2021-01-01T00:00:00Z",
        }
        other = {"artistId": 1, "artistName": second_name}
        exact = {"artistId": 2, "artistName": "Go_A"}
        mock_api_request_func.side_effect = [
            {"results": []},
            {"results": [other, exact]},
            {
                "results": [
                    {**release, **other, "collectionName": titles[0], "releaseDate": second_date},
                    {**release, **exact, "collectionName": titles[1], "releaseDate": "2022-01-01T00:00:00Z"},
                ]
            },
        ]
        mock_score_func.return_value = 85.0

        assert await fetch_and_score(client, "Go_A", "Home - EP", ArtistContext()) == []
        mock_score_func.assert_not_called()

    @pytest.mark.asyncio
    async def test_exact_artist_keeps_dated_editions_of_an_undated_release(self, client: AppleMusicClient, mock_api_request_func: AsyncMock) -> None:
        """Keep the date from the confirmed artist's edition and exclude another artist's edition."""
        owner = {"artistId": 1, "artistName": "Artist"}
        namesake = {"artistId": 2, "artistName": "Artist"}
        mock_api_request_func.side_effect = [
            {"results": []},
            {"results": [owner, namesake]},
            {
                "results": [
                    {**owner, "wrapperType": "collection", "collectionName": "Home", "releaseDate": ""},
                    {**owner, "wrapperType": "collection", "collectionName": "Home (Deluxe Edition)", "releaseDate": "2020"},
                    {**namesake, "wrapperType": "collection", "collectionName": "Home (Anniversary Edition)", "releaseDate": "2010"},
                ]
            },
        ]
        client.score_release_func = ReleaseScorer(remaster_keywords=["deluxe", "anniversary"]).score_original_release

        records = await fetch_and_score(client, "Artist", "Home", ArtistContext())

        assert [(record["title"], record["year"]) for record in records] == [("Home (Deluxe Edition)", "2020")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("suffix", "edition_markers"),
        [("Deluxe Edition", []), ("Film Score", ["film score"])],
        ids=["standard-edition", "configured-edition"],
    )
    async def test_lookup_can_confirm_a_catalog_alias_from_a_dated_edition(
        self, mock_api_request_func: AsyncMock, mock_score_func: MagicMock, suffix: str, edition_markers: list[str]
    ) -> None:
        """An alternate name may be confirmed by a dated edition with the correct release kind."""
        artist = "\u041c\u0423\u0420"
        catalog_artist = {"artistId": 1, "artistName": "MUR"}
        edition = {**catalog_artist, "wrapperType": "collection", "collectionName": f"Home ({suffix}) - EP", "releaseDate": "2020"}
        mock_api_request_func.side_effect = [
            {"results": [edition]},
            {"results": []},  # Regional album search also lacks the exact credit.
            {"results": [catalog_artist]},
            {"results": [catalog_artist]},
            {
                "results": [
                    {**edition, "artistName": artist, "collectionName": "A different release"},
                    {**edition, "collectionName": f"Home ({suffix}) - Single", "releaseDate": "2010"},
                    edition,
                ]
            },
        ]
        mock_score_func.side_effect = lambda *, release, **_options: 85.0 if release["artist"] == artist else 0.0
        logger = logging.getLogger("test.itunes.edition")
        client = AppleMusicClient(logger, logger, mock_api_request_func, mock_score_func, MockAnalytics(), edition_markers=edition_markers)

        records = await fetch_and_score(client, artist, "Home - EP", ArtistContext())

        assert [(record["title"], record["year"]) for record in records] == [(f"Home ({suffix}) - EP", "2020")]

    @pytest.mark.asyncio
    async def test_lookup_scores_a_catalog_alias_from_the_same_artist_id(
        self, client: AppleMusicClient, mock_api_request_func: AsyncMock, mock_score_func: MagicMock
    ) -> None:
        """A verified catalog name can differ by more than its alphabet."""
        name = "The Artist Formerly Known as Prince"
        mock_api_request_func.side_effect = [
            {"results": []},
            {"results": [{"artistId": 1, "artistName": "Prince"}]},
            {
                "results": [
                    {"wrapperType": "collection", "artistId": 1, "artistName": name, "collectionName": "The Gold Experience", "releaseDate": "1995"}
                ]
            },
        ]
        mock_score_func.side_effect = lambda *, release, **_options: 85.0 if release["artist"] == "Prince" else 0.0

        records = await fetch_and_score(client, "Prince", "The Gold Experience", ArtistContext())

        assert [(record["artist"], record["year"]) for record in records] == [(name, "1995")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("namesake_id", [None, 928455196])
    async def test_search_retries_artist_name_in_latin_script(
        self, client: AppleMusicClient, mock_api_request_func: AsyncMock, mock_score_func: MagicMock, namesake_id: int | None
    ) -> None:
        """Try the transliterated query even if the original spelling finds a namesake."""
        artist = "Piano\u0431\u043e\u0439"
        album = "A Cats' EP"
        catalog_artist = {"artistId": 337476584, "artistName": "Pianoboy"}
        release = {**catalog_artist, "wrapperType": "collection", "collectionName": album, "releaseDate": "2026-01-15T08:00:00Z"}
        first_artists = [{"artistId": namesake_id, "artistName": artist}] if namesake_id else []
        mock_api_request_func.side_effect = [
            {"results": []},
            {"results": []},
            {"results": first_artists},
            {"results": [catalog_artist]},
            {"results": [release, {**release, "artistName": artist, "collectionName": "A different release"}]},
        ]
        mock_score_func.return_value = 85.0

        records = await fetch_and_score(client, artist, album, ArtistContext())

        assert [call.kwargs["params"].get("term") for call in mock_api_request_func.await_args_list] == [
            f"{artist} {album}",
            f"{artist} {album}",
            artist,
            "Pianoboy",
            None,
        ]
        assert [(record["artist"], record["title"]) for record in records] == [("Pianoboy", album)]
        assert len(first_artists) == int(namesake_id is not None)
        assert mock_api_request_func.await_args_list[-1].kwargs["params"]["id"] == (f"{namesake_id},337476584" if namesake_id else "337476584")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("catalog_title", "catalog_alias"),
        [("Home - EP", False), ("Home - EP", True), ("Home - Single", False), (None, False)],
        ids=["confirmed", "confirmed-alias", "different-kind", "no-original-id"],
    )
    async def test_alternate_search_failure_keeps_confirmed_releases(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        catalog_title: str | None,
        *,
        catalog_alias: bool,
    ) -> None:
        """A failed transliteration can leave a verified release or an incomplete search, but cannot produce a cache miss."""
        name = "Piano\u0431\u043e\u0439"
        artist = {"artistId": 337476584, "artistName": name}
        error = ApiRequestError("itunes", client.base_url, "HTTP 503", status=503)
        answers: list[dict[str, Any] | ApiRequestError] = [
            {"results": []},
            {"results": []},
            {"results": [artist] if catalog_title else []},
            error,
        ]
        if catalog_title:
            collection = {**artist, "wrapperType": "collection", "collectionName": catalog_title, "releaseDate": "2020"}
            answers.append({"results": [{**collection, "artistName": "Pianoboy"} if catalog_alias else collection]})
        mock_api_request_func.side_effect = answers
        mock_score_func.side_effect = lambda *, release, **_options: 85.0 if release["artist"] == name else 0.0

        if catalog_title == "Home - EP":
            records = await fetch_and_score(client, name, "Home - EP", ArtistContext())
            assert [record["year"] for record in records] == ["2020"]
        else:
            with pytest.raises(ApiRequestError) as failure:
                await client.fetch_release_records(name, "Home - EP")
            assert failure.value.status == 503
            assert (failure.value.__cause__ if catalog_title else failure.value) is error
        assert mock_api_request_func.await_count == len(answers)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_exact_credit", [False, True], ids=["unverified-namesake", "unrelated-split"])
    async def test_lookup_requires_both_a_catalog_alias_and_the_full_title(
        self, client: AppleMusicClient, mock_api_request_func: AsyncMock, mock_score_func: MagicMock, has_exact_credit: bool
    ) -> None:
        """Neither an unverified same-title name nor a different split release can confirm an alias."""
        artist = {"artistId": 1, "artistName": "Go_\N{CYRILLIC CAPITAL LETTER A}"}
        titled = {**artist, "wrapperType": "collection", "collectionName": "Home / Other" if has_exact_credit else "Home", "releaseDate": "2020"}
        another_credit = {**titled, "artistName": "Go_A", "collectionName": "A different release"}
        mock_api_request_func.side_effect = [
            {"results": []},
            {"results": [artist]},
            {"results": [titled, another_credit] if has_exact_credit else [titled]},
        ]

        assert await fetch_and_score(client, "Go_A", "Home", ArtistContext()) == []
        mock_score_func.assert_not_called()

    @pytest.mark.asyncio
    async def test_album_search_cannot_confirm_a_transliterated_artist_without_their_id(
        self, client: AppleMusicClient, mock_api_request_func: AsyncMock, mock_score_func: MagicMock
    ) -> None:
        """A name match in the general search still needs the artist lookup's ID evidence."""
        result = {
            "wrapperType": "collection",
            "artistName": "Go_\N{CYRILLIC CAPITAL LETTER A}",
            "collectionName": "Home - EP",
            "releaseDate": "2020-01-01T00:00:00Z",
        }
        mock_api_request_func.side_effect = [{"results": [result]}, {"results": []}]
        mock_score_func.return_value = 85.0

        assert await fetch_and_score(client, "Go_A", "Home - EP", ArtistContext()) == []
        mock_score_func.assert_not_called()

    @pytest.mark.asyncio
    async def test_lookup_fallback_no_artist_found(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns empty when search and artist lookup both fail."""
        mock_api_request_func.side_effect = [
            {"results": []},  # Search: no results
            {"results": []},  # Artist search: no matching artist
        ]

        result = await fetch_and_score(client, "unknown artist", "unknown album", artist_context=ArtistContext())

        assert mock_api_request_func.call_count == 2
        assert result == []

    @pytest.mark.asyncio
    async def test_fallback_when_api_returns_none(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """An HTTP 404 from the album search still allows the artist lookup fallback."""
        album_result = {
            "wrapperType": "collection",
            "artistId": 54619,
            "artistName": "Tool",
            "collectionName": "Lateralus",
            "releaseDate": "2001-05-15T07:00:00Z",
        }
        mock_api_request_func.side_effect = [
            None,  # Primary search: HTTP 404
            {"results": [{"artistId": 54619, "artistName": "Tool"}]},  # Artist search
            {"results": [{"wrapperType": "artist"}, album_result]},  # Lookup: albums
        ]
        mock_score_func.return_value = 90.0

        result = await fetch_and_score(client, "tool", "lateralus", artist_context=ArtistContext())

        # Should have made 3 API calls: primary search (None) + artist search + lookup
        assert mock_api_request_func.call_count == 3
        # Should return the album from fallback lookup
        assert len(result) == 1
        assert result[0]["title"] == "Lateralus"
        assert result[0]["year"] == "2001"

    @pytest.mark.asyncio
    async def test_handles_api_error(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """A broken request fails the lookup instead of reading as "nothing found"."""
        mock_api_request_func.side_effect = OSError("Connection error")

        with pytest.raises(OSError, match="Connection error"):
            await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

    @pytest.mark.asyncio
    async def test_skips_results_without_year(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test skips results without valid release year."""
        result_without_year = {
            "artistName": "Pink Floyd",
            "collectionName": "The Dark Side",
            "releaseDate": "",
        }
        mock_api_request_func.return_value = {"results": [result_without_year]}

        result = await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

        assert result == []
        mock_score_func.assert_not_called()

    @pytest.mark.asyncio
    async def test_processes_multiple_results(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Test processes multiple results."""
        results = [
            {
                "artistName": "Pink Floyd",
                "collectionName": "The Dark Side of the Moon",
                "releaseDate": "1973-03-01T12:00:00Z",
            },
            {
                "artistName": "Pink Floyd",
                "collectionName": "Wish You Were Here",
                "releaseDate": "1975-09-12T12:00:00Z",
            },
        ]
        mock_api_request_func.return_value = {"results": results}
        mock_score_func.return_value = 85.0

        result = await fetch_and_score(client, "pink floyd", "albums", artist_context=ArtistContext())

        assert len(result) == 2


class TestProcessItunesResult:
    """Tests for turning one iTunes result into a scored release."""

    @staticmethod
    def score_one(
        client: AppleMusicClient,
        result: dict[str, Any],
        artist_norm: str,
        album_norm: str,
        artist_context: ArtistContext,
    ) -> ScoredRelease | None:
        """Build one record from an iTunes result and score it, the way a lookup does."""
        record = client._build_release_record(result)
        if record is None:
            return None
        scored = client.score_records([record], artist_norm, album_norm, artist_context)
        return scored[0] if scored else None

    def test_process_valid_result(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """Test processing a valid iTunes result."""
        mock_score_func.return_value = 90.0

        result = TestProcessItunesResult.score_one(
            client,
            sample_itunes_result,
            "pink floyd",
            "dark side",
            artist_context=ArtistContext(),
        )

        assert result is not None
        assert result["title"] == "The Dark Side of the Moon"
        assert result["artist"] == "Pink Floyd"
        assert result["year"] == "1973"
        assert result["score"] == 90.0
        assert result["format"] == "Digital"
        assert result["status"] == "official"

    def test_returns_none_for_missing_artist(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when artist is missing."""
        result_data = {
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_returns_none_for_missing_collection(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when collection name is missing."""
        result_data = {
            "artistName": "Artist",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_returns_none_for_empty_artist(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when artist is empty string."""
        result_data = {
            "artistName": "",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_returns_none_for_invalid_year(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when year is invalid."""
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "invalid-date",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_returns_none_for_short_year(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when year has wrong length."""
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "20-01-01T00:00:00Z",  # Year too short
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_handles_scoring_error(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """A scoring error fails the lookup instead of dropping the release."""
        mock_score_func.side_effect = ValueError("Scoring error")
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        with pytest.raises(ValueError, match="Scoring error"):
            TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

    def test_includes_optional_fields(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """Test includes optional fields when present."""
        mock_score_func.return_value = 85.0

        result = TestProcessItunesResult.score_one(
            client,
            sample_itunes_result,
            "pink floyd",
            "dark side",
            artist_context=ArtistContext(),
        )

        assert result is not None
        assert result["label"] == "℗ 1973 Pink Floyd Records"
        assert result["album_type"] == "Album"

    def test_handles_missing_optional_fields(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test handles missing optional fields."""
        mock_score_func.return_value = 80.0
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is not None


class TestReissueDetectionEdgeCases:
    """Tests for reissue detection with edge-case year values."""


class TestScoredReleaseStructure:
    """Tests for ScoredRelease structure returned by the client."""

    @pytest.mark.asyncio
    async def test_releases_are_scored_with_the_search_artist_context(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """The artist's region and period reach the scorer for iTunes releases, as they do for the other providers."""
        mock_api_request_func.return_value = {"results": [sample_itunes_result]}
        mock_score_func.return_value = 85.0
        artist_context = ArtistContext(region="gb", period={"start_year": 1965, "end_year": 2014})

        await fetch_and_score(client, "pink floyd", "dark side", artist_context)

        assert mock_score_func.call_count == 2
        assert mock_score_func.call_args.kwargs["artist_context"] is artist_context

    @pytest.mark.asyncio
    async def test_storefront_is_not_the_release_country(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """The searched storefront says nothing about where a release came from, so no country reaches the scorer."""
        mock_api_request_func.return_value = {"results": [sample_itunes_result]}
        mock_score_func.return_value = 85.0

        results = await fetch_and_score(client, "pink floyd", "dark side", ArtistContext(region="us"))

        assert mock_score_func.call_args.kwargs["release"]["country"] is None
        assert results[0]["country"] is None

    @pytest.mark.asyncio
    async def test_scored_release_has_all_required_fields(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
        sample_itunes_result: dict[str, Any],
    ) -> None:
        """Test ScoredRelease has all required fields."""
        mock_api_request_func.return_value = {"results": [sample_itunes_result]}
        mock_score_func.return_value = 85.0

        results = await fetch_and_score(client, "pink floyd", "dark side", artist_context=ArtistContext())

        assert len(results) == 1
        release = results[0]

        # Check all required fields exist
        assert "title" in release
        assert "year" in release
        assert "score" in release
        assert "artist" in release
        assert "source" in release
        assert "album_type" in release
        assert "country" in release
        assert "status" in release
        assert "format" in release
        assert "label" in release


class TestEdgeCases:
    """Tests for edge cases."""

    def test_strips_whitespace_from_names(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test whitespace is stripped from artist and collection names."""
        mock_score_func.return_value = 80.0
        result_data = {
            "artistName": "  Artist  ",
            "collectionName": "  Album  ",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is not None
        assert result["artist"] == "Artist"
        assert result["title"] == "Album"

    def test_handles_whitespace_only_artist(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None for whitespace-only artist."""
        result_data = {
            "artistName": "   ",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    @pytest.mark.asyncio
    async def test_handles_empty_search_terms(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test handles empty search terms."""
        mock_api_request_func.return_value = {"results": []}

        result = await fetch_and_score(client, "", "", artist_context=ArtistContext())

        # Should make request with just space-stripped term
        assert result == []

    @pytest.mark.asyncio
    async def test_handles_runtime_error(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """A RuntimeError fails the lookup."""
        mock_api_request_func.side_effect = RuntimeError("Runtime error")

        with pytest.raises(RuntimeError, match="Runtime error"):
            await fetch_and_score(client, "artist", "album", artist_context=ArtistContext())

    @pytest.mark.asyncio
    async def test_handles_value_error(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """A ValueError fails the lookup."""
        mock_api_request_func.side_effect = ValueError("Value error")

        with pytest.raises(ValueError, match="Value error"):
            await fetch_and_score(client, "artist", "album", artist_context=ArtistContext())


class TestGetArtistStartYear:
    """Tests for get_artist_start_year method."""

    @pytest.mark.asyncio
    async def test_returns_earliest_year(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns earliest release year for artist."""
        mock_api_request_func.return_value = {
            "results": [
                {"artistName": "Metallica", "releaseDate": "1991-08-12T00:00:00Z"},
                {"artistName": "Metallica", "releaseDate": "1983-07-25T00:00:00Z"},
                {"artistName": "Metallica", "releaseDate": "1986-03-03T00:00:00Z"},
            ]
        }

        result = await client.get_artist_start_year("metallica")

        assert result == 1983

    @pytest.mark.asyncio
    async def test_returns_none_when_no_results(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns None when no albums found."""
        mock_api_request_func.return_value = {"results": []}

        result = await client.get_artist_start_year("unknown artist")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_api_fails(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns None when API request fails."""
        mock_api_request_func.return_value = None

        result = await client.get_artist_start_year("metallica")

        assert result is None

    @pytest.mark.asyncio
    async def test_filters_by_artist_name(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test filters results by matching artist name."""
        mock_api_request_func.return_value = {
            "results": [
                {"artistName": "Metallica", "releaseDate": "1991-08-12T00:00:00Z"},
                {"artistName": "Other Artist", "releaseDate": "1970-01-01T00:00:00Z"},
                {"artistName": "Metallica Tribute", "releaseDate": "2000-01-01T00:00:00Z"},
            ]
        }

        result = await client.get_artist_start_year("metallica")

        # Should only consider "Metallica" and "Metallica Tribute" (contains metallica)
        assert result == 1991  # Earliest from matching artists

    @pytest.mark.asyncio
    async def test_skips_invalid_release_dates(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test skips results with invalid release dates."""
        mock_api_request_func.return_value = {
            "results": [
                {"artistName": "Metallica", "releaseDate": ""},
                {"artistName": "Metallica", "releaseDate": "invalid"},
                {"artistName": "Metallica", "releaseDate": "1991-08-12T00:00:00Z"},
            ]
        }

        result = await client.get_artist_start_year("metallica")

        assert result == 1991

    @pytest.mark.asyncio
    async def test_returns_none_when_all_dates_invalid(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test returns None when all release dates are invalid."""
        mock_api_request_func.return_value = {
            "results": [
                {"artistName": "Metallica", "releaseDate": ""},
                {"artistName": "Metallica", "releaseDate": "not-a-date"},
            ]
        }

        result = await client.get_artist_start_year("metallica")

        assert result is None

    @pytest.mark.asyncio
    async def test_handles_api_error(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test handles API errors gracefully."""
        mock_api_request_func.side_effect = OSError("Connection error")

        result = await client.get_artist_start_year("metallica")

        assert result is None

    @pytest.mark.asyncio
    async def test_case_insensitive_artist_matching(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test artist name matching is case insensitive."""
        mock_api_request_func.return_value = {
            "results": [
                {"artistName": "METALLICA", "releaseDate": "1983-07-25T00:00:00Z"},
                {"artistName": "metallica", "releaseDate": "1991-08-12T00:00:00Z"},
            ]
        }

        result = await client.get_artist_start_year("Metallica")

        assert result == 1983

    @pytest.mark.asyncio
    async def test_makes_correct_api_call(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
    ) -> None:
        """Test makes correct API call with parameters."""
        mock_api_request_func.return_value = {"results": []}

        await client.get_artist_start_year("metallica")

        mock_api_request_func.assert_called_once()
        call_kwargs = mock_api_request_func.call_args[1]
        assert call_kwargs["params"]["term"] == "metallica"
        assert call_kwargs["params"]["entity"] == "album"
        assert call_kwargs["params"]["limit"] == "200"


class TestScoreFiltering:
    """Tests for score filtering - releases with score <= 0 should be filtered out.

    This was a bug fix: AppleMusicClient was returning releases with score=0,
    unlike MusicBrainz, Discogs, and Last.fm which all filter score <= 0.
    This caused albums with only iTunes results (score=0) to appear with 0% confidence.
    """

    def test_filters_out_zero_score(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test that releases with score=0 are filtered out."""
        mock_score_func.return_value = 0.0
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_filters_out_negative_score(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test that releases with negative score are filtered out."""
        mock_score_func.return_value = -5.0
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is None

    def test_allows_positive_score(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test that releases with positive score are returned."""
        mock_score_func.return_value = 50.0
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is not None
        assert result["score"] == 50.0

    def test_allows_small_positive_score(
        self,
        client: AppleMusicClient,
        mock_score_func: MagicMock,
    ) -> None:
        """Test that even very small positive scores are allowed."""
        mock_score_func.return_value = 0.01
        result_data = {
            "artistName": "Artist",
            "collectionName": "Album",
            "releaseDate": "2020-01-01T00:00:00Z",
        }

        result = TestProcessItunesResult.score_one(client, result_data, "artist", "album", artist_context=ArtistContext())

        assert result is not None
        assert result["score"] == 0.01

    @pytest.mark.asyncio
    async def test_filters_zero_scores(
        self,
        client: AppleMusicClient,
        mock_api_request_func: AsyncMock,
        mock_score_func: MagicMock,
    ) -> None:
        """Zero-score results are filtered out."""
        # Two results: one with score 50, one with score 0
        results = [
            {
                "artistName": "Good Artist",
                "collectionName": "Good Album",
                "releaseDate": "2020-01-01T00:00:00Z",
            },
            {
                "artistName": "Bad Match",
                "collectionName": "Wrong Album",
                "releaseDate": "2020-01-01T00:00:00Z",
            },
        ]
        mock_api_request_func.return_value = {"results": results}

        mock_score_func.side_effect = lambda *, release, **_options: 50.0 if release["title"] == "Good Album" else 0.0

        result = await fetch_and_score(client, "good artist", "good album", artist_context=ArtistContext())

        # Only the first result should be returned
        assert len(result) == 1
        assert result[0]["title"] == "Good Album"
        assert result[0]["score"] == 50.0


class TestExtractYearFromResult:
    """Tests for _extract_year_from_result helper method."""

    def test_extracts_valid_year(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test extracts year from valid result."""
        result = {"artistName": "Metallica", "releaseDate": "1991-08-12T00:00:00Z"}

        year = client._extract_year_from_result(result, "metallica")

        assert year == 1991

    def test_returns_none_for_non_matching_artist(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when artist doesn't match."""
        result = {"artistName": "Iron Maiden", "releaseDate": "1980-04-14T00:00:00Z"}

        year = client._extract_year_from_result(result, "metallica")

        assert year is None

    def test_returns_none_for_empty_release_date(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when release date is empty."""
        result = {"artistName": "Metallica", "releaseDate": ""}

        year = client._extract_year_from_result(result, "metallica")

        assert year is None

    def test_returns_none_for_invalid_year_format(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test returns None when year format is invalid."""
        result = {"artistName": "Metallica", "releaseDate": "91-08-12T00:00:00Z"}

        year = client._extract_year_from_result(result, "metallica")

        assert year is None

    def test_handles_partial_artist_match(
        self,
        client: AppleMusicClient,
    ) -> None:
        """Test handles partial artist name matches."""
        result = {"artistName": "Metallica & Friends", "releaseDate": "2000-01-01T00:00:00Z"}

        year = client._extract_year_from_result(result, "metallica")

        assert year == 2000


class TestUnreadableResults:
    """A result iTunes sends in an unexpected shape is skipped, and the other results still become records."""

    def test_unreadable_result_is_skipped_with_a_warning(self, client: AppleMusicClient, sample_itunes_result: dict[str, Any]) -> None:
        """A result whose artist name is not text is skipped and named in the error log."""
        mock_error_logger = MagicMock(spec=logging.Logger)
        client.error_logger = mock_error_logger

        records = client._build_release_records([{**sample_itunes_result, "artistName": 123}, sample_itunes_result], "pink floyd dark side")

        assert [record["title"] for record in records] == [sample_itunes_result["collectionName"]]
        mock_error_logger.warning.assert_called_once()
        assert "Skipping unreadable result" in mock_error_logger.warning.call_args[0][0]


class TestRequestFailurePropagation:
    """A failed request fails the Apple Music lookup."""

    @pytest.mark.asyncio
    async def test_failed_search_fails_the_lookup(self, client: AppleMusicClient, mock_api_request_func: AsyncMock) -> None:
        """A search that failed must fail the lookup, not read as "nothing found"."""
        mock_api_request_func.side_effect = ApiRequestError("itunes", "https://itunes/search", "failed")

        with pytest.raises(ApiRequestError):
            await fetch_and_score(client, "artist", "album", artist_context=ArtistContext())


class TestSharedRecordShape:
    """iTunes records carry the same release fields as the MusicBrainz and Discogs records."""

    @pytest.mark.parametrize("cached_genre", ["Rock", "", None], ids=["genre", "empty-genre", "missing-genre"])
    @pytest.mark.asyncio
    async def test_records_have_the_shared_release_fields(
        self, sample_itunes_result: dict[str, Any], cached_genre: str | None, tmp_path: Path
    ) -> None:
        """Preserve collection identity and a populated, empty, or absent genre in the cache."""
        sample_itunes_result["collectionId"] = 1065973699
        if not cached_genre:
            sample_itunes_result.pop("primaryGenreName")
        client = AppleMusicClient(
            console_logger=logging.getLogger("test.itunes.console"),
            error_logger=logging.getLogger("test.itunes.error"),
            make_api_request_func=AsyncMock(return_value={"results": [sample_itunes_result]}),
            score_release_func=MagicMock(return_value=50),
            analytics=MockAnalytics(),
        )

        [record] = await client.fetch_release_records("pink floyd", "the dark side of the moon")

        assert (record["label"], record["source"], record["genre"]) == ("℗ 1973 Pink Floyd Records", "itunes", cached_genre or "")
        assert record.get("catalog_release_id") == "1065973699"
        if cached_genre is None:
            record.pop("genre")

        config = create_test_app_config(logs_base_dir=str(tmp_path))
        cache = ApiCacheService(config)
        await cache.set_cached_result("pink floyd", "the dark side of the moon", source="itunes", records=[record])
        await cache.save_to_disk()

        reloaded_cache = ApiCacheService(config)
        await reloaded_cache.initialize()
        result = await reloaded_cache.get_cached_result("pink floyd", "the dark side of the moon", "itunes")
        assert result is not None
        assert result.api_response == {"records": [record]}


class TestRecordsAndScoring:
    """iTunes fetches release records without the artist context or the clock, and scores them with both."""

    def test_scores_cached_record_without_genre(self, client: AppleMusicClient) -> None:
        """Scoring accepts a valid cached record with no genre and preserves the fields it carries."""
        client.score_release_func = ReleaseScorer().score_original_release
        record: ReleaseRecord = {
            "title": "The Dark Side of the Moon",
            "year": "1973",
            "artist": "Pink Floyd",
            "album_type": "Album",
            "country": None,
            "status": "Official",
            "format": "Digital Media",
            "label": None,
            "source": "itunes",
            "releasegroup_first_date": "1973-03-01",
        }

        original_record = record.copy()
        [scored] = client.score_records([record], "pink floyd", "the dark side of the moon", ArtistContext())

        assert scored["score"] > 0
        assert scored == {**original_record, "score": scored["score"]}
        assert record == original_record

    @staticmethod
    def create_client(score_release: MagicMock, response: dict[str, Any]) -> tuple[AppleMusicClient, AsyncMock]:
        """Create a client answering one search."""
        request = AsyncMock(return_value=response)
        client = AppleMusicClient(
            console_logger=logging.getLogger("test.itunes.console"),
            error_logger=logging.getLogger("test.itunes.error"),
            make_api_request_func=request,
            score_release_func=score_release,
            analytics=MagicMock(),
        )
        return client, request

    @pytest.mark.asyncio
    async def test_records_score_with_each_context_without_a_new_request(self, sample_itunes_result: dict[str, Any]) -> None:
        """One fetch serves any artist context: scoring asks iTunes nothing and still follows the context."""

        def score_release(release: dict[str, Any], artist_norm: str, album_norm: str, artist_context: ArtistContext, source: str) -> int:
            """Score higher when the artist region is known."""
            del release, artist_norm, album_norm, source
            return 80 if artist_context.region else 60

        client, request = self.create_client(MagicMock(side_effect=score_release), {"results": [sample_itunes_result]})

        records = await client.fetch_release_records("pink floyd", "the dark side of the moon")
        requests_made = request.await_count
        with_region = client.score_records(records, "pink floyd", "the dark side of the moon", ArtistContext(region="gb"))
        without_region = client.score_records(records, "pink floyd", "the dark side of the moon", ArtistContext())

        assert request.await_count == requests_made
        assert [release["score"] for release in with_region] == [80]
        assert [release["score"] for release in without_region] == [60]

    @pytest.mark.asyncio
    async def test_a_recent_release_is_not_marked_as_a_reissue(self, sample_itunes_result: dict[str, Any]) -> None:
        """A new album on iTunes is not a reissue just because it is recent; the scorer judges reissues by title."""
        score_release = MagicMock(return_value=50)
        this_year = datetime.now(UTC).year
        client, _ = self.create_client(score_release, {"results": [{**sample_itunes_result, "releaseDate": f"{this_year}-01-01T00:00:00Z"}]})
        records = await client.fetch_release_records("pink floyd", "the dark side of the moon")

        client.score_records(records, "pink floyd", "the dark side of the moon", ArtistContext())

        assert "is_reissue" not in score_release.call_args.kwargs["release"]

    @pytest.mark.asyncio
    async def test_broken_fetch_propagates(self) -> None:
        """An error while fetching is a failed provider, not an album iTunes does not know."""
        client, _ = self.create_client(MagicMock(return_value=50), {})
        client.make_api_request_func = AsyncMock(side_effect=ValueError("bad payload"))

        with pytest.raises(ValueError, match="bad payload"):
            await client.fetch_release_records("artist", "album")


class TestMalformedAnswers:
    """iTunes answers an empty search with an empty list, so a body without the list is a failure, not "nothing found"."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [{}, {"resultCount": 0}])
    async def test_search_without_results_fails(self, client: AppleMusicClient, mock_api_request_func: AsyncMock, body: dict[str, Any]) -> None:
        """A search body missing "results" fails the lookup instead of being cached as empty."""
        mock_api_request_func.return_value = body

        with pytest.raises(ApiRequestError):
            await client.fetch_release_records("artist", "album")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [{}, {"resultCount": 0}])
    async def test_lookup_fallback_requires_results(self, client: AppleMusicClient, mock_api_request_func: AsyncMock, body: dict[str, Any]) -> None:
        """The artist search and the album lookup of the fallback reject an answer without a results list."""
        mock_api_request_func.return_value = body

        with pytest.raises(ApiRequestError):
            await client._find_artist_ids("artist")
        with pytest.raises(ApiRequestError):
            await client._lookup_artist_albums([1])


class TestParityWithOtherProviders:
    """iTunes behaves like the MusicBrainz and Discogs clients where they overlap."""

    @pytest.mark.asyncio
    async def test_release_search_is_tracked(self, console_logger: logging.Logger, error_logger: logging.Logger) -> None:
        analytics = MockAnalytics()
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=AsyncMock(return_value={"resultCount": 0, "results": []}),
            score_release_func=MagicMock(return_value=0.0),
            analytics=analytics,
        )

        with patch.object(Analytics, "execute_async_wrapped_call", autospec=True, side_effect=Analytics.execute_async_wrapped_call) as tracked:
            await client.fetch_release_records("pink floyd", "animals")

        assert tracked.call_args.args[2] == "itunes_release_search"

    @pytest.mark.asyncio
    async def test_artist_start_year_lookup_is_tracked(self, console_logger: logging.Logger, error_logger: logging.Logger) -> None:
        analytics = MockAnalytics()
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=AsyncMock(return_value={"resultCount": 0, "results": []}),
            score_release_func=MagicMock(return_value=0.0),
            analytics=analytics,
        )

        with patch.object(Analytics, "execute_async_wrapped_call", autospec=True, side_effect=Analytics.execute_async_wrapped_call) as tracked:
            await client.get_artist_start_year("pink floyd")

        assert tracked.call_args.args[2] == "itunes_artist_period"

    def test_a_year_before_1900_is_not_a_release_year(self, client: AppleMusicClient, sample_itunes_result: dict[str, Any]) -> None:
        sample_itunes_result["releaseDate"] = "1850-01-01T00:00:00Z"

        assert client._build_release_record(sample_itunes_result) is None


class TestArtistIdMatch:
    """The artist lookup matches the search name whatever its case, as the library spells it."""

    @pytest.mark.asyncio
    async def test_mixed_case_artist_is_found(self, console_logger: logging.Logger, error_logger: logging.Logger) -> None:
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=AsyncMock(return_value={"results": [{"artistName": "Pink Floyd", "artistId": 487143}]}),
            score_release_func=MagicMock(return_value=0.0),
            analytics=MagicMock(),
        )

        assert await client._find_artist_ids("Pink Floyd") == ({487143: "Pink Floyd"}, None)

    @pytest.mark.asyncio
    async def test_ampersand_artist_is_found(self, console_logger: logging.Logger, error_logger: logging.Logger) -> None:
        """The search name spells "&" as "and"; iTunes keeps the "&"."""
        client = AppleMusicClient(
            console_logger=console_logger,
            error_logger=error_logger,
            make_api_request_func=AsyncMock(return_value={"results": [{"artistName": "Earth, Wind & Fire", "artistId": 1}]}),
            score_release_func=MagicMock(return_value=0.0),
            analytics=MagicMock(),
        )

        assert await client._find_artist_ids("Earth, Wind and Fire") == ({1: "Earth, Wind & Fire"}, None)

    def test_start_year_counts_an_ampersand_artist(self, client: AppleMusicClient) -> None:
        results = [{"artistName": "Earth, Wind & Fire", "releaseDate": "1971-01-01T08:00:00Z"}]

        assert client._extract_release_years(results, "Earth, Wind and Fire") == [1971]

    @pytest.mark.parametrize(("artist_name", "target"), [("!!!", "Metallica"), ("Metallica", "!!!")], ids=["letterless-result", "letterless-target"])
    def test_start_year_ignores_letterless_names(self, client: AppleMusicClient, artist_name: str, target: str) -> None:
        """An empty normalized name is a substring of every name, so it must not count as a match."""
        results = [{"artistName": artist_name, "releaseDate": "1990-01-01T08:00:00Z"}]

        assert client._extract_release_years(results, target) == []
