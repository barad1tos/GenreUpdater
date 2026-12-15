"""Exercise the persisted LaunchAgent pending schedule across invocations."""

from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from app.pending_schedule import PendingSchedule, deployed_search_revision
from core.models.cache_types import PendingAlbumEntry, VerificationReason


def test_due_and_release_retry_survive_a_restart(tmp_path: Path) -> None:
    """A claimed retry stays consumed while the rest of the queue keeps its schedule."""
    now = datetime(2026, 12, 15, tzinfo=UTC)
    early = PendingAlbumEntry(now, "Artist", "No year yet", VerificationReason.NO_YEAR_FOUND)
    remaining = PendingAlbumEntry(now, "Artist", "Another no year", VerificationReason.NO_YEAR_FOUND)
    prerelease = PendingAlbumEntry(now, "Artist", "Announced", VerificationReason.PRERELEASE)
    schedule_path = tmp_path / "schedule.json"
    entries = [early, remaining, prerelease]

    first = PendingSchedule.open(schedule_path, "search-v1", entries)
    assert first.select(entries, [prerelease]) == entries
    first.start_pending()
    assert first.is_early_retry(early)
    assert not first.is_early_retry(prerelease)
    first.finish_early_retry(early)

    restarted = PendingSchedule.open(schedule_path, "search-v1", entries)
    assert restarted.take_main_turn()
    rechecked = replace(remaining, attempt_count=1)
    assert restarted.select([early, rechecked, prerelease], []) == [rechecked]
    restarted.finish_early_retry(rechecked)

    late = PendingAlbumEntry(now, "Artist", "Queued later", VerificationReason.NO_YEAR_FOUND)
    assert PendingSchedule.open(schedule_path, "search-v1", [late]).select([late], []) == []
    assert PendingSchedule.open(schedule_path, "search-v2", [late]).select([late], []) == [late]
    assert PendingSchedule.open(schedule_path, "search-v1", [late]).select([late], []) == []


def test_search_revision_is_for_installed_search_logic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Recognize the launcher's inherited lock and ignore unrelated release changes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / ".local/share/genreupdater/app"
    lock = tmp_path / ".local/state/genreupdater/run.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    shutil.copytree(Path(__file__).resolve().parents[3] / "src", checkout / "src", ignore=shutil.ignore_patterns("__pycache__"))
    search_file = checkout / "src/core/models/script_detection.py"

    with patch("app.pending_schedule.os.fstat", return_value=lock.stat()) as descriptor_stat:
        assert deployed_search_revision(tmp_path) is None
        descriptor_stat.assert_not_called()
        initial = deployed_search_revision(checkout)
        descriptor_stat.assert_called_once_with(9)
        assert initial is not None
        (checkout / "README.md").write_text("Next release\n", encoding="utf-8")
        with search_file.open("a", encoding="utf-8") as source:
            source.write("\n# Comment in a search module\n")
        assert deployed_search_revision(checkout) == initial
        with search_file.open("a", encoding="utf-8") as source:
            source.write("\nSEARCH_BEHAVIOR_CHANGED = True\n")
        assert deployed_search_revision(checkout) != initial

    with patch("app.pending_schedule.os.fstat", return_value=search_file.stat()):
        assert deployed_search_revision(checkout) is None
