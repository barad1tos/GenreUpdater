"""Metadata Helpers Module.

Provides utility functions for parsing, cleaning, and processing music track metadata.
These functions are designed to be independent of specific service instances
and can be used across different parts of the application.

Functions:
    - parse_tracks: Parses raw AppleScript output into structured track dictionaries.
    - group_tracks_by_artist: Groups track dictionaries by artist name.
    - determine_dominant_genre_for_artist: Determines the most likely genre for an artist.
    - remove_parentheses_with_keywords: Removes specified parenthetical content from strings.
    - clean_names: Applies cleaning rules to track and album names.
    - is_music_app_running: Checks if Music.app is currently running.
"""

from __future__ import annotations

import re
import subprocess  # trunk-ignore(bandit/B404)
from collections import defaultdict
from datetime import datetime
from enum import IntEnum, auto
from pathlib import Path
from typing import Any, TYPE_CHECKING

from core.models.normalization import normalize_for_matching
from core.models.track_models import TrackDict
from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR, split_applescript_rows
from core.tracks.year_utils import normalize_collaboration_artist, resolve_positive_int

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence

    from core.models.track_models import AppConfig

# Track already-logged cleaning exceptions to avoid duplicate messages
_logged_cleaning_exceptions: set[tuple[str, str]] = set()


def reset_cleaning_exceptions_log() -> None:
    """Reset the set of logged cleaning exceptions (call at start of new run)."""
    _logged_cleaning_exceptions.clear()


class AppleScriptFieldIndex(IntEnum):
    """Field positions in AppleScript output.

    These are indices into the field array returned by AppleScript,
    NOT semantic names for TrackDict fields. The naming reflects
    what AppleScript actually provides at each position.

    AppleScript field order (from fetch_tracks.applescript):
        {track_id, track_name, track_artist, album_artist, track_album,
         track_genre, date_added, modification_date, track_status, track_year, release_year, duration_ms}
    """

    ID = 0
    NAME = auto()
    ARTIST = auto()
    ALBUM_ARTIST = auto()
    ALBUM = auto()
    GENRE = auto()
    DATE_ADDED = auto()
    MODIFICATION_DATE = auto()  # Last modified timestamp
    TRACK_STATUS = auto()
    YEAR = auto()  # Music.app's "year" property (NOT historical!)
    RELEASE_YEAR = auto()  # Extracted from "release date" property
    DURATION_MS = auto()  # Empty in legacy output


# Minimum required fields based on AppleScript output (up to DATE_ADDED)
MIN_REQUIRED_FIELDS = AppleScriptFieldIndex.DATE_ADDED + 1


def _extract_optional_field(fields: list[str], field_index: int) -> str:
    """Extract optional field value with bounds checking.

    Args:
        fields: List of field strings
        field_index: Index of the field to extract

    Returns:
        Stripped field value or empty string if index out of bounds

    """
    return fields[field_index].strip() if len(fields) > field_index else ""


def _validate_year_field(raw_year: str) -> str:
    """Validate year field ensuring it's a valid non-zero digit string.

    Args:
        raw_year: Raw year string to validate

    Returns:
        Validated year string or empty string if invalid

    """
    return raw_year if (raw_year.isdigit() and int(raw_year) != 0) else ""


