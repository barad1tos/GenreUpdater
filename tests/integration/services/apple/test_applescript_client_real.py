"""Integration tests for AppleScriptClient with real Music.app.

These tests require:
- macOS with Music.app installed
- Music.app running
- At least one track in the library

Run with: pytest tests/integration/services/apple/ -v --tb=short
"""

from __future__ import annotations

import hashlib
import logging
import platform
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from app.app_config import Config
from core.apple_script_names import FETCH_TRACK_LOCATIONS, FETCH_TRACKS, FETCH_TRACKS_BY_IDS, NO_TRACKS_FOUND
from core.models.metadata_utils import parse_tracks
from core.tracks.track_delta import LINE_SEPARATOR
from core.models.track_status import is_prerelease_status
from core.tracks.prerelease_handler import PrereleaseHandler
from core.tracks.track_processor import parse_track_locations
from metrics.analytics import Analytics, LoggerContainer
from services.apple.applescript_client import AppleScriptClient
from tests.factories import create_test_app_config
from tests.mocks.csv_mock import MockAnalytics
from tests.mocks.protocol_mocks import MockPendingVerificationService

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


def is_music_app_running() -> bool:
    """Check if Music.app is running."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", 'tell application "System Events" to (name of processes) contains "Music"'],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        return result.stdout.strip() == "true"
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def is_macos() -> bool:
    """Check if running on macOS."""
    return platform.system() == "Darwin"


# Skip all tests in this module if not on macOS or Music.app not running
pytestmark = [
    pytest.mark.skipif(not is_macos(), reason="Requires macOS"),
    pytest.mark.skipif(not is_music_app_running(), reason="Requires Music.app running"),
    pytest.mark.integration,
]


@pytest.fixture
def console_logger() -> logging.Logger:
    """Create a console logger for tests."""
    logger = logging.getLogger("test.integration.applescript")
    logger.setLevel(logging.DEBUG)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(logging.DEBUG)
        logger.addHandler(handler)
    return logger


@pytest.fixture
def error_logger() -> logging.Logger:
    """Create an error logger for tests."""
    logger = logging.getLogger("test.integration.applescript.error")
    logger.setLevel(logging.ERROR)
    return logger


@pytest.fixture
def analytics(
    app_config: AppConfig,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> Analytics:
    """Create analytics instance for tests."""
    analytics_logger = logging.getLogger("test.integration.analytics")
    loggers = LoggerContainer(
        console_logger=console_logger,
        error_logger=error_logger,
        analytics_logger=analytics_logger,
    )
    return Analytics(config=app_config, loggers=loggers)


@pytest.fixture
def app_config() -> AppConfig:
    """Load real application config."""
    config = Config()
    return config.load()


@pytest.fixture
def applescript_client(
    app_config: AppConfig,
    analytics: Analytics,
    console_logger: logging.Logger,
    error_logger: logging.Logger,
) -> AppleScriptClient:
    """Create a real AppleScriptClient instance."""
    return AppleScriptClient(
        config=app_config,
        analytics=analytics,
        console_logger=console_logger,
        error_logger=error_logger,
    )


class TestMusicAppConnection:
    """Tests for Music.app connection and basic operations."""

    def test_music_app_is_running(self) -> None:
        """Verify Music.app is running (prerequisite for other tests)."""
        assert is_music_app_running(), "Music.app must be running for integration tests"

    @pytest.mark.asyncio
    async def test_client_initialization(
        self,
        applescript_client: AppleScriptClient,
    ) -> None:
        """Test client can be initialized with real config."""
        assert applescript_client.apple_scripts_dir is not None
        assert Path(applescript_client.apple_scripts_dir).exists()

    @pytest.mark.asyncio
    async def test_applescript_files_exist(
        self,
        applescript_client: AppleScriptClient,
    ) -> None:
        """Test required AppleScript files exist."""
        assert applescript_client.apple_scripts_dir is not None
        scripts_dir = Path(applescript_client.apple_scripts_dir)

        required_scripts = [
            "fetch_tracks.applescript",
            "update_property.applescript",
        ]

        for script in required_scripts:
            script_path = scripts_dir / script
            assert script_path.exists(), f"Required script not found: {script}"


class TestRunScriptFile:
    """Tests for running AppleScript files."""

    @pytest.mark.asyncio
    async def test_run_fetch_tracks_script(
        self,
        applescript_client: AppleScriptClient,
    ) -> None:
        """Test running the fetch_tracks.applescript file."""
        await applescript_client.initialize()

        assert applescript_client.apple_scripts_dir is not None
        if not (Path(applescript_client.apple_scripts_dir) / FETCH_TRACKS).exists():
            pytest.skip(f"{FETCH_TRACKS} not found")

        # Run with test artist filter to limit results
        # The script takes artist name as argument; run_script takes the script's name, as production code passes it
        result = await applescript_client.run_script(
            FETCH_TRACKS,
            arguments=["__TEST_NONEXISTENT_ARTIST__"],  # Non-existent artist = empty result
            timeout=30,
        )

        assert result is not None
        assert result.strip() == NO_TRACKS_FOUND

    @pytest.mark.asyncio
    async def test_file_locations_reference_live_tracks(self) -> None:
        """Check sampled POSIX paths through independent exact-ID file track queries."""
        scripts_dir = Path(__file__).resolve().parents[4] / "applescripts"
        client = AppleScriptClient(config=create_test_app_config(apple_scripts_dir=str(scripts_dir)), analytics=MockAnalytics())
        await client.initialize()

        for _ in range(2):
            raw = await client.run_script(FETCH_TRACK_LOCATIONS, timeout=30)
            assert raw is not None, "Music.app did not return a file location projection"
            locations = parse_track_locations(raw)
            track_ids = sorted(locations)
            sample_ids = sorted({track_ids[0], track_ids[len(track_ids) // 2], track_ids[-1]}) if track_ids else []
            lookup = """
                on run sampleIDs
                    set rowSeparator to ASCII character 29
                    tell application "Music"
                        try
                            set nativeLocations to location of every file track of library playlist 1
                        on error errMsg number errNum
                            if errNum is not -1728 then error errMsg number errNum
                            if (count of (every file track of library playlist 1)) is not 0 then error errMsg number errNum
                            set nativeLocations to {}
                        end try
                    end tell
                    set availableCount to 0
                    repeat with nativeLocation in nativeLocations
                        if contents of nativeLocation is not missing value then
                            try
                                set filePath to POSIX path of (contents of nativeLocation)
                            on error number -43
                                set filePath to ""
                            end try
                            if filePath is not "" then
                                set availableCount to availableCount + 1
                            end if
                        end if
                    end repeat
                    set paths to {}
                    repeat with sampleID in sampleIDs
                        set expectedID to contents of sampleID
                        tell application "Music" to set fileLocation to location of (first file track of library playlist 1 whose persistent ID is expectedID)
                        set end of paths to POSIX path of fileLocation
                    end repeat
                    set AppleScript's text item delimiters to rowSeparator
                    return (availableCount as text) & linefeed & (paths as text)
                end run
            """
            try:
                sample = subprocess.run(
                    ["/usr/bin/osascript", "-", *sample_ids], input=lookup, capture_output=True, text=True, timeout=15, check=True
                )
            except subprocess.CalledProcessError as error:
                if await client.run_script(FETCH_TRACK_LOCATIONS, timeout=30) != raw:
                    continue
                pytest.fail(f"Music.app could not resolve sampled file tracks by persistent ID (exit {error.returncode})", pytrace=False)
            if await client.run_script(FETCH_TRACK_LOCATIONS, timeout=30) != raw:
                continue
            native_count, separator, native_paths = sample.stdout.removesuffix("\n").partition("\n")
            assert separator, "Missing independent Music.app location count"
            assert native_count.isdecimal(), "Malformed independent Music.app location count"
            assert len(locations) == int(native_count), "The location projection missed available file tracks"
            expected = LINE_SEPARATOR.join(locations[track_id] for track_id in sample_ids)
            assert hashlib.sha256(native_paths.encode()).digest() == hashlib.sha256(expected.encode()).digest()
            return

        pytest.fail("Music.app file locations changed during both sampling attempts")


def _music_track_ids() -> list[str]:
    """Read the live library order without using Music.app's numeric track ranges."""
    result = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            """
            tell application "Music"
                set AppleScript's text item delimiters to linefeed
                return (persistent ID of every track of library playlist 1) as text
            end tell
            """,
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=15,
    )
    return result.stdout.split()


