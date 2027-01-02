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
    FETCH_TRACK_LOCATIONS,
    FETCH_TRACKS,
    FETCH_TRACKS_BY_IDS,
    NOTIFY_YEAR_CHANGES,
    UPDATE_PROPERTY,
)
from core.tracks.track_delta import FIELD_SEPARATOR, LINE_SEPARATOR

SCRIPTS = Path(__file__).resolve().parents[2] / "applescripts"
OSACOMPILE = shutil.which("osacompile")
OSASCRIPT = shutil.which("osascript")
GUARDED_YEAR_SET = (
    "set year of (first track of library playlist 1 whose persistent ID is tID and year is 0 and cloud status is not prerelease) to propValueInt"
)


def _use_music_terms(source: str) -> str:
    """Keep Music's compile-time terminology in a fixture with synthetic I/O."""
    music_target = 'tell application "Music"'
    assert source.count(music_target) == source.count("end tell"), "Unexpected application target in fixture"
    return source.replace(music_target, 'using terms from application "Music"').replace("end tell", "end using terms from")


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
    "name",
    [
        ASK_YEAR_DRIFT,
        NOTIFY_YEAR_CHANGES,
        FETCH_TRACK_IDS,
        FETCH_TRACK_LOCATIONS,
        FETCH_TRACKS,
        FETCH_TRACKS_BY_IDS,
        UPDATE_PROPERTY,
        BATCH_UPDATE_TRACKS,
    ],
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
@pytest.mark.parametrize("observed_ids", ['{"FIRST", "SECOND"}', '{"SECOND", "FIRST"}'], ids=["stable", "reordered"])
def test_file_location_read_checks_id_order(observed_ids: str) -> None:
    """Preserve exact paths and reject identities that changed at the same column length."""
    source = (SCRIPTS / FETCH_TRACK_LOCATIONS).read_text(encoding="utf-8")
    fixtures = {
        "a reference to (every file track of library playlist 1)": "{}",
        "{persistent ID, location} of fileTracks": (
            '{{"FIRST", "SECOND"}, {"/Music/a%1D" & (ASCII character 29) & (ASCII character 30) & ".mp3 ", missing value}}'
        ),
        "persistent ID of fileTracks": observed_ids,
        "POSIX path of fileLocation": "fileLocation",
    }
    for native_read, fixture in fixtures.items():
        assert native_read in source
        source = source.replace(native_read, fixture)
    source = _use_music_terms(source)
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-"], input=source, check=True, capture_output=True, text=True, timeout=10)

    expected = f"FIRST{FIELD_SEPARATOR}/Music/a%251D%1D%1E.mp3 " if observed_ids.startswith('{"FIRST"') else "ERROR:FILE_TRACKS_CHANGED_DURING_READ"
    assert result.stdout.removesuffix("\n") == expected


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
    if name == UPDATE_PROPERTY:
        assert GUARDED_YEAR_SET in source
        source = source.replace(GUARDED_YEAR_SET, 'error "fixture write failed" number -10006')
    assert "(first track of library playlist 1" not in source
    source = _use_music_terms(source)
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
@pytest.mark.parametrize(("observed_year", "expected"), [(2026, "No Change:"), (0, "Error:")])
def test_conditional_year_write_reports_a_lost_match(observed_year: int, expected: str) -> None:
    """Distinguish a newly filled year from a failed write using synthetic Music.app events."""
    source = (SCRIPTS / UPDATE_PROPERTY).read_text(encoding="utf-8")
    assert GUARDED_YEAR_SET in source
    source = source.replace(GUARDED_YEAR_SET, 'error "fixture track no longer matches" number -1731')
    source = source.replace("set year of trackRef to propValueInt", 'error "unexpected unconditional write" number -10006')
    source = source.replace("(first track of library playlist 1 whose persistent ID is tID)", '"fixture track"')
    source = source.replace("cloud status of trackRef", "subscription")
    source = source.replace("(year of trackRef) as string", '"0"')
    source = source.replace("set observedYear to year of trackRef", f"set observedYear to {observed_year}")
    assert OSASCRIPT is not None
    result = subprocess.run(
        [OSASCRIPT, "-", "0123456789ABCDEF", "year", "2027", "only-if-empty"],
        input=_use_music_terms(source),
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.stdout.startswith(expected)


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
    ("returned_id", "recovered_id", "complete"),
    [("A2", "", True), ("A1", "", False), ("AF", "A2", True), ("AF", "A3", False), ("AF", "", False)],
    ids=["native-order", "duplicate", "recover-omitted-id", "wrong-id-on-recovery", "missing-on-recovery"],
)
def test_full_scan_joins_native_records_by_id(returned_id: str, recovered_id: str, *, complete: bool) -> None:
    """Restore library order, recover substituted tracks and reject a mismatched read."""
    source = (SCRIPTS / FETCH_TRACKS).read_text(encoding="utf-8")
    source = source.replace("persistent ID of every track of library playlist 1", '{"B1", "A1", "A2"}')
    source = source.replace(
        "properties of (every track of library playlist 1 whose persistent ID begins with prefixText)",
        "my prefixFixture(prefixText)",
    )
    source = source.replace("return run script sourceCode with parameters {pageIDs}", "return my recoveryFixture(pageIDs)")
    source += f"""
on prefixFixture(prefixText)
    if prefixText is "B" then return {{my recordFixture("B1", "prerelease")}}
    if prefixText is "A" then return {{my recordFixture("{returned_id}", "purchased"), my recordFixture("A1", "ineligible")}}
    return {{}}
end prefixFixture

on recoveryFixture(missingIDs)
    if missingIDs is not {{"A2"}} then error "Wrong recovery request"
    if "{recovered_id}" is "" then return {{}}
    return {{my recordFixture("{recovered_id}", "purchased")}}
end recoveryFixture

on recordFixture(trackID, statusText)
    using terms from application "Music"
        return {{persistent ID:trackID, name:"Track " & trackID, artist:"Artist", album artist:"", album:"Album", genre:"Jazz", ¬
            date added:missing value, modification date:missing value, cloud status:statusText, year:2026}}
    end using terms from
end recordFixture
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-"], input=source, check=True, capture_output=True, text=True, timeout=10)
    output = result.stdout.rstrip("\r\n")

    if not complete:
        assert output == "ERROR:LIBRARY_CHANGED_DURING_READ"
        return
    assert [row.split(FIELD_SEPARATOR) for row in output.split(LINE_SEPARATOR)] == [
        ["B1", "Track B1", "Artist", "", "Album", "Jazz", "", "", "prerelease", "2026", "", ""],
        ["A2", "Track A2", "Artist", "", "Album", "Jazz", "", "", "purchased", "2026", "", ""],
    ]


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
@pytest.mark.parametrize(("missing_count", "expected"), [(500, "NO_TRACKS_FOUND"), (501, "ERROR:LIBRARY_CHANGED_DURING_READ")])
def test_full_scan_caps_exact_id_recovery(missing_count: int, expected: str) -> None:
    """One exact lookup may recover 500 IDs, while larger gaps go to the paged reader."""
    source = (SCRIPTS / FETCH_TRACKS).read_text(encoding="utf-8")
    source = source.replace("persistent ID of every track of library playlist 1", "my fixtureIDs()")
    source = source.replace("properties of (every track of library playlist 1 whose persistent ID begins with prefixText)", "{}")
    source = source.replace("return run script sourceCode with parameters {pageIDs}", "return my fixtureRecords(pageIDs)")
    source += f"""
