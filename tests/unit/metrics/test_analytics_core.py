"""Tests for Analytics core functionality (excluding batch_mode which has its own file)."""

from __future__ import annotations

import asyncio
import logging
import time  # used by TestLogEventTimestampUTC
from datetime import UTC, datetime, timedelta  # used by TestClearOldEventsUTCAware
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, patch

import pytest

from core.analytics_decorator import track_instance_method
from metrics.analytics import Analytics, CallInfo, LoggerContainer, TimingInfo
from tests.factories import create_test_app_config

if TYPE_CHECKING:
    from core.models.track_models import AppConfig


@pytest.fixture
def loggers() -> LoggerContainer:
    """Create mock loggers for testing."""
    console = MagicMock()
    error = MagicMock()
    analytics_log = MagicMock()
    return LoggerContainer(console, error, analytics_log)


@pytest.fixture
def config() -> AppConfig:
    """Create minimal config for testing."""
    return create_test_app_config(
        logs_base_dir="/tmp/test_logs",
        analytics={
            "enabled": True,
            "max_events": 1000,
            "duration_thresholds": {
                "short_max": 2,
                "medium_max": 5,
                "long_max": 10,
            },
            "compact_time": False,
        },
    )


@pytest.fixture
def analytics(config: AppConfig, loggers: LoggerContainer) -> Analytics:
    """Create Analytics instance for testing."""
    return Analytics(config, loggers)


@pytest.fixture
def disabled_analytics(loggers: LoggerContainer) -> Analytics:
    """Create disabled Analytics instance for testing."""
    config = create_test_app_config(
        analytics={
            "enabled": False,
            "max_events": 100,
            "duration_thresholds": {
                "short_max": 2,
                "medium_max": 5,
                "long_max": 10,
            },
            "compact_time": False,
        },
    )
    return Analytics(config, loggers)


class TestTimingInfo:
    """Tests for TimingInfo dataclass."""

    def test_timing_info_creation(self) -> None:
        """Test TimingInfo can be created with all fields."""
        timing = TimingInfo(
            start=1.0,
            end=2.0,
            duration=1.0,
            overhead=0.001,
        )
        assert timing.start == 1.0
        assert timing.end == 2.0
        assert timing.duration == 1.0
        assert timing.overhead == 0.001


class TestCallInfo:
    """Tests for CallInfo dataclass."""

    def test_call_info_creation(self) -> None:
        """Test CallInfo can be created with all fields."""
        call = CallInfo(
            func_name="test_func",
            event_type="function_call",
            success=True,
        )
        assert call.func_name == "test_func"
        assert call.event_type == "function_call"
        assert call.success is True


class TestLoggerContainer:
    """Tests for LoggerContainer."""

    def test_logger_container_creation(self) -> None:
        """Test LoggerContainer holds all loggers."""
        console = MagicMock(spec=logging.Logger)
        error = MagicMock(spec=logging.Logger)
        analytics = MagicMock(spec=logging.Logger)
        container = LoggerContainer(console, error, analytics)
        assert container.console is console
        assert container.error is error
        assert container.analytics is analytics


class TestAnalyticsInit:
    """Tests for Analytics initialization."""

    def test_analytics_disabled(self, disabled_analytics: Analytics) -> None:
        """Test Analytics can be disabled via config."""
        assert disabled_analytics.enabled is False

    def test_analytics_enabled(self, analytics: Analytics) -> None:
        """Test Analytics is enabled by default when config says so."""
        assert analytics.enabled is True

    def test_analytics_has_unique_instance_id(self, config: AppConfig, loggers: LoggerContainer) -> None:
        """Test each Analytics instance gets unique ID."""
        a1 = Analytics(config, loggers)
        a2 = Analytics(config, loggers)
        assert a1.instance_id != a2.instance_id


