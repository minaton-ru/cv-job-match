import logging
from pathlib import Path

import pytest

from cv_job_match.constants import PACKAGE_LOGGER_NAME
from cv_job_match.utils.logger import configure_console_logging, configure_file_logging


def test_connection_debug_follows_service_level(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = logging.getLogger(PACKAGE_LOGGER_NAME)
    connection = logging.getLogger("httpcore.connection")
    original_levels = service.level, connection.level
    original_propagation = connection.propagate
    debug_path = tmp_path / "debug.log"
    info_path = tmp_path / "info.log"
    file_handler = configure_file_logging("DEBUG", debug_path)
    console_handler = configure_console_logging()
    try:
        connection.debug("connect_tcp.started")
        file_handler = configure_file_logging("INFO", info_path)
        connection.debug("start_tls.started")
        service.info("Request complete")

        debug_log = debug_path.read_text()
        info_log = info_path.read_text()
        console = capsys.readouterr().err
        assert debug_log.count("httpcore.connection: connect_tcp.started") == 1
        assert console.count("httpcore.connection: connect_tcp.started") == 1
        assert "start_tls.started" not in info_log + console
        assert "Request complete" in info_log
        assert "Request complete" in console
        assert "Request complete" not in debug_log
    finally:
        for target, level in zip((service, connection), original_levels, strict=True):
            target.removeHandler(file_handler)
            target.removeHandler(console_handler)
            target.setLevel(level)
        connection.propagate = original_propagation
        file_handler.close()
        console_handler.close()
