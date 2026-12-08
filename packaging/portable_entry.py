"""Entry point for the isolated Windows portable Python runtime."""
from __future__ import annotations

import ctypes
from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import traceback


def _log_stream():
    base = Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir())
    failure = None
    for root in dict.fromkeys((base, Path(tempfile.gettempdir()))):
        try:
            folder = root / 'Dayan' / 'DayanSyncMonitor' / 'logs'
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / ('application-' + datetime.now().strftime('%Y%m%d-%H%M%S') + f'-{os.getpid()}.log')
            return path, path.open('a', encoding='utf-8', buffering=1)
        except OSError as exc:
            failure = exc
    raise RuntimeError('Unable to create the user application log file') from failure


def main() -> int:
    sys.dont_write_bytecode = True
    sys._dayan_portable_root = Path(__file__).resolve().parent.parent
    path, stream = _log_stream()
    # pythonw may initialize these streams to None even with inherited Windows
    # handles. Initialize them before Qt or any application module is imported.
    console = (os.environ.get('DAYANSYNCMONITOR_CONSOLE') == '1' and
               sys.stdout is not None and sys.stderr is not None)
    if not console:
        sys.stdout = sys.stderr = stream
    sys.__stdout__ = sys.__stderr__ = stream
    print('DayanSyncMonitor portable startup')
    print('Python ' + sys.version.split()[0] + '; platform ' + sys.platform)
    interactive = (os.environ.get('DAYANSYNCMONITOR_NONINTERACTIVE') != '1' and
                   '--smoke-test' not in sys.argv and '--help' not in sys.argv and '--version' not in sys.argv)

    def report_exception(exc_type, value, tb):
        traceback.print_exception(exc_type, value, tb, file=stream)
        stream.flush()
        if console:
            traceback.print_exception(exc_type, value, tb, file=sys.stderr)
        if interactive and sys.platform == 'win32':
            ctypes.windll.user32.MessageBoxW(None,
                'DayanSyncMonitor encountered an error.\n\nLog file:\n' + str(path),
                'DayanSyncMonitor', 0x10)

    sys.excepthook = report_exception
    try:
        from app import main as application_main
        return int(application_main() or 0)
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=stream)
        return 1
    except KeyboardInterrupt:
        return 130
    except BaseException:
        report_exception(*sys.exc_info())
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
