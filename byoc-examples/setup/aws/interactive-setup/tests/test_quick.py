"""Exercise the local selector without running the selected suites recursively."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import quick


class QuickTests(unittest.TestCase):
    def test_git_selection_in_nested_wizard(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'PATH': os.environ['PATH'], 'HOME': tmp, 'GIT_CONFIG_NOSYSTEM': '1'}, clear=True):
            repo = Path(tmp).resolve()
            root = repo / 'wizard'
            root.mkdir()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            (root / 'endpoints.py').touch()
            subprocess.run(['git', 'add', 'endpoints.py'], cwd=root, check=True)
            (root / 'i18n.py').touch()
            (repo / 'unrelated').touch()
            (root / 'display.py').touch()
            subprocess.run(['git', 'add', '--intent-to-add', 'display.py'], cwd=root, check=True)
            (root / 'display.py').write_text('# unstaged')
            self.assertEqual(quick.changes(root), ['display.py', 'endpoints.py', 'i18n.py'])
            self.assertIn('test_network_preflight', quick.select(root, quick.changes(root), []))

    def test_explicit_paths_are_deduplicated_and_do_not_consult_git(self):
        with patch.object(quick, 'changes', side_effect=AssertionError), redirect_stdout(StringIO()) as out:
            self.assertEqual(quick.main(['--list', 'tests/test_deployment_approval.py', 'endpoints.py']), 0)
        self.assertEqual(out.getvalue().count('  test_deployment_approval'), 1)
        self.assertIn('test_network_preflight', out.getvalue())

    def test_unknown_or_empty_selection_is_an_error(self):
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            for path in ('flows.py', 'no-such-file.py', '../outside.py'):
                with self.assertRaises(SystemExit) as error:
                    quick.main([path])
                self.assertEqual(error.exception.code, 2)
            with patch.object(unittest.defaultTestLoader, 'loadTestsFromName', return_value=unittest.TestSuite()):
                with self.assertRaises(SystemExit) as error:
                    quick.main(['--group', 'smoke'])
                self.assertEqual(error.exception.code, 2)
