"""Preview and apply an operator-confirmed single-source EKS public endpoint change."""

from dataclasses import dataclass
from http.client import HTTPSConnection, HTTPException
import ipaddress
import json
import re
import time
import uuid

from deployment_preparation import (
    AWS_CHECK_TIMEOUTS, CHECK_PROCESS_TIMEOUT, PreparationError, aws, restricted_public_endpoint,
    verify_preparation_account,
)


@dataclass(frozen=True)
class EndpointAccessProposal:
    cluster_name: str
    cluster_arn: str
    region: str
    cidr: str
    previous_cidrs: tuple
    private_access: bool
    request_token: str


class EndpointUpdateUnknown(PreparationError):
    def __init__(self, update_id=None):
        self.update_id = update_id
        message = (f'EKS update {update_id} has not been verified.' if update_id else
                   'AWS did not confirm whether it accepted the EKS update.')
        super().__init__(message + ' Check the cluster update history before requesting another change.',
                         category='endpoint_unknown')


def current_public_ipv4():
    # HTTPSConnection goes directly to the fixed AWS host, never follows redirects,
    # and verifies its certificate. Bind an IPv4 source for the /32 preview.
    conn = HTTPSConnection('checkip.amazonaws.com', timeout=6, source_address=('0.0.0.0', 0))
    try:
        conn.request('GET', '/')
        reply = conn.getresponse()
        if reply.status != 200:
            raise ValueError
        content = reply.read(64)
        if len(content) >= 64:
            raise ValueError
        address = ipaddress.IPv4Address(content.decode('ascii').strip())
        if not address.is_global or address.is_multicast:
            raise ValueError
    except (OSError, ValueError, HTTPException):
        raise PreparationError('AWS could not confirm the direct public IPv4 address of this machine.',
                               category='endpoint_egress') from None
    finally:
        conn.close()
    return address


def _read_access(plan, name, call=None):
    call = call or aws
    region = plan['region']
    targets = {binding['cluster']['arn'] for role in plan['roles'] if (binding := role.get('binding'))
               and binding['cluster']['name'] == name}
    if len(targets) != 1:
        raise PreparationError('This EKS target does not match a unique cluster in the preparation plan.')
    arn, = targets
    parts = arn.split(':', 5)
    if len(parts) != 6 or parts[2:] != ['eks', region, plan['account'], 'cluster/' + name]:
        raise PreparationError('The EKS target account, Region and cluster must match the preparation plan.')
    result = call(region, 'eks', 'describe-cluster', '--name', name, *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT)
    cluster = result.get('cluster') if isinstance(result, dict) else None
    if not isinstance(cluster, dict) or cluster.get('arn') != arn:
        raise PreparationError('AWS returned a different EKS target from the preparation plan.')
    if cluster.get('status') != 'ACTIVE':
        raise PreparationError('The cluster is not ACTIVE. Wait for the current EKS operation to finish and retry.',
                               category='endpoint_busy')
    return arn, cluster.get('resourcesVpcConfig') or {}


def _verify_account(plan, call):
    if call is None:
        verify_preparation_account(plan)
    elif call(plan['region'], 'sts', 'get-caller-identity', *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT).get('Account') != plan['account']:
        raise PreparationError('The AWS CLI identity belongs to a different deployment account.', category='aws_account')


def propose_endpoint_access(plan, cluster_name, *, call=None):
    _verify_account(plan, call)
    arn, access = _read_access(plan, cluster_name, call)
    if not restricted_public_endpoint(access) or not isinstance(access.get('endpointPrivateAccess'), bool):
        return None
    address = current_public_ipv4()
    cidrs = tuple(access['publicAccessCidrs'])
    if any(address in ipaddress.ip_network(cidr) for cidr in cidrs):
        return None
    return EndpointAccessProposal(cluster_name, arn, plan['region'], f'{address}/32', cidrs,
                                  access['endpointPrivateAccess'], str(uuid.uuid4()))


