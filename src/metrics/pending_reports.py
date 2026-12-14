"""Stage acknowledged year changes for retry when exporting the pending report fails."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from core.models.track_models import ChangeLogEntry
from metrics.change_reports import save_changes_report

if TYPE_CHECKING:
    import logging

    from core.models.track_models import AppConfig


_CHANGES = TypeAdapter(list[ChangeLogEntry])


@dataclass
class PendingReports:
    """Publish one CSV per pending verification run, with disk-backed export retries."""

    config: AppConfig
    console_logger: logging.Logger
    error_logger: logging.Logger

    @property
    def _staging_dir(self) -> Path:
        return Path(self.config.logs_base_dir) / "pending_reports"

    def save(self, changes: list[ChangeLogEntry]) -> bool:
        """Stage acknowledged changes and try to export their CSV."""
        directory = self._staging_dir
        directory.mkdir(parents=True, exist_ok=True)
        staged = directory / f"changes_pending_{time.time_ns()}_{uuid4().hex}.json"
        with TemporaryDirectory(dir=directory) as temporary_dir:
            temporary = Path(temporary_dir) / staged.name
            with temporary.open("wb") as handle:
                handle.write(_CHANGES.dump_json(changes))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(staged)
        return self._export(staged)

    def retry(self) -> bool:
        """Export previously staged changes before the next pending verification."""
        try:
            staged_reports = sorted(path for path in self._staging_dir.iterdir() if path.match("changes_pending_*.json"))
        except FileNotFoundError:
            return True
        except OSError:
            self.error_logger.exception("Cannot read pending report staging directory %s", self._staging_dir)
            return False

        return all(self._export(staged) for staged in staged_reports)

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
