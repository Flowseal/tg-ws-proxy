import os
import sys
import types
import unittest
from unittest.mock import patch

from proxy import __version__

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_PATH = os.path.join(REPO_ROOT, 'packaging', 'macos.spec')


class _BuildObject:
    def __init__(self):
        self.binaries = []
        self.pure = []
        self.zipped_data = []
        self.scripts = []
        self.datas = []
        self.zipfiles = []


def _execute_macos_spec():
    """Run packaging/macos.spec with stubbed PyInstaller builders."""
    captured = {}

    def builder(name):
        def make(*args, **kwargs):
            captured[name] = kwargs
            return _BuildObject()
        return make

    hooks = types.ModuleType('PyInstaller.utils.hooks')
    hooks.collect_data_files = lambda package: []
    pyinstaller = types.ModuleType('PyInstaller')
    pyinstaller_utils = types.ModuleType('PyInstaller.utils')
    pyinstaller_utils.hooks = hooks
    pyinstaller.utils = pyinstaller_utils
    customtkinter = types.ModuleType('customtkinter')
    customtkinter.__file__ = os.path.join(REPO_ROOT, 'customtkinter', '__init__.py')

    namespace = {name: builder(name)
                 for name in ('Analysis', 'PYZ', 'EXE', 'COLLECT', 'BUNDLE')}
    namespace.update(SPEC=SPEC_PATH, __name__='__main__', __file__=SPEC_PATH)
    stub_modules = {
        'PyInstaller': pyinstaller,
        'PyInstaller.utils': pyinstaller_utils,
        'PyInstaller.utils.hooks': hooks,
        'customtkinter': customtkinter,
    }
    with patch.dict(sys.modules, stub_modules):
        with open(SPEC_PATH, encoding='utf-8') as spec_file:
            exec(compile(spec_file.read(), SPEC_PATH, 'exec'), namespace)
    return captured


class MacOsBundleVersionTest(unittest.TestCase):
    def test_info_plist_uses_app_version(self):
        info_plist = _execute_macos_spec()['BUNDLE']['info_plist']
        self.assertEqual(info_plist['CFBundleShortVersionString'], __version__)
        self.assertEqual(info_plist['CFBundleVersion'], __version__)


if __name__ == '__main__':
    unittest.main()
