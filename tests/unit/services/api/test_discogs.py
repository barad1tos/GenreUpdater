"""Enhanced Discogs API client tests with Allure reporting."""

from __future__ import annotations

from tests.factories import fetch_and_score, release_record

import time
import inspect
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlparse

import pytest

from services.api.discogs import DiscogsClient, DiscogsRelease
from services.api.request_executor import ApiRequestError
from services.api.year_scoring import ArtistContext, ReleaseScorer
from tests.mocks.csv_mock import MockAnalytics, MockLogger


@pytest.mark.parametrize(
    "defect",
    [
        "",
        "different_release",
        "ambiguous",
        "paginated",
        "master",
        "unrelated_search_title",
        "wrong_search_artist",
        "invalid_release_id",
        "wrong_edition",
        "wrong_kind",
        "wrong_credit",
        "missing_credit",
        "missing_tracklist",
        "incomplete",
        "incomplete_index",
        "undated_current_release",
        "conflicting_release_year",
        "numbered_credit",
        "inverted_credit",
        "numbered_namesakes",
    ],
)
async def test_pending_catalog_release_uses_concrete_discogs_id_and_tracklist(defect: str) -> None:
    """Both names must find one concrete release with the full credited track list."""
    credit_variants = {
        "numbered_credit": ("Artist", "Artist (2)"),
        "inverted_credit": ("The Beatles", "Beatles, The"),
        "numbered_namesakes": ("Artist", "Artist (2)"),
    }
    artist, catalog_artist = credit_variants.get(defect, ("Small Depo & DK Energetyk", "Small Depo & DK Energetyk"))
    single_query = not defect or defect in credit_variants
    titles = "Друже", "Друже - EP" if single_query else "Друже! - EP"
    search = TestDiscogsClientAllure.create_mock_discogs_response(catalog_artist, titles[0])
    other = TestDiscogsClientAllure.create_mock_discogs_response(catalog_artist, titles[0])
    hit = other["results"][0]
    artist_credits = [{"name": "Small Depo", "join": "&"}, {"name": "DK Energetyk", "join": None}]
    if defect in credit_variants:
        artist_credits = [{"name": catalog_artist, "join": None}]
    tracklist = [
        {"type_": "heading", "title": "Side A"},
        {"type_": "track", "position": "A1", "title": "Хто ти", "duration": "3:04"},
        {"type_": "track", "position": "A2", "title": "Друг", "duration": "3:64"},
    ]
    detail = {
        "id": hit["id"],
        "title": titles[0],
        "year": 2026 if defect == "undated_current_release" else 2021 if defect == "conflicting_release_year" else 2020,
        "released": "2026-06-00" if defect == "undated_current_release" else "2020-01-00",
        "artists": None if defect == "missing_credit" else artist_credits,
        "formats": [{"name": "File", "descriptions": ["Single" if defect == "wrong_kind" else "EP"]}],
        "tracklist": (
            None
            if defect == "missing_tracklist"
            else [tracklist[0], {"type_": "index", "title": "Medley", "sub_tracks": [] if defect == "incomplete_index" else tracklist[1:]}]
        ),
    }
    if defect == "different_release":
        hit["id"] = 456789
    elif defect == "ambiguous":
        other["results"].append({**hit, "id": 456789})
    elif defect == "numbered_namesakes":
        search["results"].append({**hit, "id": 456789, "title": "Artist (3) - Друже"})
        search["pagination"]["items"] = 2
    elif defect == "paginated":
        other["pagination"]["pages"] = 2
    elif defect == "master":
        hit["type"] = "master"
    elif defect == "unrelated_search_title":
        hit["title"] = f"{artist} - Another Release"
    elif defect == "wrong_search_artist":
        hit["title"] = "Other Artist - Друже"
    elif defect == "invalid_release_id":
        hit["id"] = "bad-id"
    elif defect == "wrong_edition":
        detail["title"] = "Друже (Deluxe Edition)"
    elif defect == "wrong_credit":
        artist_credits.pop()
    elif defect == "incomplete":
        tracklist[-1]["title"] = ""
    request = AsyncMock(side_effect=[search, detail] if single_query else [search, other, detail])
    client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=request)

    with patch("services.api.discogs.datetime") as clock:
        clock.now.return_value = datetime(2026, 6, 15, tzinfo=UTC)
        evidence = await client.get_catalog_release(artist, titles)

    if defect not in {"", "numbered_credit", "inverted_credit"}:
        assert evidence is None
    else:
        assert evidence is not None
        assert (evidence.provider, evidence.release_id, evidence.year, evidence.track_names) == ("discogs", "123456", "2020", ("Хто ти", "Друг"))
        assert [(track.name, track.duration_ms) for track in evidence.tracklist] == [("Хто ти", 184_000), ("Друг", None)]
        assert request.await_args_list[-1].args[1].endswith("/releases/123456")
        assert [call.kwargs["params"].get("release_title") for call in request.await_args_list] == ["Друже", None]
    if defect == "numbered_namesakes":
        assert request.await_count == 1
    if defect in {"different_release", "ambiguous", "paginated", "master", "unrelated_search_title", "wrong_search_artist", "invalid_release_id"}:
        assert request.await_count == 2


