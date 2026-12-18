"""Run or hand off the final installation and Kafka submission for a prepared plan."""
from deployment_layout import bundle_root, records_directory, section_directory
from contextlib import contextmanager, nullcontext
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time

from urllib.parse import urlsplit

from cluster_readiness import WAIT_SECONDS, follow_cluster, kafka_cli_check, saved_kafka_connection
from cmp_sign import METADATA_PATH, console_origin, console_requirements, creation_instance_id, generate_bundle, service_credentials
from console import (CONSOLE_HTTPS_FILES, CONSOLE_SSH_KEY, PREPARE_CONSOLE_GROUP, PREPARE_SSH_KEY, PUBLIC_EC2_MODES,
                     ec2_install_entry, public_console_tunnel)
from console_install_diagnostics import diagnose_stage
from core import Back, RetryNode, SetupError, aws_command, received_script_command, write_private
from deployment_operation import child_options
from eks_console import eks_install_entry, submission_port_forward
from deployment_preparation import (DNS_CHECK_PREFIX, DNS_CHECK_REASONS, DNS_CHECK_RECOVERY, EKS_CHECK_PREFIX,
                                    SCHEDULING_CHECK_PREFIX, scheduling_inputs,
                                    PLAN_FILE, PLAN_VERSION, RESULT_FILE, EKSPreparationCheckError, PreparationError,
                                    dns_check_command, eks_endpoint_command, eks_probe_command, load_policy_files,
                                    kube_check_category, local_eks_route, prepare_eks_environment, private_dns_target, receipt_for, run,
                                    verify_eks_api, verify_preparation_account)
from handoff import show_deployment_handoff
from i18n import current_language, tr
from progress import operation
from readiness_wait import Observation, Policy, State, wait
from step_info import EKS_ENDPOINT
from wizard_diagnostics import fail_operation, mark_completed, mark_prepared, pause, record_wait_progress
from templates.console_efs import ACCESS_POINT, FILE_SYSTEM, PLAN as CONSOLE_EFS_PLAN, PV as CONSOLE_EFS_PV, RECEIPT as CONSOLE_EFS_RECEIPT, SCRIPT as CONSOLE_EFS_SCRIPT


EXECUTION_FILE = 'deployment-execution.json'
CONSOLE_READY_SECONDS = 180
SUBSCRIPTION_REFRESH_SECONDS = 60


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def pick(ui, title, options):
    return ui.choose(title, lambda: options, lambda x: x[1], lambda x: x[0],
                     options[0], refresh=False)[0]


def show_execution_details(ui, details):
    ui.notice_heading(tr('Check details'), 'details')
    for line in details:
        ui.show(line)
    ui.show('')


@contextmanager
def console_tunnel(directory, *, command=None, port='0', env=None):
    directory = directory.resolve()
    review_file = directory / 'review.json'
    review = read_json(review_file) if review_file.is_file() else {}
    if env is None and review.get('consoleEksArn'):
        env = local_eks_route(review['consoleEksArn'])
    directory = section_directory(directory, 'console')
    with forward_console_process(directory, command or ['bash', str(directory / 'access-console.sh'), port], env) as address:
        yield address


@contextmanager
def forward_console_process(directory, command, env, *,
                            ready=rb'^Forwarding from 127[.]0[.]0[.]1:(\d+) ->', failure=None, guarded=False):
    # Wait for kubectl itself to report a bound port. A different process may own 8080.
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(command, cwd=directory, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True, env=env)
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and process.poll() is None:
                match = re.search(ready, os.pread(log.fileno(), 65536, 0), re.M)
                if match:
                    origin = 'http://127.0.0.1:' + match[1].decode('ascii')
                    yield (origin, process) if guarded else origin
                    return
                time.sleep(0.15)
            timed_out = process.poll() is None
            if failure:
                from native_console_ssh import classify
                reason = classify(os.pread(log.fileno(), 65536, 0), timed_out=timed_out)
                raise PreparationError(failure, category=reason, timed_out=timed_out)
            output = os.pread(log.fileno(), 65536, 0).decode(errors='replace')
            category = kube_check_category(PreparationError(output, timed_out=timed_out))
            raise PreparationError(tr('Port forwarding did not start. Check access to the EKS API and permission to port-forward.'),
                                   category=category, timed_out=timed_out)
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def dns_preparation_failure(error, plan):
    target = (plan or {}).get('privateDns')
    if not target:
        return None
    category = next((line.removeprefix(DNS_CHECK_PREFIX) for line in str(error).splitlines()
                     if line.startswith(DNS_CHECK_PREFIX)), None)
    if category not in DNS_CHECK_REASONS:
        return None
    zone, vpc, region = target['zoneId'], target['vpcId'], plan['region']
    return SetupError(
        tr(DNS_CHECK_REASONS[category], zone, vpc, region),
        details=(tr('In the output, HostedZone.Config.PrivateZone must be true. Under VPCs, look for the target VPC ID and Region in the same entry.'),
                 shlex.join(dns_check_command(region, zone))),
        recovery=(tr(DNS_CHECK_RECOVERY[category]),
                  tr('This run stopped before changing IAM or Kubernetes resources. After fixing the issue, retry preparation from this same directory.')),
    )


def preparation_failure(error):
    report = str(error)
    if SCHEDULING_CHECK_PREFIX + 'managed-node-group' in report.splitlines():
        lines = report.splitlines()
        start = lines.index(SCHEDULING_CHECK_PREFIX + 'managed-node-group') + 1
        return SetupError(tr('The selected EKS node group did not pass the Kafka scheduling checks.'),
                          details=tuple(lines[start:start + 2]),
                          recovery=(tr('Check the node group taints, matching nodes in the selected availability zones, and available capacity. Correct the deployment settings or the node group and retry.'),))
    summary = report.lower()
    if 'check access to the eks kubernetes api' in summary:
        reason = tr('The machine running preparation could not reach the Kubernetes API to configure a service account.')
        action = tr('Check VPN, proxy and EKS endpoint access from this machine, or hand off to a platform administrator who can reach the cluster.')
    elif 'kubernetes denied access to the target' in summary:
        reason = tr('Kubernetes denied access to the namespace or service account used for deployment.')
        action = tr('Ask the EKS administrator to verify that the identity running preparation can read and configure the affected namespace and service account.')
    elif 'the aws session expired' in summary or ('for an expired session' in summary and 'expiredtoken' in summary):
        reason = tr('The AWS CLI session used for deployment preparation has expired.')
        action = tr('Sign in again with the AWS CLI configuration for this deployment and check the account before retrying.')
    elif 'aws denied this request' in summary or 'aws returned accessdenied' in summary or 'aws returned unauthorizedoperation' in summary:
        reason = tr('AWS denied a request to prepare the deployment permissions.')
        action = tr('Check the active AWS CLI identity, then ask the AWS administrator to verify that it can perform the operation shown in diagnostics.')
    else:
        reason = tr('The preparation command stopped before confirming all required permissions and role bindings.')
        action = tr('Check the named preparation steps with your AWS or EKS administrator.')
    blocked = re.findall(r'^Could not confirm ([a-zA-Z0-9_/ .:@+=,-]{1,240})\.$', report, re.M)
    if blocked:
        reason += ' ' + tr('Steps requiring attention: {0}.', ', '.join(blocked))
    # Extract only fixed status fields from the child process. Its complete output is never printed.
    details = ['aws sts get-caller-identity']
    details += re.findall(r'^AWS [a-z0-9-]+ [a-z0-9-]+ in [a-z0-9-]+(?: \([a-z0-9-]+\))? did not complete\.$', report, re.M)
    details += re.findall(r'^Technical details: (?:AWS error code [A-Za-z0-9._-]+|(?:binding script|command) exit code \d+)\.$', report, re.M)
    return SetupError(reason, details=details, recovery=(
        action,
        tr('Some AWS or EKS changes may already be in place. Rerun preparation from this same directory after fixing the issue. The script checks resources before applying missing changes.'),
        tr('If you need an administrator, choose to show the preparation directory and command, then import the administrator’s preparation-result.json to continue.'),
    ))


def reviewed_binding_conflicts(evidence, plan, target):
    """Only show the service accounts and expected roles in the operator's plan."""
    reported = evidence.get('conflicts', []) if isinstance(evidence, dict) else []
    if not isinstance(reported, list):
        return []
    role_pattern = r'arn:[a-z0-9-]+:iam::[0-9]{12}:role/[A-Za-z0-9_+=,.@/-]{1,576}'
    conflicts = []
    for role in plan.get('roles', []):
        binding = role.get('binding') or {}
        if binding.get('method') != 'pod' or binding.get('cluster') != target:
            continue
        for item in reported:
            if not isinstance(item, dict) or item.get('cluster') != target['name']:
                continue
            namespace, service = item.get('namespace'), item.get('serviceAccount')
            actual, expected = item.get('actualRole'), item.get('expectedRole')
            if not all(isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', value)
                       for value in (namespace, service)):
                continue
            if (binding.get('target') != f'{target["name"]} · {namespace}/{service}'
                    or expected != role.get('arn') or actual == expected
                    or not all(isinstance(value, str) and re.fullmatch(role_pattern, value)
                               for value in (actual, expected))):
                continue
            conflicts.append(dict(cluster=target['name'], namespace=namespace, serviceAccount=service,
                                  actualRole=actual, expectedRole=expected))
            break
    return conflicts


class EKSPreparationFailure(SetupError):
    def __init__(self, message, *, details, recovery, conflicts, endpoint_cluster):
        super().__init__(message, details=details, recovery=recovery)
        self.conflicts = conflicts
        self.endpoint_cluster = endpoint_cluster


