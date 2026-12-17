"""Release scoring system for music metadata evaluation.

This module contains the core scoring algorithm that evaluates music releases
to determine the most likely original release year. The scoring system considers
multiple factors including artist/album matching, release characteristics,
contextual information, and source reliability.

Extracted from the legacy external API service to enable modular usage
across different API providers while preserving the sophisticated scoring logic.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime as dt
from enum import StrEnum
from typing import Any, ClassVar, TypedDict

from anyascii import anyascii

from core.models.metadata_utils import remove_parentheses_with_keywords
from core.models.normalization import normalize_for_matching, normalize_search_name, normalize_split_title
from core.models.release_record import ReleaseRecord
from core.models.script_detection import ScriptType, detect_primary_script, get_all_scripts

from core.models.track_models import ScoringConfig

# Module-level constant for name normalization
_NON_ALPHANUM_PATTERN = r"[^\w\s]"
_RELEASE_KIND_SUFFIX = re.compile(r"\s[-\u2013\u2014]\s+(album|ep|single)\s*$", re.IGNORECASE)
_DISCOGS_FORMAT_KIND = re.compile(r"[(,]\s*(album|ep|single)\s*(?=[,)])", re.IGNORECASE)
_LOOKUP_EDITION_MARKERS = ["deluxe", "remaster", "reissue", "expanded edition", "anniversary edition", "special edition"]


class _ReleaseKind(StrEnum):
    """Release formats that can distinguish works with the same title."""

    ALBUM = "album"
    EP = "ep"
    SINGLE = "single"


_RELEASE_KINDS = {kind.value: kind for kind in _ReleaseKind}
_SHORT_RELEASES = frozenset({_ReleaseKind.EP, _ReleaseKind.SINGLE})


@dataclass(frozen=True, slots=True)
class _ReleaseMatch:
    """Known format and title evidence for one candidate."""

    requested_kind: _ReleaseKind | None
    catalog_kind: _ReleaseKind | None
    is_exact: bool

    def has_kind_conflict(self) -> bool:
        """Return whether two known formats identify different releases."""
        return self.requested_kind is not None and self.catalog_kind is not None and self.requested_kind != self.catalog_kind


def _split_release_kind(title: str) -> tuple[str, _ReleaseKind | None]:
    """Split a catalog-style release kind from the title used for matching."""
    suffix = _RELEASE_KIND_SUFFIX.search(title)
    if suffix and (base_title := title[: suffix.start()].strip()):
        return base_title, _RELEASE_KINDS[suffix[1].lower()]
    return title, None


def release_lookup_query(title: str, *, normalize_editions: bool = True) -> str:
    """Use the base title for discovery while keeping release kind evidence for confirmation."""
    return _lookup_title(title, normalize_editions=normalize_editions, markers=_LOOKUP_EDITION_MARKERS)[0]


def matches_catalog_release(record: ReleaseRecord, album: str, *, edition_markers: list[str] | None = None) -> bool:
    """Confirm a full title and reject conflicts with the catalog's own format."""
    _, requested_kind = _split_release_kind(album)
    catalog_kind = _RELEASE_KINDS.get((record["album_type"] or "").lower())
    if record["source"] == "discogs":
        catalog_kind = _discogs_release_kind(record["format"] or "")
    elif record["source"] == "itunes":
        # iTunes returns a generic collection type. Its title suffix carries the release kind.
        catalog_kind = None
    return not _ReleaseMatch(requested_kind, catalog_kind, False).has_kind_conflict() and matches_lookup_release(
        record["title"], album, edition_markers=edition_markers
    )


def matches_catalog_titles(title: str, titles: tuple[str, str], *, album_type: str = "", discogs_format: str = "") -> bool:
    """Check both pending titles against a concrete release, retaining its edition and known kind."""
    catalog_kind = _discogs_release_kind(discogs_format) if discogs_format else _RELEASE_KINDS.get(album_type.lower())
    return all(
        matches_lookup_release(title, requested, normalize_editions=False)
        and not _ReleaseMatch(_split_release_kind(requested)[1], catalog_kind, False).has_kind_conflict()
        for requested in titles
    )


def _artist_key(name: str) -> str:
    """Normalize artist spelling without folding one script into another."""
    return " ".join(_normalize_for_comparison(name.casefold().replace("&", " and ")).split())


def is_transliterated_artist(name: str, artist: str) -> bool:
    """Check whether differing scripts could represent the same spelling."""
    if _artist_key(name) == _artist_key(artist):
        return False
    target = _artist_key(anyascii(artist))
    return bool(target and _artist_key(anyascii(name)) == target and len(set(get_all_scripts(name)) | set(get_all_scripts(artist))) > 1)


def artist_search_terms(artist: str) -> tuple[str, ...]:
    """Search the original spelling and one distinct transliteration, when available."""
    alternate = anyascii(artist)
    return (artist, alternate) if is_transliterated_artist(alternate, artist) else (artist,)


def confirm_catalog_releases(records: list[ReleaseRecord], artist: str, album: str) -> list[ReleaseRecord]:
    """Return full release matches when the catalog credits resolve to a unique artist ID."""
    matched = [record for record in records if record.get("catalog_artist_id") and matches_catalog_release(record, album)]
    if len({record["catalog_artist_id"] for record in matched}) != 1:
        return []
    confirmed: list[ReleaseRecord] = []
    for record in matched:
        verified = ReleaseRecord(**record)
        verified["artist_alias"] = artist
        confirmed.append(verified)
    return confirmed


