"""Dry Run Module.

This module provides a dry run simulation for cleaning and genre updates.
It defines classes that can be used by the main application to simulate
AppleScript interactions and processing logic without modifying the actual
music library.
"""

from __future__ import annotations

# Standard library imports
from typing import TYPE_CHECKING, Any

from core.models.types import AppleScriptClientProtocol

if TYPE_CHECKING:
    import logging

    from core.models.track_models import AppConfig
    from core.tracks.track_delta import TrackState

DRY_RUN_SUCCESS_MESSAGE = "Success (dry run)"


class DryRunAppleScriptClient(AppleScriptClientProtocol):
    """AppleScript client that logs actions instead of modifying the library.

    Args:
        real_client: The real AppleScript client to delegate fetch operations to
        config: Typed application configuration
        console_logger: Logger for console output
        error_logger: Logger for error output

    """

    def __init__(
        self,
        real_client: AppleScriptClientProtocol,
        config: AppConfig,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        self._real_client = real_client
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.config = config
        self.actions: list[dict[str, Any]] = []
        self.apple_scripts_dir: str | None = config.apple_scripts_dir

    async def initialize(self) -> None:
        """Initialize the DryRunAppleScriptClient.

        Delegates initialization to the underlying real client to ensure
        all fetch operations work correctly in dry-run mode.

        """
        await self._real_client.initialize()

    async def run_script(
        self,
        script_name: str,
        arguments: list[str] | None = None,
        *,
        timeout: float | None = None,
        context_artist: str | None = None,
        context_album: str | None = None,
        context_track: str | None = None,
        label: str | None = None,
    ) -> str | None:
        """Run an AppleScript by name in dry run mode.

        For 'fetch' operations, delegates to the real client to get actual tracks.
        For update operations, log the action without making any changes.

        Args:
            script_name: Name of the AppleScript to run.
            arguments: List of arguments to pass to the script.
            timeout: Optional timeout in seconds.
            context_artist: Artist name for contextual logging (optional).
            context_album: Album name for contextual logging (optional).
            context_track: Track name for contextual logging (optional).
            label: Custom label for logging (defaults to script_name).

        Returns:
            str | None: The script output if this is a fetch operation, DRY_RUN_SUCCESS_MESSAGE otherwise.

        """
        if isinstance(script_name, str) and script_name.startswith("fetch"):
            # For fetch operations, we need REAL data from Music.app
            # Apply test_artists filter if configured
            test_artists = self.config.development.test_artists

            # If test_artists is configured, and we're fetching all tracks (no args),
            # this is handled by the higher-level music_updater logic
            # Don't override here - let the calling code handle multiple test artists
            if test_artists and (not arguments or not arguments[0]):
                self.console_logger.info(
                    "DRY-RUN: Test artists configured: %s (handled by caller)",
                    test_artists,
                )
                # Don't modify arguments - let caller handle test artist iteration

            # Delegate to real client to fetch actual tracks
            result = await self._real_client.run_script(
                script_name,
                arguments,
                timeout=timeout,
                context_artist=context_artist,
                context_album=context_album,
                context_track=context_track,
                label=label,
            )
            return str(result) if result is not None else None

        # Log the dry run action without actually executing it
        self.console_logger.info(
            "DRY-RUN: Would run %s with args: %s",
            script_name,
            arguments or [],
        )
        self.actions.append({"script": script_name, "args": arguments or []})
        return str(DRY_RUN_SUCCESS_MESSAGE)

    async def fetch_tracks_by_ids(
        self,
        track_ids: list[str],
        batch_size: int = 1000,
        timeout: float | None = None,
    ) -> list[dict[str, str]]:
        """Fetch tracks by IDs - delegates to real client in dry-run mode.

        Args:
            track_ids: List of track IDs to fetch
            batch_size: Maximum number of IDs per batch (default: 1000)
            timeout: Timeout in seconds for script execution

        Returns:
            List of track dictionaries with metadata

        """
        self.console_logger.info("DRY-RUN: Fetching %d tracks by ID (delegating to real client)", len(track_ids))
        return await self._real_client.fetch_tracks_by_ids(track_ids, batch_size=batch_size, timeout=timeout)

    async def fetch_all_track_ids(self, timeout: float | None = None) -> list[str]:
        """Fetch all track IDs - delegates to real client in dry-run mode.

        Args:
            timeout: Timeout in seconds for script execution

        Returns:
            List of track ID strings

        """
        self.console_logger.info("DRY-RUN: Fetching all track IDs (delegating to real client)")
        return await self._real_client.fetch_all_track_ids(timeout=timeout)

    async def fetch_all_track_states(self, timeout: float | None = None) -> dict[str, TrackState]:
        """Fetch the year and cloud status of each indexed track in one bulk read.

        Args:
            timeout: Timeout in seconds for script execution.

        Returns:
            Library-ordered mapping from persistent IDs to track states, or an empty mapping if the read failed.

        """
        return await self._real_client.fetch_all_track_states(timeout=timeout)

    async def fetch_all_track_years(self, timeout: float | None = None) -> dict[str, str]:
        """Fetch each indexed track's ID and year - delegates to real client in dry-run mode.

        Args:
            timeout: Timeout in seconds for script execution

        Returns:
            Persistent ID → year text

        """
        self.console_logger.info("DRY-RUN: Fetching all track IDs and years (delegating to real client)")
        return await self._real_client.fetch_all_track_years(timeout=timeout)

    def get_actions(self) -> list[dict[str, Any]]:
        """Get the list of actions recorded during the dry run.

        Returns:
            List of dictionaries, each containing:
            - "script": Name of the AppleScript that would have been executed
            - "args": List of arguments that would have been passed

        """
        return self.actions
