#!/usr/bin/env python3
"""Build a native Windows or Linux executable on that same operating system."""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def build_command(*, onefile: bool = False, output: Path | None = None) -> list[str]:
    destination = output.expanduser().resolve() if output else ROOT / "dist"
    command = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--name", "DayanSyncMonitor", "--windowed",
        "--onefile" if onefile else "--onedir",
        "--distpath", str(destination),
        "--workpath", str(ROOT / "build" / "pyinstaller"),
        "--specpath", str(ROOT / "build"),
        "--paths", str(ROOT),
    ]
    if importlib.util.find_spec('rapidocr_onnxruntime') is not None:
        command.extend(['--collect-all','rapidocr_onnxruntime'])
    command.append(str(ROOT/'app.py'))
    return command


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build DayanSyncMonitor for the current operating system")
    parser.add_argument("--onefile", action="store_true", help="Produce a single executable instead of a folder")
    parser.add_argument("--output", type=Path, help="Executable output directory (default: ./dist)")
    args = parser.parse_args(argv)
    if sys.platform not in ("win32", "linux"):
        parser.error("This project builds Windows and Linux distributions on their respective hosts.")
    if importlib.util.find_spec("PyInstaller") is None:
        print("Install build dependencies first: python -m pip install -r requirements-build.txt", file=sys.stderr)
        return 1
    command = build_command(onefile=args.onefile, output=args.output)
    try:
        subprocess.check_call(command, cwd=ROOT)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Build failed: {exc}", file=sys.stderr)
        return 1
    print("Built DayanSyncMonitor for this host. Build separately on the other target OS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