class TestTrackDecorator:
    """Tests for the track decorator."""

    def test_track_sync_function(self, analytics: Analytics) -> None:
        """Test tracking a synchronous function."""

        @analytics.track("test_event")
        def my_func() -> str:
            """Test helper function."""
            return "result"

        result = my_func()
        assert result == "result"
        assert analytics.call_counts.get("my_func", 0) > 0

    @pytest.mark.asyncio
    async def test_track_async_function(self, analytics: Analytics) -> None:
        """Test tracking an async function."""

        @analytics.track("async_event")
        async def my_async_func() -> str:
            """Test helper async function."""
            await asyncio.sleep(0.01)
            return "async_result"

        result = await my_async_func()
        assert result == "async_result"
        assert analytics.call_counts.get("my_async_func", 0) > 0

    def test_track_function_with_exception(self, analytics: Analytics) -> None:
        """Test tracking function that raises exception."""

        @analytics.track("failing_event")
        def failing_func() -> None:
            """Test helper that raises."""
            raise ValueError("Test error")

        with pytest.raises(ValueError, match="Test error"):
            failing_func()

        # Function should still be counted
        assert analytics.call_counts.get("failing_func", 0) > 0
        # But success count should be 0
        assert analytics.success_counts.get("failing_func", 0) == 0

    def test_track_disabled_analytics(self, disabled_analytics: Analytics) -> None:
        """Test that disabled analytics still allows function execution."""

        @disabled_analytics.track("disabled_event")
        def my_func() -> str:
            """Test helper function."""
            return "works"

        result = my_func()
        assert result == "works"

        # Disabled analytics should not record any metrics or counters
        assert disabled_analytics.call_counts == {}
        assert disabled_analytics.success_counts == {}

    @pytest.mark.asyncio
    @pytest.mark.filterwarnings("error::RuntimeWarning", "error::pytest.PytestUnraisableExceptionWarning")
    async def test_sync_call_from_event_loop(self, analytics: Analytics) -> None:
        """Run the sync callback without tracking or leaking a coroutine."""

        def sync_func(x: int) -> int:
            """Simple sync function."""
            return x * 2

        result = analytics.execute_sync_wrapped_call(sync_func, "test_event", 5)
        assert result == 10
        assert analytics.call_counts == {}

    def test_sync_callback_errors_propagate_once(self, analytics: Analytics) -> None:
        """Propagate a callback error resembling an event loop error after one call."""
        callback_error = RuntimeError("asyncio.run() cannot be called from a running event loop")
        callback = MagicMock(side_effect=callback_error)

        with pytest.raises(RuntimeError) as raised:
            analytics.execute_sync_wrapped_call(callback, "test_event")

        assert raised.value is callback_error
        callback.assert_called_once_with()
        assert sum(analytics.call_counts.values()) == 1


class TestTrackInstanceMethod:
    """Tests for track_instance_method decorator."""

    def test_track_instance_method_basic(self, analytics: Analytics) -> None:
        """Test tracking instance method (requires self.analytics on class)."""

        class MyClass:
            """Test helper class with analytics."""

            def __init__(self, analytics_inst: Analytics) -> None:
                self.analytics = analytics_inst

            @track_instance_method("method_event")
            def my_method(self, x: int) -> int:
                """Test method that doubles input."""
                return x * 2

        obj = MyClass(analytics)
        result = obj.my_method(5)
        assert result == 10
        assert analytics.call_counts.get("my_method", 0) > 0

    @pytest.mark.asyncio
    async def test_track_instance_method_async(self, analytics: Analytics) -> None:
        """Test tracking async instance method."""

        class MyClass:
            """Test helper class with async method."""

            def __init__(self, analytics_inst: Analytics) -> None:
                self.analytics = analytics_inst

            @track_instance_method("async_method_event")
            async def my_async_method(self, x: int) -> int:
                """Test async method that triples input."""
                await asyncio.sleep(0.01)
                return x * 3

        obj = MyClass(analytics)
        result = await obj.my_async_method(5)
        assert result == 15


