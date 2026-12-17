"""Unit tests for PendingVerificationService."""

from __future__ import annotations

import asyncio
import csv
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from core.models.track_models import TrackDict
from core.tracks.year_fallback import YearFallbackHandler
from services.pending_verification import (
    PendingAlbumEntry,
    PendingVerificationService,
    VerificationReason,
)
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    """Provide minimal configuration required by the service."""
    return create_test_app_config(
        logs_base_dir=str(tmp_path),
        logging={
            "max_runs": 3,
            "main_log_file": "test.log",
            "analytics_log_file": "analytics.log",
            "csv_output_file": "output.csv",
            "changes_report_file": "changes.json",
            "dry_run_report_file": "dryrun.json",
            "last_incremental_run_file": "lastrun.json",
            "pending_verification_file": "csv/pending_verification.csv",
            "last_db_verify_log": "dbverify.log",
            "levels": {"console": "INFO", "main_file": "INFO", "analytics_file": "INFO"},
        },
        year_retrieval={
            "enabled": False,
            "preferred_api": "musicbrainz",
            "api_auth": {
                "discogs_token": "test-token",
                "musicbrainz_app_name": "TestApp/1.0",
                "contact_email": "test@example.com",
            },
            "rate_limits": {
                "discogs_requests_per_minute": 25,
                "musicbrainz_requests_per_second": 1,
                "concurrent_api_calls": 3,
            },
            "processing": {
                "batch_size": 10,
                "delay_between_batches": 60,
                "adaptive_delay": False,
                "pending_verification_interval_days": 1,
                "prerelease_recheck_days": 7,
            },
            "logic": {
                "min_valid_year": 1900,
                "definitive_score_threshold": 85,
                "definitive_score_diff": 15,
                "preferred_countries": [],
                "major_market_codes": [],
            },
            "reissue_detection": {"reissue_keywords": []},
            "scoring": {
                "base_score": 0,
                "artist_exact_match_bonus": 0,
                "album_exact_match_bonus": 0,
                "perfect_match_bonus": 0,
                "album_variation_bonus": 0,
                "album_substring_penalty": 0,
                "mb_release_group_match_bonus": 0,
                "type_album_bonus": 0,
                "type_ep_single_penalty": 0,
                "type_compilation_live_penalty": 0,
                "status_official_bonus": 0,
                "status_bootleg_penalty": 0,
                "status_promo_penalty": 0,
                "reissue_penalty": 0,
                "year_diff_penalty_scale": 0,
                "year_diff_max_penalty": 0,
                "year_before_start_penalty": 0,
                "year_after_end_penalty": 0,
                "year_near_start_bonus": 0,
                "country_artist_match_bonus": 0,
                "country_major_market_bonus": 0,
                "source_mb_bonus": 0,
                "source_discogs_bonus": 0,
            },
        },
    )


@pytest.fixture
def console_logger() -> MagicMock:
    """Return a mocked console logger."""
    return MagicMock()


@pytest.fixture
def error_logger() -> MagicMock:
    """Return a mocked error logger."""
    return MagicMock()


@pytest.fixture
def service(
    config: AppConfig,
    console_logger: MagicMock,
    error_logger: MagicMock,
) -> PendingVerificationService:
    """Create a service instance with mocked dependencies."""
    return PendingVerificationService(config, console_logger, error_logger)


@pytest.mark.asyncio
async def test_initialize_creates_empty_pending_cache(service: PendingVerificationService) -> None:
    await service.initialize()
    assert service.pending_albums == {}
    assert Path(service.pending_file_path).parent.exists()


def test_generate_album_key_uses_hash_service(service: PendingVerificationService) -> None:
    with patch(
        "services.pending_verification.UnifiedHashService.hash_pending_key",
        return_value="hashed-key",
    ) as hash_mock:
        key = service.generate_album_key(" Artist ", " Album ")
    hash_mock.assert_called_once_with('["Artist","Album"]')
    assert key == "hashed-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_csv", [False, True], ids=["new-marks", "existing-csv"])
async def test_album_keys_distinguish_delimiters(service: PendingVerificationService, existing_csv: bool) -> None:
    """Keep different artist and album pairs independent through the persisted queue."""
    first = ("Artist|Guest", "Album")
    second = ("Artist", "Guest|Album")
    marked_at = datetime.now(UTC) - timedelta(days=service.verification_interval_days + 1)
    if existing_csv:
        with Path(service.pending_file_path).open("w", encoding="utf-8", newline="") as stream:
            rows = csv.writer(stream)
            rows.writerow(["artist", "album", "timestamp", "reason", "verification_attempts"])
            for pair in (first, second):
                rows.writerow([*pair, marked_at.strftime("%Y-%m-%d %H:%M:%S"), "no_year_found", 1])
    else:
        with patch("services.pending_verification.datetime", wraps=datetime) as clock:
            clock.now.return_value = marked_at
            await service.mark_for_verification(*first)
            await service.mark_for_verification(*second)

    await service.initialize()
    due, total = await service.get_verification_batch()
    assert total == 2
    assert [(entry.artist, entry.album) for entry in due] == [first, second]
    assert len(await service.get_verified_album_keys()) == 2

    await service.record_recheck(*first, strict=True, expected_entry=due[0])
    with Path(service.pending_file_path).open(encoding="utf-8", newline="") as stream:
        timestamps = [row["timestamp"] for row in csv.DictReader(stream, strict=True)]
    assert len(timestamps) == 2
    for timestamp in timestamps:
        assert datetime.fromisoformat(timestamp).tzinfo == UTC
        with pytest.raises(ValueError, match="does not match format"):
            datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S")

    assert await service.get_attempt_count(*second) == 1
    await service.remove_from_pending(*second, expected_entry=due[1])
    await service.initialize()

    rechecked = await service.get_entry(*first)
    assert rechecked is not None
    assert rechecked.attempt_count == 2
    assert await service.get_entry(*second) is None
    with Path(service.pending_file_path).open(encoding="utf-8", newline="") as stream:
        (remaining,) = csv.DictReader(stream, strict=True)
    assert remaining["timestamp"] == rechecked.timestamp.strftime("%Y-%m-%d %H:%M:%S")


