"""Persist pending verification writes and export their CSV reports."""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from core.models.track_models import ChangeLogEntry
from core.tracks.track_delta import year_text
from metrics.change_reports import save_changes_report

if TYPE_CHECKING:
    import logging
    from collections.abc import Generator, Mapping

    from core.models.track_models import AppConfig
    from core.tracks.track_delta import TrackState

_CHANGES = TypeAdapter(list[ChangeLogEntry])


def replace_durable(path: Path, data: bytes) -> None:
    """Publish a complete file only after its contents have been flushed.

    Args:
        path: Destination in an existing directory.
        data: Complete contents to publish.
    """
    with TemporaryDirectory(dir=path.parent) as temporary_dir:
        temporary = Path(temporary_dir) / path.name
        with temporary.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)


class PendingWriteState(BaseModel):
    """Confirmed changes and candidates whose writes have no acknowledgement."""

    confirmed: list[ChangeLogEntry] = Field(default_factory=list)
    prepared: list[ChangeLogEntry] = Field(default_factory=list)
    outside_edits: set[tuple[str, str]] = Field(default_factory=set)


@dataclass
class PendingWriteJournal:
    """Record one run's writes under the same report identity across restarts."""

    path: Path
    state: PendingWriteState

    def _persist(self, state: PendingWriteState) -> None:
        replace_durable(self.path, state.model_dump_json().encode())
        self.state = state

    def prepare(self, changes: list[ChangeLogEntry]) -> None:
        """Record the album's candidates before its first Music.app write."""
        self._persist(PendingWriteState(confirmed=self.state.confirmed, prepared=[*self.state.prepared, *changes]))

    def confirm(self, changes: list[ChangeLogEntry]) -> None:
        """Record acknowledgements and retain all candidates without a reply."""
        if changes:
            acknowledged = {_write_key(change) for change in changes}
            unconfirmed = [change for change in self.state.prepared if _write_key(change) not in acknowledged]
            self._persist(PendingWriteState(confirmed=[*self.state.confirmed, *changes], prepared=unconfirmed))

    def skip(self, track_id: str) -> None:
        """Acknowledge that Music.app refused a write, leaving other in-flight writes recoverable."""
        prepared = [change for change in self.state.prepared if change.track_id != track_id]
        if len(prepared) != len(self.state.prepared):
            # The acknowledgement is known even if the disk write fails. The current run must not recover it as a write.
            self.state = self.state.model_copy(update={"prepared": prepared})
            self._persist(self.state)

    def reconcile(self, observed: Mapping[str, TrackState]) -> set[tuple[str, str]]:
        """Confirm in-flight writes whose target year is visible in Music.app."""
        outside_edits = self.state.outside_edits | _find_outside_edits(self.state, observed)
        if self.state.prepared or outside_edits != self.state.outside_edits:
            recovered = [change for change in self.state.prepared if _matches_write(change, observed)]
            self._persist(PendingWriteState(confirmed=[*self.state.confirmed, *recovered], outside_edits=outside_edits))
        return outside_edits

    def snapshot_changes(self, observed: Mapping[str, TrackState]) -> list[ChangeLogEntry]:
        """Select confirmed years still visible in Music.app for the local snapshot."""
        return [change for change in self.state.confirmed if _matches_write(change, observed)]

    def finish(self) -> None:
        """Consume the journal after publishing both outputs."""
        self.path.unlink(missing_ok=True)


def _matches_write(change: ChangeLogEntry, observed: Mapping[str, TrackState]) -> bool:
    track = observed.get(change.track_id)
    return track is not None and track.year == change.year_set_by_mgu


def _write_key(change: ChangeLogEntry) -> tuple[str, str | None, str | None]:
    return change.track_id, change.year_before_mgu, change.year_set_by_mgu


def _find_outside_edits(state: PendingWriteState, observed: Mapping[str, TrackState]) -> set[tuple[str, str]]:
    known_years = {change.track_id: {change.year_set_by_mgu} for change in state.confirmed}
    for change in state.prepared:
        known_years[change.track_id] = {year_text(change.year_before_mgu), change.year_set_by_mgu}
    return {
        (change.artist, change.album_name)
        for change in (*state.confirmed, *state.prepared)
        if (track := observed.get(change.track_id)) is not None and track.year not in known_years[change.track_id]
    }