def apply_endpoint_access(plan, proposal, on_progress=None, *, call=None, on_submitted=None):
    """Apply only the reviewed delta. Never repeat a write while its outcome is unknown."""
    _verify_account(plan, call)
    if proposal.cidr != f'{current_public_ipv4()}/32':
        raise PreparationError('The direct public IPv4 address changed. Preview the new address before approving it.',
                               category='endpoint_changed')
    arn, access = _read_access(plan, proposal.cluster_name, call)
    if (proposal.region != plan['region'] or proposal.cluster_arn != arn or not restricted_public_endpoint(access)
            or access.get('endpointPrivateAccess') is not proposal.private_access):
        raise PreparationError('The target or endpoint settings changed. Open a fresh preview before continuing.',
                               category='endpoint_changed')
    current = access['publicAccessCidrs']
    if set(current) == {*proposal.previous_cidrs, proposal.cidr}:
        return False
    if set(current) != set(proposal.previous_cidrs):
        raise PreparationError('The allowed source ranges changed. Open a fresh preview before continuing.',
                               category='endpoint_changed')
    # EKS replaces publicAccessCidrs. Include every current entry but omit the
    # public/private flags, so this request cannot toggle either endpoint.
    desired = [*current, proposal.cidr]
    _update_endpoint_access(plan, proposal, desired, proposal.request_token, on_progress, call, on_submitted)
    return True


def revoke_endpoint_access(plan, proposal, request_token, *, call, on_submitted):
    """Remove only the temporary source after validating the recorded cluster."""
    _verify_account(plan, call)
    arn, access = _read_access(plan, proposal.cluster_name, call)
    if arn != proposal.cluster_arn or not access.get('endpointPublicAccess'):
        raise PreparationError('The target or endpoint settings changed.', category='endpoint_changed')
    current = access.get('publicAccessCidrs') or []
    if proposal.cidr not in current:
        return
    desired = [cidr for cidr in current if cidr != proposal.cidr]
    if not desired:
        raise PreparationError('Removing the last allowed source could open the public endpoint.', category='endpoint_changed')
    _update_endpoint_access(plan, proposal, desired, request_token, None, call, on_submitted, removing=True)


def endpoint_cidr_present(plan, proposal, call):
    _verify_account(plan, call)
    _, access = _read_access(plan, proposal.cluster_name, call)
    return proposal.cidr in (access.get('publicAccessCidrs') or [])


def read_endpoint_update(region, cluster, update_id, call):
    try:
        result = call(region, 'eks', 'describe-update', '--name', cluster, '--update-id', update_id,
                      *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT)
        record = result.get('update') if isinstance(result, dict) else None
        if isinstance(record, dict) and record.get('id') == update_id:
            return record.get('status')
    except PreparationError:
        pass
    raise EndpointUpdateUnknown(update_id)


def _update_endpoint_access(plan, proposal, desired, token, on_progress, call, on_submitted, *, removing=False):
    call = call or aws
    try:
        response = call(plan['region'], 'eks', 'update-cluster-config', '--name', proposal.cluster_name,
                        '--client-request-token', token, '--resources-vpc-config',
                        json.dumps({'publicAccessCidrs': desired}), *AWS_CHECK_TIMEOUTS, timeout=CHECK_PROCESS_TIMEOUT)
    except PreparationError as error:
        if error.category in {'aws_access', 'aws_credentials', 'missing_aws'}:
            raise
        raise EndpointUpdateUnknown() from None
    update = response.get('update') if isinstance(response, dict) else None
    update_id = update.get('id') if isinstance(update, dict) else None
    if not isinstance(update_id, str) or not re.fullmatch(r'[A-Za-z0-9-]+', update_id):
        raise EndpointUpdateUnknown()
    if on_submitted:
        on_submitted(update_id)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if on_progress:
            on_progress(update_id)
        status = read_endpoint_update(plan['region'], proposal.cluster_name, update_id, call)
        if status == 'Successful':
            # DescribeCluster may still show UPDATING or the old configuration.
            # Let it converge before the preparation runner checks for ACTIVE.
            while time.monotonic() < deadline:
                try:
                    _, final = _read_access(plan, proposal.cluster_name, call)
                except PreparationError as error:
                    if error.category != 'endpoint_busy':
                        raise EndpointUpdateUnknown(update_id) from None
                else:
                    current = final.get('publicAccessCidrs') or []
                    if (final.get('endpointPublicAccess') is True and
                            set(desired).issubset(current) and
                            (proposal.cidr not in current if removing else
                             final.get('endpointPrivateAccess') is proposal.private_access)):
                        return
                time.sleep(5)
            break
        if status in ('Failed', 'Cancelled'):
            raise PreparationError(f'EKS update {update_id} ended with status {status}.', category='endpoint_failed')
        if status != 'InProgress':
            break
        time.sleep(5)
    raise EndpointUpdateUnknown(update_id)
