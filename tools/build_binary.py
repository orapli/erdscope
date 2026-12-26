#!/usr/bin/env python3
"""Build erdscope with Python inside, for people who have no Python.

Writes dist/erdscope-<system>-<machine>.tar.gz (.zip on Windows): a folder
`erdscope/` with the program, the libraries it needs and their licenses. A
folder rather than one file, because a single file unpacks itself on every
start: about 0.1 s against 1 s on Windows.

It is built for the system it runs on. The Python that runs this needs
    pip install pyinstaller "psycopg[binary]" PyMySQL PyYAML

Usage:
    python3 tools/build_binary.py
"""
import importlib.metadata
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / 'dist'
SYSTEMS = {'Darwin': 'macos', 'Linux': 'linux', 'Windows': 'windows'}
MACHINES = {'x86_64': 'x64', 'amd64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64'}
# what ends up in the folder besides erdscope and Python itself
BUNDLED = ['psycopg', 'psycopg-binary', 'PyMySQL', 'PyYAML', 'pyinstaller']


def python_license():
    """Python's own license file, wherever this installation keeps it."""
    lib = Path(sys.base_prefix) / 'lib' / f'python3.{sys.version_info.minor}'
    for path in (lib / 'LICENSE.txt', Path(sys.base_prefix) / 'LICENSE.txt'):
        if path.is_file():
            return path
    sys.exit(f'Error: no Python license file under {sys.base_prefix}')


def collect_licenses(target):
    target.mkdir()
    shutil.copy(ROOT / 'LICENSE', target / 'erdscope.txt')
    shutil.copy(python_license(), target / 'Python.txt')
    for package in BUNDLED:
        files = [f for f in importlib.metadata.files(package) or []
                 if '.dist-info' in str(f)
                 and f.name.upper().startswith(('LICENSE', 'COPYING'))]
        if not files:
            sys.exit(f'Error: no license file found for {package}')
        for f in files:
            shutil.copy(f.locate(), target / f'{package}-{Path(f.name).stem}.txt')


def main():
    system = SYSTEMS[platform.system()]
    name = f'erdscope-{system}-{MACHINES[platform.machine().lower()]}'
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        subprocess.run(
            [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--onedir',
             '--name', 'erdscope', '--log-level', 'WARN',
             '--distpath', str(tmp / 'out'), '--workpath', str(tmp / 'work'),
             '--specpath', str(tmp),
             # imported only when used, so PyInstaller has to be told
             '--hidden-import', 'pymysql', '--hidden-import', 'yaml',
             '--hidden-import', 'psycopg', '--collect-all', 'psycopg_binary',
             str(ROOT / 'erd.py')], check=True)
        collect_licenses(tmp / 'out' / 'erdscope' / 'licenses')
        archive = shutil.make_archive(
            str(DIST / name), 'zip' if system == 'windows' else 'gztar',
            tmp / 'out', 'erdscope')
    print(f'{archive} ({Path(archive).stat().st_size / 1e6:.1f} MB)')


if __name__ == '__main__':
    main()
