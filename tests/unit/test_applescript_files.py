"""The dialog and notification scripts exist, take their text as arguments and compile where osacompile exists."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.apple_script_names import (
    ASK_YEAR_DRIFT,
    BATCH_UPDATE_TRACKS,
    FETCH_TRACK_IDS,
    FETCH_TRACKS,
    FETCH_TRACKS_BY_IDS,
    NOTIFY_YEAR_CHANGES,
    UPDATE_PROPERTY,
)
from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR

SCRIPTS = Path(__file__).resolve().parents[2] / "applescripts"
OSACOMPILE = shutil.which("osacompile")
OSASCRIPT = shutil.which("osascript")


@pytest.mark.parametrize("name", [ASK_YEAR_DRIFT, NOTIFY_YEAR_CHANGES])
def test_user_facing_scripts_take_their_text_from_argv(name: str) -> None:
    source = (SCRIPTS / name).read_text(encoding="utf-8")

    assert "on run argv" in source
    assert "item 1 of argv" in source


def test_the_dialog_gives_up_and_names_its_answers() -> None:
    source = (SCRIPTS / ASK_YEAR_DRIFT).read_text(encoding="utf-8")

    assert "giving up after" in source
    assert all(answer in source for answer in ('"keep"', '"fix"', '"timeout"'))


def test_the_dialog_reads_its_arguments_in_the_order_the_decider_sends_them() -> None:
    """YearDriftDecider.decide sends [artist, album, old year, new year, providers' year, seconds]; a swap would mislabel the buttons."""
    source = (SCRIPTS / ASK_YEAR_DRIFT).read_text(encoding="utf-8")

    positions = {name: int(index) for name, index in re.findall(r"set (\w+) to \(?item (\d) of argv", source)}

    assert positions == {"artistName": 1, "albumName": 2, "oldYear": 3, "newYear": 4, "providerYear": 5, "giveUpAfter": 6}
    assert 'set keepButton to "Зберегти " & newYear' in source
    assert 'set fixButton to "Виправити на " & providerYear' in source


def test_the_notification_takes_the_title_first_and_the_message_second() -> None:
    source = (SCRIPTS / NOTIFY_YEAR_CHANGES).read_text(encoding="utf-8")

    assert "display notification (item 2 of argv) with title (item 1 of argv)" in source
    assert 'return "OK"' in source


def test_the_id_read_uses_the_separators_the_parser_splits_on() -> None:
    source = (SCRIPTS / FETCH_TRACK_IDS).read_text(encoding="utf-8")

    assert f"set fieldSeparator to ASCII character {ord(FIELD_SEPARATOR)}" in source
    assert f"set lineSeparator to ASCII character {ord(LINE_SEPARATOR)}" in source


@pytest.mark.skipif(OSACOMPILE is None, reason="osacompile is macOS only")
@pytest.mark.parametrize(
    "name", [ASK_YEAR_DRIFT, NOTIFY_YEAR_CHANGES, FETCH_TRACK_IDS, FETCH_TRACKS, FETCH_TRACKS_BY_IDS, UPDATE_PROPERTY, BATCH_UPDATE_TRACKS]
)
def test_scripts_compile(name: str, tmp_path: Path) -> None:
    assert OSACOMPILE is not None
    compiled = tmp_path / "out.scpt"
    subprocess.run([OSACOMPILE, "-o", str(compiled), str(SCRIPTS / name)], check=True)

    assert compiled.is_file()


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
def test_index_rejects_reordered_ids() -> None:
    """A library reorder can leave the same number of tracks with different row identities."""
    source = (SCRIPTS / FETCH_TRACK_IDS).read_text(encoding="utf-8")
    source = source.replace("persistent ID of every track of library playlist 1", "my readIDs()")
    source = source.replace("cloud status of every track of library playlist 1", '{"subscription", "prerelease"}')
    source = source.replace("year of every track of library playlist 1", "{2024, 2025}")
    source += """
property reads : 0

on readIDs()
    set reads to reads + 1
    if reads = 1 then return {"FIRST", "SECOND"}
    return {"SECOND", "FIRST"}
end readIDs
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-"], input=source, check=True, capture_output=True, text=True, timeout=10)

    assert result.stdout.startswith("ERROR:Music.app track IDs changed")


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
@pytest.mark.parametrize(("name", "reference"), [(UPDATE_PROPERTY, "trackRef"), (BATCH_UPDATE_TRACKS, "the_track")])
def test_reports_track_becoming_prerelease_on_write_failure(name: str, reference: str) -> None:
    """Exercise the real error handling with all Music.app writes replaced by a synthetic failure."""
    source = (SCRIPTS / name).read_text(encoding="utf-8")
    source = re.sub(r"\(first track of library playlist 1 whose persistent ID is \w+\)", '"fixture track"', source)
    source = source.replace(f"cloud status of {reference}", "my readStatus()")
    source = source.replace("set currentValue to genre of trackRef", 'set currentValue to "Old Genre"')
    pattern = rf"(?m)^( +)set (?:name|album|artist|album artist|genre|year) of {reference} to propValue(?:Int)?$"
    source, replaced = re.subn(pattern, r'\1error "fixture write failed" number -10006', source)
    assert replaced == 6
    assert "(first track of library playlist 1" not in source
    source += """
property reads : 0

on readStatus()
    set reads to reads + 1
    using terms from application "Music"
        if reads = 1 then return subscription
        return prerelease
    end using terms from
end readStatus
"""
    arguments = ["0123456789ABCDEF", "genre", "New Genre"]
    if name == BATCH_UPDATE_TRACKS:
        arguments = [FIELD_SEPARATOR.join(arguments)]
    assert OSASCRIPT is not None
    result: subprocess.CompletedProcess[str] = subprocess.run(
        [OSASCRIPT, "-", *arguments], input=source, check=True, capture_output=True, text=True, timeout=10
    )

    if name == BATCH_UPDATE_TRACKS:
        assert result.stdout.strip() == "Error: 1 of 1 batch commands failed"
        diagnostic = result.stderr
    else:
        assert result.stdout.startswith("Error:")
        diagnostic = result.stdout
    assert "became prerelease (read-only)" in diagnostic
    assert "fixture write failed" in diagnostic


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
def test_track_reader_accepts_prerelease_enum() -> None:
    """Exercise the full reader's filter even when the live library has no prereleases."""
    source = (SCRIPTS / FETCH_TRACKS).read_text(encoding="utf-8")
    handlers = []
    for name in ("normalize_cloud_status", "is_valid_cloud_status"):
        start = source.index(f"on {name}(")
        end = source.index(f"end {name}", start) + len(f"end {name}")
        handlers.append(source[start:end])

    query = """
set statusText to normalize_cloud_status("«constant ****kPrR»")
return statusText & ":" & (is_valid_cloud_status(statusText) as text)
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-"], input=query + "\n\n".join(handlers), check=True, capture_output=True, text=True, timeout=10)

    assert result.stdout.strip() == "prerelease:true"


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
@pytest.mark.parametrize(
    ("names", "ending_ids", "expected"),
    [
        ('{"First", "Second", "Extra"}', '{"ONE", "TWO"}', "ERROR:INCONSISTENT_TRACK_COLUMNS"),
        ('{"First", "Second"}', '{"TWO", "ONE"}', "ERROR:LIBRARY_CHANGED_DURING_READ"),
    ],
    ids=["extra-column-value-outside-page", "same-length-id-reorder"],
)
def test_batch_rejects_misaligned_live_columns(names: str, ending_ids: str, expected: str) -> None:
    """Reject a changed library before page slicing can hide misaligned rows."""
    source = (SCRIPTS / FETCH_TRACKS).read_text(encoding="utf-8")
    source = source.replace("(a reference to (every track of library playlist 1))", '"fixture library"')
    source = source.replace("a reference to (every track of library playlist 1)", '"fixture library"')
    columns = {
        "persistent ID": "my readIDs()",
        "album artist": "{missing value, missing value}",
        "modification date": "{missing value, missing value}",
        "date added": "{missing value, missing value}",
        "release date": "{}",
        "cloud status": '{"subscription", "prerelease"}',
        "name": names,
        "artist": '{"Artist", "Artist"}',
        "album": '{"Album", "Album"}',
        "genre": '{"Rock", "Rock"}',
        "year": "{2024, 2025}",
    }
    for name, values in columns.items():
        source = source.replace(f"{name} of trackRef", values)
    source += f"""
property reads : 0

on readIDs()
    set reads to reads + 1
    if reads = 1 then return {{"ONE", "TWO"}}
    return {ending_ids}
end readIDs
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-", "", "1", "1"], input=source, check=True, capture_output=True, text=True, timeout=10)

    assert result.stdout.strip() == expected