def eks_preparation_failure(error, plan):
    report = str(error)
    targets = {binding['cluster']['name']: binding['cluster'] for role in plan.get('roles', [])
               if (binding := role.get('binding')) and binding.get('cluster')}
    region = plan['region']
    category = target = None
    early = False
    evidence = error.diagnostic if isinstance(error, EKSPreparationCheckError) else None
    if evidence is None:
        for line in report.splitlines():
            if line.startswith(EKS_CHECK_PREFIX):
                try:
                    evidence = json.loads(line[len(EKS_CHECK_PREFIX):])
                except ValueError:
                    pass
                break
    if (isinstance(evidence, dict) and evidence.get('region') == region
            and isinstance(evidence.get('cluster'), str) and isinstance(evidence.get('category'), str)):
        target = targets.get(evidence['cluster'])
        category = evidence['category']
        early = target is not None
    if not category and len(targets) == 1:
        # Older preparation bundles do not report a structured category.
        target = next(iter(targets.values()))
        if 'check access to the eks kubernetes api' in report.lower():
            category = 'kube_network'
        elif 'kubernetes denied access to the target' in report.lower():
            category = 'kube_access'
    if not category or not target:
        return None

    reasons = {
        'kube_network': tr('This machine could not reach the Kubernetes API for {0} in {1}. AutoMQ needs it to configure the deployment service accounts.'),
        'kube_login': tr('Kubernetes did not authenticate the AWS identity used to reach {0} in {1}.'),
        'kube_access': tr('Kubernetes denied access for deployment preparation on {0} in {1}.'),
        'kube_tls': tr('This machine could not verify the Kubernetes API TLS connection for {0} in {1}.'),
        'kube_error': tr('The Kubernetes API check did not return a usable response for {0} in {1}.'),
        'aws_credentials': tr('The AWS credentials for the connectivity check on {0} in {1} are missing or expired.'),
        'aws_access': tr('The current AWS identity could not read the EKS configuration for {0} in {1}.'),
        'aws_network': tr('The AWS CLI could not reach the regional service API to look up EKS cluster {0} in {1}.'),
        'aws_error': tr('The AWS CLI did not return usable cluster configuration for {0} in {1}.'),
        'missing_aws': tr('The connectivity check for {0} in {1} could not start the AWS CLI.'),
        'missing_kubectl': tr('The connectivity check for {0} in {1} could not start kubectl.'),
        'cluster_not_ready': tr('EKS cluster {0} in {1} is not ACTIVE. Deployment preparation needs an active cluster.'),
        'cluster_mismatch': tr('AWS returned a different EKS cluster from the reviewed target {0} in {1}.'),
        'pod_identity_conflict': tr('Deployment preparation found an existing Pod Identity association on {0} in {1} that uses a different IAM role.'),
    }
    if category not in reasons:
        return None

    name = target['name']
    reason = reasons[category].format(name, region)
    conflicts = reviewed_binding_conflicts(evidence, plan, target)
    details = []
    for conflict in conflicts:
        account = f'{conflict["namespace"]}/{conflict["serviceAccount"]}'
        actual, expected = conflict['actualRole'], conflict['expectedRole']
        reason += '\n' + tr('Service account {0} uses {1}. This plan requires {2}.', account,
                            actual.rsplit('/', 1)[-1], expected.rsplit('/', 1)[-1])
        details.append(tr('Service account {0}\nCurrent IAM role · {1}\nIAM role in this plan · {2}',
                          account, actual, expected))
    if category != 'pod_identity_conflict':
        details.extend([
            tr('Run these read-only checks in the same environment and with the same AWS CLI configuration used to start the wizard.'),
            tr('1. Confirm that Account and Arn match the AWS account and identity meant to run preparation.'),
            'aws sts get-caller-identity',
            '',
            tr('2. Check how EKS cluster {0} accepts Kubernetes API traffic.', name),
            eks_endpoint_command(region, target),
            tr('Public=false and Private=true means the machine needs a route and DNS to the cluster VPC. When Public=true, check whether the machine’s actual outbound IP is in PublicCIDRs. A VPN or proxy can change that IP.'),
            tr('AccessDenied here means the AWS identity needs eks:DescribeCluster for this cluster. A successful AWS response alone does not establish Kubernetes API connectivity.'),
            '',
            tr('3. Check the Kubernetes API using a temporary kubeconfig.'),
            eks_probe_command(region, target),
            tr('A JSON response with gitVersion means the API is reachable. A timeout, EOF or DNS error means you should check the network route and proxy. Unauthorized or Forbidden means the API responded and the EKS administrator should check the AWS identity and Kubernetes permissions.'),
            tr('AWS documentation · {0}', EKS_ENDPOINT[1]),
        ])
    pending_roles = {conflict['expectedRole'] for conflict in conflicts}
    can_replan = plan.get('version') == PLAN_VERSION and all(
        role.get('create') is True for role in plan['roles'] if role.get('arn') in pending_roles)
    can_add_cidr = (category == 'kube_network' and early and evidence.get('publicAccess') is True
                    and evidence.get('publicRestricted') is True)
    incomplete = evidence.get('podIdentityCheckFailure') if early else None
    if incomplete is not None and not isinstance(incomplete, str):
        incomplete = 'aws_error'
    reported = evidence.get('conflicts', []) if early else []
    repairable = (early and len(targets) == 1 and not incomplete and isinstance(reported, list)
                  and len(conflicts) == len(reported) and (not conflicts or can_replan)
                  and (can_add_cidr or (category == 'pod_identity_conflict' and bool(conflicts))))
    if incomplete:
        reason += '\n' + tr('AWS could not finish checking which IAM roles already use the deployment service accounts.')
    if repairable:
        first = tr('The wizard will check which changes are needed and show them together. Confirm once to apply them and retry preparation.')
    elif incomplete:
        first = {
            'aws_credentials': tr('Renew the AWS session used by the wizard, then retry preparation so it can check all service account bindings.'),
            'aws_network': tr('Restore access to the regional EKS service API, then retry preparation so the wizard can check all service account bindings.'),
            'aws_access': tr('Ask the EKS administrator for eks:ListPodIdentityAssociations and eks:DescribePodIdentityAssociation on the target cluster, or hand off the preparation directory. Then retry preparation.'),
        }.get(incomplete, tr('Retry preparation after the regional EKS service can list and describe Pod Identity associations for the target cluster.'))
    elif category in {'missing_aws', 'missing_kubectl'}:
        first = tr('Install the missing command in the environment running the wizard, then choose “View diagnostics and verification commands” to verify the connection.')
    elif category == 'aws_credentials':
        first = tr('Sign in again with the AWS CLI profile used to start the wizard. Then choose “View diagnostics and verification commands” to confirm the identity and connection.')
    elif category == 'cluster_not_ready':
        first = tr('Choose “View diagnostics and verification commands” and wait for the cluster status to become ACTIVE before retrying.')
    elif category == 'cluster_mismatch':
        first = tr('Check the selected cluster and AWS account against the original deployment plan. Restore the reviewed deployment files before retrying.')
    elif category == 'pod_identity_conflict':
        first = tr('Check the Pod Identity associations in the target EKS cluster against the service accounts and role ARNs in the plan.')
    elif (category == 'kube_network' and early and evidence.get('publicAccess') is False
          and evidence.get('privateAccess') is True):
        first = tr('This cluster uses a private Kubernetes endpoint. Local execution needs a connection to its VPC, such as your organization’s VPN.')
    elif category == 'kube_network' and early and evidence.get('publicAccess') is True:
        first = tr('Local execution needs a route to the Kubernetes endpoint. For public access, use a network whose outbound IP the EKS cluster allows. If a private endpoint is enabled, a network connected to the cluster VPC can also reach it.')
    else:
        first = tr('Choose “View diagnostics and verification commands”. Run the checks from the same environment as the wizard to see whether the connection, login or Kubernetes permissions need fixing.')
    recovery = [first]
    if conflicts and not can_replan:
        recovery.append(tr('To keep the existing bindings, return to configuration and select a dedicated service account and IAM role for the new workload. This plan cannot automatically replace the selected role.'))
    recovery.append(tr('No deployment permissions or role bindings changed in this attempt.') if early else
                    tr('Some deployment resources may already be configured. Retry from the original directory so the script can check them before filling in the missing items.'))
    if not repairable:
        recovery.extend([
            tr('After fixing the reported issue, choose “Retry preparation from this machine” to reuse the same deployment directory.'),
            tr('If this environment cannot reach EKS or lacks access, choose “Show the preparation directory and command for an administrator”. Send only the deployment-preparation directory and shown command. Import the returned preparation-result.json to continue.'),
        ])
    return EKSPreparationFailure(reason, details=details, recovery=recovery, conflicts=conflicts if repairable else [],
                                 endpoint_cluster=name if repairable and can_add_cidr else None)


def endpoint_recovery_error(error):
    reason = {
        'endpoint_changed': tr('The public IP address or the EKS endpoint settings changed after the preview. Review a fresh preview before applying an access rule.'),
        'endpoint_busy': tr('EKS is processing another operation. Retry the preview when the cluster status returns to ACTIVE.'),
        'endpoint_failed': tr('EKS did not complete the approved access change. Check the update in the EKS cluster’s update history before retrying.'),
        'endpoint_unknown': tr('The wizard could not verify the final state of the EKS update. Open the cluster’s update history to check its status before requesting another change.'),
        'endpoint_egress': tr('AWS could not verify this machine’s public IPv4 address. The wizard needs a verified address to propose a single-IP rule.'),
        'aws_access': tr('AWS denied the endpoint access request. The identity updating the cluster needs eks:UpdateClusterConfig and permission to read the cluster and update status.'),
        'aws_credentials': tr('The AWS session has expired or is unavailable. Use the deployment account’s active AWS session and retry from this directory.'),
    }.get(error.category)
    update_id = getattr(error, 'update_id', None)
    details = (tr('EKS update ID · {0}', update_id),) if update_id else ()
    return SetupError(reason or str(error), details=details, recovery=(
        tr('Return to the preparation menu to retry or choose another way to continue.'),))


def show_identity_changes(ui, proposal):
    ui.explain(tr('The wizard will save the revised plan in {0}. The original plan and existing workload bindings are kept.', proposal.destination))
    for change in proposal.changes:
        ui.show(change)
    ui.section(tr('IAM policies and EKS access'))
    ui.explain(tr('Preparation creates or reuses the following managed policies and attaches them to the roles shown. Existing policies stay attached.'))
    for attachment in proposal.policy_attachments:
        if attachment.changed_role:
            ui.explain(tr('Dedicated IAM role for this deployment · {0}', attachment.role_arn))
        else:
            ui.explain(tr('IAM role retained from the original plan · {0}. Any workloads using this role also receive the permissions below.', attachment.role_arn))
        for arn in attachment.policies:
            ui.show('  ' + arn)
        if attachment.access_cluster:
            ui.explain(tr('EKS also grants this Console role AmazonEKSClusterAdminPolicy across the whole cluster · {0}', attachment.access_cluster))


def review_local_repair(ui, command, plan, failure, *, allow_endpoint_repair=False):
    from eks_endpoint_access import apply_endpoint_access, propose_endpoint_access
    from identity_recovery import create_identity_recovery, propose_identity_recovery, remember_selected_revision

    revision = None
    try:
        identities = (propose_identity_recovery(command.parent.parent, failure.conflicts)
                      if failure.conflicts else None)
        endpoint = None
        if failure.endpoint_cluster:
            with operation(ui.show, tr('Checking this machine’s public IPv4 address with AWS'), stage='eks.public_source_ip'):
                try:
                    endpoint = propose_endpoint_access(plan, failure.endpoint_cluster)
                except PreparationError as error:
                    if error.category != 'aws_access':
                        raise
                    raise SetupError(
                        tr('AWS denied a read-only check while building the EKS repair plan.'),
                        details=(str(error),),
                        recovery=(tr('Verify the AWS identity running the wizard and its eks:DescribeCluster permission on the target cluster. Then retry from this machine.'),)) from error
            if endpoint is None:
                target = next(role['binding']['cluster'] for role in plan['roles'] if role.get('binding')
                              and role['binding']['cluster']['name'] == failure.endpoint_cluster)
                with operation(ui.show, tr('Checking the current Kubernetes API connection'), stage='eks.api_connectivity'):
                    try:
                        verify_eks_api(plan['region'], target, os.environ.copy())
                    except EKSPreparationCheckError as error:
                        diagnosis = eks_preparation_failure(error, plan)
                        if error.category != 'kube_network':
                            if diagnosis:
                                raise diagnosis from error
                            raise
                        raise SetupError(
                            tr('The current EKS settings have no public IPv4 rule to add, and the Kubernetes API check still failed.'),
                            details=diagnosis.details if diagnosis else (),
                            recovery=(tr('Connect this machine to the cluster VPC or hand the preparation directory to an administrator who can reach the cluster. Then retry preparation.'),)) from error
        if not identities and not endpoint:
            return True

        ui.section(tr('Repair plan for this deployment'))
        if identities:
            ui.section(tr('Service accounts for the new deployment'))
            show_identity_changes(ui, identities)
        if endpoint:
            ui.section(tr('Allow this machine to reach the Kubernetes API'))
            ui.explain(tr('EKS cluster · {0}', endpoint.cluster_arn))
            ui.explain(tr('Existing allowed ranges · {0}', ', '.join(endpoint.previous_cidrs)))
            ui.explain(tr('Add {0} to the allowed public IPv4 ranges. EKS will keep the existing ranges. This change stays in effect after preparation until an EKS administrator removes it.', endpoint.cidr))
        if identities or not allow_endpoint_repair:
            ui.explain(tr('After approval, the wizard applies these changes, checks connectivity and service account bindings again, and runs permission preparation. Console installation has its own confirmation.'))
            if pick(ui, tr('Apply the proposed repairs and retry deployment preparation?'), [
                ('cancel', tr('Cancel and return to preparation')),
                ('apply', tr('Apply all changes and retry preparation')),
            ]) != 'apply':
                return False
        if identities:
            revision = create_identity_recovery(identities)
        if endpoint:
            with operation(ui.show, tr('Updating EKS endpoint access'), stage='eks.endpoint_update'):
                apply_endpoint_access(plan, endpoint)
        if revision:
            try:
                if allow_endpoint_repair:
                    revised_review = read_json(revision / 'review.json')
                    revised_request = read_json(section_directory(revision, 'cluster') / 'cluster-request.json')
                    revised_plan = read_json(revision / 'deployment-preparation' / PLAN_FILE)
                    digest = execution_digest(revised_review, revised_request, receipt_for(revised_plan))
                    if not os.path.lexists(revision / EXECUTION_FILE):
                        save_execution_choice(revision / EXECUTION_FILE, digest, 'local', allow_endpoint_repair=True)
                remember_selected_revision(identities)
            except (OSError, ValueError):
                ui.explain(tr('The revised deployment is ready, but the original folder could not save its resume link. Use this command to return to the revised folder.'))
                ui.show(resume_command(revision))
        return revision or True
    except Back:
        return False
    except (PreparationError, SetupError, OSError) as error:
        if isinstance(error, SetupError):
            notice = error
        elif isinstance(error, PreparationError):
            notice = endpoint_recovery_error(error)
        else:
            notice = SetupError(tr('The wizard could not read or save the deployment files. Check access to the preparation directory and its parent, then retry.'))
        recovery = (tr('The revised plan is saved in {0}. Resume from this directory after the endpoint issue is resolved.', revision),
                    resume_command(revision)) if revision else ()
        ui.show_error(tr('Preparation could not continue'), notice, recovery=recovery)
        return False


