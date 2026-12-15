"""Dependency Injection Container Module.

Manages the lifecycle and dependency relationships between application services.
Centralizes service initialization, configuration, and proper shutdown procedures.
Provides access to configured service instances including loggers, analytics,
API clients, and core application components. Handles circular imports and
asynchronous resource management.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

import yaml

from core.core_config import load_config, validate_api_auth
from core.dry_run import DryRunAppleScriptClient
from core.logger import LogFormat, shorten_path
from core.models.album_type import configure_patterns as configure_album_patterns
from core.retry_handler import DatabaseRetryHandler, RetryPolicy
from metrics.analytics import Analytics, LoggerContainer

from .api.orchestrator import ExternalApiOrchestrator, create_external_api_orchestrator
from .apple.applescript_client import AppleScriptClient
from .cache.orchestrator import CacheOrchestrator
from .cache.snapshot import LibrarySnapshotService
from .pending_verification import PendingVerificationService
from .year_locks import YearLockService

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable

    from core.logger import SafeQueueListener
    from core.models.protocols import AppleScriptClientProtocol
    from core.models.track_models import AppConfig

T = TypeVar("T")


class InitializableService(Protocol):
    """Protocol for services that can be initialized.

    Note: Services may have different initialize signatures,
    handled dynamically by _initialize_service method.
    """

    def initialize(self, *args: Any, **kwargs: Any) -> Awaitable[None]:
        """Initialize the service."""
        ...


class DependencyContainer:
    """Dependency injection container for the application.

    This class manages the lifecycle and dependencies of all services in the application.

    Args:
        config_path: Path to the configuration file
        console_logger: Logger for console output
        error_logger: Logger for error messages
        analytics_logger: Logger for analytics events
        db_verify_logger: Logger for database verification operations
        logging_listener: Optional queue listener for logging
        dry_run: Whether to run in dry-run mode (no changes made)
        skip_api_validation: Whether to skip API auth validation (for non-API commands)
        fresh_preview: Use empty memory-only caches and bypass the on-disk snapshot during a dry run.

    """

    def __init__(
        self,
        config_path: str,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        analytics_logger: logging.Logger,
        db_verify_logger: logging.Logger,
        *,
        logging_listener: SafeQueueListener | None = None,
        dry_run: bool = False,
        skip_api_validation: bool = False,
        fresh_preview: bool = False,
    ) -> None:
        # Initialize logger properties first
        self._console_logger = console_logger
        self._error_logger = error_logger
        self._analytics_logger = analytics_logger
        self._db_verify_logger = db_verify_logger
        self._listener = logging_listener

        # Initialize service references
        self._config_path = config_path
        self._app_config: AppConfig | None = None
        self._analytics: Analytics | None = None
        self._apple_script_client: AppleScriptClient | None = None
        self._ap_client: AppleScriptClientProtocol | None = None
        self._cache_service: CacheOrchestrator | None = None
        self._library_snapshot_service: LibrarySnapshotService | None = None
        self._pending_verification_service: PendingVerificationService | None = None
        self._year_lock_service: YearLockService | None = None
        self._api_orchestrator: ExternalApiOrchestrator | None = None
        self._retry_handler: DatabaseRetryHandler | None = None
        self._dry_run = dry_run
        self._skip_api_validation = skip_api_validation
        self._fresh_preview = dry_run and fresh_preview

    @property
    def dry_run(self) -> bool:
        """Whether the application runs in dry-run mode."""
        return self._dry_run

    @property
    def fresh_preview(self) -> bool:
        """Whether to use temporary state and save only the preview report."""
        return self._fresh_preview

    @property
    def app_config(self) -> AppConfig:
        """Validated application configuration; raises if not yet loaded."""
        if self._app_config is None:
            msg = "AppConfig not loaded — call initialize() first"
            raise RuntimeError(msg)
        return self._app_config

    @property
    def config_path(self) -> Path:
        """Resolved path to the configuration file."""
        return Path(self._config_path)

    @property
    def analytics(self) -> Analytics:
        """Initialized analytics tracker; raises if not yet initialized."""
        if self._analytics is None:
            msg = "Analytics service not initialized"
            raise RuntimeError(msg)
        return self._analytics

    @property
    def ap_client(self) -> AppleScriptClientProtocol:
        """Initialized AppleScript client; raises if not yet initialized."""
        if self._ap_client is None:
            msg = "AppleScript client not initialized"
            raise RuntimeError(msg)
        return self._ap_client

    @property
    def cache_service(self) -> CacheOrchestrator:
        """Initialized cache orchestrator; raises if not yet initialized."""
        if self._cache_service is None:
            msg = "Cache service not initialized"
            raise RuntimeError(msg)
        return self._cache_service

    @property
    def library_snapshot_service(self) -> LibrarySnapshotService:
        """Initialized snapshot service; raises if not yet initialized."""
        if self._library_snapshot_service is None:
            msg = "Library snapshot service not initialized"
            raise RuntimeError(msg)
        return self._library_snapshot_service

    @property
    def pending_verification_service(self) -> PendingVerificationService:
        """Initialized verification service; raises if not yet initialized."""
        if self._pending_verification_service is None:
            msg = "Pending verification service not initialized"
            raise RuntimeError(msg)
        return self._pending_verification_service

    @property
    def year_lock_service(self) -> YearLockService:
        """Initialized year lock service; raises if not yet initialized."""
        if self._year_lock_service is None:
            msg = "Year lock service not initialized"
            raise RuntimeError(msg)
        return self._year_lock_service

    @property
    def external_api_service(self) -> ExternalApiOrchestrator:
        """Initialized API orchestrator; raises if not yet initialized."""
        if self._api_orchestrator is None:
            msg = "External API orchestrator not initialized"
            raise RuntimeError(msg)
        return self._api_orchestrator

    @property
    def retry_handler(self) -> DatabaseRetryHandler:
        """Initialized retry handler; raises if not yet initialized."""
        if self._retry_handler is None:
            msg = "Retry handler not initialized"
            raise RuntimeError(msg)
        return self._retry_handler

    @property
    def console_logger(self) -> logging.Logger:
        """Logger for user-facing console output."""
        return self._console_logger

    @property
    def error_logger(self) -> logging.Logger:
        """Logger for error diagnostics."""
        return self._error_logger

    @property
    def analytics_logger(self) -> logging.Logger:
        """Logger for analytics event recording."""
        return self._analytics_logger

    @property
    def db_verify_logger(self) -> logging.Logger:
        """Logger for database verification operations."""
        return self._db_verify_logger

    async def _initialize_service(
        self,
        service: InitializableService | None,
        service_name: str,
        *,
        force: bool = False,
        **kwargs: Any,
    ) -> None:
        """Initialize a service instance.

        This helper detects whether the target object exposes an ``initializing``
        coroutine or synchronous method, times its execution, injects optional
        keyword arguments, and logs any failure with useful context.

        Args:
            service: The service instance to initialize.
            service_name: Human-readable name for logging purposes.
            force: If *True* and the target ``initialize``
                signature accepts a ``force`` flag, it will be passed through.
            **kwargs: Additional keyword arguments forwarded to the underlying
                ``initialize`` implementation.

        Raises:
            AttributeError: If the underlying initialize call fails due to a missing attribute.
            OSError: If the underlying initialize call fails due to an OS-level error.
            RuntimeError: If the underlying initialize call fails due to a runtime error.
            TypeError: If the underlying initialize call fails due to an invalid argument type.
            ValueError: If the underlying initialize call fails due to an invalid argument value.

        """
        initialize_method = getattr(service, "initialize", None)
        if not callable(initialize_method):
            self._error_logger.warning(
                " %s instance has no initialize method",
                LogFormat.entity(service_name),
            )
            return

        self._console_logger.debug(" Initializing %s...", LogFormat.entity(service_name))
        start = time.monotonic()

        try:
            # Prepare kwargs for initialize
            init_kwargs = dict(kwargs)
            if force:
                sig = inspect.signature(initialize_method)
                if "force" in sig.parameters:
                    init_kwargs["force"] = True

            # Call the initialize method and await if it's a coroutine
            result = initialize_method(**init_kwargs)
            if asyncio.iscoroutine(result):
                await result

            elapsed = time.monotonic() - start
            self._console_logger.debug(" %s initialized in %.2fs", LogFormat.entity(service_name), elapsed)

        except (TypeError, ValueError, AttributeError, RuntimeError, OSError) as error:
            self._handle_initialization_errors(error, service_name, start)
            raise

    def _initialize_apple_script_client(self, dry_run: bool) -> None:
        """Build the AppleScript client and wrap it for dry-run commands."""
        if self._analytics is None:
            msg = "Analytics must be initialized before AppleScript client"
            raise RuntimeError(msg)

        apple_script_client = AppleScriptClient(
            self.app_config,
            self._analytics,
            self._console_logger,
            self._error_logger,
            retry_handler=self._retry_handler,
        )
        self._apple_script_client = apple_script_client
        if dry_run:
            self._ap_client = DryRunAppleScriptClient(
                apple_script_client,
                self.app_config,
                self._console_logger,
                self._error_logger,
            )
            self._console_logger.info("Dry run enabled - using %s", LogFormat.entity("DryRunAppleScriptClient"))
        else:
            self._ap_client = apple_script_client

        self._log_apple_scripts_dir(self._ap_client, dry_run)

    async def initialize(self) -> None:
        """Initialize all services with async setup requirements."""
        self._console_logger.info("Starting async initialization of services...")

        # Load configuration first
        if self._app_config is None:
            self._load_config()

        # Configure album type detection patterns from config
        configure_album_patterns(self.app_config)

        # Construct missing service instances
        analytics = self._analytics
        if analytics is None:
            loggers = LoggerContainer(
                self._console_logger,
                self._error_logger,
                self._analytics_logger,
            )
            analytics = Analytics(
                self.app_config,
                loggers,
            )
            self._analytics = analytics
        cache_service = self._cache_service
        if cache_service is None:
            cache_service = CacheOrchestrator(self.app_config, self._console_logger)
            self._cache_service = cache_service
        if self._library_snapshot_service is None:
            self._library_snapshot_service = LibrarySnapshotService(self.app_config, self._console_logger, enabled=not self._fresh_preview)
        pending_verification = self._pending_verification_service
        if pending_verification is None:
            pending_verification = PendingVerificationService(self.app_config, self._console_logger, self._error_logger, dry_run=self._dry_run)
            self._pending_verification_service = pending_verification
        if self._year_lock_service is None:
            self._year_lock_service = YearLockService(self.app_config, self._console_logger, self._error_logger)
        if self._api_orchestrator is None:
            self._api_orchestrator = create_external_api_orchestrator(
                config=self.app_config,
                console_logger=self._console_logger,
                error_logger=self._error_logger,
                analytics=analytics,
                cache_service=cache_service,
                pending_verification_service=pending_verification,
            )

        # Initialize retry handler from typed config
        if self._retry_handler is None:
            retry_cfg = self.app_config.applescript_retry
            retry_policy = RetryPolicy(
                max_retries=retry_cfg.max_retries,
                base_delay_seconds=retry_cfg.base_delay_seconds,
                max_delay_seconds=retry_cfg.max_delay_seconds,
                jitter_range=retry_cfg.jitter_range,
                operation_timeout_seconds=retry_cfg.operation_timeout_seconds,
            )
            self._retry_handler = DatabaseRetryHandler(
                logger=self._console_logger,
                default_policy=retry_policy,
            )
            self._console_logger.debug(
                "Retry handler initialized with policy: max_retries=%d, base_delay=%.1fs",
                retry_policy.max_retries,
                retry_policy.base_delay_seconds,
            )

        # Ensure the AppleScript client is instantiated
        if self._ap_client is None:
            self._initialize_apple_script_client(self._dry_run)

        # Initialize services in the correct order
        services: list[tuple[InitializableService | None, str]] = [
            (None if self._fresh_preview else self._library_snapshot_service, "Library Snapshot Service"),
            (None if self._fresh_preview else self._cache_service, "Cache Service"),
            (self._pending_verification_service, "Pending Verification Service"),
            (self._year_lock_service, "Year Lock Service"),
            (self._api_orchestrator, "API Orchestrator"),
            (self._ap_client, "AppleScript Client"),
        ]

        for service, name in services:
            if service is not None:
                await self._initialize_service(service, name)

        # Ensure the AppleScript client is initialized
        if self._ap_client is None:
            msg = "AppleScript client must be initialized"
            raise RuntimeError(msg)

        self._console_logger.info(" All services initialized successfully")

    # MusicUpdater factory removed - now created by orchestrator

    def get_analytics(self) -> Analytics:
        """Return the initialized analytics tracker; raises if not yet initialized."""
        if self._analytics is None:
            msg = "Analytics not initialized"
            raise RuntimeError(msg)
        return self._analytics

    def get_error_logger(self) -> logging.Logger:
        """Return the error diagnostics logger."""
        return self._error_logger

    def get_console_logger(self) -> logging.Logger:
        """Return the user-facing console logger."""
        return self._console_logger

    async def close(self) -> None:
        """Close all services in the correct order.

        Order: API first (to flush pending tasks), then cache (to persist data).
        This prevents API orchestrator from writing to a closed cache during shutdown.
        The AppleScript client logs its rate-limit summary before the logging listener stops.
        """
        self._console_logger.debug("Closing %s...", LogFormat.entity("DependencyContainer"))

        try:
            await self._close_services()
        finally:
            if self._apple_script_client is not None:
                self._apple_script_client.log_rate_limit_summary()

        self._console_logger.debug("%s closed.", LogFormat.entity("DependencyContainer"))

    async def _close_services(self) -> None:
        """Flush API tasks before persisting and closing the cache."""
        # 1. FIRST: Close API orchestrator (flushes pending tasks)
        if self._api_orchestrator is not None:
            if not hasattr(self._api_orchestrator, "close"):
                self._console_logger.error("API Orchestrator does not have a 'close' method. Possible interface change or initialization error.")
            else:
                try:
                    await self._api_orchestrator.close()
                    self._console_logger.debug("%s closed successfully", LogFormat.entity("ExternalApiOrchestrator"))
                except (OSError, RuntimeError, asyncio.CancelledError) as e:
                    self._console_logger.warning("Failed to close API Orchestrator: %s", e)

        # 2. THEN: Save and shutdown cache
        if self._cache_service is not None:
            try:
                if not self._fresh_preview:
                    await self._cache_service.save_all_to_disk()
                    self._console_logger.debug("Cache saved successfully")
            except (OSError, TypeError, ValueError, RuntimeError) as e:
                self._console_logger.warning("Failed to save cache: %s", e)
            finally:
                try:
                    await self._cache_service.shutdown()
                except (OSError, RuntimeError, asyncio.CancelledError) as e:
                    self._console_logger.warning("Failed to shutdown cache services: %s", e)

    def shutdown(self) -> None:
        """Clean up non-async resources and stop services."""
        self._console_logger.debug("Shutting down %s...", LogFormat.entity("DependencyContainer"))

        if self._listener is not None:
            self._console_logger.debug("Stopping logging listener...")
            self._listener.stop()
            self._listener = None
        self._console_logger.debug("%s shutdown complete.", LogFormat.entity("DependencyContainer"))

    async def _async_run(self, coro: Awaitable[T]) -> T:
        """Run a coroutine in the current event loop.

        Args:
            coro: The coroutine to execute

        Returns:
            The result of the coroutine

        Raises:
            RuntimeError: If coroutine execution fails
            asyncio.CancelledError: If the coroutine is cancelled

        """
        try:
            return await coro
        except asyncio.CancelledError:
            self._error_logger.warning("Coroutine was cancelled")
            raise
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as e:
            self._error_logger.exception("Error in async operation: %s", e)
            msg = f"Failed to execute coroutine: {e}"
            raise RuntimeError(msg) from e

    def _handle_initialization_errors(
        self,
        error: Exception,
        service_name: str,
        start_time: float,
    ) -> None:
        """Log an active service initialization failure with its traceback.

        Args:
            error: The exception that was raised
            service_name: Name of the service that failed to initialize
            start_time: When the initialization started (from time.monotonic())

        """
        elapsed = time.monotonic() - start_time
        self._error_logger.exception(
            " Failed to initialize %s after %.2fs: %s",
            LogFormat.entity(service_name),
            elapsed,
            error,
        )

    def _log_apple_scripts_dir(
        self,
        client: AppleScriptClientProtocol | None,
        is_dry_run: bool = False,
    ) -> None:
        """Log the AppleScripts directory being used.

        Args:
            client: The AppleScript client (real or dry-run)
            is_dry_run: Whether this is a dry run

        """
        if client is None:
            self._console_logger.warning(
                "AppleScript client is not initialized - cannot log scripts directory",
            )
            return

        # Get the scripts directory safely
        scripts_dir = getattr(client, "apple_scripts_dir", None)
        if not isinstance(scripts_dir, (str, Path)) or not str(scripts_dir):
            self._console_logger.warning(
                "AppleScripts directory is not configured in the client",
            )
            return

        # Convert to string if it's a Path object
        scripts_dir_str = str(scripts_dir)

        # Validate directory exists and handle permission issues gracefully
        try:
            scripts_path = Path(scripts_dir_str)
            if not scripts_path.is_dir():
                short_path = shorten_path(scripts_dir_str, self.app_config, self._error_logger)
                self._console_logger.error("AppleScripts directory does not exist: %s", short_path)
                return
        except PermissionError as exc:
            short_path = shorten_path(scripts_dir_str, self.app_config, self._error_logger)
            self._console_logger.exception("Permission denied for AppleScripts directory: %s. Error: %s", short_path, exc)
            return
        except (OSError, ValueError) as exc:
            short_path = shorten_path(scripts_dir_str, self.app_config, self._error_logger)
            self._console_logger.exception("Error checking AppleScripts directory: %s. Error: %s", short_path, exc)
            return

        # Log the directory being used with shortened path
        short_path = shorten_path(scripts_dir_str, self.app_config, self._error_logger)
        run_type = "DRY RUN - " if is_dry_run else ""
        self._console_logger.info("%sAppleScripts: %s", run_type, short_path)

    def _load_config(self) -> None:
        """Load and validate application configuration.

        Stores the validated ``AppConfig`` in ``_app_config``.

        Raises:
            FileNotFoundError: If the config file doesn't exist.
            yaml.YAMLError: If the YAML config contains syntax errors.

        """
        try:
            app_config = load_config(self._config_path)
            self._app_config = app_config
            self._console_logger.info("Configuration: [cyan]%s[/cyan]", Path(self._config_path).name)

            # Validate API auth configuration (fail-fast for API-dependent commands)
            if not self._skip_api_validation:
                validate_api_auth(app_config.year_retrieval.api_auth)

        except FileNotFoundError as e:
            short_path = Path(self._config_path).name
            self._error_logger.exception("Configuration file not found: %s", short_path)
            msg = f"Configuration file not found: {self._config_path}"
            raise FileNotFoundError(msg) from e
        except yaml.YAMLError as e:
            short_path = Path(self._config_path).name
            self._error_logger.exception("Invalid YAML in config file %s: %s", short_path, e)
            raise
