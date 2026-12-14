"""Additional AppleScriptClient tests for coverage improvement."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.apple_script_names import FETCH_TRACK_IDS, FETCH_TRACK_LOCATIONS
from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR
from services.apple.applescript_client import AppleScriptClient
from services.apple.applescript_executor import AppleScriptExecutor
from services.apple.file_validator import AppleScriptFileValidator
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockAnalytics

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


@pytest.fixture
def base_config(tmp_path: Path) -> AppConfig:
    """Create base config with scripts directory."""
    scripts_dir = tmp_path / "applescripts"
    scripts_dir.mkdir()
    # Create required scripts
    (scripts_dir / "update_property.applescript").write_text("-- test script")
    (scripts_dir / "fetch_tracks.applescript").write_bytes(b"-- test script")

    return create_test_app_config(
        apple_scripts_dir=str(scripts_dir),
        apple_script_concurrency=2,
        applescript_timeout_seconds=30,
        applescript_timeouts={"default": 45},
    )


@pytest.fixture
def client(
    base_config: AppConfig,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> AppleScriptClient:
    """Create AppleScriptClient instance."""
    return AppleScriptClient(
        config=base_config,
        analytics=MockAnalytics(),
        console_logger=console_logger,
        error_logger=error_logger,
    )


@pytest.mark.parametrize("method_name", ["fetch_all_track_states", "fetch_all_track_years", "fetch_all_track_ids"])
async def test_bulk_track_index_logs_the_parsed_id_count(client: AppleScriptClient, caplog: pytest.LogCaptureFixture, method_name: str) -> None:
    """Count unique parsed IDs even when the wire response has repeated or empty rows."""
    scripts_dir = client.apple_scripts_dir
    assert scripts_dir is not None
    (Path(scripts_dir) / FETCH_TRACK_IDS).write_text("-- index fixture", encoding="utf-8")
    await client.initialize()
    raw_index = (
        LINE_SEPARATOR.join([f"A1{FIELD_SEPARATOR}1998{FIELD_SEPARATOR}purchased", "", f"B2{FIELD_SEPARATOR}0", f"A1{FIELD_SEPARATOR}2001"]) + "\n"
    )

    with patch.object(AppleScriptExecutor, "run_osascript", return_value=raw_index) as run_script, caplog.at_level(logging.INFO):
        result = await getattr(client, method_name)()

    assert list(result) == ["A1", "B2"]
    run_script.assert_awaited_once()
    assert [message for message in caplog.messages if message.startswith("Fetched ")] == ["Fetched 2 unique track IDs"]


@pytest.mark.parametrize(
    ("raw_index", "level", "diagnostic"),
    [
        ("\n", logging.WARNING, "No track IDs returned from Music.app"),
        ("ERROR:Music.app index columns changed\n", logging.ERROR, "AppleScript error: Music.app index columns changed"),
    ],
)
async def test_unavailable_bulk_index_has_no_success_count(
    client: AppleScriptClient, caplog: pytest.LogCaptureFixture, raw_index: str, level: int, diagnostic: str
) -> None:
    """An empty or failed index is never logged as a successful read of one ID."""
    scripts_dir = client.apple_scripts_dir
    assert scripts_dir is not None
    (Path(scripts_dir) / FETCH_TRACK_IDS).write_text("-- index fixture", encoding="utf-8")
    await client.initialize()

    with patch.object(AppleScriptExecutor, "run_osascript", return_value=raw_index), caplog.at_level(logging.INFO):
        assert await client.fetch_all_track_states() == {}

    assert [(record.levelno, record.getMessage().rstrip()) for record in caplog.records if record.levelno >= logging.WARNING] == [(level, diagnostic)]
    assert not any(message.startswith("Fetched ") for message in caplog.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("timeout", "configured_default", "legacy_default", "expected"),
    [(2.5, 45, 30, 2.5), (0.0, 45, 30, 0.0), (None, 45, 30, 45.0), (None, None, 30, 30.0), (None, None, None, 600.0)],
    ids=["explicit", "explicit-zero", "configured", "legacy", "fallback"],
)
async def test_resolve_timeout(
    client: AppleScriptClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeout: float | None,
    configured_default: int | None,
    legacy_default: int | None,
    expected: float,
) -> None:
    """Verify the index timeout across the client-to-executor boundary."""
    scripts_dir = client.apple_scripts_dir
    assert scripts_dir is not None
    script_path = Path(scripts_dir) / FETCH_TRACK_IDS
    script_path.write_text("-- index fixture", encoding="utf-8")
    await client.initialize()

    # Exercise the defensive fallbacks with absent timeout values.
    monkeypatch.setattr(client.config.applescript_timeouts, "default", configured_default)
    monkeypatch.setattr(client.config, "applescript_timeout_seconds", legacy_default)
    with patch.object(AppleScriptExecutor, "run_osascript", AsyncMock(return_value="100\x1e2016")) as mock_run:
        assert await client.fetch_all_track_years(timeout=timeout) == {"100": "2016"}

    mock_run.assert_awaited_once_with(["osascript", str(script_path)], FETCH_TRACK_IDS, expected)


class TestInitializationErrors:
    """Tests for initialization error paths."""

    def test_init_logs_critical_when_scripts_dir_empty(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test logs critical error when apple_scripts_dir is empty string."""
        config = create_test_app_config(apple_scripts_dir="")
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )
        # Empty string is falsy — __init__ logs critical
        assert client.apple_scripts_dir == ""

    @pytest.mark.asyncio
    async def test_initialize_raises_when_dir_nonexistent(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test initialize() raises FileNotFoundError for nonexistent dir."""
        config = create_test_app_config(apple_scripts_dir="/nonexistent/scripts/dir")
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )
        with pytest.raises(FileNotFoundError, match="not accessible"):
            await client.initialize()

    @pytest.mark.asyncio
    async def test_initialize_raises_when_dir_not_exists(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test initialize() raises FileNotFoundError for non-existent dir."""
        config = create_test_app_config(apple_scripts_dir="/nonexistent/path/to/scripts")
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )
        with pytest.raises(FileNotFoundError, match="not accessible"):
            await client.initialize()

    @pytest.mark.asyncio
    async def test_initialize_warns_missing_required_scripts(
        self,
        tmp_path: Path,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test initialize() warns about missing required scripts."""
        scripts_dir = tmp_path / "applescripts"
        scripts_dir.mkdir()
        # Don't create the required scripts

        config = create_test_app_config(
            apple_scripts_dir=str(scripts_dir),
            apple_script_concurrency=2,
        )
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )
        # Should not raise, just warn
        await client.initialize()
        assert client.semaphore is not None

    def test_appconfig_rejects_invalid_concurrency(self) -> None:
        """Test AppConfig rejects invalid concurrency at validation time."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as excinfo:
            create_test_app_config(apple_script_concurrency=0)

        errors = excinfo.value.errors()
        assert any(err.get("loc") == ("apple_script_concurrency",) for err in errors)

    @pytest.mark.asyncio
    async def test_initialize_skips_if_already_initialized(self, client: AppleScriptClient) -> None:
        """Test initialize() skips semaphore creation if already initialized."""
        await client.initialize()
        original_semaphore = client.semaphore
        # Call again
        await client.initialize()
        assert client.semaphore is original_semaphore


class TestBuildCommandWithArgs:
    """Tests for _build_command_with_args method."""

    def test_accepts_shell_metacharacters(self, client: AppleScriptClient) -> None:
        """Test accepts shell metacharacters - safe with create_subprocess_exec."""
        result = client._build_command_with_args("/path/script.scpt", ["Seek & Destroy", "Rock & Roll"])
        assert result == ["osascript", "/path/script.scpt", "Seek & Destroy", "Rock & Roll"]

    def test_returns_command_for_safe_args(self, client: AppleScriptClient) -> None:
        """Test returns command list for safe arguments."""
        result = client._build_command_with_args("/path/script.scpt", ["arg1", "arg2"])
        assert result == ["osascript", "/path/script.scpt", "arg1", "arg2"]

    def test_returns_command_with_no_args(self, client: AppleScriptClient) -> None:
        """Test returns command when no arguments provided."""
        result = client._build_command_with_args("/path/script.scpt", None)
        assert result == ["osascript", "/path/script.scpt"]


class TestLogScriptResult:
    """Tests for _log_script_result method."""

    def test_logs_warning_for_none_result(self, client: AppleScriptClient) -> None:
        """Test logs warning when result is None."""
        # Should not raise
        client._log_script_result(None)

    def test_logs_success_for_result(self, client: AppleScriptClient) -> None:
        """Test logs success for valid result."""
        client._log_script_result("Success output")


class TestRunScript:
    """Tests for run_script method."""

    @pytest.mark.asyncio
    async def test_location_result_is_returned_without_a_log_preview(self, client: AppleScriptClient, caplog: pytest.LogCaptureFixture) -> None:
        """Returning the complete path projection must never preview it in client logs."""
        scripts_dir = client.apple_scripts_dir
        assert scripts_dir is not None
        (Path(scripts_dir) / FETCH_TRACK_LOCATIONS).write_text("-- location fixture", encoding="utf-8")
        await client.initialize()
        output = "A1\x1e/Music/synthetic-private-path.mp3\n"

        with caplog.at_level(logging.DEBUG), patch.object(AppleScriptExecutor, "run_osascript", AsyncMock(return_value=output)):
            result = await client.run_script(FETCH_TRACK_LOCATIONS)

        assert result == output
        assert "Result length" in caplog.text
        assert "synthetic-private-path" not in caplog.text

    @pytest.mark.asyncio
    async def test_returns_none_when_scripts_dir_empty(
        self,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test returns None when apple_scripts_dir is empty string."""
        config = create_test_app_config(apple_scripts_dir="")
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )
        result = await client.run_script("test.scpt")
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_for_invalid_script_path(self, client: AppleScriptClient) -> None:
        """Test returns None for path traversal attempt."""
        await client.initialize()
        # Path traversal attempt
        result = await client.run_script("../../../etc/passwd")
        assert result is None

    @pytest.mark.asyncio
    async def test_accepts_shell_metacharacters_in_args(self, client: AppleScriptClient) -> None:
        """Test accepts shell metacharacters - safe with create_subprocess_exec."""
        await client.initialize()
        with patch.object(AppleScriptExecutor, "run_osascript", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "Success"
            result = await client.run_script(
                "update_property.applescript",
                arguments=["track_id", "name", "Seek & Destroy"],
            )
            assert result == "Success"
            # Verify the & character was passed through
            call_args = mock_run.call_args[0][0]
            assert "Seek & Destroy" in call_args

    @pytest.mark.asyncio
    async def test_logs_context_info_when_provided(self, client: AppleScriptClient) -> None:
        """Test logs contextual information when provided."""
        await client.initialize()
        with patch.object(AppleScriptExecutor, "run_osascript", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "Success"
            result = await client.run_script(
                "update_property.applescript",
                context_artist="Test Artist",
                context_album="Test Album",
                context_track="Test Track",
            )
            assert result == "Success"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("timeout", "expected"), [(None, 45.0), (2.5, 2.5), (0.0, 0.0)])
    async def test_passes_timeout_to_executor(self, client: AppleScriptClient, timeout: float | None, expected: float) -> None:
        """Use the configured default only when no timeout was provided."""
        await client.initialize()
        with patch.object(AppleScriptExecutor, "run_osascript", AsyncMock(return_value="Success")) as mock_run:
            assert await client.run_script("update_property.applescript", timeout=timeout) == "Success"

        mock_run.assert_awaited_once()
        assert mock_run.await_args is not None
        assert mock_run.await_args.args[2] == expected

    @pytest.mark.asyncio
    async def test_raises_timeout_error(self, client: AppleScriptClient) -> None:
        """Test raises TimeoutError when script times out."""
        await client.initialize()
        with patch.object(AppleScriptExecutor, "run_osascript", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = TimeoutError("Timed out")
            with pytest.raises(TimeoutError):
                await client.run_script("update_property.applescript", timeout=1)

    @pytest.mark.asyncio
    async def test_raises_os_error(self, client: AppleScriptClient) -> None:
        """Test raises OSError when script fails."""
        await client.initialize()
        with patch.object(AppleScriptExecutor, "run_osascript", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = OSError("Script failed")
            with pytest.raises(OSError, match="Script failed"):
                await client.run_script("update_property.applescript")


class TestInitializeOSError:
    """Tests for initialize() OSError handling when listing directory."""

    @pytest.mark.asyncio
    async def test_initialize_handles_os_error_listing_directory(
        self,
        tmp_path: Path,
        console_logger: logging.Logger,
        error_logger: logging.Logger,
    ) -> None:
        """Test initialize() handles OSError when listing directory."""
        scripts_dir = tmp_path / "applescripts"
        scripts_dir.mkdir()
        # Create the required scripts so we pass the main validation
        (scripts_dir / "update_property.applescript").write_text("-- test")
        (scripts_dir / "fetch_tracks.applescript").write_bytes(b"-- test")

        config = create_test_app_config(
            apple_scripts_dir=str(scripts_dir),
            apple_script_concurrency=2,
        )
        client = AppleScriptClient(
            config=config,
            analytics=MagicMock(),
            console_logger=console_logger,
            error_logger=error_logger,
        )

        # Mock Path.iterdir to raise OSError
        with patch.object(Path, "iterdir", side_effect=OSError("Permission denied")):
            # Should not raise, just warn
            await client.initialize()
            assert client.semaphore is not None


class TestRunScriptFileAccessValidation:
    """Tests for run_script file access validation."""

    @pytest.mark.asyncio
    async def test_returns_none_when_file_access_validation_fails(self, client: AppleScriptClient) -> None:
        """Test returns None when file_validator.validate_script_file_access returns False."""
        await client.initialize()
        with (
            patch.object(AppleScriptFileValidator, "validate_script_path", return_value=True),
            patch.object(AppleScriptFileValidator, "validate_script_file_access", return_value=False),
        ):
            result = await client.run_script("update_property.applescript")
            assert result is None


@pytest.mark.filterwarnings("error::RuntimeWarning", "error::pytest.PytestUnraisableExceptionWarning")
class TestFetchTracksByIds:
    """Tests for fetch_tracks_by_ids method."""

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_ids(self, client: AppleScriptClient) -> None:
        """Test returns empty list when track_ids is empty."""
        await client.initialize()
        result = await client.fetch_tracks_by_ids([])
        assert result == []

    @pytest.mark.asyncio
    async def test_fetches_tracks_in_batches(self, client: AppleScriptClient) -> None:
        """Test fetches tracks in batches and combines results."""
        await client.initialize()

        # Create mock output that matches expected format
        field_sep = "\x1e"
        line_sep = "\x1d"
        track_fields = (
            f"Track Name{field_sep}Artist{field_sep}Album Artist{field_sep}"
            f"Album{field_sep}Rock{field_sep}2023-01-01{field_sep}subscription{field_sep}"
            f"2020{field_sep}2020{field_sep}{line_sep}"
        )

        with patch.object(client, "run_script", new_callable=AsyncMock) as mock_run:
            mock_run.side_effect = [f"{track_id}{field_sep}{track_fields}" for track_id in ("123", "456")]
            result = await client.fetch_tracks_by_ids(["123", "456"], batch_size=1, timeout=2.5)
            assert [track["id"] for track in result] == ["123", "456"]
            assert [call.args[1] for call in mock_run.await_args_list] == [["123"], ["456"]]
            assert [call.kwargs["timeout"] for call in mock_run.await_args_list] == [2.5, 2.5]

    @pytest.mark.asyncio
    async def test_handles_no_tracks_found_response(self, client: AppleScriptClient) -> None:
        """Test handles NO_TRACKS_FOUND response from script."""
        await client.initialize()

        with patch.object(client, "run_script", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = "NO_TRACKS_FOUND"
            result = await client.fetch_tracks_by_ids(["123"])
            assert result == []

    @pytest.mark.asyncio
    async def test_handles_empty_response(self, client: AppleScriptClient) -> None:
        """Test handles empty response from script."""
        await client.initialize()

        with patch.object(client, "run_script", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ""
            result = await client.fetch_tracks_by_ids(["123"])
            assert result == []

    @pytest.mark.asyncio
    async def test_uses_default_timeout(self, client: AppleScriptClient) -> None:
        """Test uses default timeout when not specified."""
        await client.initialize()

        with patch.object(client, "run_script", new_callable=AsyncMock) as mock_run:
            mock_run.return_value = ""
            await client.fetch_tracks_by_ids(["123"])
            mock_run.assert_awaited_once()
            assert mock_run.await_args is not None
            assert mock_run.await_args.kwargs["timeout"] == 45.0


class TestParseTrackOutput:
    """Tests for _parse_track_output static method."""

    def test_parses_valid_track_output(self) -> None:
        """Test parses valid track output with all fields."""
        field_sep = "\x1e"
        line_sep = "\x1d"
        raw_output = (
            f"123{field_sep}Track Name{field_sep}Artist{field_sep}Album Artist{field_sep}"
            f"Album{field_sep}Rock{field_sep}2023-01-01{field_sep}subscription{field_sep}"
            f"2020{field_sep}2020{field_sep}2021{line_sep}"
        )

        result = self._assert_parse_tracks(raw_output, expected_count=1, first_id="123")
        assert result[0]["name"] == "Track Name"
        assert result[0]["artist"] == "Artist"
        assert result[0]["album_artist"] == "Album Artist"
        assert result[0]["album"] == "Album"
        assert result[0]["genre"] == "Rock"
        assert result[0]["date_added"] == "2023-01-01"
        assert result[0]["track_status"] == "subscription"
        assert result[0]["year"] == "2020"
        assert result[0]["release_year"] == "2020"
        # Note: parser intentionally not exposes field[10] (empty placeholder)
        # year_set_by_mgu is a tracking field managed by year_batch.py, not from AppleScript

    def test_parses_multiple_tracks(self) -> None:
        """Test parses multiple tracks separated by line separator."""
        field_sep = "\x1e"
        line_sep = "\x1d"
        raw_output = (
            f"1{field_sep}T1{field_sep}A1{field_sep}AA1{field_sep}Al1{field_sep}G1{field_sep}"
            f"D1{field_sep}S1{field_sep}Y1{field_sep}RY1{field_sep}NY1{line_sep}"
            f"2{field_sep}T2{field_sep}A2{field_sep}AA2{field_sep}Al2{field_sep}G2{field_sep}"
            f"D2{field_sep}S2{field_sep}Y2{field_sep}RY2{field_sep}NY2{line_sep}"
        )

        result = self._assert_parse_tracks(raw_output, expected_count=2, first_id="1")
        assert result[1]["id"] == "2"

    def test_skips_empty_lines(self) -> None:
        """Test skips empty lines in output."""
        field_sep = "\x1e"
        line_sep = "\x1d"
        raw_output = (
            f"{line_sep}"  # Empty line
            f"123{field_sep}Track{field_sep}A{field_sep}AA{field_sep}Al{field_sep}G{field_sep}"
            f"D{field_sep}S{field_sep}Y{field_sep}RY{field_sep}NY{line_sep}"
            f"   {line_sep}"  # Whitespace only
        )

        self._assert_parse_tracks(raw_output, expected_count=1, first_id="123")

    def test_skips_lines_with_insufficient_fields(self) -> None:
        """Test skips lines with fewer than 11 fields."""
        field_sep = "\x1e"
        line_sep = "\x1d"
        raw_output = (
            f"123{field_sep}Track{field_sep}Artist{line_sep}"  # Only 3 fields
            f"456{field_sep}T{field_sep}A{field_sep}AA{field_sep}Al{field_sep}G{field_sep}"
            f"D{field_sep}S{field_sep}Y{field_sep}RY{field_sep}NY{line_sep}"
        )

        self._assert_parse_tracks(raw_output, expected_count=1, first_id="456")

    def test_insufficient_fields_logs_warning_with_details(self) -> None:
        """Test that insufficient fields triggers _logger.warning with field count details."""
        field_sep = "\x1e"
        line_sep = "\x1d"
        # Line with only 5 fields (less than MIN_TRACK_OUTPUT_FIELDS=10)
        raw_output = f"id1{field_sep}name{field_sep}artist{field_sep}aa{field_sep}album{line_sep}"

        with patch("services.apple.applescript_client._logger") as mock_logger:
            result = AppleScriptClient._parse_track_output(raw_output)

        assert result == []
        mock_logger.warning.assert_called_once()
        call_args = mock_logger.warning.call_args[0]
        assert "Skipping line with insufficient fields" in call_args[0]
        # Verify field count arguments: actual count and minimum required
        assert call_args[1] == 5
        assert call_args[2] == 10

    @staticmethod
    def _assert_parse_tracks(
        raw_output: str,
        expected_count: int,
        first_id: str,
    ) -> list[dict[str, str]]:
        """Parse track output and assert expected count and first track ID."""
        result = AppleScriptClient._parse_track_output(raw_output)
        assert len(result) == expected_count
        assert result[0]["id"] == first_id
        return result


class TestFetchAllTrackIds:
    """Tests for fetch_all_track_ids method."""

    @pytest.mark.asyncio
    async def test_returns_parsed_comma_separated_ids(self, client: AppleScriptClient) -> None:
        """Test fetch_all_track_ids returns the ids of the id-year records, in order."""
        await client.initialize()

        with (
            patch.object(client, "run_script", new_callable=AsyncMock) as mock_run,
            patch("services.apple.applescript_client.spinner", new_callable=MagicMock) as mock_spinner,
        ):
            # spinner is an async context manager — set up __aenter__/__aexit__
            mock_spinner.return_value.__aenter__ = AsyncMock()
            mock_spinner.return_value.__aexit__ = AsyncMock(return_value=False)

            mock_run.return_value = "100\x1e2016\x1d200\x1e\x1d300\x1e2019"
            result = await client.fetch_all_track_ids()

        assert result == ["100", "200", "300"]

    @pytest.mark.asyncio
    async def test_returns_empty_on_no_output(self, client: AppleScriptClient) -> None:
        """Test fetch_all_track_ids returns empty list when script returns nothing."""
        await client.initialize()

        with (
            patch.object(client, "run_script", new_callable=AsyncMock) as mock_run,
            patch("services.apple.applescript_client.spinner", new_callable=MagicMock) as mock_spinner,
        ):
            mock_spinner.return_value.__aenter__ = AsyncMock()
            mock_spinner.return_value.__aexit__ = AsyncMock(return_value=False)

            mock_run.return_value = ""
            result = await client.fetch_all_track_ids()

        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_on_error_output(self, client: AppleScriptClient) -> None:
        """Test fetch_all_track_ids returns empty list when script returns ERROR:."""
        await client.initialize()

        with (
            patch.object(client, "run_script", new_callable=AsyncMock) as mock_run,
            patch("services.apple.applescript_client.spinner", new_callable=MagicMock) as mock_spinner,
        ):
            mock_spinner.return_value.__aenter__ = AsyncMock()
            mock_spinner.return_value.__aexit__ = AsyncMock(return_value=False)

            mock_run.return_value = "ERROR:timeout after 600s"
            result = await client.fetch_all_track_ids()

        assert result == []

    @pytest.mark.asyncio
    async def test_uses_explicit_timeout(self, client: AppleScriptClient) -> None:
        """Test fetch_all_track_ids forwards explicit timeout to run_script."""
        await client.initialize()

        with (
            patch.object(client, "run_script", new_callable=AsyncMock) as mock_run,
            patch("services.apple.applescript_client.spinner", new_callable=MagicMock) as mock_spinner,
        ):
            mock_spinner.return_value.__aenter__ = AsyncMock()
            mock_spinner.return_value.__aexit__ = AsyncMock(return_value=False)

            mock_run.return_value = "1\x1e2016\x1d2\x1e"
            result = await client.fetch_all_track_ids(timeout=42.0)

        assert result == ["1", "2"]
        mock_run.assert_called_once()
        assert mock_run.call_args.kwargs["timeout"] == 42.0


class TestFetchAllTrackYears:
    """The bulk read gives every editable track's year with its id."""

    @pytest.mark.asyncio
    async def test_maps_id_to_year(self, client: AppleScriptClient) -> None:
        await client.initialize()

        with (
            patch.object(client, "run_script", new_callable=AsyncMock) as mock_run,
            patch("services.apple.applescript_client.spinner", new_callable=MagicMock) as mock_spinner,
        ):
            mock_spinner.return_value.__aenter__ = AsyncMock()
            mock_spinner.return_value.__aexit__ = AsyncMock(return_value=False)

            mock_run.return_value = "1\x1e2016\x1d2\x1e\x1d3\x1e0"
            result = await client.fetch_all_track_years()

        assert result == {"1": "2016", "2": "", "3": ""}
        mock_run.assert_awaited_once()
        assert mock_run.await_args is not None
        assert mock_run.await_args.kwargs["timeout"] == 45.0