@pytest.mark.asyncio
async def test_music_app_pages_match_live_track_order(error_logger: logging.Logger) -> None:
    """Page offsets match live entries, including filtered and trailing positions."""
    live_ids = _music_track_ids()
    assert live_ids, "This integration test needs a populated Music.app library"
    scripts_dir = Path(__file__).resolve().parents[4] / "applescripts"
    config = create_test_app_config(apple_scripts_dir=str(scripts_dir))
    client = AppleScriptClient(config=config, analytics=MockAnalytics())
    await client.initialize()
    states = await client.fetch_all_track_states(timeout=30)
    assert states

    for offset, count in ((1, 507), (max(1, len(live_ids) - 8), 30)):
        output = await client.run_script(FETCH_TRACKS, ["", str(offset), str(count)], timeout=30)
        assert output
        expected = [track_id for track_id in live_ids[offset - 1 : offset - 1 + count] if track_id in states]
        if expected:
            tracks = parse_tracks(output, error_logger)
            assert [track.id for track in tracks] == expected
            assert all((track.year or "", track.track_status) == (states[track.id].year, states[track.id].status) for track in tracks)
        else:
            assert output.strip() == "EMPTY_TRACK_PAGE"

    for position, track_id in enumerate(live_ids, start=1):
        if track_id not in states:
            output = await client.run_script(FETCH_TRACKS, ["", str(position), "1"], timeout=30)
            assert output is not None
            assert output.strip() == "EMPTY_TRACK_PAGE"
            break

    end = await client.run_script(FETCH_TRACKS, ["", str(len(live_ids) + 1), "50"], timeout=30)
    assert end is not None
    assert end.startswith("ERROR:OFFSET_OUT_OF_BOUNDS:")


