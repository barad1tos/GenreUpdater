"""CSV Utility Functions.

Shared CSV operations used by reports and track sync modules.
"""

from __future__ import annotations

import csv
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from core.logger import ensure_directory

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence


# Shared fieldnames for track CSV files (used by reports and track_sync)
TRACK_FIELDNAMES: list[str] = [
    "id",
    "name",
    "artist",
    "album",
    "genre",
    "year",  # Current year in Music.app (for delta detection)
    "date_added",
    "last_modified",
    "track_status",
    "year_before_mgu",  # Original year before first MGU update (for rollback/audit)
    "year_set_by_mgu",  # Year that MGU applied (for skip logic)
]

FORMULA_PREFIXES = ("=", "+", "-", "@")


def _spreadsheet_text(value: str | None) -> str | None:
    """Use a leading tab in a quoted field to keep formula-like values as text."""
    if value and unicodedata.normalize("NFKC", value).lstrip(" \t\r\n\v\f\0\ufeff").startswith(FORMULA_PREFIXES):
        return f"\t{value}"
    return value


def save_csv(
    data: Sequence[dict[str, str]],
    fieldnames: Sequence[str],
    *,
    file_path: str,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
    data_type: str,
    spreadsheet_safe: bool = False,
) -> bool:
    """Save the provided data to a CSV file.

    Checks if the target directory for the CSV file exists, and creates it if not.
    Uses atomic write pattern with a temporary file.

    Args:
        data: List of dictionaries to save to the CSV file.
        fieldnames: List of field names for the CSV file.
        file_path: Path to the CSV file.
        console_logger: Logger for console output.
        error_logger: Logger for error output.
        data_type: Type of data being saved (e.g., "tracks", "changes report").
        spreadsheet_safe: Quote every cell and neutralize formula prefixes in text fields.

    Returns:
        Whether the file was saved successfully.

    """
    ensure_directory(str(Path(file_path).parent))
    console_logger.info("Saving %s to CSV: %s", data_type, file_path)

    temp_file_path = f"{file_path}.tmp"

    try:
        with Path(temp_file_path).open(mode="w", newline="", encoding="utf-8") as csvfile:
            writer = csv.DictWriter(csvfile, fieldnames=fieldnames, quoting=csv.QUOTE_ALL if spreadsheet_safe else csv.QUOTE_MINIMAL)
            writer.writeheader()
            # Filter each row to include only keys present in fieldnames
            for row in data:
                filtered_row = {field: row.get(field, "") for field in fieldnames}
                writer.writerow({field: _spreadsheet_text(value) for field, value in filtered_row.items()} if spreadsheet_safe else filtered_row)

        # Atomic rename
        # On Windows, os.replace provides atomic replacement if the destination exists
        # On POSIX, os.rename is atomic
        Path(temp_file_path).replace(Path(file_path))

        console_logger.info(
            "%s saved to %s (%d entries).",
            data_type.capitalize(),
            file_path,
            len(data),
        )
        return True
    except (OSError, UnicodeError):
        error_logger.exception("Failed to save %s to %s (%d entries)", data_type, file_path, len(data))
        # Clean up temporary file in case of error
        if Path(temp_file_path).exists():
            try:
                Path(temp_file_path).unlink()
            except OSError as cleanup_e:
                error_logger.warning(
                    "Failed to remove temporary file %s: %s",
                    temp_file_path,
                    cleanup_e,
                )
        return False
