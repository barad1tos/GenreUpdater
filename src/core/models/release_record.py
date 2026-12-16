"""The release record every provider client hands to the scorer and the provider result cache stores."""

# Keep annotations evaluated so TypedDict exposes the correct runtime key metadata.
from dataclasses import dataclass
from datetime import date
from typing import NotRequired, TypedDict, get_type_hints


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
