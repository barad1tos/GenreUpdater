"""AppleScript subprocess execution module.

This module handles the low-level subprocess execution for AppleScript
commands, including timeout handling and process cleanup.
"""

from __future__ import annotations

import asyncio
import contextvars
import subprocess
import time
import asyncio.subprocess
from contextlib import contextmanager
from typing import TYPE_CHECKING

from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR
from core.apple_script_names import FETCH_TRACK_IDS, FETCH_TRACK_LOCATIONS, TRACK_DATA_SCRIPTS, UPDATE_PROPERTY

if TYPE_CHECKING:
    import logging
    from collections.abc import Generator

    from core.retry_handler import DatabaseRetryHandler
    from services.apple.rate_limiter import AppleScriptRateLimiter


# Constants for script execution
RESULT_PREVIEW_LENGTH = 50  # characters shown when previewing small script results
LOG_PREVIEW_LENGTH = 200  # characters shown when previewing long outputs/stderr

# Process cleanup timeouts (seconds)
PROCESS_EXIT_WAIT_SECONDS: float = 0.5  # time to wait for process to exit naturally
PROCESS_KILL_WAIT_SECONDS: float = 5.0  # time to wait after killing process

# errno codes that tag AppleScriptExecutionError with the kind of failure; they show in its message as [Errno N]
ERRNO_CONNECTION_REFUSED: int = 61  # macOS: ECONNREFUSED (non-zero return code)
ERRNO_CONNECTION_TIMED_OUT: int = 110  # ETIMEDOUT (script timeout)

_WRITE_LOCK_FD: contextvars.ContextVar[int | None] = contextvars.ContextVar("apple_script_write_lock_fd", default=None)


@contextmanager
def inherit_script_lock(descriptor: int) -> Generator[None]:
    """Keep an active writer's lock held by its subprocess if Python exits first."""
    token = _WRITE_LOCK_FD.set(descriptor)
    try:
        yield
    finally:
        _WRITE_LOCK_FD.reset(token)


class AppleScriptExecutionError(OSError):
    """Exception raised when AppleScript execution fails.

    It extends OSError, which DatabaseRetryHandler treats as transient
    whatever its errno, so every execution failure is retried.

    Args:
        message: Error description
        label: Script label for context
        errno_code: Optional errno code naming the kind of failure

    """

    def __init__(self, message: str, label: str, errno_code: int | None = None) -> None:
        super().__init__(errno_code, message)
        self.label = label


