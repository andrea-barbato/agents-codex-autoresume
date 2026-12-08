"""Installer checks with all filesystem/service mutations replaced by recorders.

No HOME override; no live skill, service or Codex command is executed.
Set AUTORESUME_TEST_BASH to exercise the same cases with Bash 3.2.
"""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='autoresume install test ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.log = self.root / 'calls.jsonl'
        recorder = self.root / 'recorder.py'
        recorder.write_text('''import datetime, json, os, sys
from pathlib import Path
name, args = Path(sys.argv[1]).name, sys.argv[2:]
with open(os.environ['AUTORESUME_INSTALL_TEST_LOG'], 'a') as log:
    log.write(json.dumps([name, args]) + '\\n')
if name.startswith('python'):
    if args[:1] == ['-c']:
        if 'platform.python_version' in args[1]: print('3.12.0')
        if 'datetime.date.fromisoformat' in args[1]: datetime.date.fromisoformat(args[2])
    elif '-m' in args and 'unittest' in args:
        sys.exit(int(os.environ.get('AUTORESUME_INSTALL_TEST_FAILURE', '0')))
    else:
        print('{}')  # never execute any live Python command
elif name == 'ls':
    pass  # no existing bridge configuration
''')
        wrapper = '#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(recorder)) + ' "$0" "$@"\n'
        for name in ('python3.13', 'python3.12', 'python3.11', 'python3.10', 'python3',
                     'cp', 'rm', 'mkdir', 'find', 'chmod', 'ln', 'systemctl', 'launchctl', 'ls', 'codex'):
            file = self.root / name
            file.write_text(wrapper)
            file.chmod(0o700)
        self.env = {**os.environ, 'PATH': str(self.root) + os.pathsep + os.environ['PATH'],
                    'AUTORESUME_INSTALL_TEST_LOG': str(self.log), 'AUTORESUME_INSTALL_TEST_FAILURE': '0'}
        self.bash = os.environ.get('AUTORESUME_TEST_BASH') or shutil.which('bash')

    def run_installer(self, *args):
        self.log.unlink(missing_ok=True)
        result = subprocess.run([self.bash, str(ROOT / 'install.sh'), *args], env=self.env,
                                capture_output=True, text=True, timeout=15)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return result, calls

    def test_failed_tests_never_replace_installed_skill(self):
        self.env['AUTORESUME_INSTALL_TEST_FAILURE'] = '42'
        result, calls = self.run_installer('--skill-only')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(name in ('cp', 'rm', 'mkdir', 'chmod', 'ln', 'systemctl', 'launchctl') for name, _ in calls))

    def test_skill_only_checks_both_suites_before_copy_and_never_starts_a_service(self):
        result, calls = self.run_installer('--skill-only')
        self.assertEqual(result.returncode, 0, result.stderr)
        tests = [i for i, (name, args) in enumerate(calls) if name.startswith('python') and '-m' in args]
        copies = [i for i, (name, _) in enumerate(calls) if name == 'cp']
        self.assertEqual(len(tests), 1)
        self.assertIn('test_appserver', calls[tests[0]][1])
        self.assertIn('test_autoresume', calls[tests[0]][1])
        self.assertLess(tests[0], min(copies))
        self.assertFalse(any('install' in args for name, args in calls if name.startswith('python')))
        # The command: the skill's launcher linked into ~/.local/bin, its python3 linked to the one chosen.
        links = [args for name, args in calls if name == 'ln']
        self.assertEqual([args[-1].rsplit('/', 2)[-2:] for args in links], [['bin', 'python3'], ['bin', 'codex-autoresume']])
        self.assertTrue(links[1][-2].endswith('/skills/codex-autoresume/bin/codex-autoresume'))

    def test_bad_config_and_date_fail_before_copy(self):
        for args in (('--telegram-config', str(self.root / 'missing.json')), ('--since', '2026-02-30'), ('--unknown',)):
            with self.subTest(args=args):
                result, calls = self.run_installer(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(name in ('cp', 'rm') for name, _ in calls))

    def test_service_install_preserves_explicit_options(self):
        config = self.root / 'telegram config.json'
        config.write_text('{}')
        result, calls = self.run_installer('--since', '2026-10-13', '--resume-closed', '--telegram-config', str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        installs = [args for name, args in calls if name.startswith('python') and 'install' in args]
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0][1:], ['install', '--since', '2026-10-13', '--resume-closed', '--telegram-config', str(config)])


if __name__ == '__main__':
    unittest.main()