def prepare_permissions(ui, command, receipt, plan=None, *, start_local=False, allow_endpoint_repair=False):
    command = command.resolve()
    args = ['bash', str(command)]
    options = [('handoff', tr('Show the preparation directory and command for an administrator')),
               ('local', tr('Run the script from this machine to configure deployment permissions and role bindings in AWS')),
               ('import', tr('Import the administrator’s deployment permissions receipt')),
               ('later', tr('Finish preparation later'))]
    creates_profiles = plan and any(role.get('instanceProfile') for role in plan['roles'])
    if creates_profiles:
        options[1] = ('local', tr('Create the IAM roles and configure permissions from this machine'))
        options[0], options[1] = options[1], options[0]
    ui.show(tr('Preparation directory: {0}', command.parent))
    if creates_profiles:
        ui.explain(tr('Deployment preparation creates the planned IAM roles and EC2 instance profiles when missing, then applies the reviewed runtime policies before installation and cluster creation.'))
    ui.explain(tr('Choose local execution to apply the Console and Kafka permissions with this machine’s AWS identity. The wizard checks the result and continues automatically. README.md lists the permissions in this plan.'))
    details = ()
    eks_failure = None
    prefer_diagnostics = False
    offer_repair = True
    title = tr('Deployment permission preparation failed')
    mismatch = SetupError(tr('The preparation result is missing or does not match this plan.'),
                          recovery=(tr('Run the original preparation script and use the new preparation-result.json.'),
                                    shlex.join(args)))
    while True:
        actions = options
        if details or eks_failure:
            diagnostic = ('details', tr('View diagnostics and verification commands'))
            retry = [('local', tr('Retry preparation from this machine')) if key == 'local' else (key, label)
                     for key, label in options]
            actions = [diagnostic, *retry] if prefer_diagnostics else [*retry, diagnostic]
            if eks_failure and (eks_failure.endpoint_cluster or eks_failure.conflicts):
                actions = [('repair', tr('Recheck from this machine and continue')),
                           *((key, label) for key, label in actions if key != 'local')]
        if start_local:
            action, start_local = 'local', False
        else:
            action = pick(ui, tr('Who will prepare the deployment?'), actions)
            offer_repair = True
        if action == 'later':
            return False
        if action == 'details':
            show_execution_details(ui, details)
            continue
        if action == 'handoff':
            ui.explain(tr('To prepare permissions on this machine, copy this command into a terminal with the deployment permissions described in README.md.'))
            ui.show(shlex.join(args))
            ui.explain(tr('For an administrator on another machine, send only the preparation directory and the following command. Ask them to review README.md and return {0} after the script succeeds.', RESULT_FILE))
            ui.show(received_script_command(command.name))
            continue
        if action in ('local', 'repair'):
            details = ()
            eks_failure = None
            prefer_diagnostics = False
            try:
                with operation(ui.show, tr('Preparing deployment permissions'), stage='deploy.permission_preparation'):
                    # Older reviewed packages do not select a working EKS route themselves.
                    # Keep their scripts and policies intact and pass the route to the child.
                    env = None
                    if plan and any(role.get('binding') for role in plan['roles']):
                        runner = command.with_name('deployment_preparation.py')
                        if not runner.is_file() or runner.read_bytes() != Path(__file__).with_name(runner.name).read_bytes():
                            reviewed = load_policy_files(plan, command.parent)
                            verify_preparation_account(reviewed)
                            env = prepare_eks_environment(reviewed)
                    lock_options = (child_options(command.parent.parent, env)
                                    if command.with_name('deployment_operation.py').is_file() else {'env': env})
                    run(args, timeout=None, **lock_options)
                if read_json(command.parent / RESULT_FILE) == receipt:
                    return True
            except PreparationError as error:
                eks_failure = eks_preparation_failure(error, plan) if plan is not None else None
                dns_failure = dns_preparation_failure(error, plan)
                failure = eks_failure or dns_failure or preparation_failure(error)
                prefer_diagnostics = bool(eks_failure)
                details = failure.details
                preview = offer_repair and eks_failure and (eks_failure.endpoint_cluster or eks_failure.conflicts)
                # The form normally defers its error card until the next input. Here the
                # cause belongs above the preview, before the operator reads the changes.
                ui.show_error(tr('Private hosted zone check failed') if dns_failure else title,
                              failure, expand=not preview)
                if preview:
                    result = review_local_repair(ui, command, plan, eks_failure,
                                                 allow_endpoint_repair=allow_endpoint_repair)
                    if isinstance(result, Path):
                        return result
                    start_local = result
                # If the automatic retry still fails, leave control at the recovery menu.
                offer_repair = not start_local
                continue
            except (OSError, ValueError):
                pass
            ui.show_error(title, mismatch)
            continue
        try:
            _, raw = ui.file(tr('Path to the administrator’s preparation result'))
        except Back:
            continue
        except SetupError as error:
            ui.show_error(tr('Could not import the preparation result'), error, recovery=(
                tr('Choose the preparation-result.json file returned by your administrator and import it again.'),))
            continue
        try:
            imported = json.loads(raw)
        except ValueError:
            ui.show_error(tr('Could not import the preparation result'),
                          SetupError(tr('The selected file is not readable as a preparation result.'), recovery=(
                              tr('Ask the administrator to return preparation-result.json from the same preparation directory, then import it again.'),)))
            continue
        if imported != receipt:
            ui.show_error(tr('Could not import the preparation result'), mismatch)
            continue
        try:
            write_private(command.parent / RESULT_FILE, receipt)
        except OSError:
            ui.show_error(tr('Could not import the preparation result'),
                          SetupError(tr('The selected result matches this plan, but the wizard could not save it.'), recovery=(
                              tr('Restore write access to the original preparation directory, then import the same result again.'),)))
            continue
        ui.explain(tr('The administrator’s result matches this deployment plan.'))
        return True


def installation_target(review):
    return {key: review.get(key) for key in ('name', 'account', 'region', 'environmentId', 'vpc',
                                             'consoleDeploy', 'consoleEksArn', 'consoleNamespace')}


def package_installation(directory, filenames, review):
    archive = directory / 'console-install.tgz'
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
        temporary = Path(output.name)
    try:
        with tarfile.open(temporary, 'w:gz', format=tarfile.PAX_FORMAT,
                          pax_headers={'automq.installation.target': json.dumps(installation_target(review))}) as bundle:
            for name in filenames:
                bundle.add(directory / name, arcname=name)
        temporary.replace(archive)
    finally:
        temporary.unlink(missing_ok=True)
    return archive


CONSOLE_VERIFICATION = 'console-install-verification.json'


def matching_installation_handoff(directory, files, review):
    """Match the packaged inputs to this deployment without extracting secrets."""
    archive = directory / 'console-install.tgz'
    try:
        if not archive.is_file() or archive.is_symlink():
            return None
        with archive.open('rb') as source:
            with tarfile.open(fileobj=source, mode='r:gz') as bundle:
                entries = bundle.getmembers()
                target = installation_target(review)
                metadata = bundle.pax_headers.get('automq.installation.target')
                if metadata is not None and json.loads(metadata) != target:
                    return None
                members = {member.name: member for member in entries}
                if len(members) != len(entries):
                    return None
                names = list(files)
                if names[0] == 'install-console-eks.sh' and names[0] not in members:
                    names[0] = 'deploy-console-eks.sh'
                optional = (['console-storageclass.json.uid', 'console-secret.json.uid']
                            if review['consoleDeploy'] == 'K8S' else ['console-launch.json'])
                if review.get('consoleStorage'):
                    optional.append(CONSOLE_EFS_RECEIPT)
                    if review['consoleDeploy'] == 'K8S':
                        optional.extend([CONSOLE_EFS_PV, CONSOLE_EFS_PV + '.uid', 'console-eks.pending.uid'])
                names.extend(name for name in optional if name in members)
                paths = [directory / name for name in names]
                if (directory / 'console-chart') in paths:
                    paths.extend((directory / 'console-chart').rglob('*'))
                if len(paths) != len(members):
                    return None
                for path in paths:
                    member = members.get(path.relative_to(directory).as_posix())
                    if member is None or path.is_symlink():
                        return None
                    if path.is_dir() and member.isdir():
                        continue
                    elif path.is_file() and member.isfile() and member.size == path.stat().st_size:
                        with bundle.extractfile(member) as archived, path.open('rb') as saved:
                            for chunk in iter(lambda: saved.read(65536), b''):
                                if chunk != archived.read(len(chunk)):
                                    return None
                    else:
                        return None
            source.seek(0)
            digest = hashlib.sha256()
            for chunk in iter(lambda: source.read(65536), b''):
                digest.update(chunk)
        return {'version': 1, 'target': target, 'archiveSha256': digest.hexdigest()}
    except (OSError, EOFError, ValueError, tarfile.TarError):
        return None


def has_console_install_receipt(directory, helm):
    directory = section_directory(directory, 'console')
    marker = directory / ('console-eks.uid' if helm else 'console-installed.json')
    if not marker.exists() and not marker.is_symlink():
        return False
    try:
        if marker.is_symlink() or not marker.is_file():
            raise ValueError()
        efs_plan = directory / CONSOLE_EFS_PLAN
        efs = efs_plan.is_file()
        if efs:
            receipt = read_json(directory / CONSOLE_EFS_RECEIPT)
            if (receipt['planSha256'] != hashlib.sha256(efs_plan.read_bytes()).hexdigest()
                    or not re.fullmatch(FILE_SYSTEM, receipt['fileSystemId'])
                    or not re.fullmatch(ACCESS_POINT, receipt['accessPointId'])):
                raise ValueError()
        if helm:
            if not re.fullmatch(r'[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}', marker.read_text().strip()):
                raise ValueError()
        else:
            installed = read_json(marker)
            if (not isinstance(installed, dict) or not isinstance(installed.get('PrivateIp'), str)
                    or not re.fullmatch(r'i-[0-9a-f]{8}(?:[0-9a-f]{9})?', installed.get('InstanceId', ''))
                    or (installed.get('DataVolumeId') is not None if efs else
                        not re.fullmatch(r'vol-[0-9a-f]{8}(?:[0-9a-f]{9})?', installed.get('DataVolumeId', '')))):
                raise ValueError()
            ipaddress.IPv4Address(installed['PrivateIp'])
            launch_path = section_directory(directory, 'console') / 'console-launch.json'
            if launch_path.exists():
                launch = read_json(launch_path)
                if any(launch[key] != installed[key] for key in ('InstanceId', 'DataVolumeId', 'PrivateIp')):
                    raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        raise SetupError(tr('The installation record {0} is unreadable or conflicts with the recorded target.', marker.name),
                         recovery=(tr('Restore the installation records from this deployment to the original output folder, then resume. Check with the installer before running another installation.'),)) from None
    return True


def resume_command(directory):
    from deployment_files import wizard_command

    return shlex.join([*wizard_command(),
                       '--lang', current_language(), '--deploy-from', str(bundle_root(directory).resolve())])


def show_interrupted_deployment(ui, directory):
    from console_access import access_target, open_command

    ui.explain(tr('Deployment was interrupted. An operation already submitted may still be in progress. Keep the original files and use the resume command to check the saved state before submitting again.'))
    ui.explain(tr('Resume this deployment from its saved choices with the following command.'))
    ui.show(resume_command(directory))
    show_cleanup_hint(ui, directory)
    try:
        review = read_json(directory / 'review.json')
        if review.get('consoleMode') == 'new' and not has_console_install_receipt(directory, review['consoleDeploy'] == 'K8S'):
            return
        mode, _ = access_target(directory, review)
    except (OSError, ValueError, KeyError, AttributeError, SetupError):
        return
    if mode not in ('api', 'unknown'):
        ui.explain(tr('To open Console without resuming deployment, run this command.'))
        ui.show(open_command(directory))


