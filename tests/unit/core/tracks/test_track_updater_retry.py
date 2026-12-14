"""Verify how bulk track updates count retry results."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, Mock

import pytest

from core.models.track_models import TrackDict
from core.retry_handler import DatabaseRetryHandler
from core.tracks.track_updater import TrackUpdater
from tests.factories import create_test_app_config


@pytest.fixture
def album_tracks() -> list[TrackDict]:
    """Return the album track used in batch-update tests."""
    return [TrackDict(id="AABBCCDDEEFF0011", name="Track", artist="Artist", album="Album")]


@pytest.mark.parametrize(("update_result", "expected_counts"), [(True, (1, 0)), (False, (0, 1))])
async def test_bulk_update_counts_boolean_retry_result(album_tracks: list[TrackDict], update_result: bool, expected_counts: tuple[int, int]) -> None:
    logger = logging.getLogger(__name__)
    update_track = AsyncMock(return_value=update_result)
    updater = TrackUpdater(
        track_processor=Mock(update_track_async=update_track),
        retry_handler=DatabaseRetryHandler(logger),
        console_logger=logger,
        error_logger=logger,
        config=create_test_app_config(),
    )

    assert await updater.update_album_tracks_bulk_async(album_tracks, "2000", "Artist", "Album") == expected_counts
    update_track.assert_awaited_once()


async def test_bulk_update_rejects_non_boolean_retry_result(album_tracks: list[TrackDict], caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger(__name__)
    retry_handler = Mock(spec=DatabaseRetryHandler, execute_with_retry=AsyncMock(return_value="unexpected"))
    updater = TrackUpdater(
        track_processor=Mock(),
        retry_handler=retry_handler,
        console_logger=logger,
        error_logger=logger,
        config=create_test_app_config(),
    )

    assert await updater.update_album_tracks_bulk_async(album_tracks, "2000", "Artist", "Album") == (0, 1)
    assert "TypeError: execute_with_retry returned str, expected bool (track_id=AABBCCDDEEFF0011)" in caplog.text
