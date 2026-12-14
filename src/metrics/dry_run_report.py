"""Persist the actions recorded during a simulated update."""

from __future__ import annotations

import csv
import json
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


def _action_name(action: Mapping[str, object]) -> str:
    name = action.get("action") or action.get("script")
    return name if isinstance(name, str) else "Unknown"


def _render_html(actions: Sequence[Mapping[str, object]]) -> str:
    if actions:
        rows = "\n".join(
            f"<tr><td>{escape(_action_name(action))}</td><td><pre>{escape(json.dumps(dict(action), ensure_ascii=False, indent=2))}</pre></td></tr>"
            for action in actions
        )
        body = f'<table><thead><tr><th scope="col">Action</th><th scope="col">Details</th></tr></thead><tbody>{rows}</tbody></table>'
    else:
        body = "<p>No changes to report.</p>"
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Dry-run report</title></head>
<body><h1>Dry-run report</h1>
{body}
</body>
</html>
"""


def write_dry_run_report(report_path: Path, actions: Sequence[Mapping[str, object]]) -> None:
    """Atomically write the recorded actions as CSV, JSON, or HTML (the default)."""
    with TemporaryDirectory(dir=report_path.parent) as temp_dir:
        temporary_report = Path(temp_dir) / report_path.name
        with temporary_report.open("w", encoding="utf-8", newline="") as report:
            match report_path.suffix.lower():
                case ".csv":
                    writer = csv.writer(report)
                    writer.writerow(("action", "details"))
                    writer.writerows((_action_name(action), json.dumps(dict(action), ensure_ascii=False)) for action in actions)
                case ".json":
                    json.dump([dict(action) for action in actions], report, ensure_ascii=False, indent=2)
                    report.write("\n")
                case _:
                    report.write(_render_html(actions))
        temporary_report.replace(report_path)