@pytest.mark.asyncio
async def test_mark_for_verification_persists_entry(service: PendingVerificationService) -> None:
    await service.initialize()

    await service.mark_for_verification(
        "Radiohead",
        "OK Computer",
        reason="prerelease",
        metadata={"source": "discogs"},
    )

    pending = await service.get_all_pending_albums()
    assert len(pending) == 1

    entry = pending[0]
    assert entry.artist == "Radiohead"
    assert entry.album == "OK Computer"
    assert entry.reason == VerificationReason.PRERELEASE
    with Path(service.pending_file_path).open(encoding="utf-8", newline="") as stream:
        (row,) = csv.DictReader(stream, strict=True)
    assert row["timestamp"] == entry.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    metadata = json.loads(entry.metadata)
    assert metadata["source"] == "discogs"
    assert metadata.get("recheck_days") == service.prerelease_recheck_days


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("release_year_age", "api_year_age", "expected_reason"),
    [
        (0, 1, "stale_api_data_for_fresh_album"),
        (12, 30, "api_conflicts_with_release_year"),
    ],
)
async def test_reload_preserves_fallback_reason(
    *,
    service: PendingVerificationService,
    console_logger: MagicMock,
    error_logger: MagicMock,
    release_year_age: int,
    api_year_age: int,
    expected_reason: str,
) -> None:
    """Keep the fallback reason and standard recheck deadline across restarts."""
    await service.initialize()
    handler = YearFallbackHandler(
        console_logger=console_logger,
        pending_verification=service,
        fallback_enabled=True,
        absurd_year_threshold=1900,
        year_difference_threshold=5,
    )
    marked_at = datetime(2026, 7, 15, 12, tzinfo=UTC)
    release_year = str(marked_at.year - release_year_age)
    track = TrackDict(id="1", name="Track", artist="Artist", album="Album", genre="Rock", year=release_year)
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = marked_at
    with (
        patch("core.tracks.year_fallback.datetime", clock),
        patch("services.pending_verification.datetime", clock),
    ):
        selected_year = await handler.apply_year_fallback(
            str(marked_at.year - api_year_age),
            [track],
            is_definitive=False,
            confidence_score=90,
            artist=track.artist,
            album=track.album,
            release_year=release_year,
        )
    assert selected_year == release_year

    with Path(service.pending_file_path).open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["reason"] for row in rows] == [expected_reason]

    reloaded = PendingVerificationService(service.config, console_logger, error_logger)
    deadline = marked_at + timedelta(days=reloaded.verification_interval_days)
    clock.now.return_value = deadline - timedelta(hours=1)
    with patch("services.pending_verification.datetime", clock):
        await reloaded.initialize()
        entry = await reloaded.get_entry(track.artist, track.album)
        assert entry is not None
        assert entry.timestamp == marked_at
        assert entry.reason.value == expected_reason
        assert entry.attempt_count == 1

        clock.now.return_value = deadline - timedelta(seconds=1)
        assert not await reloaded.is_verification_needed(track.artist, track.album)
        assert not await reloaded.get_verified_album_keys()
        clock.now.return_value = deadline
        assert await reloaded.is_verification_needed(track.artist, track.album)
        assert await reloaded.get_verified_album_keys() == {reloaded.generate_album_key(track.artist, track.album)}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("album", "expected_reason", "expected_year"),
    [
        ("Greatest Hits", "special_album_compilation", "2000"),
        ("B-Sides and Rarities", "special_album_special", "2000"),
        ("Album (Remastered)", "special_album_reissue", "2020"),
    ],
)
async def test_album_type_keeps_its_pending_reason(
    service: PendingVerificationService,
    album: str,
    expected_reason: str,
    expected_year: str,
) -> None:
    """Preserve each album type's CSV reason and year handling strategy."""
    await service.initialize()
    handler = YearFallbackHandler(
        console_logger=service.console_logger,
        pending_verification=service,
        fallback_enabled=True,
        absurd_year_threshold=1900,
        year_difference_threshold=5,
    )
    track = TrackDict(id="1", name="Track", artist="Artist", album=album, year="2000")
    selected_year = await handler.apply_year_fallback("2020", [track], is_definitive=False, confidence_score=50, artist=track.artist, album=album)
    assert selected_year == expected_year

    with Path(service.pending_file_path).open(encoding="utf-8", newline="") as stream:
        assert [row["reason"] for row in csv.DictReader(stream)] == [expected_reason]


@pytest.mark.asyncio
async def test_is_verification_needed_returns_true_when_interval_elapsed(
    service: PendingVerificationService,
) -> None:
    await service.initialize()
    await service.mark_for_verification("Artist", "Album")

    key = service.generate_album_key("Artist", "Album")
    entry = service.pending_albums[key]
    service.pending_albums[key] = PendingAlbumEntry(
        timestamp=entry.timestamp - timedelta(days=2),
        artist=entry.artist,
        album=entry.album,
        reason=entry.reason,
        metadata=entry.metadata,
    )

    assert await service.is_verification_needed("Artist", "Album") is True


