# Windows portable entry point

The distribution has this structure:

```
DayanSyncMonitor.exe
runtime/pythonw.exe
runtime/python.exe
runtime/python312._pth
app/portable_entry.py
app/app.py
```

Copy `packaging/portable_entry.py` to `app/portable_entry.py`. The isolated
Python runtime's `._pth` must include `../app` and its packaged dependency
directory. The launcher resolves both paths from its own executable, so it
does not require a Python installation, PATH changes, registration or an
administrator account. It does not use the current working directory to
choose a Python interpreter.

The launcher is a Windows x64 GUI executable. It forwards the original
Windows command-line tail without rebuilding argument quoting. It waits for
the Python child process and returns the child's exit code.

Startup and application logs are written below
`%LOCALAPPDATA%\Dayan\DayanSyncMonitor\logs`; the installation directory can
be read-only. The Python wrapper initializes UTF-8 stdout/stderr before
importing the application, since `pythonw.exe` may otherwise expose `None`
streams. Unhandled exceptions write a traceback and display the log path.
`DAYANSYNCMONITOR_NONINTERACTIVE=1` suppresses error dialogs for unattended
verification. The normal `--smoke-test`, `--help` and `--version` paths also
avoid wrapper exception dialogs.

Build with a MinGW-w64 x64 compiler:

```bash
x86_64-w64-mingw32-gcc -std=c11 -Wall -Wextra -Werror -O2 -s \
  -municode -mwindows -static -static-libgcc \
  packaging/windows_launcher.c -lshell32 -o DayanSyncMonitor.exe
```

The resulting launcher imports only Windows system libraries; it does not
require MinGW runtime DLLs. This launcher is separate from the bundled Qt
and Python dependencies.

Validation performed for this source: cross compilation with GCC 13-posix;
real PE execution under Wine 9.0; a child executable verified Chinese and
space-containing installation paths, Unicode arguments, embedded quotes,
trailing backslashes and exact exit-code forwarding. Python wrapper tests
verified UTF-8 logs, successful launch and failure exit codes. Wine tests
are compatibility checks, not a native Windows desktop test.