@pytest.mark.parametrize("detail_id", [123456, 654321])
async def test_read_scored_discogs_release_tracklist(detail_id: int) -> None:
    """Use the exact Discogs release ID, never the master ID."""
    request = AsyncMock(return_value={"id": detail_id, "tracklist": [{"type_": "track", "title": "Original", "duration": "02:14"}]})
    client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=request)
    release = release_record(source="discogs", catalog_release_id="123456")

    tracks = await client.get_release_tracklist(release)

    request.assert_awaited_once_with("discogs", "https://api.discogs.com/releases/123456", params={})
    if detail_id == 123456:
        assert tracks is not None
        assert [(track.name, track.duration_ms) for track in tracks] == [("Original", 134_000)]
    else:
        assert tracks is None
    assert await client.get_release_tracklist(release_record(source="discogs", catalog_release_id="../masters/123456")) is None
    assert request.await_count == 1


class TestDiscogsClientAllure:
    """Enhanced tests for DiscogsClient with Allure reporting."""

    @staticmethod
    def create_discogs_client(
        mock_api_request: AsyncMock | None = None,
        mock_score_release: MagicMock | None = None,
    ) -> DiscogsClient:
        """Create a DiscogsClient instance for testing."""
        if mock_api_request is None:
            mock_api_request = AsyncMock(return_value={"results": []})

        if mock_score_release is None:
            mock_score_release = MagicMock(return_value=0.85)

        test_api_token = "test_token"  # noqa: S105
        return DiscogsClient(
            token=test_api_token,
            console_logger=MockLogger(),
            error_logger=MockLogger(),
            analytics=MockAnalytics(),
            make_api_request_func=mock_api_request,
            score_release_func=mock_score_release,
        )

    @staticmethod
    def create_mock_discogs_response(artist_name: str = "Test Artist", album_name: str = "Test Album") -> dict[str, Any]:
        """Create a mock Discogs search response."""
        return {
            "pagination": {"pages": 1, "page": 1, "per_page": 10, "items": 1, "urls": {}},
            "results": [
                {
                    "id": 123456,
                    "type": "release",
                    "title": f"{artist_name} - {album_name}",
                    "year": 2020,
                    "released": "2020-01-15",
                    "country": "US",
                    "genre": ["Rock", "Alternative Rock"],
                    "style": ["Indie Rock"],
                    "label": ["Test Records"],
                    "formats": [{"name": "CD", "qty": "1", "descriptions": ["Album"]}],
                    "thumb": "https://i.discogs.com/thumb.jpg",
                    "cover_image": "https://i.discogs.com/cover.jpg",
                    "resource_url": "https://api.discogs.com/releases/123456",
                    "uri": "/Test-Artist-Test-Album/release/123456",
                    "master_id": 654321,
                    "master_url": "https://api.discogs.com/masters/654321",
                }
            ],
        }

    @staticmethod
    def create_mock_release_details() -> dict[str, Any]:
        """Create a mock Discogs release details response."""
        return {
            "id": 123456,
            "title": "Test Artist - Test Album",
            "year": 2020,
            "released": "2020-01-15",
            "released_formatted": "15 Jan 2020",
            "country": "US",
            "genres": ["Rock", "Alternative Rock"],
            "styles": ["Indie Rock"],
            "labels": [
                {
                    "name": "Test Records",
                    "catno": "TR001",
                    "entity_type": "1",
                    "entity_type_name": "Label",
                    "id": 78910,
                    "resource_url": "https://api.discogs.com/labels/78910",
                }
            ],
            "formats": [{"name": "CD", "qty": "1", "descriptions": ["Album"], "text": ""}],
            "artists": [
                {
                    "name": "Test Artist",
                    "anv": "",
                    "join": "",
                    "role": "",
                    "tracks": "",
                    "id": 112233,
                    "resource_url": "https://api.discogs.com/artists/112233",
                }
            ],
        }

    @pytest.mark.asyncio
    async def test_search_release_success(self) -> None:
        """Test successful release search."""
        mock_response = TestDiscogsClientAllure.create_mock_discogs_response("The Beatles", "Abbey Road")
        mock_api_request = AsyncMock(return_value=mock_response)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "The Beatles", "Abbey Road", ArtistContext(region="US"))
        assert len(result) == 1

        # Verify first release
        release = result[0]
        assert release["title"] == "Abbey Road"  # Extracted album part only
        assert release["year"] == "2020"
        assert release["source"] == "discogs"
        assert release["catalog_release_id"] == "123456"
        assert "score" in release

        # Verify API was called
        mock_api_request.assert_called()

    @pytest.mark.asyncio
    async def test_search_release_not_found(self) -> None:
        """Test release not found scenario."""
        mock_response = {"results": [], "pagination": {"pages": 0, "items": 0}}
        mock_api_request = AsyncMock(return_value=mock_response)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "NonExistentArtist123", "NonExistentAlbum456", ArtistContext())
        assert result == []

    @pytest.mark.asyncio
    async def test_get_release_year(self) -> None:
        """Test release year retrieval."""
        mock_response = TestDiscogsClientAllure.create_mock_discogs_response()
        mock_response["results"][0]["year"] = 1969  # Set specific year
        mock_api_request = AsyncMock(return_value=mock_response)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        releases = await fetch_and_score(client, "test artist", "test album", ArtistContext())
        assert [release["year"] for release in releases] == ["1969"]

    @pytest.mark.asyncio
    async def test_authentication_handling(self) -> None:
        """Test authentication handling with fallback search strategies.

        The client now uses multiple search strategies:
        1. Primary: fielded search (artist= + release_title=)
        2. Fallback 1: generic query (q=artist album)
        3. Fallback 2: album-only search (release_title=)
        4. Fallback 3: resolve the artist by name or variation

        When results are empty, all strategies are tried.
        """
        mock_api_request = AsyncMock(return_value={"results": []})
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())

        expected_call_count = 4
        assert mock_api_request.call_count == expected_call_count

        # Check that proper Discogs API URL was used for all calls
        for call in mock_api_request.call_args_list:
            url = call[0][1]  # URL argument
            host = urlparse(url).hostname
            assert host is not None
            assert host == "api.discogs.com" or host.endswith(".discogs.com")

    @pytest.mark.asyncio
    async def test_api_quota_exceeded(self) -> None:
        """Test API quota exceeded handling."""
        # Mock API request that returns None (quota exceeded)
        mock_api_request = AsyncMock(return_value=None)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())
        # Client should handle quota exceeded gracefully
        assert result == []

    @pytest.mark.asyncio
    async def test_timeout_handling(self) -> None:
        """Test timeout handling."""
        # Mock API request that returns None (timeout)
        mock_api_request = AsyncMock(return_value=None)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())
        # Client should handle timeouts gracefully
        assert result == []

    @staticmethod
    def create_pressing(release_id: int, master_id: int | None) -> DiscogsRelease:
        """Create one 'Test Artist - Test Album' search result that scoring keeps."""
        return {
            "id": release_id,
            "title": "Test Artist - Test Album",
            "year": 2020,
            "type": "release",
            "formats": [],
            "genre": [],
            "style": [],
            "label": [],
            "resource_url": "",
            "uri": "",
            "master_id": master_id,
            "master_url": None,
        }

    @pytest.mark.asyncio
    async def test_release_outside_any_master_skips_master_fetch(self) -> None:
        """Discogs gives master_id 0 to a release outside any master, so no master is requested for it."""
        mock_api_request = AsyncMock(return_value=None)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        pressing = TestDiscogsClientAllure.create_pressing(1, master_id=0)

        records = await client._process_discogs_results([pressing], "test artist")

        assert len(records) == 1
        mock_api_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_primary_search_success_no_fallback(self) -> None:
        """Test that fallback is not called when primary search succeeds."""
        # Create response without master_id to avoid additional API calls
        mock_response = TestDiscogsClientAllure.create_mock_discogs_response()
        mock_response["results"][0]["master_id"] = None  # No master release lookup
        mock_response["results"][0]["master_url"] = None

        mock_api_request = AsyncMock(return_value=mock_response)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())

        # Primary search should succeed, no fallbacks needed
        assert len(result) > 0

        # Verify first call was the fielded search (primary)
        first_call = mock_api_request.call_args_list[0]
        params = first_call[1]["params"]
        assert "artist" in params
        assert "release_title" in params

    @pytest.mark.asyncio
    async def test_fallback_to_generic_search(self) -> None:
        """Test fallback to generic search when primary fails."""
        # Create response without master_id to simplify test
        mock_response = TestDiscogsClientAllure.create_mock_discogs_response()
        mock_response["results"][0]["master_id"] = None
        mock_response["results"][0]["master_url"] = None

        # First call (primary) returns empty, second call (fallback) returns results
        mock_api_request = AsyncMock(side_effect=[{"results": []}, mock_response])
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())

        # Should get results from fallback
        assert len(result) > 0

        # Verify first call was primary search, second was generic
        first_call = mock_api_request.call_args_list[0]
        assert "artist" in first_call[1]["params"]

        second_call = mock_api_request.call_args_list[1]
        params = second_call[1]["params"]
        assert "q" in params
        assert params["q"] == "Test Artist Test Album"

    @pytest.mark.asyncio
    async def test_fallback_to_album_only_search(self) -> None:
        """Test fallback to album-only search when both primary and generic fail."""
        # Create response without master_id to simplify test
        mock_response = TestDiscogsClientAllure.create_mock_discogs_response()
        mock_response["results"][0]["master_id"] = None
        mock_response["results"][0]["master_url"] = None

        # First two calls return empty, third returns results
        mock_api_request = AsyncMock(side_effect=[{"results": []}, {"results": []}, mock_response])
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        result = await fetch_and_score(client, "Test Artist", "Test Album", ArtistContext())

        # Should get results from album-only fallback
        assert len(result) > 0

        # Verify search strategy progression
        first_call = mock_api_request.call_args_list[0]
        assert "artist" in first_call[1]["params"]  # Primary

        second_call = mock_api_request.call_args_list[1]
        assert "q" in second_call[1]["params"]  # Fallback 1 (generic)

        third_call = mock_api_request.call_args_list[2]
        params = third_call[1]["params"]
        assert "release_title" in params
        assert "artist" not in params
        assert "q" not in params  # Fallback 2 (album-only)

    def test_artist_matching_the_prefix(self) -> None:
        """Test artist matching handles 'The' prefix variations."""
        from services.api.discogs import DiscogsClient

        # Test "The Beatles" vs "Beatles, The" normalization
        assert DiscogsClient._normalize_artist_for_matching("The Beatles") == "the beatles"
        assert DiscogsClient._normalize_artist_for_matching("Beatles, The") == "the beatles"

        # Test numbered suffix removal
        assert DiscogsClient._normalize_artist_for_matching("Artist (2)") == "artist"
        assert DiscogsClient._normalize_artist_for_matching("The Band (3)") == "the band"

    def test_artist_matching_empty_and_whitespace(self) -> None:
        """Test artist matching handles edge cases."""
        from services.api.discogs import DiscogsClient

        assert DiscogsClient._normalize_artist_for_matching("") == ""
        assert DiscogsClient._normalize_artist_for_matching("  Artist  ") == "artist"
        assert DiscogsClient._normalize_artist_for_matching("UPPERCASE") == "uppercase"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("artist", "album"),
        [
            ("Diary of Dreams", "The Anatomy of Silence"),
            ("Fallujah", "Dreamless"),
            ("Fear Factory", "Aggression Continuum"),
        ],
    )
    async def test_search_strategies_for_known_failures(self, artist: str, album: str) -> None:
        """Test that search strategies are applied for previously failing cases from issue #107."""
        mock_api_request = AsyncMock(return_value={"results": []})
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)
        await fetch_and_score(client, artist, album, ArtistContext())

        assert mock_api_request.call_count == 4

        # Verify search parameters for each strategy
        calls = mock_api_request.call_args_list

        # Call 1: Primary fielded search
        assert "artist" in calls[0][1]["params"]
        assert "release_title" in calls[0][1]["params"]

        # Call 2: Generic query
        assert "q" in calls[1][1]["params"]

        # Call 3: Album-only
        assert "release_title" in calls[2][1]["params"]
        assert "artist" not in calls[2][1]["params"]
        assert calls[3][1]["params"]["type"] == "artist"

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_fetch_release_details_error_propagates(self) -> None:
        """A broken detail fetch fails the lookup, so a record without its year is never cached."""
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=AsyncMock(side_effect=OSError("connection reset")))

        with pytest.raises(OSError, match="connection reset"):
            await client._fetch_discogs_release_details(99999)

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_fetch_master_release_year_error_propagates(self) -> None:
        """A broken master fetch fails the lookup, so a record without its master year is never cached."""
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=AsyncMock(side_effect=RuntimeError("unexpected failure")))

        with pytest.raises(RuntimeError, match="unexpected failure"):
            await client._fetch_master_release_year(12345)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("year", [None, "", "unknown"])
    async def test_master_without_a_numeric_year_has_no_year(self, year: str | None) -> None:
        """A master whose year is missing or not a number gives no year, the same on every lookup."""
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=AsyncMock(return_value={"id": 12345, "year": year}))

        assert await client._fetch_master_release_year(12345) is None

    @pytest.mark.asyncio
    @pytest.mark.unit
    @pytest.mark.parametrize("body", [{"message": "You must authenticate"}, {"pagination": {}}], ids=["message", "no-results"])
    async def test_execute_search_error_body_fails_the_lookup(self, body: dict[str, Any]) -> None:
        """A successful status with an error-shaped body is no answer, so it fails the lookup instead of reading as "nothing found"."""
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=AsyncMock(return_value=body))

        with pytest.raises(ApiRequestError):
            await client._execute_search({"artist": "Test", "release_title": "Album", "type": "release"}, "Test strategy")

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_fetch_missing_year_details_fills_year_from_detail(self) -> None:
        detail_response = {"year": 2005, "released": "2005-03-15"}
        mock_api_request = AsyncMock(return_value=detail_response)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)

        item: DiscogsRelease = {"id": 555, "year": "", "title": "Artist - Album"}
        year_str, detail_count = await client._fetch_missing_year_details(item, 0, 10)

        assert year_str == "2005"
        assert detail_count == 1
        assert isinstance(client.console_logger, MockLogger)
        assert any("Filled missing year via detail fetch: 2005" in msg for msg in client.console_logger.debug_messages)

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_process_search_result_artist_mismatch_skips(self) -> None:
        mock_api_request = AsyncMock(return_value=None)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=mock_api_request)

        item: DiscogsRelease = {
            "id": 100,
            "title": "Completely Different Artist - Some Album",
            "year": 2020,
            "type": "release",
            "formats": [],
            "genre": [],
            "style": [],
            "label": [],
            "resource_url": "",
            "uri": "",
            "master_id": None,
            "master_url": None,
        }

        scored, _detail_count = await client._process_single_discogs_item(
            item,
            "target artist",
            detail_fetch_count=0,
            detail_fetch_limit=10,
            master_years={},
        )

        assert scored is None
        assert isinstance(client.console_logger, MockLogger)
        assert any("Skipping" in msg and "artist mismatch" in msg for msg in client.console_logger.debug_messages)


