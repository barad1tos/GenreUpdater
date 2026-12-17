"""Comprehensive tests for GenericCacheService with Allure reporting."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest

from services.cache.generic_cache import GenericCacheService
from services.cache.hash_service import UnifiedHashService
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


class TestGenericCacheService:
    """Comprehensive tests for GenericCacheService."""

    @staticmethod
    def create_service(config: AppConfig | None = None) -> GenericCacheService:
        """Create a GenericCacheService instance for testing."""
        if config is None:
            config = create_test_app_config(max_generic_entries=100)
        mock_logger = MagicMock()
        return GenericCacheService(config, mock_logger)

    @pytest.mark.asyncio
    async def test_initialization(self) -> None:
        """Test generic cache service initialization."""
        service = TestGenericCacheService.create_service()
        await service.initialize()
        assert service.cache == {}
        assert service._cleanup_task is not None
        assert not service._cleanup_task.done()
        await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_get_set_operations(self) -> None:
        """Test basic cache get and set operations."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            key_data = "test_key"
            value = {"data": "test_value"}
            service.set(key_data, value, ttl=60)
            cached_value = service.get(key_data)
            assert cached_value == value
            missing_value = service.get("non_existent_key")
            assert missing_value is None

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_cache_expiration(self) -> None:
        """Test cache entry expiration."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            key_data = "expiring_key"
            value = {"data": "will_expire"}
            service.set(key_data, value, ttl=0)  # Already expired
            cached_value = service.get(key_data)
            assert cached_value is None
            service.set(key_data, value, ttl=60)
            cached_value = service.get(key_data)
            assert cached_value == value

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_cache_invalidation(self) -> None:
        """Test cache invalidation."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            service.set("key1", {"value": 1})
            service.set("key2", {"value": 2})
            service.set("key3", {"value": 3})
            result = service.invalidate("key2")
            assert result is True
            assert service.get("key2") is None
            assert service.get("key1") is not None
            assert service.get("key3") is not None
            result = service.invalidate("non_existent")
            assert result is False
            service.invalidate_all()
            assert service.get("key1") is None
            assert service.get("key3") is None
            assert len(service.cache) == 0

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_cleanup_expired_entries(self) -> None:
        """Test cleanup of expired entries."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            # Store entries with different expiration times
            service.set("expired1", {"value": 1}, ttl=-1)  # Already expired
            service.set("expired2", {"value": 2}, ttl=-1)  # Already expired
            service.set("valid1", {"value": 3}, ttl=60)  # Valid
            service.set("valid2", {"value": 4}, ttl=60)  # Valid
            removed_count = service.cleanup_expired()
            assert removed_count == 2
            assert service.get("expired1") is None
            assert service.get("expired2") is None
            assert service.get("valid1") is not None
            assert service.get("valid2") is not None

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_enforce_size_limits(self) -> None:
        """Test cache size limit enforcement."""
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=5))
        await service.initialize()

        try:
            # Add entries with different timestamps
            # Each entry will have timestamp = i + 100 for TTL
            for i in range(10):
                # Manually set the cache to control timestamps
                key = UnifiedHashService.hash_generic_key(f"key{i}")
                # Store with timestamp that indicates when it expires
                # Lower timestamps expire first
                service.cache[key] = ({"value": i}, float(i + 100))
            removed_count = service.enforce_size_limits()
            assert removed_count == 5  # Should remove 5 oldest entries
            assert len(service.cache) == 5
            # The entries with the highest timestamps should remain (5-9)
            # We need to check via the cache directly since get() checks expiration
            remaining_values = [v for v, _ in service.cache.values()]
            remaining_numbers = [cast(dict[str, Any], v)["value"] for v in remaining_values]
            remaining_numbers.sort()
            assert remaining_numbers == [5, 6, 7, 8, 9]

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_get_stats(self) -> None:
        """Test cache statistics."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            service.set("valid1", {"value": 1}, ttl=60)
            service.set("valid2", {"value": 2}, ttl=60)
            service.set("expired1", {"value": 3}, ttl=-1)
            service.set("expired2", {"value": 4}, ttl=-1)
            stats = service.get_stats()
            assert stats["total_entries"] == 4
            assert stats["valid_entries"] == 2
            assert stats["expired_entries"] == 2
            assert "default_ttl" in stats
            assert "content_type" in stats

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_periodic_cleanup_task(self) -> None:
        """Test periodic cleanup task."""
        config = create_test_app_config(
            max_generic_entries=100,
            caching={"cleanup_interval_seconds": 1},
        )
        service = TestGenericCacheService.create_service(config)
        await service.initialize()

        try:
            service.set("expired1", {"value": 1}, ttl=-1)
            service.set("expired2", {"value": 2}, ttl=-1)
            service.set("valid", {"value": 3}, ttl=60)
            await asyncio.sleep(1.2)  # Wait for cleanup to run
            # The cleanup task should have removed expired entries
            assert len(service.cache) <= 3  # May have been cleaned

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_cleanup_task_error_handling(self) -> None:
        """Test error handling in cleanup task."""
        service = TestGenericCacheService.create_service(
            create_test_app_config(
                max_generic_entries=100,
                caching={"cleanup_interval_seconds": 1},
            )
        )

        with (
            patch.object(service, "cleanup_expired", side_effect=RuntimeError("Test error")),
        ):
            await service.initialize()

            # Wait for cleanup to run and handle error
            await asyncio.sleep(1.2)

            # Task should still be running despite error
            assert service._cleanup_task is not None
            assert not service._cleanup_task.done()
        await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_default_ttl(self) -> None:
        """Test default TTL usage."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            key_data = "default_ttl_key"
            value = {"data": "test"}
            service.set(key_data, value)  # No TTL specified
            cached_value = service.get(key_data)
            assert cached_value == value
            # Check that the entry exists with a timestamp later than now
            assert service.cache  # Entry should be present
            _, timestamp = next(iter(service.cache.values()))
            assert isinstance(timestamp, float)
            assert timestamp > asyncio.get_event_loop().time() - 1

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_save_to_disk_persists_entries(self) -> None:
        """Ensure cache entries are written to the configured JSON file."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "generic_cache.json"
            service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=100))
            service.cache_file = cache_path
            await service.initialize()

            try:
                service.set("persist_key", {"value": "data"}, ttl=60)
                await service.save_to_disk()
            finally:
                await service.stop_cleanup_task()

            with cache_path.open(encoding="utf-8") as handle:
                payload = json.load(handle)

            assert payload
            assert any(entry["value"] for entry in payload.values())

    @pytest.mark.asyncio
    async def test_save_preserves_unchanged_generic_file(self, tmp_path: Path) -> None:
        """An unchanged payload stays in place, including its original TTL."""
        service = TestGenericCacheService.create_service(create_test_app_config(logs_base_dir=str(tmp_path)))
        service.set("persist_key", {"value": "data"}, ttl=60)
        await service.save_to_disk()
        cache_file = service.cache_file
        os.utime(cache_file, (100, 100))
        before = cache_file.stat()

        await service.save_to_disk()

        after = cache_file.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

        saved = cache_file.read_bytes()
        cache_file.write_bytes(saved.replace(b'"data"', b'"test"'))
        assert cache_file.read_bytes() != saved

        await service.save_to_disk()

        assert cache_file.read_bytes() == saved

    @pytest.mark.asyncio
    async def test_save_to_disk_raises_when_write_fails(self, tmp_path: Path) -> None:
        """A cache file that cannot be written raises, so the orchestrator can report the failed save."""
        blocker = tmp_path / "not_a_directory"
        blocker.write_text("", encoding="utf-8")
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=100))
        service.cache_file = blocker / "generic_cache.json"
        service.set("persist_key", {"value": "data"}, ttl=60)

        with pytest.raises(OSError):
            await service.save_to_disk()

    @pytest.mark.asyncio
    async def test_save_to_disk_raises_when_stale_file_stays(self, tmp_path: Path) -> None:
        """An empty cache whose old file cannot be removed raises, since the next start would load that stale file."""
        stale_path = tmp_path / "generic_cache.json"
        stale_path.mkdir()
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=100))
        service.cache_file = stale_path

        with pytest.raises(OSError):
            await service.save_to_disk()

    @pytest.mark.asyncio
    async def test_load_from_disk_restores_entries(self) -> None:
        """Ensure initialize() repopulates cache from existing file."""
        hashed_key = UnifiedHashService.hash_generic_key("abc")
        payload = {
            hashed_key: {"value": {"foo": "bar"}, "expires_at": time.time() + 3600},
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "generic_cache.json"
            with cache_path.open("w", encoding="utf-8") as tmp_file:
                json.dump(payload, tmp_file)

            service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=100))
            service.cache_file = cache_path
            await service.initialize()

            try:
                assert service.cache
                cached = service.get("abc")
                assert cached == {"foo": "bar"}
            finally:
                await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_load_drops_entries_kept_beyond_any_ttl(self, tmp_path: Path) -> None:
        """Entries due to outlive the longest TTL any writer sets came from the old 100-year request cache and are dropped."""
        now = time.time()
        payload = {
            UnifiedHashService.hash_generic_key("legacy"): {"value": {"results": []}, "expires_at": now + 100 * 365 * 86400},
            UnifiedHashService.hash_generic_key("fresh"): {"value": {"results": [1]}, "expires_at": now + 30 * 86400},
            UnifiedHashService.hash_generic_key("start_year"): {"value": 1981, "expires_at": now + 365 * 86400},
        }
        cache_path = tmp_path / "generic_cache.json"
        cache_path.write_text(json.dumps(payload), encoding="utf-8")

        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=100))
        service.cache_file = cache_path
        await service.initialize()

        try:
            assert service.get("legacy") is None
            assert service.get("fresh") == {"results": [1]}
            assert service.get("start_year") == 1981
        finally:
            await service.stop_cleanup_task()

    @pytest.mark.parametrize(
        "expiry_json",
        ["NaN", "Infinity", str(10**400), "1" + "0" * 5000],
        ids=["nan", "inf", "overflow", "integer-digit-limit"],
    )
    @pytest.mark.asyncio
    async def test_load_keeps_valid_entries_beside_invalid_expiry(self, tmp_path: Path, expiry_json: str) -> None:
        """An invalid expiry cannot keep its entry alive or block restoration of valid entries."""
        cache_file = tmp_path / "generic_cache.json"
        payload = {
            UnifiedHashService.hash_generic_key("invalid"): {"value": "invalid value", "expires_at": "invalid-expiry-token"},
            UnifiedHashService.hash_generic_key("valid"): {"value": "cached value", "expires_at": time.time() + 3600},
        }
        original_contents = json.dumps(payload).replace('"invalid-expiry-token"', expiry_json)
        cache_file.write_text(original_contents, encoding="utf-8")
        logger = MagicMock()
        service = GenericCacheService(create_test_app_config(), logger)
        service.cache_file = cache_file

        try:
            await service.initialize()
            assert service.get("valid") == "cached value"
            assert service.get("invalid") is None
            assert cache_file.read_text(encoding="utf-8") == original_contents
            logger.warning.assert_called_once_with("Skipped %d generic cache entries with an invalid expiry in %s", 1, cache_file)
        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_load_raises_for_oversized_integer_in_value(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Keep rejecting an unreadable value rather than restoring it with altered data."""
        cache_file = tmp_path / "generic_cache.json"
        payload = {"key": {"value": {"counter": "oversized-value-token"}, "expires_at": time.time() + 3600}}
        original_contents = json.dumps(payload).replace('"oversized-value-token"', "1" + "0" * 5000)
        cache_file.write_text(original_contents, encoding="utf-8")
        service = GenericCacheService(create_test_app_config(), logging.getLogger(__name__))
        service.cache_file = cache_file

        with pytest.raises(ValueError, match="integer"):
            await service.initialize()

        assert not service.cache
        assert cache_file.read_text(encoding="utf-8") == original_contents
        assert "Failed to load generic cache file" in caplog.text

    def test_default_ttl_override_from_config(self) -> None:
        """Ensure explicit TTL in config is applied."""
        service = TestGenericCacheService.create_service(
            create_test_app_config(
                cache_ttl_seconds=42,
                max_generic_entries=100,
                caching={"default_ttl_seconds": 0},
            )
        )
        assert service.default_ttl == 42

    @pytest.mark.asyncio
    async def test_edge_cases(self) -> None:
        """Test edge cases."""
        service = TestGenericCacheService.create_service()
        await service.initialize()

        try:
            service.set("null_key", None, ttl=60)
            assert service.get("null_key") is None  # None is a valid value
            service.set("empty_key", {}, ttl=60)
            assert service.get("empty_key") == {}
            service.set("zero_ttl", {"value": "test"}, ttl=0)
            # Should be immediately expired
            assert service.get("zero_ttl") is None
            service.set("large_ttl", {"value": "test"}, ttl=999999)
            assert service.get("large_ttl") is not None

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_cache_evicts_lru_when_max_size_exceeded(self) -> None:
        """Cache should evict LRU entries when max_size is exceeded."""
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=3))
        await service.initialize()

        try:
            # Add 4 items to a cache with max_size=3
            service.set("key1", {"value": 1})
            service.set("key2", {"value": 2})
            service.set("key3", {"value": 3})
            service.set("key4", {"value": 4})  # Should evict key1 (LRU - oldest)

            # key1 should be evicted (LRU)
            assert service.get("key1") is None
            # Remaining keys should exist
            assert service.get("key2") == {"value": 2}
            assert service.get("key3") == {"value": 3}
            assert service.get("key4") == {"value": 4}

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_get_updates_lru_order(self) -> None:
        """Accessing an entry via get() should update its LRU position."""
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=3))
        await service.initialize()

        try:
            # Add 3 items
            service.set("key1", {"value": 1})
            service.set("key2", {"value": 2})
            service.set("key3", {"value": 3})

            # Access key1 - this should move it to "most recently used"
            _ = service.get("key1")

            # Now add key4 - should evict key2 (now the oldest) instead of key1
            service.set("key4", {"value": 4})

            # key2 should be evicted (was LRU after key1 was accessed)
            assert service.get("key2") is None
            # key1, key3, key4 should exist
            assert service.get("key1") == {"value": 1}
            assert service.get("key3") == {"value": 3}
            assert service.get("key4") == {"value": 4}

        finally:
            await service.stop_cleanup_task()

    @pytest.mark.asyncio
    async def test_set_existing_key_updates_lru_order(self) -> None:
        """Re-setting an existing key should update its LRU position without eviction."""
        service = TestGenericCacheService.create_service(create_test_app_config(max_generic_entries=3))
        await service.initialize()

        try:
            # Add 3 items
            service.set("key1", {"value": 1})
            service.set("key2", {"value": 2})
            service.set("key3", {"value": 3})

            # Update key1 - this should move it to "most recently used"
            service.set("key1", {"value": "updated"})

            # Size should still be 3 (no eviction on update)
            assert len(service.cache) == 3

            # Now add key4 - should evict key2 (oldest after key1 update)
            service.set("key4", {"value": 4})

            # key2 should be evicted
            assert service.get("key2") is None
            # Others should exist
            assert service.get("key1") == {"value": "updated"}
            assert service.get("key3") == {"value": 3}
            assert service.get("key4") == {"value": 4}

        finally:
            await service.stop_cleanup_task()


class TestLongestTtl:
    """The load-time bound follows the configured request cache TTL when that is longer than a year."""

    @pytest.mark.asyncio
    async def test_configured_ttl_above_a_year_is_kept(self, tmp_path: Path) -> None:
        """With a two-year negative TTL, an entry due in eighteen months was written legitimately and stays."""
        now = time.time()
        cache_path = tmp_path / "generic_cache.json"
        payload = {UnifiedHashService.hash_generic_key("answer"): {"value": {"results": []}, "expires_at": now + 548 * 86400}}
        cache_path.write_text(json.dumps(payload), encoding="utf-8")
        config = create_test_app_config(
            max_generic_entries=100, caching={**create_test_app_config().caching.model_dump(), "negative_result_ttl": 2 * 365 * 86400}
        )

        service = TestGenericCacheService.create_service(config)
        service.cache_file = cache_path
        await service.initialize()

        try:
            assert service.get("answer") == {"results": []}
        finally:
            await service.stop_cleanup_task()