class TestTrackInstanceMethodFallback:
    """Tests for track_instance_method when analytics is missing."""

    def test_sync_fallback_when_analytics_is_none(self) -> None:
        """Sync decorated method runs without analytics, logs error."""
        from core.analytics_decorator import track_instance_method

        class NoAnalytics:
            """Class without analytics attribute."""

            error_logger = MagicMock(spec=logging.Logger)

            @track_instance_method("test_event")
            def compute(self, x: int) -> int:
                """Double input."""
                return x * 2

        obj = NoAnalytics()
        result = obj.compute(7)
        assert result == 14
        obj.error_logger.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_fallback_when_analytics_is_none(self) -> None:
        """Async decorated method runs without analytics, logs error."""
        from core.analytics_decorator import track_instance_method

        class NoAnalytics:
            """Class without analytics attribute."""

            error_logger = MagicMock(spec=logging.Logger)

            @track_instance_method("test_event")
            async def compute(self, x: int) -> int:
                """Triple input."""
                return x * 3

        obj = NoAnalytics()
        result = await obj.compute(5)
        assert result == 15
        obj.error_logger.error.assert_called_once()

    def test_sync_fallback_uses_null_logger_when_no_error_logger(self) -> None:
        """Sync fallback uses _null_logger when error_logger is absent."""
        from core.analytics_decorator import track_instance_method

        class Bare:
            """Class with neither analytics nor error_logger."""

            @track_instance_method("test_event")
            def compute(self, x: int) -> int:
                """Double input."""
                return x * 2

        obj = Bare()
        result = obj.compute(3)
        assert result == 6

    def test_get_analytics_rejects_magicmock(self) -> None:
        """_get_analytics returns None for MagicMock analytics."""
        from core.analytics_decorator import _get_analytics

        instance = MagicMock()
        instance.analytics = MagicMock()
        result = _get_analytics(instance, "execute_sync_wrapped_call")
        assert result is None


class TestStandaloneNullLogger:
    """Tests for standalone _null_logger in analytics_decorator."""

    def test_null_logger_returns_logger_with_handler(self) -> None:
        """_null_logger returns a logger with NullHandler attached."""
        from core.analytics_decorator import _null_logger

        logger = _null_logger()
        assert isinstance(logger, logging.Logger)
        assert any(isinstance(h, logging.NullHandler) for h in logger.handlers)

    def test_null_logger_is_idempotent(self) -> None:
        """Calling _null_logger twice does not duplicate handlers."""
        from core.analytics_decorator import _null_logger

        logger1 = _null_logger()
        handler_count = len(logger1.handlers)
        logger2 = _null_logger()
        assert logger2 is logger1
        assert len(logger2.handlers) == handler_count


class TestGetStats:
    """Tests for get_stats method."""

    def test_get_stats_empty(self, analytics: Analytics) -> None:
        """Test get_stats with no events returns summary structure."""
        stats = analytics.get_stats()
        # Returns summary dict with zero values when empty
        assert "total_calls" in stats
        assert stats["total_calls"] == 0

    def test_get_stats_with_events(self, analytics: Analytics) -> None:
        """Test get_stats returns correct statistics."""

        @analytics.track("fast_event")
        def fast_func() -> None:
            """Test helper function."""

        # Call multiple times
        for _ in range(5):
            fast_func()

        stats = analytics.get_stats()
        assert stats["total_calls"] == 5
        assert stats["function_count"] >= 1
        assert "avg_duration" in stats


class TestLogSummary:
    """Tests for log_summary method."""

    def test_log_summary_empty(self, analytics: Analytics) -> None:
        """Test log_summary with no events doesn't crash."""
        analytics.log_summary()
        # Should complete without error

    def test_log_summary_with_events(self, analytics: Analytics, loggers: LoggerContainer) -> None:
        """Test log_summary logs statistics."""

        @analytics.track("tracked_event")
        def tracked_func() -> None:
            """Test helper function."""

        tracked_func()
        analytics.log_summary()

        # Console logger should have been called (via fixture mock)
        cast(MagicMock, loggers.console).info.assert_called()


