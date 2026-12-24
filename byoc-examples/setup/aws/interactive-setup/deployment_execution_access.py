"""Describe and check the executor's access when runtime IAM roles already exist."""
import json
from pathlib import Path
import shlex
import tempfile

from core import Back, SetupError, write_private
from deployment_preparation import (CHECK_PROCESS_TIMEOUT, KUBECTL_CHECK_TIMEOUT, RESULT_FILE, ExistingRoleCheckError,
                                    PreparationError, load_policy_files, run, verify_eks_api,
                                    verify_existing_roles, verify_preparation_account)
from i18n import tr


def execution_permissions(review, needs_installation):
    notes = []
    if needs_installation and review['consoleDeploy'] == 'K8S':
        target = review['consoleEksArn'], review.get('consoleNamespace', 'automq-console')
        if review.get('consoleStorage'):
            notes.append(tr('Install Console on EKS {0}, namespace {1}. The executing identity needs to reach the cluster and create the Kubernetes resources in the installation, including the persistent volume and Helm release.',
                            *target))
        else:
            notes.append(tr('Install Console on EKS {0}, namespace {1}. The executing identity needs to reach the cluster and create the Kubernetes resources in the installation, including the storage class and Helm release.',
                            *target))
    elif needs_installation:
        notes.append(tr('Install Console on EC2 in AWS account {0}, Region {1}. The executing AWS identity needs to launch the instance and pass the existing Console role {2} to EC2. Required actions include ec2:RunInstances and iam:PassRole.',
                        review['account'], review['region'], review['consoleRole']))
        summary = review.get('configurationSummary') or {}
        if summary.get('consoleSecurityGroupPlan'):
            notes.append(tr('Creating the selected Console security group requires ec2:CreateSecurityGroup, ec2:CreateTags and ec2:AuthorizeSecurityGroupIngress.'))
        if summary.get('consoleKeyPairGenerated'):
            notes.append(tr('Importing the Console SSH public key requires ec2:ImportKeyPair.'))
        notes.append(tr('The wizard checks the AWS account before launching EC2. AWS evaluates the requested instance permissions when the installer runs.'))
    else:
        notes.append(tr('Continue with the existing Console.'))
    notes.append(tr('Submit the Kafka creation request through Console OpenAPI using a Console service account with permission to create Kafka clusters.'))
    return notes


def verify_installation_access(review):
    verify_preparation_account(review)
    if review['consoleDeploy'] != 'K8S':
        return
    arn = review['consoleEksArn']
    namespace = review.get('consoleNamespace', 'automq-console')
    cluster = {'name': arn.rsplit('/', 1)[-1], 'arn': arn}
    # With EFS the installer creates a static volume instead of the EBS StorageClass.
    storage = 'persistentvolumes' if review.get('consoleStorage') else 'storageclasses.storage.k8s.io'
    resources = [(storage, []), ('secrets', ['-n', namespace]),
                 ('statefulsets.apps', ['-n', namespace]), ('services', ['-n', namespace])]
    if review.get('consoleAccess', {}).get('mode') == 'ingress':
        resources.append(('ingresses.networking.k8s.io', ['-n', namespace]))
    with tempfile.TemporaryDirectory(prefix='automq-install-check-') as folder:
        kubeconfig = Path(folder) / 'config'
        env = verify_eks_api(review['region'], cluster, kubeconfig_path=kubeconfig)
        command = ['kubectl', '--kubeconfig', str(kubeconfig), '--context', arn, KUBECTL_CHECK_TIMEOUT,
                   'auth', 'can-i', 'create']
        for resource, scope in resources:
            try:
                outcome = run([*command, resource, *scope], env=env, timeout=CHECK_PROCESS_TIMEOUT).strip()
            except PreparationError:
                outcome = ''
            if outcome != 'yes':
                raise PreparationError(tr('Could not verify permission to create {0} on {1}. Ask the EKS administrator to check the identity used for this install.',
                                          resource, f'{arn} · {namespace}' if scope else arn))


def confirm_existing_roles(ui, directory, review, plan, receipt, *, prepared, needs_installation, choose):
    root = directory / 'deployment-preparation'
    ui.section(tr('Check the permissions needed to deploy from this machine'))
    for label, role in zip((tr('Console IAM role'), tr('Kafka IAM role')), (review['consoleRole'], review['clusterRole'])):
        ui.explain(f'{label} · {role}')
    for text in execution_permissions(review, needs_installation):
        ui.explain(text)
    ui.explain(tr('The wizard checks the existing roles, policies and bindings before deploying. IAM role preparation stays with you or your administrator.'))
    check = ('check', tr('Check and continue deployment'))
    later = ('later', tr('Save the deployment files and continue later'))
    options = [check, later]
    while True:
        action = choose(ui, tr('How do you want to continue?'), options)
        if action == 'later':
            return False
        if action == 'import':
            try:
                _, raw = ui.file(tr('Path to the administrator’s preparation result'))
                if receipt != json.loads(raw):
                    raise ValueError()
            except Back:
                continue
            except (OSError, TypeError, ValueError, SetupError):
                ui.show_error(tr('Could not import the preparation result'),
                              SetupError(tr('The preparation result is missing or does not match this plan.')))
                continue
            write_private(root / RESULT_FILE, receipt)
            prepared = True
        try:
            if not prepared:
                verify_existing_roles(load_policy_files(plan, root))
                write_private(root / RESULT_FILE, receipt)
                prepared = True
            if needs_installation:
                verify_installation_access(review)
        except PreparationError as error:
            recovery = ()
            if not prepared:
                verify = root / 'verify-deployment.sh'
                recovery = (tr('Ask an administrator to verify the reviewed roles and return preparation-result.json.'),
                            shlex.join(['bash', str(verify)])) if verify.is_file() else (
                                tr('Ask an administrator to check the role guides and return a matching preparation result.'),)
            reason = tr(error.template, *error.values) if isinstance(error, ExistingRoleCheckError) else str(error)
            ui.show_error(tr('Could not verify deployment access'), SetupError(reason), recovery=recovery)
            options = [check, ('import', tr('Import the administrator’s deployment permissions receipt')), later] if not prepared else [check, later]
            continue
        return True
