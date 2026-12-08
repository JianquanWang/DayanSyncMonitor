"""Assemble an offline Windows x64 bundle from hash-locked official binaries.

This packages Windows binaries without pretending to cross-compile Python/Qt.
Run the resulting portable_smoke.py with the actual Windows runtime afterwards.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parent
PYTHON_VERSION = '3.12.10'
PYTHON_SHA256 = '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3'
PYTHON_URL = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip'


def digest(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while block := stream.read(1024*1024):
            result.update(block)
    return result.hexdigest()


def extract(archive, destination, *, wheel=False):
    """Unpack wheel libs and metadata, rejecting path traversal and links."""
    with zipfile.ZipFile(archive) as source:
        if source.testzip() is not None:
            raise ValueError('ZIP CRC validation failed: '+str(archive))
        for info in source.infolist():
            part = PurePosixPath(info.filename)
            if part.is_absolute() or '..' in part.parts or '\\' in info.filename or ':' in info.filename:
                raise ValueError('Unsafe archive path: '+info.filename)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError('Links are not allowed in binary archives')
            if info.is_dir():
                continue
            parts = part.parts
            if wheel and parts[0].endswith('.data'):
                if len(parts) < 3 or parts[1] not in ('purelib', 'platlib'):
                    continue
                parts = parts[2:]
            target = destination.joinpath(*parts)
            if target.exists():
                raise ValueError('Duplicate archive target: '+str(target))
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(info) as src, target.open('xb') as out:
                shutil.copyfileobj(src, out)


def assemble(runtime_zip, wheels, launcher, destination):
    runtime_zip, wheels, launcher, destination = map(Path, (runtime_zip, wheels, launcher, destination))
    if destination.exists():
        raise FileExistsError('Output directory exists; choose a new directory')
    if digest(runtime_zip) != PYTHON_SHA256:
        raise ValueError('Official CPython 3.12.10 x64 embed SHA-256 mismatch')
    config = tomllib.loads((ROOT/'pyproject.toml').read_text())
    version = config['project']['version']
    locks = {}
    for line in (ROOT/'requirements-windows-lock.txt').read_text().splitlines():
        if line.strip() and not line.startswith('#'):
            match = re.fullmatch(r'([A-Za-z0-9_.-]+)==([^ ]+) --hash=sha256:([0-9a-f]{64})', line)
            if not match:
                raise ValueError('Malformed Windows wheel lock')
            name, ver, checksum = match.groups()
            locks[re.sub('[-_.]+', '_', name).lower()] = (ver, checksum)
    files = []
    import email
    for path in sorted(wheels.glob('*.whl')):
        platform = path.stem.rsplit('-', 1)[-1]
        if platform not in ('win_amd64', 'any'):
            raise ValueError('Only Windows x64 / pure Python wheels are accepted: '+path.name)
        with zipfile.ZipFile(path) as z:
            metadata = [n for n in z.namelist() if n.endswith('.dist-info/METADATA')]
            if len(metadata) != 1:
                raise ValueError('Wheel lacks unique package metadata')
            meta = email.message_from_bytes(z.read(metadata[0]))
        key = re.sub('[-_.]+', '_', meta['Name']).lower()
        checksum = digest(path)
        if key not in locks or locks[key] != (meta['Version'], checksum):
            raise ValueError('Wheel not in hash lock: '+path.name)
        files.append(dict(path=path, name=meta['Name'], version=meta['Version'], sha256=checksum))
    if {re.sub('[-_.]+', '_', f['name']).lower() for f in files} != set(locks):
        raise ValueError('Wheel directory must contain exactly the complete locked dependency set')
    if launcher.read_bytes()[:2] != b'MZ':
        raise ValueError('Launcher is not a Windows executable')
    destination.mkdir(parents=True)
    runtime, app = destination/'runtime', destination/'app'
    runtime.mkdir(); app.mkdir()
    extract(runtime_zip, runtime)
    library = runtime/'Lib/site-packages'
    for item in files:
        extract(item['path'], library, wheel=True)
    (runtime/'python312._pth').write_text('python312.zip\n.\nLib/site-packages\n../app\nimport site\n', encoding='utf-8')
    for module in config['tool']['setuptools']['py-modules']:
        shutil.copy2(ROOT/(module+'.py'), app/(module+'.py'))
    shutil.copy2(ROOT/'packaging/portable_entry.py', app/'portable_entry.py')
    shutil.copy2(launcher, destination/'DayanSyncMonitor.exe')
    shutil.copy2(ROOT/'requirements-windows-lock.txt', destination/'requirements-windows-lock.txt')
    for name in ('README.md', 'docs/ONE_CLICK_SYNC.md', 'docs/WINDOWS.md'):
        source = ROOT/name
        target = destination/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    # Ship the launcher source alongside the Python application source.
    shutil.copytree(ROOT/'packaging', destination/'packaging')
    batch = '@echo off\r\nsetlocal\r\npushd "%~dp0"\r\n"%~dp0DayanSyncMonitor.exe" %*\r\nset "DAYAN_EXIT_CODE=%errorlevel%"\r\npopd\r\nexit /b %DAYAN_EXIT_CODE%\r\n'
    (destination/'launch.bat').write_bytes(batch.encode('ascii'))
    diagnostic = '@echo off\r\nsetlocal\r\nset "PYTHONUTF8=1"\r\nset "DAYANSYNCMONITOR_CONSOLE=1"\r\n"%~dp0runtime\\python.exe" "%~dp0app\\portable_entry.py" %*\r\nset "DAYAN_EXIT_CODE=%errorlevel%"\r\nif not "%DAYAN_EXIT_CODE%"=="0" pause\r\nexit /b %DAYAN_EXIT_CODE%\r\n'
    (destination/'diagnose.bat').write_bytes(diagnostic.encode('ascii'))
    introduction = ('DayanSyncMonitor '+version+' / Windows x64\r\n\r\n'
        '1. Extract the entire ZIP to a local directory.\r\n'
        '2. Double-click DayanSyncMonitor.exe. Python installation is not needed.\r\n'
        '3. Open your MJPEG / GloveStudio recordings, or use the one-click clock check.\r\n'
        '4. See docs/WINDOWS.md for diagnostics and validation.\r\n\r\n'
        'The folder must remain intact. Do not run the EXE inside the ZIP viewer.\r\n'
        'Application logs: %LOCALAPPDATA%\\Dayan\\DayanSyncMonitor\\logs\r\n')
    (destination/'START_HERE.txt').write_bytes(introduction.encode('utf-8'))
    manifest = dict(schema='dayan.windows_portable.v1', version=version, target='windows-x64',
        python=dict(version=PYTHON_VERSION, url=PYTHON_URL, sha256=PYTHON_SHA256),
        wheels=[{k:v for k,v in item.items() if k != 'path'} for item in files],
        source_files=[dict(path=str(p.relative_to(destination)),sha256=digest(p)) for p in sorted(app.rglob('*')) if p.is_file()],
        launcher_sha256=digest(destination/'DayanSyncMonitor.exe'), requires_system_python=False,
        contains_recordings=False, offline_ocr_included=True, physical_accuracy_certified=False)
    (destination/'bundle_manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    hashes = [digest(p)+'  '+p.relative_to(destination).as_posix() for p in sorted(destination.rglob('*')) if p.is_file()]
    (destination/'SHA256SUMS.txt').write_text('\n'.join(hashes)+'\n',encoding='utf-8')
    return manifest


def archive(directory, output):
    directory, output = Path(directory), Path(output)
    with zipfile.ZipFile(output, 'x', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for path in sorted(directory.rglob('*')):
            if path.is_file() and '__pycache__' not in path.parts:
                info = zipfile.ZipInfo(directory.name+'/'+path.relative_to(directory).as_posix(), date_time=(2026,12,4,0,0,0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                z.writestr(info, path.read_bytes())
    with zipfile.ZipFile(output) as z:
        if z.testzip() is not None:
            raise ValueError('Output ZIP CRC validation failed')
    Path(str(output)+'.sha256').write_text(digest(output)+'  '+output.name+'\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime-zip', required=True, type=Path)
    parser.add_argument('--wheels', required=True, type=Path)
    parser.add_argument('--launcher', required=True, type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--zip', required=True, type=Path)
    args = parser.parse_args()
    manifest = assemble(args.runtime_zip, args.wheels, args.launcher, args.directory)
    archive(args.directory, args.zip)
    print(json.dumps(dict(zip=str(args.zip),version=manifest['version'],sha256=digest(args.zip))))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
