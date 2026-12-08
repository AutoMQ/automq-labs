"""Diagnose the saved EKS connection and manage a temporary uninstall route."""

from dataclasses import asdict
from functools import partial
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
from uuid import uuid4

from yaml import safe_load, YAMLError

from core import SetupError
from deployment_preparation import (AWS_CHECK_TIMEOUTS, CHECK_PROCESS_TIMEOUT, KUBECTL_CHECK_TIMEOUT, PreparationError,
                                    _alternate_endpoint_env, aws, kube_check_category, run)
from eks_endpoint_access import (EndpointAccessProposal, EndpointUpdateUnknown, apply_endpoint_access,
                                 endpoint_cidr_present, propose_endpoint_access, read_endpoint_update,
                                 revoke_endpoint_access)
from i18n import tr
from progress import operation


RECORD = '.cleanup-eks-access.json'
PROXY_KEYS = {f'{prefix}_proxy' for prefix in ('all', 'http', 'https')}


def saved_connection(config, arn):
    try:
        data = safe_load(config.read_text())
        context = next(row['context'] for row in data['contexts'] if row['name'] == arn)
        endpoint = next(row['cluster']['server'] for row in data['clusters'] if row['name'] == context['cluster'])
        user = next(row['user'] for row in data['users'] if row['name'] == context['user'])
        profile = next((item['value'] for item in user.get('exec', {}).get('env', []) if item['name'] == 'AWS_PROFILE'), '')
        if profile and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.+=,@/-]*', profile):
            raise ValueError()
    except (OSError, YAMLError, KeyError, TypeError, ValueError, StopIteration, AttributeError) as error:
        raise SetupError(tr('The saved kubeconfig does not contain the reviewed EKS context. Restore the kubeconfig from this deployment and retry.')) from error
    return endpoint, profile


def _probe(command, env):
    raw = run(command, timeout=CHECK_PROCESS_TIMEOUT, env=env)
    try:
        version = json.loads(raw)
        if isinstance(version.get('gitVersion'), str):
            return
    except (ValueError, AttributeError):
        pass
    raise PreparationError('The Kubernetes version response was unreadable.', category='kube_error')


