"""Check how MockLogger records messages for its test callers."""

from __future__ import annotations

import logging

from tests.mocks.csv_mock import MockLogger


class _DeferredMessage:
    def __str__(self) -> str:
        return "Track %s"


def test_mock_logger_formats_object_messages_across_levels() -> None:
    logger = MockLogger()
    message = _DeferredMessage()

    logger.log(logging.DEBUG, message, "debug")
    logger.info(message, "info")
    logger.log(logging.WARNING, message, "warning")
    logger.error(message, "error")
    logger.log(logging.CRITICAL, message, "critical")
    logger.exception(message, "exception")

    assert logger.debug_messages == ["Track debug"]
    assert logger.info_messages == ["Track info"]
    assert logger.warning_messages == ["Track warning"]
    assert logger.error_messages == ["Track error", "Track exception"]
    assert logger.critical_messages == ["Track critical"]
    assert logger.exception_messages == ["Track exception"]


def test_mock_logger_preserves_message_and_arguments_when_formatting_fails() -> None:
    logger = MockLogger()
    message = _DeferredMessage()

    logger.info(message)
    logger.info(message, "first", "second")

    assert logger.info_messages == ["Track %s", "Track %s ('first', 'second')"]