on fixtureIDs()
    set trackIDs to {{}}
    repeat with trackPosition from 1 to {missing_count}
        set end of trackIDs to "A" & trackPosition
    end repeat
    return trackIDs
end fixtureIDs

on fixtureRecords(pageIDs)
    if (count of pageIDs) is not 500 then error "Exact lookup exceeded its limit"
    set filteredRecords to {{}}
    using terms from application "Music"
        repeat with trackID in pageIDs
            set end of filteredRecords to {{persistent ID:contents of trackID, cloud status:"ineligible"}}
        end repeat
    end using terms from
    return filteredRecords
end fixtureRecords
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-"], input=source, check=True, capture_output=True, text=True, timeout=10)

    assert result.stdout.rstrip("\r\n") == expected


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
@pytest.mark.parametrize(
    ("position_list", "expected"),
    [
        ("{2}", "ERROR:LIBRARY_CHANGED_DURING_READ"),
        ("{3, 2}", "ERROR:LIBRARY_CHANGED_DURING_READ"),
        (
            "{2, 3}",
            LINE_SEPARATOR.join(
                FIELD_SEPARATOR.join(
                    (
                        track_id,
                        f"Track {suffix}",
                        f"Artist {suffix}",
                        f"Credit {suffix}",
                        f"Album {suffix}",
                        "Jazz",
                        "2021-01-01 00:00:00",
                        "2023-01-01 00:00:00",
                        "prerelease",
                        str(year),
                        "2019",
                        "219467",
                    ),
                )
                for track_id, suffix, year in (("TWO", "Two", 2025), ("THREE", "Three", 2026))
            ),
        ),
    ],
    ids=["missing-record", "same-length-id-reorder", "later-page-with-all-fields"],
)
def test_batch_returns_complete_live_records(position_list: str, expected: str) -> None:
    """Serialize the requested native records, or reject a changed selection."""
    source = (SCRIPTS / FETCH_TRACKS).read_text(encoding="utf-8")
    source = source.replace("persistent ID of every track of library playlist 1", '{"ONE", "TWO", "THREE"}')
    source = source.replace("return run script sourceCode with parameters {pageIDs}", "return my fixtureRecords(pageIDs)")
    source += f"""
on fixtureRecords(pageIDs)
    if pageIDs is not {{"TWO", "THREE"}} then error "Wrong page"
    set rowValues to {{my sampleTrack("ONE", "One", 2024), my sampleTrack("TWO", "Two", 2025), my sampleTrack("THREE", "Three", 2026)}}
    set selectedRows to {{}}
    repeat with rowPosition in {position_list}
        set end of selectedRows to item rowPosition of rowValues
    end repeat
    return selectedRows
end fixtureRecords

on sampleTrack(trackID, suffix, trackYear)
    using terms from application "Music"
        return {{persistent ID:trackID, name:"Track " & suffix, artist:"Artist " & suffix, album artist:"Credit " & suffix, ¬
            album:"Album " & suffix, genre:"Jazz", date added:my sampleDate(2021), modification date:my sampleDate(2023), ¬
            cloud status:prerelease, year:trackYear, release date:my sampleDate(2019), duration:219.4674}}
    end using terms from
end sampleTrack

on sampleDate(sampleYear)
    set stamp to current date
    set day of stamp to 1
    set month of stamp to January
    set year of stamp to sampleYear
    set time of stamp to 0
    return stamp
end sampleDate
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-", "", "2", "2"], input=source, check=True, capture_output=True, text=True, timeout=10)

    assert result.stdout.rstrip("\r\n") == expected


@pytest.mark.skipif(OSASCRIPT is None, reason="osascript is macOS only")
def test_id_lookup_preserves_years_and_duration() -> None:
    """Keep the editable year separate from the release year and report optional duration in milliseconds."""
    source = (SCRIPTS / FETCH_TRACKS_BY_IDS).read_text(encoding="utf-8")
    native_read = "properties of (first track of library playlist 1 whose persistent ID is trackIdText)"
    assert native_read in source
    source = _use_music_terms(source.replace(native_read, "my fixtureTrack(trackIdText)"))
    source += """
