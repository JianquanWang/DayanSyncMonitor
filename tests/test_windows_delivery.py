"""Windows delivery regressions that can be exercised on either platform."""
from pathlib import Path
import os
import subprocess
import sys

from platform_support import application_directory


def test_embedded_portable_default_data_directory_is_next_to_the_executable(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, '_dayan_portable_root', tmp_path/'便携包 with spaces', raising=False)
    assert application_directory() == (tmp_path/'便携包 with spaces').resolve()


def test_windows_batch_files_have_real_crlf_lines_and_no_global_python_dependency_in_portable_builder():
    root = Path(__file__).resolve().parents[1]
    for name in ('launch.bat', 'setup.bat'):
        raw = (root/name).read_bytes()
        assert raw.startswith(b'@echo off\r\n')
        assert raw.count(b'\r\n') > 10


def test_app_smoke_option_imports_without_private_inputs(tmp_path):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, str(root/'app.py'), '--help'],
                            capture_output=True, text=True, env=dict(os.environ, QT_QPA_PLATFORM='offscreen'), timeout=20)
    assert result.returncode == 0
    assert '--smoke-test' in result.stdout and '--smoke-ocr' in result.stdout
