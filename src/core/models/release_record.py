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

    It holds only what the provider answered: nothing that depends on the artist context, the clock or configuration.
    """

    releasegroup_first_date: NotRequired[str]  # The release group's first date, for the release-group match
    genre: NotRequired[str | None]


RELEASE_RECORD_REQUIRED_KEYS = frozenset(get_type_hints(_RequiredReleaseFields))
