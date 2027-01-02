import logging
from unittest.mock import Mock, patch

from web_ui.app import _probe_connection


def test_probe_does_not_echo_raw_body():
    client = Mock(base_url="https://synthetic.invalid")
    client._request_with_retry.return_value = Mock(status_code=500, text="dummyMarker")
    ok, detail = _probe_connection(client)
    assert not ok and "500" in detail and "dummyMarker" not in detail


def test_repeated_setup(tmp_path):
    from src.sync_engine import setup_logging

    root = logging.Logger("offline")
    try:
        with (
            patch("logging.getLogger", return_value=root),
            patch("src.sync_engine.datetime") as clock,
        ):
            clock.now.return_value.strftime.return_value = "20270102T000000"
            for _ in range(2):
                setup_logging("INFO", str(tmp_path))
        assert len(root.handlers) == 2
    finally:
        for handler in root.handlers:
            handler.close()