class TestClearOldEvents:
    """Tests for clear_old_events method."""

    def test_clear_old_events_empty(self, analytics: Analytics) -> None:
        """Test clear_old_events with empty events list."""
        removed = analytics.clear_old_events()
        assert removed == 0

    def test_clear_old_events_with_tracked_events_compact_mode(self, loggers: LoggerContainer) -> None:
        """Test clearing events in compact_time mode."""
        # Enable compact_time mode
        compact_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 1000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": True,
            },
        )
        analytics = Analytics(compact_config, loggers)

        @analytics.track("test_event")
        def test_func() -> None:
            """Test helper function."""

        # Generate many events to trigger count-based pruning
        for _ in range(2500):
            test_func()

        # Events should exist
        assert len(analytics.events) > 0

        # In compact_time mode, uses count-based pruning
        removed = analytics.clear_old_events()

        # Should return number removed
        assert isinstance(removed, int)
        assert removed >= 0


class TestMergeWith:
    """Tests for merge_with method."""

    def test_merge_with_combines_events(self, config: AppConfig, loggers: LoggerContainer) -> None:
        """Test merging two Analytics instances."""
        analytics1 = Analytics(config, loggers)
        analytics2 = Analytics(config, loggers)

        @analytics1.track("event1")
        def func1() -> None:
            """Test helper function."""

        @analytics2.track("event2")
        def func2() -> None:
            """Test helper function."""

        func1()
        func2()

        events_before = len(analytics1.events)
        analytics1.merge_with(analytics2)

        # Events from analytics2 should be added
        assert len(analytics1.events) >= events_before

    @pytest.mark.unit
    def test_merge_warns_when_events_dropped(self, loggers: LoggerContainer) -> None:
        small_cap_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 5,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": False,
            },
        )
        analytics1 = Analytics(small_cap_config, loggers)
        analytics2 = Analytics(small_cap_config, loggers)

        # Fill analytics1 to capacity
        for i in range(5):
            analytics1.events.append(
                {"Function": f"f{i}", "Event Type": "e", "Start Time": "0", "End Time": "0", "Duration (s)": 0.1, "Success": True}
            )

        # Add events to analytics2 that will be dropped on merge
        for i in range(3):
            analytics2.events.append(
                {"Function": f"g{i}", "Event Type": "e", "Start Time": "0", "End Time": "0", "Duration (s)": 0.1, "Success": True}
            )

        analytics1.merge_with(analytics2)

        # cap = max(0, 5 - 5) = 0, so all 3 events are dropped
        cast(MagicMock, loggers.console).warning.assert_any_call(
            "Dropped %s events during merge due to max_events=%s limit",
            3,
            5,
        )

    def test_merge_with_combines_counts(self, config: AppConfig, loggers: LoggerContainer) -> None:
        """Test that counts are combined correctly."""
        analytics1 = Analytics(config, loggers)
        analytics2 = Analytics(config, loggers)

        @analytics1.track("shared_event")
        def func_a() -> None:
            """Test helper function."""

        @analytics2.track("shared_event")
        def func_b() -> None:
            """Test helper function."""

        func_a()
        func_a()  # Call twice
        func_b()

        # Both track same function name
        analytics2.call_counts["func_a"] = analytics2.call_counts.pop("func_b", 0)
        analytics2.success_counts["func_a"] = analytics2.success_counts.pop("func_b", 0)

        initial_count = analytics1.call_counts.get("func_a", 0)
        analytics1.merge_with(analytics2)

        # Count should be combined
        assert analytics1.call_counts.get("func_a", 0) >= initial_count


class TestGenerateReports:
    """Tests for generate_reports method."""

    def test_generate_reports_creates_files(self, loggers: LoggerContainer, tmp_path: Path) -> None:
        """Test that generate_reports creates report files."""
        report_config = create_test_app_config(logs_base_dir=str(tmp_path))
        analytics = Analytics(report_config, loggers)

        @analytics.track("report_event")
        def test_func() -> None:
            """Test helper function."""

        test_func()

        analytics.generate_reports()

        report_dir = tmp_path / "analytics"
        assert report_dir.exists(), "generate_reports should create report directory"

    def test_generate_reports_disabled_analytics(self, disabled_analytics: Analytics) -> None:
        """Test generate_reports does nothing when analytics disabled."""
        # Should not raise
        disabled_analytics.generate_reports()


