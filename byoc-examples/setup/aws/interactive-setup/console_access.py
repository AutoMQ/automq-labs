"""Check and open the Console Web UI independently of Kafka deployment."""

from deployment_layout import bundle_root, records_directory, section_directory
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.client import HTTPException
import ipaddress
import json
from pathlib import Path
import re
import shlex
import socket
import ssl
import time
from typing import Optional
import webbrowser
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from cleanup import CMP, CMPRequestError
from cmp_sign import CREATE_PATH, console_origin, creation_instance_id, public_http_console_origin, service_credentials
from console_browser_tunnel import browser_connection, browser_gateway
from core import Back, SetupError, write_private
from i18n import current_language, tr
from progress import operation


RESULT_FILE = 'console-web-result.json'
LOOPBACK = ('localhost', '127.0.0.1', '::1')
LOCAL_MODES = ('local', 'public-ssh')
LOGIN_PATH = '/auth/login'
HTTP_CONNECT_TIMEOUT = 10
HTTP_IDLE_TIMEOUT = 30
HTTP_TOTAL_TIMEOUT = 180
MAX_ASSET_BYTES = 16 * 1024 * 1024


@dataclass
class ConsoleAcceptance:
    page_ready: bool = False
    instance_list_ready: Optional[bool] = None
    notes: list = field(default_factory=list)


def web_warning():
    return tr('Testing only. HTTP on port 8080 sends passwords and session data in cleartext. Only the approved IPv4 can connect. SSH protects setup and management API calls.')


def access_label(mode):
    return {
        'url': tr('Use an existing HTTPS address'),
        'ingress': tr('Create a private HTTPS entry on EKS'),
        'local': tr('Open a temporary Console connection with EKS port forwarding'),
        'private': tr('Use the private EC2 address'),
        'public-https': tr('Set up direct public HTTPS on EC2'),
        'public-ssh': tr('Test from a public IP through an SSH tunnel'),
        'public-http': tr('Direct public IP access (testing only)'),
        'api': tr('Use OpenAPI only'),
    }[mode]


def https_origin(value):
    try:
        origin = console_origin(value)
        parsed = urlsplit(origin)
        if parsed.scheme == 'https' and parsed.hostname not in LOOPBACK and parsed.port != 0:
            return origin
    except ValueError:
        pass
    raise SetupError(tr('Enter a fixed HTTPS address without a path, such as https://console.example.com.'))


def private_ingress(host, certificate, sources, state, aws=None):
    host = host.lower().rstrip('.')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if len(host) > 253 or not re.fullmatch(rf'{label}(?:\.{label})+', host) or not re.search(r'[a-z]', host.rsplit('.', 1)[1]):
        raise SetupError(tr('Enter the fully qualified DNS name for Console, such as console.example.com.'))
    region, account = state['home']['region'], state['account']
    partition = state['console_eks']['arn'].split(':')[1]
    if not certificate.startswith(f'arn:{partition}:acm:{region}:{account}:certificate/'):
        raise SetupError(tr('Use an ACM certificate in account {0} and Region {1}.', account, region))
    try:
        networks = list(ipaddress.collapse_addresses(ipaddress.IPv4Network(item.strip())
                                                     for item in sources.split(',')))
        if any(network.prefixlen == 0 for network in networks):
            raise ValueError()
    except ValueError:
        raise SetupError(tr('Enter one or more specific IPv4 CIDRs. Use the office or VPN networks that need HTTPS access.')) from None
    access = {'mode': 'ingress', 'origin': 'https://' + host, 'host': host, 'certificate': certificate,
              'sources': ','.join(map(str, networks))}
    if aws is None:
        return access
    record = aws.read('acm', 'describe-certificate', '--certificate-arn', certificate)
    details = record.get('Certificate') if isinstance(record, dict) else None
    alternatives = details.get('SubjectAlternativeNames', []) if isinstance(details, dict) else None
    if (not isinstance(details, dict) or not isinstance(details.get('DomainName'), str)
            or not isinstance(details.get('Status'), str) or not isinstance(alternatives, list)
            or not all(isinstance(name, str) for name in alternatives)):
        raise SetupError(tr('AWS did not return a readable ACM certificate record. Open ACM in the reviewed account and Region to confirm the certificate status and DNS names, then retry or choose another certificate.'))
    names = [details['DomainName'], *alternatives]
    if details['Status'] != 'ISSUED' or not ({host, '*.' + host.split('.', 1)[1]} & {name.lower() for name in names}):
        raise SetupError(tr('Use an issued ACM certificate that covers {0}. Check its DNS names in ACM.', host))
    return access


def open_command(directory):
    from deployment_files import wizard_command

    return shlex.join([*wizard_command(), '--lang', current_language(),
                       '--open-console-from', str(bundle_root(directory).resolve())])


