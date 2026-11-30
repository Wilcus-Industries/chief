"""The daemon's log format: one JSON object per line."""

import json
import logging
import sys
from datetime import datetime, timedelta

from chief.jsonlog import JsonFormatter


def _record(msg: str, *args: object) -> logging.LogRecord:
    return logging.LogRecord(
        "chief.test", logging.WARNING, __file__, 1, msg, args, None
    )


def test_record_is_one_json_line_with_the_core_fields() -> None:
    line = JsonFormatter().format(_record("saw %d\nthings", 2))

    assert "\n" not in line
    entry = json.loads(line)
    assert entry["level"] == "WARNING"
    assert entry["logger"] == "chief.test"
    assert entry["msg"] == "saw 2\nthings"
    assert datetime.fromisoformat(entry["ts"]).utcoffset() == timedelta(0)
    assert "exc" not in entry


def test_exception_traceback_stays_on_the_same_line() -> None:
    record = _record("failed")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        record.exc_info = sys.exc_info()
    line = JsonFormatter().format(record)

    assert "\n" not in line
    exc = json.loads(line)["exc"]
    assert "Traceback" in exc
    assert "RuntimeError: boom" in exc