class TestDurationSymbol:
    """Tests for _get_duration_symbol method."""

    def test_fast_duration(self, analytics: Analytics) -> None:
        """Test fast duration symbol."""
        symbol = analytics._get_duration_symbol(1.0)  # Under short_max (2)
        assert symbol == Analytics._FAST

    def test_medium_duration(self, analytics: Analytics) -> None:
        """Test medium duration symbol."""
        symbol = analytics._get_duration_symbol(3.0)  # Between short_max and medium_max
        assert symbol == Analytics._MEDIUM

    def test_slow_duration(self, analytics: Analytics) -> None:
        """Test slow duration symbol."""
        symbol = analytics._get_duration_symbol(8.0)  # Between medium_max and long_max
        assert symbol == Analytics._SLOW

    def test_very_slow_duration(self, analytics: Analytics) -> None:
        """Test very slow duration (beyond long_max)."""
        symbol = analytics._get_duration_symbol(15.0)  # Beyond long_max
        assert symbol == Analytics._SLOW


class TestGcCollection:
    """Tests for GC collection behavior."""

    def test_gc_collection_threshold(self, loggers: LoggerContainer) -> None:
        """Test that GC collection happens after threshold."""
        gc_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 10000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": False,
                "enable_gc_collect": True,
            },
        )
        analytics = Analytics(gc_config, loggers)

        @analytics.track("gc_event")
        def simple_func() -> None:
            """Test helper function."""

        # Call enough times to trigger GC threshold
        for _ in range(Analytics.GC_COLLECTION_THRESHOLD + 1):
            simple_func()

        with patch("gc.collect") as mock_gc:
            analytics.generate_reports()
            mock_gc.assert_called()


class TestNullLogger:
    """Tests for _null_logger property."""

    def test_null_logger_returns_logger(self, analytics: Analytics) -> None:
        """Test _null_logger returns a valid logger."""
        null_logger = analytics._null_logger()
        assert isinstance(null_logger, logging.Logger)
        # Should be able to log without error
        null_logger.info("test message")


class TestGetFuncName:
    """Tests for tracked function name handling."""

    def test_regular_function_has_name(self, analytics: Analytics) -> None:
        """Test that regular function names are tracked."""

        @analytics.track("test_event")
        def sample_func() -> None:
            """Sample function for testing."""

        sample_func()
        assert "sample_func" in analytics.call_counts

    def test_lambda_function(self, analytics: Analytics) -> None:
        """Test that lambda names are tracked."""
        my_lambda = lambda x: x * 2  # noqa: E731
        wrapped = analytics.track("test_event")(my_lambda)
        wrapped(2)
        assert "<lambda>" in analytics.call_counts

    def test_callable_without_name(self, analytics: Analytics) -> None:
        """Test callable without __name__ is tracked via repr."""

        class CallableWithoutName:
            """Callable object without __name__ attribute."""

            def __call__(self) -> None:
                """Make it callable."""

            def __repr__(self) -> str:
                """Custom repr."""
                return "CustomCallable()"

        obj = CallableWithoutName()
        wrapped = analytics.track("test_event")(obj)
        wrapped()
        assert "CustomCallable()" in analytics.call_counts

    def test_method_has_name(self, analytics: Analytics) -> None:
        """Test that method names are tracked."""

        class MyClass:
            """Test class with method."""

            def my_method(self) -> None:
                """Test method."""

        wrapped = analytics.track("test_event")(MyClass().my_method)
        wrapped()
        assert "my_method" in analytics.call_counts