class CleanupEKS:
    def __init__(self, ui, directory, review, config, preview):
        self.ui, self.preview = ui, preview
        self.path = directory / RECORD
        self.arn = review.get('consoleEksArn', '')
        match = re.fullmatch(r'arn:aws:eks:([a-z0-9-]+):(\d{12}):cluster/([A-Za-z0-9_-]+)', self.arn)
        if not match or match.groups()[:2] != (review.get('region'), review.get('account')):
            raise SetupError(tr('The EKS ARN in this deployment does not match its saved AWS account and Region.'))
        self.region, self.account, self.name = match.groups()
        self.plan = {'region': self.region, 'account': self.account,
                     'roles': [{'binding': {'cluster': {'name': self.name, 'arn': self.arn}}}]}
        self.endpoint, self.profile = saved_connection(config, self.arn)
        self.env = os.environ.copy()
        if self.profile:
            self.env['AWS_PROFILE'] = self.profile
        self.direct = {key: value for key, value in self.env.items() if key.lower() not in PROXY_KEYS}
        self.call = partial(aws, env=self.env)
        self.probe = ['kubectl', '--kubeconfig', str(config), '--context', self.arn,
                      KUBECTL_CHECK_TIMEOUT, 'get', '--raw=/version']
        self.record = None

    def _save(self, **changes):
        record = {**(self.record or {}), **changes}
        with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, prefix='.cleanup-eks-', delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
        self.record = record

    def _forget(self):
        self.path.unlink(missing_ok=True)
        self.record = None

    def _load(self):
        if not self.path.is_file():
            return
        try:
            record = json.loads(self.path.read_text())
            proposal = EndpointAccessProposal(**record['proposal'])
            cidr = ipaddress.IPv4Network(proposal.cidr)
            if (proposal.cluster_arn != self.arn or proposal.cluster_name != self.name or proposal.region != self.region
                    or cidr.prefixlen != 32 or not cidr.network_address.is_global
                    or proposal.cidr in proposal.previous_cidrs or not proposal.previous_cidrs
                    or record.get('phase') not in ('adding', 'added', 'removing')
                    or (record.get('update_id') and not re.fullmatch(r'[a-zA-Z0-9-]+', record['update_id']))):
                raise ValueError()
            self.record = record
        except (OSError, ValueError, KeyError, TypeError):
            raise SetupError(tr('The saved temporary EKS access record is unreadable. Check the target cluster’s public access rules before retrying.')) from None

    def prepare(self):
        self._load()
        if self.record:
            if self.preview:
                self.ui.explain(tr('This deployment has a pending temporary EKS access record at {0}. A regular uninstall can reconcile it. The preview leaves it in place.', self.path))
            else:
                try:
                    self.call(self.region, 'sts', 'get-caller-identity', *AWS_CHECK_TIMEOUTS,
                              timeout=CHECK_PROCESS_TIMEOUT)
                except PreparationError as error:
                    if error.category in {'aws_network', 'aws_error'} and self.direct != self.env:
                        self.call = partial(aws, env=self.direct)
                if self.record['phase'] != 'added':
                    try:
                        self.revoke()
                    except PreparationError as error:
                        raise self.failure(error.category) from None
        failure = None
        for env in (self.env, _alternate_endpoint_env(self.endpoint, self.env),
                    self.direct if self.direct != self.env else None):
            if env is None:
                continue
            try:
                _probe(self.probe, env)
            except PreparationError as error:
                failure = error.category or kube_check_category(error)
                if failure not in {'kube_network', 'aws_credentials'}:
                    break
            else:
                return env
        proposal = None
        if failure == 'kube_network':
            try:
                proposal = propose_endpoint_access(self.plan, self.name, call=self.call)
            except PreparationError as error:
                # A proxy can also block access to AWS STS and EKS management APIs.
                if error.category in {'aws_network', 'aws_error'} and self.direct != self.env:
                    self.call = partial(aws, env=self.direct)
                    try:
                        proposal = propose_endpoint_access(self.plan, self.name, call=self.call)
                    except PreparationError as retry:
                        failure = retry.category or failure
                else:
                    failure = error.category or failure
        if self.record is not None and not self.preview:
            raise self.failure(failure)
        if proposal is None or self.preview:
            raise self.failure(failure, proposal)
        self.ui.explain(self.failure(failure, proposal).message)
        self.ui.confirm(
            tr('Temporarily allow {0} to reach the public Kubernetes API for {1}? The wizard will keep existing entries and remove this one after the attempt.', proposal.cidr, self.name),
            accept=tr('Temporarily allow this IP and continue to the uninstall review'),
        )
        self._save(proposal=asdict(proposal), phase='adding', update_id=None)
        try:
            with operation(self.ui.show, tr('Applying temporary EKS public access'), stage='eks.temporary_cleanup_access'):
                added = apply_endpoint_access(self.plan, proposal, call=self.call,
                                              on_submitted=lambda update: self._save(update_id=update))
        except PreparationError as error:
            if not isinstance(error, EndpointUpdateUnknown) and not self.record.get('update_id'):
                self._forget()
            raise self.failure(error.category) from None
        if added:
            self._save(phase='added')
        else:
            self._forget()  # The current rule was added by another operator.
        try:
            _probe(self.probe, self.direct)
        except PreparationError as error:
            raise self.failure(error.category or kube_check_category(error)) from None
        return self.direct

    def revoke(self):
        if self.record is None or self.preview:
            return
        proposal = EndpointAccessProposal(**self.record['proposal'])
        phase, update_id = self.record['phase'], self.record.get('update_id')
        if phase == 'adding' and not update_id and not endpoint_cidr_present(self.plan, proposal, self.call):
            self._forget()
            return
        if phase in ('adding', 'removing'):
            status = (read_endpoint_update(self.region, self.name, update_id, self.call) if update_id else None)
            if phase == 'adding' and status in ('Failed', 'Cancelled'):
                self._forget()
                return
            if phase == 'adding' and status != 'Successful' or phase == 'removing' and status not in ('Successful', 'Failed', 'Cancelled'):
                raise EndpointUpdateUnknown(update_id)
        token = str(uuid4())
        revoke_endpoint_access(self.plan, proposal, token, call=self.call,
                               on_submitted=lambda update: self._save(phase='removing', update_id=update))
        self._forget()
        self.ui.explain(tr('Removed temporary EKS public access for {0}.', proposal.cidr))

    def failure(self, category, proposal=None):
        actions = {
            'aws_credentials': tr('Refresh the AWS CLI session used by the saved kubeconfig, then retry.'),
            'aws_access': tr('Ask the AWS administrator to verify read access to the reviewed EKS cluster and permission to update its endpoint if temporary access is needed.'),
            'aws_account': tr('Use an AWS identity in the account recorded for this deployment.'),
            'kube_login': tr('Kubernetes could not authenticate this AWS identity. Check the AWS session and the cluster’s access entries.'),
            'kube_access': tr('Kubernetes denied the request. Ask the EKS administrator to check access to this cluster and the Console namespace.'),
            'missing_aws': tr('Install AWS CLI on this machine and check aws --version.'),
            'missing_kubectl': tr('Install kubectl on this machine and check kubectl version --client.'),
            'endpoint_unknown': tr('Check EKS update history for this cluster before retrying an endpoint change.'),
            'endpoint_busy': tr('Wait for the current EKS update to finish, then retry.'),
            'endpoint_changed': tr('The public IP or EKS endpoint settings changed. Retry to see the current access rule before approving it.'),
            'endpoint_egress': tr('AWS could not verify this machine’s public IPv4 address. The wizard needs a verified address to propose a single-IP rule.'),
            'endpoint_failed': tr('EKS did not complete the approved access change. Check the update in the EKS cluster’s update history before retrying.'),
        }
        if proposal:
            reason = tr('This machine’s public address {0} is outside the allowed sources for EKS cluster {1}.', proposal.cidr, self.name)
            action = tr('Use a network that can reach the cluster or rerun without --preview to review temporary access to this single IP.')
        else:
            reason = tr('Could not verify access to the Kubernetes API for EKS cluster {0}.', self.name)
            action = actions.get(category, tr('Check VPN or proxy access to this EKS endpoint, then rerun the command below.'))
        flags = ['--profile', self.profile] if self.profile else []
        details = (shlex.join(self.probe),
                   shlex.join(['aws', 'sts', 'get-caller-identity', '--region', self.region, *flags]))
        return SetupError(reason, recovery=(action,), details=details)