class TestRequestFailurePropagation:
    """A failed request fails the Discogs lookup."""

    @pytest.mark.asyncio
    async def test_failed_search_fails_the_lookup(self) -> None:
        """A search that failed must fail the lookup instead of reading as "nothing found"."""
        request = AsyncMock(side_effect=ApiRequestError("discogs", "https://discogs/search", "failed"))
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=request)

        with pytest.raises(ApiRequestError):
            await fetch_and_score(client, "artist", "album", ArtistContext())


class TestRecordsAndScoring:
    """Discogs fetches release records without the artist context and scores them with it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("outcome", ["verified", "reverse", "linked-alias", "wrong-id", "ambiguous", "wrong-title", "wrong-kind", "truncated"])
    async def test_confirms_mixed_artist_and_release_by_discogs_id(self, outcome: str) -> None:
        """A Discogs name variation and the release credit must identify the same artist."""
        mixed = "Piano\u0431\u043e\u0439"
        artist, catalog = ("Pianoboy", mixed) if outcome == "reverse" else (mixed, "Pianoboy")
        titles = {5163802: catalog, 55: f"{catalog} (2)"}
        release_ids = {catalog: 101, f"{catalog} (2)": 102}

        async def request(_source: str, url: str, *, params: dict[str, str]) -> dict[str, Any]:
            """Only the alternate spelling finds the profiles and their releases."""
            if url.endswith("/database/search"):
                if params["type"] == "artist":
                    if outcome == "linked-alias":
                        return {"results": [{"id": 78, "title": artist}]}
                    return {
                        "pagination": {"pages": 2 if outcome == "truncated" and params["q"] == "Pianoboy" else 1},
                        "results": [{"id": catalog_id, "title": title} for catalog_id, title in titles.items()] if params["q"] == "Pianoboy" else [],
                    }
                if release_id := release_ids.get(params.get("artist", "")):
                    return {"results": [{"id": release_id, "title": f"{params['artist']} - Home", "year": 2020, "type": "release"}]}
                return {"results": []}
            catalog_id = 5163802 if url.endswith("/101") else 55
            if "/artists/" in url:
                profile_id = int(url.rsplit("/", 1)[1])
                if profile_id == 78:
                    return {"id": profile_id, "name": artist, "aliases": [{"id": 5163802, "name": catalog}]}
                variants = [artist] if profile_id == 5163802 or outcome == "ambiguous" else []
                return {"id": profile_id, "name": titles[profile_id], "namevariations": variants}
            return {
                "id": int(url.rsplit("/", 1)[1]),
                "title": "Other" if outcome == "wrong-title" else "Home",
                "artists": [{"id": 99 if outcome == "wrong-id" else catalog_id, "name": titles[catalog_id]}],
                "formats": [{"name": "File", "descriptions": ["Single" if outcome == "wrong-kind" else "EP"]}],
                "year": 2020,
            }

        client = TestDiscogsClientAllure.create_discogs_client(
            mock_api_request=AsyncMock(side_effect=request), mock_score_release=MagicMock(side_effect=ReleaseScorer().score_original_release)
        )
        results = await fetch_and_score(client, artist, "Home - EP", ArtistContext())

        expected = [(5163802, "2020")] if outcome in {"verified", "reverse", "linked-alias"} else []
        assert [(result["catalog_artist_id"], result["year"]) for result in results] == expected
        assert [result["catalog_release_id"] for result in results] == (["101"] if expected else [])

    @staticmethod
    def create_region_aware_client(request: AsyncMock) -> DiscogsClient:
        """Create a client whose score depends on the artist region, so a stale score would show."""

        def score_release(release: dict[str, Any], artist_norm: str, album_norm: str, artist_context: ArtistContext, source: str = "unknown") -> int:
            """Score higher when the artist region is known."""
            del release, artist_norm, album_norm, source
            return 80 if artist_context.region else 60

        return TestDiscogsClientAllure.create_discogs_client(mock_api_request=request, mock_score_release=MagicMock(side_effect=score_release))

    @staticmethod
    def create_search_without_master() -> AsyncMock:
        """Answer one search with a release outside any master."""
        response = TestDiscogsClientAllure.create_mock_discogs_response()
        response["results"][0]["master_id"] = 0
        return AsyncMock(return_value=response)

    @pytest.mark.asyncio
    async def test_records_score_with_each_context_without_a_new_request(self) -> None:
        """One fetch serves any artist context: scoring asks Discogs nothing and still follows the context."""
        request = self.create_search_without_master()
        client = self.create_region_aware_client(request)

        records = await client.fetch_release_records("test artist", "test album")
        requests_made = request.await_count
        with_region = client.score_records(records, "test artist", "test album", ArtistContext(region="us"))
        without_region = client.score_records(records, "test artist", "test album", ArtistContext())

        assert request.await_count == requests_made
        assert [release["score"] for release in with_region] == [80]
        assert [release["score"] for release in without_region] == [60]
        assert all("is_reissue" not in release and "releasegroup_first_date" not in release for release in with_region)

    @pytest.mark.asyncio
    async def test_broken_fetch_propagates(self) -> None:
        """An error while fetching is a failed provider, not an album Discogs does not know."""
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=AsyncMock(side_effect=ValueError("bad payload")))

        with pytest.raises(ValueError, match="bad payload"):
            await client.fetch_release_records("artist", "album")

    def test_client_keeps_no_cache_of_its_own(self) -> None:
        """Discogs relies on the shared caches like the other providers, so it takes no cache service."""
        assert "cache_service" not in inspect.signature(DiscogsClient).parameters

    @pytest.mark.asyncio
    async def test_missing_master_is_requested_once_per_search(self) -> None:
        """Pressings sharing a master Discogs does not have ask for it once per search: a 404 is not in the request cache."""
        request = AsyncMock(return_value=None)
        client = TestDiscogsClientAllure.create_discogs_client(mock_api_request=request)
        pressings = [TestDiscogsClientAllure.create_pressing(release_id, master_id=654321) for release_id in (1, 2, 3)]

        records = await client._process_discogs_results(pressings, "test artist")

        assert len(records) == 3
        assert [call.args[1] for call in request.call_args_list] == ["https://api.discogs.com/masters/654321"]


def test_numbered_suffix_strip_is_linear_on_long_whitespace() -> None:
    """A name padded with whitespace is normalized in linear time, not by backtracking over every space."""
    started = time.perf_counter()
    DiscogsClient._normalize_artist_for_matching("a" + " " * 100_000 + "b")
    assert time.perf_counter() - started < 0.5
    assert DiscogsClient._normalize_artist_for_matching("Artist  (12)") == "artist"
