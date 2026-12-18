"""Loopback management access for a reviewed, Terraform-installed EKS Console."""
from contextlib import contextmanager, ExitStack
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from core import SetupError
from i18n import tr
from native_terraform_lifecycle import _digest, _json, NativeError
from verification_runners import require

RELEASE = 'automq-console'
SERVICE = RELEASE + '-web-loadbalancer'


class ForwardError(SetupError):
    pass


def binding(root, info):
    # No socket or AWS access during export. Keep the origin stable across
    # processes: the saved plan and journal bind the exact Kafka inputs.
    ordinary = _json((root / 'console/ordinary.auto.tfvars.json').read_bytes())['ordinary']
    require(info['mode'] == 'new_console' and info['platform'] == 'eks'
            and ordinary['release'] == RELEASE and ordinary['kube_context'] == info['context']
            and info['context'].split(':')[3:5] == [info['region'], info['account']])
    seed = info['bundle_sha256'] + info['environment_id'] + info['name']
    port = 18080 + int(sha256(seed.encode()).hexdigest()[:8], 16) % 20000
    return dict(namespace=ordinary['namespace'], port=port)


def endpoint(info):
    return 'http://127.0.0.1:' + str(info['eks_forward']['port'])


def notice(info):
    return tr('EKS port forwarding · {0}/automq-console · {1} on this computer only',
              info['eks_forward']['namespace'], endpoint(info))


def guide(info):
    target = info['eks_forward']
    command = (f"kubectl --context {info['context']} --namespace {target['namespace']} "
               f"port-forward --address 127.0.0.1 pod/{RELEASE}-0 {target['port']}:8080")
    return [notice(info),
            tr('Independent Terraform: after Helm reports deployed, check the Ready Console Pod and subscription. In a separate terminal with the same approved kubeconfig, run the command below before Kafka planning or removal. Keep it running through apply. If binding fails, stop. Never use an existing listener or change the saved port.'),
            '\n'.join(['```sh', command, '```']),
            tr('Use the saved console_endpoint in state/records/kafka.inputs.json. Stop forwarding with Ctrl+C after Kafka operations, before removing Console. Skip this connection if Kafka is already removed. The wizard manages the connection automatically.')]


def credentials(root, info):
    from cmp_sign import service_credentials
    path = root.parent / 'state/credentials/cmp-credentials.json'
    try:
        require(_digest(path, private=True) == info['eks_credentials_sha256'])
        return service_credentials(path)
    except (NativeError, OSError, ValueError):
        raise ForwardError(tr('Restore the original protected state/credentials/cmp-credentials.json for this Console. Do not use the admin password.')) from None


def check_service(command, env, namespace):
    from deployment_preparation import run

    # The reviewed chart has one replica. Forward to its exact Pod, not to
    # an arbitrary Pod matching a subsequently broadened Service selector.
    svc = _json(run([*command, 'get', 'service', SERVICE, '-o', 'json'], env=env, timeout=12))
    meta, spec = svc['metadata'], svc['spec']
    annotations = meta['annotations']
    require(meta['name'] == SERVICE and meta['namespace'] == namespace
            and annotations['meta.helm.sh/release-name'] == RELEASE
            and annotations['meta.helm.sh/release-namespace'] == namespace
            and spec['type'] == 'ClusterIP' and spec['selector'] == {
                'app.kubernetes.io/name': 'automq-byoc-console-chart', 'app.kubernetes.io/instance': RELEASE}
            and len(spec['ports']) == 1)
    port = spec['ports'][0]
    require(port['port'] == 80 and port['protocol'] == 'TCP' and port['targetPort'] == 'web')
    fields = ['.metadata.namespace', '.metadata.ownerReferences[?(@.controller==true)].kind',
              '.metadata.ownerReferences[?(@.controller==true)].name', '.spec.serviceAccountName',
              '.metadata.labels.app\\.kubernetes\\.io/instance', '.metadata.labels.app\\.kubernetes\\.io/name',
              '.spec.containers[*].ports[?(@.name=="web")].containerPort',
              '.status.conditions[?(@.type=="Ready")].status']
    projection = 'jsonpath=' + '{"|"}'.join('{' + field + '}' for field in fields)
    pod = run([*command, 'get', 'pod', RELEASE + '-0', '-o', projection], env=env, timeout=12)
    require(pod.strip().split('|') == [namespace, 'StatefulSet', RELEASE, RELEASE, RELEASE,
                                      'automq-byoc-console-chart', '8080', 'True'])


@contextmanager
def connection(root, info, *, browser=False):
    from console_browser_tunnel import browser_gateway
    from deployment_preparation import PreparationError, verify_eks_api
    from final_deployment import forward_console_process
    from verification_flow import checked_output, original_vars

    namespace = info['eks_forward']['namespace']
    arn = info['context']
    with ExitStack() as stack:
        try:
            require(binding(root, info) == info['eks_forward'] and info['console_origin'] == endpoint(info))
            require(checked_output(root / 'console', 'release_name') == RELEASE
                    and checked_output(root / 'console', 'release_status') == 'deployed')
            original_vars(root, 'console')
            config = Path(stack.enter_context(TemporaryDirectory())) / 'kubeconfig'
            env = verify_eks_api(info['region'], dict(name=arn.split('/')[-1], arn=arn), kubeconfig_path=config)
            command = ['kubectl', '--kubeconfig', str(config), '--context', arn, '-n', namespace]

            def start():
                try:
                    check_service(command, env, namespace)
                except (ValueError, KeyError, IndexError, TypeError):
                    raise PreparationError('Unexpected Console Service or Pod', category='wrong_target') from None
                return forward_console_process(root, [*command, 'port-forward', 'pod/' + RELEASE + '-0',
                                                       '0:8080', '--address', '127.0.0.1'], env,
                                               ready=rb'^Forwarding from 127[.]0[.]0[.]1:(\d+) -> 8080\b',
                                               guarded=True)

            port = None if browser else info['eks_forward']['port']
            origin = stack.enter_context(browser_gateway(start, management_port=port))
            require(browser or origin == endpoint(info))
        except OSError as error:
            import errno
            if error.errno == errno.EADDRINUSE:
                raise ForwardError(tr('The reviewed Console port {0} is busy. Free it and retry from the same folder. Do not change the plan or endpoint.', info['eks_forward']['port'])) from None
            raise ForwardError(tr('Could not open the local Console connection. Check kubectl and local port access.')) from None
        except (PreparationError, NativeError, ValueError, TypeError, KeyError, IndexError):
            raise ForwardError(tr('Could not verify the EKS Console in {0}. Check the Helm release, Ready Pod, Service and pods/portforward permission. Retry from the original folder.', namespace)) from None
        yield origin
