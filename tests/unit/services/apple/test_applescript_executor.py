"""Tests for AppleScriptExecutor (#219).

Tests the error class, pure logging methods, subprocess execution
error branches, and process cleanup logic.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.apple_script_names import (
    FETCH_TRACK_IDS,
    FETCH_TRACK_LOCATIONS,
    FETCH_TRACKS,
    UPDATE_PROPERTY,
)
from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR
from services.apple.applescript_client import AppleScriptClient
from services.apple.applescript_executor import (
    ERRNO_CONNECTION_REFUSED,
    ERRNO_CONNECTION_TIMED_OUT,
    PROCESS_EXIT_WAIT_SECONDS,
    PROCESS_KILL_WAIT_SECONDS,
    AppleScriptExecutionError,
    AppleScriptExecutor,
)
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockAnalytics


# AppleScriptExecutionError


class TestAppleScriptExecutionError:
    def test_is_os_error(self) -> None:
        err = AppleScriptExecutionError("fail", "test_script")
        assert isinstance(err, OSError)

    def test_stores_label(self) -> None:
        err = AppleScriptExecutionError("fail", "my_label")
        assert err.label == "my_label"

    def test_errno_code_propagated(self) -> None:
        err = AppleScriptExecutionError("timeout", "script", errno_code=110)
        assert err.errno == 110

    def test_no_errno_when_none(self) -> None:
        err = AppleScriptExecutionError("fail", "script")
        assert err.errno is None

    def test_message_accessible(self) -> None:
        err = AppleScriptExecutionError("something broke", "label")
        assert "something broke" in str(err)

    def test_transient_errno_codes(self) -> None:
        """Verify errno codes used for transient error signaling."""
        timeout_err = AppleScriptExecutionError("t", "s", errno_code=110)
        conn_err = AppleScriptExecutionError("c", "s", errno_code=errno.ECONNREFUSED)
        assert timeout_err.errno == 110
        assert conn_err.errno == errno.ECONNREFUSED


# AppleScriptExecutor -- pure methods only


@pytest.fixture
def executor(mock_console_logger: logging.Logger, mock_error_logger: logging.Logger) -> AppleScriptExecutor:
    """Create executor with mock loggers, no semaphore."""
    return AppleScriptExecutor(
        semaphore=None,
        apple_scripts_directory="/tmp/test",
        console_logger=mock_console_logger,
        error_logger=mock_error_logger,
    )


class TestUpdateSemaphore:
    def test_updates_semaphore(self, executor: AppleScriptExecutor) -> None:
        sem = asyncio.Semaphore(2)
        executor.update_semaphore(sem)
        assert executor.semaphore is sem


class TestUpdateRateLimiter:
    def test_updates_rate_limiter(self, executor: AppleScriptExecutor) -> None:
        limiter = MagicMock()
        executor.update_rate_limiter(limiter)
        assert executor.rate_limiter is limiter


class TestLogScriptSuccess:
    def test_update_property_logs_debug(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        label = f"{UPDATE_PROPERTY} year=2020"
        executor.log_script_success(label, "OK", 0.5)
        mock_console_logger.debug.assert_called_once()

    @pytest.mark.asyncio
    async def test_client_returns_location_output_without_logging_the_path(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Exercise the client preview separately from the executor's log formatting."""
        for script in (UPDATE_PROPERTY, FETCH_TRACKS, FETCH_TRACK_LOCATIONS):
            (tmp_path / script).write_text("-- fixture", encoding="utf-8")
        config = create_test_app_config(apple_scripts_dir=str(tmp_path))
        client = AppleScriptClient(config=config, analytics=MockAnalytics())
        await client.initialize()
        output = "A1\x1e/Music/synthetic-private-path.mp3\n"

        with caplog.at_level(logging.DEBUG), patch.object(AppleScriptExecutor, "run_osascript", AsyncMock(return_value=output)):
            result = await client.run_script(FETCH_TRACK_LOCATIONS)

        assert result == output
        assert "Result length" in caplog.text
        assert "synthetic-private-path" not in caplog.text

    def test_location_output_stays_private_even_when_malformed(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """The script label protects paths even if output no longer contains separators."""
        executor.log_script_success(FETCH_TRACK_LOCATIONS, "/private/synthetic-test-path.mp3", 0.5)

        assert "synthetic-test-path" not in str(mock_console_logger.mock_calls)
        mock_console_logger.debug.assert_called_once()

    def test_track_data_logs_track_count(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        label = FETCH_TRACKS
        # 2 line separators = 2 tracks
        result = f"data1{LINE_SEPARATOR}data2{LINE_SEPARATOR}"
        executor.log_script_success(label, result, 1.0)
        mock_console_logger.info.assert_called_once()
        call_args = mock_console_logger.info.call_args
        assert "2 tracks" in (call_args[0][0] % call_args[0][1:])

    def test_fetch_ids_logs_response_size_without_exposing_rows(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        result = f"AABBCCDDEEFF0011{FIELD_SEPARATOR}2001{LINE_SEPARATOR}AABBCCDDEEFF0022{FIELD_SEPARATOR}2005\n"
        executor.log_script_success(FETCH_TRACK_IDS, result, 0.3)
        mock_console_logger.info.assert_called_once_with("◁ %s: index response (%.1fKB, %.1fs)", FETCH_TRACK_IDS, len(result.encode()) / 1024, 0.3)

    def test_separator_result_logs_record_count(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        label = "custom_script"
        result = f"a{FIELD_SEPARATOR}b{FIELD_SEPARATOR}c"
        executor.log_script_success(label, result, 0.2)
        mock_console_logger.info.assert_called_once()

    def test_short_result_logs_full_preview(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        label = "simple_script"
        executor.log_script_success(label, "short result", 0.1)
        mock_console_logger.info.assert_called_once()

    def test_no_change_result_logs_debug(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        label = "check_script"
        executor.log_script_success(label, "No Change", 0.1)
        mock_console_logger.debug.assert_called()

    def test_empty_fetch_ids_does_not_claim_a_count(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        executor.log_script_success(FETCH_TRACK_IDS, "", 0.1)
        mock_console_logger.info.assert_called_once_with("◁ %s: index response (%.1fKB, %.1fs)", FETCH_TRACK_IDS, 0.0, 0.1)


# Module-level constants


class TestModuleConstants:
    """Verify module constants are importable and have expected values."""

    def test_process_exit_wait_seconds(self) -> None:
        assert PROCESS_EXIT_WAIT_SECONDS == 0.5

    def test_process_kill_wait_seconds(self) -> None:
        assert PROCESS_KILL_WAIT_SECONDS == 5.0

    def test_errno_connection_refused(self) -> None:
        assert ERRNO_CONNECTION_REFUSED == 61

    def test_errno_connection_timed_out(self) -> None:
        assert ERRNO_CONNECTION_TIMED_OUT == 110


# _execute_subprocess error branches


def _make_mock_process(
    returncode: int = 0,
    stdout: bytes = b"output",
    stderr: bytes = b"",
) -> AsyncMock:
    """Create a mock asyncio subprocess process.

    Args:
        returncode: Exit code to return
        stdout: Stdout bytes to return from communicate
        stderr: Stderr bytes to return from communicate
    """
    mock_proc = AsyncMock()
    mock_proc.returncode = returncode
    mock_proc.communicate = AsyncMock(return_value=(stdout, stderr))
    mock_proc.wait = AsyncMock()
    mock_proc.kill = MagicMock()
    return mock_proc


class TestExecuteSubprocessSuccess:
    """Test the successful execution path in _execute_subprocess."""

    @pytest.mark.asyncio
    async def test_returns_stdout_on_success(self, executor: AppleScriptExecutor) -> None:
        """Successful execution returns decoded stdout."""
        mock_proc = _make_mock_process(stdout=b"hello world")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await executor._execute_subprocess(["osascript"], "test_label", 30.0)

        assert result == "hello world"

    @pytest.mark.asyncio
    async def test_logs_success(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """Successful execution calls log_script_success."""
        mock_proc = _make_mock_process(stdout=b"ok")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            await executor._execute_subprocess(["osascript"], "simple_script", 30.0)

        mock_console_logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_calls_cleanup_on_success(self, executor: AppleScriptExecutor) -> None:
        """Finally block calls cleanup_process even on success."""
        mock_proc = _make_mock_process(stdout=b"ok")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            await executor._execute_subprocess(["osascript"], "test_label", 30.0)

        # cleanup_process calls proc.wait()
        mock_proc.wait.assert_called()


class TestExecuteSubprocessStderr:
    """Test stderr handling in _execute_subprocess."""

    @pytest.mark.asyncio
    async def test_stderr_logged_as_warning(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """Stderr output is logged as a warning."""
        mock_proc = _make_mock_process(stdout=b"ok", stderr=b"some warning")

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await executor._execute_subprocess(["osascript"], "test_label", 30.0)

        assert result == "ok"
        mock_console_logger.warning.assert_called()
        warning_args = mock_console_logger.warning.call_args[0]
        assert "stderr" in warning_args[0]
        assert "some warning" in str(warning_args)


class TestExecuteSubprocessNonZeroReturn:
    """Test non-zero return code branch in _execute_subprocess."""

    @pytest.mark.asyncio
    async def test_raises_execution_error_with_errno(self, executor: AppleScriptExecutor) -> None:
        """Non-zero return code raises AppleScriptExecutionError with ERRNO_CONNECTION_REFUSED."""
        mock_proc = _make_mock_process(returncode=1, stderr=b"Music got an error")

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "failing_script", 30.0)

        assert exc_info.value.errno == ERRNO_CONNECTION_REFUSED
        assert exc_info.value.label == "failing_script"
        assert "Music got an error" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_non_zero_without_stderr_uses_return_code(self, executor: AppleScriptExecutor) -> None:
        """Non-zero return code with empty stderr uses return code in message."""
        mock_proc = _make_mock_process(returncode=2)

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        assert "return code 2" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_non_zero_logs_error(self, executor: AppleScriptExecutor, mock_error_logger: MagicMock) -> None:
        """Non-zero return code logs to error_logger."""
        mock_proc = _make_mock_process(returncode=1, stderr=b"err")

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        mock_error_logger.error.assert_called()


class TestExecuteSubprocessTimeout:
    """Test TimeoutError branch in _execute_subprocess."""

    @pytest.mark.asyncio
    async def test_timeout_raises_with_errno(self, executor: AppleScriptExecutor) -> None:
        """TimeoutError raises AppleScriptExecutionError with ERRNO_CONNECTION_TIMED_OUT."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "slow_script", 5.0)

        assert exc_info.value.errno == ERRNO_CONNECTION_TIMED_OUT
        assert exc_info.value.label == "slow_script"
        assert "timeout" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_timeout_logs_exception(self, executor: AppleScriptExecutor, mock_error_logger: MagicMock) -> None:
        """TimeoutError is logged via error_logger.exception."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 10.0)

        mock_error_logger.exception.assert_called()


class TestExecuteSubprocessOSError:
    """Test subprocess.SubprocessError and OSError re-raise branch."""

    @pytest.mark.asyncio
    async def test_subprocess_error_reraised(self, executor: AppleScriptExecutor) -> None:
        """subprocess.SubprocessError is re-raised directly."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(
            side_effect=subprocess.SubprocessError("pipe broken"),
        )

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(subprocess.SubprocessError, match="pipe broken"),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

    @pytest.mark.asyncio
    async def test_os_error_reraised(self, executor: AppleScriptExecutor) -> None:
        """OSError is re-raised directly for retry handler detection."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=OSError("no such file"))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(OSError, match="no such file"),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

    @pytest.mark.asyncio
    async def test_os_error_logs_exception(self, executor: AppleScriptExecutor, mock_error_logger: MagicMock) -> None:
        """OSError is logged via error_logger.exception."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=OSError("disk error"))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(OSError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        mock_error_logger.exception.assert_called()


class TestExecuteSubprocessCancelled:
    """Test asyncio.CancelledError re-raise branch."""

    @pytest.mark.asyncio
    async def test_cancelled_error_reraised(self, executor: AppleScriptExecutor) -> None:
        """CancelledError is re-raised to propagate cancellation."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=asyncio.CancelledError())

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

    @pytest.mark.asyncio
    async def test_cancelled_logs_info(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """CancelledError is logged at info level."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=asyncio.CancelledError())

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(asyncio.CancelledError),
        ):
            await executor._execute_subprocess(["osascript"], "cancelled_script", 30.0)

        mock_console_logger.info.assert_called()
        info_args = mock_console_logger.info.call_args[0]
        assert "cancelled" in info_args[0].lower()


class TestExecuteSubprocessUnexpectedErrors:
    """Test UnicodeDecodeError, MemoryError, RuntimeError branch."""

    @pytest.mark.asyncio
    async def test_unicode_decode_error_raises_without_errno(self, executor: AppleScriptExecutor) -> None:
        """UnicodeDecodeError wraps in AppleScriptExecutionError without errno."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(
            side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte"),
        )

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        assert exc_info.value.errno is None

    @pytest.mark.asyncio
    async def test_memory_error_raises_without_errno(self, executor: AppleScriptExecutor) -> None:
        """MemoryError wraps in AppleScriptExecutionError without errno."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=MemoryError("out of memory"))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        assert exc_info.value.errno is None

    @pytest.mark.asyncio
    async def test_runtime_error_raises_without_errno(self, executor: AppleScriptExecutor) -> None:
        """RuntimeError wraps in AppleScriptExecutionError without errno."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=RuntimeError("event loop closed"))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError) as exc_info,
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        assert exc_info.value.errno is None
        assert "event loop closed" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_unexpected_error_logs_exception(self, executor: AppleScriptExecutor, mock_error_logger: MagicMock) -> None:
        """Unexpected errors are logged via error_logger.exception."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=RuntimeError("boom"))

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        mock_error_logger.exception.assert_called()


class TestExecuteSubprocessFinallyCleanup:
    """Test that the finally block always calls cleanup_process."""

    @pytest.mark.asyncio
    async def test_cleanup_called_on_error(self, executor: AppleScriptExecutor) -> None:
        """cleanup_process is called even when an exception is raised."""
        mock_proc = _make_mock_process(returncode=1, stderr=b"err")

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 30.0)

        mock_proc.wait.assert_called()

    @pytest.mark.asyncio
    async def test_cleanup_called_on_timeout(self, executor: AppleScriptExecutor) -> None:
        """cleanup_process is called after timeout."""
        mock_proc = _make_mock_process()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())

        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(AppleScriptExecutionError),
        ):
            await executor._execute_subprocess(["osascript"], "script", 5.0)

        mock_proc.wait.assert_called()


# cleanup_process


class TestCleanupProcess:
    """Test cleanup_process method branches."""

    @pytest.mark.asyncio
    async def test_natural_exit(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """Process exits naturally within PROCESS_EXIT_WAIT_SECONDS."""
        mock_proc = AsyncMock()
        mock_proc.wait = AsyncMock()
        mock_proc.kill = MagicMock()

        await executor.cleanup_process(mock_proc, "test_label")

        mock_proc.wait.assert_called()
        mock_proc.kill.assert_not_called()
        mock_console_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_timeout_triggers_kill(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """When wait times out, process is killed and waited on again."""
        mock_proc = AsyncMock()
        # First wait() raises TimeoutError, second wait() (after kill) succeeds
        mock_proc.wait = AsyncMock(side_effect=[TimeoutError(), None])
        mock_proc.kill = MagicMock()

        await executor.cleanup_process(mock_proc, "stuck_process")

        mock_proc.kill.assert_called_once()
        assert mock_proc.wait.call_count == 2
        mock_console_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_process_lookup_error_during_kill(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """ProcessLookupError during kill logs a warning."""
        mock_proc = AsyncMock()
        mock_proc.wait = AsyncMock(side_effect=TimeoutError())
        mock_proc.kill = MagicMock(side_effect=ProcessLookupError("already dead"))

        await executor.cleanup_process(mock_proc, "dead_process")

        mock_console_logger.warning.assert_called()
        warning_args = mock_console_logger.warning.call_args[0]
        assert "dead_process" in str(warning_args)

    @pytest.mark.asyncio
    async def test_timeout_after_kill_logs_warning(self, executor: AppleScriptExecutor, mock_console_logger: MagicMock) -> None:
        """TimeoutError after kill also logs a warning."""
        mock_proc = AsyncMock()
        # First wait times out, kill succeeds, second wait also times out
        mock_proc.wait = AsyncMock(side_effect=[TimeoutError(), TimeoutError()])
        mock_proc.kill = MagicMock()

        await executor.cleanup_process(mock_proc, "zombie_process")

        mock_proc.kill.assert_called_once()
        mock_console_logger.warning.assert_called()
