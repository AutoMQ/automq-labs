"""Uninstall a deployment from its saved wizard output."""
from deployment_layout import bundle_root, records_directory, section_directory
from argparse import Namespace
from contextlib import nullcontext
import ipaddress
import re
import shlex
from subprocess import SubprocessError, TimeoutExpired
from urllib.parse import urlsplit

from cleanup import CleanupError, run_cleanup
from cleanup_eks_access import CleanupEKS, RECORD
from cmp_sign import console_origin
from core import Back, RetryNode, SetupError
from deployment_preparation import PreparationError
from eks import kubectl_arguments
from final_deployment import cleanup_command, console_tunnel, read_json, show_execution_details
from i18n import tr


def console_uses_tunnel(review, url):
    return (review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'K8S' and
            (not url or urlsplit(url).hostname in ('localhost', '127.0.0.1', '::1')))


def connect_console(directory, review, receipt, override=None, *, env=None):
    if override:
        return nullcontext(console_origin(override))
    mode = review.get('consoleAccess', {}).get('mode')
    if mode == 'public-ssh':
        from console import public_console_tunnel
        return public_console_tunnel(directory)
    if mode == 'public-http':
        from console_access import public_http_origin
        try:
            return nullcontext(public_http_origin(directory))
        except SetupError as error:
            raise CleanupError(str(error)) from None
    saved = receipt / 'create-target.json'
    url = console_origin(read_json(saved)['consoleUrl']) if saved.is_file() else None
    new = review.get('consoleMode') == 'new'
    if console_uses_tunnel(review, url):
        arn = review['consoleEksArn']
        name = arn.rsplit('/', 1)[-1]
        command = kubectl_arguments({'name': name, 'arn': arn}, '-n', review.get('consoleNamespace', 'automq-console'), 'port-forward',
                                    'service/automq-console-web-loadbalancer', ':80', '--address', '127.0.0.1')
        kubeconfig = review.get('consoleKubeconfig') or command[2]
        if not re.fullmatch(r'eks-[A-Za-z0-9_-]+[.]kubeconfig', kubeconfig):
            raise CleanupError(tr('The saved EKS kubeconfig name does not match the installation record. Restore review.json and the kubeconfig from the original deployment, then run the uninstall preview.'))
        command[2] = kubeconfig
        if (section_directory(directory, 'console') / command[2]).is_file():
            return console_tunnel(directory, command=command, **({'env': env} if env is not None else {}))
        return console_tunnel(directory)
    launch = section_directory(directory, 'console') / 'console-launch.json'
    if not url and new and review.get('consoleDeploy') == 'IAAS' and launch.is_file():
        url = f"http://{ipaddress.IPv4Address(read_json(launch)['PrivateIp'])}:8080"
    if not url:
        raise CleanupError(tr('The saved record has no Console address. Get this deployment’s Console URL from its operator, then run the uninstall preview with --console-url and that address.'))
    return nullcontext(url)


