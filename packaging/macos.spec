import re
import sys
import os

from PyInstaller.utils.hooks import collect_data_files

block_cipher = None

import customtkinter
ctk_path = os.path.dirname(customtkinter.__file__)
certifi_datas = collect_data_files('certifi')

_i18n_path = os.path.join(os.path.dirname(SPEC), os.pardir, 'ui', 'i18n')

# proxy/__init__.py is the single source of the app version (hatch reads it too)
_version_source = os.path.join(os.path.dirname(SPEC), os.pardir, 'proxy', '__init__.py')
with open(_version_source, encoding='utf-8') as _version_file:
    _version_match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']',
                               _version_file.read(), re.MULTILINE)
if _version_match is None:
    raise SystemExit(f'Cannot read __version__ from {_version_source}')
APP_VERSION = _version_match.group(1)

a = Analysis(
    [os.path.join(os.path.dirname(SPEC), os.pardir, 'macos.py')],
    pathex=[],
    binaries=[],
    datas=[(os.path.join(ctk_path, 'assets'), 'customtkinter/assets'), (_i18n_path, 'ui/i18n')] + certifi_datas,
    hiddenimports=[
        'httpx',
        'h2',
        'tkinter',
        'customtkinter',
        'pystray._darwin',
        'PIL._tkinter_finder',
        'objc',
        'Foundation',
        'AppKit',
        'PyObjCTools',
        'PyObjCTools.MachSignals',
        'cryptography.hazmat.primitives.ciphers',
        'cryptography.hazmat.primitives.ciphers.algorithms',
        'cryptography.hazmat.primitives.ciphers.modes',
        'cryptography.hazmat.backends.openssl',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'PIL._avif',
        'PIL._webp',
    ],
    noarchive=False,
    cipher=block_cipher,
)

_PIL_EXCLUDE_PYDS = {
    '_avif', '_webp',
    'FpxImagePlugin', 'MicImagePlugin',
}
a.binaries = [
    (name, path, typ)
    for name, path, typ in a.binaries
    if not any(ex in name for ex in _PIL_EXCLUDE_PYDS)
]

icon_path = os.path.join(os.path.dirname(SPEC), os.pardir, 'icon.icns')
if not os.path.exists(icon_path):
    icon_path = None

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TgWsProxy',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    argv_emulation=False,
    target_arch='universal2',
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='TgWsProxy',
)

app = BUNDLE(
    coll,
    name='TG WS Proxy.app',
    icon=icon_path,
    bundle_identifier='com.tgwsproxy.app',
    info_plist={
        'CFBundleName': 'TG WS Proxy',
        'CFBundleDisplayName': 'TG WS Proxy',
        'CFBundleShortVersionString': APP_VERSION,
        'CFBundleVersion': APP_VERSION,
        'LSMinimumSystemVersion': '10.15',
        'LSUIElement': True,
        'NSHighResolutionCapable': True,
    },
)
