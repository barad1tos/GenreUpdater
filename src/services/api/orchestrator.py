"""External API Service Orchestrator.

This module provides the main coordination layer for fetching album release years
from multiple API providers (MusicBrainz, Discogs). It replaces the legacy
external API service with a modular architecture that maintains backward
compatibility while providing better separation of concerns.

The orchestrator handles:
- HTTP session management and connection pooling
- Rate limiting coordination across all API providers
- Request caching and response aggregation
- Dependency injection for cache and verification services
- Authentication token management with encryption support
- Release year determination using the sophisticated scoring algorithm
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import ssl
from collections import defaultdict
from datetime import UTC
from datetime import datetime as dt
from typing import TYPE_CHECKING, Any, NoReturn

import aiohttp
import certifi

from core.debug_utils import debug
from core.logger import PLAIN_TEXT, LogFormat
from core.models.normalization import search_names
from core.models.protocols import YearLookupFailedError
from core.models.release_record import CatalogTrack, TRACKLIST_EXACT_BONUS, parse_release_date, tracklist_bonus
from core.models.script_detection import ScriptType, detect_primary_script
from core.tracks.year_fallback import MAX_VERIFICATION_ATTEMPTS
from services.api.api_base import ApiRateLimiter, ScoredRelease
from services.api.applemusic import AppleMusicClient
from services.api.discogs import DiscogsClient
from services.api.musicbrainz import MusicBrainzClient
from services.api.request_executor import ApiRequestError, ApiRequestExecutor
from services.api.year_score_resolver import YearScoreResolver, select_planned_release
from services.api.year_scoring import ArtistContext, ArtistPeriodContext, create_release_scorer
from services.api.year_search_coordinator import YearSearchCoordinator
from stubs.cryptography.secure_config import SecureConfig, SecurityConfigError

if TYPE_CHECKING:
    import logging
    from collections.abc import Coroutine

    from core.models.track_models import AppConfig
    from core.models.release_record import CatalogRelease, LibraryTracklist, YearLookupResult
    from metrics import Analytics
    from services.cache.orchestrator import CacheOrchestrator
    from services.pending_verification import PendingVerificationService


# Constants
WAIT_TIME_LOG_THRESHOLD: float = 0.1
HTTP_TOO_MANY_REQUESTS: int = 429
HTTP_SERVER_ERROR: int = 500
YEAR_LENGTH: int = 4
API_RESPONSE_LOG_LIMIT: int = 500  # Unified limit for all API response logging
ACTIVITY_PERIOD_TUPLE_LENGTH: int = 2  # Expected length for activity period tuple
PENDING_TASKS_SHUTDOWN_TIMEOUT: float = 5.0  # Timeout for pending tasks during graceful shutdown

# Connection pool settings (optimized for long-running API sessions, Issue #104)
CONNECTOR_LIMIT_PER_HOST: int = 10
CONNECTOR_LIMIT_TOTAL: int = 50
KEEPALIVE_TIMEOUT_SECONDS: int = 30
DNS_CACHE_TTL_SECONDS: int = 300

SECURE_RANDOM: random.SystemRandom = random.SystemRandom()
TRACKLIST_CANDIDATES_PER_PROVIDER = 2


def _tracklist_candidates(releases: list[ScoredRelease], years: set[str]) -> list[int]:
    """Select at most two credible editions with distinct years from each provider."""
    ranked = sorted(
        (index for index, release in enumerate(releases) if release["year"] in years),
        key=lambda index: releases[index]["score"],
        reverse=True,
    )
    if not ranked:
        return []
    cutoff = releases[ranked[0]]["score"] - TRACKLIST_EXACT_BONUS
    selected: dict[str, set[str]] = defaultdict(set)
    candidates: list[int] = []
    for index in ranked:
        release = releases[index]
        if release["score"] < cutoff:
            break
        source, year = release["source"], release["year"]
        if source and year and year not in selected[source] and len(selected[source]) < TRACKLIST_CANDIDATES_PER_PROVIDER:
            selected[source].add(year)
            candidates.append(index)
    return candidates


class ExternalApiOrchestrator:
    """External API service orchestrator.

    Coordinates API calls across multiple providers (MusicBrainz, Discogs)
    to determine the original release year for music albums. Provides rate limiting,
    caching, authentication, and sophisticated scoring to identify the most likely
    original release.

    This class implements a modular architecture for external API services,
    providing unified access to MusicBrainz and Discogs APIs.

    Args:
        config: Configuration dictionary
        console_logger: Logger for general output
        error_logger: Logger for errors and warnings
        analytics: Analytics service for performance tracking
        cache_service: Service for caching API responses
        pending_verification_service: Service for managing verification queue

    """

    @staticmethod
    def _normalize_api_name(api_name: Any) -> str:
        """Normalize API name aliases to orchestrator-internal identifiers."""
        name = str(api_name).strip().lower()
        if name in {"applemusic", "itunes"}:
            return "itunes"
        if name not in {"musicbrainz", "discogs", "itunes"}:
            return "musicbrainz"
        return name

    def _apply_preferred_order(self, api_list: list[str]) -> list[str]:
        """Apply preferred API ordering to a list of API identifiers."""
        normalized: list[str] = [self._normalize_api_name(api) for api in api_list]
        if self.preferred_api in normalized:
            normalized.remove(self.preferred_api)
            normalized.insert(0, self.preferred_api)
        # Deduplicate while preserving order
        seen: set[str] = set()
        ordered: list[str] = []
        for api in normalized:
            if api not in seen:
                ordered.append(api)
                seen.add(api)
        return ordered

    def __init__(
        self,
        *,
        config: AppConfig,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        analytics: Analytics,
        cache_service: CacheOrchestrator,
        pending_verification_service: PendingVerificationService,
    ) -> None:
        self.config = config
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.analytics = analytics
        self.session: aiohttp.ClientSession | None = None

        # Store injected dependencies
        self.cache_service = cache_service
        self.pending_verification_service = pending_verification_service

        # Initialize pending tasks for fire-and-forget async operations
        self._pending_tasks: set[asyncio.Task[Any]] = set()

        # Initialize API client references (will be set in _initialize_api_clients)
        self.discogs_client: DiscogsClient
        self.musicbrainz_client: MusicBrainzClient
        self.applemusic_client: AppleMusicClient

        # Initialize SecureConfig for encrypted token storage
        self.secure_config: SecureConfig | None = None
        try:
            self.secure_config = SecureConfig(logger=self.error_logger)
            self.console_logger.debug("%s initialized for encrypted token storage", LogFormat.entity("SecureConfig"))
        except SecurityConfigError as e:
            self.error_logger.warning("Failed to initialize SecureConfig: %s", e)
            self.secure_config = None

        # Extract and validate configuration
        self._extract_configuration()

        # Initialize rate limiters
        self._initialize_rate_limiters()

        # Initialize API request executor (handles HTTP requests with retry/caching)
        self.request_executor: ApiRequestExecutor = ApiRequestExecutor(
            cache_service=cache_service,
            rate_limiters=self.rate_limiters,
            console_logger=console_logger,
            error_logger=error_logger,
            user_agent=self.user_agent,
            discogs_token=self.discogs_token,
            cache_ttl_seconds=int(self.config.caching.negative_result_ttl),
            default_max_retries=self.default_api_max_retries,
            default_retry_delay=self.default_api_retry_delay,
        )

        # Initialize the scoring system first (needed for API client injection)
        self._initialize_scoring_system()

        # Statistics tracking - delegate to request_executor
        self.request_counts = self.request_executor.request_counts
        self.api_call_durations = self.request_executor.api_call_durations

        # Initialize state flag
        self._initialized = False

    def _extract_configuration(self) -> None:
        """Extract and validate configuration settings from typed AppConfig."""
        year_cfg = self.config.year_retrieval
        api_auth = year_cfg.api_auth

        # Load API tokens with SecureConfig
        self.discogs_token = self._load_secure_token(
            api_auth.discogs_token,
            "discogs_token",
            "DISCOGS_TOKEN",
        )

        # Load MusicBrainz identification
        self.musicbrainz_app_name = api_auth.musicbrainz_app_name or "MusicGenreUpdater/UnknownVersion"
        self.contact_email = api_auth.contact_email

        # Fallback to env var if placeholder unresolved or empty
        if not self.contact_email or str(self.contact_email).startswith("${"):
            self.contact_email = os.getenv("CONTACT_EMAIL", "")

        if not self.contact_email:
            self.error_logger.error(
                "Contact email is missing or not properly loaded from environment variables. "
                "Set 'contact_email' in config or CONTACT_EMAIL environment variable. "
                "MusicBrainz API requires valid contact information for compliance.",
            )
            self.console_logger.warning(
                "Missing contact email - using placeholder. MusicBrainz API may reject or rate-limit requests.",
            )
            self.contact_email = "no-email-provided@example.com"

        # Setup User-Agent
        self.user_agent = (
            f"{self.musicbrainz_app_name} ({self.contact_email})"
            if self.contact_email and not self.contact_email.startswith("no-email")
            else self.musicbrainz_app_name
        )

        # Store typed sub-configs for rate limiter initialization
        self.rate_limits_config = year_cfg.rate_limits
        processing = year_cfg.processing
        logic = year_cfg.logic
        self.scoring_config = year_cfg.scoring
        self.major_market_codes = logic.major_market_codes

        # Extract processing parameters
        self.preferred_api = self._normalize_api_name(year_cfg.preferred_api.value)

        self.skip_prerelease = processing.skip_prerelease
        self.future_year_threshold = processing.future_year_threshold
        self.prerelease_recheck_days = processing.prerelease_recheck_days

        # Extract logic parameters
        self.min_valid_year = logic.min_valid_year
        self.definitive_score_threshold = logic.definitive_score_threshold
        self.definitive_score_diff = logic.definitive_score_diff
        self.current_year = dt.now(UTC).year

        # Global retry configuration sourced from top-level settings
        self.default_api_max_retries = self.config.max_retries
        self.default_api_retry_delay = self.config.retry_delay_seconds

    def _load_secure_token(self, config_value: str, key: str, env_var: str) -> str:
        """Load API token using SecureConfig with fallback to environment variables."""
        try:
            raw_token = self._get_raw_token(config_value, key, env_var)
            return self._process_token_security(raw_token, key) if raw_token else ""
        except (KeyError, ValueError, SecurityConfigError):
            self.error_logger.exception("Error loading %s", key)
            return ""

    def _get_raw_token(self, config_value: str, key: str, env_var: str) -> str:
        """Get raw token from config value or environment variables."""
        raw_token: str = config_value or ""

        # Check if it's a placeholder that needs environment resolution
        if not raw_token or raw_token.startswith("${"):
            raw_token = os.getenv(env_var) or ""

        if not raw_token:
            self.error_logger.warning("%s is missing from config and %s environment variable", key, env_var)
            return ""

        return raw_token

    def _process_token_security(self, raw_token: str, key: str) -> str:
        """Decrypt the token if it is encrypted and SecureConfig is available; return plaintext tokens unchanged."""
        if self.secure_config and self.secure_config.is_token_encrypted(raw_token):
            return self._decrypt_token(raw_token, key)
        return raw_token

    def _decrypt_token(self, encrypted_token: str, key: str) -> str:
        """Decrypt an encrypted token."""
        if self.secure_config is None:
            msg = f"secure_config must be initialized before decrypting token (key={key})"
            raise RuntimeError(msg)
        try:
            decrypted_token = self.secure_config.decrypt_token(encrypted_token, key)
            self.console_logger.debug("Successfully decrypted %s", key)
        except SecurityConfigError as e:
            self.error_logger.warning("Failed to decrypt %s, using as plaintext: %s", key, e)
            return encrypted_token

        return decrypted_token

    def _initialize_rate_limiters(self) -> None:
        """Initialize rate limiters for each API provider."""
        rate_limits = self.rate_limits_config
        self.rate_limiters = {
            "discogs": ApiRateLimiter(
                requests_per_window=max(1, rate_limits.discogs_requests_per_minute),
                window_seconds=60.0,
            ),
            "musicbrainz": ApiRateLimiter(
                requests_per_window=max(1, int(rate_limits.musicbrainz_requests_per_second)),
                window_seconds=1.0,
            ),
            "itunes": ApiRateLimiter(
                requests_per_window=10,
                window_seconds=1.0,
            ),
        }

    def _initialize_api_clients(self) -> None:
        """Initialize API client instances with dependency injection."""

        # Create API request function for injection
        def make_api_request_func(
            api_name: str,
            url: str,
            *,
            params: dict[str, str] | None = None,
            headers_override: dict[str, str] | None = None,
            max_retries: int | None = None,
            base_delay: float | None = None,
            timeout_override: float | None = None,
        ) -> Coroutine[Any, Any, dict[str, Any] | None]:
            """Create an API request coroutine with injected parameters."""
            return self._make_api_request(
                api_name,
                url,
                params=params,
                headers_override=headers_override,
                max_retries=max_retries,
                base_delay=base_delay,
                timeout_override=timeout_override,
            )

        # Initialize MusicBrainz client
        self.musicbrainz_client = MusicBrainzClient(
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            make_api_request_func=make_api_request_func,
            score_release_func=self._score_release_wrapper,
            analytics=self.analytics,
        )

        # Initialize Discogs client
        self.discogs_client = DiscogsClient(
            token=self.discogs_token,
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            analytics=self.analytics,
            make_api_request_func=make_api_request_func,
            score_release_func=self._score_release_wrapper,
        )

        # Initialize Apple Music Search API client
        self.applemusic_client = AppleMusicClient(
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            make_api_request_func=make_api_request_func,
            score_release_func=self._score_release_wrapper,
            analytics=self.analytics,
            edition_markers=self.config.cleaning.remaster_keywords,
        )

    def _initialize_scoring_system(self) -> None:
        """Initialize the release scoring system."""
        # Extract remaster keywords from config for edition normalization
        remaster_keywords = self.config.cleaning.remaster_keywords

        # Store for use in scoring (ReleaseScorer uses these for edition normalization)
        self.remaster_keywords: list[str] = remaster_keywords

        self.release_scorer = create_release_scorer(
            scoring_config=self.scoring_config,
            min_valid_year=self.min_valid_year,
            definitive_score_threshold=self.definitive_score_threshold,
            console_logger=self.console_logger,
            remaster_keywords=remaster_keywords,
            major_market_codes=self.major_market_codes,
            reissue_keywords=self.config.year_retrieval.reissue_detection.reissue_keywords,
        )
        self.year_score_resolver = YearScoreResolver(
            console_logger=self.console_logger,
            min_valid_year=self.min_valid_year,
            current_year=self.current_year,
            definitive_score_threshold=self.definitive_score_threshold,
            definitive_score_diff=self.definitive_score_diff,
            remaster_keywords=remaster_keywords,
        )

    def _initialize_year_search_coordinator(self) -> None:
        """Initialize the year search coordinator (after API clients are ready)."""
        self.year_search_coordinator = YearSearchCoordinator(
            console_logger=self.console_logger,
            error_logger=self.error_logger,
            config=self.config,
            preferred_api=self.preferred_api,
            musicbrainz_client=self.musicbrainz_client,
            discogs_client=self.discogs_client,
            applemusic_client=self.applemusic_client,
            release_scorer=self.release_scorer,
            cache_service=self.cache_service,
            discogs_enabled=bool(self.discogs_token),
        )

        # Scoring function is now properly injected during API client initialization

    async def initialize(self, force: bool = False) -> None:
        """Initialize the aiohttp ClientSession and API clients.

        Args:
            force: If True, close existing session and reinitialize.

        Raises:
            AttributeError: Re-raised after session cleanup if initialization fails due to a missing attribute.
            RuntimeError: Re-raised after session cleanup if initialization fails due to a runtime error.
            TypeError: Re-raised after session cleanup if initialization fails due to a type error.
            ValueError: Re-raised after session cleanup if initialization fails due to a value error.
        """
        if force and self.session and not self.session.closed:
            await self.session.close()
            self.session = None

        if self.session is None:
            self.session = self._create_client_session()
            try:
                self.request_executor.set_session(self.session)
                self._initialize_api_clients()
                self._initialize_year_search_coordinator()
            except (TypeError, ValueError, AttributeError, RuntimeError):
                # Clean up session on initialization failure to prevent resource leak
                if self.session and not self.session.closed:
                    await self.session.close()
                self.session = None
                # Clear request executor's session reference to prevent stale session usage
                self.request_executor.set_session(None)
                raise

            forced_text = " (forced)" if force else ""
            self.console_logger.info(
                "External API session initialized with User-Agent: %s%s",
                self.user_agent,
                forced_text,
            )
            self.console_logger.debug("API clients initialized")

            # Mark as initialized
            self._initialized = True

    def _create_client_session(self) -> aiohttp.ClientSession:
        """Create a new aiohttp ClientSession with proper SSL configuration."""
        timeout = aiohttp.ClientTimeout(total=45, connect=15, sock_connect=15, sock_read=30)

        # Use certifi for portable SSL certificate management with TLS 1.3
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        ssl_context.minimum_version = ssl.TLSVersion.TLSv1_3

        # Connection pooling settings optimized for long-running sessions (Issue #104)
        # - Removed force_close=True to enable HTTP keep-alive / connection reuse
        # - keepalive_timeout=30: Keep idle connections alive for 30 seconds
        # - enable_cleanup_closed=True: Properly cleanup SSL connections
        connector = aiohttp.TCPConnector(
            limit_per_host=CONNECTOR_LIMIT_PER_HOST,
            limit=CONNECTOR_LIMIT_TOTAL,
            keepalive_timeout=KEEPALIVE_TIMEOUT_SECONDS,
            enable_cleanup_closed=True,
            ttl_dns_cache=DNS_CACHE_TTL_SECONDS,
            ssl=ssl_context,
        )
        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }
        return aiohttp.ClientSession(timeout=timeout, connector=connector, headers=headers)

    async def close(self) -> None:
        """Close the orchestrator and clean up resources gracefully.

        This method:
        1. Waits for pending fire-and-forget tasks to complete (PENDING_TASKS_SHUTDOWN_TIMEOUT)
        2. Cancels any tasks that don't complete in time
        3. Clears the _pending_tasks set
        4. Logs API statistics
        5. Closes the HTTP session
        """
        # Wait for pending tasks with timeout
        if self._pending_tasks:
            self.console_logger.debug(
                "Waiting for %d pending tasks to complete...",
                len(self._pending_tasks),
            )
            done, pending = await asyncio.wait(
                self._pending_tasks,
                timeout=PENDING_TASKS_SHUTDOWN_TIMEOUT,
                return_when=asyncio.ALL_COMPLETED,
            )
            # Mark done set as intentionally unused (we only need pending for cancellation)
            _ = done

            # Cancel any tasks that didn't complete in time
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

            self._pending_tasks.clear()

        if self.session is None or self.session.closed:
            return

        # Log API statistics before closing
        self.console_logger.info("--- API Call Statistics ---")
        total_api_calls = 0
        total_api_time = 0.0
        for api_name, limiter in self.rate_limiters.items():
            stats = limiter.get_stats()
            durations = self.api_call_durations.get(api_name, [])
            avg_duration = sum(durations) / max(1, len(durations)) if durations else 0.0
            total_api_calls += stats["total_requests"]
            total_api_time += sum(durations)
            self.console_logger.info(
                "API: %-12s | Requests: %-5d | Avg Wait: %.3fs | Avg Duration: %.3fs",
                api_name.title(),
                stats["total_requests"],
                stats["avg_wait_time"],
                avg_duration,
            )

        if total_api_calls > 0:
            avg_total_duration = total_api_time / total_api_calls
            self.console_logger.info(
                "Total API Calls: %d, Average Call Duration: %.3fs",
                total_api_calls,
                avg_total_duration,
            )
        else:
            self.console_logger.info("No API calls were made during this session.")
        self.console_logger.info("---------------------------")

        await self.session.close()
        self.console_logger.info("%s session closed", LogFormat.entity("ExternalApiOrchestrator"))

    async def _make_api_request(
        self,
        api_name: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers_override: dict[str, str] | None = None,
        max_retries: int | None = None,
        base_delay: float | None = None,
        timeout_override: float | None = None,
    ) -> dict[str, Any] | None:
        """Make an API request with rate limiting, error handling, and retry logic.

        Delegates to ApiRequestExecutor for HTTP handling: returns the answer, None for HTTP 404, and raises
        ApiRequestError when the request failed.
        """
        return await self.request_executor.execute_request(
            api_name=api_name,
            url=url,
            params=params,
            headers_override=headers_override,
            max_retries=max_retries,
            base_delay=base_delay,
            timeout_override=timeout_override,
        )

    async def _safe_mark_for_verification(
        self,
        artist: str,
        album: str,
        *,
        reason: str = "no_year_found",
        metadata: dict[str, Any] | None = None,
        fire_and_forget: bool = False,
        recheck_days: int | None = None,
    ) -> None:
        """Safely mark an album for verification, optionally as fire-and-forget."""
        if not self.pending_verification_service:
            self.error_logger.warning(
                "Pending verification service not initialized - cannot mark '%s - %s' for verification. Check dependency injection configuration.",
                artist,
                album,
            )
            return
        try:
            if fire_and_forget:
                # Create a background task that won't block
                task = asyncio.create_task(
                    self.pending_verification_service.mark_for_verification(
                        artist=artist,
                        album=album,
                        reason=reason,
                        metadata=metadata,
                        recheck_days=recheck_days,
                    ),
                )
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)
                self.console_logger.debug(
                    "Queued verification for '%s - %s' (fire-and-forget)",
                    artist,
                    album,
                )
            else:
                # Direct await
                await self.pending_verification_service.mark_for_verification(
                    artist=artist,
                    album=album,
                    reason=reason,
                    metadata=metadata,
                    recheck_days=recheck_days,
                )
                self.console_logger.debug("Marked '%s - %s' for verification", artist, album)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as e:
            self.error_logger.warning("Failed to mark '%s - %s' for verification: %s", artist, album, e)

    async def _safe_remove_from_pending(self, artist: str, album: str) -> None:
        """Safely remove an album from the pending verification queue."""
        if not self.pending_verification_service:
            self.error_logger.warning(
                "Pending verification service not initialized - cannot remove '%s - %s' from pending. Check dependency injection configuration.",
                artist,
                album,
            )
            return
        try:
            await self.pending_verification_service.remove_from_pending(artist=artist, album=album)
            self.console_logger.debug("Removed '%s - %s' from pending verification", artist, album)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as e:
            self.error_logger.warning(
                "Failed to remove '%s - %s' from pending verification: %s",
                artist,
                album,
                e,
            )

    async def _get_attempt_count(self, artist: str, album: str) -> int:
        """Get current verification attempt count for an album.

        Args:
            artist: Artist name
            album: Album name

        Returns:
            Number of verification attempts made (0 if not tracked or service unavailable).

        """
        if not self.pending_verification_service:
            return 0
        try:
            return await self.pending_verification_service.get_attempt_count(artist=artist, album=album)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as e:
            self.error_logger.warning(
                "Failed to get attempt count for '%s - %s': %s",
                artist,
                album,
                e,
            )
            return 0

    @staticmethod
    def _count_prerelease_tracks(tracks: list[dict[str, str]]) -> int:
        """Count tracks marked as prerelease."""
        return sum(track.get("track_status", "").lower() == "prerelease" for track in tracks)

    def _compute_future_year_stats(
        self,
        tracks: list[dict[str, str]],
        current_year: int,
    ) -> tuple[int, int, bool, bool]:
        """Calculate future-year related statistics."""
        future_year_count = 0
        max_year = 0
        unparseable_year_count = 0
        for track in tracks:
            if year := track.get("year"):
                try:
                    year_int = int(year)
                except (ValueError, TypeError):
                    unparseable_year_count += 1
                    continue
                if year_int > current_year:
                    future_year_count += 1
                    max_year = max(max_year, year_int)
        if unparseable_year_count:
            self.console_logger.debug(
                "Skipped %d tracks with unparseable year values during future-year analysis",
                unparseable_year_count,
            )

        total_tracks = len(tracks)
        ratio_triggered = future_year_count > 0 and future_year_count >= total_tracks * 0.5 if total_tracks else False
        significant = max_year > 0 and (max_year - current_year) > self.future_year_threshold
        return future_year_count, max_year, ratio_triggered, significant

    @staticmethod
    def _is_prerelease_album(
        prerelease_count: int,
        ratio_triggered: bool,
        significant_future_year: bool,
    ) -> bool:
        """Determine if album should be treated as prerelease."""
        return prerelease_count > 0 or (ratio_triggered and significant_future_year)

    def _handle_prerelease_album(
        self,
        artist: str,
        album: str,
        *,
        current_library_year: str,
        prerelease_count: int,
        future_year_count: int,
        max_future_year: int,
        total_tracks: int,
    ) -> None:
        """Log and mark prerelease albums for verification."""
        self.console_logger.info(
            "Album '%s - %s' detected as prerelease (%d prerelease tracks, %d future year tracks). Keeping current year: %s",
            artist,
            album,
            prerelease_count,
            future_year_count,
            current_library_year or "N/A",
        )

        metadata: dict[str, Any] = {
            "track_count": str(total_tracks),
            "future_year_threshold": str(self.future_year_threshold),
        }
        if max_future_year > 0:
            metadata["expected_year"] = str(max_future_year)

        task = asyncio.create_task(
            self._safe_mark_for_verification(
                artist,
                album,
                reason="prerelease",
                metadata=metadata,
                fire_and_forget=True,
                recheck_days=self.prerelease_recheck_days,
            ),
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def _log_future_year_within_threshold(self, artist: str, album: str) -> None:
        """Log debug message when future years are detected but under threshold."""
        self.console_logger.debug(
            "Future year detected for '%s - %s' but within threshold (%d year(s)); proceeding with update",
            artist,
            album,
            self.future_year_threshold,
        )

    async def get_catalog_release(
        self, artist: str, titles: tuple[str, str], *, year: str, track_names: tuple[str, ...], library_tracks: tuple[CatalogTrack, ...] = ()
    ) -> CatalogRelease | None:
        """Return the first catalog's identity evidence that confirms the settled library group.

        Args:
            artist: Full album credit.
            titles: The two pending titles to confirm.
            year: Already confirmed library year.
            track_names: All tracks in the settled library group.
            library_tracks: Optional full tracklist for checking alternate editions and durations.

        Returns:
            A confirmed release with the same year and track names, if any enabled catalog has one.

        """
        for provider, client in (("itunes", self.applemusic_client), ("discogs", self.discogs_client), ("musicbrainz", self.musicbrainz_client)):
            if provider == "discogs" and not self.discogs_token:
                continue
            try:
                evidence = await client.get_catalog_release(artist, titles)
                if (
                    evidence is not None
                    and evidence.matches_library(year, track_names)
                    and (not library_tracks or tracklist_bonus(library_tracks, evidence.tracklist, whole_seconds=provider == "discogs"))
                ):
                    return evidence
                if (
                    provider == "itunes"
                    and library_tracks
                    and (fallback := await self.applemusic_client.confirm_catalog_tracklist(artist, titles, year=year, tracks=library_tracks))
                ):
                    return fallback
            except ApiRequestError as error:
                self.console_logger.warning("Could not confirm %s identity for '%s' with titles %s: %s", provider, artist, titles, error)
        return None

    async def get_album_year(
        self,
        artist: str,
        album: str,
        current_library_year: str | None = None,
        *,
        update_pending: bool = True,
        tracklist: LibraryTracklist = (),
        planned_release_only: bool = False,
    ) -> YearLookupResult:
        """Determine the original release year for an album using optimized API calls and revised scoring.

        A lookup that no provider answered lets the coordinator's YearLookupUnavailableError through: the year is unknown, so
        neither the library year nor a verification mark stands in for it.

        Args:
            artist: Artist name
            album: Album name
            current_library_year: Year currently stored in the library for this album
            update_pending: Whether the lookup owns updates to the pending queue
            tracklist: Library tracks or an async reader used for competing years
            planned_release_only: Confirm a date on or after today without ranking released years or updating the queue.

        Returns:
            Tuple of (year or confirmed planned release, is_definitive, confidence_score, year_scores)
            year_scores: dict mapping each year found by APIs to its max score

        Raises:
            YearLookupFailedError: The search could not be set up or failed with an error, so the album waits for the next run
        """
        # Initialize and prepare inputs
        try:
            inputs = await self._initialize_year_search(artist, album, current_library_year)
            if not inputs:
                return None, False, 0, {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            # Logged whatever the debug flags; the caller leaves the album for the next run
            self.error_logger.exception("Year search setup failed for '%s - %s'", artist, album)
            self.console_logger.warning(
                "Year search setup failed for '%s - %s' (%s); traceback in the error log", artist, album, type(error).__name__, extra=PLAIN_TEXT
            )
            message = f"Year search setup failed for '{artist} - {album}' ({type(error).__name__})"
            raise YearLookupFailedError(message) from error

        artist_norm, album_norm, log_artist, log_album, artist_context = inputs

        # Main processing
        try:
            if planned_release_only:
                scheduled_candidates = await self._fetch_all_api_results(
                    artist_norm, album_norm, artist_context, log_artist, log_album, planned_release_only=True
                )
                return await self._discover_planned_release(scheduled_candidates, artist_norm, album, artist_context)

            all_releases = await self._fetch_all_api_results(artist_norm, album_norm, artist_context, log_artist, log_album)
            if not all_releases:
                return await self._handle_no_results(artist, album, log_artist=log_artist, log_album=log_album, update_pending=update_pending)

            return await self._process_api_results(
                all_releases,
                artist=artist,
                album=album,
                log_artist=log_artist,
                log_album=log_album,
                current_library_year=current_library_year,
                update_pending=update_pending,
                tracklist=tracklist,
            )

        except (ApiRequestError, aiohttp.ClientError, TimeoutError, ValueError, KeyError, RuntimeError) as error:
            self.console_logger.warning(
                "Year lookup failed for '%s - %s' (%s); traceback in the error log", log_artist, log_album, type(error).__name__, extra=PLAIN_TEXT
            )
            self._handle_year_search_error(log_artist, log_album, error)

    async def _initialize_year_search(
        self, artist: str, album: str, current_library_year: str | None
    ) -> tuple[str, str, str, str, ArtistContext] | None:
        """Initialize year search with logging and context setup."""
        if debug.year:
            self.console_logger.info("get_album_year called with artist='%s' album='%s'", artist, album)

        # Debug mode for script-specific text processing
        script_type = detect_primary_script(artist)
        if script_type not in {ScriptType.LATIN, ScriptType.UNKNOWN}:
            self._log_script_debug(script_type)

        # Normalize inputs
        artist_norm, album_norm, log_artist, log_album = self._prepare_search_inputs(artist, album)

        # Log initialization
        self._log_search_initialization(log_artist, log_album, current_library_year, artist_norm, album_norm)

        # Get artist context
        artist_context = await self._setup_artist_context(artist_norm, log_artist)

        return artist_norm, album_norm, log_artist, log_album, artist_context

    def _log_script_debug(self, script_type: ScriptType) -> None:
        """Log debug information for script-specific text processing."""
        if not debug.api:
            return

        self.console_logger.info("Processing %s artist", script_type.value)
        self.console_logger.info(
            "Token status: Discogs=%s",
            "LOADED" if self.discogs_token else "MISSING",
        )

        # Get script-specific API priorities from config
        script_api_priorities = self.config.year_retrieval.script_api_priorities
        default_priority = script_api_priorities.get("default")
        script_priority = script_api_priorities.get(script_type.value, default_priority)
        primary_apis = script_priority.primary if script_priority else ["musicbrainz"]
        self.console_logger.info("Primary APIs for %s: %s", script_type.value, primary_apis)

    def _log_search_initialization(
        self, log_artist: str, log_album: str, current_library_year: str | None, artist_norm: str, album_norm: str
    ) -> None:
        """Log search initialization details."""
        if not debug.year:
            return

        self.console_logger.info("Starting normalization...")
        self.console_logger.info("Normalization complete: artist_norm='%s' album_norm='%s'", artist_norm, album_norm)
        self.console_logger.info(
            "Starting year determination: artist='%s' album='%s' current_library_year='%s' current_system_year=%d",
            log_artist,
            log_album,
            current_library_year or "None",
            self.current_year,
        )
        self.console_logger.info(
            "Searching for original release year: '%s - %s' (current: %s)",
            log_artist,
            log_album,
            current_library_year or "none",
        )

    def _handle_year_search_error(self, log_artist: str, log_album: str, error: Exception) -> NoReturn:
        """Log an unexpected search error and leave the lookup unavailable: a failure is no verdict on the album.

        Args:
            log_artist: Artist name formatted for logging
            log_album: Album name formatted for logging
            error: The error that ended the search

        Raises:
            YearLookupFailedError: Always, so the caller retries the album on the next run
        """
        self.error_logger.exception("Unexpected error in get_album_year for '%s - %s'", log_artist, log_album)
        message = f"Year lookup failed for '{log_artist} - {log_album}' ({type(error).__name__})"
        raise YearLookupFailedError(message) from error

    @staticmethod
    def _prepare_search_inputs(artist: str, album: str) -> tuple[str, str, str, str]:
        """Prepare the names the search asks for (see search_names) and the names its logs show."""
        artist_norm, album_norm = search_names(artist, album)

        log_artist = artist if artist != artist_norm else artist_norm
        log_album = album if album != album_norm else album_norm
        return artist_norm, album_norm, log_artist, log_album

    @staticmethod
    def _parse_activity_period(activity_result: tuple[int | None, int | None] | None) -> tuple[int | None, int | None]:
        """Parse activity period result into start/end years."""
        if not activity_result or len(activity_result) != ACTIVITY_PERIOD_TUPLE_LENGTH:
            return None, None
        start_year_val, end_year_val = activity_result
        start_year = int(start_year_val) if start_year_val else None
        end_year = int(end_year_val) if end_year_val else None
        return start_year, end_year

    def _log_activity_period(self, start_year: int | None, end_year: int | None) -> None:
        """Log the artist activity period."""
        activity_log = f"({start_year or '?'} - {end_year or 'present'})" if start_year or end_year else "(activity period unknown)"
        self.console_logger.info("Artist activity period context: %s", activity_log)

    async def _setup_artist_context(self, artist_norm: str, log_artist: str) -> ArtistContext:
        """Gather the artist's activity period and region for scoring this search's releases."""
        # A region lookup that fails after the period arrived still leaves the period to score with
        period: ArtistPeriodContext | None = None
        try:
            # Get artist's activity period for context (cached)
            if debug.year:
                self.console_logger.info("Fetching artist activity period for '%s'...", artist_norm)
            activity_result = await self.musicbrainz_client.get_artist_activity_period(artist_norm)
            if debug.year:
                self.console_logger.info("Activity period result: %s", activity_result)

            start_year, end_year = self._parse_activity_period(activity_result)

            period = ArtistPeriodContext(start_year=start_year, end_year=end_year)
            self._log_activity_period(start_year, end_year)

            # Get the artist's likely region for scoring context (cached)
            artist_region = await self.musicbrainz_client.get_artist_region(artist_norm)
            if artist_region:
                self.console_logger.info("Artist region context: %s", artist_region.upper())

            return ArtistContext(region=str(artist_region) if artist_region else None, period=period)

        except (ApiRequestError, OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as context_err:
            self.error_logger.warning("Error fetching artist context for '%s': %s", log_artist, context_err, exc_info=context_err)
            return ArtistContext(period=period)

    async def _fetch_all_api_results(
        self,
        artist_norm: str,
        album_norm: str,
        artist_context: ArtistContext,
        log_artist: str,
        log_album: str,
        *,
        planned_release_only: bool = False,
    ) -> list[ScoredRelease]:
        """Fetch scored releases from all API providers with script-aware logic."""
        return await self.year_search_coordinator.fetch_all_api_results(
            artist_norm, album_norm, artist_context, log_artist, log_album, planned_release_only=planned_release_only
        )

    async def _discover_planned_release(self, releases: list[ScoredRelease], artist: str, album: str, context: ArtistContext) -> YearLookupResult:
        """Confirm a date, looking beyond same-title singles when the title search falls short."""
        today = dt.now(UTC).date()
        planned, confidence = select_planned_release(releases, album, today, date_only=True)
        if planned is None:
            records = await self.applemusic_client.lookup_artist_releases(artist, album, f"{artist} {album}")
            artist_releases = self.applemusic_client.score_records(records, artist, album, context)
            planned, confidence = select_planned_release([*releases, *artist_releases], album, today, date_only=True)
        if planned is None:
            self.console_logger.info("No confirmed planned date for '%s - %s'", artist, album)
            return None, False, 0, {}
        return planned, True, confidence, {planned.year: confidence}

    async def _handle_no_results(
        self, artist: str, album: str, *, log_artist: str, log_album: str, update_pending: bool = True
    ) -> tuple[str | None, bool, int, dict[str, int]]:
        """Mark an album no provider has data for and report no answer; the library year is a hint, never the verdict.

        Args:
            artist: Artist name
            album: Album name
            log_artist: Artist name formatted for logging
            log_album: Album name formatted for logging
            update_pending: Whether the lookup owns updates to the pending queue

        Returns:
            Tuple of (year, is_definitive, confidence_score, year_scores), all empty
        """
        self.console_logger.warning("No release data found from any API for '%s - %s'", log_artist, log_album)
        if update_pending:
            await self._safe_mark_for_verification(artist, album)
        return None, False, 0, {}

    async def _score_tracklists(self, released: list[ScoredRelease], library: tuple[CatalogTrack, ...], years: set[str]) -> list[ScoredRelease]:
        """Enrich close year candidates by concrete release, without changing cached records."""
        clients: dict[str, AppleMusicClient | DiscogsClient | MusicBrainzClient] = {
            "itunes": self.applemusic_client,
            "musicbrainz": self.musicbrainz_client,
        }
        if self.discogs_token:
            clients["discogs"] = self.discogs_client
        scored = released.copy()
        for index in _tracklist_candidates(released, years):
            release = released[index]
            provider = release["source"] or ""
            if (client := clients.get(provider)) is None:
                continue
            try:
                if release.get("catalog_release_id"):
                    catalog = await client.get_release_tracklist(release)
                elif artist := release["artist"]:
                    # A legacy result can corroborate its own year if the catalog still identifies one edition.
                    title = release["title"]
                    evidence = await client.get_catalog_release(artist, (title, title))
                    catalog = evidence.tracklist if evidence is not None and evidence.year == release["year"] else None
                else:
                    continue
            except ApiRequestError as error:
                self.console_logger.warning("Could not compare %s tracklist for '%s' (%s): %s", provider, release["title"], release["year"], error)
                continue
            if catalog and (bonus := tracklist_bonus(library, catalog, whole_seconds=provider == "discogs")):
                scored[index] = ScoredRelease(**{**release, "score": release["score"] + bonus})
                self.console_logger.debug("%s tracklist confirmed '%s' (%s), +%d points", provider, release["title"], release["year"], bonus)
        return scored

    async def _process_api_results(
        self,
        all_releases: list[ScoredRelease],
        *,
        artist: str,
        album: str,
        log_artist: str,
        log_album: str,
        current_library_year: str | None,
        update_pending: bool = True,
        tracklist: LibraryTracklist = (),
    ) -> YearLookupResult:
        """Process API results and determine the best release year.

        Args:
            all_releases: Scored releases collected from all API providers
            artist: Artist name
            album: Album name
            log_artist: Artist name formatted for logging
            log_album: Album name formatted for logging
            current_library_year: Year currently stored in the library for this album
            update_pending: Whether the lookup owns updates to the pending queue
            tracklist: Library tracks or an async reader used for competing years

        Returns:
            Tuple of (year or confirmed planned release, is_definitive, confidence_score, year_scores)
            year_scores: dict mapping each year found by APIs to its max score
        """
        today = dt.now(UTC).date()
        released = [release for release in all_releases if (parse_release_date(release.get("release_date")) or today) <= today]
        year_scores = self.year_score_resolver.aggregate_year_scores(released)
        if tracklist and len(year_scores) > 1:
            library = tracklist if isinstance(tracklist, tuple) else await tracklist()
            if library:
                released = await self._score_tracklists(released, library, set(year_scores))
                year_scores = self.year_score_resolver.aggregate_year_scores(released)

        if not year_scores:
            planned, confidence = select_planned_release(all_releases, album, today)
            if planned is not None:
                self.console_logger.info("Confirmed planned date %s for '%s - %s'", planned.release_date.isoformat(), log_artist, log_album)
                return planned, True, confidence, {planned.year: confidence}
            self.console_logger.warning(
                "No valid years found for '%s - %s' (%d releases processed)",
                log_artist,
                log_album,
                len(all_releases) if all_releases else 0,
            )
            if update_pending:
                await self._safe_mark_for_verification(artist, album)
            return None, False, 0, {}

        # Determine the best year and definitive status using YearScoreResolver
        best_year, is_definitive, confidence_score = self.year_score_resolver.select_best_year(
            year_scores,
            all_releases=released,
            existing_year=current_library_year,
        )

        self.console_logger.info("Selected year: %s. Definitive? %s (confidence: %d%%)", best_year, is_definitive, confidence_score)

        # Convert year_scores from list of scores to max score per year
        max_year_scores: dict[str, int] = {year: max(scores) for year, scores in year_scores.items()}
        if not update_pending:
            return best_year, is_definitive, confidence_score, max_year_scores

        # Rule 1: Trust matching years - if API year matches existing year, skip verification
        # Even with low confidence, a match confirms the existing year is correct
        if best_year and current_library_year and best_year == current_library_year:
            self.console_logger.debug(
                "Year matches existing (%s) for '%s - %s', trusting match",
                best_year,
                log_artist,
                log_album,
            )
            await self._safe_remove_from_pending(artist, album)
        elif not is_definitive:
            # Rule 2: Check attempt count for escalation before marking
            attempt_count = await self._get_attempt_count(artist, album)

            if attempt_count >= MAX_VERIFICATION_ATTEMPTS:
                # Escalation: After N attempts, accept best result if available.
                # select_best_year returns "" (never None) when no usable year survives
                # scoring, so an emptiness check is required to reach the else branch.
                if best_year:
                    self.console_logger.warning(
                        "Verification limit reached for '%s - %s'. Accepting year %s after %d attempts",
                        log_artist,
                        log_album,
                        best_year,
                        attempt_count,
                    )
                    await self._safe_remove_from_pending(artist, album)
                else:
                    # No usable result after N attempts - log as unresolvable
                    self.console_logger.warning(
                        "Verification unresolvable for '%s - %s' after %d attempts, no API result",
                        log_artist,
                        log_album,
                        attempt_count,
                    )
                    # Don't mark again - it's already in pending with attempt count
            else:
                # Under the limit - mark for verification (the attempt count goes up once the recheck is due)
                await self._safe_mark_for_verification(artist, album)
        else:
            await self._safe_remove_from_pending(artist, album)

        return best_year, is_definitive, confidence_score, max_year_scores

    def _score_release_wrapper(
        self,
        release: dict[str, Any],
        artist_norm: str,
        album_norm: str,
        artist_context: ArtistContext,
        source: str = "unknown",
    ) -> int:
        """Score a provider release using the shared release scorer."""
        return int(self.release_scorer.score_original_release(release, artist_norm, album_norm, artist_context=artist_context, source=source))

    async def get_artist_activity_period(
        self,
        artist_norm: str,
    ) -> tuple[int | None, int | None]:
        """Retrieve the period of activity for an artist from MusicBrainz.

        This method delegates to the MusicBrainz client.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Tuple of (start_year, end_year) as integers or (None, None) if not found

        """
        # Delegate to MusicBrainz client
        activity_period = await self.musicbrainz_client.get_artist_activity_period(artist_norm)

        # Convert string years to integers to match protocol
        def safe_int(val: str | None) -> int | None:
            """Convert string to int, returning None for invalid or empty values."""
            if not val:
                return None
            try:
                return int(val)
            except ValueError:
                return None

        return safe_int(activity_period[0]), safe_int(activity_period[1])

    async def get_artist_start_year(self, artist_norm: str) -> int | None:
        """Get artist's career start year with caching and fallback.

        Uses MusicBrainz as primary source, iTunes as fallback.
        Results are cached in GenericCacheService.

        Args:
            artist_norm: Normalized artist name

        Returns:
            Artist's career start year, or None if not found

        Cache TTL:
            - Positive result: 1 year (31,536,000 seconds)
            - Negative result: 1 day (86,400 seconds)

        """
        cache_key = f"artist_start_year:{artist_norm}"

        # 1. Check cache first
        cached = self.cache_service.generic_service.get(cache_key)
        if cached is not None:
            # -1 is sentinel for "not found" (None can't be cached directly)
            if cached == -1:
                self.console_logger.debug(
                    "[orchestrator] Artist start year cache hit (negative): %s",
                    artist_norm,
                )
                return None
            # Ensure cached value is convertible to int
            if not isinstance(cached, (int, str)):
                self.console_logger.warning(
                    "[orchestrator] Invalid cached artist start year type for '%s': %s",
                    artist_norm,
                    type(cached).__name__,
                )
                return None
            cached_year = int(cached)
            self.console_logger.debug(
                "[orchestrator] Artist start year cache hit: %s → %d",
                artist_norm,
                cached_year,
            )
            return cached_year

        # 2. Try MusicBrainz (primary source), then iTunes as the fallback
        # A failed lookup leaves the year unknown, not absent: caching -1 would switch off the plausibility checks for a day
        musicbrainz_failed = False
        try:
            begin_year, _ = await self.get_artist_activity_period(artist_norm)
        except ApiRequestError as error:
            self.console_logger.debug("[orchestrator] MusicBrainz artist start year unavailable for %s: %s", artist_norm, error)
            begin_year, musicbrainz_failed = None, True

        if begin_year:
            self.cache_service.generic_service.set(cache_key, begin_year, ttl=31536000)
            self.console_logger.debug(
                "[orchestrator] Artist start year from MusicBrainz: %s → %d",
                artist_norm,
                begin_year,
            )
            return begin_year

        # 3. Fallback to iTunes
        try:
            itunes_year = await self.applemusic_client.get_artist_start_year(artist_norm)
        except ApiRequestError as error:
            self.console_logger.debug("[orchestrator] iTunes artist start year unavailable for %s: %s", artist_norm, error)
            return None
        if itunes_year:
            self.cache_service.generic_service.set(cache_key, itunes_year, ttl=31536000)
            self.console_logger.debug(
                "[orchestrator] Artist start year from iTunes (fallback): %s → %d",
                artist_norm,
                itunes_year,
            )
            return itunes_year

        if musicbrainz_failed:
            return None

        # 4. Cache negative result with shorter TTL
        self.cache_service.generic_service.set(cache_key, -1, ttl=86400)
        self.console_logger.debug(
            "[orchestrator] Artist start year not found, caching negative: %s",
            artist_norm,
        )
        return None


# Factory function for easy instantiation
def create_external_api_orchestrator(
    *,
    config: AppConfig,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
    analytics: Analytics,
    cache_service: CacheOrchestrator,
    pending_verification_service: PendingVerificationService,
) -> ExternalApiOrchestrator:
    """Create the configured ExternalApiOrchestrator instance.

    Args:
        config: Typed application configuration
        console_logger: Logger for general output
        error_logger: Logger for error messages and warnings
        analytics: Analytics service for performance tracking
        cache_service: Service for caching API responses
        pending_verification_service: Service for managing verification queue

    Returns:
        The configured ExternalApiOrchestrator instance

    """
    return ExternalApiOrchestrator(
        config=config,
        console_logger=console_logger,
        error_logger=error_logger,
        analytics=analytics,
        cache_service=cache_service,
        pending_verification_service=pending_verification_service,
    )