def _create_track_from_fields(fields: list[str]) -> TrackDict:
    """Create a TrackDict instance from parsed AppleScript fields.

    Args:
        fields: List of field strings in AppleScriptFieldIndex order

    Returns:
        TrackDict instance created from the fields

    Note on year fields:
        - AppleScript provides: year (Music.app property), release_year (from release date)
        - TrackDict tracking fields (year_before_mgu, year_set_by_mgu) are NOT from AppleScript
        - They are managed by year_batch.py and persisted in CSV only
    """
    idx = AppleScriptFieldIndex  # Alias for readability

    # Extract year fields from AppleScript output
    raw_musicapp_year = _extract_optional_field(fields, idx.YEAR)
    raw_release_year = _extract_optional_field(fields, idx.RELEASE_YEAR)

    musicapp_year = _validate_year_field(raw_musicapp_year)
    release_year = _validate_year_field(raw_release_year)

    # Extract optional fields if available
    track_status = _extract_optional_field(fields, idx.TRACK_STATUS)
    last_modified = _extract_optional_field(fields, idx.MODIFICATION_DATE)
    duration_ms = resolve_positive_int(_extract_optional_field(fields, idx.DURATION_MS), 0) or None

    # Build base TrackDict
    # Note: year_before_mgu/year_set_by_mgu are set to musicapp_year for NEW tracks only.
    # For existing tracks, these are preserved from CSV during sync.
    track = TrackDict(
        id=fields[idx.ID].strip(),
        name=fields[idx.NAME].strip(),
        artist=fields[idx.ARTIST].strip(),
        album=fields[idx.ALBUM].strip(),
        genre=fields[idx.GENRE].strip(),
        date_added=fields[idx.DATE_ADDED].strip(),
        last_modified=last_modified or None,
        track_status=track_status or None,
        year=musicapp_year,  # Current year in Music.app
        release_year=release_year,  # From release date metadata
        duration_ms=duration_ms,
        year_before_mgu=musicapp_year,  # Initial value for new tracks (will be preserved)
        year_set_by_mgu="",  # Empty until MGU updates this track
    )

    if album_artist_value := _extract_optional_field(fields, idx.ALBUM_ARTIST):
        track.album_artist = album_artist_value

    return track


def parse_tracks(raw_data: str, error_logger: logging.Logger) -> list[TrackDict]:
    """Parse raw AppleScript output into a list of track dictionaries.

    Uses the Record Separator (U+001E) as the field delimiter and
    Group Separator (U+001D) as the line delimiter.

    Args:
        raw_data: Raw string data from AppleScript.
        error_logger: Logger for error output.

    Returns:
        List of TrackDict instances parsed from the input data.

    """
    field_separator = FIELD_SEPARATOR if FIELD_SEPARATOR in raw_data else "\t"

    if not raw_data:
        error_logger.error("No data fetched from AppleScript.")
        return []

    error_logger.debug(
        "parse_tracks: Input raw_data (first 500 chars): %s...",
        raw_data[:500],
    )
    error_logger.debug(
        "parse_tracks: Using field separator %r, line separator %r",
        field_separator,
        LINE_SEPARATOR if field_separator == FIELD_SEPARATOR else "newline",
    )

    tracks: list[TrackDict] = []
    stripped = raw_data.strip()
    rows = split_applescript_rows(stripped, field_separator)

    for row in rows:
        if not row:  # Skip empty rows
            continue

        fields = row.split(field_separator)

        if len(fields) >= MIN_REQUIRED_FIELDS:
            track = _create_track_from_fields(fields)
            tracks.append(track)
        else:
            error_logger.warning("Malformed track data row skipped: %s", row)

    return tracks


def group_tracks_by_artist(
    tracks: list[TrackDict],
) -> dict[str, list[TrackDict]]:
    """Group tracks by album_artist or normalized artist.

    Uses album_artist when available to properly handle collaboration tracks.
    Falls back to the artist when album_artist is empty: its full name when another
    track has it as album_artist (a band such as "Of Monsters and Men"), otherwise
    its main artist (a collaboration such as "Daft Punk & Pharrell").

    Args:
        tracks: List of track dictionaries to group.

    Returns:
        Dictionary mapping normalized artist names to lists of their tracks.

    """
    album_artist_keys = {normalize_for_matching(str(track.get("album_artist") or "")) for track in tracks}
    artists: defaultdict[str, list[TrackDict]] = defaultdict(list)
    for track in tracks:
        # Prefer album_artist for grouping (handles collaborations correctly)
        album_artist = track.get("album_artist", "")

        # Fallback to the artist if album_artist is empty; a name another track has as album_artist is a band, not a collaboration
        if not album_artist or not str(album_artist).strip():
            raw_artist = str(track.get("artist", "Unknown"))
            album_artist = raw_artist if normalize_for_matching(raw_artist) in album_artist_keys else normalize_collaboration_artist(raw_artist)

        if album_artist and isinstance(album_artist, str) and album_artist.strip():
            artist_key = normalize_for_matching(album_artist)
            artists[artist_key].append(track)
    return dict(artists)