class AppleScriptExecutor:
    """Handles subprocess execution for AppleScript commands.

    This class manages the execution lifecycle including:
    - Running osascript subprocesses
    - Handling timeouts and cancellation
    - Process cleanup
    - Temporary file execution for complex scripts

    Args:
        semaphore: Semaphore for concurrency control (can be None initially)
        apple_scripts_directory: Directory for temporary script files
        console_logger: Logger for debug/info messages
        error_logger: Logger for error messages
        retry_handler: Optional retry handler for transient error recovery
        rate_limiter: Optional rate limiter for enhanced throughput control

    """

    def __init__(
        self,
        *,
        semaphore: asyncio.Semaphore | None,
        apple_scripts_directory: str | None,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
        retry_handler: DatabaseRetryHandler | None = None,
        rate_limiter: AppleScriptRateLimiter | None = None,
    ) -> None:
        self.semaphore = semaphore
        self.apple_scripts_directory = apple_scripts_directory
        self.console_logger = console_logger
        self.error_logger = error_logger
        self.retry_handler = retry_handler
        self.rate_limiter = rate_limiter

    def update_semaphore(self, semaphore: asyncio.Semaphore) -> None:
        """Update the semaphore after async initialization.

        Args:
            semaphore: The initialized semaphore
        """
        self.semaphore = semaphore

    def update_rate_limiter(self, rate_limiter: AppleScriptRateLimiter) -> None:
        """Update the rate limiter after async initialization.

        When a rate limiter is set, it takes precedence over the semaphore
        for concurrency control, providing both rate limiting and concurrency.

        Args:
            rate_limiter: The initialized rate limiter
        """
        self.rate_limiter = rate_limiter

    def log_script_success(self, label: str, script_result: str, elapsed: float) -> None:
        """Log successful script execution with appropriate formatting.

        Args:
            label: Script label for logging
            script_result: Script output
            elapsed: Execution time in seconds
        """
        # Location output contains private file paths; updates have their own higher-level logs.
        if label.startswith((UPDATE_PROPERTY, FETCH_TRACK_LOCATIONS)):
            self.console_logger.debug("◁ %s completed in %.1fs", label, elapsed)
            return

        if label.startswith(TRACK_DATA_SCRIPTS):
            # Count tracks by counting line separators (ASCII 29)
            track_count = script_result.count(LINE_SEPARATOR)
            size_kb = len(script_result.encode()) / 1024

            self.console_logger.info(
                "◁ %s: %d tracks (%.1fKB, %.1fs)",
                label,
                track_count,
                size_kb,
                elapsed,
            )
        elif label.startswith(FETCH_TRACK_IDS):
            # Just show count of IDs fetched - no preview needed
            id_count = script_result.count(",") + 1 if script_result.strip() else 0
            size_kb = len(script_result.encode()) / 1024
            self.console_logger.info(
                "◁ %s: %d IDs (%.1fKB, %.1fs)",
                label,
                id_count,
                size_kb,
                elapsed,
            )
        elif LINE_SEPARATOR in script_result or FIELD_SEPARATOR in script_result:
            # Other scripts with field/record separators - show count only
            record_count = script_result.count(LINE_SEPARATOR) or script_result.count(FIELD_SEPARATOR)
            size_kb = len(script_result.encode()) / 1024
            self.console_logger.info(
                "◁ %s: %d records (%.1fKB, %.1fs)",
                label,
                record_count,
                size_kb,
                elapsed,
            )
        else:
            # Create a preview for logging - this can be stripped
            preview_text = script_result.strip()
            preview = f"{preview_text[:RESULT_PREVIEW_LENGTH]}..." if len(preview_text) > RESULT_PREVIEW_LENGTH else preview_text
            # Log at appropriate level based on result content
            log_level = self.console_logger.debug if "No Change" in preview else self.console_logger.info
            log_level(
                "◁ %s (%dB, %.1fs) %s",
                label,
                len(script_result.encode()),
                elapsed,
                preview,
            )

    async def cleanup_process(self, proc: asyncio.subprocess.Process, label: str) -> None:
        """Clean up process resources.

        Args:
            proc: Process to clean up
            label: Label for logging
        """
        try:
            # Wait briefly for process to exit naturally
            async with asyncio.timeout(PROCESS_EXIT_WAIT_SECONDS):
                await proc.wait()
            self.console_logger.debug("Process for %s exited naturally and cleaned up", label)
        except TimeoutError:
            # If still running, kill and wait for cleanup
            try:
                proc.kill()
                async with asyncio.timeout(PROCESS_KILL_WAIT_SECONDS):
                    await proc.wait()
                self.console_logger.debug("Process for %s killed and cleaned up", label)
            except (TimeoutError, ProcessLookupError) as e:
                self.console_logger.warning(
                    "Could not kill or wait for process %s during cleanup: %s",
                    label,
                    str(e),
                )

    async def handle_subprocess_execution(
        self,
        cmd: list[str],
        label: str,
        timeout_seconds: float,
    ) -> str | None:
        """Handle subprocess execution with timeout, error handling, and optional retry.

        If a retry_handler is configured, transient errors will be automatically
        retried with exponential backoff.

        Args:
            cmd: Command to execute as a list of strings
            label: Label for logging
            timeout_seconds: Timeout in seconds

        Returns:
            Command output if successful, None otherwise
        """
        try:
            if not self.retry_handler:
                return await self._execute_subprocess(cmd, label, timeout_seconds)
            return await self.retry_handler.execute_with_retry(
                lambda: self._execute_subprocess(cmd, label, timeout_seconds),
                f"applescript:{label}",
            )
        except OSError:
            # All retries exhausted, return None for backward compatibility
            return None

    async def _execute_subprocess(
        self,
        cmd: list[str],
        label: str,
        timeout_seconds: float,
    ) -> str:
        """Execute subprocess and return result or raise exception.

        This internal method raises exceptions on failure to allow the retry
        handler to catch and retry transient errors.

        Args:
            cmd: Command to execute as a list of strings
            label: Label for logging
            timeout_seconds: Timeout in seconds

        Returns:
            Command output if successful

        Raises:
            AppleScriptExecutionError: On execution failure (may be transient)
            OSError: If the subprocess fails with an OS-level error
            asyncio.CancelledError: If operation was canceled
            subprocess.SubprocessError: If the subprocess fails with a subprocess-level error
        """
        start_time = time.time()
        lock_fd = _WRITE_LOCK_FD.get()
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            pass_fds=() if lock_fd is None else (lock_fd,),
        )

        try:
            async with asyncio.timeout(timeout_seconds):
                stdout, stderr = await proc.communicate()
            elapsed = time.time() - start_time

            # Process stderr if present
            if stderr:
                stderr_text = stderr.decode().strip()
                self.console_logger.warning("◁ %s stderr: %s", label, stderr_text[:LOG_PREVIEW_LENGTH])

            # Handle process completion
            if proc.returncode == 0:
                # Don't strip() here as it removes special separator characters
                script_result: str = stdout.decode()
                self.log_script_success(label, script_result, elapsed)
                return script_result

            # Non-zero return code - raise for potential retry
            error_msg = stderr.decode().strip() if stderr else f"return code {proc.returncode}"
            self.error_logger.error("◁ %s failed with return code %s: %s", label, proc.returncode, error_msg)
            # Signal transient error for retry handler
            raise AppleScriptExecutionError(error_msg, label, errno_code=ERRNO_CONNECTION_REFUSED)

        except TimeoutError as e:
            self.error_logger.exception("⊗ %s timeout: %ss exceeded", label, timeout_seconds)
            # Timeout is transient
            timeout_msg = f"timeout after {timeout_seconds}s"
            raise AppleScriptExecutionError(timeout_msg, label, errno_code=ERRNO_CONNECTION_TIMED_OUT) from e

        except (subprocess.SubprocessError, OSError) as e:
            self.error_logger.exception("⊗ %s error during execution: %s", label, e)
            # Re-raise OSError directly for retry handler's is_transient_error
            raise

        except asyncio.CancelledError:
            self.console_logger.info("⊗ %s cancelled", label)
            raise

        except (UnicodeDecodeError, MemoryError, RuntimeError) as e:
            self.error_logger.exception("⊗ %s unexpected error during communicate/wait: %s", label, e)
            # No errno fits these, but the error is still an OSError, so the retry handler retries it
            raise AppleScriptExecutionError(str(e), label) from e

        finally:
            await self.cleanup_process(proc, label)

    async def run_osascript(
        self,
        cmd: list[str],
        label: str,
        timeout_seconds: float,
    ) -> str | None:
        """Run an osascript command and return output.

        Uses rate limiter if configured (provides both rate limiting and concurrency),
        otherwise falls back to semaphore-only concurrency control.

        Args:
            cmd: Command to execute as a list of strings
            label: Label for logging
            timeout_seconds: Timeout in seconds

        Returns:
            Command output if successful, None otherwise
        """
        # Use rate limiter if available (provides both rate limiting + concurrency)
        if self.rate_limiter is not None:
            try:
                await self.rate_limiter.acquire()
                return await self.handle_subprocess_execution(cmd, label, timeout_seconds)
            finally:
                self.rate_limiter.release()

        # Fall back to semaphore-only concurrency control
        if self.semaphore is None:
            self.error_logger.error("AppleScriptExecutor semaphore not initialized.")
            return None

        async with self.semaphore:
            return await self.handle_subprocess_execution(cmd, label, timeout_seconds)
