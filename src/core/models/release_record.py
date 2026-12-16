"""The release record every provider client hands to the scorer and the provider result cache stores."""

# Keep annotations evaluated so TypedDict exposes the correct runtime key metadata.
from calendar import monthrange
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Literal, NotRequired, TypedDict, get_type_hints

from core.models.normalization import normalize_for_matching
from core.models.validators import is_valid_year


class _RequiredReleaseFields(TypedDict):
    """Fields required in every provider release and its cached representation."""

    title: str
    year: str | None
    artist: str | None
    album_type: str | None
    country: str | None
    status: str | None
    format: str | None
    label: str | None
    source: str


class ReleaseRecord(_RequiredReleaseFields):
    """One provider release as every client hands it to the scorer, and as the provider result cache stores it.

    It holds provider metadata and evidence from the search that found it, independent of the clock and scoring context.
    """

    releasegroup_first_date: NotRequired[str]  # The release group's first date, for the release-group match
    release_date: NotRequired[str]  # Catalog calendar date, when published separately from the year
    genre: NotRequired[str | None]
    itunes_artist_id: NotRequired[int]
    catalog_artist_id: NotRequired[int | str]
    artist_alias: NotRequired[str]  # Search name verified by catalog artist ID and release


RELEASE_RECORD_REQUIRED_KEYS = frozenset(get_type_hints(_RequiredReleaseFields))


@dataclass(frozen=True, slots=True)
class CatalogRelease:
    """One concrete catalog release and its complete track list."""

    provider: Literal["itunes", "discogs", "musicbrainz"]
    release_id: str
    year: str
    track_names: tuple[str, ...]

    def matches_library(self, year: str, track_names: Iterable[str]) -> bool:
        """Check the settled library year and track names, preserving repeated titles."""
        return self.year == year and Counter(map(normalize_for_matching, self.track_names)) == Counter(map(normalize_for_matching, track_names))


@dataclass(frozen=True, slots=True)
class PlannedRelease:
    """A confirmed release is scheduled for a specific day. Its year is fill-only."""

    release_date: date

    @property
    def year(self) -> str:
        """Return the scheduled year in the library's format."""
        return str(self.release_date.year)


type YearLookupResult = tuple[str | PlannedRelease | None, bool, int, dict[str, int]]


def parse_release_date(value: object) -> date | None:
    """Parse a complete, canonical calendar date from a catalog or the pending queue."""
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def released_catalog_year(release_date: object, today: date, *, stated_year: str | None = None) -> str | None:
    """Accept an exact or partial catalog date if its latest possible day is today or earlier."""
    if isinstance(release_date, str):
        date_text = release_date or stated_year or ""
    elif release_date is None:
        date_text = stated_year or ""
    else:
        return None
    year = date_text.partition("-")[0]
    if (
        len(year) != 4
        or not year.isascii()
        or not year.isdecimal()
        or not is_valid_year(year, current_year=today.year)
        or (stated_year is not None and stated_year != year)
    ):
        return None
    if date_text in (year, f"{year}-00", f"{year}-00-00"):
        latest_day = date(int(year), 12, 31)
    elif len(date_text) == 7 or (len(date_text) == 10 and date_text.endswith("-00")):
        first_day = parse_release_date(f"{date_text[:7]}-01")
        latest_day = first_day.replace(day=monthrange(first_day.year, first_day.month)[1]) if first_day else None
    else:
        latest_day = parse_release_date(date_text)
    return year if latest_day is not None and latest_day <= today else None


def has_released_year(record: ReleaseRecord, today: date) -> bool:
    """Check whether a record can give a historical or current year without a planned-date lookup."""
    year = record["year"]
    return bool(
        year
        and year.isascii()
        and year.isdecimal()
        and int(year) <= today.year
        and (parse_release_date(record.get("release_date")) or today) <= today
    )