def record_for_alias_scoring(record: ReleaseRecord, artist: str, album: str, *, edition_markers: list[str] | None = None) -> ReleaseRecord:
    """Use a verified spelling for scoring while preserving the raw catalog credit."""
    alias = record.get("artist_alias")
    if (
        alias
        and (record.get("catalog_artist_id") or record.get("itunes_artist_id"))
        and _artist_key(alias) == _artist_key(artist)
        and matches_catalog_release(record, album, edition_markers=edition_markers)
    ):
        scoring_record = ReleaseRecord(**record)
        scoring_record["artist"] = alias
        return scoring_record
    return record


def _discogs_release_kind(format_details: str) -> _ReleaseKind | None:
    """Read the kind from a Discogs format description when every declared kind agrees."""
    kinds = {_RELEASE_KINDS[marker.lower()] for marker in _DISCOGS_FORMAT_KIND.findall(format_details)}
    return kinds.pop() if len(kinds) == 1 else None


def _release_type_name(release: dict[str, Any]) -> str:
    """Normalize the provider's primary or legacy release type."""
    return str(release.get("album_type") or release.get("type") or "").strip().lower()


def _normalize_for_comparison(text: str) -> str:
    """Normalize text for comparison by removing non-alphanumeric chars and lowercasing.

    Args:
        text: Text to normalize

    Returns:
        Normalized text suitable for comparison

    """
    return re.sub(_NON_ALPHANUM_PATTERN, "", text.lower()).strip()


def _title_key(title: str) -> str:
    """Reduce a title to the letters and digits two titles are compared by.

    The search's own rewrites apply ("III:Trauma" and "III Trauma", "Fire&Water" and "Fire and Water"), accents are
    folded, and spaces and punctuation are dropped, so the same title spelled two ways gives the same key.

    Args:
        title: Album or release title

    Returns:
        The comparison key
    """
    folded = unicodedata.normalize("NFKD", normalize_search_name(title.casefold()))
    return "".join(char for char in folded if char.isalnum())


def matches_lookup_release(title: str, album: str, *, normalize_editions: bool = True, edition_markers: list[str] | None = None) -> bool:
    """Require the full base title and compatible release kinds to confirm an artist lookup."""
    markers = [*_LOOKUP_EDITION_MARKERS, *edition_markers] if edition_markers else _LOOKUP_EDITION_MARKERS
    release_title, release_kind = _lookup_title(title, normalize_editions=normalize_editions, markers=markers)
    album_title, album_kind = _lookup_title(album, normalize_editions=normalize_editions, markers=markers)
    album_title = normalize_split_title(album_title)
    release_title = normalize_split_title(release_title)
    album_split = " / " in album_title
    release_split = " / " in release_title
    if album_split or release_split:
        # Honor explicit component boundaries when neither title needs an unspaced separator inferred.
        separator = " / " if album_split and release_split else "/"
        album_parts = tuple(_title_key(part) for part in album_title.split(separator))
        release_parts = tuple(_title_key(part) for part in release_title.split(separator))
    else:
        album_parts, release_parts = (_title_key(album_title),), (_title_key(release_title),)
    return all(album_parts) and album_parts == release_parts and not _ReleaseMatch(album_kind, release_kind, False).has_kind_conflict()


def _lookup_title(title: str, *, normalize_editions: bool, markers: list[str]) -> tuple[str, _ReleaseKind | None]:
    """Remove format metadata and, when requested, recognized edition labels."""
    if normalize_editions and ("(" in title or "[" in title):
        logger = logging.getLogger(__name__)
        title = remove_parentheses_with_keywords(title, markers, logger, logger)
    return _split_release_kind(title)


def _titles_related(release_title: str, album: str) -> bool:
    """Return True when one title contains the other, compared by _title_key.

    A release without a title is related to no album; an album without a name accepts any release. Each side of a
    split release ("Robot Hive / Exodus") is tried on its own, since the search keeps only the first side of a name.

    Args:
        release_title: Title the provider gave the release
        album: Album name searched for

    Returns:
        Whether the release can be this album or an edition of it
    """
    album_key = _title_key(album)
    release_keys = {_title_key(side) for side in release_title.split(" / ")} - {""}
    return any(album_key in release_key or release_key in album_key for release_key in release_keys)


# Type definitions for scoring context
class ArtistPeriodContext(TypedDict, total=False):
    """Context about an artist's active period."""

    start_year: int | None
    end_year: int | None


@dataclass(frozen=True, slots=True)
class ArtistContext:
    """What one year search knows about its artist: ISO country code and activity period."""

    region: str | None = None
    period: ArtistPeriodContext | None = None