def cleanup_command(directory, *, cluster_only=False, include_created_resources=False):
    from deployment_files import wizard_command

    args = [*wizard_command(),
            '--lang', current_language(), '--cleanup-from', str(bundle_root(directory).resolve())]
    if cluster_only:
        args.append('--cluster-only')
    if include_created_resources:
        args.append('--include-created-resources')
    return shlex.join(args)


def cleanup_keeps_console(directory, review):
    if review.get('consoleMode') == 'existing':
        return True
    helm = review.get('consoleDeploy') == 'K8S'
    try:
        return not (has_console_install_receipt(directory, helm)
                    and (helm or (section_directory(directory, 'console') / 'console-launch.json').is_file()))
    except SetupError:
        return True


def show_cleanup_hint(ui, directory, review=None, *, cluster_id=None):
    from console_access import accepted_cluster, read_object

    review = review or read_object(directory / 'review.json')
    if not review.get('name'):
        return
    if cluster_id is None:
        cluster_id, _ = accepted_cluster(directory, review['name'])
    if not cluster_id:
        installed = (review.get('consoleMode') == 'new' and
                     any((section_directory(directory, 'console') / name).is_file()
                         for name in ('console-eks.uid', 'console-installed.json', 'console-launch.json')))
        if installed or any(directory.glob('*/.create-attempt')):
            ui.explain(tr('Uninstall needs a matching Kafka creation receipt. Resume from this folder to check the deployment before removing resources.'))
        return
    cluster_only = cleanup_keeps_console(directory, review)
    ui.explain(tr('Preview removal of this Kafka cluster. Console is kept.') if cluster_only else
               tr('Preview removal of this Kafka cluster, its dedicated Console and resources created for this deployment.'))
    ui.show(cleanup_command(directory, cluster_only=cluster_only) + ' --preview')


def show_completion(ui, directory, review, *, web_ready=None, instance_list_ready=None,
                    console_notes=(), tunnel_address=None):
    from console_access import accepted_cluster, open_command, show_console_access

    cluster_id, _ = accepted_cluster(directory, review['name'])
    connection = saved_kafka_connection(directory, review['name'], cluster_id) or {}
    endpoints = connection.get('endpoints', ())
    ui.result_heading(tr('Deployment result'))
    reopen = show_console_access(ui, directory, review, web_ready=web_ready, tunnel_address=tunnel_address,
                                 retry_check=instance_list_ready is False)
    list_status = (tr('Console lists the Kafka cluster from this deployment.') if instance_list_ready else
                   tr('Console instance list check did not pass.'))
    if instance_list_ready is not None:
        ui.explain(list_status)
    if console_notes:
        ui.explain(console_notes[0])
    ui.section(tr('Kafka endpoints'))
    for row in endpoints:
        ui.label(row['protocol'])
        ui.show(f"bootstrap.servers = {row['bootstrapServers']}")
        ui.show('')
    if any(row.get('verifiedFromEks') is True for row in endpoints):
        ui.explain(tr('Kafka endpoint verified from EKS.'))
    if endpoints and any(not (row.get('verifiedFromThisMachine') or row.get('verifiedFromEks')) for row in endpoints):
        ui.explain(tr('Kafka is running. Client access from this machine is not fully verified.'))
    elif not endpoints:
        ui.explain(tr('No saved Kafka endpoints are available.'))

    details = ['# ' + tr('Deployment details'), '',
               tr('Keep the original deployment folder. It contains the records the wizard needs to uninstall later.'),
               '', tr('Kafka cluster: {0}', review['name']),
               tr('AWS account: {0} · Region: {1}', review['account'], review['region'])]
    if cluster_id:
        details.append(tr('Kafka cluster ID: {0}', cluster_id))
    if web_ready is not None:
        details += ['', '## ' + tr('Console login'), '',
                    tr('Console login page and required files passed the browser access check.') if web_ready else
                    tr('Console login page check pending.')]
        if instance_list_ready is not None:
            details.append(list_status)
        details += [*console_notes,
                    '', '```sh', open_command(directory), '```']
    if endpoints:
        details += ['', '## ' + tr('Kafka endpoints'), '',
                    tr('Kafka connection details saved to {0}.', 'kafka-connection.json')]
        for row in endpoints:
            status = (tr('Verified from this machine') if row.get('verifiedFromThisMachine') is True else
                      tr('Verified from EKS') if row.get('verifiedFromEks') is True else
                      tr('Client access check pending'))
            details += ['', f"- {row['protocol']} · {status}", f"  `{row['bootstrapServers']}`"]
        notes = connection.get('checkNotes')
        if isinstance(notes, list):
            details += ['', *(note for note in notes if isinstance(note, str))]
        if any(row.get('verifiedFromThisMachine') is not True for row in endpoints):
            details += ['', tr('On a machine in your application network, run this read-only Kafka CLI check. A broker list confirms access to the Kafka address from that machine.')]
            for row in endpoints:
                if row.get('verifiedFromThisMachine') is not True:
                    details += ['', '```sh', kafka_cli_check(row), '```']
    details += ['', '## ' + tr('Uninstall this deployment'), '']
    cluster_only = cleanup_keeps_console(directory, review)
    if review['consoleMode'] == 'existing':
        details.append(tr('The wizard deletes the Kafka cluster and keeps the reused Console.'))
    elif not cluster_only:
        details.append(tr('The wizard deletes the Kafka cluster, waits for it to disappear, then removes the dedicated Console.'))
        details.append(tr('Full uninstall also removes eligible dedicated resources, including the Console data disk. Review the preview before confirming.'))
    else:
        details.append(tr('This command deletes Kafka. To also uninstall the dedicated Console, restore its installation receipt to the deployment folder and omit --cluster-only.'))
    details += [tr('Run the preview first. When the targets match, rerun without --preview and confirm.'),
                '', '```sh', cleanup_command(directory, cluster_only=cluster_only) + ' --preview', '```', '']
    path = directory / 'deployment-details.md'
    ui.section(tr('Deployment files'))
    try:
        write_private(path, '\n'.join(details))
    except OSError:
        ui.explain(tr('The wizard could not save the deployment details to {0}.', path))
    else:
        ui.label(tr('Deployment details'))
        ui.show(str(path))
    from deployment_files import write_deployment_files

    try:
        accepted = accepted_creation(directory, read_json(section_directory(directory, 'cluster') / 'cluster-request.json')) if cluster_id else None
        index = write_deployment_files(directory, resume=resume_command(directory),
                                       open_console=open_command(directory) if web_ready is not None else None,
                                       cleanup=cleanup_command(directory, cluster_only=cluster_only) + ' --preview',
                                       signed=accepted[0].resolve() if accepted else None)
    except (OSError, SetupError, ValueError):
        ui.explain(tr('The wizard could not save the deployment file guide to {0}.', directory / 'deployment-files.md'))
    else:
        ui.show('')
        ui.label(tr('Deployment file index'))
        ui.show(str(index))
    if reopen or cluster_id:
        ui.section(tr('After deployment'))
    if reopen:
        ui.label(tr('Reopen Console'))
        ui.explain(reopen)
        ui.show(open_command(directory))
        ui.show('')
    if cluster_id:
        ui.label(tr('Preview uninstall'))
    show_cleanup_hint(ui, directory, review, cluster_id=cluster_id)