@pytest.mark.asyncio
async def test_is_verification_needed_false_within_prerelease_window(
    service: PendingVerificationService,
) -> None:
    await service.initialize()
    await service.mark_for_verification("Artist", "Album", reason="prerelease")

    assert await service.is_verification_needed("Artist", "Album") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "recheck_days", "age_days", "due"),
    [
        (VerificationReason.NO_YEAR_FOUND, None, 2, True),
        (VerificationReason.PRERELEASE, None, 2, False),
        (VerificationReason.PRERELEASE, 1, 2, True),
        (VerificationReason.PRERELEASE, "1", 2, True),
        (VerificationReason.PRERELEASE, "invalid", 2, False),
        (VerificationReason.PRERELEASE, 14, 8, False),
    ],
)
async def test_due_keys_follow_the_same_recheck_rule(
    service: PendingVerificationService,
    reason: VerificationReason,
    recheck_days: int | str | None,
    age_days: int,
    due: bool,
) -> None:
    """Both due checks apply the same default and per-album prerelease intervals."""
    await service.initialize()
    key = service.generate_album_key("Artist", "Album")
    service.pending_albums[key] = PendingAlbumEntry(
        timestamp=datetime.now(UTC) - timedelta(days=age_days),
        artist="Artist",
        album="Album",
        reason=reason,
        metadata=json.dumps({"recheck_days": recheck_days}) if recheck_days is not None else "",
    )

    assert await service.is_verification_needed("Artist", "Album") is due
    assert (key in await service.get_verified_album_keys()) is due


@pytest.mark.asyncio
async def test_remove_from_pending_removes_entry(service: PendingVerificationService) -> None:
    await service.initialize()
    await service.mark_for_verification("Artist", "Album")

    await service.remove_from_pending("Artist", "Album")

    assert await service.get_all_pending_albums() == []


async def test_dry_run_simulates_recheck_and_removal_without_changing_the_queue(
    service: PendingVerificationService, config: AppConfig, console_logger: MagicMock, error_logger: MagicMock
) -> None:
    await service.mark_for_verification("Artist", "Album")
    queue_path = Path(service.pending_file_path)
    original_queue = queue_path.read_bytes()
    preview = PendingVerificationService(config, console_logger, error_logger, dry_run=True)
    await preview.initialize()

    async with preview.preview_queue():
        await preview.record_recheck("Artist", "Album")
        assert await preview.get_attempt_count("Artist", "Album") == 2
        await preview.remove_from_pending("Artist", "Missing")
        await preview.remove_from_pending("Artist", "Album")
        await preview.mark_for_verification("Artist", "New album")
        await preview.remove_from_pending("Artist", "New album")
        assert await preview.get_all_pending_albums() == []

    assert queue_path.read_bytes() == original_queue
    assert [entry.album for entry in await preview.get_all_pending_albums()] == ["Album"]
    assert [action["action"] for action in preview.get_dry_run_actions()] == [
        "record_recheck",
        "remove_from_pending",
        "mark_for_verification",
        "remove_from_pending",
    ]


async def test_dry_run_marks_due_album_before_fallback_uses_the_attempt_count(
    service: PendingVerificationService, config: AppConfig, console_logger: MagicMock, error_logger: MagicMock
) -> None:
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=2)
        await service.mark_for_verification("Artist", "Album")
        await service.record_recheck("Artist", "Album")
    queue_path = Path(service.pending_file_path)
    original_queue = queue_path.read_bytes()
    preview = PendingVerificationService(config, console_logger, error_logger, dry_run=True)
    fallback = YearFallbackHandler(
        console_logger=console_logger, pending_verification=preview, fallback_enabled=True, absurd_year_threshold=1900, year_difference_threshold=10
    )
    tracks = [TrackDict(id="1", name="Track", artist="Artist", album="Album", year="")]

    async with preview.preview_queue():
        assert await preview.get_attempt_count("Artist", "Album") == 2
        await preview.mark_for_verification("Artist", "Album")
        assert await preview.get_attempt_count("Artist", "Album") == 3
        result = await fallback.apply_year_fallback("2001", tracks, artist="Artist", album="Album", is_definitive=False, confidence_score=1)
        assert result == "2001"

    assert queue_path.read_bytes() == original_queue
    assert await preview.get_attempt_count("Artist", "Album") == 2


async def test_dry_run_does_not_preview_removing_an_externally_updated_entry(
    service: PendingVerificationService, config: AppConfig, console_logger: MagicMock, error_logger: MagicMock
) -> None:
    await service.mark_for_verification("Artist", "Album")
    preview = PendingVerificationService(config, console_logger, error_logger, dry_run=True)

    async with preview.preview_queue():
        await service.mark_for_verification("Artist", "Album", reason=VerificationReason.PRERELEASE)
        await preview.remove_from_pending("Artist", "Album")

    assert preview.get_dry_run_actions() == []
    assert (await _entry(service)).reason == VerificationReason.PRERELEASE

    async with preview.preview_queue():
        assert (await _entry(preview)).reason == VerificationReason.PRERELEASE


@pytest.mark.asyncio
async def test_get_pending_albums_by_reason_filters_results(
    service: PendingVerificationService,
) -> None:
    await service.initialize()
    await service.mark_for_verification("Artist One", "Album One")
    await service.mark_for_verification("Artist Two", "Album Two", reason="prerelease")
    await service.mark_for_verification("Artist Three", "Album Three")

    result = await service.get_pending_albums_by_reason("no_year_found")
    artists = {entry.artist for entry in result}
    assert artists == {"Artist One", "Artist Three"}


@pytest.mark.asyncio
async def test_initialize_loads_existing_csv(service: PendingVerificationService) -> None:
    pending_file = Path(service.pending_file_path)
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text(
        "artist,album,timestamp,reason,metadata\nArtist1,Album1,2024-01-01 00:00:00,no_year_found,\n",
        encoding="utf-8",
    )

    await service.initialize()

    pending = await service.get_all_pending_albums()
    assert len(pending) == 1
    entry = pending[0]
    assert entry.artist == "Artist1"
    assert entry.album == "Album1"
    assert entry.reason == VerificationReason.NO_YEAR_FOUND
    assert entry.metadata == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(("min_attempts", "expected_counts"), [(0, [4, 2, 1, 0]), (2, [4, 2])])