@dataclass
class PendingReports:
    """Publish one CSV per pending verification run, with disk-backed export retries."""

    config: AppConfig
    console_logger: logging.Logger
    error_logger: logging.Logger

    @property
    def _staging_dir(self) -> Path:
        return Path(self.config.logs_base_dir) / "pending_reports"

    @property
    def schedule_path(self) -> Path:
        """Locate the LaunchAgent scheduler state alongside its recovery journals."""
        return self._staging_dir / "schedule.json"

    @contextmanager
    def lock_writes(self) -> Generator[int | None]:
        """Prevent a second verification from recovering an active writer."""
        self._staging_dir.mkdir(parents=True, exist_ok=True)
        with (self._staging_dir / "writes.lock").open("a+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.console_logger.warning("Another library update is holding the pending write lock at %s", self._staging_dir)
                yield None
            else:
                yield handle.fileno()

    def new_journal(self) -> PendingWriteJournal:
        """Allocate a report identity without staging an empty write."""
        path = self._staging_dir / f"changes_pending_{time.time_ns()}_{uuid4().hex}.journal"
        return PendingWriteJournal(path, PendingWriteState())

    def journal_paths(self) -> list[Path]:
        """Find unfinished journals in the order their runs started."""
        try:
            return sorted(path for path in self._staging_dir.iterdir() if path.match("changes_pending_*.journal"))
        except FileNotFoundError:
            return []

    def has_unfinished_writes(self) -> bool:
        """Return whether a prior run left a pending write journal or staged report."""
        return bool(self.journal_paths() or self._staged_paths())

    @staticmethod
    def load_journal(path: Path) -> PendingWriteJournal:
        """Load an unfinished journal without overwriting unreadable data."""
        return PendingWriteJournal(path, PendingWriteState.model_validate_json(path.read_bytes()))

    def save(self, changes: list[ChangeLogEntry], *, journal: PendingWriteJournal) -> bool:
        """Stage acknowledged changes and try to export their CSV."""
        staged = journal.path.with_suffix(".json")
        replace_durable(staged, _CHANGES.dump_json(changes))
        return self._export(staged)

    def retry(self) -> bool:
        """Export previously staged changes before the next pending verification."""
        try:
            staged_reports = self._staged_paths()
        except OSError:
            self.error_logger.exception("Cannot read pending report staging directory %s", self._staging_dir)
            return False

        return all(self._export(staged) for staged in staged_reports)

    def _staged_paths(self) -> list[Path]:
        """Find CSV reports awaiting export in run order."""
        try:
            return sorted(path for path in self._staging_dir.iterdir() if path.match("changes_pending_*.json"))
        except FileNotFoundError:
            return []

    def _export(self, staged: Path) -> bool:
        """Publish a report under its stable name, then discard its staging copy."""
        report_path = Path(self.config.logs_base_dir) / "csv" / staged.with_suffix(".csv").name
        try:
            if not report_path.is_file():
                changes = _CHANGES.validate_json(staged.read_bytes())
                report_path.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=report_path.parent) as temporary_dir:
                    temporary_report = Path(temporary_dir) / report_path.name
                    if not save_changes_report(
                        changes,
                        str(temporary_report),
                        console_logger=self.console_logger,
                        error_logger=self.error_logger,
                        compact_mode=self.config.reporting.change_display_mode == "compact",
                        spreadsheet_safe=True,
                    ):
                        self.error_logger.error("Pending year changes remain staged at %s for export to %s", staged, report_path)
                        return False
                    temporary_report.replace(report_path)
            staged.unlink(missing_ok=True)
        except (OSError, ValidationError):
            self.error_logger.exception("Could not finish exporting pending year changes from %s to %s", staged, report_path)
            return False

        self.console_logger.info("To revert these years, pass %s to revert_years with --backup-csv.", report_path)
        return True