def determine_dominant_genre_for_artist(
    artist_tracks: Sequence[TrackDict],
    error_logger: logging.Logger,
) -> str:
    """Determine the dominant genre for an artist based on earliest album.

    Algorithm:
        1. Find the earliest track for each album (by date_added).
        2. Determine the earliest album (by date_added of its earliest track).
        3. Use the genre of the earliest track in that album as dominant.

    Args:
        artist_tracks: List of track dictionaries for a single artist.
        error_logger: Logger for error output.

    Returns:
        The dominant genre string, or "Unknown" if no tracks or on error.

    """
    if not artist_tracks:
        return "Unknown"
    try:
        if album_earliest := _get_earliest_track_per_album(artist_tracks, error_logger):
            return (
                _get_genre_from_track(earliest_album_track)
                if (earliest_album_track := _get_earliest_track_across_albums(album_earliest, error_logger))
                else "Unknown"
            )
        return "Unknown"

    except (KeyError, TypeError, AttributeError) as e:  # Catch data structure errors
        error_logger.exception(
            "Error in determine_dominant_genre_for_artist: %s",
            e,
        )
        return "Unknown"


def _get_earliest_track_across_albums(
    album_earliest: dict[str, TrackDict],
    error_logger: logging.Logger,
) -> TrackDict | None:
    """Find the earliest track across all albums.

    Args:
        album_earliest: Dictionary mapping album names to their earliest tracks
        error_logger: Logger for error output

    Returns:
        The earliest track across all albums, or None if no valid tracks

    """
    earliest_album_track: TrackDict | None = None
    earliest_date: datetime | None = None

    for track in album_earliest.values():
        date_str = track.get("date_added", "9999-12-31 00:00:00")
        if not isinstance(date_str, str) or not date_str.strip():
            error_logger.warning(
                "Track %s has empty or invalid date_added, skipping from dominant genre calculation",
                track.get("id", "unknown"),
            )
            continue

        track_date = _parse_track_date(date_str, error_logger)
        if track_date and (earliest_date is None or track_date < earliest_date):
            earliest_date = track_date
            earliest_album_track = track

    return earliest_album_track


def _get_genre_from_track(track: TrackDict) -> str:
    """Extract genre from track, ensuring return type is always string.

    Args:
        track: Track dictionary

    Returns:
        Genre string or "Unknown" if invalid

    """
    genre = track.get("genre")
    return genre if isinstance(genre, str) else "Unknown"


def _parse_track_date(date_str: str, error_logger: logging.Logger) -> datetime | None:
    """Parse track date string safely.

    Args:
        date_str: Date string to parse
        error_logger: Logger for error output

    Returns:
        Parsed datetime or None if invalid

    """
    try:
        return datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
    except ValueError as e:
        error_logger.warning("Invalid date format '%s': %s", date_str, e)
        return None


def _is_track_earlier(track: TrackDict, existing_track: TrackDict, error_logger: logging.Logger) -> bool:
    """Check if track is earlier than existing track.

    Args:
        track: Track to check
        existing_track: Current earliest track
        error_logger: Logger for error output

    Returns:
        True if the track is earlier

    """
    track_date_str = track.get("date_added", "9999-12-31 00:00:00")
    existing_date_str = existing_track.get("date_added", "9999-12-31 00:00:00")

    if not isinstance(track_date_str, str) or not isinstance(existing_date_str, str):
        return False

    # Skip tracks with empty dates
    if not track_date_str.strip() or not existing_date_str.strip():
        return False

    track_date = _parse_track_date(track_date_str, error_logger)
    existing_date = _parse_track_date(existing_date_str, error_logger)

    return track_date is not None and existing_date is not None and track_date < existing_date


