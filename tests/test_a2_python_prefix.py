import os
from pathlib import Path
import tempfile
import unittest

from scripts import a2_container


@unittest.skipUnless(os.name == "posix", "the A2 host uses POSIX symlinks")
class PythonPrefixTests(unittest.TestCase):
    def test_absolute_python_symlink_mounts_only_the_real_prefix(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "stage"
            (root / "venv/bin").mkdir(parents=True)
            prefix = root / "python/cpython-3.12.12-linux-aarch64-gnu"
            binary = prefix / "bin/python3.12"
            binary.parent.mkdir(parents=True)
            binary.touch()
            stdlib = prefix / "lib/python3.12"
            stdlib.mkdir(parents=True)
            (stdlib / "os.py").touch()
            venv_python = root / "venv/bin/python"
            venv_python.symlink_to(binary)
            self.assertEqual(a2_container.python_prefix_mounts(root), a2_container.mount(prefix, prefix))
            venv_python.unlink()
            venv_python.symlink_to(Path("/usr/bin/python3"))
            self.assertEqual(a2_container.python_prefix_mounts(root), [])
