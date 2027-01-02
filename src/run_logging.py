"""Shared logging destinations for the sync CLI and web worker."""

import logging
import sys
from pathlib import Path
from threading import Lock

from sapsf_shared import logging_config

_setup_lock = Lock()


def configure(level: int, path: str, console_type: type[logging.StreamHandler]) -> None:
    root = logging.getLogger()
    with _setup_lock:
        root.setLevel(level)
        if not any(
            isinstance(h, console_type) and not isinstance(h, logging.FileHandler)
            for h in root.handlers
        ):
            console = console_type(sys.stdout)
            console.setLevel(max(level, logging.INFO))
            console.setFormatter(logging.Formatter("[%(levelname)s] %(name)s - %(message)s"))
            root.addHandler(console)
        if not any(
            isinstance(h, logging.FileHandler) and Path(h.baseFilename) == Path(path).absolute()
            for h in root.handlers
        ):
            file = logging.FileHandler(path, encoding="utf-8")
            file.setLevel(logging.DEBUG)
            file.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(name)s - %(message)s")
            )
            root.addHandler(file)
        if hasattr(logging_config, "protect_handlers"):
            logging_config.protect_handlers(root)