on fixtureTrack(trackID)
    set releasedAt to current date
    set day of releasedAt to 1
    set year of releasedAt to 2019
    using terms from application "Music"
        set fixture to {persistent ID:trackID, name:"Song", artist:"Artist", album artist:"Artist", album:"Album", ¬
            genre:"Jazz", date added:missing value, modification date:missing value, cloud status:"prerelease", year:2026}
        if trackID is "TIMED" then return fixture & {release date:releasedAt, duration:219.4676}
        if trackID is "MISSING" then return fixture & {release date:missing value}
        return fixture
    end using terms from
end fixtureTrack
"""
    assert OSASCRIPT is not None
    result = subprocess.run([OSASCRIPT, "-", "TIMED,UNTIMED,MISSING"], input=source, check=True, capture_output=True, text=True, timeout=10)

    rows = [row.split(FIELD_SEPARATOR) for row in result.stdout.rstrip("\r\n").split(LINE_SEPARATOR)]
    assert [(row[0], len(row), row[8], row[9], row[10], row[11]) for row in rows] == [
        ("TIMED", 12, "prerelease", "2026", "2019", "219468"),
        ("UNTIMED", 12, "prerelease", "2026", "", ""),
        ("MISSING", 12, "prerelease", "2026", "", ""),
    ]