def install_console(ui, directory, review, *, start_local=False):
    directory = section_directory(directory, 'console')
    helm = review['consoleDeploy'] == 'K8S'
    access_mode = review.get('consoleAccess', {}).get('mode')
    public = not helm and access_mode in PUBLIC_EC2_MODES
    summary = review.get('configurationSummary') or {}
    generated_key = not helm and summary.get('consoleKeyPairGenerated')
    generated_group = not helm and summary.get('consoleSecurityGroupPlan')
    efs = review.get('consoleStorage')
    if efs:
        if read_json(directory / CONSOLE_EFS_PLAN) != efs:
            raise SetupError(tr('The Console EFS plan differs from the reviewed storage settings. Restore it before resuming.'))
    if helm:
        namespace = review.get('consoleNamespace', 'automq-console')
        installer = 'install-console-eks.sh'
        files = [installer, 'access-console.sh', 'console-chart', 'console-secret.json',
                 'console-storageclass.json', 'console-values.json', 'CONSOLE-INSTALL.md']
        if efs:
            files.remove('console-storageclass.json')
        target = review['consoleEksArn']
    else:
        installer = 'deploy-console-ec2.sh'
        files = [installer, 'prepare-console-ec2.sh', 'console-devices.json', 'console-tags.json',
                 'install-console.sh', 'runtime.env', 'automq-console-check-mount', 'automq-console.service',
                 'CONSOLE-INSTALL.txt']
        if generated_key:
            files.append(PREPARE_SSH_KEY)
        if generated_group:
            files.append(PREPARE_CONSOLE_GROUP)
        if access_mode == 'public-https':
            files.extend(CONSOLE_HTTPS_FILES)
        target = tr('AWS account {0}, region {1}', review['account'], review['region'])
    if efs:
        files.extend([CONSOLE_EFS_PLAN, CONSOLE_EFS_SCRIPT])

    handoff = matching_installation_handoff(directory, files, review)
    verification = directory / CONSOLE_VERIFICATION
    if verification.exists() or verification.is_symlink():
        try:
            verified = not verification.is_symlink() and handoff and read_json(verification) == handoff
        except (OSError, ValueError):
            verified = False
        if verified:
            ui.explain(tr('The saved verification matches this deployment and its Console installation package. Continuing to Kafka setup.'))
            return True
        raise SetupError(tr('The saved Console verification does not match this deployment and its installation package.'),
                         recovery=(tr('Restore the matching verification record and console-install.tgz from this deployment, or return the installer’s completion record. Then resume from this folder.'),))

    ui.explain(tr('Console installation target: {0}', target))
    if efs:
        ui.explain(tr('Console uses the reviewed EFS Access Point for its data. The installation machine needs Python 3 and permission to check the EFS resources and create them if selected.'))
    if helm:
        if not efs:
            ui.explain(tr('Helm deploys Console as a Pod in this EKS cluster and requests an EBS volume for its data. Run the command on a machine with AWS CLI, kubectl, Helm and write access to the cluster.'))
        installed_check = tr('In the {0} namespace of the target EKS cluster, confirm the automq-console Helm release is deployed, the Console Pod is Ready, and its data PVC is Bound.', namespace)
        if review.get('identityRecovery'):
            ui.explain(tr('This plan uses namespace {0} and the original AutoMQ Cloud environment {1}. Check that this environment is reserved for the new Console. Each running Console needs its own environment registration.', namespace, review.get('environmentId') or tr('Unknown')))
    else:
        if public:
            ui.explain(tr('The installer assigns a public IPv4 address and installs Console over SSH. Run it from the approved source address {0}.', review['consoleAccess']['sourceCidr']))
        elif not efs:
            ui.explain(tr('The installer prepares a private EC2 instance and its EBS volumes, then installs Console on the instance over SSH. The machine running the script needs AWS CLI and SSH access to the private IP as ec2-user.'))
        installed_check = tr('On the target EC2 instance, run systemctl is-active automq-console and look for active. From a machine that can reach the Console address, open the sign-in page and confirm it loads.')
    checks = ()
    title = tr('Console installation failed on {0}', target)
    while True:
        options = [
            ('local', tr('Run Helm from this machine to install Console on EKS') if helm else
                      tr('Run the installer from this machine to deploy Console to EC2 over SSH')),
            ('handoff', tr('Package the files and show the command for a colleague to run')),
        ]
        if handoff:
            options.append(('installed', tr('Review the installation performed by your colleague')))
        options.append(('later', tr('Save and finish later')))
        if checks:
            options.append(('details', tr('View diagnostics and verification commands')))
        if start_local:
            action, start_local = 'local', False
        else:
            action = pick(ui, tr('How will you install AutoMQ Console?'), options)
        if action == 'later':
            return False
        if action == 'installed':
            ui.explain(tr('Check with the colleague who ran this deployment’s package on {0}.', target))
            ui.explain(installed_check)
            try:
                answer = pick(ui, tr('Has your colleague verified this Console installation?'), [
                    ('back', tr('Return to the installation menu')),
                    ('verified', tr('The checks passed for this installation. Continue to Kafka setup')),
                ])
            except Back:
                continue
            if answer != 'verified':
                continue
            current = matching_installation_handoff(directory, files, review)
            if not current or current != handoff:
                handoff = current
                ui.show_error(tr('The installation package changed during verification'),
                              SetupError(tr('Check which package your colleague used. Restore that package and its matching deployment files before confirming the installation.')))
                continue
            write_private(verification, current)
            return True
        if action == 'details':
            show_execution_details(ui, checks)
            continue
        if helm and 'ensure_manifest' not in (directory / installer).read_text():
            # Resume an old reviewed bundle without changing its credentials, chart or values.
            cluster = {'name': target.rsplit('/', 1)[-1], 'arn': target}
            installer = eks_install_entry(directory, review['region'], cluster, 'deploy-console-eks.sh', namespace=namespace).name
            files[0] = installer
        if not helm and not (directory / installer).is_file():
            ec2_install_entry(directory, review['region'], review['account'], generated_key=generated_key,
                              public=public, http=access_mode == 'public-http', efs=bool(efs))
        if action == 'handoff':
            receipts = (['console-storageclass.json.uid', 'console-secret.json.uid'] if helm else ['console-launch.json'])
            if efs:
                receipts.append(CONSOLE_EFS_RECEIPT)
                if helm:
                    receipts.extend([CONSOLE_EFS_PV, CONSOLE_EFS_PV + '.uid', 'console-eks.pending.uid'])
            archive_files = files + [f for f in receipts if (directory / f).is_file()]
            try:
                archive = package_installation(directory, archive_files, review)
            except OSError:
                ui.show_error(tr('Console installation archive could not be created'),
                              SetupError(tr('The wizard could not read the installation files or write the archive.'),
                                         recovery=(tr('Restore the files listed in the installation guide under the original deployment directory and verify that directory is writable. Then choose the handoff option again.'),)))
                continue
            handoff = matching_installation_handoff(directory, files, review)
            ui.explain(tr('To run the installer on this machine, copy this command into a terminal.'))
            ui.show(shlex.join(['bash', str((directory / installer).resolve())]))
            ui.explain(tr('Privately send {0} to the installation operator. It contains the Console installation credentials. Ask them to extract it into a private directory and run the following command.', archive))
            ui.show(received_script_command(installer))
            if generated_key:
                ui.explain(tr('The installation machine saves the private key as {0}. Retry on that machine from the same installation folder. The package contains the installer and no private key.', CONSOLE_SSH_KEY))
            elif not helm:
                ui.explain(tr('Use your SSH agent or pass your local private key path as the argument to the installation script.'))
            ui.explain(tr('After installation, return {0} to the original output folder for cleanup.',
                          ', '.join([('console-eks.uid' if helm else 'console-launch.json, console-installed.json'),
                                    *([CONSOLE_EFS_RECEIPT] if efs else []),
                                    *([CONSOLE_EFS_PV, CONSOLE_EFS_PV + '.uid'] if efs and helm else [])])))
            continue
        args = ['bash', str(directory / installer)]
        if generated_key:
            ui.explain(tr('The installer uses the private key at {0} automatically.', directory / CONSOLE_SSH_KEY))
        elif not helm:
            key = ui.prompt(tr('SSH private key file (press Enter to use your SSH agent or SSH configuration)'))
            if key:
                args.append(str(Path(key).expanduser().resolve()))
        if not helm and 'AUTOMQ_SSH_READINESS' in (directory / installer).read_text():
            ui.explain(tr('After EC2 starts, the installer waits up to 3 minutes for SSH before installing Console. Press Ctrl+C to stop waiting.'))
        try:
            with operation(ui.show, tr('Installing AutoMQ Console'), stage='deploy.console_install'):
                run(args, timeout=None, env=local_eks_route(target) if helm else None)
            if not has_console_install_receipt(directory, helm):
                marker = 'console-eks.uid' if helm else 'console-installed.json'
                ui.show_error(tr('Console installation could not be verified'),
                              SetupError(tr('The installer exited without the completion record {0}.', directory / marker),
                                         diagnostic_code='console-install-unconfirmed',
                                         recovery=(tr('Check the installation on the target and recover its completion record in this folder before continuing to Kafka setup.'),)),
                              expand=False)
                fail_operation()
                return False
            ui.explain(tr('Console installation completed. Continuing to Kafka setup.'))
            return True
        except PreparationError as exc:
            # Installers may pass Kubernetes Secrets or environment files. Avoid echoing manifests.
            report = str(exc).lower()
            code = 'console-install-unknown'
            stage = diagnose_stage(report, helm=helm, public=public)
            if efs and 'console efs:' in report:
                code = 'console-efs-preparation'
                reason = tr('Console EFS preparation failed.')
                recovery = tr('Check the EFS plan, AWS permissions and mount targets in the selected zones. Then retry from the original deployment folder.')
            elif generated_group and 'could not prepare the console security group' in report:
                code = 'console-security-group'
                reason = tr('The installer could not confirm the planned Console security group or its inbound rules.')
                recovery = tr('Use the installation AWS identity to check the planned group. If AWS denied the operation, ask the administrator for ec2:DescribeSecurityGroups, ec2:CreateSecurityGroup, ec2:CreateTags and ec2:AuthorizeSecurityGroupIngress. If the group has other rules or ownership tags, review those differences before retrying.')
            elif generated_key and any(detail in report for detail in (
                    'could not read the console ec2 key pair', 'could not import the console ssh public key')):
                code = 'console-ssh-key-registration'
                reason = tr('The installer could not find or register the Console SSH public key in AWS.')
                recovery = tr('Check that the AWS CLI is signed in to the reviewed account and can use ec2:DescribeKeyPairs and ec2:ImportKeyPair in this Region. Then retry from the same installation folder.')
            elif generated_key and ('console ssh private key' in report or 'different public key' in report):
                code = 'console-ssh-key-mismatch'
                reason = tr('The installer could not match the local SSH private key to this deployment.')
                recovery = tr('Retry on the original installation machine with {0} in the same folder. If you moved the folder, restore the original private key there before retrying.', CONSOLE_SSH_KEY)
            elif 'host key verification failed' in report:
                code = 'console-ssh-host-key'
                reason = tr('SSH could not verify the EC2 host key.')
                recovery = tr('Ask your platform team to verify the instance fingerprint and add it to your SSH known_hosts before retrying.')
            elif 'the current aws profile points to another eks cluster' in report:
                code = 'console-target-mismatch'
                reason = tr('The active AWS CLI identity or Region does not match the reviewed EKS cluster.')
                recovery = tr('Use the profile for the target cluster and resume from the original folder.')
            elif 'use the aws profile for the reviewed account' in report:
                code = 'console-target-mismatch'
                reason = tr('The active AWS CLI identity is in a different account.')
                recovery = tr('Use the profile for the reviewed AWS account and resume from the original folder.')
            elif exc.unavailable or 'command not found' in report or 'ssh-keygen is missing' in report:
                code = 'console-tool-missing'
                reason = tr('An installation tool is missing.')
                recovery = tr('Install the tools listed in the Console installation guide, or choose the handoff option and give the archive to an operator who has those tools.')
            elif 'permission denied (publickey' in report or 'console ssh readiness failed: ssh authentication rejected' in report:
                code = 'console-ssh-authentication'
                reason = tr('The EC2 instance rejected the SSH login.')
                recovery = (tr('Retry from the original installation folder. Confirm the instance was launched with the planned key pair and that SSH for ec2-user is enabled.') if generated_key
                            else tr('Load the key for ec2-user into your SSH agent or provide its file path when you retry.'))
            elif any(value in report for value in ('forbidden', 'accessdenied', 'permission denied')):
                code = 'console-install-denied'
                reason = tr('An installation operation was denied.')
                recovery = tr('Ask the operator who manages the target to check the deployment permissions in the installation guide, or choose the handoff option.')
            elif 'could not verify the ebs csi driver' in report:
                code = 'console-eks-storage-driver'
                reason = tr('The installer could not verify the EBS CSI driver that provisions Console storage.')
                recovery = tr('Ask the EKS administrator to confirm the EBS CSI driver is installed and readable, then rerun the installer from this deployment folder.')
            elif 'could not verify the automq-console service account' in report:
                code = 'console-eks-service-account'
                reason = tr('The installer could not verify the Kubernetes service account that Console uses to access AWS.')
                recovery = tr('Complete the prepared role binding and verify the automq-console service account in the {0} namespace, then rerun the installer from this deployment folder.', namespace)
            elif stage:
                code, reason, recovery = stage
            else:
                reason = tr('The installation command stopped before the wizard could confirm that Console is running. The exact cause is unknown.')
                recovery = tr('Review the target using the diagnostic commands. Retry the installer from this deployment folder or give the same installation package to an administrator.')
            impact = None
            recorded_id = None
            launch = directory / 'console-launch.json'
            if not helm and launch.is_file() and not launch.is_symlink():
                try:
                    recorded = read_json(launch)
                    recorded_id = recorded.get('InstanceId')
                    if isinstance(recorded_id, str) and re.fullmatch(r'i-[0-9a-f]{8}(?:[0-9a-f]{9})?', recorded_id):
                        impact = tr('An EC2 instance ID is saved in console-launch.json. This is a launch record, not proof that SSH or Console is ready.')
                    else:
                        recorded_id = None
                except (OSError, ValueError, AttributeError):
                    pass
            ui.show_error(title, SetupError(reason, impact=impact, diagnostic_code=code, recovery=(
                tr('Kafka submission is paused. Keep this deployment folder so the same installer can check resources from this attempt.'),
                recovery,
            )))
            checks = [tr('Run these read-only checks from a terminal with the same access as the installer.'),
                      'cd ' + shlex.quote(str(directory))]
            if helm:
                from eks import kubeconfig_name, kubectl_arguments
                cluster = {'name': target.rsplit('/', 1)[-1], 'arn': target}
                checks.extend([
                    shlex.join(['helm', '--kubeconfig', kubeconfig_name(cluster), '--kube-context', target,
                                'status', 'automq-console', '-n', namespace]),
                    shlex.join(kubectl_arguments(cluster, '-n', namespace, 'get', 'pvc,pods')),
                    tr('Look for a deployed Helm release, a Ready Console Pod and a Bound data claim in this namespace. Share the results with the EKS administrator if installation remains incomplete.'),
                ])
            elif (section_directory(directory, 'console') / 'console-launch.json').is_file():
                checks.extend([
                    'cat console-launch.json',
                    tr('Use InstanceId and PrivateIp to identify the target EC2 instance. This launch receipt records the instance and does not confirm the Console service.'),
                    installed_check,
                ])
                if recorded_id:
                    checks.extend([
                        aws_command(review['region'], 'ec2', 'describe-instance-status', '--instance-ids',
                                    recorded_id, '--include-all-instances', '--output', 'table'),
                        tr('Look for instance state running and healthy system and instance status checks. These checks do not establish that SSH or Console is ready.'),
                    ])
            else:
                checks.append('aws sts get-caller-identity --output table')
                checks.append(tr('The Account field must match AWS account {0}. If it differs, switch to the installation profile, then retry the installer from this folder.', review['account']))
            if generated_key and summary.get('consoleKeyPair'):
                checks.append(aws_command(review['region'], 'ec2', 'describe-key-pairs', '--filters',
                                          f'Name=key-name,Values={summary["consoleKeyPair"]}', '--output', 'table'))
                checks.append(tr('After import, the result must list the planned key pair. Keep {0} in the installation folder.', CONSOLE_SSH_KEY))
            if generated_group:
                checks.append(aws_command(review['region'], 'ec2', 'describe-security-groups', '--filters',
                                          f'Name=vpc-id,Values={review["vpc"]}',
                                          f'Name=group-name,Values={generated_group}', '--output', 'json'))
                checks.append(tr('Check the group’s VpcId, Tags and IpPermissions against the deployment plan.'))


def show_unconfirmed_submission(ui, name, signed):
    fail_operation()
    ui.show_error(tr('Creation of Kafka cluster {0} has not been confirmed', name),
                  SetupError(tr('The wizard could not verify a response. The request may already have reached Console.'),
                             recovery=(
                                 tr('Keep submission on hold while the result is unknown. In the target Console, look up this cluster name and its creation task.'),
                                 tr('Keep {0} and any create-response.json it contains. If a colleague submitted the request, ask them for the original response file. Resume from the original deployment folder after you have a matching receipt.', signed),
                             )), expand=False)


