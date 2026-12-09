"""Export the operator's checklist and optional read-only cloud queries."""
from pathlib import Path
import shlex
from typing import NamedTuple

from core import aws_command, write_private
from deployment_layout import bundle_root, section_directory
from i18n import tr


class VerificationCommand(NamedTuple):
    command: str
    expected: str
    expected_error: str = ''
    expected_output: str = ''

    def generated_script(self, directory):
        parts = shlex.split(self.command)
        if len(parts) == 2 and parts[0] == 'bash' and Path(parts[1]).name == parts[1]:
            path = directory / parts[1]
            if path.is_file():
                return path
            path = section_directory(directory, 'diagnostics') / parts[1]
            if path.is_file():
                return path
        return None


def network_runtime_checks(state):
    checks = [
        tr('After the workload roles and buckets are ready, verify S3 access from the workload networks, including the endpoint and bucket policies.'),
    ]
    if state.get('deploy_type') == 'K8S':
        checks.append(tr('Verify that Kafka Pods can pull images and obtain AWS credentials.') if state.get('console_mode') == 'software'
                      else tr('After deploying Console, verify it can reach the Kubernetes API and that the workload Pods can pull images and obtain AWS credentials.'))
    return checks


def manual_verification_paths(directory, state):
    parent = bundle_root(directory) if state.get('console_mode') == 'software' else directory
    bundle = parent / 'manual-verification'
    return bundle / 'README.md', bundle / 'verify-manual-resources.sh'


def export_manual_verification(directory, state):
    checklist, script = manual_verification_paths(directory, state)
    region = state['home']['region']
    pending = any(record.get('pending') for record in state['manual_confirmations'].values())
    status = (tr('Checks marked pending still need to be run by someone with access before deploying.')
              if pending else tr('The records below were confirmed by the person configuring the wizard. Review each requirement against the AWS Console or the query output before deploying.'))
    notes = [
        '# ' + tr('Manual resource verification'), '',
        tr('Target AWS account {0} · Region {1}', state['account'], region), '',
        status, '',
        tr('Check descriptions retain the wording used when they were recorded. '
           'If you change the wizard language, some descriptions may remain in the earlier language.'), '',
        tr('From this directory, run bash verify-manual-resources.sh with an authorized AWS CLI profile. For EKS checks, use a machine that can reach the Kubernetes API and has kubectl, Python 3 and read access.'),
        tr('Compare each result with the condition printed next to the command. The script reports command failures. Use the expected result to decide whether an AWS response is acceptable.'),
        '',
    ]
    lines = [
        '#!/usr/bin/env bash', 'set -uo pipefail', 'umask 077', 'cd -- "$(dirname -- "$0")"',
        'export AWS_PAGER=""', 'export AWS_CLI_AUTO_PROMPT=off', 'export AWS_CLI_ERROR_FORMAT=legacy', 'failed=0', '',
        'active_account=$(' + aws_command(region, 'sts', 'get-caller-identity', '--query', 'Account',
                                          '--output', 'text') + ') || exit 1',
        'if [[ "$active_account" != ' + shlex.quote(state['account']) + ' ]]; then',
        "  printf '%s\\n' " + shlex.quote(tr('Expected AWS account {0}. Switch to its AWS CLI profile and rerun the checks.', state['account'])) + ' >&2',
        "  printf '%s %s\\n' " + shlex.quote(tr('Current AWS account')) + ' "$active_account" >&2',
        '  exit 1',
        'fi',
        "printf '%s %s\\n' " + shlex.quote(tr('Current AWS account')) + ' "$active_account"',
    ]
    executed = set()
    for record in state['manual_confirmations'].values():
        label = record['label']
        notes.extend(('## ' + label, ''))
        if record.get('pending'):
            notes.extend((tr('Pending verification'), ''))
        notes.extend((*('- ' + item for item in record['requirements']), ''))
        if not record['commands']:
            continue
        owner = record.get('owner_account')
        include = not owner or owner == state['account']
        if include:
            lines.extend(('', 'printf "\\n%s\\n" ' + shlex.quote(label)))
        else:
            notes.extend((tr('Ask the resource owner to run these commands from AWS account {0}.', owner), ''))
        for index, check in enumerate(record['commands'], 1):
            if isinstance(check, str):
                check = VerificationCommand(check, tr('Compare the output with the listed requirements for this resource.'))
            command, expected = check.command, check.expected
            notes.extend((f'{index}. {expected}', '', '   ```bash', '   ' + command, '   ```', ''))
            source = check.generated_script(directory)
            if source:
                write_private(checklist.parent / source.name, source.read_text())
            if not include:
                continue
            lines.append('printf "\\n%s\\n" ' + shlex.quote(tr('Expected result · {0}', expected)))
            if command in executed:
                lines.append('printf "%s\\n" ' + shlex.quote(tr('Use the output from the earlier run of this command.')))
                continue
            if check.expected_output:
                lines.extend((
                    'if output=$(' + command + '); then',
                    "  printf '%s\\n' \"$output\"",
                    '  if [[ "$output" != ' + shlex.quote(check.expected_output) + ' ]]; then',
                    "    printf '%s\\n' " + shlex.quote(tr('Check failed. Compare the output with the expected result above.')) + ' >&2',
                    '    failed=1',
                    '  fi',
                    'else',
                    '  failed=1',
                    'fi',
                ))
            elif check.expected_error:
                error_marker = shlex.quote(f'({check.expected_error}) when calling ')
                lines.extend((
                    'if output=$(' + command + ' 2>&1); then',
                    "  printf '%s\\n' \"$output\"",
                    'elif [[ "$output" == *' + error_marker + '* ]]; then',
                    "  printf '%s\\n' " + shlex.quote(tr('Expected AWS response · {0}', check.expected_error)),
                    'else',
                    "  printf '%s\\n' \"$output\" >&2",
                    '  failed=1',
                    'fi',
                ))
            else:
                lines.append(command + ' || failed=1')
            executed.add(command)
    if (state.get('service_access') or {}).get('verification') == 'operator-attested':
        notes.extend(('## ' + tr('Checks after deployment'), '',
                      *('- ' + check for check in network_runtime_checks(state)), ''))
    lines.extend(('', 'exit "$failed"'))
    write_private(checklist, '\n'.join(notes))
    write_private(script, '\n'.join(lines) + '\n')
    return checklist, script