async def test_generate_problematic_albums_report_writes_file(
    service: PendingVerificationService,
    min_attempts: int,
    expected_counts: list[int],
) -> None:
    """Report stored attempts and only the attempt dates known from the queue."""
    now = datetime.now(UTC)
    old = now - timedelta(days=5, hours=1)
    recent = now.strftime("%Y-%m-%d %H:%M:%S")
    older = old.strftime("%Y-%m-%d %H:%M:%S")
    pending_path = Path(service.pending_file_path)
    pending_path.write_text(
        "artist,album,timestamp,reason,metadata,verification_attempts\n"
        f"Artist,Old,{older},no_year_found,,1\n"
        f"Artist,No recorded attempts,{older},no_year_found,,\n"
        f"Artist,Recent,{recent},no_year_found,,4\n"
        f"Artist,Two attempts,{recent},no_year_found,,2\n",
        encoding="utf-8",
    )
    await service.initialize()

    report_path = pending_path.with_name("problematic.csv")
    count = await service.generate_problematic_albums_report(min_attempts=min_attempts, report_path=str(report_path))
    with report_path.open(encoding="utf-8", newline="") as report:
        rows = list(csv.DictReader(report))

    assert count == len(expected_counts)
    assert [int(row["Total Attempts"]) for row in rows] == expected_counts
    assert rows[0] == {
        "Artist": "Artist",
        "Album": "Recent",
        "First Attempt": "",
        "Last Attempt": now.strftime("%Y-%m-%d"),
        "Total Attempts": "4",
        "Days Since First Attempt": "",
        "Status": "Pending verification",
    }
    if min_attempts == 0:
        assert rows[2]["First Attempt"] == rows[2]["Last Attempt"] == old.strftime("%Y-%m-%d")
        assert rows[2]["Days Since First Attempt"] == "5"
        assert rows[3]["First Attempt"] == rows[3]["Last Attempt"] == rows[3]["Days Since First Attempt"] == ""


@pytest.mark.asyncio
async def test_thread_safety_handles_concurrent_writes(service: PendingVerificationService) -> None:
    await service.initialize()

    await asyncio.gather(*(service.mark_for_verification(f"Artist {index}", f"Album {index}") for index in range(5)))

    pending_entries = await service.get_all_pending_albums()
    assert len(pending_entries) == 5


# ============================================================================
# Attempt Count Tests
# ============================================================================


@pytest.mark.asyncio
async def test_attempt_count_starts_at_one(service: PendingVerificationService) -> None:
    """First mark_for_verification should set attempt_count to 1."""
    await service.initialize()
    await service.mark_for_verification("Artist", "Album")

    count = await service.get_attempt_count("Artist", "Album")
    assert count == 1


async def _entry(service: PendingVerificationService) -> PendingAlbumEntry:
    """The pending entry for the test album, which the test has marked."""
    entry = await service.get_entry("Artist", "Album")
    assert entry is not None
    return entry


@pytest.mark.asyncio
async def test_marks_before_the_recheck_are_not_new_attempts(service: PendingVerificationService) -> None:
    """The year step marks a pending album on every run; only a mark once the recheck is due is another attempt."""
    await service.initialize()
    await service.mark_for_verification("Artist", "Album")
    first_mark = (await _entry(service)).timestamp

    await service.mark_for_verification("Artist", "Album")
    await service.mark_for_verification("Artist", "Album")

    assert await service.get_attempt_count("Artist", "Album") == 1
    assert (await _entry(service)).timestamp == first_mark


@pytest.mark.asyncio
async def test_alternating_reasons_before_the_recheck_are_not_new_attempts(service: PendingVerificationService) -> None:
    """One lookup marks the album twice, from the year search and from the fallback, with different reasons."""
    await service.initialize()
    for _run in range(3):
        await service.mark_for_verification("Artist", "Album", reason="no_year_found")
        await service.mark_for_verification("Artist", "Album", reason="very_low_confidence_no_existing", metadata={"proposed_year": "2015"})

    entry = await _entry(service)
    assert entry.attempt_count == 1
    assert entry.reason.value == "very_low_confidence_no_existing"
    assert json.loads(entry.metadata)["proposed_year"] == "2015"


@pytest.mark.asyncio
async def test_every_mark_is_an_attempt_without_a_recheck_interval(service: PendingVerificationService) -> None:
    await service.initialize()
    service.verification_interval_days = 0

    await service.mark_for_verification("Artist", "Album")
    await service.mark_for_verification("Artist", "Album")

    assert await service.get_attempt_count("Artist", "Album") == 2


@pytest.mark.parametrize(("days_since_mark", "attempts"), [(2, 1), (4, 2)])
@pytest.mark.asyncio
async def test_a_prerelease_recheck_follows_its_own_days(service: PendingVerificationService, days_since_mark: int, attempts: int) -> None:
    await service.initialize()
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=days_since_mark)
        await service.mark_for_verification("Artist", "Album", reason="prerelease", recheck_days=3)

    await service.mark_for_verification("Artist", "Album", reason="prerelease", recheck_days=3)

    assert await service.get_attempt_count("Artist", "Album") == attempts


@pytest.mark.asyncio
async def test_a_mark_once_the_recheck_is_due_is_another_attempt(service: PendingVerificationService) -> None:
    await service.initialize()
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=service.verification_interval_days + 1)
        await service.mark_for_verification("Artist", "Album")

    await service.mark_for_verification("Artist", "Album")

    assert await service.get_attempt_count("Artist", "Album") == 2


