"""The daemon's log format: one JSON object per line."""

import json
import logging
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    """Format a log record as a single-line JSON object.

    Keys: ``ts`` (ISO-8601 UTC), ``level``, ``logger``, ``msg``, and ``exc``
    (the formatted traceback) only when the record carries exception info.
    """

    def format(self, record: logging.LogRecord) -> str:
        """Render ``record`` as one JSON line.

        Args:
            record: The log record.

        Returns:
            The JSON text, with no raw newline in it.
        """
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        # json.dumps escapes newlines, so a multi-line message or traceback
        # still makes exactly one line per record.
        return json.dumps(entry, ensure_ascii=False)