def observe_created(ui, directory, review, signed, response, url=None, *, automatic_eks_check=False):
    from cleanup import is_reviewed_public_http_console

    mode = review.get('consoleAccess', {}).get('mode')
    public = mode == 'public-ssh'
    try:
        connection = nullcontext(url)
        if not url:
            try:
                target = read_json(signed / 'create-target.json')
            except (OSError, ValueError):
                target = {}
            if not isinstance(target, dict):
                target = {}
            automatic_eks_check = target.get('automaticEksCheck') is True or target.get('localExecution') is True
            override = os.environ.get('AUTOMQ_CONSOLE_URL')
            url = console_origin(override or target['consoleUrl'])
            connection = nullcontext(url)
            if urlsplit(url).hostname in ('localhost', '127.0.0.1', '::1') and not override:
                if public:
                    connection = public_console_tunnel(directory)
                elif review.get('consoleDeploy') == 'K8S' and review.get('consoleMode') == 'new':
                    connection = console_tunnel(directory)
        with connection as origin:
            direct = is_reviewed_public_http_console(directory, review, origin)
            if follow_cluster(ui, directory, origin, response, automatic_eks_check=automatic_eks_check, direct=direct):
                return True
    except PreparationError as error:
        if public:
            ui.explain(tr('The receipt for Kafka cluster {0} is saved. Fix the Console SSH connection and resume the status check.', response['instanceId']))
            ui.explain(str(error))
        else:
            ui.explain(tr('The receipt for Kafka cluster {0} is saved. The wizard could not start a connection to Console through EKS. Confirm this machine can reach the cluster and that you can forward ports, or set AUTOMQ_CONSOLE_URL to an address this machine can use for the same Console. Then resume the status check.', response['instanceId']))
    except (OSError, ValueError, TypeError, KeyError):
        ui.explain(tr('The receipt for Kafka cluster {0} is saved. The wizard could not complete the status or connection check. Confirm the original folder still has the Console address and cmp-credentials.json, and that this machine can reach that Console. Then resume the check for the same cluster.', response['instanceId']))
    if mode and mode != 'api':
        from console_access import open_command
        ui.explain(tr('Use the command below to open a new Console connection from this computer.'))
        ui.show(open_command(directory))
    fail_operation()
    return False


def await_returned_receipt(ui, directory, review, signed):
    receipt = signed / 'create-response.json'
    ui.explain(tr('Waiting for {0}. Ask the person who submitted the request to return the original response file and save it here. You can stop waiting and resume from the same folder.', receipt))
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            response = read_json(receipt)
        except FileNotFoundError:
            time.sleep(max(0, min(2, deadline - time.monotonic())))
            continue
        except (OSError, ValueError):
            ui.explain(tr('The wizard could not read the returned create-response.json in {0}. Ask the submitter for an intact, readable copy from this signed folder. Replace the returned file and resume from the original deployment directory before considering another submission.', signed))
            return False
        if creation_instance_id(response, review['name']):
            try:
                matches = read_json(signed / 'request.json') == read_json(section_directory(directory, 'cluster') / 'cluster-request.json')
            except (OSError, ValueError):
                matches = False
            if matches and not (signed / 'create-rejected').is_file():
                return observe_created(ui, directory, review, signed, response)
            ui.explain(tr('The returned file belongs to a signed request that does not match this deployment. Recover the original signed request and its response together before resuming. No new request was sent by the wizard.'))
            return False
        ui.explain(tr('The returned file does not identify Kafka cluster {0}. Ask the submitter for the create-response.json from this signed folder. Once the file identifies this cluster by name and ID, place it in {1} and resume.', review['name'], signed))
        return False
    ui.explain(tr('The wait ended before a valid creation receipt arrived. Ask the submitter to check Console for the creation task and return create-response.json. Save it in {0} and resume to check the same request.', signed))
    return False


def accepted_creation(directory, request):
    accepted = {}
    for receipt in sorted(directory.glob('*/create-response.json')):
        signed = receipt.parent
        try:
            response = read_json(receipt)
            instance_id = creation_instance_id(response, request['name'])
            if (instance_id and not (signed / 'create-rejected').is_file()
                    and read_json(signed / 'request.json') == request):
                accepted.setdefault(instance_id, (signed, response))
        except (OSError, ValueError):
            continue
    if len(accepted) > 1:
        raise SetupError(tr('This deployment contains creation receipts for more than one Kafka cluster ID. The wizard paused before resuming or submitting a request. Verify the cluster IDs in the target Console and resume from the original deployment directory containing the matching receipt.'))
    return next(iter(accepted.values()), None)


def compatible_console(review, request):
    spec = request['spec']
    platform = spec['deployType']
    if platform not in ('IAAS', 'K8S') or review.get('deployType', platform) != platform:
        raise ValueError('Invalid Kafka deployment platform.')
    if review['consoleMode'] == 'existing':
        return True
    if review['consoleDeploy'] != platform:
        return False
    if platform == 'K8S':
        console_eks = review['consoleEksArn'].split(':')
        return (len(console_eks) == 6 and console_eks[0] == 'arn' and console_eks[2] == 'eks'
                and console_eks[3:5] == [review['region'], review['account']]
                and console_eks[5] == 'cluster/' + spec['kubernetesClusterId'])
    return True


def next_signed_folder(ui, directory, review):
    # A new target and a verified deployment are mutually exclusive outcomes.
    name = review['name']
    # Include packages signed manually before the wizard supported local submission.
    attempts = sorted({p.parent for p in directory.glob('*/request.curl')} |
                      {p for p in directory.glob('signed-create*') if p.is_dir()})
    current_request = read_json(section_directory(directory, 'cluster') / 'cluster-request.json')
    if not isinstance(current_request, dict) or current_request.get('name') != name:
        raise ValueError('The deployment and request names differ')
    pending = []
    for signed in attempts:
        try:
            previous = read_json(signed / 'request.json')
            if not isinstance(previous, dict) or previous.get('name') != name:
                continue
        except (OSError, ValueError):
            ui.explain(tr('The signed request directory is incomplete. Inspect {0} before continuing.', signed))
            return None, False
        receipt = signed / 'create-response.json'
        if receipt.exists() or (signed / '.create-attempt').exists():
            try:
                response = read_json(receipt)
            except (OSError, ValueError):
                response = {}
            if (previous == current_request and creation_instance_id(response, name)
                    and not (signed / 'create-rejected').is_file()):
                ui.explain(tr('Console already returned cluster {0} for {1}. Resuming the status check.',
                              response['instanceId'], name))
                return None, observe_created(ui, directory, review, signed, response)
            show_unconfirmed_submission(ui, name, signed)
            return None, False
        if not (signed / 'create-rejected').is_file():
            target = signed / 'create-target.json'
            if target.is_file() and not target.is_symlink():
                try:
                    if read_json(target).get('localExecution') is True and previous == current_request:
                        continue
                except (OSError, ValueError, AttributeError):
                    pass
            pending.append(signed)
    if pending:
        ui.explain(tr('A signed request already exists at {0}. If a colleague has it, ask whether they submitted it and get their response file. Only sign again after everyone has stopped using the previous copy.', pending[-1]))
        decision = pick(ui, tr('Has the previous submission been ruled out?'), [
                ('wait', tr('Wait here for the returned receipt and check the cluster')),
                ('later', tr('Save and finish later')),
                ('unused', tr('I checked Console and the operator confirmed the earlier copy will not be used'))])
        if decision == 'wait':
            return None, await_returned_receipt(ui, directory, review, pending[-1])
        if decision != 'unused':
            return None, False
    signed = directory / 'signed-create'
    index = 1
    while signed.exists():
        index += 1
        signed = directory / f'signed-create-{index}'
    return signed, False


