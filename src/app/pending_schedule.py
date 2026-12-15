"""Schedule pending verification for the installed LaunchAgent."""

from __future__ import annotations

import ast
import json
import os
from dataclasses import dataclass
from errno import EBADF
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from core.models.cache_types import VerificationReason
from metrics.pending_reports import replace_durable

if TYPE_CHECKING:
    from core.models.cache_types import PendingAlbumEntry


_SEARCH_SOURCES = (
    "core/models/normalization.py",
    "core/models/search_strategy.py",
    "services/api/api_base.py",
    "services/api/applemusic.py",
    "services/api/discogs.py",
    "services/api/musicbrainz.py",
    "services/api/orchestrator.py",
    "services/api/request_executor.py",
    "services/api/year_score_resolver.py",
    "services/api/year_scoring.py",
    "services/api/year_search_coordinator.py",
)


def deployed_search_revision(project_root: Path) -> str | None:
    """Return the search revision when the installed launcher owns this run.

    Args:
        project_root: Directory containing the active main.py.

    Returns:
        A digest of the deployed year search or None for ordinary CLI invocations.

    Raises:
        OSError: If the checkout or inherited lock cannot be read.
    """
    local_root = Path.home() / ".local"
    if project_root != (local_root / "share/genreupdater/app").resolve():
        return None
    # common.sh opens the lock on FD 9 and run-daemon.sh passes it through timeout and uv.
    try:
        inherited_lock = os.fstat(9)
        installed_lock = (local_root / "state/genreupdater/run.lock").stat()
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno == EBADF:
            return None
        raise
    if not os.path.samestat(inherited_lock, installed_lock):
        return None

    digest = sha256()
    for source in _SEARCH_SOURCES:
        source_path = project_root / "src" / source
        syntax = ast.parse(source_path.read_bytes(), filename=str(source_path))
        digest.update(source.encode())
        digest.update(ast.dump(syntax).encode())
    return digest.hexdigest()


def _retry_key(entry: PendingAlbumEntry) -> str:
    """Identify the selected queue entry across invocations without keeping its metadata."""
    identity = [entry.artist, entry.album, entry.last_check_at.isoformat(), entry.attempt_count]
    return sha256(json.dumps(identity).encode()).hexdigest()


class _ScheduleState(BaseModel):
    """Remember which searches were activated and which early checks remain."""

    revision: str = ""
    seen: set[str] = Field(default_factory=set)
    early_retries: set[str] = Field(default_factory=set)
    main_next: bool = False


@dataclass(slots=True)
class PendingSchedule:
    """Keep the pending-only schedule under the caller's pending write lock."""

    path: Path
    _state: _ScheduleState

    @classmethod
    def open(cls, path: Path, revision: str, entries: list[PendingAlbumEntry]) -> PendingSchedule:
        """Restore the scheduled batch and enroll existing no-year entries for a new search.

        Args:
            path: The schedule file next to pending verification reports.
            revision: Digest identifying the installed release's search behavior.
            entries: The current queue, including entries whose checks are still in the future.

        Returns:
            The schedule for the current search revision.
        """
        try:
            state = _ScheduleState.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            state = _ScheduleState()
        schedule = cls(path, state)
        if revision != state.revision:
            state.revision = revision
            state.early_retries = set()
            if revision not in state.seen:
                state.early_retries = {_retry_key(entry) for entry in entries if entry.reason == VerificationReason.NO_YEAR_FOUND}
            state.seen.add(revision)
            schedule._save()
        return schedule

    def select(self, entries: list[PendingAlbumEntry], due: list[PendingAlbumEntry]) -> list[PendingAlbumEntry]:
        """Select due and still-current early entries in queue order.

        Args:
            entries: The current queue.
            due: Entries selected by the normal per-album rule.

        Returns:
            Each eligible entry once.
        """
        due_identities = {(entry.artist, entry.album) for entry in due}
        return [entry for entry in entries if (entry.artist, entry.album) in due_identities or self._is_early_retry(entry)]

    def start_pending(self) -> None:
        """Give the ordinary pipeline the next turn even if this run is interrupted."""
        if not self._state.main_next:
            self._state.main_next = True
            self._save()

    def take_main_turn(self) -> bool:
        """Use the reserved pipeline turn once and allow due verification on later runs."""
        if not self._state.main_next:
            return False
        self._state.main_next = False
        self._save()
        return True

    def claim_early_retry(self, entry: PendingAlbumEntry) -> bool:
        """Record a one-off retry before making external requests.

        Args:
            entry: The currently selected queue entry.

        Returns:
            Whether the lookup should refresh the saved release records.
        """
        if not self._is_early_retry(entry):
            return False
        self._state.early_retries.remove(_retry_key(entry))
        self._save()
        return True

    def _is_early_retry(self, entry: PendingAlbumEntry) -> bool:
        """Check whether this exact no-year entry still has an early retry."""
        return entry.reason == VerificationReason.NO_YEAR_FOUND and _retry_key(entry) in self._state.early_retries

    def _save(self) -> None:
        """Publish the latest schedule as one file."""
        replace_durable(self.path, self._state.model_dump_json().encode())