class ReleaseScorer:
    """Release scoring system for evaluating music metadata quality.

    This class implements the sophisticated scoring algorithm that evaluates
    releases from different sources to determine the most likely original release.
    The algorithm considers multiple factors and applies configuration-driven
    scoring rules to ensure consistent and accurate results.

    Args:
        scoring_config: Typed scoring parameters (uses defaults if None)
        min_valid_year: Minimum valid year for releases
        definitive_score_threshold: Threshold for definitive scoring
        console_logger: Optional logger for debug output
        remaster_keywords: Keywords to identify edition suffixes
        major_market_codes: Country codes for major market bonus
        reissue_keywords: Title keywords that mark a release as a reissue, for every provider

    """

    # Default major market country codes used when none provided
    _DEFAULT_MARKET_CODES: ClassVar[list[str]] = ["us", "gb", "uk", "de", "jp", "fr"]

    def __init__(
        self,
        *,
        scoring_config: ScoringConfig | None = None,
        min_valid_year: int = 1900,
        definitive_score_threshold: int = 85,
        console_logger: logging.Logger | None = None,
        remaster_keywords: list[str] | None = None,
        major_market_codes: list[str] | None = None,
        reissue_keywords: list[str] | None = None,
    ) -> None:
        self.scoring_config: ScoringConfig = scoring_config or ScoringConfig(
            base_score=10,
            artist_exact_match_bonus=20,
            album_exact_match_bonus=25,
            perfect_match_bonus=10,
            album_variation_bonus=10,
            album_substring_penalty=-15,
            mb_release_group_match_bonus=50,
            type_album_bonus=15,
            type_ep_single_penalty=-10,
            type_compilation_live_penalty=-25,
            status_official_bonus=10,
            status_bootleg_penalty=-50,
            status_promo_penalty=-20,
            reissue_penalty=-30,
            year_diff_penalty_scale=-5,
            year_diff_max_penalty=-40,
            year_before_start_penalty=-25,
            year_after_end_penalty=-20,
            year_near_start_bonus=20,
            country_artist_match_bonus=10,
            country_major_market_bonus=5,
            source_mb_bonus=5,
            source_discogs_bonus=2,
            source_itunes_bonus=4,
        )
        self.min_valid_year = min_valid_year
        self.current_year = dt.now(UTC).year
        self.definitive_score_threshold = definitive_score_threshold
        self.console_logger = console_logger or logging.getLogger(__name__)
        self.remaster_keywords = remaster_keywords or []
        self.major_market_codes = major_market_codes or self._DEFAULT_MARKET_CODES
        self.reissue_keywords = [keyword.strip().lower() for keyword in reissue_keywords or [] if keyword.strip()]

        # Constants from the original implementation
        self.YEAR_LENGTH = 4

    # _get_default_scoring_config() removed — defaults live in
    # ScoringConfig Pydantic model (track_models.py) and constructor above

    @staticmethod
    def _normalize_name(name: str) -> str:
        """Normalize an artist or album name for matching.

        Converts to lowercase, removes special characters, normalizes whitespace,
        and handles common variations like '&' vs 'and'.

        Args:
            name: The name to normalize

        Returns:
            Normalized name string

        """
        if not name:
            return ""

        # Convert to lowercase
        normalized = name.lower()

        # Replace '&' with 'and'
        normalized = normalized.replace("&", "and")

        # Remove common punctuation and special characters
        normalized = re.sub(_NON_ALPHANUM_PATTERN, "", normalized)

        # Normalize whitespace (multiple spaces to single space)
        normalized = re.sub(r"\s+", " ", normalized)

        # Strip leading/trailing whitespace
        return normalized.strip()

    def _is_valid_year(
        self,
        year_str: str,
        min_valid_year: int | None = None,
    ) -> bool:
        """Check if a year string represents a valid release year.

        Args:
            year_str: Year string to validate
            min_valid_year: Minimum valid year (optional)

        Returns:
            True if the year is valid, False otherwise

        """
        if not year_str:
            return False

        if not year_str.isdigit() or len(year_str) != self.YEAR_LENGTH:
            return False

        try:
            year = int(year_str)
            min_year = min_valid_year or self.min_valid_year
            # Trust the system - if datetime accepts it, it's valid
            dt(year, 1, 1, tzinfo=UTC)
            return year >= min_year
        except (ValueError, OverflowError, OSError):
            return False

    def _validate_year(self, year_str: str, score_components: list[str]) -> tuple[int | None, bool]:
        """Validate year string and return parsed year if valid.

        Args:
            year_str: Year string to validate
            score_components: List to append validation messages to

        Returns:
            Tuple of (parsed_year, is_valid)

        """
        if not year_str or not year_str.isdigit() or len(year_str) != self.YEAR_LENGTH:
            score_components.append("Year Invalid Format: score=0")
            return None, False

        try:
            year = int(year_str)
        except ValueError:
            score_components.append("Year Invalid Format: score=0")
            return None, False

        try:
            # Let the system validate the year
            dt(year, 1, 1, tzinfo=UTC)
            if year >= self.min_valid_year:
                score_components.append(f"Year Valid: {year} (system validated)")
                return year, True

            score_components.append(f"Year Too Old: {year} < {self.min_valid_year}: score=0")
            return None, False
        except (ValueError, OverflowError, OSError):
            score_components.append(f"Year Invalid: {year} (system rejected): score=0")
            return None, False

    def _calculate_match_score(
        self,
        release_artist_norm: str,
        artist_norm: str,
        release_title_norm: str,
        album_norm: str,
        *,
        score_components: list[str],
    ) -> int:
        """Calculate core match quality score.

        Args:
            release_artist_norm: Normalized release artist name
            artist_norm: Normalized target artist name
            release_title_norm: Normalized release title
            album_norm: Normalized target album name
            score_components: List to append score messages to

        Returns:
            Match score adjustment

        """
        # Normalize target names using same method as release names
        # This ensures consistent comparison (both lowercased, punctuation removed)
        target_artist_norm = self._normalize_name(artist_norm)
        target_album_norm = self._normalize_name(album_norm)

        # Calculate artist match score
        artist_match_bonus, artist_score = self._calculate_artist_match(release_artist_norm, target_artist_norm, score_components)

        # Calculate album match score
        album_score = self._calculate_album_match(release_title_norm, target_album_norm, artist_match_bonus, score_components)

        return artist_score + album_score

    def _calculate_artist_match(
        self,
        release_artist_norm: str,
        target_artist_norm: str,
        score_components: list[str],
    ) -> tuple[int, int]:
        """Calculate artist match score.

        Args:
            release_artist_norm: Normalized release artist name
            target_artist_norm: Normalized target artist name
            score_components: List to append score messages to

        Returns:
            Tuple of (artist_match_bonus, score_adjustment)

        """
        cfg = self.scoring_config

        if release_artist_norm and release_artist_norm == target_artist_norm:
            bonus = cfg.artist_exact_match_bonus
            score_components.append(f"Artist Exact Match: +{bonus}")
            return bonus, bonus

        if not (release_artist_norm and target_artist_norm):
            return 0, 0

        # Artist doesn't match - apply penalties
        if target_artist_norm in release_artist_norm or release_artist_norm in target_artist_norm:
            # Partial match (substring) - moderate penalty
            penalty = cfg.artist_substring_penalty
            score_components.append(f"Artist Substring Mismatch: {penalty}")
            return 0, penalty

        # Check for cross-script comparison (e.g., Cyrillic target vs Latin result from iTunes)
        # iTunes returns Latinized artist names for non-Latin artists, but Cyrillic album titles
        # In this case, reduce penalty to allow album matching to carry the score
        if self._is_cross_script_comparison(target_artist_norm, release_artist_norm):
            penalty = cfg.artist_cross_script_penalty
            score_components.append(f"Artist Cross-Script (transliteration likely): {penalty}")
            return 0, penalty

        # Completely different artist - LARGE penalty
        # This prevents "Scorn - Evanescence" from matching "Evanescence - Evanescence"
        penalty = cfg.artist_mismatch_penalty
        score_components.append(f"Artist Mismatch: {penalty}")
        return 0, penalty

    @staticmethod
    def _is_cross_script_comparison(text1: str, text2: str) -> bool:
        """Check if two texts use different writing scripts.

        This detects cases like Cyrillic vs Latin comparison, which often indicates
        a transliteration (e.g., "Ляпис Трубецкой" vs "Lyapis Trubetskoy" from iTunes).

        Args:
            text1: First text to compare
            text2: Second text to compare

        Returns:
            True if texts use different scripts (one Latin, one non-Latin)

        """
        script1 = detect_primary_script(text1)
        script2 = detect_primary_script(text2)

        # Cross-script if one is Latin and the other is a non-Latin script
        non_latin_scripts = {
            ScriptType.CYRILLIC,
            ScriptType.CHINESE,
            ScriptType.JAPANESE,
            ScriptType.KOREAN,
            ScriptType.ARABIC,
            ScriptType.HEBREW,
            ScriptType.GREEK,
            ScriptType.THAI,
            ScriptType.DEVANAGARI,
        }

        is_text1_latin = script1 == ScriptType.LATIN
        is_text2_latin = script2 == ScriptType.LATIN
        is_text1_non_latin = script1 in non_latin_scripts
        is_text2_non_latin = script2 in non_latin_scripts

        return (is_text1_latin and is_text2_non_latin) or (is_text1_non_latin and is_text2_latin)

    @staticmethod
    def _is_soundtrack_artist(artist_norm: str) -> bool:
        """Check if artist name indicates a soundtrack or compilation.

        Soundtrack albums often have generic artist names like "Various Artists",
        "Original Soundtrack", "OST", etc. When searching APIs, the actual composer
        is returned (e.g., "Hans Zimmer" for Interstellar), so artist matching
        should be relaxed to rely on album name matching.

        Args:
            artist_norm: Normalized artist name to check

        Returns:
            True if artist name matches soundtrack/compilation patterns

        """
        if not artist_norm:
            return False

        # Exact matches (normalized, lowercase)
        soundtrack_artists = {
            "various artists",
            "various",
            "va",
            "ost",
            "original soundtrack",
            "original motion picture soundtrack",
            "original score",
            "soundtrack",
            "film soundtrack",
            "movie soundtrack",
            "game soundtrack",
            "video game soundtrack",
            "tv soundtrack",
            "television soundtrack",
            "compilation",
            "various performers",
        }

        artist_normalized = normalize_for_matching(artist_norm)

        # Check exact match
        if artist_normalized in soundtrack_artists:
            return True

        # Check if starts with common patterns
        soundtrack_prefixes = ("various ", "original ", "ost ", "soundtrack ")
        if any(artist_normalized.startswith(prefix) for prefix in soundtrack_prefixes):
            return True

        # Check if contains definitive soundtrack indicators
        return "soundtrack" in artist_normalized or "original score" in artist_normalized

    def _calculate_soundtrack_compensation(
        self,
        target_artist_norm: str,
        release_title_norm: str,
        target_album_norm: str,
        release_genre: str,
        score_components: list[str],
    ) -> int:
        """Calculate compensation bonus for soundtrack albums.

        When searching for soundtracks (artist = "Various Artists", "OST", etc.),
        APIs return the actual composer (e.g., "Hans Zimmer" for Interstellar).
        This causes a heavy artist mismatch penalty.

        This method compensates for that penalty ONLY when:
        1. Target artist is a soundtrack pattern (Various Artists, OST, etc.)
        2. Album names match (substring matching - handles suffixes like "- Original Soundtrack")
        3. API confirms the genre is "Soundtrack"

        Without all 3 conditions, we risk false positives like matching
        "Various Artists - Chill Vibes" with unrelated "John Smith - Chill Vibes".

        Args:
            target_artist_norm: Normalized target artist name
            release_title_norm: Normalized release title from API
            target_album_norm: Normalized target album name
            release_genre: Genre string from API response
            score_components: List to append score explanations

        Returns:
            Compensation bonus (positive int) if all conditions met, else 0

        """
        # Condition 1: Target artist must be a soundtrack pattern
        if not self._is_soundtrack_artist(target_artist_norm):
            return 0

        # Condition 2: Album names must match (one contains the other)
        if not _titles_related(release_title_norm, target_album_norm):
            return 0

        # Condition 3: API must confirm this is a soundtrack
        # Genre field may contain multiple genres or variations
        genre_lower = (release_genre or "").lower()
        is_soundtrack_genre = any(keyword in genre_lower for keyword in ("soundtrack", "score", "film music", "ost"))

        if not is_soundtrack_genre:
            return 0

        # All conditions met - apply compensation
        # This should offset the artist mismatch penalty (~-60) to allow
        # the album match and other factors to determine the final score
        compensation = self.scoring_config.soundtrack_compensation_bonus
        score_components.append(f"Soundtrack Compensation (album match + genre confirmed): +{compensation}")
        return compensation

    def _strip_edition_suffix(self, album_name: str) -> str:
        """Strip edition suffixes like (Deluxe), (Remastered) for fairer comparison.

        Uses remaster_keywords from config to identify edition suffix patterns.
        Only strips content in parentheses/brackets containing keywords.

        Args:
            album_name: Album name that may contain edition suffixes

        Returns:
            Album name with edition suffixes removed

        """
        if not self.remaster_keywords or not album_name:
            return album_name

        return remove_parentheses_with_keywords(
            album_name,
            self.remaster_keywords,
            self.console_logger,
            self.console_logger,  # Use same logger for errors
        )

    def _match_release(
        self,
        release: dict[str, Any],
        artist: str,
        album: str,
        source: str,
    ) -> tuple[str, str, _ReleaseMatch]:
        """Prepare comparable titles and distinguish albums, EPs, and singles before scoring."""
        target_title, requested_kind = _split_release_kind(album)
        title = self._strip_edition_suffix(release.get("title") or "")
        base_title, title_kind = _split_release_kind(title)
        catalog_kind = _RELEASE_KINDS.get(_release_type_name(release))
        if source == "itunes" and requested_kind is not None and catalog_kind == _ReleaseKind.ALBUM:
            # A generic iTunes collectionType is not evidence of a kind conflict.
            catalog_kind = None
        if source == "discogs" and catalog_kind is None and requested_kind is not None:
            # Discogs uses release/master in album_type and carries the format descriptors separately.
            catalog_kind = _discogs_release_kind(release.get("format") or "")
        artist_key = self._normalize_name(artist)
        title_key = _title_key(target_title)
        is_same_artist = bool(artist_key and artist_key == self._normalize_name(release.get("artist") or ""))
        has_base_match = is_same_artist and title_key == _title_key(base_title)
        if title_kind is not None and (requested_kind is not None or has_base_match):
            if source == "itunes" or catalog_kind is None:
                catalog_kind = title_kind
            if title_kind == catalog_kind:
                title = base_title

        is_exact = bool(is_same_artist and title_key and title_key == _title_key(title))
        return title, target_title, _ReleaseMatch(requested_kind, catalog_kind, is_exact)

    def _calculate_album_match(
        self,
        release_title_norm: str,
        target_album_norm: str,
        artist_match_bonus: int,
        score_components: list[str],
    ) -> int:
        """Calculate album title match score.

        Args:
            release_title_norm: Normalized release title
            target_album_norm: Normalized target album name
            artist_match_bonus: Bonus from artist matching (for perfect match calculation)
            score_components: List to append score messages to

        Returns:
            Score adjustment

        """
        cfg = self.scoring_config

        # Use shared normalization helper (edition stripping happens earlier in pipeline)
        comp_release_title = _normalize_for_comparison(release_title_norm)
        comp_album_norm = _normalize_for_comparison(target_album_norm)

        if comp_release_title == comp_album_norm:
            bonus = cfg.album_exact_match_bonus
            score_components.append(f"Album Exact Match: +{bonus}")
            if artist_match_bonus > 0:
                perfect_bonus = cfg.perfect_match_bonus
                score_components.append(f"Perfect Artist+Album Match: +{perfect_bonus}")
                return bonus + perfect_bonus
            return bonus

        if self._is_album_variation(comp_release_title, comp_album_norm):
            bonus = cfg.album_variation_bonus
            score_components.append(f"Album Variation (Suffix): +{bonus}")
            return bonus

        if self._is_album_variation(comp_album_norm, comp_release_title):
            bonus = cfg.album_variation_bonus
            score_components.append(f"Album Variation (Search Suffix): +{bonus}")
            return bonus

        # score_original_release drops releases whose title is unrelated (by _title_key), so the rest only partly match
        penalty = cfg.album_substring_penalty
        score_components.append(f"Album Substring Mismatch: {penalty}")
        return penalty

    @staticmethod
    def _is_album_variation(title1: str, title2: str) -> bool:
        """Check if title1 is a variation of title2 (e.g., with suffix in parentheses)."""
        return title1.startswith(title2) and bool(re.match(r"^[([^)\]]+[)\]]$", title1[len(title2) :].strip()))

    def _calculate_release_characteristics_score(
        self,
        release: dict[str, Any],
        year_str: str,
        source: str,
        score_components: list[str],
        *,
        release_match: _ReleaseMatch,
    ) -> tuple[int, int | None]:
        """Calculate release characteristics score and extract RG first year.

        Args:
            release: Release metadata dictionary
            year_str: Release year string
            source: Data source name
            score_components: List to append score messages to
            release_match: Format and title evidence from the search

        Returns:
            Tuple of (characteristics_score, rg_first_year)

        """
        cfg = self.scoring_config
        char_score = 0
        rg_first_year = None

        # Release Group First Date Match (MusicBrainz or Discogs Master Release)
        rg_first_date_str = release.get("releasegroup_first_date")
        if rg_first_date_str and isinstance(rg_first_date_str, str):
            rg_first_year = self._extract_rg_first_year(rg_first_date_str)
            # Only MusicBrainz gets the release group match bonus (RG is a MB concept)
            # Year diff penalty applies to all sources with rg_first_year
            # A promo with a loose title match cannot establish the first release of the requested single or EP.
            status = str(release.get("status", "")).lower()
            is_loose_promo = release_match.catalog_kind in _SHORT_RELEASES and not release_match.is_exact and "promo" in status
            if not is_loose_promo and rg_first_year is not None and source == "musicbrainz" and year_str == str(rg_first_year):
                rg_match_bonus = cfg.mb_release_group_match_bonus
                char_score += rg_match_bonus
                score_components.append(f"MB RG First Date Match: +{rg_match_bonus}")

        # Release Type scoring
        char_score += self._score_release_type(release, source, score_components, release_match=release_match)

        # Release Status scoring
        char_score += self._score_release_status(release, score_components)

        # Reissue penalty
        title = str(release.get("title") or "").lower()
        if any(keyword in title for keyword in self.reissue_keywords):
            penalty = cfg.reissue_penalty
            char_score += penalty
            score_components.append(f"Reissue Indicator: {penalty}")

        return char_score, rg_first_year

    def _extract_rg_first_year(self, rg_first_date_str: str) -> int | None:
        """Extract RG first year from date string.

        Note: Score component logging is handled by caller based on source.
        """
        try:
            rg_year_str = rg_first_date_str.split("-", maxsplit=1)[0]
            if len(rg_year_str) == self.YEAR_LENGTH and rg_year_str.isdigit():
                return int(rg_year_str)
        except (IndexError, ValueError, TypeError) as exc:
            self.console_logger.debug("Failed to extract RG first year from '%s': %s", rg_first_date_str, exc)
        return None

    def _score_release_type(self, release: dict[str, Any], source: str, score_components: list[str], *, release_match: _ReleaseMatch) -> int:
        """Score release type (album, EP, single, etc.)."""
        cfg = self.scoring_config
        if release_match.catalog_kind in _SHORT_RELEASES and release_match.is_exact:
            if release_match.requested_kind is not None:
                score_components.append(f"Requested EP/Single: +{cfg.type_album_bonus}")
                return cfg.type_album_bonus
            if source == "itunes":
                score_components.append("Exact iTunes EP/Single: neutral format")
                return 0

        release_type = release_match.catalog_kind or _release_type_name(release)
        if (
            source == "itunes"
            and release_match.requested_kind is not None
            and release_match.catalog_kind is None
            and release_type == _ReleaseKind.ALBUM
        ):
            score_components.append("iTunes collection type: unknown format")
            return 0

        if "album" in release_type:
            bonus = cfg.type_album_bonus
            score_components.append(f"Type Album: +{bonus}")
            return bonus
        if any(t in release_type for t in ["ep", "single"]):
            penalty = cfg.type_ep_single_penalty
            score_components.append(f"Type EP/Single: {penalty}")
            return penalty
        if any(t in release_type for t in ["compilation", "live", "soundtrack", "remix"]):
            penalty = cfg.type_compilation_live_penalty
            score_components.append(f"Type Comp/Live/Remix/Soundtrack: {penalty}")
            return penalty
        return 0

    def _score_release_status(self, release: dict[str, Any], score_components: list[str]) -> int:
        """Score release status (official, bootleg, promo, etc.)."""
        cfg = self.scoring_config
        status = str(release.get("status", "")).lower()

        if status == "official":
            bonus = cfg.status_official_bonus
            score_components.append(f"Status Official: +{bonus}")
            return bonus
        if any(s in status for s in ["bootleg", "unofficial", "pseudorelease"]):
            penalty = cfg.status_bootleg_penalty
            score_components.append(f"Status Bootleg/Unofficial: {penalty}")
            return penalty
        if any(s in status for s in ["promotion", "promo", "promotional"]):
            penalty = cfg.status_promo_penalty
            score_components.append(f"Status Promo: {penalty}")
            return penalty
        return 0

    def _calculate_contextual_score(
        self,
        year: int,
        rg_first_year: int | None,
        period: ArtistPeriodContext | None,
        score_components: list[str],
    ) -> int:
        """Calculate contextual factors score (artist period, year differences).

        Args:
            year: Validated release year
            rg_first_year: Release group first year (if available)
            period: Artist activity period of the search being scored
            score_components: List to append score messages to

        Returns:
            Contextual score adjustment

        """
        contextual_score = 0

        # Apply Artist Activity Period Context
        if period:
            contextual_score += self._score_artist_period(year, period, score_components)

        # Penalty based on difference from RG First Year
        if rg_first_year and year > rg_first_year + 1:
            contextual_score += self._score_year_difference(year, rg_first_year, score_components)

        return contextual_score

    def _score_artist_period(self, year: int, period: ArtistPeriodContext, score_components: list[str]) -> int:
        """Score based on artist activity period context."""
        cfg = self.scoring_config
        period_score = 0
        start_year: int | None = period.get("start_year")
        end_year: int | None = period.get("end_year")

        # Penalty if the year is before the artist's start (allow 1-year grace)
        # Config values are expected to be negative (per schema Field(le=0))
        if start_year and year < start_year - 1:
            years_before = start_year - year
            penalty = cfg.year_before_start_penalty
            period_score += penalty
            score_components.append(f"Year Before Start ({years_before} yrs): {penalty}")

        # Penalty if the year is after the artist's end (allow 3-year grace)
        if end_year and year > end_year + 3:
            years_after = year - end_year
            penalty_after = cfg.year_after_end_penalty
            period_score += penalty_after
            score_components.append(f"Year After End ({years_after} yrs): {penalty_after}")

        # Bonus if year is near artist start
        if start_year and 0 <= (year - start_year) <= 1:
            near_start_bonus = cfg.year_near_start_bonus
            period_score += near_start_bonus
            score_components.append(f"Year Near Start: +{near_start_bonus}")

        return period_score

    def _score_year_difference(self, year: int, rg_first_year: int, score_components: list[str]) -> int:
        """Score penalty based on the difference from the release group first year."""
        cfg = self.scoring_config
        year_diff = year - rg_first_year
        penalty_scale = cfg.year_diff_penalty_scale
        max_penalty = cfg.year_diff_max_penalty
        year_diff_penalty = max(max_penalty, (year_diff - 1) * penalty_scale)
        score_components.append(f"Year Diff from RG Date ({year_diff} yrs): {year_diff_penalty}")
        return year_diff_penalty

    def _calculate_country_score(
        self,
        release: dict[str, Any],
        artist_region: str | None,
        score_components: list[str],
    ) -> int:
        """Calculate country/region matching score.

        Args:
            release: Release metadata dictionary
            artist_region: Artist's region/country
            score_components: List to append score messages to

        Returns:
            Country score adjustment

        """
        cfg = self.scoring_config
        release_country = (release.get("country") or "").lower()
        artist_region_normalized = (artist_region or "").lower()

        # Normalize equivalent country codes (UK/GB are the same)
        country_aliases = {"uk": "gb"}
        release_country = country_aliases.get(release_country, release_country)
        artist_region_normalized = country_aliases.get(artist_region_normalized, artist_region_normalized)

        if not release_country:
            return 0

        # The major-market bonus depends on the release alone, so an unknown artist region only rules out the match
        if artist_region_normalized and release_country == artist_region_normalized:
            bonus = cfg.country_artist_match_bonus
            score_components.append(f"Country Matches Artist Region ({artist_region_normalized.upper()}): +{bonus}")
            return bonus
        if release_country in self.major_market_codes:
            market_bonus = cfg.country_major_market_bonus
            score_components.append(f"Country Major Market ({release_country.upper()}): +{market_bonus}")
            return market_bonus
        return 0

    def _calculate_source_score(self, source: str, score_components: list[str]) -> int:
        """Calculate source reliability score.

        Args:
            source: Data source name
            score_components: List to append score messages to

        Returns:
            Source reliability score adjustment

        """
        cfg = self.scoring_config
        source_adjustment = 0

        if source == "musicbrainz":
            source_adjustment = cfg.source_mb_bonus
        elif source == "discogs":
            source_adjustment = cfg.source_discogs_bonus
        elif source == "itunes":
            source_adjustment = cfg.source_itunes_bonus

        if source_adjustment != 0:
            score_components.append(f"Source {source.title()}: {source_adjustment:+}")

        return source_adjustment

    def score_original_release(
        self,
        release: dict[str, Any],
        artist_norm: str,
        album_norm: str,
        *,
        artist_context: ArtistContext,
        source: str = "unknown",
        album_orig: str | None = None,
    ) -> int:
        """REVISED scoring function prioritizing original release indicators (v3).

        This is the core scoring algorithm that evaluates a release against multiple
        criteria to determine how likely it is to be the original release of an album.

        The scoring considered:
        1. Core match quality (artist/album name matching)
        2. Release characteristics (type, status, reissue indicators)
        3. Contextual factors (year validation, artist activity period)
        4. Source reliability (MusicBrainz > iTunes > Discogs)

        Args:
            release: Dictionary containing release metadata
            artist_norm: Normalized artist name for matching
            album_norm: Normalized album name for matching
            artist_context: Region and activity period of the artist this search is for
            source: Source of the release data (musicbrainz, discogs, itunes)
            album_orig: Original album name with parentheses for edition stripping

        Returns:
            Integer score (0-100+) indicating release quality/originality; 0 for an invalid year or a title unrelated
            to the album

        """
        cfg = self.scoring_config
        score: int = cfg.base_score
        score_components: list[str] = []

        # Extract key fields
        release_title_orig = release.get("title", "") or ""
        release_artist_orig = release.get("artist", "") or ""
        year_str = release.get("year", "") or ""
        source = release.get("source", source)

        # Strip edition suffixes BEFORE normalization (preserves parentheses for stripping)
        target_title = self._strip_edition_suffix(album_orig) if album_orig else album_norm
        release_title_stripped, target_title, release_match = self._match_release(release, artist_norm, target_title, source)
        release_title_norm = self._normalize_name(release_title_stripped)
        release_artist_norm = self._normalize_name(release_artist_orig)

        # Validate year first (early return if invalid)
        validated_year, is_valid = self._validate_year(year_str, score_components)
        if not is_valid or validated_year is None:
            return 0

        # At this point, validated_year is guaranteed to be int
        year: int = validated_year

        # Another release by the artist says nothing about this album's year, however well the rest matches
        if not _titles_related(release_title_stripped, target_title):
            self.console_logger.debug("Skipping '%s' (%s) [%s]: its title is unrelated to the album", release_title_orig, year_str, source)
            return 0
        if release_match.has_kind_conflict():
            self.console_logger.debug("Skipping '%s' (%s) [%s]: its release kind differs from the album", release_title_orig, year_str, source)
            return 0

        # Apply penalties for current and future year releases
        if year > self.current_year:
            # Future years are suspicious (likely incorrect data)
            future_penalty = cfg.future_year_penalty
            score += future_penalty
            score_components.append(f"Future Year ({year}): {future_penalty}")
        elif year == self.current_year:
            # Current year: small penalty to prefer earlier releases when ambiguous
            current_year_penalty = cfg.current_year_penalty
            score += current_year_penalty
            if current_year_penalty != 0:
                score_components.append(f"Current Year ({year}): {current_year_penalty}")

        # Calculate score components
        score += self._calculate_match_score(
            release_artist_norm,
            artist_norm,
            release_title_norm,
            target_title,
            score_components=score_components,
        )

        # Soundtrack compensation: if target is "Various Artists" etc., but album matches exactly
        # and API confirms it's a soundtrack, compensate for the artist mismatch penalty
        score += self._calculate_soundtrack_compensation(
            target_artist_norm=artist_norm,
            release_title_norm=release_title_norm,
            target_album_norm=target_title,
            release_genre=release.get("genre", ""),
            score_components=score_components,
        )

        char_score, rg_first_year = self._calculate_release_characteristics_score(
            release, year_str, source, score_components, release_match=release_match
        )
        score += char_score

        score += self._calculate_contextual_score(year, rg_first_year, artist_context.period, score_components)
        score += self._calculate_country_score(release, artist_context.region, score_components)
        score += self._calculate_source_score(source, score_components)

        final_score = max(0, score)

        # Debug logging for significant scores
        if final_score > self.definitive_score_threshold - 20 or any("penalty" in comp.lower() for comp in score_components):
            debug_log_msg = f"Score Calculation for '{release_title_orig}' ({year_str}) [{source}]:\n"
            debug_log_msg += "\n".join([f"  - {comp}" for comp in score_components])
            debug_log_msg += f"\n  ==> Final Score: {final_score}"
            self.console_logger.debug(debug_log_msg)

        return final_score


# Factory function for easy usage
def create_release_scorer(
    *,
    scoring_config: ScoringConfig | None = None,
    min_valid_year: int = 1900,
    definitive_score_threshold: int = 85,
    console_logger: logging.Logger | None = None,
    remaster_keywords: list[str] | None = None,
    major_market_codes: list[str] | None = None,
    reissue_keywords: list[str] | None = None,
) -> ReleaseScorer:
    """Create a configured ReleaseScorer instance.

    Args:
        scoring_config: Typed scoring parameters (uses defaults if None)
        min_valid_year: Minimum valid year for releases
        definitive_score_threshold: Threshold for definitive scoring
        console_logger: Optional logger for debug output
        remaster_keywords: Keywords to identify edition suffixes
        major_market_codes: Country codes for major market bonus
        reissue_keywords: Title keywords that mark a release as a reissue

    Returns:
        Configured ReleaseScorer instance

    """
    return ReleaseScorer(
        scoring_config=scoring_config,
        min_valid_year=min_valid_year,
        definitive_score_threshold=definitive_score_threshold,
        console_logger=console_logger,
        remaster_keywords=remaster_keywords,
        major_market_codes=major_market_codes,
        reissue_keywords=reissue_keywords,
    )
