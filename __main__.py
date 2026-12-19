"""Entry point.

    python -m sans_sequencer [sequence.sansseq.json]
        Start the sequencer. If a previous session crashed during a run, it
        offers to continue that run.

    python -m sans_sequencer --supervise [sequence.sansseq.json]
        Start the sequencer under a watchdog: if it crashes (exits abnormally),
        it is restarted and continues the interrupted run automatically after a
        30 s countdown -- provided the DAE run that was counting is still
        running; otherwise it asks what to do. Use this for unattended running.

Other options:
    --auto-recover   continue an interrupted run automatically (countdown) at start-up
    --no-recover     do not look for an interrupted run at start-up
"""
from __future__ import annotations

import multiprocessing
import subprocess
import sys
import time
import traceback

MAX_RESTARTS = 5
RESTART_WINDOW_SECONDS = 30 * 60
RESTART_DELAY_SECONDS = 3


def _install_crash_log() -> None:
    """Uncaught exceptions also go to <recovery dir>/crash.log."""
    from . import recovery

    previous = sys.excepthook

    def hook(exc_type, exc, tb) -> None:
        try:
            with open(recovery.recovery_dir() / "crash.log", "a", encoding="utf-8") as f:
                f.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
                f.write("".join(traceback.format_exception(exc_type, exc, tb)))
        except OSError:
            pass
        previous(exc_type, exc, tb)

    sys.excepthook = hook


def supervise(args) -> int:
    """Run the GUI in a child process and restart it after a crash."""
    restarts = []
    child_args = list(args)
    while True:
        started = time.time()
        code = subprocess.call([sys.executable, "-m", "sans_sequencer", *child_args])
        if code == 0:
            return 0
        now = time.time()
        restarts = [t for t in restarts if now - t < RESTART_WINDOW_SECONDS] + [now]
        print(f"[sans_sequencer supervisor] sequencer exited with code {code} after "
              f"{now - started:.0f} s", file=sys.stderr)
        if len(restarts) > MAX_RESTARTS:
            print(f"[sans_sequencer supervisor] more than {MAX_RESTARTS} crashes in "
                  f"{RESTART_WINDOW_SECONDS // 60} min: giving up", file=sys.stderr)
            return code
        time.sleep(RESTART_DELAY_SECONDS)
        # the interrupted run (and its sequence) comes from the checkpoint, not the file
        child_args = [a for a in args if a.startswith("-")] + ["--auto-recover"]


def main(argv=None) -> int:
    multiprocessing.freeze_support()
    argv = list(sys.argv if argv is None else argv)
    options = [a for a in argv[1:] if a.startswith("--")]
    files = [a for a in argv[1:] if not a.startswith("--")]

    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from .ui.main_window import APP_NAME, MainWindow

    _install_crash_log()
    recover = "auto" if "--auto-recover" in options else ("off" if "--no-recover" in options else "ask")
    app = QApplication.instance() or QApplication(argv[:1])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("ISIS")
    window = MainWindow(recover=recover)
    window.show()
    if files:
        # after the start-up recovery check; skipped if that restored a run or unsaved edits
        QTimer.singleShot(0, lambda: None if window.is_dirty else window.open_sequence(files[0]))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