class TestLogEventTimestampUTC:
    """Tests that log_event (via _record_function_call) produces UTC-aware timestamps."""

    def test_compact_time_timestamps_use_utc(self, loggers: LoggerContainer) -> None:
        """Verify compact_time=True branch formats timestamps via UTC-aware fromtimestamp."""
        compact_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 1000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": True,
            },
        )
        analytics = Analytics(compact_config, loggers)

        now = time.time()
        call_info = CallInfo(func_name="test_func", event_type="test", success=True)
        timing_info = TimingInfo(start=now, end=now + 0.5, duration=0.5, overhead=0.0)
        analytics._record_function_call(call_info, timing_info)

        assert len(analytics.events) == 1
        event = analytics.events[0]
        # compact_time uses "%H:%M:%S" format
        expected_start = datetime.fromtimestamp(now, tz=UTC).strftime("%H:%M:%S")
        assert event["Start Time"] == expected_start

    def test_full_time_timestamps_use_utc(self, loggers: LoggerContainer) -> None:
        """Verify compact_time=False branch formats timestamps via UTC-aware fromtimestamp."""
        full_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 1000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": False,
            },
        )
        analytics = Analytics(full_config, loggers)

        now = time.time()
        call_info = CallInfo(func_name="test_func", event_type="test", success=True)
        timing_info = TimingInfo(start=now, end=now + 1.0, duration=1.0, overhead=0.0)
        analytics._record_function_call(call_info, timing_info)

        assert len(analytics.events) == 1
        event = analytics.events[0]
        # full format uses "%Y-%m-%d %H:%M:%S"
        expected_start = datetime.fromtimestamp(now, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
        assert event["Start Time"] == expected_start


class TestClearOldEventsUTCAware:
    """Tests that clear_old_events performs UTC-aware datetime comparison."""

    def test_clear_old_events_removes_old_in_full_time_mode(self, loggers: LoggerContainer) -> None:
        """Verify clear_old_events date-based pruning works with UTC-aware timestamps."""
        full_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 1000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": False,
            },
        )
        analytics = Analytics(full_config, loggers)

        time_format = "%Y-%m-%d %H:%M:%S"
        # Create an old event (30 days ago) and a recent event (1 hour ago)
        old_time = (datetime.now(UTC) - timedelta(days=30)).strftime(time_format)
        recent_time = (datetime.now(UTC) - timedelta(hours=1)).strftime(time_format)

        analytics.events = [
            {
                "Function": "old_func",
                "Event Type": "test",
                "Start Time": old_time,
                "End Time": old_time,
                "Duration (s)": 0.1,
                "Success": True,
            },
            {
                "Function": "recent_func",
                "Event Type": "test",
                "Start Time": recent_time,
                "End Time": recent_time,
                "Duration (s)": 0.2,
                "Success": True,
            },
        ]

        removed = analytics.clear_old_events(days=7)
        assert removed == 1
        assert len(analytics.events) == 1
        assert analytics.events[0]["Function"] == "recent_func"

    def test_clear_old_events_keeps_all_recent(self, loggers: LoggerContainer) -> None:
        """Verify clear_old_events keeps all events within the retention window."""
        full_config = create_test_app_config(
            analytics={
                "enabled": True,
                "max_events": 1000,
                "duration_thresholds": {"short_max": 2, "medium_max": 5, "long_max": 10},
                "compact_time": False,
            },
        )
        analytics = Analytics(full_config, loggers)

        time_format = "%Y-%m-%d %H:%M:%S"
        recent_time = (datetime.now(UTC) - timedelta(hours=2)).strftime(time_format)

        analytics.events = [
            {
                "Function": "func_a",
                "Event Type": "test",
                "Start Time": recent_time,
                "End Time": recent_time,
                "Duration (s)": 0.1,
                "Success": True,
            },
            {
                "Function": "func_b",
                "Event Type": "test",
                "Start Time": recent_time,
                "End Time": recent_time,
                "Duration (s)": 0.2,
                "Success": True,
            },
        ]

        removed = analytics.clear_old_events(days=7)
        assert removed == 0
        assert len(analytics.events) == 2
