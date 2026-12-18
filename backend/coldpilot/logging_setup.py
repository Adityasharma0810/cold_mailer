"""Structured JSON-lines logging confined to <root>/logs."""
from __future__ import annotations

import json
import logging
import logging.handlers
import sys

from .config import get_paths
from .util import utcnow


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": utcnow(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        extra = getattr(record, "extra_data", None)
        if isinstance(extra, dict):
            data.update(extra)
        return json.dumps(data, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    p = get_paths()
    root = logging.getLogger()
    if getattr(root, "_coldpilot_configured", False):
        return
    root.setLevel(level)
    fh = logging.handlers.RotatingFileHandler(p.log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(JsonFormatter())
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(JsonFormatter())
    sh.setLevel(logging.WARNING)
    root.addHandler(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    root._coldpilot_configured = True  # type: ignore[attr-defined]
