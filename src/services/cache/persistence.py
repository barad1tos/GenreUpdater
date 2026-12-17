"""Publish cache files only when their serialized contents change."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile


def save_cache_file(path: Path, contents: bytes) -> bool:
    """Atomically publish changed cache contents in an existing directory.

    Args:
        path: Destination cache file.
        contents: Complete serialized cache.

    Returns:
        Whether a new file was published.

    """
    if _has_contents(path, contents):
        return False

    with ExitStack() as cleanup:
        with NamedTemporaryFile("wb", dir=path.parent, suffix=".tmp", delete=False) as temp_file:
            temp_path = Path(temp_file.name)
            cleanup.callback(temp_path.unlink, missing_ok=True)
            temp_file.write(contents)
        temp_path.replace(path)
    return True


def _has_contents(path: Path, contents: bytes) -> bool:
    """Compare the current file without creating a temporary file."""
    try:
        return path.stat().st_size == len(contents) and path.read_bytes() == contents
    except FileNotFoundError:
        return False
