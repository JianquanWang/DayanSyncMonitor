"""Cross-platform launcher and explicit, project-local dependency installation."""
from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import venv


ROOT = Path(__file__).resolve().parent
MINIMUM_PYTHON = (3, 10)


def venv_python(root: Path = ROOT) -> Path:
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def require_supported_python() -> None:
    if sys.version_info < MINIMUM_PYTHON:
        raise RuntimeError("DayanSyncMonitor requires Python 3.10 or newer.")


def run_application(arguments: list[str]) -> int:
    require_supported_python()
    if importlib.util.find_spec("PyQt6") is None:
        script = "setup.bat" if os.name == "nt" else "./setup.sh"
        raise RuntimeError(f"PyQt6 is not installed for {sys.executable}. Run {script} first.")
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    return subprocess.call([sys.executable, str(ROOT / "app.py"), *arguments], cwd=ROOT, env=env)


def install_dependencies(*, development: bool = False, build: bool = False, ocr: bool = False) -> int:
    require_supported_python()
    target = ROOT / ".venv"
    try:
        if not venv_python().is_file():
            venv.EnvBuilder(with_pip=True).create(target)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(
            "Could not create the project virtual environment. "
            "On Ubuntu, install python3-venv (sudo apt install python3-venv), "
            "then run setup.sh again. On Windows, install a complete Python distribution. "
            f"Details: {exc}"
        ) from exc
    python = venv_python()
    requirements = [ROOT / "requirements.txt"]
    if development:
        requirements.append(ROOT / "requirements-dev.txt")
    if build:
        requirements.append(ROOT / "requirements-build.txt")
    if ocr:
        requirements.append(ROOT / "requirements-ocr.txt")
    command = [str(python), "-m", "pip", "install", "--disable-pip-version-check"]
    for requirement in requirements:
        command.extend(["-r", str(requirement)])
    subprocess.check_call(command, cwd=ROOT)
    subprocess.check_call([
        str(python), "-c",
        "from PyQt6.QtCore import QT_VERSION_STR; "
        "from PyQt6.QtGui import QImageReader; "
        "assert b'jpeg' in QImageReader.supportedImageFormats(), 'Qt JPEG plugin is unavailable'; "
        "print('DayanSyncMonitor dependencies ready; Qt ' + QT_VERSION_STR)",
    ], cwd=ROOT)
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="DayanSyncMonitor setup and launcher")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Start the application without installing dependencies")
    run.add_argument("arguments", nargs=argparse.REMAINDER)
    setup = sub.add_parser("setup", help="Create .venv and install application dependencies")
    setup.add_argument("--dev", action="store_true", help="Also install test dependencies")
    setup.add_argument("--build", action="store_true", help="Also install native executable build dependencies")
    setup.add_argument("--ocr", action="store_true", help="Also install offline photographed-clock OCR")
    # Application options (including --help) must be forwarded byte-for-byte in
    # their original order, rather than parsed as bootstrap options.
    args = parser.parse_args(arguments[:1] if arguments[:1] == ["run"] else arguments)
    try:
        if args.command == "run":
            return run_application(arguments[1:])
        return install_dependencies(development=args.dev, build=args.build, ocr=args.ocr)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"DayanSyncMonitor: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