@pytest.mark.asyncio
async def test_a_new_reason_is_recorded_at_once(service: PendingVerificationService) -> None:
    await service.initialize()
    await service.mark_for_verification("Artist", "Album", reason="no_year_found")

    await service.mark_for_verification("Artist", "Album", reason="prerelease")

    assert (await _entry(service)).reason.value == "prerelease"


@pytest.mark.asyncio
async def test_get_attempt_count_returns_zero_for_unknown_album(
    service: PendingVerificationService,
) -> None:
    """get_attempt_count should return 0 for albums not in pending list."""
    await service.initialize()

    count = await service.get_attempt_count("Unknown Artist", "Unknown Album")
    assert count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("count_attempt", "expected_attempts"), [(True, 4), (False, 3)])
async def test_record_recheck_survives_reloading_the_queue(service: PendingVerificationService, count_attempt: bool, expected_attempts: int) -> None:
    """Keep the recheck's schedule, attempt count, reason, and metadata across a reload."""
    previous_check = (datetime.now(UTC) - timedelta(days=8)).replace(microsecond=0)
    metadata = json.dumps({"recheck_days": 7, "expected_year": 2027})
    pending_file = Path(service.pending_file_path)
    with pending_file.open("w", encoding="utf-8", newline="") as stream:
        rows = csv.writer(stream)
        rows.writerow(["artist", "album", "timestamp", "reason", "metadata", "verification_attempts"])
        rows.writerow(["Artist", "Album", previous_check.strftime("%Y-%m-%d %H:%M:%S"), "prerelease", metadata, "3"])

    await service.initialize()
    assert await service.is_verification_needed("Artist", "Album")
    await service.record_recheck("Artist", "Album", count_attempt=count_attempt)
    await service.initialize()

    entry = await service.get_entry("Artist", "Album")
    assert entry is not None
    assert not await service.is_verification_needed("Artist", "Album")
    assert entry.attempt_count == expected_attempts
    assert entry.reason == VerificationReason.PRERELEASE
    assert json.loads(entry.metadata) == json.loads(metadata)
    if count_attempt:
        assert entry.timestamp > previous_check
        assert entry.deferred_at is None
    else:
        assert entry.timestamp == previous_check
        assert entry.deferred_at is not None
        assert entry.deferred_at > previous_check

    report_path = pending_file.with_name("problematic.csv")
    assert await service.generate_problematic_albums_report(report_path=str(report_path)) == 1
    with report_path.open(encoding="utf-8", newline="") as stream:
        (album_row,) = csv.DictReader(stream, strict=True)
    assert album_row["Last Attempt"] == entry.timestamp.date().isoformat()
    assert album_row["Total Attempts"] == str(expected_attempts)


@pytest.mark.asyncio
async def test_prerelease_mark_keeps_deferral_until_a_counted_recheck(service: PendingVerificationService) -> None:
    """Repeated prerelease marks refresh metadata without resetting the deferral or changing the last attempt."""
    now = datetime.now(UTC).replace(microsecond=0)
    last_attempt = now - timedelta(days=8)
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = last_attempt
        await service.mark_for_verification("Artist", "Album", reason="prerelease", recheck_days=7)
        clock.now.return_value = now
        await service.record_recheck("Artist", "Album", count_attempt=False)
        await service.mark_for_verification("Artist", "Album", reason="prerelease", metadata={"expected_year": 2027}, recheck_days=7)
        await service.initialize()
        entry = await service.get_entry("Artist", "Album")
        assert entry is not None
        assert (entry.timestamp, entry.deferred_at, entry.attempt_count) == (last_attempt, now, 1)
        assert json.loads(entry.metadata)["expected_year"] == 2027
        candidates, total = await service.get_verification_batch()
        assert candidates == []
        assert total == 1
        clock.now.return_value = last_attempt - timedelta(days=1)
        await service.record_recheck("Artist", "Album", expected_entry=entry, count_attempt=False)
        assert await service.get_entry("Artist", "Album") == entry
        clock.now.return_value = now + timedelta(days=7)
        candidates, _ = await service.get_verification_batch()
        assert candidates == [entry]
        await service.record_recheck("Artist", "Album", expected_entry=entry)

    await service.initialize()
    rechecked = await service.get_entry("Artist", "Album")
    assert rechecked is not None
    assert (rechecked.timestamp, rechecked.deferred_at, rechecked.attempt_count) == (now + timedelta(days=7), None, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("count_attempt", [False, True])
async def test_prerelease_deferral_rechecks_later_on_release_day(service: PendingVerificationService, count_attempt: bool) -> None:
    """Allow a relaunch after a catalog date arrives before Music.app unlocks the tracks."""
    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 17, 12, tzinfo=UTC)
        await service.mark_for_verification("Manntra", "Wild Hunt", VerificationReason.PRERELEASE, metadata={"planned_release_date": "2026-12-25"})
        clock.now.return_value = datetime(2026, 12, 25, tzinfo=UTC)
        (entry,), _ = await service.get_verification_batch()
        await service.record_recheck(entry.artist, entry.album, expected_entry=entry, count_attempt=count_attempt)
        clock.now.return_value = datetime(2026, 12, 25, minute=59, tzinfo=UTC)
        assert not (await service.get_verification_batch())[0]
        clock.now.return_value = datetime(2026, 12, 25, 1, tzinfo=UTC)
        assert await service.is_verification_needed(entry.artist, entry.album)
        clock.now.return_value = datetime(2026, 12, 26, minute=5, tzinfo=UTC)
        await service.record_recheck(entry.artist, entry.album, count_attempt=False)
        clock.now.return_value = datetime(2026, 12, 26, 2, tzinfo=UTC)
        assert not await service.is_verification_needed(entry.artist, entry.album)


