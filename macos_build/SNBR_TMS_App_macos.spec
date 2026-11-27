# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for SNBR TMS App — macOS .app bundle.

Companion of the Windows spec at ``SNBR_TMS_App/SNBR_TMS_App.spec``. Do
**not** use this on Windows, and do not use the Windows spec on macOS.

Usage
-----
From the project root (one level up from this file)::

    cd SNBR_TMS_App
    ./macos_build/build.sh

The build script passes ``--distpath dist_macos`` and
``--workpath build_macos`` so the macOS output lands in
``SNBR_TMS_App/dist_macos/`` and never overwrites the Windows build's
default ``dist/`` and ``build/`` directories.

Output: ``dist_macos/SNBR_TMS_App.app``
"""

import os
from pathlib import Path

import customtkinter

block_cipher = None

# This spec lives in SNBR_TMS_App/macos_build/, but PyInstaller runs with the
# current working directory set to wherever ``pyinstaller`` is invoked from.
# Resolve data paths relative to the project root so the build works no
# matter where it's started from.
_PROJECT_ROOT = Path(SPECPATH).resolve().parent  # SPECPATH = dir of this file

ctk_path = os.path.dirname(customtkinter.__file__)


def _build_icns() -> str:
    """Assemble the app's coil mark (icons/logo/logo-<n>.png) into a .icns.

    The mark is drawn per size by scripts/generate_logo.py (a simplified cut
    at 16/32 px), so each iconset slot takes the PNG drawn for its pixel size
    rather than a downscale. Written to build_macos/ (never into icons/,
    which ships inside the bundle) with macOS's own ``iconutil``.
    """
    import shutil
    import subprocess

    logo_dir = _PROJECT_ROOT / 'icons' / 'logo'
    out_dir = _PROJECT_ROOT / 'build_macos'
    iconset = out_dir / 'SNBR_TMS_App.iconset'
    icns = out_dir / 'SNBR_TMS_App.icns'
    shutil.rmtree(iconset, ignore_errors=True)
    iconset.mkdir(parents=True)
    for points in (16, 32, 128, 256, 512):
        for scale, suffix in ((1, ''), (2, '@2x')):
            src = logo_dir / f'logo-{points * scale}.png'
            if not src.is_file():
                raise FileNotFoundError(f'Missing icon frame: {src}')
            shutil.copyfile(src, iconset / f'icon_{points}x{points}{suffix}.png')
    subprocess.run(['iconutil', '-c', 'icns', str(iconset), '-o', str(icns)], check=True)
    shutil.rmtree(iconset, ignore_errors=True)
    return str(icns)


APP_ICON = _build_icns()


def _build_commit_file() -> list:
    """Write build_macos/BUILD_COMMIT.txt (``git rev-parse --short HEAD``, empty when git is unavailable)
    and return the ``datas`` entry that puts it in ``tms_send/`` inside the bundle, where
    ``tms_send/_v2.py`` ``app_commit()`` looks (``sys._MEIPASS/tms_send``). Shown in the support report."""
    import subprocess

    commit = ''
    try:
        out = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=str(_PROJECT_ROOT),
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            commit = out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    target = _PROJECT_ROOT / 'build_macos' / 'BUILD_COMMIT.txt'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(commit + '\n', encoding='utf-8')
    return [(str(target), 'tms_send')]


_COMMIT_DATA = _build_commit_file()

a = Analysis(
    [str(_PROJECT_ROOT / 'main.py')],
    pathex=[str(_PROJECT_ROOT)],
    binaries=[],
    datas=[
        # CustomTkinter theme/assets
        (ctk_path, 'customtkinter/'),
        # Institutional letterhead PNGs used on the report cover page
        (str(_PROJECT_ROOT / 'icons'), 'icons'),
    ] + _COMMIT_DATA,
    hiddenimports=[
        'matplotlib.backends.backend_tkagg',
        'matplotlib.backends.backend_agg',
        'matplotlib.backends.backend_pdf',
        'tkcalendar',
        'babel.numbers',
        'PIL._tkinter_finder',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'pytest', 'IPython', 'notebook', 'sphinx',
        'matplotlib.backends.backend_qt5agg',
        'matplotlib.backends.backend_wxagg',
        'matplotlib.backends.backend_gtk3agg',
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='SNBR_TMS_App',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,            # UPX is unreliable on macOS — never enable it here
    console=False,        # windowed app, no terminal pops up
    disable_windowed_traceback=False,
    target_arch=None,     # build for the arch of the Python you invoke
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='SNBR_TMS_App',
)

app = BUNDLE(
    coll,
    name='SNBR_TMS_App.app',
    icon=APP_ICON,  # the coil mark from icons/logo/, see _build_icns()
    bundle_identifier='ca.sunnybrook.snbr.tms',
    info_plist={
        'CFBundleName': 'SNBR TMS App',
        'CFBundleDisplayName': 'SNBR TMS App',
        'CFBundleShortVersionString': '1.1.2',
        'CFBundleVersion': '1.1.2',
        'NSHumanReadableCopyright':
            'Sunnybrook Research Institute: ALS Neurophysiology and Neuromodulation Lab',
        'NSHighResolutionCapable': True,  # crisp matplotlib on Retina displays
        'LSMinimumSystemVersion': '11.0',
        'NSAppleEventsUsageDescription':
            'Report generation uses AppleEvents for file dialogs.',
    },
)
