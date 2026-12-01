"""Opt-in coverage for the real year-drift dialog's give-up state (issue #525).

Requires an interactive macOS desktop. Set RUN_APPLESCRIPT_GUI_TESTS=1 to
show a real dialog for one second; leave it unanswered. Always skipped in CI.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(sys.platform != "darwin", reason="Requires an interactive macOS desktop"),
    pytest.mark.skipif("CI" in os.environ or "GITHUB_ACTIONS" in os.environ, reason="GUI tests are disabled in CI"),
    pytest.mark.skipif(os.environ.get("RUN_APPLESCRIPT_GUI_TESTS") != "1", reason="Set RUN_APPLESCRIPT_GUI_TESTS=1 to show a real dialog"),
]


def test_unanswered_year_drift_dialog_returns_timeout() -> None:
    """The real dialog dismisses itself after one second and reports timeout."""
    script = Path(__file__).resolve().parents[4] / "applescripts" / "ask_year_drift.applescript"

    result = subprocess.run(
        ["/usr/bin/osascript", str(script), "A", "B", "2016", "2019", "2016", "1"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "timeout", f"Unexpected dialog response: {result.stdout!r}; stderr: {result.stderr}"
