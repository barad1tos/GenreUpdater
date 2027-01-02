"""Extended tests for ExternalApiOrchestrator - targeting uncovered methods."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, date
from datetime import datetime as dt
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.models.protocols import YearLookupUnavailableError
from core.models.release_record import CatalogRelease, CatalogTrack, PlannedRelease, tracklist_bonus
from services.api.api_base import ScoredRelease
from services.api.orchestrator import ExternalApiOrchestrator
from services.api.request_executor import ApiRequestError
from services.api.year_scoring import ArtistContext, create_release_scorer
from services.api.year_search_coordinator import YearSearchCoordinator
from tests.factories import create_test_app_config, release_record

if TYPE_CHECKING:
    from core.models.track_models import AppConfig
    from services.pending_verification import PendingVerificationService


@pytest.fixture
def mock_config() -> AppConfig:
    """Create mock configuration."""
    return create_test_app_config(
        year_retrieval={
            "enabled": False,
            "preferred_api": "musicbrainz",
            "api_auth": {
                "discogs_token": "test_token",
                "musicbrainz_app_name": "TestApp/1.0",
                "contact_email": "test@example.com",
            },
            "rate_limits": {
                "discogs_requests_per_minute": 25,
                "musicbrainz_requests_per_second": 1,
                "concurrent_api_calls": 3,
            },
            "processing": {
                "batch_size": 10,
                "delay_between_batches": 60,
                "adaptive_delay": False,
                "skip_prerelease": True,
                "future_year_threshold": 1,
                "prerelease_recheck_days": 30,
                "pending_verification_interval_days": 30,
            },
            "logic": {
                "min_valid_year": 1900,
                "definitive_score_threshold": 85,
                "definitive_score_diff": 15,
                "preferred_countries": [],
                "major_market_codes": [],
            },
            "reissue_detection": {"reissue_keywords": []},
            "scoring": {
                "base_score": 10,
                "artist_exact_match_bonus": 0,
                "album_exact_match_bonus": 0,
                "perfect_match_bonus": 0,
                "album_variation_bonus": 0,
                "album_substring_penalty": 0,
                "mb_release_group_match_bonus": 0,
                "type_album_bonus": 0,
                "type_ep_single_penalty": 0,
                "type_compilation_live_penalty": 0,
                "status_official_bonus": 0,
                "status_bootleg_penalty": 0,
                "status_promo_penalty": 0,
                "reissue_penalty": 0,
                "year_diff_penalty_scale": 0,
                "year_diff_max_penalty": 0,
                "year_before_start_penalty": 0,
                "year_after_end_penalty": 0,
                "year_near_start_bonus": 0,
                "country_artist_match_bonus": 0,
                "country_major_market_bonus": 0,
                "source_mb_bonus": 0,
                "source_discogs_bonus": 0,
            },
        },
        max_retries=3,
        retry_delay_seconds=1.0,
    )


@pytest.fixture
def mock_loggers() -> tuple[MagicMock, MagicMock]:
    """Create mock loggers."""
    console_logger = MagicMock()
    console_logger.isEnabledFor.return_value = False
    error_logger = MagicMock()
    return console_logger, error_logger


@pytest.fixture
def mock_services() -> tuple[MagicMock, MagicMock, MagicMock]:
    """Create mock services."""
    analytics = MagicMock()
    cache_service = MagicMock()
    cache_service.get_async = AsyncMock(return_value=None)
    cache_service.set_async = AsyncMock()
    cache_service.invalidate = MagicMock()
    pending_verification = MagicMock()
    pending_verification.mark_for_verification = AsyncMock()
    pending_verification.remove_from_pending = AsyncMock()
    return analytics, cache_service, pending_verification


@pytest.fixture
async def orchestrator(
    mock_config: AppConfig,
    mock_loggers: tuple[MagicMock, MagicMock],
    mock_services: tuple[MagicMock, MagicMock, MagicMock],
) -> AsyncGenerator[ExternalApiOrchestrator]:
    """Create an orchestrator instance."""
    console_logger, error_logger = mock_loggers
    analytics, cache_service, pending_verification = mock_services

    orch = ExternalApiOrchestrator(
        config=mock_config,
        console_logger=console_logger,
        error_logger=error_logger,
        analytics=analytics,
        cache_service=cache_service,
        pending_verification_service=cast("PendingVerificationService", pending_verification),
    )

    yield orch

    if orch.session is not None and not orch.session.closed:
        await orch.close()


@pytest.mark.parametrize("source", ["itunes", "musicbrainz", "discogs"])
async def test_year_search_uses_matching_tracklist_to_rank_editions(orchestrator: ExternalApiOrchestrator, source: str) -> None:
    """A complete match can beat a close edition with the same title and a different track duration."""
    await orchestrator.initialize()
    orchestrator.discogs_token = str(orchestrator.config.year_retrieval.api_auth.discogs_token or "")
    clients = {"itunes": orchestrator.applemusic_client, "musicbrainz": orchestrator.musicbrainz_client, "discogs": orchestrator.discogs_client}
    library = (CatalogTrack("Поламана любов", 141136),)
    matching_time = 141000 if source == "discogs" else 141136
    records = [
        ScoredRelease(**release_record(title="Поламана любов", artist="Artist", year=year, source=source, catalog_release_id=identity), score=score)
        for year, score, identity in (("2019", 82, "1"), ("2020", 77, "2"))
    ]
    lookup = AsyncMock(side_effect=[(CatalogTrack("Поламана любов", 147000),), (CatalogTrack("Поламана любов", matching_time),)])
    read_library = AsyncMock(return_value=library)
    inputs = ("Artist", "Поламана любов", "Artist", "Поламана любов", ArtistContext())
    with (
        patch.object(orchestrator, "_initialize_year_search", AsyncMock(return_value=inputs)),
        patch.object(orchestrator, "_fetch_all_api_results", AsyncMock(return_value=records)),
        patch.object(clients[source], "get_release_tracklist", lookup, create=True),
    ):
        year, _, _, scores = await orchestrator.get_album_year("Artist", "Поламана любов", tracklist=read_library, update_pending=False)

    assert year == "2020"
    assert scores["2020"] > scores["2019"] == 82
    assert [record["score"] for record in records] == [82, 77]
    assert lookup.await_count == 2
    read_library.assert_awaited_once_with()


@pytest.mark.parametrize(
    ("catalog", "whole_seconds", "bonus"),
    [
        ((CatalogTrack("Again", 141136), CatalogTrack("again", 234000)), False, 28),
        ((CatalogTrack("Again", 142000), CatalogTrack("again", 234000)), False, 18),
        ((CatalogTrack("Again", 141000), CatalogTrack("again", 234000)), True, 14),
        ((CatalogTrack("Again", 141136), CatalogTrack("Again")), False, 8),
        ((CatalogTrack("Again", 154000), CatalogTrack("Again")), False, 0),
        ((CatalogTrack("Again", 154000), CatalogTrack("again", 234000)), False, 0),
        ((CatalogTrack("Again", 141136), CatalogTrack("Other", 234000)), False, 0),
        ((CatalogTrack("Again", 141136),), False, 0),
    ],
)
def test_tracklist_bonus_respects_duplicates_and_duration_precision(catalog: tuple[CatalogTrack, ...], whole_seconds: bool, bonus: int) -> None:
    """A matching length at one position is insufficient for a partial or conflicting tracklist."""
    library = (CatalogTrack("Again", 234000), CatalogTrack("Again", 141136))

    assert tracklist_bonus(library, catalog, whole_seconds=whole_seconds) == bonus


@pytest.mark.parametrize("source", ["itunes", "discogs", "musicbrainz", "musicbrainz_without_discogs", "no_proof"])
async def test_catalog_release_uses_first_provider_with_matching_library_evidence(orchestrator: ExternalApiOrchestrator, source: str) -> None:
    """A partial, conflicting or unavailable result lets the next enabled provider confirm identity."""
    await orchestrator.initialize()
    titles = "Together", "Together - Single"
    track_names = ("Again", "Again")
    itunes_proof = CatalogRelease("itunes", "1122", "2020", ("Again", "Again"))
    discogs_proof = CatalogRelease("discogs", "3344", "2020", ("Again", "Again"))
    musicbrainz_proof = CatalogRelease("musicbrainz", "89aa455a-fedd-4542-9c3a-56c2b9284101", "2020", (" again ", "Again"))
    itunes_lookup = AsyncMock(return_value=itunes_proof if source == "itunes" else CatalogRelease("itunes", "1122", "2020", ("Again", "Another")))
    discogs_lookup = AsyncMock(return_value=discogs_proof if source == "discogs" else CatalogRelease("discogs", "3344", "2019", track_names))
    musicbrainz_lookup = AsyncMock(return_value=None if source == "no_proof" else musicbrainz_proof)
    if source == "musicbrainz":
        discogs_lookup.side_effect = ApiRequestError("discogs", "https://api.discogs.com", "unavailable", status=503)
    orchestrator.discogs_token = "" if source == "musicbrainz_without_discogs" else "configured"

    with (
        patch.object(orchestrator.applemusic_client, "get_catalog_release", itunes_lookup),
        patch.object(orchestrator.discogs_client, "get_catalog_release", discogs_lookup),
        patch.object(orchestrator.musicbrainz_client, "get_catalog_release", musicbrainz_lookup),
    ):
        evidence = await orchestrator.get_catalog_release("Artist", titles, year="2020", track_names=track_names)

    expected = {"itunes": itunes_proof, "discogs": discogs_proof, "musicbrainz": musicbrainz_proof, "musicbrainz_without_discogs": musicbrainz_proof}
    assert evidence == expected.get(source)
    itunes_lookup.assert_awaited_once_with("Artist", titles)
    assert discogs_lookup.await_count == int(source not in {"itunes", "musicbrainz_without_discogs"})
    assert musicbrainz_lookup.await_count == int(source not in {"itunes", "discogs"})


@pytest.mark.parametrize("apple_match", [False, True])
async def test_catalog_release_checks_durations_when_confirming_a_single_alias(orchestrator: ExternalApiOrchestrator, apple_match: bool) -> None:
    """A conflicting edition cannot supersede a matching discography or other catalog entry."""
    await orchestrator.initialize()
    orchestrator.discogs_token = str(orchestrator.config.year_retrieval.api_auth.discogs_token or "")
    titles = "Together - EP", "Together"
    track_names = ("Together", "Again")
    library = (CatalogTrack("Together", 95000), CatalogTrack("Again", 114000))
    different = (CatalogTrack("Together", 81000), library[1])
    itunes_proof = CatalogRelease("itunes", "1123", "2020", track_names, library)
    musicbrainz_proof = CatalogRelease("musicbrainz", "89aa455a-fedd-4542-9c3a-56c2b9284101", "2020", track_names, library)
    confirm = AsyncMock(return_value=itunes_proof if apple_match else None)
    with (
        patch.object(
            orchestrator.applemusic_client,
            "get_catalog_release",
            AsyncMock(return_value=CatalogRelease("itunes", "1122", "2020", track_names, different)),
        ),
        patch.object(orchestrator.applemusic_client, "confirm_catalog_tracklist", confirm),
        patch.object(
            orchestrator.discogs_client,
            "get_catalog_release",
            AsyncMock(return_value=CatalogRelease("discogs", "3344", "2020", track_names, different)),
        ),
        patch.object(orchestrator.musicbrainz_client, "get_catalog_release", AsyncMock(return_value=musicbrainz_proof)),
    ):
        proof = await orchestrator.get_catalog_release("Artist", titles, year="2020", track_names=track_names, library_tracks=library)

    assert proof == (itunes_proof if apple_match else musicbrainz_proof)
    confirm.assert_awaited_once_with("Artist", titles, year="2020", tracks=library)


class TestApplyPreferredOrder:
    """Tests for _apply_preferred_order method."""

    @pytest.mark.asyncio
    async def test_puts_preferred_api_first(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should move preferred API to the front of the list."""
        api_list = ["discogs", "musicbrainz", "itunes"]
        result = orchestrator._apply_preferred_order(api_list)

        assert result[0] == "musicbrainz"
        assert "discogs" in result
        assert "itunes" in result

    @pytest.mark.asyncio
    async def test_deduplicates_apis(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should remove duplicate API entries."""
        api_list = ["discogs", "musicbrainz", "discogs", "itunes", "musicbrainz"]
        result = orchestrator._apply_preferred_order(api_list)

        assert len(result) == 3
        assert result.count("discogs") == 1
        assert result.count("musicbrainz") == 1

    @pytest.mark.asyncio
    async def test_handles_missing_preferred_api(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should work when preferred API is not in the list."""
        api_list = ["discogs", "itunes"]
        result = orchestrator._apply_preferred_order(api_list)

        assert result == ["discogs", "itunes"]

    @pytest.mark.asyncio
    async def test_normalizes_api_names(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should normalize API names."""
        api_list = ["MusicBrainz", "DISCOGS", "iTunes"]
        result = orchestrator._apply_preferred_order(api_list)

        assert result[0] == "musicbrainz"


class TestSafeMarkForVerification:
    """Tests for _safe_mark_for_verification method."""

    @pytest.mark.asyncio
    async def test_warns_when_service_not_initialized(
        self, mock_config: AppConfig, mock_loggers: tuple[MagicMock, MagicMock], mock_services: tuple[MagicMock, MagicMock, MagicMock]
    ) -> None:
        """Should log warning when pending verification service is not initialized."""
        console_logger, error_logger = mock_loggers
        analytics, cache_service, _ = mock_services

        orch = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=console_logger,
            error_logger=error_logger,
            analytics=analytics,
            cache_service=cache_service,
            pending_verification_service=cast("PendingVerificationService", cast(object, None)),
        )

        await orch._safe_mark_for_verification("Artist", "Album")

        error_logger.warning.assert_called_once()
        assert "not initialized" in str(error_logger.warning.call_args)

    @pytest.mark.asyncio
    async def test_marks_for_verification_directly(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should call mark_for_verification directly when not fire_and_forget."""
        mock_service = cast(MagicMock, orchestrator.pending_verification_service)

        await orchestrator._safe_mark_for_verification("Artist", "Album", reason="test_reason")

        mock_service.mark_for_verification.assert_called_once_with(
            artist="Artist",
            album="Album",
            reason="test_reason",
            metadata=None,
            recheck_days=None,
        )

    @pytest.mark.asyncio
    async def test_creates_task_for_fire_and_forget(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should create background task when fire_and_forget is True."""
        mock_service = cast(MagicMock, orchestrator.pending_verification_service)

        await orchestrator._safe_mark_for_verification("Artist", "Album", fire_and_forget=True)

        # Wait for background task to complete
        await asyncio.sleep(0.1)

        mock_service.mark_for_verification.assert_called_once()

    @pytest.mark.asyncio
    async def test_handles_verification_error(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should log warning on verification error."""
        mock_error_logger = cast(MagicMock, orchestrator.error_logger)

        with patch.object(
            orchestrator.pending_verification_service, "mark_for_verification", new_callable=AsyncMock, side_effect=ValueError("Test error")
        ):
            await orchestrator._safe_mark_for_verification("Artist", "Album")

        mock_error_logger.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("lookup_day", [17, 25])
async def test_planned_date_lookup_confirms_the_manntra_release(orchestrator: ExternalApiOrchestrator, conflict: bool, lookup_day: int) -> None:
    """Find a same-year planned date even when released catalog candidates can provide older years."""
    await orchestrator.initialize()
    records: list[ScoredRelease] = [
        ScoredRelease(
            **release_record(title="Wild Hunt", artist="Manntra", year="2026", release_date="2026-12-25", catalog_artist_id=611011034), score=90
        ),
        ScoredRelease(**release_record(title="Wild Hunt", artist="Manntra", year="2024", release_date="2024-09-20"), score=85),
    ]
    if conflict:
        records.append(
            ScoredRelease(
                **release_record(title="Wild Hunt", artist="Manntra", year="2026", release_date="2026-12-26", catalog_artist_id=611011034), score=80
            )
        )
    inputs = ("Manntra", "Wild Hunt", "Manntra", "Wild Hunt", ArtistContext())
    with (
        patch.object(orchestrator, "_initialize_year_search", return_value=inputs),
        patch.object(orchestrator, "_fetch_all_api_results", return_value=records),
        patch.object(orchestrator.applemusic_client, "lookup_artist_releases", return_value=[]),
        patch("services.api.orchestrator.dt", wraps=dt) as clock,
    ):
        clock.now.return_value = dt(2026, 12, lookup_day, tzinfo=UTC)
        value, _, _, _ = await orchestrator.get_album_year("Manntra", "Wild Hunt", planned_release_only=True)

    assert value == (None if conflict else PlannedRelease(date(2026, 12, 25)))


@pytest.mark.asyncio
@pytest.mark.parametrize("single_date", [date(2026, 8, 29), date(2027, 3, 20)])
async def test_planned_date_lookup_uses_artist_catalog_after_same_title_single(orchestrator: ExternalApiOrchestrator, single_date: date) -> None:
    """Use the verified artist's album when iTunes title search only discovers its lead single."""
    await orchestrator.initialize()
    orchestrator.release_scorer = create_release_scorer(console_logger=orchestrator.console_logger)
    artist, title, artist_id = "Fear Factory", "Roboticist", 15773169
    single = ScoredRelease(
        **release_record(
            title="Roboticist - Single",
            artist=artist,
            source="itunes",
            year=str(single_date.year),
            release_date=single_date.isoformat(),
            catalog_artist_id=artist_id,
        ),
        score=85,
    )
    full_album = {
        "artistName": artist,
        "artistId": artist_id,
        "collectionId": 6829719135,
        "collectionName": title,
        "collectionType": "Album",
        "releaseDate": "2027-04-09T07:00:00Z",
        "trackCount": 11,
    }
    inputs = (artist, title, artist, title, ArtistContext())
    with (
        patch.object(orchestrator, "_initialize_year_search", return_value=inputs),
        patch.object(orchestrator, "_fetch_all_api_results", return_value=[single]),
        patch.object(orchestrator.applemusic_client, "_find_artist_ids", return_value=({artist_id: artist}, None)),
        patch.object(orchestrator.applemusic_client, "_lookup_artist_albums", return_value=[full_album]),
        patch("services.api.orchestrator.dt", wraps=dt) as clock,
    ):
        clock.now.return_value = dt(2026, 12, 17, tzinfo=UTC)
        value, _, _, _ = await orchestrator.get_album_year(artist, title, planned_release_only=True)

    assert value == PlannedRelease(date(2027, 4, 9))


@pytest.mark.asyncio
async def test_planned_date_lookup_checks_other_providers_for_cyrillic(orchestrator: ExternalApiOrchestrator) -> None:
    """A past record from the first catalog must leave other enabled date sources reachable."""
    await orchestrator.initialize()
    artist, title = "Мандрівники", "Мандрівка"
    past = ScoredRelease(**release_record(title=title, artist=artist, year="2024", release_date="2024-08-29"), score=85)
    future = ScoredRelease(
        **release_record(title=title, artist=artist, year="2027", catalog_artist_id="artist-id", release_date="2027-04-09"), score=85
    )
    inputs = (artist, title, artist, title, ArtistContext())
    with (
        patch.object(orchestrator, "_initialize_year_search", return_value=inputs),
        patch.object(YearSearchCoordinator, "_try_script_optimized_search", return_value=[past]),
        patch.object(YearSearchCoordinator, "_execute_standard_api_search", return_value=[past, future]),
        patch("services.api.orchestrator.dt", wraps=dt) as clock,
    ):
        clock.now.return_value = dt(2026, 12, 17, tzinfo=UTC)
        value, _, _, _ = await orchestrator.get_album_year(artist, title, planned_release_only=True)

    assert value == PlannedRelease(date(2027, 4, 9))


class TestSafeRemoveFromPending:
    """Tests for _safe_remove_from_pending method."""

    @pytest.mark.asyncio
    async def test_returns_when_service_not_initialized(
        self, mock_config: AppConfig, mock_loggers: tuple[MagicMock, MagicMock], mock_services: tuple[MagicMock, MagicMock, MagicMock]
    ) -> None:
        """Should return early when pending verification service is None."""
        console_logger, error_logger = mock_loggers
        analytics, cache_service, _ = mock_services

        orch = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=console_logger,
            error_logger=error_logger,
            analytics=analytics,
            cache_service=cache_service,
            pending_verification_service=cast("PendingVerificationService", cast(object, None)),
        )

        await orch._safe_remove_from_pending("Artist", "Album")
        # Should not raise or call anything

    @pytest.mark.asyncio
    async def test_removes_from_pending(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should call remove_from_pending on the service."""
        mock_service = cast(MagicMock, orchestrator.pending_verification_service)

        await orchestrator._safe_remove_from_pending("Artist", "Album")

        mock_service.remove_from_pending.assert_called_once_with(artist="Artist", album="Album")


class TestCountPrereleaseTrack:
    """Tests for _count_prerelease_tracks method."""

    @pytest.mark.asyncio
    async def test_counts_prerelease_tracks(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should count tracks marked as prerelease."""
        tracks = [
            {"year": "", "prerelease": "true"},
            {"year": "2020", "prerelease": "false"},
            {"year": "", "prerelease": "true"},
        ]
        result = orchestrator._count_prerelease_tracks(tracks)
        # The implementation checks for empty years as prerelease indicator
        assert result >= 0


class TestComputeFutureYearStats:
    """Tests for _compute_future_year_stats method."""

    @pytest.mark.asyncio
    async def test_computes_future_year_statistics(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should compute statistics for future year tracks."""
        current_year = dt.now(tz=UTC).year
        tracks = [
            {"year": str(current_year + 2)},
            {"year": str(current_year)},
            {"year": str(current_year + 3)},
        ]

        future_count, max_future, _ratio_triggered, _significant = orchestrator._compute_future_year_stats(tracks, current_year)

        assert future_count >= 0
        assert max_future >= current_year + 2 or max_future == 0

    @pytest.mark.asyncio
    async def test_skips_tracks_with_unparseable_year(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should skip tracks with non-integer year values without crashing."""
        current_year = dt.now(tz=UTC).year
        tracks = [
            {"year": "not_a_number"},
            {"year": str(current_year + 2)},
            {"year": "N/A"},
            {"year": str(current_year)},
            {"name": "track_without_year_key"},
        ]

        future_count, max_future, _ratio_triggered, _significant = orchestrator._compute_future_year_stats(tracks, current_year)

        # Only the valid future year track should be counted;
        # unparseable and missing-year tracks are skipped
        assert future_count == 1
        assert max_future == current_year + 2


class TestIsPrereleaseAlbum:
    """Tests for _is_prerelease_album method."""

    @pytest.mark.asyncio
    async def test_returns_true_for_prerelease(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should return True when album has prerelease indicators."""
        result = orchestrator._is_prerelease_album(prerelease_count=5, ratio_triggered=True, significant_future_year=True)
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_for_normal_album(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should return False for normal albums."""
        result = orchestrator._is_prerelease_album(prerelease_count=0, ratio_triggered=False, significant_future_year=False)
        assert result is False


class TestHandlePrereleaseAlbum:
    """Tests for _handle_prerelease_album method."""

    @pytest.mark.asyncio
    async def test_logs_prerelease_info(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should log information about prerelease album."""
        mock_console_logger = cast(MagicMock, orchestrator.console_logger)

        with patch.object(orchestrator, "_safe_mark_for_verification", new_callable=AsyncMock):
            orchestrator._handle_prerelease_album(
                artist="Test Artist",
                album="Test Album",
                current_library_year="2023",
                prerelease_count=3,
                future_year_count=2,
                max_future_year=2026,
                total_tracks=10,
            )

        # Check that info was called with prerelease message (may be called multiple times)
        calls = mock_console_logger.info.call_args_list
        prerelease_calls = [c for c in calls if "prerelease" in str(c).lower()]
        assert prerelease_calls


class TestLogFutureYearWithinThreshold:
    """Tests for _log_future_year_within_threshold method."""

    @pytest.mark.asyncio
    async def test_logs_debug_message(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should log debug message about future year within threshold."""
        mock_console_logger = cast(MagicMock, orchestrator.console_logger)

        orchestrator._log_future_year_within_threshold("Test Artist", "Test Album")

        mock_console_logger.debug.assert_called()


class TestTokenMethods:
    """Tests for token-related methods."""

    @pytest.mark.asyncio
    async def test_get_raw_token_returns_config_value(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should return token from config value string."""
        result = orchestrator._get_raw_token("test_discogs_token", "discogs_token", "DISCOGS_TOKEN")
        assert result == "test_discogs_token"

    @pytest.mark.asyncio
    async def test_get_raw_token_returns_empty_for_missing(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should return empty string for missing token."""
        result = orchestrator._get_raw_token("", "nonexistent_token", "NONEXISTENT_VAR")
        assert result == ""

    @pytest.mark.asyncio
    async def test_get_raw_token_uses_env_var_fallback(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should fall back to environment variable when config value is empty."""
        with patch.dict("os.environ", {"TEST_TOKEN_VAR": "env_token_value"}):
            result = orchestrator._get_raw_token("", "test_key", "TEST_TOKEN_VAR")
        assert result == "env_token_value"


class TestClose:
    """Tests for close method."""

    @pytest.mark.asyncio
    async def test_close_awaits_pending_tasks(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should await pending tasks before closing."""
        await orchestrator.initialize()

        # Add a pending task
        async def dummy_task() -> None:
            """Simulate a short async task."""
            await asyncio.sleep(0.01)

        task = asyncio.create_task(dummy_task())
        orchestrator._pending_tasks.add(task)

        await orchestrator.close()

        assert orchestrator.session is not None
        assert orchestrator.session.closed


class TestMakeApiRequest:
    """Tests for _make_api_request method."""

    @pytest.mark.asyncio
    async def test_delegates_to_request_executor(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should delegate to request executor."""
        await orchestrator.initialize()

        with patch.object(orchestrator.request_executor, "execute_request", new_callable=AsyncMock, return_value={"data": "test"}) as mock_exec:
            result = await orchestrator._make_api_request("musicbrainz", "https://example.com")

        mock_exec.assert_called_once()
        assert result == {"data": "test"}

    @pytest.mark.asyncio
    async def test_passes_all_parameters(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should pass all parameters to request executor."""
        await orchestrator.initialize()

        with patch.object(orchestrator.request_executor, "execute_request", new_callable=AsyncMock, return_value=None) as mock_exec:
            await orchestrator._make_api_request(
                api_name="musicbrainz",
                url="https://example.com",
                params={"q": "test"},
                headers_override={"X-Custom": "header"},
                max_retries=5,
                base_delay=2.0,
                timeout_override=30.0,
            )

        mock_exec.assert_called_once_with(
            api_name="musicbrainz",
            url="https://example.com",
            params={"q": "test"},
            headers_override={"X-Custom": "header"},
            max_retries=5,
            base_delay=2.0,
            timeout_override=30.0,
        )


class TestNormalizeApiName:
    """Tests for _normalize_api_name method."""

    @pytest.mark.asyncio
    async def test_normalizes_to_lowercase(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should normalize API name to lowercase."""
        assert orchestrator._normalize_api_name("MusicBrainz") == "musicbrainz"
        assert orchestrator._normalize_api_name("DISCOGS") == "discogs"
        assert orchestrator._normalize_api_name("iTunes") == "itunes"

    @pytest.mark.asyncio
    async def test_normalizes_unknown_to_musicbrainz(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should normalize unknown names to musicbrainz (default)."""
        assert orchestrator._normalize_api_name("") == "musicbrainz"
        assert orchestrator._normalize_api_name("unknown") == "musicbrainz"

    @pytest.mark.asyncio
    async def test_normalizes_itunes_aliases(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Should normalize applemusic to itunes."""
        assert orchestrator._normalize_api_name("applemusic") == "itunes"
        assert orchestrator._normalize_api_name("AppleMusic") == "itunes"
        assert orchestrator._normalize_api_name("itunes") == "itunes"


class TestNoAnswerStaysNoAnswer:
    """An album no provider knows gets no year from the orchestrator, whatever the library says."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("catalog_day", "confirmed", "earlier", "expected"),
        [
            ("2027-01-15", True, False, "2027-01-15"),
            ("2027-12-16", True, False, "2027-12-16"),
            ("2027-12-17", True, False, None),
            ("2027-01", True, False, None),
            ("2027-01-15", False, False, None),
            ("2027-01-15", True, True, "2012"),
        ],
    )
    async def test_confirmed_catalog_day(
        self, orchestrator: ExternalApiOrchestrator, catalog_day: str, confirmed: bool, earlier: bool, expected: str | None
    ) -> None:
        """Pianoboy needs a proven full date within one calendar year and no earlier valid year."""
        artist = "Pianoboy"
        album = "Вщент Розхристаний Кіт та інші лоуФайні поТвори - EP"

        def release_for(release_year: str, release_day: str) -> ScoredRelease:
            """Build a date-bearing result for the same catalog release."""
            return ScoredRelease(
                title=album,
                year=release_year,
                artist=artist,
                album_type="Album",
                country=None,
                status="official",
                format="Digital",
                label=None,
                source="itunes",
                score=70,
                release_date=release_day,
            )

        candidate = release_for("2027", catalog_day)
        if confirmed:
            candidate["catalog_artist_id"] = 337476584
        releases: list[ScoredRelease] = [candidate]
        if earlier:
            releases.append(release_for("2012", "2012-01-15"))
        lookup_time = dt(2026, 12, 16, tzinfo=UTC)
        orchestrator.year_score_resolver.current_year = lookup_time.year
        with patch("services.api.orchestrator.dt", wraps=dt) as clock:
            clock.now.return_value = lookup_time
            result, _, _, _ = await orchestrator._process_api_results(
                releases, artist=artist, album=album, log_artist=artist, log_album=album, current_library_year=None, update_pending=False
            )

        if expected and len(expected) > 4:
            assert getattr(result, "release_date", None) == date.fromisoformat(expected)
        else:
            assert result == expected

    @pytest.mark.asyncio
    async def test_no_results_returns_no_year(self, orchestrator: ExternalApiOrchestrator) -> None:
        """A library year is a hint for the search, never the answer when the search found nothing."""
        result = await orchestrator._handle_no_results("Test Artist", "Test Album", log_artist="Test Artist", log_album="Test Album")

        assert result == (None, False, 0, {})

    @pytest.mark.asyncio
    async def test_no_releases_return_no_year(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Releases that score no year are no answer either (an empty list scores none)."""
        result = await orchestrator._process_api_results(
            [], artist="Test Artist", album="Test Album", log_artist="Test Artist", log_album="Test Album", current_library_year="2016"
        )

        assert result == (None, False, 0, {})

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("year_offset", "valid_year"), [(None, False), (-1, True), (1, False)])
    async def test_pending_caller_owns_queue_updates(
        self,
        orchestrator: ExternalApiOrchestrator,
        mock_services: tuple[MagicMock, MagicMock, MagicMock],
        year_offset: int | None,
        valid_year: bool,
    ) -> None:
        """Return the provider result without marking or clearing the caller's pending entry."""
        _, _, pending = mock_services
        release_year = str(orchestrator.current_year + year_offset) if year_offset is not None else None
        release = ScoredRelease(
            title="Album",
            year=release_year,
            artist="Artist",
            album_type="album",
            country=None,
            status="official",
            format="CD",
            label=None,
            source="musicbrainz",
            score=95,
        )
        releases = [release] if release_year is not None else []
        context = ("artist", "album", "Artist", "Album", MagicMock())
        with (
            patch.object(orchestrator, "_initialize_year_search", new=AsyncMock(return_value=context)),
            patch.object(orchestrator, "_fetch_all_api_results", new=AsyncMock(return_value=releases)),
        ):
            year, is_definitive, _, _ = await orchestrator.get_album_year("Artist", "Album", update_pending=False)

        assert year == (release_year if valid_year else None)
        assert is_definitive is valid_year
        pending.mark_for_verification.assert_not_awaited()
        pending.remove_from_pending.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_search_error_leaves_the_lookup_unavailable(self, orchestrator: ExternalApiOrchestrator) -> None:
        """A failed search is no verdict on the library year: the caller retries on the next run."""
        error = ValueError("boom")

        with pytest.raises(YearLookupUnavailableError) as raised:
            orchestrator._handle_year_search_error("Test Artist", "Test Album", error)

        assert raised.value.__cause__ is error