def read_object(path):
    try:
        result = json.loads(path.read_text(encoding='utf-8'))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def accepted_cluster(directory, name):
    request = read_object(section_directory(directory, 'cluster') / 'cluster-request.json')
    if not request or request.get('name') != name:
        return None, None
    accepted = {}
    for receipt in sorted(directory.glob('*/create-response.json')):
        cluster_id = creation_instance_id(read_object(receipt), name)
        if (cluster_id and not receipt.with_name('create-rejected').is_file()
                and read_object(receipt.with_name('request.json')) == request):
            accepted.setdefault(cluster_id, read_object(receipt.with_name('create-target.json')).get('consoleUrl'))
    return next(iter(accepted.items())) if len(accepted) == 1 else (None, None)


def public_http_origin(directory):
    console_dir = section_directory(directory, 'console')
    receipt = console_dir / 'console-launch.json'
    if not receipt.exists():
        receipt = console_dir / 'console-installed.json'
    value = read_object(receipt).get('PublicIp')
    try:
        return public_http_console_origin(value)
    except ValueError:
        raise SetupError(tr('The Console installation record has no usable public IPv4 address. Check the recorded EC2 instance and rerun the installer from the original deployment folder.')) from None


def access_target(directory, review):
    access = review.get('consoleAccess', {})
    if not isinstance(access, dict):
        raise SetupError(tr('The saved Console access settings in review.json are unreadable. Restore review.json from this deployment, or pass the Console HTTPS address with --console-url.'))
    mode = access.get('mode')
    if mode:
        if mode in ('url', 'ingress', 'public-https'):
            return mode, https_origin(access.get('origin', ''))
        if mode == 'api':
            return mode, None
        if review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'IAAS':
            if mode == 'public-ssh':
                return mode, None
            if mode == 'public-http':
                return mode, public_http_origin(directory)
    if review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'K8S':
        if not isinstance(review.get('consoleEksArn'), str) or not review['consoleEksArn']:
            raise SetupError(tr('The saved EKS Console target is missing. Restore review.json from this deployment, or pass the Console HTTPS address with --console-url.'))
        return 'local', None
    if review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'IAAS':
        ip = read_object(section_directory(directory, 'console') / 'console-launch.json').get('PrivateIp')
        if ip:
            try:
                return 'private', f'http://{ipaddress.IPv4Address(ip)}:8080'
            except ipaddress.AddressValueError:
                raise SetupError(tr('The PrivateIp in console-launch.json is not an IPv4 address. Restore the original launch receipt, or run the browser check with --console-url and the HTTPS address for this Console.')) from None
    _, url = accepted_cluster(directory, review.get('name'))
    if url and urlsplit(console_origin(url)).hostname not in LOOPBACK:
        return 'url', console_origin(url)
    return 'unknown', None


class ConsoleProbeError(Exception):
    """A browser prerequisite failed."""

    def __init__(self, message, *, recovery=None):
        super().__init__(message)
        self.recovery = recovery


class ConsoleAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src'):
            self.paths.append(attrs['src'])
        elif tag == 'link' and attrs.get('rel') in ('stylesheet', 'modulepreload') and attrs.get('href'):
            self.paths.append(attrs['href'])


def same_origin(url, origin):
    left, right = urlsplit(url), urlsplit(origin)
    return (left.scheme, left.hostname, left.port or (443 if left.scheme == 'https' else 80)) == (
        right.scheme, right.hostname, right.port or (443 if right.scheme == 'https' else 80))