def copy_submission_command(command):
    if os.environ.get('SSH_CONNECTION') or os.environ.get('SSH_TTY'):
        return False
    if sys.platform == 'darwin':
        args = ['pbcopy']
    elif os.name == 'nt':
        args = ['clip.exe']
    elif os.environ.get('WAYLAND_DISPLAY') and shutil.which('wl-copy'):
        args = ['wl-copy']
    elif os.environ.get('DISPLAY'):
        args = ['xclip', '-selection', 'clipboard']
    else:
        return False
    try:
        subprocess.run(args, input=command, text=True, check=True, timeout=3,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def wait_for_console_metadata(ui, url, credentials, requirements, *, new_console, direct=False):
    from cleanup import CMP, CMPRequestError

    client = CMP(url, credentials, direct=direct)
    def probe(budget):
        try:
            metadata = client.request('GET', METADATA_PATH, timeout=budget.timeout())
        except CMPRequestError as error:
            http = re.search(r'\bHTTP (\d{3})\b', str(error))
            status = int(http[1]) if http else None
            retry = error.retryable or (new_console and status == 401)
            if status in (401, 403):
                reason = tr('Console did not accept the service account for the read-only check (HTTP {0}).', status)
                recovery = tr('Verify that the service account belongs to this Console and can read its metadata, then resume using the saved deployment folder.')
            else:
                reason = (tr('Console returned HTTP {0} during the readiness check.', status) if status else
                          tr('The read-only Console request did not return usable metadata.'))
                recovery = tr('Check whether the Console service has finished starting and is reachable from this machine, then resume using the saved deployment folder.')
        else:
            different = [key for key, value in requirements.items() if metadata.get(key) not in (None, '', value)]
            missing = [key for key in requirements if metadata.get(key) in (None, '')]
            if not different and not missing:
                return Observation(State.READY)
            retry = new_console and not different
            reason = (tr('Console metadata differs from the reviewed deployment in: {0}.', ', '.join(different))
                      if different else tr('Console has not reported these deployment fields: {0}.', ', '.join(missing)))
            recovery = tr('Check the saved Console target and its deployment metadata, then resume using the saved deployment folder.')
        return Observation(State.PENDING if retry else State.FAILED,
                           SetupError(reason, recovery=(recovery,)))

    ui.explain(tr('Checking whether Console can return its deployment details. Waiting up to {0} seconds. Press Ctrl+C to stop waiting.', CONSOLE_READY_SECONDS))
    with operation(ui.show, tr('Waiting for AutoMQ Console to be ready'), stage='deploy.console_readiness'):
        result = wait(probe, Policy(CONSOLE_READY_SECONDS, 5, 10),
                      on_progress=lambda progress: record_wait_progress('console_metadata', progress))
        if result.state is State.READY:
            return
        if result.last is not None and isinstance(result.last.value, SetupError):
            error = result.last.value
            if result.state is State.TIMED_OUT:
                raise SetupError(tr('Console readiness did not complete within {0} seconds. Last observation: {1}',
                                     CONSOLE_READY_SECONDS, error.message), recovery=error.recovery)
            raise error
        raise SetupError(tr('The read-only Console request did not return usable metadata.'),
                         recovery=(tr('Check whether the Console service has finished starting and is reachable from this machine, then resume using the saved deployment folder.'),))


def subscription_rejected(signed):
    try:
        document = read_json(signed / 'create-error.json')
        code = document.get('code') or (document.get('error') or {}).get('code')
    except (OSError, ValueError, AttributeError):
        return False
    return code == 'Instance.NoAvailableSubscription' and not (signed / '.create-attempt').exists()


def submit_cluster(ui, directory, review, request, *, start_local=False):
    name = review['name']
    signed, verified = next_signed_folder(ui, directory, review)
    if signed is None:
        return verified
    ui.explain(tr('Submitting asks Console to provision the reviewed Kafka resources. Use a Console service account with cluster creation permission.'))
    existing = review.get('consoleMode') == 'existing'
    credentials_file = section_directory(directory, 'credentials') / 'cmp-credentials.json'
    access = review.get('consoleAccess', {})
    public = access.get('mode') == 'public-ssh'
    public_https = access.get('mode') == 'public-https'
    public_http = access.get('mode') == 'public-http'
    browser_origin = access.get('origin')
    if not start_local and access.get('mode') == 'ingress':
        from console_access import show_ingress_dns
        show_ingress_dns(ui, directory, review)
    if not existing and not start_local and access and access.get('mode') != 'api':
        from console_access import open_command
        ui.explain(tr('To open Console for initialization, run this command in a second terminal on your computer.'))
        ui.show(open_command(directory))
    subscription_retry = start_local and review.get('consoleMode') == 'new'
    while True:
        action = 'local' if start_local else pick(ui, tr('How will you create Kafka cluster {0}?', name), [
            ('local', tr('Send the creation request from this machine to AutoMQ Console')),
            ('handoff', tr('Sign here and give a colleague one command to submit to Console')),
            ('later', tr('Save and finish later'))])
        if action == 'later':
            return
        if existing:
            ui.explain(tr('Enter the Console service account keys in {0} on this machine before signing.', credentials_file))
        tunnel = False
        if review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'K8S':
            cluster_name = review['consoleEksArn'].rsplit('/', 1)[-1]
            ui.explain(tr('Console runs inside EKS cluster {0}. Port forwarding connects to its internal service without a public URL. The machine opening the connection needs AWS CLI, kubectl, access to the cluster and permission to forward ports.', cluster_name))
            label = (tr('Let the wizard connect to Console on EKS') if action == 'local' else
                     tr('Have the submission command connect to Console on EKS'))
            options = [('tunnel', label), ('url', tr('Use a Console URL I already have'))]
            if browser_origin:
                options.reverse()
            tunnel = start_local or pick(ui, tr('Connect to AutoMQ Console'), options) == 'tunnel'
        remote_tunnel = tunnel and action == 'handoff'
        public_tunnel = public and action == 'local'
        try:
            if public_https:
                from console_access import show_public_console_dns
                show_public_console_dns(ui, directory, review, check=action == 'local')
            origin = 'http://127.0.0.1:8080' if remote_tunnel else None
            if not tunnel and not public_tunnel:
                default = browser_origin
                if public_http:
                    from console_access import public_http_origin
                    default = public_http_origin(directory)
                launch = section_directory(directory, 'console') / 'console-launch.json'
                if start_local and not launch.is_file():
                    launch = directory / 'console-installed.json'
                if not public and not default and review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'IAAS' and launch.is_file():
                    address = read_json(launch).get('PrivateIp')
                    if address:
                        default = f'http://{ipaddress.IPv4Address(address)}:8080'
                        if not start_local:
                            ui.explain(tr('The installation recorded {0} for Console. Press Enter to use it if the submitting machine can reach this private EC2 address.', default))
                if action == 'handoff':
                    ui.explain(tr('The address must work on your colleague’s machine. A loopback address works only with a tunnel running on that same machine.'))
                if existing:
                    if not default:
                        ui.explain(tr('Use the HTTP or HTTPS address that the submitting machine can reach. Enter a hostname or IP address with the port if required.'))
                    prompt = tr('Existing Console OpenAPI address')
                else:
                    if not default:
                        ui.explain(tr('Use the address you open to sign in to this AutoMQ Console. Copy the protocol, hostname and port from the browser address bar. If you have never opened it, ask the Console installer for that address.'))
                    prompt = (tr('Console URL reachable from your colleague’s machine') if action == 'handoff'
                              else tr('Console URL reachable from the machine that will submit the request'))
                address = default if default and (start_local or public_https or public_http) else ui.prompt(prompt, default)
                try:
                    origin = console_origin(address)
                except (ValueError, TypeError):
                    ui.explain(tr('Enter a Console address with http:// or https:// and a hostname or IP address. Include a port from 1 to 65535 if needed. Leave out the sign-in path.'))
                    if start_local and default:
                        return False
                    continue
            connection = nullcontext(origin)
            if public_tunnel:
                connection = public_console_tunnel(directory)
            elif tunnel and not remote_tunnel:
                connection = console_tunnel(directory)
            with connection as url:
                if start_local:
                    requirements = console_requirements(request, review)
                    try:
                        credentials = service_credentials(credentials_file)
                    except (OSError, ValueError):
                        if not existing:
                            raise
                        raise SetupError(tr('Enter the Console service account keys in {0} and resume this deployment.', credentials_file)) from None
                    wait_for_console_metadata(ui, url, credentials, requirements,
                                              new_console=review['consoleMode'] == 'new', direct=public_http)
                elif remote_tunnel:
                    ui.explain(tr('The submission script will open a temporary connection on your colleague’s machine. Before signing, confirm Console initialization, ACTIVE environment status and an available subscription or trial.'))
                else:
                    if existing or access.get('mode') == 'api':
                        ui.explain(tr('In AutoMQ Cloud check that the environment is ACTIVE and has an available subscription or trial.'))
                    elif tunnel:
                        ui.explain(tr('If Console needs browser initialization, open it in another terminal with this command.'))
                        from console_access import open_command
                        ui.show(open_command(directory))
                        ui.explain(tr('In AutoMQ Cloud check that the environment is ACTIVE and has an available subscription or trial.'))
                    else:
                        ui.explain(tr('Open {0} to initialize Console if needed. In AutoMQ Cloud check that the environment is ACTIVE and has an available subscription or trial.', url))
                if existing and request['spec']['deployType'] == 'K8S':
                    ui.confirm(tr('Confirm that the existing Console at {0} is running in {1}, the same EKS cluster as Kafka. The Console API reports its platform but does not identify the EKS cluster where Console runs.',
                                  url, request['spec']['kubernetesClusterId']))
                if action == 'local':
                    verb = (tr('Submit the creation request for {0} through EKS now', name) if tunnel
                            else tr('Submit the creation request for {0} to {1} now', name, url))
                elif remote_tunnel:
                    verb = tr('Sign the request for {0} and show the command to submit via EKS cluster {1}', name, cluster_name)
                else:
                    verb = tr('Generate the signed folder for {0} and show the command to submit to {1}', name, url)
                options = [('later', tr('Save and finish later')), ('go', verb)]
                if action == 'handoff':
                    options.append(('copy', tr('Generate the signed folder and copy the submission command to the clipboard')))
                automatic_eks_check = action == 'local' and request['spec']['deployType'] == 'K8S'
                if automatic_eks_check and not start_local:
                    ui.explain(tr('If this machine cannot verify the private Kafka endpoint, the wizard runs a temporary client Job in EKS and reports the result.'))
                ready = 'go' if start_local else pick(ui, tr('After checking Console and the subscription, choose the next action'), options)
                if ready == 'later':
                    return
                setup = submission_port_forward(review['region'], review['consoleEksArn'], review.get('consoleNamespace', 'automq-console')) if remote_tunnel else ''
                ui.explain(tr('Before submitting, the signed command checks that Console matches the Kafka platform and the reviewed AWS environment.'))
                generate_bundle(url, section_directory(directory, 'cluster') / 'cluster-request.json', credentials_file, signed,
                                connection_setup=setup, requirements=console_requirements(request, review),
                                local_execution=start_local, automatic_eks_check=automatic_eks_check, direct=public_http)
                if action == 'handoff':
                    if remote_tunnel:
                        ui.explain(tr('Send only the signed folder {0} and the following command. Your colleague needs Bash, curl, Python 3, AWS CLI and kubectl. Ask them to run the command and return create-response.json.', signed))
                    else:
                        ui.explain(tr('Privately send only the signed folder {0} and the following command. On a machine with Bash, curl, Python 3 and access to the selected Console URL, run the command and return create-response.json. The folder contains the signed requests.', signed))
                    command = received_script_command('create-cluster.sh')
                    if ready == 'copy':
                        if copy_submission_command(command):
                            ui.explain(tr('Submission command copied to the clipboard.'))
                        else:
                            ui.explain(tr('Clipboard unavailable in this terminal. Select and copy the command below.'))
                    ui.show(command)
                    ui.explain(tr('Save the returned create-response.json in {0} and resume the wizard. It will wait for this cluster and test the Kafka connection.', signed))
                    if pick(ui, tr('After your colleague submits the request'), [
                            ('wait', tr('Wait here for the returned receipt and check the cluster')),
                            ('later', tr('Save and finish later'))]) == 'wait':
                        return await_returned_receipt(ui, directory, review, signed)
                    return
                try:
                    with operation(ui.show, tr('Submitting the Kafka creation request'), stage='deploy.kafka_submit'):
                        lock_options = child_options(directory) if (directory / 'deployment_operation.py').is_file() else {}
                        run(['bash', str(signed / 'create-cluster.sh')], timeout=None, **lock_options)
                    response = read_json(signed / 'create-response.json')
                except (PreparationError, OSError, ValueError) as error:
                    if (signed / 'create-rejected').exists():
                        status = (signed / 'create-rejected').read_text().strip()
                        if status == 'subscription' and subscription_retry and subscription_rejected(signed):
                            subscription_retry = False
                            with operation(ui.show, tr('Waiting for Console to refresh its subscription before retrying'), stage='deploy.subscription_refresh'):
                                time.sleep(SUBSCRIPTION_REFRESH_SECONDS)
                            signed, verified = next_signed_folder(ui, directory, review)
                            if signed is None:
                                return verified
                            continue
                        if status == '22:401':
                            reason = tr('Console could not authenticate the request for Kafka cluster {0} (HTTP 401).', name)
                            recovery = tr('Check that cmp-credentials.json on this machine contains the service account keys for this Console, then sign again.')
                        elif status == '22:403':
                            reason = tr('Console denied the service account permission to create Kafka cluster {0}.', name)
                            recovery = tr('Ask the Console administrator to verify that the service account in cmp-credentials.json can create clusters on this Console. Update the credentials file on this machine if needed. Sign again after correcting access.')
                        elif status == 'console-target':
                            # Only surface the fixed platform diagnosis from the generated script.
                            platform = re.search(r'^Kafka requires Console on (EC2|EKS)\. The target Console reports (EC2|EKS|unknown)\.$',
                                                 str(error), re.M)
                            reason = (tr('Kafka requires Console on {0}. The target Console reports {1}.', *platform.groups())
                                      if platform else tr('The read-only check could not confirm the target Console.'))
                            recovery = tr('No creation request was sent. Confirm that the URL opens the reviewed Console, then verify the AWS account, Region, VPC and environment and the service account’s access before signing again.')
                        elif status == 'subscription':
                            reason = tr('Console rejected creation because this environment has no available subscription or trial.')
                            recovery = tr('In AutoMQ Cloud, check the subscription for this environment. Once it is available and Console has refreshed it, sign again.')
                        else:
                            reason = tr('The submitting machine could not establish a connection to Console.')
                            recovery = tr('Open the same URL from that machine to check access. Retry when it is reachable, or sign for a colleague who can reach it.')
                        ui.show_error(tr('Kafka cluster submission failed for {0}', name),
                                      SetupError(reason, recovery=(recovery,)), expand=not start_local)
                        if start_local:
                            fail_operation()
                            return False
                        signed, verified = next_signed_folder(ui, directory, review)
                        if signed is None:
                            return verified
                        continue
                    show_unconfirmed_submission(ui, name, signed)
                    return
                if creation_instance_id(response, name):
                    ui.explain(tr('Console accepted {0} ({1}).', name, response['instanceId']))
                    return observe_created(ui, directory, review, signed, response, url,
                                           automatic_eks_check=automatic_eks_check)
                show_unconfirmed_submission(ui, name, signed)
                return
        except FileExistsError:
            ui.explain(tr('Another process created the submission folder. Kafka submission is paused. Resume this deployment to inspect that attempt before sending another request.'))
            return
        except SetupError as error:
            if not start_local:
                raise
            ui.show_error(tr('Console readiness check failed'), error, expand=False)
            fail_operation()
            return False
        except PreparationError as error:
            if public_tunnel:
                ui.explain(tr('Kafka submission is paused. Restore the Console SSH tunnel, then retry from this deployment folder.'))
                ui.explain(str(error))
            else:
                ui.explain(tr('The wizard could not connect to Console through EKS. Kafka submission is paused. Confirm this machine can reach the Kubernetes API and that your identity can forward ports, then retry or use a Console URL this machine can reach.'))
            if start_local:
                fail_operation()
                return False
        except (KeyError, OSError, ValueError):
            ui.explain(tr('The wizard could not prepare the signed Kafka request. Open the original deployment folder and verify that cluster-request.json is readable and cmp-credentials.json contains the service account for the selected Console. Then sign again from the same folder.'))
            if start_local:
                fail_operation()
                return False


@contextmanager
def deployment_lock(directory):
    from deployment_operation import DeploymentBusy, operation_lock

    try:
        with operation_lock(records_directory(directory), legacy_mutation=True):
            yield
    except DeploymentBusy as error:
        raise SetupError(tr('This deployment is already running in another terminal.')) from error


def execution_digest(review, request, receipt):
    return receipt_for({'review': review, 'request': request, 'preparation': receipt})['planSha256']


def saved_execution_choice(directory, review, request, plan):
    path = directory / EXECUTION_FILE
    try:
        if not request or not plan or path.is_symlink():
            return {}
        saved = read_json(path)
        if (saved.get('mode') in ('local', 'staged', 'existing_roles')
                and saved.get('reviewedPlanSha256') == execution_digest(review, request, receipt_for(plan))):
            return saved
    except (OSError, AttributeError, ValueError, TypeError):
        pass
    return {}


def save_execution_choice(path, digest, mode, *, allow_endpoint_repair=False):
    record = {'reviewedPlanSha256': digest, 'mode': mode}
    if allow_endpoint_repair:
        record['allowEksConsoleRecovery'] = True
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.deployment-execution-', delete=False) as pending:
            temporary = Path(pending.name)
            json.dump(record, pending)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def deployment_execution(ui, directory, review, request, receipt, start_local):
    path = directory / EXECUTION_FILE
    digest = execution_digest(review, request, receipt)
    if path.exists() or path.is_symlink():
        try:
            saved = None if path.is_symlink() else read_json(path)
            if saved['reviewedPlanSha256'] == digest and saved['mode'] in ('local', 'staged', 'existing_roles'):
                return saved['mode']
        except (OSError, ValueError, TypeError, KeyError):
            pass
        raise SetupError(tr('The saved execution choice does not match this reviewed deployment. Restore the original deployment files before resuming.'))

    if request['spec'].get('deployType') == 'K8S':
        ui.explain(tr('If this machine cannot verify the private Kafka endpoint, the wizard runs a temporary client Job in EKS and reports the result.'))
    endpoint_scope = (review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'K8S'
                      and review.get('consoleAccess', {}).get('mode') == 'local')
    if start_local:
        mode = 'local'
    else:
        if review.get('consoleMode') == 'existing':
            ui.explain(tr('The wizard has saved the deployment files. Choose who prepares the IAM roles and '
                          'creates Kafka through the existing Console.'))
            local = tr('Configure IAM and create Kafka through the existing Console')
            roles_ready = tr('IAM roles ready · Create Kafka through the existing Console')
        else:
            ui.explain(tr('The wizard has saved the deployment files. Choose who prepares the IAM roles, '
                          'installs Console and creates Kafka.'))
            local = tr('Configure IAM, install Console and create Kafka')
            roles_ready = tr('IAM roles ready · Install Console and create Kafka')
        if endpoint_scope:
            ui.explain(tr('If you deploy through the wizard, it can add this computer’s public IPv4 address to the existing EKS public access list when needed to connect. This adds one address, keeps all existing entries, and applies when reopening Console from this folder.'))
        mode = pick(ui, tr('How will you run this deployment?'), [
            ('local', local),
            ('existing_roles', roles_ready),
            ('later', tr('Keep the files and deploy later or hand off')),
        ])
    if mode == 'later':
        from deployment_files import export_terraform, write_deployment_files

        root = bundle_root(directory)
        guide = root / ('README.md' if root != directory else 'deployment-files.md')
        missing_terraform = not (root / 'terraform/README.md').is_file()
        if missing_terraform:
            export_terraform(directory)
        if missing_terraform or not guide.is_file():
            guide = write_deployment_files(directory, resume=resume_command(directory))
        show_deployment_handoff(ui, guide=guide,
                                guidance=tr('Share the permission preparation directory with your IAM administrator. Use the AWS CLI scripts or Terraform instructions in the file guide to deploy.'),
                                resume=resume_command(directory))
        mark_prepared()
        return None
    save_execution_choice(path, digest, mode, allow_endpoint_repair=endpoint_scope and not start_local)
    return mode


def finish_deployment(ui, directory, *, start_local=False, inspect_only=False):
    if inspect_only:
        ui.show(tr('Deployment files saved to {0}', bundle_root(directory)))
        ui.explain(tr('This is an earlier deployment. Its files are available for review only. Keep the original installer for changes and removal. No operation was submitted.'))
        pause()
        return
    from identity_recovery import selected_revision
    directory = records_directory(directory)
    try:
        saved = selected_revision(directory)
    except PreparationError as error:
        ui.show_error(tr('Could not select the revised deployment'), SetupError(str(error)), recovery=(
            tr('Restore the files for the saved revision, then use the resume command.'),
        ), expand=False)
        ui.show(resume_command(directory))
        fail_operation()
        return
    if saved:
        directory = saved
        ui.explain(tr('Resuming the revised deployment from {0}.', directory))
    report_completion = start_local
    while directory is not None:
        bundle = Path(directory).resolve()
        try:
            with deployment_lock(bundle):
                result = finish_reviewed_deployment(ui, bundle, start_local=start_local)
                if isinstance(result, bool) or result is None:
                    if not report_completion:
                        return
                    if result is not True:
                        return False
                    request = read_json(section_directory(bundle, 'cluster') / 'cluster-request.json')
                    accepted = accepted_creation(bundle, request)
                    return bool(accepted and saved_kafka_connection(bundle, request['name'], accepted[1]['instanceId']))
        except (EOFError, KeyboardInterrupt):
            show_interrupted_deployment(ui, bundle)
            raise
        directory = result
        # A replacement directory is returned only after the operator reviewed its
        # identity changes and chose to run preparation with the amended plan.
        start_local = True


def finish_console_delivery(ui, directory, review):
    mode = review.get('consoleAccess', {}).get('mode')
    if mode in (None, 'api'):
        show_completion(ui, directory, review)
        mark_completed()
        return True
    from console_access import ConsoleAcceptance, open_console

    delivered = False
    shown = False
    interrupted = False
    acceptance = ConsoleAcceptance()

    def show_result(address=None):
        show_completion(ui, directory, review, web_ready=acceptance.page_ready or delivered,
                        instance_list_ready=acceptance.instance_list_ready,
                        console_notes=acceptance.notes, tunnel_address=address)

    def show_live_address(address):
        nonlocal shown
        show_result(address)
        shown = True

    interactive = getattr(ui.show, 'interactive', False) is True and sys.stdin.isatty()
    try:
        delivered = open_console(ui, directory, interactive=False, diagnostics=acceptance.notes, acceptance=acceptance,
                                 on_tunnel_ready=show_live_address if interactive else None) == 0
    except (EOFError, KeyboardInterrupt):
        interrupted = True
        raise
    finally:
        if not shown and not interrupted:
            show_result()
    if not delivered:
        fail_operation()
    else:
        mark_completed()
    return delivered


def finish_reviewed_deployment(ui, directory, *, start_local):
    directory = Path(directory).resolve()
    prep = directory / 'deployment-preparation'
    try:
        plan = read_json(prep / PLAN_FILE)
    except (OSError, ValueError):
        raise SetupError(tr('The wizard could not read deployment-preparation/{0}. Recover the original preparation plan from this deployment, then run the resume command with the original output folder.', PLAN_FILE)) from None
    if not isinstance(plan, dict):
        raise SetupError(tr('The wizard could not read deployment-preparation/{0}. Recover the original preparation plan from this deployment, then run the resume command with the original output folder.', PLAN_FILE))
    receipt = receipt_for(plan)
    try:
        ready = read_json(prep / RESULT_FILE) == receipt
    except (OSError, ValueError):
        ready = False
    try:
        review = read_json(directory / 'review.json')
        if not isinstance(review, dict) or not all(review.get(k) for k in ('account', 'name', 'region')):
            raise ValueError()
        if review.get('consoleMode') not in ('new', 'existing') or (review['consoleMode'] == 'new' and
                (review.get('consoleDeploy') not in ('K8S', 'IAAS') or
                 review['consoleDeploy'] == 'K8S' and not review.get('consoleEksArn'))):
            raise ValueError()
        request = read_json(section_directory(directory, 'cluster') / 'cluster-request.json')
        if not isinstance(request, dict) or request.get('name') != review['name']:
            raise ValueError()
    except (OSError, ValueError):
        raise SetupError(tr('Open the original wizard output folder containing review.json and cluster-request.json.')) from None
    if not isinstance(review.get('consoleAccess', {}), dict):
        raise SetupError(tr('The saved Console access settings in review.json are unreadable. Restore the original review.json for this deployment before resuming. The wizard did not start any cloud operations.'))
    spec = request.get('spec')
    if (not isinstance(spec, dict) or any(spec.get(key) != expected for key, expected in
            {'provider': 'aws', 'scope': review['account'], 'region': review['region'], 'vpc': review.get('vpc')}.items())):
        raise SetupError(tr('The reviewed deployment and cluster-request.json do not name the same AWS account, Region and VPC. Restore both files from this deployment before resuming. The wizard did not start any cloud operations.'))
    if 'privateDns' in plan and plan['privateDns'] != private_dns_target(spec):
        raise SetupError(tr('The preparation plan and cluster request specify different private DNS settings. Restore the original files for this deployment before resuming.'))
    if ('eksScheduling' in plan
            and plan['eksScheduling'] != scheduling_inputs(spec, plan['eksScheduling']['nodeGroup'])):
        raise SetupError(tr('The preparation plan and cluster request specify different EKS scheduling settings. Restore the original files for this deployment before resuming.'))
    ui.section(tr('Deploy Kafka through an existing AutoMQ Console') if review['consoleMode'] == 'existing'
               else tr('Deploy AutoMQ Console and Kafka'))
    ui.explain(tr('Prepared deployment: {0} · AWS account {1} · {2}', review['name'], review['account'], review['region']))
    verified = False
    revision = None
    self_deployment = False
    interrupted = False
    try:
        from saved_summary import deployment_summary_lines
        from step_info import reference_lines
        ui.set_step_info(deployment_summary_lines(directory, review, request, plan), reference_lines('review', {}))
        accepted = accepted_creation(directory, request)
        if accepted is not None:
            signed, response = accepted
            verified = bool(saved_kafka_connection(directory, review['name'], response['instanceId']))
            if not verified:
                ui.explain(tr('Console already returned cluster {0} for {1}. Resuming the status check.',
                              response['instanceId'], review['name']))
                verified = observe_created(ui, directory, review, signed, response)
            if verified:
                return finish_console_delivery(ui, directory, review)
            return
        from deployment_files import verify_exported_policies
        verify_exported_policies(directory)
        if not compatible_console(review, request):
            ui.explain(tr('This saved plan uses different Console and Kafka platforms or different EKS clusters. Start a new setup and use EC2 for both, or install both in the same EKS cluster.'))
            fail_operation()
            return
        if plan.get('region') != review['region'] or plan.get('account', review['account']) != review['account']:
            raise SetupError(tr('The preparation plan targets another AWS account or Region. Restore the original deployment-preparation directory for this deployment before resuming. The wizard did not run permission preparation or installation.'))
        needs_installation = (review['consoleMode'] == 'new'
                              and not has_console_install_receipt(directory, review['consoleDeploy'] == 'K8S')
                              and not (directory / 'signed-create').exists())
        mode = deployment_execution(ui, directory, review, request, receipt, start_local)
        if mode is None:
            self_deployment = True
            return
        local = mode in ('local', 'existing_roles')
        if mode == 'existing_roles':
            from deployment_execution_access import confirm_existing_roles

            if not confirm_existing_roles(ui, directory, review, plan, receipt, prepared=ready,
                                          needs_installation=needs_installation, choose=pick):
                return
        elif not ready:
            execution_choice = saved_execution_choice(directory, review, request, plan)
            prepared = prepare_permissions(ui, prep / 'prepare-deployment.sh', receipt, plan, start_local=local,
                                           allow_endpoint_repair=local and execution_choice.get('allowEksConsoleRecovery') is True)
            if isinstance(prepared, Path):
                revision = prepared
                return revision
            if not prepared:
                ui.show(shlex.join(['bash', str(prep / 'prepare-deployment.sh')]))
                return
        if needs_installation:
            if not install_console(ui, directory, review, start_local=local):
                return
        verified = submit_cluster(ui, directory, review, request, start_local=local)
    except (OSError, ValueError, KeyError, TypeError):
        ui.explain(tr('Some deployment files are missing or unreadable. Restore the original output folder and resume.'))
        fail_operation()
    except SetupError as error:
        ui.show_error(tr('Could not resume deployment'), error, recovery=(
            tr('Keep the original output folder and use the resume command after addressing the cause.'),
        ), expand=False)
        fail_operation()
    except (Back, RetryNode):
        ui.explain(tr('Deployment paused. Your files and completed operations are saved.'))
        pause()
    except (EOFError, KeyboardInterrupt):
        interrupted = True
        raise
    finally:
        if not verified and revision is None and not self_deployment and not interrupted:
            ui.explain(tr('Resume this deployment from its saved choices with the following command.'))
            ui.show(resume_command(directory))
            show_cleanup_hint(ui, directory, review)
    if verified:
        return finish_console_delivery(ui, directory, review)
