"""Replan occupied EKS Pod Identities in a separate, private deployment directory."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile

from core import aws_command, create_command, export_preparation, tags, write_private, write_role_authorizations
from permission_groups import policy_parts
from deployment_layout import bundle_root, create_bundle, records_directory, section_directory
from deployment_preparation import PLAN_FILE, PLAN_VERSION, RESULT_FILE, PreparationError, load_policy_files, receipt_for
from eks import trust
from i18n import LANGUAGES, current_language, tr, use_language


SELECTED_REVISION = 'selected-identity-plan.json'


def _read_record(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError()
    return json.loads(path.read_text(encoding='utf-8'))


def remember_selected_revision(proposal):
    """Link a fully written private pointer only after all approved repairs completed."""
    record = {'version': 1, 'directory': proposal.destination.name, 'sourcePlanSha256': proposal.plan_digest,
              'sourceInputsSha256': proposal.inputs_digest}
    pointer = proposal.source / SELECTED_REVISION
    with tempfile.NamedTemporaryFile(dir=proposal.source) as temporary:
        temporary.write(json.dumps(record).encode())
        temporary.flush()
        try:
            os.link(temporary.name, pointer)
        except FileExistsError:
            if _read_record(pointer) != record:
                raise ValueError()


def selected_revision(directory):
    """Locate a reviewed sibling. Discovery only reads deployment state."""
    source = records_directory(Path(directory).resolve())
    root = bundle_root(source)
    pointer = source / SELECTED_REVISION
    prefix = root.name + '-identity-'

    def sibling(name):
        return isinstance(name, str) and re.fullmatch(re.escape(prefix) + r'[0-9a-f]{8}', name)

    invalid = tr('The saved link to the revised deployment does not match its original inputs. Open the verified deployment folder directly to resume.')
    if pointer.exists() or pointer.is_symlink():
        try:
            record = _read_record(pointer)
            if record['version'] != 1 or not sibling(record['directory']):
                raise ValueError()
            candidate = root.parent / record['directory']
            proposal = _verified_revision(source, candidate)
            if (record['sourcePlanSha256'] != proposal.plan_digest
                    or record['sourceInputsSha256'] != proposal.inputs_digest):
                raise ValueError()
            return records_directory(candidate)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, PreparationError):
            raise PreparationError(invalid) from None

    matches = []
    try:
        candidates = list(root.parent.iterdir())
    except OSError:
        # A deployment folder can be accessible without list permission on its parent.
        return None
    for candidate in candidates:
        if not sibling(candidate.name) or candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            if _legacy_revision_progress(records_directory(candidate)):
                _verified_revision(source, candidate)
                matches.append(candidate)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, PreparationError):
            continue
    if len(matches) > 1:
        raise PreparationError(tr('More than one revised deployment has matching progress. Resume with the directory of the deployment you intend to continue: {0}', ', '.join(str(path) for path in sorted(matches))))
    return records_directory(matches[0]) if matches else None


def _legacy_revision_progress(candidate):
    prep = candidate / 'deployment-preparation'
    if prep.is_symlink():
        return False
    if (prep / RESULT_FILE).exists():
        return _read_record(prep / RESULT_FILE) == receipt_for(_read_record(prep / PLAN_FILE))
    from cmp_sign import creation_instance_id
    request = _read_record(section_directory(candidate, 'cluster') / 'cluster-request.json')
    for signed in candidate.glob('signed-create*'):
        receipt = signed / 'create-response.json'
        if (not signed.is_symlink() and receipt.is_file() and not (signed / 'create-rejected').exists()
                and _read_record(signed / 'request.json') == request
                and creation_instance_id(_read_record(receipt), request['name'])):
            return True
    return False


def _verified_revision(source, candidate):
    if candidate.is_symlink() or not candidate.is_dir():
        raise ValueError()
    records = records_directory(candidate)
    for directory in (source, records):
        if (directory / 'deployment-preparation').is_symlink():
            raise ValueError()
    original = _read_record(source / 'deployment-preparation' / PLAN_FILE)
    saved = _read_record(records / 'deployment-preparation' / PLAN_FILE)
    recovery = _read_record(records / 'review.json')['identityRecovery']
    if recovery['sourcePlanSha256'] != receipt_for(original)['planSha256'] or recovery['language'] not in LANGUAGES:
        raise ValueError()
    conflicts = []
    for old, new in zip(original['roles'], saved['roles']):
        if old['arn'] != new['arn']:
            binding = old['binding']
            namespace, account = binding['target'].split(' · ')[1].split('/')
            conflicts.append(dict(expectedRole=old['arn'], cluster=binding['cluster']['name'],
                                  namespace=namespace, serviceAccount=account))
    proposal = propose_identity_recovery(source, conflicts)
    if proposal.destination != candidate:
        raise ValueError()
    # Recompute the expected review, request, identities, permissions and Console
    # inputs. Runner code and documentation can legitimately differ across releases.
    with tempfile.TemporaryDirectory(prefix='automq-verify-identity-') as temp, use_language(recovery['language']):
        expected = create_bundle(Path(temp) / 'expected') if bundle_root(records) != records else Path(temp)
        _build(proposal, expected)
        if _read_record(expected / 'deployment-preparation' / PLAN_FILE) != saved:
            raise ValueError()
        load_policy_files(saved, records / 'deployment-preparation')
        for section, name in (('records', 'review.json'), ('cluster', 'cluster-request.json'),
                              ('credentials', 'cmp-credentials.json'), ('console', 'console-values.json'),
                              ('console', 'console-secret.json'), ('console', 'console-storageclass.json'),
                              ('console', 'console-efs-plan.json')):
            path = section_directory(expected, section) / name
            if path.is_file() and _read_record(path) != _read_record(section_directory(records, section) / name):
                raise ValueError()
        expected_receipts = _creation_receipts(expected, _read_record(expected / 'review.json'),
                                               _read_record(section_directory(expected, 'cluster') / 'cluster-request.json'))
        actual_receipts = _creation_receipts(records, _read_record(records / 'review.json'),
                                             _read_record(section_directory(records, 'cluster') / 'cluster-request.json'))
        # Older revisions did not inherit these records. Preserve their resume
        # links, but never accept a present record with a different resource.
        if any(path not in expected_receipts or value != expected_receipts[path]
               for path, value in actual_receipts.items()):
            raise ValueError()
    return proposal


@dataclass(frozen=True)
class IdentityChange:
    purpose: str
    namespace: str
    account: str
    old_namespace: str
    old_account: str
    role_name: str
    old_role_name: str

    def describe(self):
        return f'{self.old_namespace}/{self.old_account} → {self.namespace}/{self.account} · {self.old_role_name} → {self.role_name}'


@dataclass(frozen=True)
class PolicyAttachment:
    role_arn: str
    changed_role: bool
    policies: tuple
    access_cluster: str = ''


@dataclass(frozen=True)
class IdentityRecoveryProposal:
    source: Path
    destination: Path
    plan_digest: str
    inputs_digest: str
    name_prefix: str
    identities: tuple
    policy_attachments: tuple

    @property
    def changes(self):
        return tuple(item.describe() for item in self.identities)


def _bundle(directory):
    from configuration_checkpoint import deployment_started

    def read(relative):
        return json.loads((directory / relative).read_text(encoding='utf-8'))

    prep = directory / 'deployment-preparation'
    if deployment_started(directory) or (directory / 'console-install-verification.json').exists():
        raise PreparationError(tr('This directory has installation, submission or preparation records. Resume the recorded deployment before changing identities.'))
    plan = read(Path('deployment-preparation') / PLAN_FILE)
    review = read('review.json')
    request = _read_record(section_directory(directory, 'cluster') / 'cluster-request.json')
    name = review['name']
    spec = request['spec']
    if (plan.get('version') != PLAN_VERSION or len(plan['roles']) != 2
            or not re.fullmatch(r'[a-z][a-z0-9-]{2,23}', name) or request['name'] != name
            or review.get('identityRecovery') or review['deployType'] != 'K8S' or spec['deployType'] != 'K8S'
            or review['account'] != plan['account'] or spec['scope'] != plan['account']
            or spec['region'] != review['region'] or plan['region'] != review['region']
            or review['vpc'] != spec['vpc'] or not plan['accessCluster']
            or plan['accessCluster']['name'] != spec['kubernetesClusterId']
            or (review['consoleMode'] == 'new' and review['consoleEksArn'] != plan['accessCluster']['arn'])):
        raise PreparationError(tr('The saved files do not identify a supported original EKS deployment. Keep this directory and return to the wizard to review its configuration.'))
    loaded = load_policy_files(plan, prep)
    for purpose, key, role in zip(('cluster-role', 'console-role'), ('clusterRole', 'consoleRole'), loaded['roles']):
        if role['arn'] != review[key] or role['tags'] != tags(name, purpose):
            raise PreparationError(tr('The saved IAM role differs from the deployment review. Restore the original files before continuing.'))
    return plan, loaded, review, request


def _revised_policies(source, plan, review, changes, prefix):
    documents, replacements, targets = [], {}, []
    for purpose, role in zip(('cluster-role', 'console-role'), plan['roles']):
        change = changes.get(purpose)
        arn = role['arn']
        if change:
            replacements[arn] = arn.rsplit('/', 1)[0] + '/' + change.role_name
        parts = [item['document'] for item in role['policies']]
        if bundle_root(source) == source:
            document = json.loads((source / f'{purpose}-policy.json').read_text())
        else:
            document = {**parts[0], 'Statement': [statement for part in parts for statement in part['Statement']]}
        phases = [item.get('phase') for item in role['policies']]
        if policy_parts(document, phased=any(phases)) != list(zip(phases, parts)):
            raise PreparationError(tr('The saved IAM policy differs from its reviewed policy files. Restore the original bundle and retry.'))
        documents.append(document)
        old_prefix = f'arn:aws:iam::{plan["account"]}:policy/automq-setup-{review["name"]}-{purpose}-'
        new_prefix = f'arn:aws:iam::{plan["account"]}:policy/{prefix}-{purpose}-'
        for index, item in enumerate(role['policies'], 1):
            if item['arn'] != old_prefix + str(index):
                raise ValueError()
            replacements[item['arn']] = new_prefix + str(index)
        replacements[old_prefix + '*'] = new_prefix + '*'
        targets.append((replacements.get(arn, arn), bool(change), new_prefix,
                        plan['accessCluster']['arn'] if purpose == 'console-role' else '', any(phases)))
    attachments = []
    for document, (arn, changed, new_prefix, access_cluster, phased) in zip(documents, targets):
        for statement in document['Statement']:
            resources = statement.get('Resource')
            if isinstance(resources, list):
                statement['Resource'] = [replacements.get(item, item) for item in resources]
            elif isinstance(resources, str):
                statement['Resource'] = replacements.get(resources, resources)
        policies = tuple(new_prefix + str(i) for i, _ in enumerate(policy_parts(document, phased=phased), 1))
        attachments.append(PolicyAttachment(arn, changed, policies, access_cluster))
    return documents, tuple(attachments)


def _inputs_digest(directory, review, request):
    digest = hashlib.sha256(json.dumps([review, request], sort_keys=True).encode())
    files = [('credentials', 'cmp-credentials.json')]
    if review.get('consoleMode') == 'new':
        volume = 'console-efs-plan.json' if review.get('consoleStorage') else 'console-storageclass.json'
        files += [('console', name) for name in ('console-secret.json', 'console-values.json', volume)]
        if review.get('consoleStorage'):
            files.append(('console', 'console-efs.py'))
    for section, name in files:
        path = section_directory(directory, section) / name
        if path.is_symlink():
            raise ValueError('Unexpected symbolic link in deployment inputs')
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def propose_identity_recovery(directory, conflicts):
    source = records_directory(Path(directory).resolve())
    try:
        plan, loaded, review, request = _bundle(source)
        digest = receipt_for(plan)['planSha256']
        name = review['name']
        targets = sorted(item['expectedRole'] for item in conflicts)
        suffix = hashlib.sha256(json.dumps([digest, targets]).encode()).hexdigest()[:8]
        prefix = f'automq-setup-{name}-{suffix}'
        changes = []
        for purpose, role in zip(('cluster-role', 'console-role'), loaded['roles']):
            binding = role.get('binding', {})
            matches = [item for item in conflicts if item['expectedRole'] == role['arn']]
            if not matches:
                continue
            conflict, = matches
            namespace, account = conflict['namespace'], conflict['serviceAccount']
            cluster = binding['cluster']
            if (binding['method'] != 'pod' or not role['create']
                    or cluster['arn'] != plan['accessCluster']['arn'] or cluster['name'] != conflict['cluster']
                    or binding['target'] != f'{cluster["name"]} · {namespace}/{account}'
                    or role['trust'] != trust({}, cluster, namespace, account, 'pod')
                    or role['name'] != f'automq-setup-{name}-{purpose}'):
                raise PreparationError(tr('This service account uses a custom role or trust policy. Choose another service account and review its IAM role in the configuration wizard.'))
            if purpose == 'cluster-role':
                if (request['spec']['kubernetesNamespace'], request['spec']['kubernetesServiceAccount']) != (namespace, account):
                    raise ValueError()
                new_namespace = f'automq-{name}-{suffix}'
            else:
                if review['consoleMode'] != 'new' or (namespace, account) != ('automq-console', 'automq-console'):
                    raise ValueError()
                new_namespace = f'automq-console-{name}-{suffix}'
            changes.append(IdentityChange(purpose, new_namespace, account, namespace, account,
                                          f'{prefix}-{purpose}', role['name']))
        if not changes or len(changes) != len(conflicts):
            raise ValueError()
        _, attachments = _revised_policies(source, loaded, review, {c.purpose: c for c in changes}, prefix)
        root = bundle_root(source)
        return IdentityRecoveryProposal(source, root.with_name(f'{root.name}-identity-{suffix}'),
                                        digest, _inputs_digest(source, review, request), prefix, tuple(changes), attachments)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PreparationError(tr('Could not match the identity conflict to this deployment. Restore the original deployment files and retry.')) from error


def _copy_input(source, destination):
    if source.is_symlink():
        raise PreparationError(tr('The deployment inputs contain a symbolic link. Restore the original files before creating an independent plan.'))
    if source.is_dir():
        destination.mkdir(mode=0o700)
        for item in source.iterdir():
            _copy_input(item, destination / item.name)
    elif source.is_file():
        shutil.copyfile(source, destination)
        destination.chmod(0o600)
    else:
        raise PreparationError(tr('A required deployment input is missing or unreadable. Restore the original deployment files.'))


def _creation_receipts(directory, review, request):
    """Carry only selected, same-deployment resources across identity-only changes."""
    receipts = {}
    try:
        name, account, region, vpc = (review[key] for key in ('name', 'account', 'region', 'vpc'))
        zone_root = directory / 'private-zone-receipts'
        if zone_root.is_symlink() or zone_root.exists() and not zone_root.is_dir():
            raise ValueError()
        reference = f'automq-setup-{account}-{region}-{vpc}-{name}'
        if Path(reference).name != reference:
            raise ValueError()
        relative = Path('private-zone-receipts') / (reference + '.json')
        path = directory / relative
        if path.exists() or path.is_symlink():
            saved = _read_record(path)
            identifier = saved['hostedZoneId']
            if (not isinstance(identifier, str) or not re.fullmatch(r'Z[A-Z0-9]+', identifier)
                    or identifier != review.get('dnsZone', '').removeprefix('/hostedzone/')
                    or identifier != request['spec'].get('dnsZone', '').removeprefix('/hostedzone/')
                    or saved != {'hostedZoneId': identifier, 'domain': f'{name}.automq.internal',
                                 'account': account, 'vpcId': vpc, 'region': region}):
                raise ValueError()
            receipts[relative] = saved

        relative = Path('data-bucket-creation.json')
        path = directory / relative
        if path.exists() or path.is_symlink():
            saved = _read_record(path)
            bucket = f'automq-setup-{name}-{account}-{region}'
            if (saved != {'bucket': bucket, 'account': account, 'region': region, 'deployment': name}
                    or not any(item.get('bucketName') == bucket for item in request['spec'].get('dataBuckets', []))):
                raise ValueError()
            receipts[relative] = saved
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        raise PreparationError(tr('A resource creation receipt does not match this deployment. Restore the original receipt before creating an independent plan.')) from None
    return receipts


def _revised_manual_checks(directory, state, review, changes):
    original = review.pop('manualVerification', None)
    if original is None:
        return
    # The source keeps the original operator attestations. They do not cover a new identity.
    review['identityRecovery']['originalManualResources'] = original.get('resources', [])
    bundle = directory / 'manual-verification'
    region = state['home']['region']
    notes = ['# ' + tr('Verify the revised deployment identities'), '',
             tr('Your original manual checklist is in the original deployment folder. The wizard will check the new IAM roles and service account bindings during preparation.'),
             '', tr('After preparation, run bash verify-manual-resources.sh here to check the recorded role ARNs.'), '']
    lines = ['#!/usr/bin/env bash', 'set -euo pipefail', 'export AWS_PAGER=""']
    for item in changes:
        cluster = state['workload_bindings'][item.purpose][0]['name']
        arn = state[item.purpose.replace('-', '_')]['Arn']
        scope = ['--cluster-name', cluster, '--namespace', item.namespace, '--service-account', item.account]
        expected = tr('Expected IAM role for {0} in {1} · {2}', f'{item.namespace}/{item.account}', cluster, arn)
        notes += ['- ' + expected]
        lines += ['echo ' + shlex.quote(expected),
                  'association=$(' + aws_command(region, 'eks', 'list-pod-identity-associations', *scope,
                                                 '--query', 'associations[0].associationId', '--output', 'text') + ')',
                  'actual=$(' + aws_command(region, 'eks', 'describe-pod-identity-association',
                                            '--cluster-name', cluster, '--query', 'association.roleArn',
                                            '--output', 'text', '--association-id') + ' "$association")',
                  'echo "$actual"', '[[ "$actual" == ' + shlex.quote(arn) + ' ]]']
    write_private(bundle / 'README.md', '\n'.join(notes) + '\n')
    write_private(bundle / 'verify-manual-resources.sh', '\n'.join(lines) + '\n')
    review['manualVerification'] = {
        'status': 'revised-identities-checked-during-preparation', 'checklist': 'manual-verification/README.md',
        'resources': [f'{item.namespace}/{item.account}' for item in changes],
    }


def _build(proposal, directory):
    source = proposal.source
    plan, loaded, review, request = _bundle(source)
    if (receipt_for(plan)['planSha256'] != proposal.plan_digest
            or _inputs_digest(source, review, request) != proposal.inputs_digest):
        raise PreparationError(tr('The original preparation plan changed. Run the check again to review the new targets.'))
    creation_receipts = _creation_receipts(source, review, request)
    state = {'name': review['name'], 'account': plan['account'], 'home': {'region': plan['region']},
             'deploy_type': 'K8S', 'eks': plan['accessCluster'], 'workload_bindings': {}}
    if plan.get('privateDns'):
        state.update(zone={'Id': plan['privateDns']['zoneId']}, vpc={'VpcId': plan['privateDns']['vpcId']})
    changes = {item.purpose: item for item in proposal.identities}
    documents, attachments = _revised_policies(source, loaded, review, changes, proposal.name_prefix)
    if attachments != proposal.policy_attachments:
        raise PreparationError(tr('The original preparation plan changed. Run the check again to review the new targets.'))
    for purpose, role in zip(('cluster-role', 'console-role'), loaded['roles']):
        key = purpose.replace('-', '_')
        review_key = 'clusterRole' if purpose == 'cluster-role' else 'consoleRole'
        name, arn = role['name'], role['arn']
        assumption = role['trust']
        binding = role.get('binding')
        if binding:
            cluster = dict(binding['cluster'])
            namespace, account = binding['target'].split(' · ')[1].split('/')
            method = binding['method']
            if method == 'irsa':
                cluster['identity'] = {'oidc': {'issuer': binding['issuer']}}
            if 'observedAgentReady' in binding:
                observed = {'metadata': {'name': 'eks-pod-identity-agent'}, 'status': {
                    'desiredNumberScheduled': 1, 'numberReady': int(binding['observedAgentReady'])}}
                evidence_key = ('automq-eks' if purpose == 'cluster-role' else 'console-eks') + '_evidence'
                state[evidence_key] = {'daemonsets': {'items': [observed]}}
            change = changes.get(purpose)
            if change:
                name = change.role_name
                arn = role['arn'].rsplit('/', 1)[0] + '/' + name
                namespace, account = change.namespace, change.account
                assumption = trust(state, cluster, namespace, account, method)
                review[review_key] = arn
                if purpose == 'cluster-role':
                    spec = request['spec']
                    if spec['instanceRole'] not in (role['arn'], role['name']):
                        raise ValueError()
                    spec.update(kubernetesNamespace=namespace, kubernetesServiceAccount=account,
                                instanceRole=arn if spec['instanceRole'] == role['arn'] else name)
                else:
                    review['consoleNamespace'] = namespace
            state['workload_bindings'][purpose] = (cluster, namespace, account, method)
        state[key] = {'RoleName': name, 'Arn': arn, 'AssumeRolePolicyDocument': assumption,
                      'create_on_prepare': role['create']}
    for filename in ('console-chart', 'console-secret.json', 'console-values.json', 'console-storageclass.json',
                     'console-efs-plan.json', 'console-efs.py', 'CONSOLE-INSTALL.md'):
        path = section_directory(source, 'console') / filename
        if path.exists():
            _copy_input(path, section_directory(directory, 'console') / filename)
    review['identityRecovery'] = {'sourcePlanSha256': proposal.plan_digest, 'language': current_language(),
                                  'changes': list(proposal.changes)}
    _revised_manual_checks(directory, state, review, proposal.identities)
    write_private(directory / 'review.json', review)
    write_private(section_directory(directory, 'cluster') / 'cluster-request.json', request)
    for path, record in creation_receipts.items():
        write_private(directory / path, record)
    if bundle_root(directory) == directory:
        write_role_authorizations(directory, state, documents, policy_prefix=proposal.name_prefix)
    phased = any('phase' in entry for role in plan['roles'] for entry in role['policies'])
    export_preparation(directory, state, reviewed_policies=documents, policy_prefix=proposal.name_prefix,
                       checked_scheduling=plan.get('eksScheduling'), phased=phased)
    state['api_credentials'] = _read_record(section_directory(source, 'credentials') / 'cmp-credentials.json')
    create_command(directory, state)
    if review['consoleMode'] == 'new':
        from eks_console import rebuild_console_namespace
        rebuild_console_namespace(section_directory(directory, 'console'), {'consoleNamespace': 'automq-console', **review})


def create_identity_recovery(proposal):
    """Publish only a complete bundle. A repeated confirmation can resume the identical copy."""
    dest = proposal.destination
    organized = bundle_root(proposal.source) != proposal.source
    try:
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.automq-identity-') as tmp:
            stage = Path(tmp) / 'bundle'
            if organized:
                stage_records = create_bundle(stage)
            else:
                stage.mkdir(mode=0o700)
                stage_records = stage
            language = current_language()
            if dest.is_dir() and not dest.is_symlink():
                previous = records_directory(dest) / 'review.json'
                if previous.is_file() and not previous.is_symlink():
                    language = json.loads(previous.read_text()).get('identityRecovery', {}).get('language', language)
            if language not in LANGUAGES:
                raise ValueError('Unknown recovery bundle language')
            with use_language(language):
                _build(proposal, stage_records)
                if organized:
                    from deployment_files import export_aws_cli, export_terraform
                    export_aws_cli(stage_records)
                    export_terraform(stage_records)
            if dest.exists() or dest.is_symlink():
                for path in (stage, *stage.rglob('*')):
                    existing = dest / path.relative_to(stage)
                    if (existing.is_symlink() or path.is_dir() != existing.is_dir()
                            or (path.is_file() and path.read_bytes() != existing.read_bytes())):
                        raise PreparationError(tr('A different recovery directory already exists at {0}. Keep it and review its saved plan before continuing.', dest))
            else:
                stage.rename(dest)
            if organized and not (dest / 'README.md').is_file():
                from deployment_files import write_deployment_files
                from final_deployment import resume_command
                with use_language(language):
                    records = records_directory(dest)
                    write_deployment_files(records, resume=resume_command(records))
            if not organized and (proposal.source / 'terraform/main.tf.json').is_file() and not (dest / 'terraform/README.md').is_file():
                from deployment_files import export_terraform

                with use_language(language):
                    export_terraform(dest)
            return records_directory(dest)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise PreparationError(tr('The wizard could not build the independent plan. Check that the original deployment inputs are complete and the parent directory is writable.')) from error