def uninstall_deployment(ui, directory, *, preview=False, cluster_only=False, console_url=None, receipt=None,
                         include_created_resources=False, timeout=900, console_launch=None):
    from identity_recovery import selected_revision

    directory = records_directory(directory.expanduser().resolve())
    try:
        directory = selected_revision(directory) or directory
    except PreparationError as error:
        ui.show_error(tr('Could not select the revised deployment'), SetupError(str(error)), recovery=(
            tr('Restore the files for the saved revision, then run the uninstall preview.'),
        ), expand=False)
        ui.show(cleanup_command(directory, cluster_only=cluster_only,
                                include_created_resources=include_created_resources) + ' --preview')
        return 1
    if receipt is not None:
        receipt = receipt.expanduser()
        if receipt.parts[:1] == ('state',):
            receipt = bundle_root(directory) / receipt
        else:
            receipt = directory / receipt
    args = Namespace(bundle=directory, receipt=receipt, console_url=console_url, console_launch=console_launch,
                     cluster_only=cluster_only, apply=not preview, timeout=timeout,
                     include_created_resources=include_created_resources)
    ui.section(tr('Uninstall AutoMQ deployment'))
    access = route = None
    stage, cluster_id, review = 'inspect', '', {}
    revoke_failed = False
    resume = cleanup_command(directory, cluster_only=cluster_only, include_created_resources=include_created_resources)
    if console_url:
        resume += ' ' + shlex.join(['--console-url', console_url])
    if receipt:
        resume += ' ' + shlex.join(['--receipt', str(receipt)])

    def report_stage(current, target, saved_review):
        nonlocal stage, cluster_id, review
        stage, cluster_id, review = current, target, saved_review
        if stage == 'inspect':
            ui.explain(tr('Checking the saved uninstall targets for Kafka cluster {0}.', cluster_id))

    def prepare_eks(bundle, saved_review, signed, dedicated):
        nonlocal access, route
        if not dedicated and not (bundle / RECORD).is_file():
            saved = signed / 'create-target.json'
            url = read_json(saved).get('consoleUrl') if saved.is_file() else None
            if console_url or not console_uses_tunnel(saved_review, url):
                return None
        kubeconfig = saved_review.get('consoleKubeconfig')
        if not kubeconfig or not re.fullmatch(r'eks-[A-Za-z0-9_-]+[.]kubeconfig', kubeconfig):
            return None  # Legacy deployments can still use the recorded default context.
        access = CleanupEKS(ui, bundle, saved_review, section_directory(bundle, 'console') / kubeconfig, preview)
        ui.explain(tr('Checking the Kubernetes API for EKS cluster {0}, Console namespace {1}.',
                      access.name, saved_review.get('consoleNamespace', 'automq-console')))
        route = access.prepare()
        return route

    def finish():
        nonlocal revoke_failed
        if not access:
            return
        try:
            access.revoke()
        except (PreparationError, OSError) as error:
            revoke_failed = True
            saved = access.record or {}
            update_id = getattr(error, 'update_id', None) or saved.get('update_id')
            details = (tr('EKS update ID · {0}', update_id),) if update_id else ()
            ui.show_error(tr('Could not verify removal of temporary EKS access'), SetupError(
                tr('Temporary public access for {0} may still be present on EKS cluster {1}.',
                   saved['proposal']['cidr'], access.name),
                details=(*details, str(access.path)), recovery=(
                    tr('Check the cluster’s EKS update history and public access rules, then rerun the same uninstall command to reconcile the record.'),
                    resume,
                )), expand=False)
            show_execution_details(ui, (*details, str(access.path)))

    def show_failure(title, error):
        state = {
            'inspect': tr('No Kafka or Console deletion was submitted in this attempt.'),
            'kafka': tr('The wizard was waiting for Kafka cluster {0}. Preview its current state before continuing.', cluster_id),
            'console': tr('Kafka cluster {0} is gone. Preview the Helm release before continuing Console removal.', cluster_id),
        }[stage]
        ui.show_error(title, error, recovery=(state,), expand=False)
        ui.show(resume + ' --preview')
        if error.details:
            show_execution_details(ui, error.details)

    def confirm(name, instance_id):
        ui.explain(tr('Confirm removal of the resources listed for deployment {0}. This action cannot be undone.', name))
        try:
            value = ui.prompt(tr('Enter the Kafka cluster ID {0} to start the deletion.', instance_id))
        except (Back, RetryNode):
            value = ''
        if value == instance_id:
            return True
        ui.explain(tr('Uninstall cancelled. No deletion was submitted in this run.'))
        return False

    try:
        from cleanup_owned_resources import OwnedResources

        prepare_owned = None if cluster_only else OwnedResources
        result = run_cleanup(args, connect=lambda bundle, review, receipt: connect_console(bundle, review, receipt, console_url, env=route),
                             emit=ui.show, confirm=confirm, translate=tr, prepare_eks=prepare_eks, report_stage=report_stage,
                             finish=finish, prepare_owned=prepare_owned)
    except (Back, RetryNode):
        ui.explain(tr('Uninstall cancelled. No deletion was submitted in this run.'))
        return 1 if revoke_failed else 0
    except KeyboardInterrupt:
        ui.explain(tr('The uninstall was interrupted. A deletion already submitted may still be running. Keep the original deployment directory and use the same command with --preview to check current state before continuing.'))
        return 130
    except SetupError as error:
        show_failure(tr('Could not check EKS access for uninstall'), error)
        return 1
    except PreparationError as error:
        if review.get('consoleAccess', {}).get('mode') == 'public-ssh':
            show_failure(tr('Could not establish the Console SSH tunnel.'), SetupError(str(error)))
        else:
            show_failure(tr('Could not connect to the EKS Console'), SetupError(
                tr('The wizard could not open a port forward to Console.'),
                recovery=(tr('Check the port-forward permission in this Console namespace or supply a reachable URL for this same Console with --console-url.'),)))
        return 1
    except (CleanupError, OSError, SubprocessError, ValueError, KeyError, TypeError) as error:
        if isinstance(error, CleanupError):
            reason, _, detail = str(error).partition('\nTechnical details: ')
            show_failure(tr('Could not finish this uninstall step'), SetupError(tr(reason), details=(detail,) if detail else ()))
            return 1
        elif isinstance(error, TimeoutExpired):
            command = shlex.join(error.cmd) if isinstance(error.cmd, (list, tuple)) else str(error.cmd)
            show_failure(tr('Uninstall command timed out'), SetupError(
                tr('The command did not finish after {0} seconds.', error.timeout),
                details=(tr('EKS cluster · {0}', review['consoleEksArn']) if review.get('consoleEksArn') else cluster_id,
                         tr('Console namespace · {0}', review.get('consoleNamespace', 'automq-console'))
                         if review.get('consoleEksArn') else tr('Kafka cluster · {0}', cluster_id),
                         command),
            ))
            return 1
        elif isinstance(error, FileNotFoundError) and error.filename in ('aws', 'kubectl', 'helm'):
            ui.explain(tr('This machine could not start {0}. Install it or run the uninstall preview from a machine with the required tools and target access.', error.filename))
        else:
            ui.explain(tr('Uninstall stopped before it could verify the result. Verify that the original deployment directory contains readable review.json, cluster-request.json and the matching signed request and response. For EKS, also verify that AWS CLI, kubectl and Helm run in this terminal.'))
        ui.explain(tr('After resolving the problem, run the same uninstall command with --preview to check the resource state. Continue only after the preview shows the expected target.'))
        return 1
    return 1 if revoke_failed or result is False else 0
