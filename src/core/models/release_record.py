"""The release record every provider client hands to the scorer and the provider result cache stores."""

# Keep annotations evaluated so TypedDict exposes the correct runtime key metadata.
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
    genre: NotRequired[str | None]
    itunes_artist_id: NotRequired[int]
    catalog_artist_id: NotRequired[int | str]
    artist_alias: NotRequired[str]  # Search name verified by catalog artist ID and release


RELEASE_RECORD_REQUIRED_KEYS = frozenset(get_type_hints(_RequiredReleaseFields))
