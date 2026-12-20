"""Logging setup that sends every log of the service to a rotating file.

Modules do not configure logging themselves. Each one creates its logger with
``logging.getLogger(__name__)``, and its records reach the file through the
package logger configured here. The separate ``httpcore.connection`` logger
shares the same handlers and level for TCP and TLS diagnostics.
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from cv_job_match.constants import (
    LOG_BACKUP_COUNT,
    LOG_FILE_NAME,
    LOG_FORMAT,
    LOG_MAX_BYTES,
    PACKAGE_LOGGER_NAME,
)

logger = logging.getLogger(__name__)
package_logger = logging.getLogger(PACKAGE_LOGGER_NAME)
connection_logger = logging.getLogger("httpcore.connection")


def configure_file_logging(
    log_level: str, log_path: Path = Path(LOG_FILE_NAME)
) -> RotatingFileHandler:
    """Send service and connection logs at or above ``log_level`` to a rotating file.

    The file is rotated when it reaches 10 MB, keeping a few older files.
    Calling this again replaces the previous file handler instead of adding a
    second one.

    Args:
        log_level: Lowest level written, such as ``DEBUG`` or ``INFO``.
        log_path: Path to the log file.

    Returns:
        The file handler attached to the package logger.
    """
    for old_handler in list(package_logger.handlers):
        if isinstance(old_handler, RotatingFileHandler):
            package_logger.removeHandler(old_handler)
            connection_logger.removeHandler(old_handler)
            old_handler.close()
    file_handler = RotatingFileHandler(
        log_path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    connection_logger.propagate = False
    for target in (package_logger, connection_logger):
        target.addHandler(file_handler)
        target.setLevel(log_level)
    logger.info("Logging to %s at level %s", log_path, log_level)
    return file_handler


def configure_console_logging() -> logging.StreamHandler:
    """Send service and connection logs to stderr at the configured file log level.

    The service calls this so that its logs appear in the container output.

    Returns:
        The console handler attached to the package logger.
    """
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setFormatter(logging.Formatter(LOG_FORMAT))
    for target in (package_logger, connection_logger):
        target.addHandler(console_handler)
    logger.info("Logging to stderr")
    return console_handler