@pytest.mark.asyncio
async def test_music_app_prerelease_contract(console_logger: logging.Logger, error_logger: logging.Logger) -> None:
    """Read the native enum, refresh one track by ID and run its read-only prerelease policy."""
    result = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            """
            tell application "Music"
                set AppleScript's text item delimiters to linefeed
                return (persistent ID of every track of library playlist 1 whose cloud status is prerelease) as text
            end tell
            """,
        ],
        capture_output=True,
        check=True,
        text=True,
        timeout=15,
    )
    expected_ids = set(result.stdout.split())
    scripts_dir = Path(__file__).resolve().parents[4] / "applescripts"
    config = create_test_app_config(apple_scripts_dir=str(scripts_dir))
    applescript_client = AppleScriptClient(config=config, analytics=MockAnalytics())
    await applescript_client.initialize()
    states = await applescript_client.fetch_all_track_states(timeout=30)
    actual_ids = {track_id for track_id, state in states.items() if is_prerelease_status(state.status)}

    assert states, "Music.app did not return a library index"
    assert actual_ids == expected_ids
    if expected_ids:
        track_id = min(expected_ids)
        raw = await applescript_client.run_script(FETCH_TRACKS_BY_IDS, [track_id], timeout=20)
        assert raw
        tracks = parse_tracks(raw, error_logger)
        assert len(tracks) == 1
        assert tracks[0].id == track_id

        page_offset = _music_track_ids().index(track_id) + 1
        page_output = await applescript_client.run_script(FETCH_TRACKS, ["", str(page_offset), "1"], timeout=30)
        assert page_output
        paged_tracks = parse_tracks(page_output, error_logger)
        assert [track.id for track in paged_tracks] == [track_id]
        paged_track = paged_tracks[0]
        by_id_track = tracks[0]
        assert is_prerelease_status(paged_track.track_status)
        assert (paged_track.name, paged_track.artist, paged_track.album_artist, paged_track.album, paged_track.genre, paged_track.release_year) == (
            by_id_track.name,
            by_id_track.artist,
            by_id_track.album_artist,
            by_id_track.album,
            by_id_track.genre,
            by_id_track.release_year,
        )

        artist = tracks[0].artist or tracks[0].album_artist
        assert artist
        artist_output = await applescript_client.run_script(FETCH_TRACKS, [artist], timeout=20)
        assert artist_output
        artist_tracks = parse_tracks(artist_output, error_logger)
        assert track_id in {track.id for track in artist_tracks if is_prerelease_status(track.track_status)}

        pending = MockPendingVerificationService()
        handler = PrereleaseHandler(
            console_logger=console_logger,
            config=config,
            pending_verification=pending,
            prerelease_recheck_days=7,
        )
        assert await handler.handle_prerelease_tracks(paged_tracks[0].artist, paged_tracks[0].album, paged_tracks) == (False, [])
        assert len(pending.marked_albums) == 1
        assert pending.marked_albums[0][2] == "prerelease"


@pytest.mark.asyncio
async def test_music_app_full_scan_matches_index(console_logger: logging.Logger, error_logger: logging.Logger) -> None:
    """Check full-read parity in a stable index window and exercise its prerelease policy."""
    scripts_dir = Path(__file__).resolve().parents[4] / "applescripts"
    config = create_test_app_config(apple_scripts_dir=str(scripts_dir))
    applescript_client = AppleScriptClient(config=config, analytics=MockAnalytics())
    await applescript_client.initialize()
    for _ in range(2):
        before = await applescript_client.fetch_all_track_states(timeout=30)
        output = await applescript_client.run_script(FETCH_TRACKS, timeout=60)
        after = await applescript_client.fetch_all_track_states(timeout=30)
        if list(before.items()) == list(after.items()) and (output or "").rstrip("\r\n") != "ERROR:LIBRARY_CHANGED_DURING_READ":
            break
    else:
        pytest.fail("Music.app library changed during both full scan attempts")

    assert after, "Music.app did not return a library index"
    assert output, "Music.app did not return a full scan"
    assert not output.startswith("ERROR:"), "Music.app reported a full scan error"
    tracks = parse_tracks(output, error_logger)
    assert [track.id for track in tracks] == list(after)
    assert all((track.year or "", track.track_status) == (after[track.id].year, after[track.id].status) for track in tracks)

    prereleases = [track for track in tracks if is_prerelease_status(track.track_status)]
    if prereleases:
        track = prereleases[0]
        pending = MockPendingVerificationService()
        handler = PrereleaseHandler(console_logger=console_logger, config=config, pending_verification=pending, prerelease_recheck_days=7)

        assert await handler.handle_prerelease_tracks(track.artist, track.album, [track]) == (False, [])
        assert len(pending.marked_albums) == 1
        assert pending.marked_albums[0][2] == "prerelease"
