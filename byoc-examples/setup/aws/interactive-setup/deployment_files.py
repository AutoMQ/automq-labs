"""Export deployment entry points and an operator index for the reviewed files."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex
import sys

from core import write_private
from deployment_layout import bundle_root, section_directory
from eks import KAFKA_SCHEDULING_YAML
from eks_rbac_review import FILENAME as EKS_RBAC_FILE, render_eks_rbac
from i18n import current_language, tr
from permission_groups import PHASES
from policy_review import lifecycle_review


def wizard_command():
    if getattr(sys, 'frozen', False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).with_name('setup.py').resolve())]


def export_terraform(directory):
    directory = Path(directory).resolve()
    root = bundle_root(directory)
    target = root / 'terraform'
    files = (directory / 'review.json', section_directory(directory, 'cluster') / 'cluster-request.json',
             directory / 'deployment-preparation/preparation-plan.json')
    checks = ' && '.join(
        f'filesha256("${{path.module}}/../{path.relative_to(root).as_posix()}") == "{sha256(path.read_bytes()).hexdigest()}"'
        for path in files
    )
    write_private(target / 'main.tf.json', {
        'terraform': {'required_version': '>= 1.4'},
        'resource': {'terraform_data': {'deploy': {
            'lifecycle': {'precondition': {
                'condition': '${' + checks + '}',
                'error_message': tr('The deployment files differ from the reviewed export. Restore them or generate a new deployment.'),
            }},
            'provisioner': [{'local-exec': {
                'command': 'exec bash deploy.sh', 'working_dir': '${path.module}',
            }}],
        }}},
    })
    write_private(target / 'deploy.sh', deployment_runner())
    write_private(target / 'README.md', '\n'.join([
        '# ' + tr('Deploy with Terraform'), '',
        tr('Run these commands on a machine with Terraform 1.4 or later, the AutoMQ setup wizard, and access to the reviewed deployment.'),
        tr('Move the complete output directory to run on another machine. Set AUTOMQ_SETUP_EXECUTABLE to the absolute path of automq-setup, or AUTOMQ_SETUP_SOURCE to the absolute path of setup.py in a working source installation.'),
        '', tr('From the output directory, run:'), '',
        '```sh', *terraform_commands(Path('.')), '```', '',
        tr('Terraform calls the wizard to prepare permissions, install Console if needed, and submit the Kafka creation request through Console OpenAPI. Use a terminal to answer prompts when needed.'),
        tr('Terraform state records execution only. Use the wizard to resume a partial deployment or uninstall its cloud resources.'), '',
    ]))


def deployment_runner():
    return '\n'.join([
        '#!/usr/bin/env bash', 'set -euo pipefail', 'umask 077',
        'bundle=$(cd -- "$(dirname -- "$0")/.." && pwd -P)',
        'if [[ -n ${AUTOMQ_SETUP_EXECUTABLE:-} ]]; then',
        '  wizard=("$AUTOMQ_SETUP_EXECUTABLE")',
        'elif [[ -n ${AUTOMQ_SETUP_SOURCE:-} ]]; then',
        '  wizard=(python3 "$AUTOMQ_SETUP_SOURCE")',
        'else', f'  wizard=({shlex.join(wizard_command())})', 'fi',
        f'wizard+=(--lang {shlex.quote(current_language())} --deploy-from "$bundle" --execute-reviewed-deployment)',
        'if ( : </dev/tty ) 2>/dev/null; then',
        '  exec "${wizard[@]}" </dev/tty >/dev/tty 2>&1',
        'fi',
        'exec "${wizard[@]}"', '',
    ])


def policy_exports(directory):
    preparation = directory / 'deployment-preparation'
    plan = json.loads((preparation / 'preparation-plan.json').read_text())
    for name, role in zip(('cluster', 'console'), plan['roles']):
        counts = Counter(policy.get('phase') for policy in role['policies'])
        phased = None not in counts
        trust = ('iam/' if phased else '') + f'{name}-trust-policy.json'
        yield trust, preparation / role['trust']['file'], role['trust']['sha256']
        indices = Counter()
        for policy in role['policies']:
            phase = policy.get('phase')
            if phase is not None and phase not in PHASES:
                from core import SetupError

                raise SetupError(tr('The deployment plan has an unknown IAM policy phase. Restore the reviewed plan.'))
            indices[phase] += 1
            suffix = f'-{indices[phase]:02d}' if counts[phase] > 1 else ''
            filename = (f'iam/{phase}/{name}-{phase}-permissions{suffix}.json' if phase else
                        f'{name}-permissions-policy{suffix}.json')
            reference = policy['document']
            yield filename, preparation / reference['file'], reference['sha256']


def export_aws_cli(directory):
    from deployment_preparation import load_policy_files

    root = bundle_root(directory)
    if root == directory:
        return
    preparation = directory / 'deployment-preparation'
    plan = json.loads((preparation / 'preparation-plan.json').read_text())
    load_policy_files(plan, preparation)
    policies = list(policy_exports(directory))
    snapshot = directory / 'exported-iam.json'
    previous = json.loads(snapshot.read_text()) if snapshot.is_file() else {}
    for name, source, _ in policies:
        write_private(root / name, source.read_text())
    current = {name: digest for name, _, digest in policies}
    for name in previous.keys() - current.keys():
        if not re.fullmatch(r'(?:iam/(?:provision|runtime|deprovision)/(?:console|cluster)-(?:provision|runtime|deprovision)-permissions'
                            r'|(?:console|cluster)-permissions-policy)(?:-[0-9]{2,})?[.]json', name):
            continue
        path = root / name
        if path.is_file() and not path.is_symlink() and sha256(path.read_bytes()).hexdigest() == previous[name]:
            path.unlink()
    write_private(snapshot, current)
    target = root / 'aws-cli'
    write_private(target / 'deploy.sh', deployment_runner())
    scripts = [
        ('prepare-iam.sh', preparation / 'prepare-deployment.sh', tr('Prepare both IAM roles and their workload identities.')),
        ('verify-iam.sh', preparation / 'verify-deployment.sh', tr('Check existing IAM roles and workload identities and save a preparation receipt.')),
        ('generate-kafka-request.sh', section_directory(directory, 'cluster') / 'generate-curl.sh',
         tr('Generate a signed Kafka creation bundle using the Console URL and a new output directory. Run the generated create-cluster.sh to submit the request.')),
    ]
    console = section_directory(directory, 'console')
    review = json.loads((directory / 'review.json').read_text())
    if any(name.startswith('iam/') for name, _, _ in policies):
        exported = {path.relative_to(preparation).as_posix(): name for name, path, _ in policies}
        for filename, markdown in lifecycle_review(plan, review, exported).items():
            write_private(root / 'iam' / filename, markdown)
    if review.get('consoleMode') == 'new':
        installer = 'install-console-eks.sh' if review['consoleDeploy'] == 'K8S' else 'deploy-console-ec2.sh'
        scripts.append(('install-console.sh', console / installer, tr('Install the reviewed AutoMQ Console.')))
    else:
        (target / 'install-console.sh').unlink(missing_ok=True)
    checks = [
        f'cmp -s "$bundle/{name}" "$bundle/{source.relative_to(root).as_posix()}"'
        f' || {{ printf "%s\\n" {shlex.quote(tr("Restore the reviewed IAM file {0} and retry.", name))} >&2; exit 1; }}'
        for name, source, _ in policies
    ]
    for name, source, _ in scripts:
        write_private(target / name, '\n'.join([
            '#!/usr/bin/env bash', 'set -euo pipefail', 'umask 077',
            'bundle=$(cd -- "$(dirname -- "$0")/.." && pwd -P)',
            *(checks if name in ('prepare-iam.sh', 'verify-iam.sh') else ()),
            f'exec bash "$bundle/{source.relative_to(root).as_posix()}" "$@"', '',
        ]))
    lines = ['# ' + tr('Deploy with the AWS CLI scripts'), '',
             tr('Run deploy.sh to prepare IAM, install Console if selected, and submit the Kafka creation request.'), '',
             tr('Move the complete output directory to run on another machine. Set AUTOMQ_SETUP_EXECUTABLE to the absolute path of automq-setup, or AUTOMQ_SETUP_SOURCE to the absolute path of setup.py in a working source installation.'),
             '', tr('From the output directory, run:'), '',
             '```sh', 'bash aws-cli/deploy.sh', '```', '',
             tr('For a split handoff, follow the steps below in order.'), '']
    lines.extend(f'- [{name}]({name}) · {purpose}' for name, _, purpose in scripts)
    lines += ['', '```sh', 'bash aws-cli/generate-kafka-request.sh CONSOLE_URL state/records/signed-create',
              'bash state/records/signed-create/create-cluster.sh', '```', '',
              tr('Keep the signed request and its response in state/records so the wizard can resume or uninstall the cluster.'), '']
    write_private(target / 'README.md', '\n'.join(lines))


def verify_exported_policies(directory):
    from core import SetupError

    root = bundle_root(directory)
    if root != directory:
        for name, _, digest in policy_exports(directory):
            path = root / name
            if not path.is_file() or sha256(path.read_bytes()).hexdigest() != digest:
                raise SetupError(tr('Restore the reviewed IAM file {0} and retry.', name))


def terraform_commands(directory):
    return [shlex.join(['terraform', f'-chdir={directory / "terraform"}', step]) for step in ('init', 'plan', 'apply')]


def export_eks_rbac_review(directory):
    inputs = (directory / 'deployment-preparation/preparation-plan.json',
              directory / 'review.json', section_directory(directory, 'cluster') / 'cluster-request.json')
    if all(path.is_file() for path in inputs):
        review = render_eks_rbac(*(json.loads(path.read_text()) for path in inputs))
        if review is not None:
            write_private(bundle_root(directory) / EKS_RBAC_FILE, review)
            return f'[{tr("Review EKS Kubernetes RBAC")}]({EKS_RBAC_FILE})'
    return None


def local_test_ca_link(directory):
    from certificates import LOCAL_TEST_CA_FILE

    try:
        review = json.loads((directory / 'review.json').read_text())
        path = bundle_root(directory) / LOCAL_TEST_CA_FILE
        if review.get('localTestCaFile') != LOCAL_TEST_CA_FILE or not path.is_file() or not path.stat().st_size:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return f'[{LOCAL_TEST_CA_FILE}]({LOCAL_TEST_CA_FILE}) · ' + tr(
        'Test Kafka client CA certificate. Trust it only in test clients; do not add it to system-wide trust stores.')


def write_deployment_files(directory, *, resume, open_console=None, cleanup=None, signed=None):
    directory = Path(directory).resolve()
    rbac_link = export_eks_rbac_review(directory)
    if bundle_root(directory) != directory:
        return write_bundle_readme(directory, resume, open_console, cleanup, signed, rbac_link)
    files = [
        ('deployment-preparation/README.md', tr('Review the AWS permissions and prepare the deployment.')),
        ('deployment-preparation/console-role/README.md', tr('Review the control plane IAM policies and share the linked JSON with your AWS administrator.')),
        ('console-role-policy.json', tr('Complete control plane IAM permissions in JSON. Use the policy files linked in the role guide for attachment.')),
        ('deployment-preparation/cluster-role/README.md', tr('Review the data plane IAM policies and share the linked JSON with your AWS administrator.')),
        ('cluster-role-policy.json', tr('Complete data plane IAM permissions in JSON. Use the policy files linked in the role guide for attachment.')),
        ('deployment-preparation/prepare-deployment.sh', tr('Run with Bash to prepare the reviewed AWS permissions and workload identities.')),
        ('deployment-preparation/verify-deployment.sh', tr('Run with Bash to check existing roles, policies and bindings and save a matching preparation result. This check reads AWS and Kubernetes resources.')),
        ('terraform/main.tf.json', tr('Run Terraform init, plan and apply using the commands in the Terraform guide.')),
        ('CONSOLE-INSTALL.md', tr('Follow the instructions to install the new Console.')),
        ('CONSOLE-INSTALL.txt', tr('Follow the instructions to install the new Console.')),
        ('deploy-console-ec2.sh', tr('Run with Bash to install Console on the reviewed EC2 instance.')),
        ('prepare-console-ec2.sh', tr('Run with Bash to prepare the EC2 instance for Console.')),
        ('install-console-eks.sh', tr('Run with Bash to install Console with Helm in the selected EKS cluster.')),
        ('cluster-request.json', tr('Review the Kafka settings sent to Console OpenAPI.')),
        (KAFKA_SCHEDULING_YAML, tr('Review the placement rules included in the Kafka creation request.')),
        ('generate-curl.sh', tr('Run with Bash and a reachable Console URL and a new output directory to generate the signed Kafka creation command.')),
        ('manual-verification/README.md', tr('Check the AWS and Kubernetes settings entered manually.')),
        ('deployment-preparation/preparation-result.json', tr('Keep this permission preparation receipt to resume deployment.')),
        ('console-launch.json', tr('Keep the EC2 Console installation receipt for troubleshooting and uninstall.')),
        ('console-eks.uid', tr('Keep the EKS Console installation receipt for troubleshooting and uninstall.')),
        ('kafka-connection.json', tr('Use bootstrap.servers to connect Kafka clients from the application network.')),
    ]
    if signed is not None:
        files.append((signed.relative_to(directory) / 'create-response.json',
                      tr('Keep the OpenAPI creation receipt with the Kafka cluster ID so the wizard can resume and uninstall.')))
    lines = ['# ' + tr('Deployment files'), '', tr('Output directory: {0}', directory), '',
             '## ' + tr('Deploy with the AWS CLI scripts'), '',
             tr('Use this command on a machine with access to the target and the required permissions. The wizard resumes from the files in this directory.'),
             '', '```sh', resume, '```', '',
             tr('If you move the deployment, run the wizard installed on that machine with --deploy-from and the new absolute path to the output directory.'), '']
    if rbac_link:
        lines += [rbac_link, '']
    test_ca = local_test_ca_link(directory)
    if test_ca:
        lines += [test_ca, '']
    if (directory / 'terraform/main.tf.json').is_file():
        guide = directory / 'terraform/README.md'
        lines += ['## ' + tr('Deploy with Terraform'), '',
                  tr('Read the Terraform setup and handoff instructions at {0}.', f'`{guide}`'),
                  '', '```sh', *terraform_commands(directory), '```', '',
                  tr('Run one deployment method for this configuration.'), '']
    from native_terraform_handoff import review_handoff_link
    if handoff_link := review_handoff_link(directory):
        lines += [handoff_link, '']
    lines += ['## ' + tr('Files and when to use them'), '']
    for name, purpose in files:
        path = directory / name
        if path.is_file():
            lines += [f'- `{path}`', f'  {purpose}']
    if open_console:
        lines += ['', '## ' + tr('Open Console'), '', '```sh', open_console, '```']
    if cleanup:
        lines += ['', '## ' + tr('Preview uninstall'), '', '```sh', cleanup, '```']
    if open_console or cleanup:
        lines += ['', tr('See {0} for connection checks and uninstall instructions.', f'`{directory / "deployment-details.md"}`')]
    lines += ['', tr('Keep the complete output folder and share only the files needed for the handoff. It may contain deployment credentials.'), '']
    path = directory / 'deployment-files.md'
    write_private(path, '\n'.join(lines))
    return path


def write_bundle_readme(directory, resume, open_console, cleanup, signed, rbac_link):
    from final_deployment import cleanup_command

    root = bundle_root(directory)

    def from_root(command):
        return ' '.join('"$(pwd -P)"' if arg == str(root) else shlex.quote(arg) for arg in shlex.split(command))

    cleanup = cleanup or cleanup_command(directory) + ' --preview'
    lines = ['# ' + tr('Deploy AutoMQ Console and Kafka'), '', tr('Output directory: {0}', root), '',
             '## ' + tr('IAM role policies'), '']
    exported = [name for name, _, _ in policy_exports(directory)]
    if any(name.startswith('iam/') for name in exported):
        lines += [f'[{tr("Review IAM by deployment phase")}](iam/README.md)', '',
                  tr('The default deployment attaches all reviewed workload policies so Console can create, run and delete Kafka clusters.'), '']
    else:
        for title, name in ((tr('Console IAM role'), 'console'), (tr('Kafka cluster IAM role'), 'cluster')):
            links = [f'[{file}]({file})' for file in exported if file.startswith(name + '-')]
            lines.append(f'- **{title}** · ' + ' · '.join(links))
        lines += ['', tr('When a role has numbered permissions files, attach every numbered policy to that role.'), '']
    lines += [
              f'[{tr("IAM administrator handoff")}](state/records/deployment-preparation/README.md)', '']
    if rbac_link:
        lines += [rbac_link, '']
    test_ca = local_test_ca_link(directory)
    if test_ca:
        lines += [test_ca, '']
    checklist = directory / 'manual-verification' / 'README.md'
    try:
        has_checklist = checklist.is_file() and checklist.stat().st_size > 0
    except OSError:
        has_checklist = False
    if has_checklist:
        lines += [f'[{tr("Manual resource verification")}]({checklist.relative_to(root).as_posix()}) · '
                  + tr('Check the AWS and Kubernetes settings entered manually.'), '']
    if (root / KAFKA_SCHEDULING_YAML).is_file():
        lines += [f'[{tr("Kafka scheduling YAML")}]({KAFKA_SCHEDULING_YAML}) · '
                  + tr('Review the placement rules included in the Kafka creation request.'), '']
    from native_terraform_handoff import review_handoff_link
    if handoff_link := review_handoff_link(root):
        lines += [handoff_link, '']
    lines += [
              '## ' + tr('Deploy'), '',
              '- [AWS CLI](aws-cli/README.md) · ' + tr('Run the full deployment or execute the individual steps.'),
              '- [Terraform](terraform/README.md) · ' + tr('Run Terraform init, plan and apply using the commands in the Terraform guide.'),
              '', tr('From the output directory, run:'), '', '```sh', 'bash aws-cli/deploy.sh', '```', '',
              tr('Run one deployment method for this configuration.'), '',
              '## ' + tr('Resume this deployment'), '', '```sh', from_root(resume), '```', '']
    if open_console:
        lines += ['## ' + tr('Open Console'), '', '```sh', from_root(open_console), '```', '']
    lines += ['## ' + tr('Preview uninstall'), '',
              tr('After Kafka is created and its receipt is saved, run the uninstall preview.'), '',
              tr('The preview lists the cloud resources and data that full uninstall will remove.'), '',
              '```sh', from_root(cleanup), '```', '']
    if (directory / 'deployment-details.md').is_file():
        lines += ['[{}](state/records/deployment-details.md)'.format(tr('Deployment details')), '']
    if signed is not None:
        receipt = (signed / 'create-response.json').relative_to(root)
        lines += [f'[{tr("Kafka creation receipt")}]({receipt.as_posix()})', '']
    lines += ['## ' + tr('Deployment records and support files'), '',
              '- [state/console/](state/console/) · ' + tr('Console installer inputs and installation receipts.'),
              '- [state/cluster/](state/cluster/) · ' + tr('Reviewed Kafka OpenAPI request and signing entry point.'),
              '- [state/credentials/](state/credentials/) · ' + tr('Console OpenAPI credentials used when signing the Kafka request.'),
              '- [state/records/](state/records/) · ' + tr('Reviewed plan, preparation and creation receipts, and deployment progress.'),
              '- [state/diagnostics/](state/diagnostics/) · ' + tr('Network preflight and EKS checks.'), '']
    lines += [tr('Keep the complete output folder and share only the files needed for the handoff. It may contain deployment credentials.'), '']
    path = root / 'README.md'
    write_private(path, '\n'.join(lines))
    return path