def console_read(url, origin, *, asset=False, direct=False):
    from http.client import HTTPConnection, HTTPSConnection
    from urllib.request import HTTPHandler, HTTPSHandler

    class ReadTimeout:
        def connect(self):
            super().connect()
            self.sock.settimeout(HTTP_TOTAL_TIMEOUT if asset and urlsplit(origin).hostname in LOOPBACK else HTTP_IDLE_TIMEOUT)

    class HTTPWithReadTimeout(ReadTimeout, HTTPConnection):
        pass

    class HTTPSWithReadTimeout(ReadTimeout, HTTPSConnection):
        pass

    class HTTP(HTTPHandler):
        def http_open(self, request):
            return self.do_open(HTTPWithReadTimeout, request)

    class HTTPS(HTTPSHandler):
        def https_open(self, request):
            return self.do_open(HTTPSWithReadTimeout, request, context=self._context)

    class LocalRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not same_origin(newurl, origin):
                raise ConsoleProbeError(tr('Console redirects to another address.'),
                                        recovery=tr('Open the saved Console address in a browser. If your organization requires sign-in, complete it there and verify that the expected Console opens.'))
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    handlers = [LocalRedirect(), HTTP(), HTTPS()]
    if direct or urlsplit(origin).hostname in LOOPBACK:
        handlers.append(ProxyHandler({}))
    try:
        request = Request(url, headers={'Accept-Encoding': 'identity'})
        deadline = time.monotonic() + HTTP_TOTAL_TIMEOUT
        with build_opener(*handlers).open(request, timeout=HTTP_CONNECT_TIMEOUT) as result:
            content_type = result.headers.get_content_type()
            length = result.headers.get('Content-Length')
            payload = bytearray()
            while len(payload) <= MAX_ASSET_BYTES:
                if time.monotonic() >= deadline:
                    raise TimeoutError()
                chunk = result.read1(64 * 1024)
                if not chunk:
                    break
                payload.extend(chunk)
            if not payload or len(payload) > MAX_ASSET_BYTES or (length and int(length) != len(payload)):
                raise ConsoleProbeError(tr('Console returned an incomplete or oversized response for {0}.', urlsplit(url).path),
                                        recovery=tr('Ask the Console operator to confirm that the listener and any reverse proxy deliver this page or asset in full. Then reconnect and check the login page again.'))
            if asset and content_type not in ('text/javascript', 'application/javascript', 'text/css',
                                             'application/x-javascript'):
                raise ConsoleProbeError(tr('Console did not return a script or stylesheet for {0}.', urlsplit(url).path))
            return content_type, payload
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            recovery = tr('Use the organization’s approved network and open the Console address in a browser. Ask the Console operator to verify your access if the address is still blocked.')
        else:
            recovery = tr('Open the saved Console address in a browser to verify it belongs to this deployment. Ask the Console operator to check the service or reverse proxy if the login page or an asset still fails to load.')
        raise ConsoleProbeError(tr('Console returned HTTP {0} for {1}.', error.code, urlsplit(url).path),
                                recovery=recovery) from None
    except (OSError, HTTPException, ValueError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        if isinstance(reason, ssl.SSLCertVerificationError):
            message = tr('The browser needs a trusted certificate for this Console hostname.')
            recovery = tr('Ask the Console operator to verify the certificate covers this hostname and is trusted on your computer. Reconnect once the browser opens the address without a certificate error.')
        elif isinstance(reason, socket.gaierror):
            message = tr('This computer could not resolve the Console hostname.')
            recovery = tr('If the address is private, use the company network or VPN. Ask your DNS administrator to verify the hostname from that network, then reconnect.')
        else:
            message = tr('This computer could not finish downloading {0} from Console.', urlsplit(url).path)
            recovery = tr('Verify that this computer can open the Console address from the required network. If the address opens but the download still fails, have the Console operator check the service and proxy logs.')
        raise ConsoleProbeError(message, recovery=recovery) from None


def verify_console_page(origin, *, direct=False):
    content_type, page = console_read(origin + LOGIN_PATH, origin, direct=direct)
    assets = ConsoleAssets()
    assets.feed(page.decode('utf-8', errors='replace'))
    if content_type != 'text/html' or not assets.paths:
        raise ConsoleProbeError(tr('The address did not return the Console login page and its assets.'))

    def fetch(url):
        try:
            matches = same_origin(url, origin)
        except ValueError:
            raise ConsoleProbeError(tr('The Console login page refers to an invalid asset address. Ask the Console operator to check proxy rewriting and the login page, then reconnect.')) from None
        if not matches:
            raise ConsoleProbeError(tr('Console loads an asset from another address. Verify the login page in the browser.'))
        return console_read(url, origin, asset=True, direct=direct)

    try:
        paths = {urljoin(origin + LOGIN_PATH, source) for source in assets.paths}
    except ValueError:
        raise ConsoleProbeError(tr('The Console login page refers to an invalid asset address. Ask the Console operator to check proxy rewriting and the login page, then reconnect.')) from None
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = pool.map(fetch, sorted(paths))
        # Console versions that add scripts at runtime list those paths in the entry script.
        bundles = set()
        for kind, payload in entries:
            if kind != 'text/css':
                for match in re.findall(rb"""['"](/static/[\w./-]+\.(?:js|css))['"]""", payload):
                    bundles.add(urljoin(origin, match.decode('ascii')))
        for _ in pool.map(fetch, sorted(bundles - paths)):
            pass


def show_access_help(ui, directory, review, mode):
    from eks import kubectl_arguments

    if mode == 'local':
        ui.explain(tr('If port forwarding could not start, check that the Kubernetes API returns version information and that the permission check returns yes. If either check fails, give its result to the EKS administrator.'))
        arn = review['consoleEksArn']
        cluster = {'name': arn.rsplit('/', 1)[-1], 'arn': arn}
        ui.explain(tr('Run the commands from {0}.', directory))
        ui.show(shlex.join(kubectl_arguments(cluster, '--request-timeout=8s', 'get', '--raw=/version')))
        ui.show(shlex.join(kubectl_arguments(cluster, '-n', review.get('consoleNamespace', 'automq-console'), 'auth', 'can-i',
                                             'create', 'pods', '--subresource=portforward')))
    elif mode == 'ingress':
        show_ingress_dns(ui, directory, review)
    elif mode == 'public-ssh':
        ui.explain(tr('Open Console from the approved source IPv4 address and the original installation folder containing the SSH key. Check that the Console instance is running and TCP 22 is reachable.'))
    elif mode == 'public-https':
        show_public_console_dns(ui, directory, review)
        ui.explain(tr('Open the HTTPS address from the approved IPv4 address. Check that the browser trusts the certificate and that TCP 443 is reachable.'))
    elif mode == 'public-http':
        ui.explain(tr('Open the HTTP address from the approved source IPv4 address. Check that the Console instance is running and that its security group allows TCP 8080 from that source.'))
    else:
        ui.explain(tr('If the Console address is private, open it from the company network or VPN. Once the login page works there, reconnect to finish the check.'))
    ui.show(open_command(directory))


def show_ingress_dns(ui, directory, review):
    from eks import kubectl_arguments

    ui.explain(tr('Connect to the company network or VPN. Use the Ingress address shown by the command to ask your DNS administrator to point {0} at the internal ALB. If the Ingress has no address yet, ask the EKS operator to check the load balancer controller.', review['consoleAccess']['host']))
    arn = review['consoleEksArn']
    cluster = {'name': arn.rsplit('/', 1)[-1], 'arn': arn}
    ui.explain(tr('Run the command from {0}.', directory))
    ui.show(shlex.join(kubectl_arguments(cluster, '-n', review.get('consoleNamespace', 'automq-console'), 'get', 'ingress', 'automq-console')))


def show_public_console_dns(ui, directory, review, *, check=False):
    launch = read_object(section_directory(directory, 'console') / 'console-launch.json')
    host = urlsplit(https_origin(review['consoleAccess']['origin'])).hostname
    try:
        address = ipaddress.IPv4Address(launch.get('PublicIp'))
    except ipaddress.AddressValueError:
        ui.explain(tr('Point the DNS A record for {0} at the Console instance’s public IPv4 address in its installation receipt.', host))
    else:
        if check:
            try:
                records = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
                if {item[4][0] for item in records} == {str(address)}:
                    return
            except socket.gaierror:
                pass
        ui.explain(tr('Set the DNS A record for {0} to {1}. On the submitting machine, open https://{0} once DNS is ready.', host, address))
        if check:
            raise SetupError(tr('Console DNS does not resolve to the installed EC2 public IPv4 address. Update the A record, then resume deployment.'))


def initial_login_hint(folder, helm):
    # Never open the credential file just to display sign-in instructions.
    path = folder / ('console-secret.json' if helm else 'runtime.env')
    field = 'stringData.password' if helm else 'CONSOLE_INITIAL_PASSWORD'
    return tr('For your first Console sign-in as admin, use {0} in {1}. Change the password when prompted. Keep this file private.', field, path)


def show_console_access(ui, directory, review, *, web_ready=None, tunnel_address=None, retry_check=False):
    ui.section(tr('Console login'))
    try:
        mode, origin = access_target(directory, review)
    except (SetupError, ValueError):
        mode, origin = 'unknown', None
    if mode == 'api':
        ui.explain(tr('OpenAPI only. Web UI access was skipped.'))
        return
    if origin or tunnel_address:
        ui.show((origin or tunnel_address) + LOGIN_PATH)
    else:
        ui.explain(tr('Open Console through a temporary connection.') if mode in LOCAL_MODES else
                   tr('Console URL is pending.'))
    if review.get('consoleMode') == 'new':
        ui.show(tr('Initial username: {0}', 'admin'))
        ui.explain(initial_login_hint(section_directory(directory, 'console'), review.get('consoleDeploy') == 'K8S'))
    if web_ready is False:
        ui.explain(tr('Console login page check pending.'))
    if tunnel_address:
        return tr('Run this command after closing the local connection to get a new address.')
    if mode in LOCAL_MODES:
        return tr('Run this command to open Console on this computer.')
    if web_ready is False or retry_check or not origin:
        return tr('Run this command to check Console access from this computer.')


def verify_console_instance(directory, address, name, cluster_id, *, direct=False):
    try:
        credentials = service_credentials(section_directory(directory, 'credentials') / 'cmp-credentials.json')
    except (OSError, ValueError):
        raise ConsoleProbeError(tr('The wizard could not read the Console service account. Check cmp-credentials.json and reopen Console.')) from None
    try:
        result = CMP(console_origin(address), credentials, direct=direct).request(
            'GET', f'{CREATE_PATH}?instanceId={cluster_id}', timeout=15)
    except CMPRequestError as error:
        status = re.search(r' returned HTTP (\d{3})\b', str(error))
        if status and status[1] in ('401', '403'):
            message = tr('Console denied access to the instance list. Check the saved service account’s permission to list Kafka clusters.')
        elif status:
            message = tr('Console returned HTTP {0} for the instance list. Reopen Console to retry the check.', status[1])
        else:
            message = tr('Console did not return a readable instance list. Reopen Console to retry the check.')
        raise ConsoleProbeError(message) from None
    rows = result.get('list')
    if not isinstance(rows, list):
        raise ConsoleProbeError(tr('Console did not return a readable instance list. Reopen Console to retry the check.'))
    if not any(isinstance(row, dict) and row.get('instanceId') == cluster_id and row.get('name') == name
               for row in rows):
        raise ConsoleProbeError(tr('Console did not list Kafka cluster {0} ({1}). Check the service account’s access to this cluster and reopen Console.', name, cluster_id))


def connect_eks_console(ui, directory, review, session, *, repair_allowed):
    from deployment_preparation import EKSPreparationCheckError, PreparationError
    from eks_endpoint_access import apply_endpoint_access, propose_endpoint_access
    from final_deployment import endpoint_recovery_error

    try:
        return session.enter_context(browser_connection(directory, review))
    except EKSPreparationCheckError as error:
        if (not repair_allowed or error.category != 'kube_network'
                or not error.diagnostic.get('publicRestricted')):
            raise
        cluster = error.cluster
        if cluster['arn'] != review['consoleEksArn'] or not review.get('account'):
            raise
        plan = {'region': review['region'], 'account': review['account'],
                'roles': [{'binding': {'cluster': cluster}}]}
        try:
            proposal = propose_endpoint_access(plan, cluster['name'])
            if proposal:
                with operation(ui.show, tr('Adding {0} to the EKS public access list for {1}. Existing entries stay in place.',
                                           proposal.cidr, proposal.cluster_name), stage='eks.allow_source_ip'):
                    apply_endpoint_access(plan, proposal)
        except PreparationError as repair_error:
            notice = endpoint_recovery_error(repair_error)
            recovery = tr('Use an AWS identity that can update this EKS cluster, or connect from a network that can reach the Kubernetes API. Then reopen Console.')
            raise ConsoleProbeError(' '.join((notice.message, *notice.details)), recovery=recovery) from None
        if proposal is None:
            raise
    return session.enter_context(browser_connection(directory, review))


def verified_web_origin(root, info):
    """Verify a browser destination. Never use it to configure an API client."""
    import subprocess
    from core import tags
    from native_terraform_bundle import _status
    from native_terraform_ec2_bootstrap import LAUNCH, _read_private, bootstrap_status
    from native_terraform_lifecycle import NativeError
    from verification_runners import account, aws, read, require
    stage = root / 'console'
    try:
        require(info.get('console_web') == 'public-http' and _status(stage) == 'installed'
                and bootstrap_status(stage) == 'completed')
        launch = _read_private(stage / LAUNCH)
        origin = public_http_console_origin(launch['PublicIp'])
        instance = launch['InstanceId']
        cfg = _read_private(stage / 'ordinary.auto.tfvars.json')['ordinary']
        require(re.fullmatch('i-[0-9a-f]{8,17}', instance) and cfg['access_mode'] == 'public-http')
        state = _read_private(stage / 'terraform.tfstate')
        group, = [row for row in state['resources'] if row['mode'] == 'managed'
                  and row['type'] == 'aws_security_group' and row['name'] == 'console']
        owned, = group['instances']
        sg = owned['attributes']['id']
        require(re.fullmatch('sg-[0-9a-f]{8,17}', sg) and state['outputs']['instance_id']['value'] == instance
                and state['outputs']['public_ip']['value'] == launch['PublicIp'])
        account(info, read)
        reservation, = read(aws(info['region'], 'ec2', 'describe-instances', '--instance-ids', instance), 10)['Reservations']
        target, = reservation['Instances']
        require(reservation['OwnerId'] == info['account'] and target['InstanceId'] == instance
                and target['State']['Name'] == 'running' and target['PublicIpAddress'] == launch['PublicIp']
                and target['PrivateIpAddress'] == launch['PrivateIp'] and target['SubnetId'] == cfg['subnet']
                and target['KeyName'] == cfg['key_name'] and [s['GroupId'] for s in target['SecurityGroups']] == [sg])
        group, = read(aws(info['region'], 'ec2', 'describe-security-groups', '--group-ids', sg), 10)['SecurityGroups']
        require(group['OwnerId'] == info['account'] and group['GroupId'] == sg
                and group['GroupName'] == info['console_group'])
        for obj, purpose in ((target, 'console'), (group, 'console-sg')):
            require(obj['VpcId'] == info['vpc'] and all(tag in obj['Tags'] for tag in tags(info['name'], purpose)))
        require(sorted(r['FromPort'] for r in group['IpPermissions']) == [22, 8080])
        for rule in group['IpPermissions']:
            require(rule['IpProtocol'] == 'tcp' and rule['ToPort'] == rule['FromPort']
                    and [x['CidrIp'] for x in rule['IpRanges']] == [cfg['group_plan']['source']]
                    and not any(rule.get(k) for k in ('Ipv6Ranges', 'PrefixListIds', 'UserIdGroupPairs')))
        require(_status(stage) == 'installed' and bootstrap_status(stage) == 'completed')
        return origin
    except (NativeError, ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.SubprocessError):
        raise ConsoleProbeError(tr('Could not verify the Console public IP and access rules. Check AWS sign-in, the original instance and its dedicated security group. Do not use a saved address.')) from None


def open_native_ec2(ui, root, info, interactive, on_tunnel_ready):
    """Open only the Console recorded by the current Terraform delivery."""
    from native_terraform_ec2_bootstrap import console_connection
    from native_terraform_lifecycle import _json
    manifest = _json((root / 'bundle.json').read_bytes())
    binding = manifest['bootstrap']
    if manifest['schema_version'] != 3 or binding['source'] != '..' or info['platform'] != 'ec2':
        raise ValueError('Expected a portable EC2 Console')
    if info.get('console_web') == 'public-http':
        try:
            origin = verified_web_origin(root, info)
            verify_console_page(origin, direct=True)
            if interactive:
                # Page assets can take time. Recheck before handing off to the browser.
                if origin != verified_web_origin(root, info):
                    raise ConsoleProbeError(tr('The Console address changed. Do not sign in.'))
                ui.explain(web_warning())
                ui.show(origin + LOGIN_PATH)
                ui.explain(initial_login_hint(root.parent / 'state/console', False))
                try:
                    webbrowser.open(origin + LOGIN_PATH)
                except (OSError, webbrowser.Error):
                    pass
            return 0
        except ConsoleProbeError as error:
            ui.explain(str(error))
            return 1
    with console_connection(root, dict(binding, source=str(root.parent))) as origin:
        return open_native_page(ui, root, origin, interactive, on_tunnel_ready, helm=False)


def open_native_page(ui, root, origin, interactive, on_tunnel_ready, *, helm):
    tunnel = urlsplit(origin).hostname == '127.0.0.1'
    with operation(ui.show, tr('Checking the Console login page and its assets'), stage='console.login_page'):
        verify_console_page(origin, direct=True)
    if tunnel and on_tunnel_ready:
        on_tunnel_ready(origin)
    if interactive:
        login = origin + LOGIN_PATH
        ui.explain(initial_login_hint(root.parent / 'state/console', helm))
        ui.explain(tr('Console login page and assets are reachable. Open {0}.', login))
        try:
            webbrowser.open(login)
        except (OSError, webbrowser.Error):
            pass
        if tunnel:
            ui.explain(tr('Press Enter or Ctrl+C to close the local connection. Console and Kafka keep running.'))
            try:
                ui.read('')
            except (KeyboardInterrupt, EOFError):
                pass
    return 0


def open_console(ui, directory, override=None, *, interactive=True, diagnostics=None, on_tunnel_ready=None,
                 acceptance=None, repair_eks_access=False):
    from deployment_preparation import PLAN_FILE, PreparationError
    from final_deployment import pick, saved_execution_choice, show_cleanup_hint
    from identity_recovery import selected_revision

    directory = records_directory(directory.resolve())
    if not override and (bundle_root(directory) / 'terraform' / '.wizard-delivery').exists():
        from configuration_checkpoint import locked
        from native_terraform_delivery import load
        from native_terraform_lifecycle import NativeError
        root = bundle_root(directory) / 'terraform'
        try:
            with locked(root.parent), locked(root):
                info = load(root)
                if info.get('eks_forward'):
                    from native_eks_forward import connection, ForwardError
                    try:
                        with connection(root, info, browser=True) as origin:
                            return open_native_page(ui, root, origin, interactive, on_tunnel_ready, helm=True)
                    except ForwardError as error:
                        ui.explain(error.message)
                        return 1
                if info.get('initialization') == 'cloud-init-v1':
                    return open_native_ec2(ui, root, info, interactive, on_tunnel_ready)
        except (NativeError, ValueError, OSError, KeyError, TypeError, ConsoleProbeError):
            ui.explain(tr('Could not verify the recorded Console or its login page. Check the original Terraform status, launch record and network access. No deployment was started.'))
            return 1
    try:
        directory = selected_revision(directory) or directory
    except PreparationError as error:
        raise SetupError(str(error)) from None
    review = read_object(directory / 'review.json')
    if not review.get('name'):
        raise SetupError(tr('Open the original wizard output folder containing review.json and cluster-request.json.'))
    if override:
        mode, origin = 'url', https_origin(override)
    else:
        try:
            mode, origin = access_target(directory, review)
        except (SetupError, ValueError) as error:
            reason = str(error) if isinstance(error, SetupError) else tr('The saved Console URL is not usable. Ask the Console operator for the HTTPS address and add --console-url to the browser check command.')
            if diagnostics is None:
                ui.explain(reason)
                ui.show(open_command(directory))
            else:
                diagnostics.append(reason)
            return 1
    if mode == 'api':
        ui.explain(tr('OpenAPI only. Web UI access was skipped.'))
        return 0
    if mode == 'unknown':
        reason = tr('Console has no saved browser address. Resume deployment and choose a Console access method.')
        if diagnostics is None:
            from final_deployment import resume_command
            ui.explain(reason)
            ui.show(resume_command(directory))
        else:
            diagnostics.append(reason)
        return 1
    cluster_id, _ = accepted_cluster(directory, review['name'])
    request = read_object(section_directory(directory, 'cluster') / 'cluster-request.json')
    plan = read_object(directory / 'deployment-preparation' / PLAN_FILE)
    choice = saved_execution_choice(directory, review, request, plan)
    delegated = choice.get('mode') in ('local', 'existing_roles')
    repair_allowed = (mode == 'local' and review.get('consoleMode') == 'new' and review.get('consoleDeploy') == 'K8S'
                      and ((delegated and choice.get('allowEksConsoleRecovery') is True) or repair_eks_access))
    try:
        with ExitStack() as session:
            return check_console_access(ui, directory, review, mode, origin, cluster_id, session, interactive, pick,
                                        diagnostics, on_tunnel_ready, acceptance, repair_allowed,
                                        auto_check=not override and (acceptance is not None or delegated or repair_eks_access))
    finally:
        if interactive:
            show_cleanup_hint(ui, directory, review, cluster_id=cluster_id)


def check_console_access(ui, directory, review, mode, origin, cluster_id, session, interactive, pick,
                         diagnostics=None, on_tunnel_ready=None, acceptance=None, repair_allowed=False, *,
                         auto_check=False):
    from deployment_preparation import EKSPreparationCheckError, PreparationError

    local_address = None
    repair_authorized = repair_allowed
    while True:
        try:
            if mode in LOCAL_MODES and local_address is None:
                with operation(ui.show, tr('Opening the local Console connection'), stage='console.connect'):
                    if mode == 'public-ssh':
                        from console import public_console_tunnel
                        local_address = session.enter_context(
                            browser_gateway(lambda: public_console_tunnel(directory), range_size=64 * 1024))
                    else:
                        allow_attempt = repair_allowed
                        repair_allowed = False
                        local_address = connect_eks_console(ui, directory, review, session, repair_allowed=allow_attempt)
            address = local_address if mode in LOCAL_MODES else origin
            with operation(ui.show, tr('Checking the Console login page and its assets'), stage='console.login_page'):
                verify_console_page(address, direct=mode == 'public-http')
            if acceptance is not None:
                acceptance.page_ready = True
            list_error = None
            if auto_check and cluster_id:
                try:
                    with operation(ui.show, tr('Checking the Kafka cluster in the Console instance list'), stage='console.kafka_listing'):
                        verify_console_instance(directory, address, review['name'], cluster_id, direct=mode == 'public-http')
                except ConsoleProbeError as error:
                    list_error = str(error)
                if acceptance is not None:
                    acceptance.instance_list_ready = list_error is None
                    if list_error:
                        acceptance.notes.append(list_error)
            if on_tunnel_ready and mode in LOCAL_MODES:
                on_tunnel_ready(address)
                ui.section(tr('Temporary Console connection'))
                if mode == 'local':
                    ui.explain(tr('This terminal forwards the local address to Console through EKS.'))
                elif mode == 'public-ssh':
                    ui.explain(tr('This terminal forwards the local address to Console over SSH.'))
                ui.explain(tr('Press Enter or Ctrl+C to close the local connection. Console and Kafka keep running.'))
                try:
                    ui.read('')
                except (KeyboardInterrupt, EOFError):
                    pass
                return int(list_error is not None)
            if not interactive:
                return int(list_error is not None)
            login = address + LOGIN_PATH
            ui.explain(tr('Console login page and assets are reachable. Open {0}.', login))
            try:
                webbrowser.open(login)
            except (OSError, webbrowser.Error):
                pass
            if auto_check:
                if cluster_id:
                    ui.explain(list_error or tr('Console lists the Kafka cluster from this deployment.'))
                if mode in LOCAL_MODES:
                    ui.explain(tr('Press Enter or Ctrl+C to close the local connection. Console and Kafka keep running.'))
                    try:
                        ui.read('')
                    except (KeyboardInterrupt, EOFError):
                        pass
                return int(list_error is not None)
            if mode in LOCAL_MODES:
                ui.explain(tr('Keep this terminal open while using Console. Press Ctrl+C to close this connection.'))
                ui.show(open_command(directory))
            if review.get('consoleMode') == 'new':
                ui.explain(initial_login_hint(section_directory(directory, 'console'), review.get('consoleDeploy') == 'K8S'))
            else:
                ui.explain(tr('Sign in in your browser. If Console asks you to change the initial password, complete that step there.'))
            options = [('leave', tr('Continue without signing in')), ('retry', tr('Reconnect and check the login page again'))]
            if cluster_id:
                ui.explain(tr('Look for Kafka cluster {0} ({1}) after signing in.', review['name'], cluster_id))
                options.insert(1, ('seen', tr('I can see this Kafka cluster in Console')))
            action = pick(ui, tr('Check Console in your browser'), options)
            if action == 'seen':
                try:
                    write_private(directory / RESULT_FILE, {'clusterId': cluster_id, 'origin': origin})
                except OSError:
                    ui.explain(tr('The wizard could not save {0}. Make the original deployment folder writable to this computer, then run the browser check and confirm the Kafka cluster again.', RESULT_FILE))
                    ui.show(open_command(directory))
                    return 1
                ui.explain(tr('Browser check confirmed for Kafka cluster {0}.', cluster_id))
            if action != 'retry':
                if mode in LOCAL_MODES:
                    ui.explain(tr('Press Enter to close this connection. Use the same command next time.'))
                    ui.read('> ')
                return 0
            if mode in LOCAL_MODES:
                session.close()
                local_address = None
        except Back:
            return 0
        except (ConsoleProbeError, OSError, PreparationError) as error:
            if mode in LOCAL_MODES:
                session.close()
                local_address = None
            if isinstance(error, ConsoleProbeError):
                cause = str(error)
                action = error.recovery or tr('Reconnect and check the login page again')
            elif mode == 'local':
                category = error.category if isinstance(error, PreparationError) else None
                if category == 'kube_network':
                    cause = tr('This computer could not reach the EKS API to connect to Console.')
                    action = tr('Restore access to the EKS API from this computer, then reopen Console from this deployment folder.')
                    if (isinstance(error, EKSPreparationCheckError) and error.diagnostic.get('publicRestricted')
                            and not repair_authorized):
                        action = tr('Use an allowed network. If you manage this EKS cluster, rerun the Console command with --repair-eks-access to allow this computer’s public IPv4 address.')
                elif category == 'kube_access':
                    cause = tr('EKS denied permission to forward a port to Console.')
                    action = tr('Ask the EKS administrator to verify permission to forward ports in the Console namespace, then reopen Console.')
                elif category == 'aws_credentials':
                    cause = tr('The AWS CLI could not authenticate the current identity.')
                    action = tr('Renew the AWS CLI session for this deployment, then reopen Console.')
                elif category == 'aws_access':
                    cause = tr('AWS denied access to the target EKS cluster configuration.')
                    action = tr('Check that the AWS identity has eks:DescribeCluster on the target cluster, then reopen Console.')
                elif category == 'kube_login':
                    cause = tr('Kubernetes could not authenticate the AWS identity for this connection.')
                    action = tr('Ask the EKS administrator to check this AWS identity’s cluster access, then reopen Console.')
                else:
                    cause = tr('Could not establish the temporary connection through EKS.')
                    action = tr('This computer could not open the temporary connection to Console through EKS. Check that AWS CLI and kubectl are available in this terminal.')
            elif mode == 'public-ssh':
                cause = tr('Could not establish the Console SSH tunnel.')
                action = str(error) if isinstance(error, PreparationError) else tr('Check that OpenSSH is available and run the command again from the approved source IPv4 address.')
            else:
                cause = tr('Could not connect to the saved Console address.')
                action = tr('This computer could not open the saved Console address. Ask the operator to verify that the address is reachable from this network.')
            if diagnostics is not None:
                diagnostics.extend((cause, action))
                return 1
            ui.show_error(tr('The Console browser check stopped before saving a result.'),
                          SetupError(cause), recovery=(action,), expand=interactive)
            show_access_help(ui, directory, review, mode)
            if not interactive:
                return 1
            options = [
                    ('leave', tr('Finish the browser check later')),
                    ('retry', tr('Reconnect and check the login page again')),
                    ('url', tr('Use an existing HTTPS address')),
            ]
            try:
                action = pick(ui, tr('How do you want to continue?'), options)
            except Back:
                return 1
            if action == 'leave':
                return 1
            if action == 'url':
                while True:
                    try:
                        origin = https_origin(ui.prompt(tr('Console HTTPS address, for example https://console.example.com')))
                    except SetupError as error:
                        ui.explain(str(error))
                    except Back:
                        return 1
                    else:
                        mode = 'url'
                        auto_check = False
                        break
