"""Entry point for ``pythonw -m hippo_gui``.

Everything with side effects stays inside ``main()``: the Realtime client's
audio worker uses multiprocessing ``spawn`` and re-imports this module in the
child, so the ``__main__`` guard keeps a second GUI from starting.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _configure_streams(logs_dir: Path) -> None:
    """Under pythonw stdout/stderr are None; send them to log files instead."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    for attr, filename in (("stdout", "hippo-gui.out.log"), ("stderr", "hippo-gui.err.log")):
        stream = getattr(sys, attr)
        if stream is None:
            setattr(sys, attr, open(logs_dir / filename, "a", encoding="utf-8", buffering=1))
            continue
        try:
            # Launcher redirection gives a block-buffered file; keep it line-buffered and UTF-8.
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except Exception:
            pass


def _configure_logging(logs_dir: Path) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(logs_dir / "hippo-gui.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    def log_uncaught(exc_type: type[BaseException], exc: BaseException, tb: object) -> None:
        logging.getLogger("hippo_gui").error("Uncaught exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = log_uncaught


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Hippo desktop GUI")
    # Kept for backwards compatibility with older launchers. The desktop GUI
    # configures Hippo in-process and no longer needs a browser workbench server.
    parser.add_argument(
        "--api-url",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--api-token",
        default=None,
        help=argparse.SUPPRESS,
    )
    args, _unknown = parser.parse_known_args(argv)
    return args


def main() -> int:
    root = PROJECT_ROOT
    logs_dir = root / "logs"
    _configure_streams(logs_dir)
    _configure_logging(logs_dir)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication

    from hippo_gui.backend import LocalBackend
    from hippo_gui.engine import Engine
    from hippo_gui.window import MainWindow, make_app_icon

    _parse_args(sys.argv[1:])
    logging.getLogger("hippo_gui").info("Starting Hippo desktop GUI (in-process config)")

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 10))
    app.setApplicationDisplayName("Hippo")
    app.setWindowIcon(make_app_icon())

    # Opt-in M0 measurement probe. It does nothing unless HIPO_GUI_LAG_FILE is set.
    from hippo_gui.lag_probe import install_from_env

    # Keep a reference for the whole app lifetime; a dropped probe stops ticking.
    probe = install_from_env(app)
    if probe is not None:
        app._hippo_lag_probe = probe

    backend = LocalBackend(root)
    engine = Engine(root)
    window = MainWindow(engine, backend)
    app.aboutToQuit.connect(engine.stop)
    app.aboutToQuit.connect(backend.close)
    window.show()
    engine.start()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
