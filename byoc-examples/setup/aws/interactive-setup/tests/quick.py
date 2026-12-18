"""Local, offline unittest selection. CI still discovers every test_*.py."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
APPROVAL = 'test_deployment_approval.DeploymentTests.'
GROUPS = {
    'smoke': ('test_endpoint_rule', APPROVAL + 'test_endpoint_decline_before_dependencies_or_cloud'),
    'ui': ('test_i18n', 'test_step_info', 'test_terminal.WelcomeTests'),
    'network': ('test_network_preflight', 'test_endpoints', 'test_resource_strategy',
                APPROVAL + 'test_endpoint_deploy_and_recheck_before_any_stage',
                'test_native_ec2_removal.RemovalTests.test_endpoint_rule_is_removed_only_with_matching_console_and_lookups'),
    'tf': ('test_native_terraform_check', 'test_native_terraform_lifecycle', 'test_native_terraform_ec2_console'),
    'lifecycle': ('test_native_ec2_removal', APPROVAL + 'test_reconcile_new_private_zone',
                  APPROVAL + 'test_endpoint_changes_after_plan_stop_before_apply'),
}
# Keep ambiguous dispatchers (setup.py, flows.py) explicit. For other modules
# a same-named test file is preferred over maintaining a second test inventory.
AREAS = {
    'ui': {'i18n.py', 'locales/zh-CN.json', 'step_info.py', 'display.py'},
    'network': {'endpoints.py', 'network_preflight.py', 'native_endpoint_rule.py', 'resource_strategy.py'},
    'tf': {'native_terraform_check.py', 'native_terraform_lifecycle.py', 'native_terraform_ec2_console.py'},
    'lifecycle': {'native_ec2_removal.py', 'native_kafka_recovery.py', 'native_deployment_review.py'},
}


def changes(root):
    def git(*args):
        data = subprocess.check_output(['git', *args, '--', '.'], cwd=root)
        return set(os.fsdecode(data).split('\0')) - {''}

    return sorted(git('diff', '--cached', '--relative', '--no-renames', '--name-only', '-z')
                  | git('ls-files', '--modified', '--others', '--exclude-standard', '-z'))


def select(root, paths, groups):
    names = list(GROUPS['smoke'])
    for group in groups:
        names.extend(GROUPS[group])
    for path in paths:
        file = (root / path).resolve()
        if not file.is_file() or not file.is_relative_to(root):
            raise ValueError(f'Missing or outside wizard: {path}')
        rel = file.relative_to(root).as_posix()
        area = next((key for key, files in AREAS.items() if rel in files), None)
        if area:
            names.extend(GROUPS[area])
        elif file.parent == root / 'tests' and file.match('test_*.py'):
            names.append(file.stem)
        elif rel == 'tests/quick.py':
            names.append('test_quick')
        elif (file.parent == root and file.suffix == '.py' and rel not in ('setup.py', 'flows.py')
              and (root / 'tests' / ('test_' + file.name)).is_file()):
            names.append('test_' + file.stem)
        else:
            raise ValueError(f'No automatic selection for {rel}')
    # A whole module already includes any individually requested methods.
    return [name for name in dict.fromkeys(names)
            if '.' not in name or name.partition('.')[0] not in names]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', action='append', choices=GROUPS, default=[])
    parser.add_argument('--list', action='store_true', help='Show selection without running tests')
    parser.add_argument('paths', nargs='*', help='Wizard-relative files. Explicit selection replaces Git discovery.')
    args = parser.parse_args(argv)
    try:
        paths = args.paths if args.paths or args.group else changes(ROOT)
        names = select(ROOT, paths, args.group)
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        parser.error(f'{error}. Choose --group explicitly or use full unittest discovery.')
    print('Local subset only. Use full discovery for cross-cutting changes.')
    if not paths and not args.group:
        print('No changes under the wizard. Running smoke checks only.')
    if paths:
        print('Files:', ', '.join(paths))
    print('Selected:', *names, sep='\n  ', flush=True)
    if args.list:
        return 0

    sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
    suite = unittest.TestSuite()
    for name in names:
        tests = unittest.defaultTestLoader.loadTestsFromName(name)
        if not tests.countTestCases():
            parser.error(f'No tests in {name}')
        suite.addTests(tests)
    result = unittest.TextTestRunner().run(suite)
    if result.skipped:
        print('Incomplete local check: resolve skipped tests before relying on this result.', file=sys.stderr)
    return 0 if result.wasSuccessful() and result.testsRun and not result.skipped else 1


if __name__ == '__main__':
    sys.exit(main())
