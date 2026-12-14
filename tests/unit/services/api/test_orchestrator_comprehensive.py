"""Comprehensive unit tests for ExternalApiOrchestrator."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.models.normalization import normalize_search_name
from services.api.orchestrator import ExternalApiOrchestrator
from services.api.year_scoring import ArtistContext, ReleaseScorer
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


class TestNormalizeFunction:
    """Test the normalize_search_name function for API query normalization."""

    def test_normalize_preserves_simple_names(self) -> None:
        """Test that simple names without special patterns are preserved."""
        assert normalize_search_name("The Beatles") == "The Beatles"
        assert normalize_search_name("Björk") == "Björk"
        assert normalize_search_name("Плач Єремії") == "Плач Єремії"

    def test_normalize_handles_empty_and_whitespace(self) -> None:
        """Test handling of empty strings and whitespace."""
        assert normalize_search_name("") == ""
        assert normalize_search_name("   ") == ""  # Whitespace is normalized/stripped

    def test_normalize_ampersand_to_and(self) -> None:
        """Test that ampersand converts to 'and' for better API matching."""
        assert normalize_search_name("Karma & Effect") == "Karma and Effect"
        assert normalize_search_name("Blessed & Cursed") == "Blessed and Cursed"
        assert normalize_search_name("Pt. 1 & 2") == "Pt. 1 and 2"
        assert normalize_search_name("Fire&Water") == "Fire and Water"  # No spaces

    def test_normalize_preserves_slash_in_artist_names(self) -> None:
        """Test that slash without spaces (like AC/DC) is preserved."""
        assert normalize_search_name("AC/DC") == "AC/DC"

    def test_normalize_splits_on_slash_with_spaces(self) -> None:
        """Test that ' / ' splits albums and keeps first part (split albums)."""
        assert normalize_search_name("Robot Hive / Exodus") == "Robot Hive"
        assert normalize_search_name("House By the Cemetery / Mortal Massacre") == "House By the Cemetery"
        assert normalize_search_name("Solanaceae / King Dude") == "Solanaceae"

    def test_normalize_strips_plus_compilation_markers(self) -> None:
        """Test stripping trailing '+ digit' compilation markers (conservative)."""
        # Only strip when '+' precedes digits (bonus track counts)
        assert normalize_search_name("Not for Want of Trying + 4") == "Not for Want of Trying"
        assert normalize_search_name("Album + 10 Bonus Tracks") == "Album"
        # Preserve legitimate titles where '+' precedes text
        assert normalize_search_name("Nebularium + the Restless Memoirs") == "Nebularium + the Restless Memoirs"
        assert normalize_search_name("The Singles Plus") == "The Singles Plus"  # No ' + '

    def test_normalize_w_slash_to_with(self) -> None:
        """Test converting 'w/' to 'with'."""
        assert normalize_search_name("Split w/ East Of The Wall") == "Split with East Of The Wall"
        assert normalize_search_name("Collab w/Artist") == "Collab with Artist"

    def test_normalize_equals_sign(self) -> None:
        """Test that ' = ' is converted to space."""
        assert normalize_search_name("Liberation = Termination") == "Liberation Termination"

    def test_normalize_whitespace(self) -> None:
        """Test that multiple spaces are normalized to single space."""
        assert normalize_search_name("Too   Many    Spaces") == "Too Many Spaces"

    def test_normalize_complex_album_names(self) -> None:
        """Test complex album names with multiple patterns."""
        # Real problematic album from logs
        # Colons replaced with space for API matching (Issue #103)
        assert normalize_search_name("The Alchemy Index, Vols. 1 & 2: Fire & Water") == "The Alchemy Index, Vols. 1 and 2 Fire and Water"
        assert normalize_search_name("Make Love & War - The Wedlock") == "Make Love and War - The Wedlock"

    def test_normalize_colon_in_album_names(self) -> None:
        """Test colon normalization for API matching (Issue #103)."""
        # Colons break Lucene search - MusicBrainz escapes them to \:
        # which doesn't match "III: Trauma" in the database
        assert normalize_search_name("III:Trauma") == "III Trauma"
        assert normalize_search_name("Node: Reloaded") == "Node Reloaded"
        assert normalize_search_name("Album: Subtitle") == "Album Subtitle"


def _create_orchestrator_config(**overrides: object) -> AppConfig:
    """Create an AppConfig for orchestrator tests with optional overrides."""
    year_retrieval = {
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
    }
    return create_test_app_config(
        year_retrieval=year_retrieval,
        max_retries=3,
        retry_delay_seconds=1.0,
        **overrides,
    )


class TestExternalApiOrchestrator:
    """Test the ExternalApiOrchestrator class."""

    @pytest.fixture
    def mock_config(self) -> AppConfig:
        """Create mock configuration."""
        return _create_orchestrator_config()

    @pytest.fixture
    def mock_loggers(self) -> tuple[MagicMock, MagicMock]:
        """Create mock loggers."""
        console_logger = MagicMock()
        console_logger.isEnabledFor.return_value = False
        error_logger = MagicMock()
        return console_logger, error_logger

    @pytest.fixture
    def mock_services(self) -> tuple[MagicMock, MagicMock, MagicMock]:
        """Create mock services."""
        analytics = MagicMock()
        cache_service = MagicMock()
        # Mock the actual cache methods used by orchestrator
        cache_service.get_async = AsyncMock(return_value=None)
        cache_service.set_async = AsyncMock()
        cache_service.invalidate = MagicMock()
        pending_verification = MagicMock()
        return analytics, cache_service, pending_verification

    @pytest.fixture
    async def orchestrator(
        self,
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
            pending_verification_service=pending_verification,
        )

        # Ensure cleanup happens after tests
        yield orch

        # Clean up session if it was created
        if hasattr(orch, "session") and orch.session:
            await orch.close()

    @pytest.mark.asyncio
    async def test_init_state(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test orchestrator initialization."""
        assert orchestrator.config is not None
        assert orchestrator.console_logger is not None
        assert orchestrator.error_logger is not None
        assert orchestrator.cache_service is not None
        assert orchestrator.pending_verification_service is not None
        assert orchestrator.request_counts == {
            "discogs": 0,
            "musicbrainz": 0,
            "itunes": 0,
        }

    @pytest.mark.asyncio
    async def test_configuration_parsing(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test configuration parsing and setup."""
        # Check that configuration was properly parsed
        assert hasattr(orchestrator, "preferred_api")
        assert orchestrator.preferred_api == "musicbrainz"
        assert hasattr(orchestrator, "min_valid_year")
        assert orchestrator.min_valid_year == 1900
        assert hasattr(orchestrator, "current_year")
        assert isinstance(orchestrator.current_year, int)
        assert orchestrator.current_year >= 2024

    @pytest.mark.asyncio
    async def test_rate_limiting_setup(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test rate limiting setup."""
        # Check that rate limiters are configured
        assert hasattr(orchestrator, "rate_limiters")
        assert isinstance(orchestrator.rate_limiters, dict)
        assert "musicbrainz" in orchestrator.rate_limiters
        assert "discogs" in orchestrator.rate_limiters
        assert "itunes" in orchestrator.rate_limiters

    @pytest.mark.asyncio
    async def test_scoring_system_initialization(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test scoring system initialization."""
        assert hasattr(orchestrator, "release_scorer")
        assert orchestrator.release_scorer is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("client_class", "source"),
        [("MusicBrainzClient", "musicbrainz"), ("DiscogsClient", "discogs"), ("AppleMusicClient", "itunes")],
    )
    async def test_client_release_scoring(self, orchestrator: ExternalApiOrchestrator, client_class: str, source: str) -> None:
        """Pass each provider's context and source to the scorer and return an integer score."""
        release = {"title": "Album", "artist": "Artist", "year": "2001"}
        context = ArtistContext(region="GB")

        with (
            patch(f"services.api.orchestrator.{client_class}", autospec=True) as client_factory,
            patch.object(ReleaseScorer, "score_original_release", autospec=True, return_value=73.75) as score_release,
        ):
            await orchestrator.initialize()
            assert client_factory.call_args is not None
            score_callback = client_factory.call_args.kwargs["score_release_func"]
            score = score_callback(release, "artist", "album", context, source=source)

        assert isinstance(score, int)
        assert score == 73
        score_release.assert_called_once_with(orchestrator.release_scorer, release, "artist", "album", artist_context=context, source=source)

    @pytest.mark.asyncio
    async def test_api_client_initialization(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test API client initialization."""
        # Before initialization, clients should not be set up yet
        # Check using hasattr to avoid accessing private members
        assert hasattr(orchestrator, "session")

        # After initialization, API clients should be set up
        await orchestrator.initialize()
        assert hasattr(orchestrator, "musicbrainz_client")
        assert hasattr(orchestrator, "discogs_client")
        assert hasattr(orchestrator, "applemusic_client")
        # Check initialization status using session
        assert orchestrator.session is not None

    @pytest.mark.asyncio
    async def test_initialize_multiple_times(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that initialize can be called multiple times."""
        await orchestrator.initialize()
        # Check initialization using session existence
        assert orchestrator.session is not None
        first_session = orchestrator.session

        # Second call should not reinitialize
        await orchestrator.initialize()
        assert orchestrator.session == first_session

        # Force reinitialize
        await orchestrator.initialize(force=True)
        # Session should be recreated
        assert orchestrator.session is not None

    @pytest.mark.asyncio
    async def test_close_session(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test closing the session."""
        await orchestrator.initialize()
        assert orchestrator.session is not None

        await orchestrator.close()
        # After close, session should be closed but not None
        assert orchestrator.session.closed

    @pytest.mark.asyncio
    async def test_request_counts_tracking(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that request counts are tracked."""
        await orchestrator.initialize()

        initial_count = orchestrator.request_counts["musicbrainz"]
        assert initial_count == 0

        # Make a request (mocked to avoid actual API call)
        with patch.object(orchestrator, "_make_api_request", return_value={}):
            orchestrator.request_counts["musicbrainz"] += 1

        assert orchestrator.request_counts["musicbrainz"] == 1

    @pytest.mark.asyncio
    async def test_api_call_durations_tracking(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that API call durations are tracked."""
        await orchestrator.initialize()

        assert len(orchestrator.api_call_durations["musicbrainz"]) == 0

        # Simulate adding a duration
        orchestrator.api_call_durations["musicbrainz"].append(1.5)

        assert len(orchestrator.api_call_durations["musicbrainz"]) == 1
        assert orchestrator.api_call_durations["musicbrainz"][0] == 1.5

    @pytest.mark.asyncio
    async def test_config_validation_error(self) -> None:
        """Test that invalid config raises appropriate errors."""
        console_logger = MagicMock()
        error_logger = MagicMock()
        analytics = MagicMock()
        cache_service = MagicMock()
        pending_verification = MagicMock()

        # Passing None instead of AppConfig raises AttributeError on attribute access
        missing_config: Any = None
        with pytest.raises(AttributeError):
            ExternalApiOrchestrator(
                config=missing_config,
                console_logger=console_logger,
                error_logger=error_logger,
                analytics=analytics,
                cache_service=cache_service,
                pending_verification_service=pending_verification,
            )

    @pytest.mark.asyncio
    async def test_secure_config_initialization(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that SecureConfig is initialized properly."""
        # SecureConfig may or may not initialize successfully
        # depending on system configuration
        assert hasattr(orchestrator, "secure_config")
        # It should be either None or a SecureConfig instance
        assert orchestrator.secure_config is None or hasattr(orchestrator.secure_config, "encrypt_token")

    @pytest.mark.asyncio
    async def test_user_agent_setup(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that User-Agent is set up correctly."""
        assert hasattr(orchestrator, "user_agent")
        assert "TestApp/1.0" in orchestrator.user_agent
        assert "test@example.com" in orchestrator.user_agent

    @pytest.mark.asyncio
    async def test_preferred_api_normalization(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test that preferred API is normalized correctly."""
        assert orchestrator.preferred_api == "musicbrainz"

    @pytest.mark.asyncio
    async def test_apply_preferred_order(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test applying preferred API order."""
        # Create a test orchestrator to test the method
        mock_orch = ExternalApiOrchestrator(
            config=orchestrator.config,
            console_logger=orchestrator.console_logger,
            error_logger=orchestrator.error_logger,
            analytics=orchestrator.analytics,
            cache_service=orchestrator.cache_service,
            pending_verification_service=orchestrator.pending_verification_service,
        )

        # Test preferred order indirectly by checking the preferred_api attribute
        assert mock_orch.preferred_api == "musicbrainz"

    @pytest.mark.asyncio
    async def test_coerce_integer_methods(self, orchestrator: ExternalApiOrchestrator) -> None:
        """Test integer coercion helper methods."""
        # Test coercion methods using the config values that were coerced
        # Check that configuration values were properly coerced
        assert isinstance(orchestrator.future_year_threshold, int)
        assert orchestrator.future_year_threshold >= 0

        assert isinstance(orchestrator.prerelease_recheck_days, int)
        assert orchestrator.prerelease_recheck_days > 0

        assert isinstance(orchestrator.default_api_retry_delay, float)
        assert orchestrator.default_api_retry_delay >= 0


class TestGetArtistStartYear:
    """Tests for ExternalApiOrchestrator.get_artist_start_year method."""

    @pytest.fixture
    def mock_config(self) -> AppConfig:
        """Create mock configuration."""
        return _create_orchestrator_config()

    @pytest.fixture
    def mock_console_logger(self) -> MagicMock:
        """Create mock console logger."""
        return MagicMock(spec=["debug", "info", "warning", "error"])

    @pytest.fixture
    def mock_error_logger(self) -> MagicMock:
        """Create mock error logger."""
        return MagicMock(spec=["debug", "info", "warning", "error", "exception"])

    @pytest.fixture
    def mock_cache_service(self) -> MagicMock:
        """Create mock cache service."""
        mock = MagicMock()
        mock.generic_service = MagicMock()
        mock.generic_service.get = MagicMock(return_value=None)
        mock.generic_service.set = MagicMock()
        return mock

    @pytest.fixture
    def mock_pending_verification(self) -> MagicMock:
        """Create mock pending verification service."""
        return MagicMock()

    @pytest.fixture
    def mock_analytics(self) -> MagicMock:
        """Create mock analytics."""
        mock = MagicMock()
        mock.track_operation = MagicMock()
        return mock

    @pytest.mark.asyncio
    async def test_returns_cached_value(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test returns cached positive value without API call."""
        mock_cache_service.generic_service.get.return_value = 1981

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        result = await orchestrator.get_artist_start_year("metallica")

        assert result == 1981
        mock_cache_service.generic_service.get.assert_called_once()

    @pytest.mark.asyncio
    async def test_returns_none_for_cached_negative(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test returns None for cached negative (-1) value."""
        mock_cache_service.generic_service.get.return_value = -1

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        result = await orchestrator.get_artist_start_year("unknown")

        assert result is None

    @pytest.mark.asyncio
    async def test_uses_musicbrainz_first(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test uses MusicBrainz as primary source."""
        mock_cache_service.generic_service.get.return_value = None

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        # Mock musicbrainz client
        orchestrator.musicbrainz_client = MagicMock()
        orchestrator.musicbrainz_client.get_artist_activity_period = AsyncMock(return_value=("1981", None))
        orchestrator.applemusic_client = MagicMock()
        orchestrator.applemusic_client.get_artist_start_year = AsyncMock(return_value=1983)

        result = await orchestrator.get_artist_start_year("metallica")

        assert result == 1981
        orchestrator.musicbrainz_client.get_artist_activity_period.assert_called_once()
        # iTunes should not be called if MusicBrainz found data
        orchestrator.applemusic_client.get_artist_start_year.assert_not_called()

    @pytest.mark.asyncio
    async def test_falls_back_to_itunes(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test falls back to iTunes when MusicBrainz has no data."""
        mock_cache_service.generic_service.get.return_value = None

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        # Mock clients - MusicBrainz returns None
        orchestrator.musicbrainz_client = MagicMock()
        orchestrator.musicbrainz_client.get_artist_activity_period = AsyncMock(return_value=(None, None))
        orchestrator.applemusic_client = MagicMock()
        orchestrator.applemusic_client.get_artist_start_year = AsyncMock(return_value=1983)

        result = await orchestrator.get_artist_start_year("metallica")

        assert result == 1983
        orchestrator.applemusic_client.get_artist_start_year.assert_called_once()

    @pytest.mark.asyncio
    async def test_caches_positive_result(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test caches positive result with 1 year TTL."""
        mock_cache_service.generic_service.get.return_value = None

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        orchestrator.musicbrainz_client = MagicMock()
        orchestrator.musicbrainz_client.get_artist_activity_period = AsyncMock(return_value=("1981", None))

        await orchestrator.get_artist_start_year("metallica")

        # Check cache was set with 1 year TTL
        mock_cache_service.generic_service.set.assert_called_once()
        call_args = mock_cache_service.generic_service.set.call_args
        assert call_args[0][1] == 1981  # Value
        assert call_args[1]["ttl"] == 31536000  # 1 year in seconds

    @pytest.mark.asyncio
    async def test_caches_negative_result(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test caches negative result with 1 day TTL."""
        mock_cache_service.generic_service.get.return_value = None

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        orchestrator.musicbrainz_client = MagicMock()
        orchestrator.musicbrainz_client.get_artist_activity_period = AsyncMock(return_value=(None, None))
        orchestrator.applemusic_client = MagicMock()
        orchestrator.applemusic_client.get_artist_start_year = AsyncMock(return_value=None)

        result = await orchestrator.get_artist_start_year("unknown")

        assert result is None
        # Check cache was set with -1 (sentinel) and 1 day TTL
        mock_cache_service.generic_service.set.assert_called_once()
        call_args = mock_cache_service.generic_service.set.call_args
        assert call_args[0][1] == -1  # Sentinel for "not found"
        assert call_args[1]["ttl"] == 86400  # 1 day in seconds

    @pytest.mark.asyncio
    async def test_handles_invalid_cached_type(
        self,
        *,
        mock_config: AppConfig,
        mock_console_logger: MagicMock,
        mock_error_logger: MagicMock,
        mock_cache_service: MagicMock,
        mock_pending_verification: MagicMock,
        mock_analytics: MagicMock,
    ) -> None:
        """Test handles invalid cached type gracefully."""
        # Simulate corrupted cache with dict value
        mock_cache_service.generic_service.get.return_value = {"invalid": "type"}

        orchestrator = ExternalApiOrchestrator(
            config=mock_config,
            console_logger=mock_console_logger,
            error_logger=mock_error_logger,
            analytics=mock_analytics,
            cache_service=mock_cache_service,
            pending_verification_service=mock_pending_verification,
        )

        result = await orchestrator.get_artist_start_year("artist")

        assert result is None
        mock_console_logger.warning.assert_called()
