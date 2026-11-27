# SPDX-License-Identifier: Zlib
"""Imports every module of the package. Names imported only for type
checking and used unquoted in an annotation fail here on Python 3.13 and
older, which evaluate annotations at definition time.
"""

import importlib
import pkgutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

import plustwo


class ImportTest(unittest.TestCase):

    def test_every_module_imports(self):
        names = [info.name for info in pkgutil.walk_packages(
            plustwo.__path__, 'plustwo.')]
        self.assertTrue(names)
        for name in names:
            with self.subTest(module=name):
                importlib.import_module(name)


if __name__ == '__main__':
    unittest.main()
