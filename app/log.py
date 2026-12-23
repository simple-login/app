import json
import logging
from datetime import datetime, timezone

import coloredlogs
import sys
import time

from app import config

# this format allows clickable link to code source in PyCharm
_log_format = (
    "%(asctime)s - %(name)s - %(levelname)s - %(process)d - %(request_id)s"
    '"%(pathname)s:%(lineno)d" - %(funcName)s() - %(message_id)s - %(message)s'
)

# attributes present on every LogRecord, used to detect "extra" fields
_STANDARD_RECORD_ATTRS = set(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()
) | {"message", "asctime", "request_id", "request_id_value", "message_id"}


class JsonFormatter(logging.Formatter):
    """Format each log record as a single-line JSON object"""

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "process": record.process,
            "pathname": record.pathname,
            "lineno": record.lineno,
            "function": record.funcName,
        }
        request_id = getattr(record, "request_id_value", "")
        if request_id:
            data["request_id"] = request_id
        message_id = getattr(record, "message_id", "")
        if message_id:
            data["message_id"] = message_id

        # fields passed via `extra={...}`
        for key, value in record.__dict__.items():
            if key not in _STANDARD_RECORD_ATTRS and key not in data:
                data[key] = value

        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            data["stack_info"] = self.formatStack(record.stack_info)

        return json.dumps(data, default=str)


def _build_formatter() -> logging.Formatter:
    if config.LOG_FORMAT == "json":
        return JsonFormatter()
    formatter = logging.Formatter(_log_format)
    formatter.converter = time.gmtime
    return formatter


# used to keep track of an email lifecycle
_MESSAGE_ID = ""


def set_message_id(message_id):
    global _MESSAGE_ID
    LOG.d("set message_id %s", message_id)
    _MESSAGE_ID = message_id


class EmailHandlerFilter(logging.Filter):
    """automatically add message-id to keep track of an email processing"""

    def filter(self, record):
        message_id = self.get_message_id()
        record.message_id = message_id if message_id else ""
        return True

    def get_message_id(self):
        return _MESSAGE_ID


class RequestIdFilter(logging.Filter):
    """automatically add request-id to keep track of a request"""

    def filter(self, record):
        from flask import g, has_request_context

        request_id = ""
        if has_request_context() and hasattr(g, "request_id"):
            ctx_request_id = getattr(g, "request_id")
            if ctx_request_id:
                request_id = str(ctx_request_id)
        record.request_id_value = request_id
        record.request_id = f"{request_id} - " if request_id else ""
        return True


def _get_console_handler():
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(_build_formatter())

    return console_handler


def _get_logger(name) -> logging.Logger:
    logger = logging.getLogger(name)

    logger.setLevel(logging.DEBUG)

    # leave the handlers level at NOTSET so the level checking is only handled by the logger
    logger.addHandler(_get_console_handler())

    logger.addFilter(EmailHandlerFilter())
    logger.addFilter(RequestIdFilter())

    # no propagation to avoid propagating to root logger
    logger.propagate = False

    # colored output only makes sense for the text format
    if config.COLOR_LOG and config.LOG_FORMAT != "json":
        coloredlogs.install(level="DEBUG", logger=logger, fmt=_log_format)

    return logger


print(">>> init logging <<<")

# Disable flask logs such as 127.0.0.1 - - [15/Feb/2013 10:52:22] "GET /index.html HTTP/1.1" 200
log = logging.getLogger("werkzeug")
log.disabled = True

# Set some shortcuts
logging.Logger.d = logging.Logger.debug
logging.Logger.i = logging.Logger.info
logging.Logger.w = logging.Logger.warning
logging.Logger.e = logging.Logger.exception

LOG = _get_logger(config.DB_CONN_NAME)
