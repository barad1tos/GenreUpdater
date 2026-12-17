"""The release record every provider client hands to the scorer and the provider result cache stores."""

# Keep annotations evaluated so TypedDict exposes the correct runtime key metadata.
from calendar import monthrange
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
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
    catalog_release_id: NotRequired[str]  # Concrete edition used to retrieve the tracklist
    catalog_storefront: NotRequired[str]  # iTunes storefront where the edition was found


RELEASE_RECORD_REQUIRED_KEYS = frozenset(get_type_hints(_RequiredReleaseFields))


@dataclass(frozen=True, slots=True)
class CatalogTrack:
    """Track identity and optional playing time in milliseconds."""

    name: str
    duration_ms: int | None = None


type LibraryTracklist = tuple[CatalogTrack, ...] | Callable[[], Awaitable[tuple[CatalogTrack, ...]]]


class TracklistEvidence(TypedDict, total=False):
    """Optional keyword argument for a year lookup with library track evidence."""

    tracklist: tuple[CatalogTrack, ...]


def tracklist_evidence(tracks: Iterable[CatalogTrack]) -> TracklistEvidence:
    """Skip track lookup when an untimed single adds only its title."""
    tracklist = tuple(tracks)
    if len(tracklist) > 1 or any(track.duration_ms for track in tracklist):
        return {"tracklist": tracklist}
    return {}


def tracklist_still_current(expected: Sequence[CatalogTrack], observed: Sequence[CatalogTrack]) -> bool:
    """Require the fresh library read to agree with the evidence used for scoring."""
    return Counter(expected) == Counter(observed)


TRACKLIST_EXACT_BONUS = 28


def _duration_groups(tracks: Sequence[CatalogTrack]) -> dict[str, list[int]]:
    """Keep repeated track titles and their available durations together."""
    groups: dict[str, list[int]] = defaultdict(list)
    for track in tracks:
        groups[normalize_for_matching(track.name)].append(track.duration_ms or 0)
    return groups


def tracklist_bonus(library: Sequence[CatalogTrack], catalog: Sequence[CatalogTrack], *, whole_seconds: bool) -> int:
    """Reward a complete title match, with extra weight for reliable duration evidence."""
    library_groups = _duration_groups(library)
    catalog_groups = _duration_groups(catalog)
    if (
        not library_groups
        or "" in library_groups
        or {name: len(values) for name, values in library_groups.items()} != {name: len(values) for name, values in catalog_groups.items()}
    ):
        return 0

    # Sort lengths only within a repeated title. Library playlist order need not be album order.
    differences: list[int] = []
    for name, library_values in library_groups.items():
        library_times = sorted(value for value in library_values if value > 0)
        catalog_times = sorted(value for value in catalog_groups[name] if value > 0)
        if len(library_times) == len(catalog_times) == len(library_values):
            differences.extend(abs(left - right) for left, right in zip(library_times, catalog_times, strict=True))

    tolerance_ms = 1000 if whole_seconds else 1500
    if any(difference > tolerance_ms for difference in differences):
        return 0
    if len(differences) != len(library):
        return 8
    if whole_seconds:
        return 14
    return 18 if any(differences) else TRACKLIST_EXACT_BONUS


@dataclass(frozen=True, slots=True)
class CatalogRelease:
    """One concrete catalog release and its complete track list."""

    provider: Literal["itunes", "discogs", "musicbrainz"]
    release_id: str
    year: str
    track_names: tuple[str, ...]
    tracklist: tuple[CatalogTrack, ...] = ()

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