def _get_earliest_track_per_album(
    artist_tracks: Sequence[TrackDict],
    error_logger: logging.Logger,
) -> dict[str, TrackDict]:
    """Find the earliest track for each album in a list of tracks.

    Args:
        artist_tracks: List of track dictionaries for a single artist.
        error_logger: Logger for error output.

    Returns:
        Dictionary mapping album names to their earliest track.

    """
    album_earliest: dict[str, TrackDict] = {}

    for track in artist_tracks:
        album = track.get("album", "")
        date_str = track.get("date_added", "9999-12-31 00:00:00")

        # Validate album and date
        if not album or not isinstance(album, str) or not isinstance(date_str, str):
            continue

        # Validate date format
        if _parse_track_date(date_str, error_logger) is None:
            continue

        # Update the earliest track for album
        if album not in album_earliest or _is_track_earlier(track, album_earliest[album], error_logger):
            album_earliest[album] = track

    return album_earliest


def _find_matching_parenthesis(text: str, start_pos: int) -> int:
    """Find the matching closing parenthesis for the opening at start_pos.

    Args:
        text: The text to search in
        start_pos: Position of the opening parenthesis

    Returns:
        Position of matching closing parenthesis or -1 if not found

    """
    count = 1
    position = start_pos + 1
    while position < len(text) and count > 0:
        if text[position] == "(":
            count += 1
        elif text[position] == ")":
            count -= 1
        position += 1
    return position - 1 if count == 0 else -1


def _text_contains_keywords(text: str, keywords: list[str]) -> bool:
    """Check if text contains any of the keywords (case-insensitive).

    Args:
        text: Text to search in
        keywords: List of keywords to search for

    Returns:
        True if any keyword is found, False otherwise

    """
    text_lower = text.lower()
    return any(keyword.lower() in text_lower for keyword in keywords)


def _remove_parentheses_segments(text: str, keywords: list[str]) -> str:
    """Remove parentheses segments that contain keywords.

    Args:
        text: Text to process
        keywords: Keywords to search for in parentheses

    Returns:
        Text with matching parentheses segments removed

    """
    cleaned = text
    position = 0

    while position < len(cleaned):
        if cleaned[position] == "(":
            end_pos = _find_matching_parenthesis(cleaned, position)
            if end_pos != -1:
                content = cleaned[position : end_pos + 1]
                if _text_contains_keywords(content, keywords):
                    cleaned = cleaned[:position] + cleaned[end_pos + 1 :]
                    continue  # Don't increment position, recheck from the same position
        position += 1

    return cleaned


def _remove_bracket_segments(text: str, keywords: list[str]) -> str:
    """Remove bracket segments that contain keywords.

    Args:
        text: Text to process
        keywords: Keywords to search for in brackets

    Returns:
        Text with matching bracket segments removed

    """
    cleaned = text
    position = 0

    while position < len(cleaned):
        if cleaned[position] == "[":
            end_pos = cleaned.find("]", position)
            if end_pos != -1:
                content = cleaned[position : end_pos + 1]
                if _text_contains_keywords(content, keywords):
                    cleaned = cleaned[:position] + cleaned[end_pos + 1 :]
                    continue  # Don't increment position, recheck from the same position
        position += 1

    return cleaned


