"""Tests for AppleScriptFileValidator covering security validation branches."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.models.validators import SecurityValidationError, SecurityValidator
from services.apple.file_validator import AppleScriptFileValidator


@pytest.fixture
def scripts_dir(tmp_path: Path) -> Path:
    """Create a temporary scripts directory."""
    directory = tmp_path / "applescripts"
    directory.mkdir()
    return directory


@pytest.fixture
def validator(
    scripts_dir: Path,
    mock_error_logger: MagicMock,
    mock_console_logger: MagicMock,
) -> AppleScriptFileValidator:
    """Create a validator with mock loggers."""
    return AppleScriptFileValidator(
        apple_scripts_directory=str(scripts_dir),
        error_logger=mock_error_logger,
        console_logger=mock_console_logger,
    )


def test_shared_validator_matches_directory_components(scripts_dir: Path, tmp_path: Path) -> None:
    """Use path components for the common allowed-directory check."""
    path_validator = SecurityValidator()
    script = scripts_dir / "read.scpt"
    assert path_validator.validate_file_path(str(script), [str(scripts_dir)]) == str(script.resolve())

    other_script = tmp_path / "applescripts-archive" / "read.scpt"
    with pytest.raises(SecurityValidationError, match="not within allowed base paths"):
        path_validator.validate_file_path(str(other_script), [str(scripts_dir)])


class TestValidateScriptPathOutsideDirectory:
    """Tests for validate_script_path with paths outside allowed directory."""

    def test_path_outside_allowed_directory_returns_false(
        self,
        validator: AppleScriptFileValidator,
        mock_error_logger: MagicMock,
    ) -> None:
        """Test that a path outside the allowed directory returns False and logs error."""
        result = validator.validate_script_path("/etc/passwd")

        assert result is False
        mock_error_logger.error.assert_called_once()
        assert "not within allowed base paths" in str(mock_error_logger.error.call_args.args[-1])
        mock_error_logger.exception.assert_not_called()

    def test_sibling_directory_path_returns_false(
        self,
        validator: AppleScriptFileValidator,
        mock_error_logger: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Reject the sibling directory that shares the configured prefix."""
        sibling = tmp_path / "applescripts-archive"
        sibling.mkdir()
        script = sibling / "archived.scpt"
        script.write_text("-- Archived script", encoding="utf-8")

        result = validator.validate_script_path(str(script))

        assert result is False
        mock_error_logger.error.assert_called_once()


class TestValidateScriptPathHiddenComponents:
    """Hidden-name checks apply inside the scripts directory, not to its location."""

    def test_scripts_dir_under_hidden_parent_is_allowed(
        self,
        mock_error_logger: MagicMock,
        mock_console_logger: MagicMock,
        tmp_path: Path,
    ) -> None:
        """Test that a scripts directory under ~/.local/share-like parents is accepted."""
        scripts_dir = tmp_path / ".local" / "share" / "app" / "applescripts"
        scripts_dir.mkdir(parents=True)
        script = scripts_dir / "fetch_tracks.applescript"
        script.write_text("-- ok")
        validator = AppleScriptFileValidator(str(scripts_dir), mock_error_logger, mock_console_logger)

        assert validator.validate_script_path(str(script)) is True
        mock_error_logger.error.assert_not_called()

    def test_hidden_component_inside_scripts_dir_returns_false(
        self,
        validator: AppleScriptFileValidator,
        mock_error_logger: MagicMock,
        scripts_dir: Path,
    ) -> None:
        """Test that a hidden file inside the scripts directory is still rejected."""
        hidden = scripts_dir / ".hidden.applescript"
        hidden.write_text("-- hidden")

        assert validator.validate_script_path(str(hidden)) is False
        assert "Suspicious script path" in mock_error_logger.error.call_args[0][0]

    def test_deep_script_path_is_allowed(self, validator: AppleScriptFileValidator, scripts_dir: Path) -> None:
        """Preserve valid macOS script paths longer than the generic path limit."""
        directory = scripts_dir / ("first" * 24) / ("second" * 24)
        directory.mkdir(parents=True)
        script = directory / "read.applescript"
        script.write_text("-- Read-only fixture", encoding="utf-8")

        assert validator.validate_script_path(str(script)) is True
        assert validator.validate_script_file_access(str(script)) is True

    def test_home_relative_script_path_is_readable(self, scripts_dir: Path, tmp_path: Path) -> None:
        """Apply home expansion to the script and directory in both checks."""
        script = scripts_dir / "read.applescript"
        script.write_text("-- Read-only fixture", encoding="utf-8")
        logger = logging.getLogger(__name__)
        validator = AppleScriptFileValidator("~/applescripts", logger, logger)

        with patch("os.path.expanduser", return_value=str(tmp_path)):
            assert validator.validate_script_path("~/applescripts/read.applescript") is True
            assert validator.validate_script_file_access("~/applescripts/read.applescript") is True


class TestValidateScriptFileAccessResolvedPathEscape:
    """Tests for validate_script_file_access when resolved path escapes allowed dir."""

    def test_resolved_path_outside_allowed_dir_returns_false(
        self,
        tmp_path: Path,
    ) -> None:
        """Test resolved path that escapes allowed directory returns False.

        Uses two separate real directories so resolve(strict=True) succeeds
        but the resolved path is outside the allowed scripts directory.
        """
        scripts_dir = tmp_path / "allowed_scripts"
        scripts_dir.mkdir()

        # Create file in a different directory (outside allowed)
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "escaped.scpt"
        outside_file.write_text("-- escaped")

        error_logger = MagicMock(spec=logging.Logger)
        validator = AppleScriptFileValidator(
            apple_scripts_directory=str(scripts_dir),
            error_logger=error_logger,
            console_logger=MagicMock(spec=logging.Logger),
        )

        result = validator.validate_script_file_access(str(outside_file))

        assert result is False
        error_calls = error_logger.error.call_args_list
        assert any("Resolved path escapes allowed directory" in str(call) for call in error_calls)

    def test_symlink_to_outside_returns_false(
        self,
        validator: AppleScriptFileValidator,
        mock_error_logger: MagicMock,
        scripts_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Test symlink pointing outside allowed directory returns False."""
        outside_file = tmp_path / "outside.scpt"
        outside_file.write_text("-- outside")

        symlink = scripts_dir / "link.scpt"
        symlink.symlink_to(outside_file)

        result = validator.validate_script_file_access(str(symlink))

        assert result is False
        mock_error_logger.error.assert_called_once()
        assert "Symlinks not allowed" in mock_error_logger.error.call_args[0][0]


class TestValidateScriptFileAccessDirectoryListingOSError:
    """Tests for OSError branch when listing directory contents for debugging."""

    def test_oserror_on_directory_listing_logs_debug(
        self,
        validator: AppleScriptFileValidator,
        mock_console_logger: MagicMock,
        scripts_dir: Path,
    ) -> None:
        """Test OSError during directory listing logs debug message.

        Creates a real file so resolve(strict=True) succeeds, then mocks
        is_file to return False so we enter the directory listing branch,
        then mocks iterdir to raise OSError.
        """
        real_file = scripts_dir / "exists.scpt"
        real_file.write_text("-- exists")

        with (
            patch.object(Path, "is_file", return_value=False),
            patch.object(Path, "iterdir", side_effect=OSError("Permission denied")),
        ):
            result = validator.validate_script_file_access(str(real_file))

        assert result is False
        debug_calls = mock_console_logger.debug.call_args_list
        assert any("Could not list directory contents" in str(call) for call in debug_calls)