@pytest.mark.asyncio
async def test_attempt_count_persisted_to_csv(service: PendingVerificationService) -> None:
    """attempt_count should be persisted and loaded from CSV."""
    await service.initialize()

    with patch("services.pending_verification.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.now(UTC) - timedelta(days=service.verification_interval_days + 1)
        await service.mark_for_verification("Artist", "Album")

    await service.mark_for_verification("Artist", "Album")

    with Path(service.pending_file_path).open(encoding="utf-8") as pending_file:
        assert [row["verification_attempts"] for row in csv.DictReader(pending_file)] == ["2"]


@pytest.mark.parametrize(
    ("column", "saved", "loaded"),
    [
        ("verification_attempts", "6", 6),  # counted per recheck: kept
        ("attempt_count", "3", 1),  # the old per-run column: a count says nothing about rechecks
        ("attempt_count", "6920", 1),
        ("attempt_count", "0", 0),
    ],
)
@pytest.mark.asyncio
async def test_attempt_count_loaded_from_csv(service: PendingVerificationService, column: str, saved: str, loaded: int) -> None:
    """The old attempt_count column counted runs, so a count there restarts at one."""
    pending_file = Path(service.pending_file_path)
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text(
        f"artist,album,timestamp,reason,metadata,{column}\nArtist,Album,2024-01-01 00:00:00,no_year_found,,{saved}\n",
        encoding="utf-8",
    )

    await service.initialize()

    assert await service.get_attempt_count("Artist", "Album") == loaded


@pytest.mark.asyncio
async def test_legacy_csv_without_attempt_count_defaults_to_zero(
    service: PendingVerificationService,
) -> None:
    """Legacy CSV without attempt_count column should default to 0."""
    pending_file = Path(service.pending_file_path)
    pending_file.parent.mkdir(parents=True, exist_ok=True)
    pending_file.write_text(
        "artist,album,timestamp,reason,metadata\nArtist,Album,2024-01-01 00:00:00,no_year_found,\n",
        encoding="utf-8",
    )

    await service.initialize()

    # Legacy entry without attempt_count should default to 0
    count = await service.get_attempt_count("Artist", "Album")
    assert count == 0


@pytest.mark.asyncio
async def test_remove_from_pending_resets_attempt_count(
    service: PendingVerificationService,
) -> None:
    """Removing from pending should reset attempt count to 0."""
    await service.initialize()

    await service.mark_for_verification("Artist", "Album")
    assert await service.get_attempt_count("Artist", "Album") == 1

    await service.remove_from_pending("Artist", "Album")
    assert await service.get_attempt_count("Artist", "Album") == 0


@pytest.mark.asyncio
async def test_malformed_attempt_count_defaults_to_zero(
    console_logger: MagicMock,
    error_logger: MagicMock,
    tmp_path: Path,
) -> None:
    """Invalid attempt_count in CSV should default to 0."""
    # Create config with tmp_path for logs
    tmp_config = create_test_app_config(
        logs_base_dir=str(tmp_path),
        logging={
            "max_runs": 3,
            "main_log_file": "test.log",
            "analytics_log_file": "analytics.log",
            "csv_output_file": "output.csv",
            "changes_report_file": "changes.json",
            "dry_run_report_file": "dryrun.json",
            "last_incremental_run_file": "lastrun.json",
            "pending_verification_file": "csv/pending_verification.csv",
            "last_db_verify_log": "dbverify.log",
            "levels": {"console": "INFO", "main_file": "INFO", "analytics_file": "INFO"},
        },
    )

    # Create CSV with malformed attempt_count (non-integer value)
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir(parents=True, exist_ok=True)
    csv_file = csv_dir / "pending_verification.csv"
    csv_file.write_text(
        "artist,album,timestamp,reason,metadata,attempt_count\nTest Artist,Test Album,2024-01-01 00:00:00,no_year_found,,foo\n",
        encoding="utf-8",
    )

    # Create new service and initialize
    service = PendingVerificationService(tmp_config, console_logger, error_logger)
    await service.initialize()

    # Should default to 0, not crash
    count = await service.get_attempt_count("Test Artist", "Test Album")
    assert count == 0


# ============================================================================
# Should Auto Verify Tests
# ============================================================================


class TestShouldAutoVerify:
    """Tests for should_auto_verify method."""

    @pytest.mark.asyncio
    async def test_returns_true_when_no_previous_verification(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should return True when no timestamp file exists."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        with patch.object(service, "pending_file_path", str(csv_file)):
            result = await service.should_auto_verify()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_true_when_threshold_passed(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should return True when auto_verify_days have passed."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        last_verify_file = tmp_path / "pending_last_verify.txt"
        old_time = datetime.now(tz=UTC) - timedelta(days=20)
        last_verify_file.write_text(old_time.isoformat())

        with patch.object(service, "pending_file_path", str(csv_file)):
            result = await service.should_auto_verify()
        assert result is True

    @pytest.mark.asyncio
    async def test_returns_false_when_recently_verified(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should return False when within threshold."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        last_verify_file = tmp_path / "pending_last_verify.txt"
        recent_time = datetime.now(tz=UTC) - timedelta(days=2)
        last_verify_file.write_text(recent_time.isoformat())

        with patch.object(service, "pending_file_path", str(csv_file)):
            result = await service.should_auto_verify()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_disabled(
        self,
        config: AppConfig,
        console_logger: MagicMock,
        error_logger: MagicMock,
    ) -> None:
        """Should return False when auto_verify_days is 0."""
        from core.models.track_models import PendingVerificationConfig

        disabled_config = config.model_copy(
            update={"pending_verification": PendingVerificationConfig(auto_verify_days=0)},
        )
        disabled_service = PendingVerificationService(disabled_config, console_logger, error_logger)
        await disabled_service.initialize()
        result = await disabled_service.should_auto_verify()
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_true_when_timestamp_file_malformed(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should return True (fail-open) when timestamp file contains invalid data."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        last_verify_file = tmp_path / "pending_last_verify.txt"
        last_verify_file.write_text("not-a-valid-iso-timestamp")

        with patch.object(service, "pending_file_path", str(csv_file)):
            result = await service.should_auto_verify()
        # Should return True (run verification) when we can't parse timestamp
        assert result is True

    @pytest.mark.asyncio
    async def test_handles_naive_datetime_in_timestamp_file(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should handle naive datetime by assuming UTC."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        last_verify_file = tmp_path / "pending_last_verify.txt"
        # Write naive datetime (no timezone info) - should be treated as UTC
        naive_time = datetime.now(tz=UTC) - timedelta(days=2)
        last_verify_file.write_text(naive_time.strftime("%Y-%m-%dT%H:%M:%S"))

        with patch.object(service, "pending_file_path", str(csv_file)):
            result = await service.should_auto_verify()
        # Within threshold (2 days < 14 days default), should return False
        assert result is False

    @pytest.mark.asyncio
    async def test_returns_true_when_file_read_fails(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should return True (fail-open) when file read raises OSError."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")
        last_verify_file = tmp_path / "pending_last_verify.txt"
        last_verify_file.write_text("2024-01-01T00:00:00+00:00")

        with (
            patch.object(service, "pending_file_path", str(csv_file)),
            patch("pathlib.Path.open", side_effect=OSError("Permission denied")),
        ):
            result = await service.should_auto_verify()
        # Should return True when file read fails
        assert result is True


# ============================================================================
# Update Verification Timestamp Tests
# ============================================================================


class TestUpdateVerificationTimestamp:
    """Tests for update_verification_timestamp method."""

    @pytest.mark.asyncio
    async def test_writes_timestamp_file(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should write ISO timestamp to file."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")

        with patch.object(service, "pending_file_path", str(csv_file)):
            await service.update_verification_timestamp()

        last_verify_file = tmp_path / "pending_last_verify.txt"
        assert last_verify_file.exists()
        content = last_verify_file.read_text().strip()
        # Should be valid ISO format
        parsed = datetime.fromisoformat(content)
        assert parsed.tzinfo is not None

    @pytest.mark.asyncio
    async def test_handles_write_failure_gracefully(self, service: PendingVerificationService, tmp_path: Path) -> None:
        """Should not raise when file write fails."""
        await service.initialize()
        csv_file = tmp_path / "pending.csv"
        csv_file.write_text("")

        with (
            patch.object(service, "pending_file_path", str(csv_file)),
            patch("pathlib.Path.open", side_effect=OSError("Disk full")),
        ):
            # Should not raise despite the underlying OSError
            await service.update_verification_timestamp()


@pytest.mark.asyncio
async def test_concurrent_marks_persist_every_album(
    service: PendingVerificationService,
    error_logger: MagicMock,
) -> None:
    """Concurrent marks (as year_batch issues them) must all reach disk without save errors."""
    await service.initialize()
    album_count = 20

    await asyncio.gather(*(service.mark_for_verification(f"Artist {index}", f"Album {index}") for index in range(album_count)))

    error_logger.exception.assert_not_called()
    reloaded = PendingVerificationService(service.config, MagicMock(), MagicMock())
    await reloaded.initialize()
    assert len(await reloaded.get_all_pending_albums()) == album_count


@pytest.mark.asyncio
async def test_independent_writers_preserve_each_others_pending_albums(service: PendingVerificationService) -> None:
    """Independent services must compose queue changes on disk."""
    other = PendingVerificationService(service.config, MagicMock(), MagicMock())
    await service.initialize()
    await other.initialize()

    await service.mark_for_verification("Artist", "First album")
    await other.mark_for_verification("Artist", "Second album")
    await service.remove_from_pending("Artist", "First album")
    await other.record_recheck("Artist", "First album")

    await service.initialize()
    assert [(entry.album, entry.attempt_count) for entry in await service.get_all_pending_albums()] == [("Second album", 1)]


async def test_alias_removal_preserves_both_entries_after_a_concurrent_edit(service: PendingVerificationService) -> None:
    """A stale identity check must never acknowledge only one name in the persisted queue."""
    await service.initialize()
    for title in "Друже", "Друже - EP":
        await service.mark_for_verification("Artist", title)
    first, second = await service.get_all_pending_albums()
    other = PendingVerificationService(service.config, MagicMock(), MagicMock())
    await other.initialize()
    await other.record_recheck(first.artist, first.album, expected_entry=first)

    assert not await service.remove_confirmed_aliases((first, second))
    current_first, current_second = await service.get_all_pending_albums()
    assert current_first.attempt_count == first.attempt_count + 1
    assert current_second == second
    assert await service.remove_confirmed_aliases((current_first, current_second))
    await other.initialize()
    assert await other.get_all_pending_albums() == []


@pytest.mark.asyncio
async def test_a_second_writer_waits_for_the_active_csv_update(service: PendingVerificationService) -> None:
    """The shared file lock must cover the entire read, update, and save."""
    other = PendingVerificationService(service.config, MagicMock(), MagicMock())
    await service.initialize()
    await other.initialize()

    original_save = service._blocking_save
    write_started = threading.Event()
    release_write = threading.Event()

    def pause_write(entries: list[PendingAlbumEntry]) -> None:
        """Pause the first writer while it owns the lock."""
        write_started.set()
        assert release_write.wait(5)
        original_save(entries)

    with patch.object(service, "_blocking_save", side_effect=pause_write):
        async with asyncio.TaskGroup() as writers:
            writers.create_task(service.mark_for_verification("Artist", "First album"))
            try:
                assert await asyncio.to_thread(write_started.wait, 5)
                second = writers.create_task(other.mark_for_verification("Artist", "Second album"))
                done, _ = await asyncio.wait({second}, timeout=0.1)
                assert not done
            finally:
                release_write.set()

    await service.initialize()
    assert [entry.album for entry in await service.get_all_pending_albums()] == ["First album", "Second album"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damaged_queue",
    [
        b"artist,album,timestamp\nArtist,Unrecoverable,\xff\n",
        b'artist,album,timestamp,reason,metadata\nArtist,Album,2026-01-01 00:00:00,no_year_found,"unterminated\n',
        b"artist,album,timestamp,reason\nArtist,Album,2026-01-01 00:00:00,no_year_found,unexpected\n",
        b"artist,album,timestamp,reason\nArtist,Album,2026-01-01 00:00:00\n",
        b"artist,album,timestamp,verification_attempts\nArtist,Album,2026-01-01 00:00:00,invalid\n",
    ],
    ids=["encoding", "quoting", "extra-cell", "missing-cell", "attempt-count"],
)
async def test_mark_cannot_replace_unreadable_queue(service: PendingVerificationService, damaged_queue: bytes) -> None:
    """A failed reload must leave the original file available for recovery."""
    await service.initialize()
    pending_path = Path(service.pending_file_path)
    pending_path.write_bytes(damaged_queue)

    await service.mark_for_verification("Artist", "New album")

    assert pending_path.read_bytes() == damaged_queue


@pytest.mark.asyncio
@pytest.mark.parametrize("deferral", ["invalid", "2000-01-01 00:00:00"])
async def test_invalid_deferral_is_not_due_and_preserves_queue(service: PendingVerificationService, deferral: str) -> None:
    """A damaged deferral stays on disk and does not schedule its album ahead of the next attempt."""
    pending_path = Path(service.pending_file_path)
    with pending_path.open("w", encoding="utf-8", newline="") as stream:
        rows = csv.writer(stream)
        rows.writerow(["artist", "album", "timestamp", "deferred_at"])
        rows.writerow(["Artist", "Damaged album", "2001-01-01 00:00:00", deferral])
        rows.writerow(["Artist", "Readable album", "2001-01-01 00:00:00", ""])
    queue_bytes = pending_path.read_bytes()
    await service.initialize()

    due, _ = await service.get_verification_batch()
    assert [entry.album for entry in due] == ["Readable album"]

    await service.mark_for_verification("Artist", "New album")
    assert pending_path.read_bytes() == queue_bytes


@pytest.mark.asyncio
async def test_csv_update_uses_its_own_temporary_file(service: PendingVerificationService) -> None:
    """A transaction must leave the temporary path used by older builds alone."""
    await service.initialize()
    legacy_path = Path(f"{service.pending_file_path}.tmp")
    legacy_path.write_bytes(b"older writer's staging data")

    await service.mark_for_verification("Artist", "Album")

    assert legacy_path.read_bytes() == b"older writer's staging data"
    assert await service.get_attempt_count("Artist", "Album") == 1


@pytest.mark.asyncio
async def test_cancelled_save_keeps_later_save_waiting_for_its_write(
    service: PendingVerificationService,
    error_logger: MagicMock,
) -> None:
    """A save cancelled mid-write must still finish before the next save writes the newest state."""
    await service.initialize()
    original_save = service._blocking_save
    write_started = threading.Event()
    release_write = threading.Event()
    first_write_done = threading.Event()

    def gated_save(entries: list[PendingAlbumEntry]) -> None:
        """Hold the first write until the test releases it; later writes go straight through."""
        if write_started.is_set():
            original_save(entries)
            return
        write_started.set()
        release_write.wait(timeout=5)
        original_save(entries)
        first_write_done.set()

    with patch.object(service, "_blocking_save", side_effect=gated_save):
        first_mark = asyncio.create_task(service.mark_for_verification("Artist 1", "Album 1"))
        await asyncio.to_thread(write_started.wait, 5)
        first_mark.cancel()
        second_mark = asyncio.create_task(service.mark_for_verification("Artist 2", "Album 2"))
        # Gives an unserialized second save time to land before the stale first write
        await asyncio.wait({second_mark}, timeout=0.5)
        release_write.set()
        await asyncio.gather(first_mark, second_mark, return_exceptions=True)
        # The cancelled task is done at once, so wait on its executor thread directly
        await asyncio.to_thread(first_write_done.wait, 5)

    assert first_mark.cancelled()
    error_logger.exception.assert_not_called()
    reloaded = PendingVerificationService(service.config, MagicMock(), MagicMock())
    await reloaded.initialize()
    assert {entry.album for entry in await reloaded.get_all_pending_albums()} == {"Album 1", "Album 2"}


@pytest.mark.asyncio
async def test_cancelled_save_reports_its_write_failure(
    service: PendingVerificationService,
    error_logger: MagicMock,
) -> None:
    """A write that fails after its save was cancelled is still logged."""
    await service.initialize()
    write_started = threading.Event()
    release_write = threading.Event()

    def failing_save(_entries: list[PendingAlbumEntry]) -> None:
        """Fail the write once the test releases it, as a full disk would."""
        write_started.set()
        release_write.wait(timeout=5)
        raise OSError("disk full")

    with patch.object(service, "_blocking_save", side_effect=failing_save):
        mark = asyncio.create_task(service.mark_for_verification("Artist", "Album"))
        await asyncio.to_thread(write_started.wait, 5)
        mark.cancel()
        release_write.set()
        with pytest.raises(asyncio.CancelledError):
            await mark

    error_logger.error.assert_called_once()
    assert isinstance(error_logger.error.call_args.kwargs["exc_info"], OSError)