def remove_parentheses_with_keywords(
    name: str,
    keywords: list[str],
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> str:
    """Remove any parenthetical segment that contains at least one of the given keywords.

    This implementation uses balanced parentheses parsing to properly handle nested
    parentheses/brackets (e.g., "Album (Reissue (2024))" -> "Album"). It scans for
    opening brackets, finds the matching closing bracket, and removes the entire
    segment if it contains any of the keywords (case-insensitive).

    Args:
        name: The string to process
        keywords: List of keywords to search for in parenthetical segments
        console_logger: Logger for debug output
        error_logger: Logger for error output

    Returns:
        The cleaned string with matching parenthetical segments removed

    """
    if not name or not keywords:
        return name

    try:
        return _clean_text_segments(name, keywords, console_logger)
    except (ValueError, TypeError, AttributeError) as e:
        error_logger.exception(
            "Error processing '%s' with keywords %s: %s",
            name,
            keywords,
            e,
        )
        return name  # Return original on error


def _clean_text_segments(name: str, keywords: list[str], console_logger: logging.Logger) -> str:
    cleaned = name

    # Remove parentheses segments containing keywords
    cleaned = _remove_parentheses_segments(cleaned, keywords)

    # Remove bracket segments containing keywords
    cleaned = _remove_bracket_segments(cleaned, keywords)

    # Collapse excess whitespace (including all Unicode whitespace) that may be left after removals
    cleaned = " ".join(cleaned.split())

    console_logger.debug("remove_parentheses_with_keywords: '%s' -> '%s'", name, cleaned)
    return cleaned


def _is_cleaning_exception(artist: str, album_name: str, exceptions: list[dict[str, Any]]) -> bool:
    """Check if artist/album pair is explicitly excluded from cleaning.

    Args:
        artist: Artist name to check.
        album_name: Album name to check.
        exceptions: List of exception dicts with "artist" and "album" keys.

    Returns:
        True if the pair matches any exception entry (case-insensitive).

    """
    artist_lower = artist.lower()
    album_lower = album_name.lower()
    return any(entry.get("artist", "").lower() == artist_lower and entry.get("album", "").lower() == album_lower for entry in exceptions)


def _compile_suffix_patterns(album_suffixes_raw: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    """Compile configured album suffixes into ordered regex patterns.

    Deduplicates and sorts suffixes by length (longest first) to ensure
    greedy matching. Handles both word-boundary and exact-match patterns.

    Args:
        album_suffixes_raw: Raw list of suffix strings from config.

    Returns:
        List of (original_suffix, compiled_pattern) tuples for matching.

    """
    # Lambda preserves str type (key=len makes ty infer Sized)
    suffixes = sorted(dict.fromkeys(album_suffixes_raw), key=lambda s: len(s), reverse=True)

    compiled: list[tuple[str, re.Pattern[str]]] = []
    for suffix in suffixes:
        trimmed = suffix.strip()
        if not trimmed:
            continue

        if re.search(r"[\s()\u2013\u2014-]", suffix):
            pattern = re.compile(rf"{re.escape(suffix.rstrip())}\s*$", re.IGNORECASE)
        else:
            pattern = re.compile(rf"[ \t\u2013\u2014-]*\b{re.escape(trimmed)}\b\s*$", re.IGNORECASE)
        compiled.append((suffix, pattern))
    return compiled


def _strip_album_suffixes(album: str, suffix_patterns: list[tuple[str, re.Pattern[str]]], console_logger: logging.Logger) -> str:
    """Remove configured suffix patterns from album titles.

    Iteratively removes matching suffixes until no more matches are found.
    Cleans up trailing whitespace and separators after each removal.

    Args:
        album: Album title to clean.
        suffix_patterns: Compiled patterns from _compile_suffix_patterns.
        console_logger: Logger for debug output.

    Returns:
        Cleaned album title with matching suffixes removed.

    """
    if not suffix_patterns:
        return album

    cleaned = album
    while True:
        for suffix, pattern in suffix_patterns:
            if not pattern.search(cleaned):
                continue
            before = cleaned
            cleaned = pattern.sub("", cleaned)
            cleaned = cleaned.rstrip(" \t-\u2013\u2014")
            console_logger.debug(
                "Removed suffix '%s' from album '%s'; result '%s'",
                suffix,
                before,
                cleaned,
            )
            break
        else:
            break
    return cleaned


def clean_names(
    artist: str,
    track_name: str,
    album_name: str,
    *,
    config: AppConfig,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> tuple[str, str]:
    """Clean track and album names per config: remove remaster segments and suffixes.

    Skips artist+album pairs in exceptions list. Collapses excess whitespace.

    Args:
        artist: Artist name (used for exception checking).
        track_name: Raw track title to clean.
        album_name: Raw album title to clean.
        config: Typed application configuration.
        console_logger: Logger for debug/info output.
        error_logger: Logger for error reporting.

    Returns:
        Tuple of (cleaned_track_name, cleaned_album_name).

    """
    if track_name or album_name:
        console_logger.debug(
            "clean_names called with: artist='%s', track_name='%s', album_name='%s'",
            artist,
            track_name,
            album_name,
        )

    exceptions_list = [{"artist": exc.artist, "album": exc.album} for exc in config.exceptions.track_cleaning]
    if _is_cleaning_exception(artist, album_name, exceptions_list):
        # Log only once per artist/album combination
        key = (artist.lower(), album_name.lower())
        if key not in _logged_cleaning_exceptions:
            _logged_cleaning_exceptions.add(key)
            console_logger.info(
                "No cleaning applied due to exceptions for artist '%s', album '%s'.",
                artist,
                album_name,
            )
        return track_name.strip(), album_name.strip()

    remaster_keywords = list(config.cleaning.remaster_keywords)
    album_suffixes_raw: list[str] = list(config.cleaning.album_suffixes_to_remove)
    compiled_suffixes = _compile_suffix_patterns(album_suffixes_raw)

    # Helper function for cleaning strings using remove_parentheses_with_keywords
    def clean_string(val: str, keywords: list[str]) -> str:
        """Clean a string by removing parenthetical segments containing keywords.

        Args:
            val: The string to clean
            keywords: List of keywords to search for in parenthetical segments

        Returns:
            The cleaned string with matching parenthetical segments removed

        """
        # Use the utility function defined above, passing loggers
        new_val = remove_parentheses_with_keywords(
            val,
            keywords,
            console_logger,
            error_logger,
        )
        # Clean up multiple spaces and strip whitespace
        new_val = re.sub(r"\s+", " ", new_val).strip()
        return new_val or ""  # Return an empty string if the result is empty after cleaning

    original_track = track_name
    original_album = album_name

    # Apply cleaning to track name and album name
    cleaned_track = clean_string(track_name, remaster_keywords)
    cleaned_album = clean_string(album_name, remaster_keywords)

    # Ensure cleaned_album is always a string (type hint for linters)
    cleaned_album = str(cleaned_album)

    # Remove specified album suffixes in a case-insensitive manner
    cleaned_album = _strip_album_suffixes(cleaned_album, compiled_suffixes, console_logger)

    # Log the cleaning results only if something changed
    if cleaned_track != original_track:
        console_logger.debug(
            "Cleaned track name: '%s' -> '%s'",
            original_track,
            cleaned_track,
        )
    if cleaned_album != original_album:
        console_logger.debug(
            "Cleaned album name: '%s' -> '%s'",
            original_album,
            cleaned_album,
        )

    return cleaned_track, cleaned_album


# noinspection PyArgumentEqualDefault
def _check_osascript_availability(error_logger: logging.Logger) -> bool:
    """Check if osascript is available and execute Music app status check.

    Args:
        error_logger: Logger for error output

    Returns:
        True if Music app is running, False otherwise

    """
    # SECURITY: Using hardcoded safe command with explicit validation,
    # No user input is passed to subprocess, preventing injection attacks
    osascript_path = "/usr/bin/osascript"

    # SECURITY: Verify osascript exists before execution
    if not Path(osascript_path).is_file():
        error_logger.error("osascript not found at expected path: %s", osascript_path)
        return False

    # SECURITY: Hardcoded safe AppleScript command with no variables
    apple_script = 'tell application "System Events" to (name of processes) contains "Music"'

    # SECURITY: Safe subprocess call with explicit parameters
    result = subprocess.run(  # noqa: S603
        [osascript_path, "-e", apple_script],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        shell=False,
    )
    # Log stderr from osascript if any
    if result.stderr:
        error_logger.warning(
            "AppleScript stderr during Music.app status check: %s",
            result.stderr.strip(),
        )

    return result.stdout.strip().lower() == "true"


def is_music_app_running(error_logger: logging.Logger) -> bool:
    """Check if the Music.app is currently running using subprocess.

    Args:
        error_logger: Logger for error output.

    Returns:
        True if Music.app is running, False otherwise.

    """
    try:
        return _check_osascript_availability(error_logger)
    except subprocess.TimeoutExpired:
        error_logger.warning("Music.app status check timed out after 10 seconds. Assuming Music.app is available.")
        # Optimistic: assume running to avoid false-negative blocking.
        # If Music.app isn't actually running, AppleScript commands will
        # fail later with clear error messages.
        return True
    except (subprocess.SubprocessError, OSError) as e:
        error_logger.exception("Unable to check Music.app status: %s", e)
        return False  # Assume not running on error
    except (ValueError, KeyError, AttributeError) as e:  # Catch data processing errors
        error_logger.exception(
            "Unexpected error checking Music.app status: %s",
            e,
        )
        return False
