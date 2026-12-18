"""Exercise the generated administrator handoff from a separate terminal."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from core import export_preparation, policies, received_script_command
from deployment_operation import LOCK_FD_ENV, held_descriptor, operation_lock
from deployment_preparation import (
    DNS_CHECK_PREFIX, EKS_CHECK_PREFIX, PreparationError, _alternate_endpoint_env, bind_service_account, eks_probe_command,
    load_policy_files, pod_identity_conflicts, prepare_identity_provider, verify_managed_scheduling,
)
from eks import trust, workload_role_name
from i18n import use_language
from policy_review import role_review
from test_complete import cluster
from test_setup import fixture


FAKE_AWS = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

service, op, *args = sys.argv[1:]
path = Path(os.environ['PREPARATION_TEST_STATE'])
state = json.loads(path.read_text())
account = '123456789012'
region = 'us-east-1'
cluster_arn = f'arn:aws:eks:{region}:{account}:cluster/test-eks'
role_prefix = f'arn:aws:iam::{account}:role/'
policy_prefix = f'arn:aws:iam::{account}:policy/'

def arg(name):
    return args[args.index(name) + 1]

def error(code):
    print(f'An error occurred ({code}) when calling {op}', file=sys.stderr)
    sys.exit(1)

def lookup(store, key, code):
    if key not in state[store]:
        error(code)
    return state[store][key]

with path.with_suffix('.log').open('a') as log:
    log.write(op + '\\n')

if op == 'get-caller-identity':
    print(account if arg('--output') == 'text' else json.dumps({'Account': account}))
    sys.exit(0)
elif op == 'get-hosted-zone':
    if os.environ.get('PREPARATION_TEST_DNS_ERROR'):
        error(os.environ['PREPARATION_TEST_DNS_ERROR'])
    result = {'HostedZone': {'Id': '/hostedzone/' + arg('--id'), 'Config': {'PrivateZone': True}},
              'VPCs': [{'VPCId': 'vpc-123', 'VPCRegion': os.environ.get('PREPARATION_TEST_DNS_REGION', region)}]}
elif op == 'describe-cluster':
    name = arg('--name')
    arn = cluster_arn.removesuffix('test-eks') + name
    result = {'cluster': {'arn': arn, 'status': 'ACTIVE', 'endpoint': 'https://' + name + '.example.test',
                          'resourcesVpcConfig': state.get('endpointAccess', {'endpointPublicAccess': False, 'endpointPrivateAccess': True})}}
elif op == 'update-cluster-config':
    state['endpointAccess'].update(json.loads(arg('--resources-vpc-config')))
    result = {'update': {'id': 'test-update'}}
elif op == 'describe-update':
    result = {'update': {'id': 'test-update', 'status': 'Successful'}}
elif op == 'describe-addon':
    result = {'addon': {'status': 'ACTIVE'}}
elif op == 'create-role':
    name = arg('--role-name')
    state['roles'][name] = {'Arn': role_prefix + name,
                            'AssumeRolePolicyDocument': json.loads(arg('--assume-role-policy-document')),
                            'Tags': json.loads(arg('--tags'))}
    result = {'Role': state['roles'][name]}
elif op == 'get-role':
    result = {'Role': lookup('roles', arg('--role-name'), 'NoSuchEntity')}
elif op == 'get-instance-profile':
    result = {'InstanceProfile': lookup('profiles', arg('--instance-profile-name'), 'NoSuchEntity')}
elif op == 'create-instance-profile':
    name = arg('--instance-profile-name')
    profile = {'Arn': f'arn:aws:iam::{account}:instance-profile/{name}',
               'Tags': json.loads(arg('--tags')), 'Roles': []}
    state['profiles'][name] = profile
    result = {'InstanceProfile': profile}
elif op == 'add-role-to-instance-profile':
    if os.environ.get('PREPARATION_TEST_DENY_PROFILE'):
        error('AccessDenied')
    name = arg('--instance-profile-name')
    state['profiles'][name]['Roles'].append(state['roles'][arg('--role-name')])
    result = {}
elif op == 'create-policy':
    arn = policy_prefix + arg('--policy-name')
    state['policies'][arn] = json.loads(arg('--policy-document'))
    result = {'Policy': {'Arn': arn}}
elif op == 'get-policy':
    lookup('policies', arg('--policy-arn'), 'NoSuchEntity')
    result = {'Policy': {'DefaultVersionId': 'v1'}}
elif op == 'get-policy-version':
    result = {'PolicyVersion': {'Document': lookup('policies', arg('--policy-arn'), 'NoSuchEntity')}}
elif op == 'list-attached-role-policies':
    result = {'AttachedPolicies': [{'PolicyArn': arn} for arn in state['attached'].get(arg('--role-name'), [])]}
elif op == 'attach-role-policy':
    name = arg('--role-name')
    if os.environ.get('PREPARATION_TEST_DENY') and name.endswith('-console-role'):
        print('Authorization: Bearer test-token-that-must-not-be-printed', file=sys.stderr)
        error('AccessDenied')
    state['attached'].setdefault(name, []).append(arg('--policy-arn'))
    result = {}
elif op == 'list-pod-identity-associations':
    if os.environ.get('PREPARATION_TEST_ASSOCIATION_DENIED'):
        print('Authorization: Bearer test-token-that-must-not-be-printed', file=sys.stderr)
        error('AccessDeniedException')
    name = arg('--namespace')
    if arg('--output') == 'text':
        print(name if name in state['bindings'] else 'None')
        sys.exit(0)
    summary = {'clusterName': arg('--cluster-name'), 'namespace': name,
               'serviceAccount': arg('--service-account'), 'associationId': name}
    result = {'associations': [summary] if name in state['bindings'] else []}
elif op == 'create-pod-identity-association':
    name = arg('--namespace')
    state['bindings'][name] = arg('--role-arn')
    state.setdefault('serviceAccounts', {})[name] = arg('--service-account')
    path.write_text(json.dumps(state))
    print(name)
    sys.exit(0)
elif op == 'describe-pod-identity-association':
    name = arg('--association-id')
    if arg('--output') == 'text':
        print(state['bindings'][name])
        sys.exit(0)
    result = {'association': {'clusterName': arg('--cluster-name'), 'namespace': name,
                             'serviceAccount': state['serviceAccounts'][name], 'associationId': name,
                             'roleArn': state['bindings'][name]}}
elif op == 'describe-access-entry':
    result = {'accessEntry': lookup('access', arg('--principal-arn'), 'ResourceNotFoundException')}
elif op == 'create-access-entry':
    state['access'][arg('--principal-arn')] = {'type': arg('--type')}
    result = {'accessEntry': state['access'][arg('--principal-arn')]}
elif op == 'list-associated-access-policies':
    result = {'associatedAccessPolicies': state['admin'].get(arg('--principal-arn'), [])}
elif op == 'associate-access-policy':
    policy = {'policyArn': arg('--policy-arn'), 'accessScope': {'type': 'cluster'}}
    state['admin'][arg('--principal-arn')] = [policy]
    result = {'associatedAccessPolicy': policy}
elif op == 'update-kubeconfig':
    Path(arg('--kubeconfig')).write_text('fixture kubeconfig')
    result = {}
elif op == 'wait':
    result = {}
else:
    raise AssertionError(op)
path.write_text(json.dumps(state))
print(json.dumps(result))
"""

FAKE_KUBECTL = """#!/usr/bin/env bash
route=proxy
case ",${NO_PROXY-}," in *,test-eks.example.test,*) route=direct ;; esac
if [ -n "${PREPARATION_NEEDED_ROUTE-}" ] && [ "$PREPARATION_NEEDED_ROUTE" != "$route" ]; then
  printf '%s\\n' 'Unable to connect to the server: EOF' >&2
  exit 1
fi
case "$*" in
  *--raw=/version*)
    printf '%s\\n' get-version >> "${PREPARATION_TEST_STATE%.json}.log"
    if [ -n "${PREPARATION_TEST_KUBE_ERROR-}" ] && [[ "$*" == *"${PREPARATION_TEST_KUBE_TARGET-}"* ]]; then
      printf '%s\\n' "$PREPARATION_TEST_KUBE_ERROR" 'Authorization: Bearer test-token-that-must-not-be-printed' >&2
      exit 1
    fi
    printf '%s\\n' '{"gitVersion":"v1.34.0"}'
    ;;
  *) printf '%s\\n' existing ;;
esac
"""


class PreparationBundle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        tools = root / 'bin'
        tools.mkdir()
        for name, contents in [('aws', FAKE_AWS), ('kubectl', FAKE_KUBECTL)]:
            path = tools / name
            path.write_text(contents)
            path.chmod(0o700)
        self.aws_state = root / 'aws.json'
        self.aws_state.write_text(json.dumps(dict(roles={}, profiles={}, policies={}, attached={}, bindings={}, access={}, admin={})))
        self.env = {**os.environ, 'HTTPS_PROXY': '', 'https_proxy': '',
                    'PATH': str(tools) + os.pathsep + os.environ['PATH'],
                    'PREPARATION_TEST_STATE': str(self.aws_state)}
        state = fixture()
        target = cluster()
        state.update(deploy_type='K8S', eks=target)
        state['workload_bindings'] = {}
        for key, purpose, namespace, service_account in [
            ('cluster_role', 'cluster-role', 'automq', 'broker'),
            ('console_role', 'console-role', 'automq-console', 'automq-console'),
        ]:
            name = workload_role_name(state, purpose)
            state[key] = {'RoleName': name, 'Arn': 'arn:aws:iam::123456789012:role/' + name,
                          'AssumeRolePolicyDocument': trust(state, target, namespace, service_account, 'pod'),
                          'create_on_prepare': True}
            state['workload_bindings'][purpose] = (target, namespace, service_account, 'pod')
        self.state = state
        self.command, self.receipt = export_preparation(root, state)
        self.bundle = self.command.parent

    def run_bundle(self, **env):
        return subprocess.run(['bash', str(self.command)], env={**self.env, **env},
                              text=True, capture_output=True, timeout=30)

    def test_preparation_shares_the_original_deployment_lock(self):
        receipt_path = self.bundle / 'preparation-result.json'
        receipt_path.write_text('previous receipt')
        with operation_lock(self.bundle.parent):
            result = self.run_bundle()
            self.assertEqual(result.returncode, 1)
            self.assertIn('already running in another terminal', result.stderr)
            self.assertFalse(self.aws_state.with_suffix('.log').exists())
            self.assertEqual(receipt_path.read_text(), 'previous receipt')
            fd = held_descriptor(self.bundle.parent)
            result = subprocess.run(['bash', str(self.command)], pass_fds=(fd,),
                                    env={**self.env, LOCK_FD_ENV: str(fd)},
                                    text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(receipt_path.read_text()), self.receipt)

    def test_ec2_preparation_creates_and_retries_role_and_instance_profile_bindings(self):
        from flows import AWSWizard
        from setup import UI

        wizard = AWSWizard(self.bundle.parent / 'ec2', UI(read=lambda _: '', show=lambda _: None))
        wizard.state.update(fixture(), deploy_type='IAAS', console_deploy='IAAS', console_mode='new')
        # This journey starts without roles. Existing ARNs intentionally restore reuse.
        for role in ('cluster_role', 'console_role'):
            wizard.state.pop(role)
        wizard.aws = Mock()
        wizard.cluster_identity()
        wizard.console_identity()
        wizard.aws.read.assert_not_called()
        self.command, receipt = export_preparation(wizard.directory, wizard.state)
        bundle = self.command.parent
        plan = json.loads((bundle / 'preparation-plan.json').read_text())
        self.assertEqual(len(plan['roles']), 2)
        denied = self.run_bundle(PREPARATION_TEST_DENY_PROFILE='1')
        self.assertEqual(denied.returncode, 1, denied.stderr)
        self.assertIn('iam:AddRoleToInstanceProfile', denied.stderr)
        self.assertFalse((bundle / 'preparation-result.json').exists())
        result = self.run_bundle()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((bundle / 'preparation-result.json').read_text()), receipt)
        aws = json.loads(self.aws_state.read_text())
        for role in plan['roles']:
            profile = aws['profiles'][role['instanceProfile']['name']]
            self.assertEqual(profile['Arn'], role['instanceProfile']['arn'])
            self.assertEqual([attached['Arn'] for attached in profile['Roles']], [role['arn']])
            self.assertEqual(aws['attached'][role['name']], [policy['arn'] for policy in role['policies']])
        log = self.aws_state.with_suffix('.log')
        log.unlink()
        retry = self.run_bundle()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        for mutation in ('create-role', 'create-instance-profile', 'add-role-to-instance-profile', 'attach-role-policy'):
            self.assertNotIn(mutation, log.read_text().splitlines())

        profile = next(iter(aws['profiles'].values()))
        profile['Roles'] = [{'Arn': 'arn:aws:iam::123456789012:role/other-workload'}]
        self.aws_state.write_text(json.dumps(aws))
        log.unlink()
        failed = self.run_bundle()
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('contains a different role', failed.stderr)
        self.assertFalse((bundle / 'preparation-result.json').exists())
        self.assertNotIn('add-role-to-instance-profile', log.read_text().splitlines())

    def test_private_zone_check_stops_before_changes_and_recovers_after_association(self):
        from final_deployment import dns_preparation_failure

        plan = json.loads((self.bundle / 'preparation-plan.json').read_text())
        self.assertEqual(plan['privateDns'], {'zoneId': 'ZTEST', 'vpcId': 'vpc-123'})
        log = self.aws_state.with_suffix('.log')
        for overrides, category in (
                ({'PREPARATION_TEST_DNS_REGION': 'us-west-2'}, 'vpc_not_associated'),
                ({'PREPARATION_TEST_DNS_ERROR': 'AccessDenied'}, 'aws_access'),
                ({'PREPARATION_TEST_DNS_ERROR': 'NoSuchHostedZone'}, 'missing_zone')):
            with self.subTest(category=category):
                failure = self.run_bundle(**overrides)
                self.assertEqual(failure.returncode, 1, failure.stderr)
                self.assertIn(DNS_CHECK_PREFIX + category, failure.stderr)
                self.assertFalse((self.bundle / 'preparation-result.json').exists())
                self.assertEqual(log.read_text().splitlines(), ['get-caller-identity', 'get-hosted-zone'])
                log.unlink()
                with use_language('zh-CN'):
                    error = dns_preparation_failure(PreparationError(failure.stderr), plan)
                self.assertIn('ZTEST', str(error))
                self.assertIn('Route 53' if category == 'vpc_not_associated' else 'AWS', error.recovery[0])
        result = self.run_bundle()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.bundle / 'preparation-result.json').read_text()), self.receipt)

    def test_managed_scheduling_checks_taints_and_capacity_in_selected_zone(self):
        plan = json.loads((self.bundle / 'preparation-plan.json').read_text())
        target = plan['accessCluster']
        plan['eksScheduling'] = {
            'nodeGroup': 'broker-group', 'networks': [{'zone': 'us-east-1a', 'subnet': 'subnet-123'}],
            'instanceType': 'm7g.xlarge', 'minimumNodes': 3,
            'schedule': {'tolerations': []},
        }
        group = {'status': 'ACTIVE', 'nodegroupName': 'broker-group', 'clusterName': target['name'],
                 'instanceTypes': ['m7g.xlarge'], 'subnets': ['subnet-123'],
                 'taints': [{'key': 'dedicated', 'value': 'automq', 'effect': 'NO_SCHEDULE'}],
                 'scalingConfig': {'desiredSize': 3, 'maxSize': 3}}
        nodes = []
        for zone in ('us-east-1a', 'us-east-1b', 'us-east-1c'):
            nodes.append({
                'metadata': {'labels': {'topology.kubernetes.io/zone': zone, 'eks.amazonaws.com/nodegroup': 'broker-group',
                                        'node.kubernetes.io/instance-type': 'm7g.xlarge'}},
                'spec': {'taints': [{'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'}]},
                'status': {'conditions': [{'type': 'Ready', 'status': 'True'}]},
            })
        with patch('deployment_preparation.aws', return_value={'nodegroup': group}), patch(
                'deployment_preparation.run', return_value=json.dumps({'items': nodes})) as kubectl:
            with self.assertRaisesRegex(PreparationError, 'dedicated=automq:NoSchedule'):
                verify_managed_scheduling(plan, {})
            kubectl.assert_not_called()
            plan['eksScheduling']['schedule']['tolerations'] = [
                {'key': 'dedicated', 'value': 'automq', 'effect': 'NoSchedule'}]
            with self.assertRaisesRegex(PreparationError, 'us-east-1a: 1 eligible Ready nodes, 3 needed'):
                verify_managed_scheduling(plan, {})
            for zone, subnet in (('us-east-1b', 'subnet-456'), ('us-east-1c', 'subnet-789')):
                plan['eksScheduling']['networks'].append({'zone': zone, 'subnet': subnet})
                group['subnets'].append(subnet)
            verify_managed_scheduling(plan, {})

    def test_read_only_conflicts_for_explicit_fields_and_legacy_target(self):
        manifest = json.loads((self.bundle / 'preparation-plan.json').read_text())
        kafka, console = manifest['roles']
        self.assertEqual((kafka['binding']['namespace'], kafka['binding']['serviceAccount']), ('automq', 'broker'))
        for key in ('namespace', 'serviceAccount'):
            del console['binding'][key]
        other = 'arn:aws:iam::123456789012:role/other-console'
        cloud = json.loads(self.aws_state.read_text())
        cloud.update(bindings={'automq': kafka['arn'], 'automq-console': other},
                     serviceAccounts={'automq': 'broker', 'automq-console': 'automq-console'})
        self.aws_state.write_text(json.dumps(cloud))
        with patch.dict(os.environ, self.env):
            self.assertEqual(pod_identity_conflicts(manifest), [{
                'cluster': 'test-eks', 'namespace': 'automq-console', 'serviceAccount': 'automq-console',
                'expectedRole': console['arn'], 'actualRole': other,
            }])
        self.assertEqual(self.aws_state.with_suffix('.log').read_text().splitlines(),
                         ['list-pod-identity-associations', 'describe-pod-identity-association'] * 2)
        self.assertEqual(json.loads(self.aws_state.read_text()), cloud)

    def test_conflict_lookup_rejects_an_unrelated_or_incomplete_aws_response(self):
        manifest = json.loads((self.bundle / 'preparation-plan.json').read_text())
        summary = {'clusterName': 'test-eks', 'namespace': 'automq', 'serviceAccount': 'broker', 'associationId': 'a-1'}
        for answers in [
            [{}],
            [{'associations': [{**summary, 'namespace': 'other'}]}],
            [{'associations': [summary]}, {'association': {**summary, 'associationId': 'a-2'}}],
            [{'associations': [summary]}, {'association': summary}],
        ]:
            with self.subTest(answers=answers), patch('deployment_preparation.aws', side_effect=answers):
                with self.assertRaisesRegex(PreparationError, 'verifiable Pod Identity association'):
                    pod_identity_conflicts(manifest)

    def test_uses_verified_proxy_or_direct_route_for_every_binding(self):
        for initial, required in [('localhost', 'direct'), ('localhost,test-eks.example.test', 'proxy')]:
            with self.subTest(required=required):
                result = self.run_bundle(HTTPS_PROXY='http://proxy.example.test:8888',
                                         NO_PROXY=initial, no_proxy=initial, PREPARATION_NEEDED_ROUTE=required)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((self.bundle / 'preparation-result.json').read_text()), self.receipt)

    def test_alternate_route_preserves_unrelated_proxy_rules_in_both_spellings(self):
        endpoint = 'https://test-eks.example.test'
        env = {'HTTPS_PROXY': 'http://proxy.example.test', 'NO_PROXY': 'localhost', 'no_proxy': '127.0.0.1'}
        direct = _alternate_endpoint_env(endpoint, env)
        self.assertEqual(direct, {**env, 'NO_PROXY': 'localhost,test-eks.example.test',
                                  'no_proxy': '127.0.0.1,test-eks.example.test'})
        self.assertEqual(_alternate_endpoint_env(endpoint, direct), env)
        for wildcard in ('*', '.example.test', 'example.test'):
            env_with_wildcard = {**env, 'NO_PROXY': 'test-eks.example.test,' + wildcard}
            self.assertIsNone(_alternate_endpoint_env(endpoint, env_with_wildcard))

    def test_unreachable_endpoint_stops_before_changes_and_retry_checks_shared_endpoint_once(self):
        failed = self.run_bundle(PREPARATION_TEST_KUBE_ERROR='Unable to connect to the server: EOF')
        self.assertNotEqual(failed.returncode, 0)
        marker = next(line for line in failed.stderr.splitlines() if line.startswith(EKS_CHECK_PREFIX))
        self.assertEqual(json.loads(marker.removeprefix(EKS_CHECK_PREFIX)), {
            'category': 'kube_network', 'cluster': 'test-eks', 'region': 'us-east-1',
            'publicAccess': False, 'privateAccess': True,
        })
        self.assertIn('stopped before changing IAM or Kubernetes resources in this run', failed.stderr)
        self.assertIn('gitVersion confirms network access', failed.stderr)
        self.assertIn('--context arn:aws:eks:us-east-1:123456789012:cluster/test-eks', failed.stderr)
        self.assertNotIn('test-token-that-must-not-be-printed', failed.stderr)
        self.assertFalse((self.bundle / 'preparation-result.json').exists())
        log = self.aws_state.with_suffix('.log')
        self.assertEqual(log.read_text().splitlines(), ['get-caller-identity', 'get-hosted-zone', 'describe-cluster',
                                                        'update-kubeconfig', 'get-version',
                                                        'list-pod-identity-associations',
                                                        'list-pod-identity-associations'])
        log.unlink()

        result = self.run_bundle()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = log.read_text().splitlines()
        self.assertEqual(calls.count('get-version'), 1)
        self.assertLess(calls.index('get-version'), calls.index('create-role'))

    def test_checks_all_binding_clusters_before_first_change(self):
        path = self.bundle / 'preparation-plan.json'
        plan = json.loads(path.read_text())
        plan['roles'][1]['binding']['cluster'] = {
            'name': 'second-eks', 'arn': 'arn:aws:eks:us-east-1:123456789012:cluster/second-eks',
        }
        path.write_text(json.dumps(plan))
        failed = self.run_bundle(PREPARATION_TEST_KUBE_TARGET='second-eks',
                                 PREPARATION_TEST_KUBE_ERROR='Error from server (Forbidden)')
        self.assertNotEqual(failed.returncode, 0)
        marker = next(line for line in failed.stderr.splitlines() if line.startswith(EKS_CHECK_PREFIX))
        self.assertEqual(json.loads(marker.removeprefix(EKS_CHECK_PREFIX))['category'], 'kube_access')
        self.assertEqual(self.aws_state.with_suffix('.log').read_text().splitlines(), [
            'get-caller-identity', 'get-hosted-zone', 'describe-cluster', 'update-kubeconfig', 'get-version',
            'describe-cluster', 'update-kubeconfig', 'get-version',
            'list-pod-identity-associations', 'list-pod-identity-associations',
        ])

    def test_network_failure_also_reports_conflicting_association_without_applying_changes(self):
        state = json.loads(self.aws_state.read_text())
        state['bindings']['automq-console'] = 'arn:aws:iam::123456789012:role/previous-console'
        state['serviceAccounts'] = {'automq-console': 'automq-console'}
        self.aws_state.write_text(json.dumps(state))
        failed = self.run_bundle(PREPARATION_TEST_KUBE_ERROR='Unable to connect to the server: EOF')
        marker = next(line for line in failed.stderr.splitlines() if line.startswith(EKS_CHECK_PREFIX))
        report = json.loads(marker.removeprefix(EKS_CHECK_PREFIX))
        self.assertEqual(report['category'], 'kube_network')
        self.assertEqual(report['conflicts'], [{
            'cluster': 'test-eks', 'namespace': 'automq-console', 'serviceAccount': 'automq-console',
            'actualRole': state['bindings']['automq-console'], 'expectedRole': self.state['console_role']['Arn'],
        }])
        self.assertEqual(json.loads(self.aws_state.read_text()), state)
        self.assertFalse((self.bundle / 'preparation-result.json').exists())

    def test_unreachable_endpoint_and_unverified_bindings_report_both_failures_before_writes(self):
        before = json.loads(self.aws_state.read_text())
        failed = self.run_bundle(PREPARATION_TEST_KUBE_ERROR='Unable to connect to the server: EOF',
                                 PREPARATION_TEST_ASSOCIATION_DENIED='1')
        self.assertNotEqual(failed.returncode, 0)
        marker = next(line for line in failed.stderr.splitlines() if line.startswith(EKS_CHECK_PREFIX))
        report = json.loads(marker.removeprefix(EKS_CHECK_PREFIX))
        self.assertEqual(report['category'], 'kube_network')
        self.assertEqual(report['podIdentityCheckFailure'], 'aws_access')
        self.assertNotIn('conflicts', report)
        self.assertIn('eks:ListPodIdentityAssociations', failed.stderr)
        self.assertNotIn('test-token-that-must-not-be-printed', failed.stderr)
        self.assertEqual(json.loads(self.aws_state.read_text()), before)
        self.assertFalse((self.bundle / 'preparation-result.json').exists())

    def test_local_menu_recovers_network_and_occupied_identities_through_a_new_matching_receipt(self):
        import ipaddress
        from deployment_preparation import receipt_for
        from core import export
        from eks_console import generate_eks_console
        from final_deployment import finish_deployment
        from setup import UI

        directory = self.bundle.parent / 'customer-plan'
        directory.mkdir()
        target = self.state['eks']
        self.state.update(console_mode='new', console_deploy='K8S', console_eks=target,
                          console_password='local-fixture', api_credentials={'accessKey': 'id', 'secretKey': 'key'},
                          namespace='automq', service_account='broker', lb_subnets=[self.state['subnet']],
                          manual_confirmations={'Kafka IAM role': {}})
        self.state['home'].update(image='local-fixture:8.4.13-aws', config='test-config')
        export(directory, self.state)
        generate_eks_console(directory, self.state)
        command, original_receipt = export_preparation(directory, self.state)
        aws_state = json.loads(self.aws_state.read_text())
        owners = {namespace: 'arn:aws:iam::123456789012:role/' + namespace + '-previous'
                  for namespace in ('automq', 'automq-console')}
        aws_state.update(bindings=owners, serviceAccounts={'automq': 'broker', 'automq-console': 'automq-console'},
                         endpointAccess={'endpointPublicAccess': True, 'endpointPrivateAccess': True,
                                         'publicAccessCidrs': ['192.0.2.8/32']})
        self.aws_state.write_text(json.dumps(aws_state))
        tools = self.aws_state.parent / 'bin'
        (tools / 'kubectl').rename(tools / 'kubectl-fixture')
        (tools / 'kubectl').write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, pathlib, sys\n'
            'state = json.loads(pathlib.Path(os.environ["PREPARATION_TEST_STATE"]).read_text())\n'
            'if "8.8.8.8/32" not in state["endpointAccess"]["publicAccessCidrs"]:\n'
            '    sys.exit("Unable to connect to the server: EOF")\n'
            'os.execvp("kubectl-fixture", ["kubectl-fixture", *sys.argv[1:]])\n')
        (tools / 'kubectl').chmod(0o700)
        answers = iter(['local', 'apply'])
        messages = []

        def choose(_ui, _prompt, options):
            answer = next(answers)
            self.assertIn(answer, dict(options))
            self.assertTrue({'identities', 'endpoint'}.isdisjoint(dict(options)))
            if answer == 'apply':
                self.assertEqual([key for key, _ in options], ['cancel', 'apply'])
                self.assertEqual(json.loads(self.aws_state.read_text()), aws_state)
                preview = '\n'.join(messages)
                for change in ('192.0.2.8/32', '8.8.8.8/32', 'automq/broker', 'automq-console/automq-console',
                               'AmazonEKSClusterAdminPolicy'):
                    self.assertIn(change, preview)
            return answer

        with (patch.dict(os.environ, self.env), patch('final_deployment.pick', side_effect=choose),
              patch('eks_endpoint_access.current_public_ipv4', return_value=ipaddress.IPv4Address('8.8.8.8')),
              patch('final_deployment.install_console', return_value=False) as install):
            finish_deployment(UI(lambda _: self.fail('unexpected manual input'), messages.append), directory)
        self.assertEqual(list(answers), [])
        install.assert_called_once()
        recovered = install.call_args.args[1]
        self.assertNotEqual(recovered, directory)
        original = json.loads((command.parent / 'preparation-plan.json').read_text())
        self.assertEqual(receipt_for(original), original_receipt)
        self.assertFalse((command.parent / 'preparation-result.json').exists())
        prep = recovered / 'deployment-preparation'
        result = json.loads((prep / 'preparation-result.json').read_text())
        self.assertEqual(receipt_for(json.loads((prep / 'preparation-plan.json').read_text())), result)
        final = json.loads(self.aws_state.read_text())
        for namespace, owner in owners.items():
            self.assertEqual(final['bindings'][namespace], owner)
        self.assertEqual(len(final['bindings']), 4)
        revised_review = json.loads((recovered / 'review.json').read_text())
        self.assertNotEqual(revised_review['manualVerification']['status'], 'operator-attested')
        self.assertEqual(revised_review['identityRecovery']['originalManualResources'], ['Kafka IAM role'])
        checks = recovered / 'manual-verification' / 'verify-manual-resources.sh'
        checked = subprocess.run(['bash', str(checks)], env=self.env, text=True, capture_output=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(final['endpointAccess']['publicAccessCidrs'], ['192.0.2.8/32', '8.8.8.8/32'])
        self.assertEqual(self.aws_state.with_suffix('.log').read_text().splitlines().count('update-cluster-config'), 1)

        from identity_recovery import SELECTED_REVISION, selected_revision
        pointer = directory / SELECTED_REVISION
        self.assertEqual(pointer.stat().st_mode & 0o777, 0o600)
        self.assertEqual(selected_revision(directory), recovered)
        before_resume = self.aws_state.with_suffix('.log').read_text()
        with patch('final_deployment.prepare_permissions') as prepare, patch('final_deployment.install_console', return_value=False) as resumed_install:
            finish_deployment(UI(lambda _: self.fail('unexpected manual input'), messages.append), directory)
        prepare.assert_not_called()
        self.assertEqual(resumed_install.call_args.args[1], recovered)
        self.assertEqual(self.aws_state.with_suffix('.log').read_text(), before_resume)
        self.assertTrue(any(str(recovered) in line and 'Resuming' in line for line in messages))
        (prep / 'preparation-result.json').unlink()
        with patch('final_deployment.prepare_permissions', return_value=False) as prepare:
            finish_deployment(UI(lambda _: self.fail('unexpected manual input'), messages.append), directory)
        self.assertTrue(prepare.call_args.kwargs['start_local'])
        self.assertEqual(prepare.call_args.args[1].parent, prep)
        pointer.unlink()
        self.assertIsNone(selected_revision(directory))
        (prep / 'preparation-result.json').write_text(json.dumps(result))
        self.assertEqual(selected_revision(directory), recovered)

    def make_identity_plan(self, *, organized=False):
        from core import export
        from deployment_layout import create_bundle, section_directory
        from eks_console import generate_eks_console
        directory = self.bundle.parent / 'single-conflict'
        if organized:
            directory = create_bundle(directory)
        else:
            directory.mkdir()
        cluster = self.state['eks']
        self.state.update(console_mode='new', console_deploy='K8S', console_eks=cluster,
                          console_password='fixture', api_credentials={'accessKey': 'id', 'secretKey': 'key'},
                          namespace='automq', service_account='broker', lb_subnets=[self.state['subnet']])
        self.state['home'].update(image='local:fixture', config='test-config')
        export(directory, self.state)
        generate_eks_console(section_directory(directory, 'console'), self.state)
        export_preparation(directory, self.state)
        return directory

    def test_structured_identity_revision_publishes_a_sibling_with_its_own_entry_points(self):
        from deployment_files import verify_exported_policies
        from deployment_layout import bundle_root
        from identity_recovery import create_identity_recovery, propose_identity_recovery, remember_selected_revision, selected_revision

        directory = self.make_identity_plan(organized=True)
        conflict = dict(cluster=self.state['eks']['name'], namespace='automq', serviceAccount='broker',
                        expectedRole=self.state['cluster_role']['Arn'],
                        actualRole='arn:aws:iam::123456789012:role/previous-workload')
        proposal = propose_identity_recovery(bundle_root(directory), [conflict])
        revised = create_identity_recovery(proposal)
        remember_selected_revision(proposal)

        self.assertEqual(selected_revision(bundle_root(directory)), revised)
        self.assertEqual(bundle_root(revised).parent, bundle_root(directory).parent)
        self.assertTrue((bundle_root(revised) / 'README.md').is_file())
        self.assertTrue((bundle_root(revised) / 'aws-cli/install-console.sh').is_file())
        self.assertTrue((bundle_root(revised) / 'terraform/main.tf.json').is_file())
        verify_exported_policies(revised)

    def test_single_conflict_preview_names_all_policies_in_the_generated_plan(self):
        from identity_recovery import propose_identity_recovery, create_identity_recovery

        directory = self.make_identity_plan()
        cluster = self.state['eks']
        conflict = dict(cluster=cluster['name'], namespace='automq', serviceAccount='broker',
                        expectedRole=self.state['cluster_role']['Arn'],
                        actualRole='arn:aws:iam::123456789012:role/previous-workload')
        proposal = propose_identity_recovery(directory, [conflict])
        kafka, console = proposal.policy_attachments
        self.assertTrue(kafka.changed_role)
        self.assertFalse(console.changed_role)
        self.assertEqual(console.role_arn, self.state['console_role']['Arn'])
        self.assertEqual(console.access_cluster, cluster['arn'])
        output = create_identity_recovery(proposal)
        plan = json.loads((output / 'deployment-preparation' / 'preparation-plan.json').read_text())
        self.assertEqual([(row.role_arn, row.policies) for row in proposal.policy_attachments],
                         [(role['arn'], tuple(part['arn'] for part in role['policies'])) for role in plan['roles']])

        with use_language('zh-CN'):
            self.assertEqual(create_identity_recovery(proposal), output)
        request_path = directory / 'cluster-request.json'
        request = json.loads(request_path.read_text())
        request['description'] = 'edited while preview is open'
        request_path.write_text(json.dumps(request))
        with self.assertRaisesRegex(PreparationError, 'changed'):
            create_identity_recovery(proposal)

    def identity_creation_receipts(self, directory):
        name, account, region = self.state['name'], self.state['account'], self.state['home']['region']
        reference = f'automq-setup-{account}-{region}-{self.state["vpc"]["VpcId"]}-{name}'
        zone = directory / 'private-zone-receipts' / (reference + '.json')
        zone.parent.mkdir()
        zone_record = {'hostedZoneId': 'ZTEST', 'domain': f'{name}.automq.internal',
                       'account': account, 'vpcId': self.state['vpc']['VpcId'], 'region': region}
        zone.write_text(json.dumps(zone_record))
        bucket = directory / 'data-bucket-creation.json'
        bucket_record = {'bucket': f'automq-setup-{name}-{account}-{region}',
                         'account': account, 'region': region, 'deployment': name}
        bucket.write_text(json.dumps(bucket_record))
        conflict = dict(cluster=self.state['eks']['name'], namespace='automq', serviceAccount='broker',
                        expectedRole=self.state['cluster_role']['Arn'])
        return zone, zone_record, bucket, bucket_record, conflict

    def test_identity_revision_inherits_only_reviewed_creation_receipts(self):
        from identity_recovery import create_identity_recovery, propose_identity_recovery, remember_selected_revision, selected_revision

        self.state['data_bucket'] = f'automq-setup-{self.state["name"]}-{self.state["account"]}-{self.state["home"]["region"]}'
        directory = self.make_identity_plan(organized=True)
        zone, zone_record, bucket, bucket_record, conflict = self.identity_creation_receipts(directory)
        (zone.parent / 'unrelated.json').write_text('{"hostedZoneId":"ZOTHER"}')
        proposal = propose_identity_recovery(directory, [conflict])
        output = create_identity_recovery(proposal)
        remember_selected_revision(proposal)
        for path, expected in ((zone, zone_record), (bucket, bucket_record)):
            copied = output / path.relative_to(directory)
            self.assertEqual(json.loads(copied.read_text()), expected)
            self.assertEqual(copied.stat().st_mode & 0o777, 0o600)
        self.assertFalse((output / 'private-zone-receipts/unrelated.json').exists())
        self.assertEqual(selected_revision(directory), output)

    def test_identity_revision_rejects_creation_receipts_outside_the_selected_deployment(self):
        from identity_recovery import create_identity_recovery, propose_identity_recovery

        self.state['data_bucket'] = f'automq-setup-{self.state["name"]}-{self.state["account"]}-{self.state["home"]["region"]}'
        directory = self.make_identity_plan()
        zone, zone_record, bucket, bucket_record, conflict = self.identity_creation_receipts(directory)
        proposal = propose_identity_recovery(directory, [conflict])
        cases = [(zone, zone_record, key) for key in ('hostedZoneId', 'domain', 'account', 'vpcId', 'region')]
        cases += [(bucket, bucket_record, key) for key in ('bucket', 'account', 'region', 'deployment')]
        for path, expected, key in cases:
            with self.subTest(receipt=path.name, field=key):
                path.write_text(json.dumps({**expected, key: 'another-resource'}))
                with self.assertRaisesRegex(PreparationError, 'resource creation receipt'):
                    create_identity_recovery(proposal)
                self.assertFalse(proposal.destination.exists())
                path.write_text(json.dumps(expected))

    def test_identity_revision_rejects_symlinked_creation_receipts(self):
        from identity_recovery import create_identity_recovery, propose_identity_recovery

        self.state['data_bucket'] = f'automq-setup-{self.state["name"]}-{self.state["account"]}-{self.state["home"]["region"]}'
        directory = self.make_identity_plan()
        zone, _, bucket, _, conflict = self.identity_creation_receipts(directory)
        proposal = propose_identity_recovery(directory, [conflict])
        moved_root = zone.parent.with_name('saved-zone-receipts')
        zone.parent.rename(moved_root)
        zone.parent.symlink_to(moved_root, target_is_directory=True)
        with self.assertRaises(PreparationError):
            create_identity_recovery(proposal)
        zone.parent.unlink()
        moved_root.rename(zone.parent)
        for path in (zone, bucket):
            moved = path.with_suffix('.saved')
            path.rename(moved)
            path.symlink_to(moved)
            with self.assertRaises(PreparationError):
                create_identity_recovery(proposal)
            path.unlink()
            moved.rename(path)

    def test_legacy_identity_revision_without_inherited_receipts_still_resumes(self):
        from identity_recovery import create_identity_recovery, propose_identity_recovery, remember_selected_revision, selected_revision

        self.state['data_bucket'] = f'automq-setup-{self.state["name"]}-{self.state["account"]}-{self.state["home"]["region"]}'
        directory = self.make_identity_plan()
        zone, _, bucket, _, conflict = self.identity_creation_receipts(directory)
        proposal = propose_identity_recovery(directory, [conflict])
        output = create_identity_recovery(proposal)
        remember_selected_revision(proposal)
        (output / zone.relative_to(directory)).unlink()
        (output / bucket.relative_to(directory)).unlink()
        self.assertEqual(selected_revision(directory), output)
        self.assertTrue(zone.is_file())
        self.assertTrue(bucket.is_file())

    def test_identity_revision_rejects_creation_receipts_not_present_in_the_source(self):
        from identity_recovery import create_identity_recovery, propose_identity_recovery, remember_selected_revision, selected_revision

        name, account, region = self.state['name'], self.state['account'], self.state['home']['region']
        self.state['data_bucket'] = f'automq-setup-{name}-{account}-{region}'
        directory = self.make_identity_plan()
        zone, zone_record, bucket, bucket_record, conflict = self.identity_creation_receipts(directory)
        zone.unlink()
        bucket.unlink()
        proposal = propose_identity_recovery(directory, [conflict])
        output = create_identity_recovery(proposal)
        remember_selected_revision(proposal)
        for path, record in ((zone, zone_record), (bucket, bucket_record)):
            with self.subTest(receipt=path.name):
                extra = output / path.relative_to(directory)
                extra.parent.mkdir(exist_ok=True)
                extra.write_text(json.dumps(record))
                with self.assertRaises(PreparationError):
                    selected_revision(directory)
                extra.unlink()

    def test_original_folder_rejects_ambiguous_legacy_revisions_and_invalid_saved_links(self):
        from deployment_preparation import PLAN_FILE, RESULT_FILE, receipt_for
        from identity_recovery import (SELECTED_REVISION, create_identity_recovery, propose_identity_recovery,
                                       remember_selected_revision, selected_revision)

        source = self.make_identity_plan()
        proposals = []
        for role, namespace, service in [('cluster_role', 'automq', 'broker'),
                                         ('console_role', 'automq-console', 'automq-console')]:
            conflict = dict(cluster=self.state['eks']['name'], namespace=namespace, serviceAccount=service,
                            expectedRole=self.state[role]['Arn'])
            proposal = propose_identity_recovery(source, [conflict])
            prep = create_identity_recovery(proposal) / 'deployment-preparation'
            plan = json.loads((prep / PLAN_FILE).read_text())
            (prep / RESULT_FILE).write_text(json.dumps(receipt_for(plan)))
            proposals.append(proposal)
        with self.assertRaisesRegex(PreparationError, 'More than one'):
            selected_revision(source)
        selected, other = proposals
        remember_selected_revision(selected)
        self.assertEqual(selected_revision(source), selected.destination)
        marker = source / SELECTED_REVISION
        original = marker.read_text()
        record = json.loads(original)
        for directory in ('../' + other.destination.name, str(other.destination)):
            marker.write_text(json.dumps({**record, 'directory': directory}))
            with self.assertRaises(PreparationError):
                selected_revision(source)
        marker.write_text(original)
        moved = selected.destination.with_name('another-deployment')
        selected.destination.rename(moved)
        selected.destination.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(PreparationError):
            selected_revision(source)
        selected.destination.unlink()
        moved.rename(selected.destination)
        (source / 'cmp-credentials.json').write_text('{"accessKey":"changed","secretKey":"fixture"}')
        with self.assertRaises(PreparationError):
            selected_revision(source)

    def test_copyable_probe_preserves_default_kubeconfig(self):
        default = self.bundle.parent / 'user kubeconfig'
        default.write_text('existing kubeconfig')
        command = eks_probe_command('us-east-1', cluster())
        result = subprocess.run(['bash', '-c', command], env={**self.env, 'KUBECONFIG': str(default)},
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('gitVersion', result.stdout)
        self.assertEqual(default.read_text(), 'existing kubeconfig')
        self.assertEqual(self.aws_state.with_suffix('.log').read_text().splitlines(), ['update-kubeconfig', 'get-version'])

    def test_readme_command_runs_a_relocated_preparation_bundle_from_any_directory(self):
        command = received_script_command(self.command.name)
        self.assertIn(command, (self.bundle / 'README.md').read_text().splitlines())
        destination = self.bundle.parent / "Administrator's files"
        shutil.copytree(self.bundle, destination)
        result = subprocess.run(shlex.split(command), cwd=self.bundle.parent, env=self.env,
                                input=str(destination / self.command.name) + '\n',
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((destination / 'preparation-result.json').read_text()), self.receipt)
        self.assertFalse((self.bundle / 'preparation-result.json').exists())

    def test_one_command_recovers_after_partial_authorization(self):
        failed = self.run_bundle(PREPARATION_TEST_DENY='1')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('AccessDenied', failed.stderr)
        self.assertIn('iam:AttachRolePolicy', failed.stderr)
        self.assertIn('Ready\n  - EKS identity provider', failed.stderr)
        self.assertIn('Needs attention\n  - AWS permissions for', failed.stderr)
        self.assertIn('No new preparation-result.json was produced.', failed.stderr)
        self.assertIn(shlex.join(['bash', str(self.command.resolve())]), failed.stderr)
        self.assertNotIn('test-token-that-must-not-be-printed', failed.stderr)
        result_file = self.bundle / 'preparation-result.json'
        self.assertFalse(result_file.exists())
        cloud = json.loads(self.aws_state.read_text())
        kafka, console = (self.state[key] for key in ('cluster_role', 'console_role'))
        self.assertEqual(set(cloud['admin']), {console['Arn']})
        self.assertEqual(cloud['bindings']['automq'], kafka['Arn'])
        self.assertEqual(cloud['bindings']['automq-console'], console['Arn'])
        manifest = json.loads((self.bundle / 'preparation-plan.json').read_text())
        for role in manifest['roles']:
            expected_trust = json.loads((self.bundle / role['trust']['file']).read_text())
            self.assertEqual(cloud['roles'][role['name']]['AssumeRolePolicyDocument'], expected_trust)
            for policy in role['policies']:
                expected_policy = json.loads((self.bundle / policy['document']['file']).read_text())
                self.assertEqual(cloud['policies'][policy['arn']], expected_policy)

        log = self.aws_state.with_suffix('.log')
        log.unlink()
        result = self.run_bundle()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result_file.read_text()), self.receipt)
        calls = log.read_text().splitlines()
        self.assertIn('attach-role-policy', calls)
        self.assertFalse(any(op.startswith('create-') for op in calls))
        self.assertNotIn('associate-access-policy', calls)

    def test_binding_failure_gives_platform_handoff_without_printing_raw_output(self):
        path = self.bundle / 'bind-cluster-role.sh'
        error = PreparationError('Unable to connect to the server: EOF\nAuthorization: Bearer test-token',
                                 exit_code=1)
        with patch('deployment_preparation.run', side_effect=error):
            with self.assertRaises(PreparationError) as failure:
                bind_service_account(path)
        self.assertIn('Check access to the EKS Kubernetes API', str(failure.exception))
        self.assertIn('ask the platform team', str(failure.exception))
        self.assertIn('exit code 1', str(failure.exception))
        self.assertNotIn('test-token', str(failure.exception))

    def test_binding_process_timeout_does_not_identify_the_kubernetes_endpoint_as_unreachable(self):
        error = PreparationError('bash timed out', timed_out=True)
        with patch('deployment_preparation.run', side_effect=error):
            with self.assertRaises(PreparationError) as failure:
                bind_service_account(self.bundle / 'bind-cluster-role.sh')
        self.assertIn('did not finish within the time limit', str(failure.exception))
        self.assertIn('changes from this step may already be in place', str(failure.exception))
        self.assertNotIn('Check access to the EKS Kubernetes API', str(failure.exception))

    def test_role_reviews_link_to_copyable_iam_documents(self):
        with tempfile.TemporaryDirectory() as directory, use_language('zh-CN'):
            command, _ = export_preparation(Path(directory), self.state)
            bundle = command.parent
            index = (bundle / 'README.md').read_text()
            manifest = json.loads((bundle / 'preparation-plan.json').read_text())
            self.assertNotIn('Statement', json.dumps(manifest))
            for purpose, role, expected in zip(('cluster-role', 'console-role'), manifest['roles'], policies(self.state)):
                self.assertIn(purpose + '/README.md', index)
                review = (bundle / purpose / 'README.md').read_text()
                self.assertIn(role['arn'], review)
                binding = role['binding']
                manifest_yaml = (bundle / purpose / 'service-account.yaml').read_text()
                self.assertIn('[service-account.yaml](service-account.yaml)', review)
                metadata = {'name': binding['serviceAccount'], 'namespace': binding['namespace']}
                if binding['method'] == 'irsa':
                    metadata['annotations'] = {'eks.amazonaws.com/role-arn': role['arn']}
                self.assertEqual(yaml.safe_load(manifest_yaml),
                                 {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': metadata})
                self.assertNotIn('"Statement"', review)
                self.assertEqual(manifest['accessCluster']['policyArn'] in review, purpose == 'console-role')
                self.assertIn('[trust-policy.json](trust-policy.json)', review)
                trust_file = bundle / role['trust']['file']
                self.assertEqual(json.loads(trust_file.read_text()), self.state[purpose.replace('-', '_')]['AssumeRolePolicyDocument'])
                statements = []
                for policy in role['policies']:
                    path = bundle / policy['document']['file']
                    self.assertIn(policy['document']['file'], index)
                    self.assertIn(f'[{path.name}]({path.name})', review)
                    document = json.loads(path.read_text())
                    self.assertEqual(set(document), {'Version', 'Statement'})
                    self.assertEqual(document['Version'], expected['Version'])
                    self.assertLessEqual(len(json.dumps(document, separators=(',', ':'))), 6144)
                    statements.extend(document['Statement'])
                self.assertEqual(statements, expected['Statement'])
            self.assertIn('# The runner verifies', command.read_text())
            self.assertIn('# Create or verify the Pod Identity association', (bundle / 'bind-cluster-role.sh').read_text())

    def test_tampered_or_missing_policy_stops_before_aws_is_called(self):
        manifest = json.loads((self.bundle / 'preparation-plan.json').read_text())
        path = self.bundle / manifest['roles'][1]['policies'][0]['document']['file']
        original = json.loads(path.read_text())
        original['Statement'][0]['Action'] = '*'
        path.write_text(json.dumps(original))
        failed = self.run_bundle()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('differs from the preparation plan', failed.stderr)
        self.assertFalse(self.aws_state.with_suffix('.log').exists())
        path.unlink()
        missing = self.run_bundle()
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn('Cannot read console-role/policy-1.json', missing.stderr)
        self.assertFalse(self.aws_state.with_suffix('.log').exists())
        self.assertFalse((self.bundle / 'preparation-result.json').exists())

    def test_role_readme_explains_the_size_limit_only_for_multiple_policies(self):
        entries = [{'name': f'example-{i}', 'document': {'file': f'console-role/policy-{i}.json'}} for i in (1, 2)]
        for language, instruction in [('en', 'attach all of them'), ('zh-CN', '全部附加到此角色')]:
            with self.subTest(language=language), use_language(language):
                role = {'arn': 'arn:aws:iam::123456789012:role/example', 'create': True, 'policies': entries[:1]}
                self.assertNotIn('6,144', role_review('AutoMQ Console', role))
                role['policies'] = entries
                review = role_review('AutoMQ Console', role)
                self.assertIn('6,144', review)
                self.assertIn(instruction, review)
                self.assertIn('[policy-2.json](policy-2.json)', review)

    def test_older_embedded_policy_plans_remain_readable(self):
        manifest = json.loads((self.bundle / 'preparation-plan.json').read_text())
        embedded = load_policy_files(manifest, self.bundle)
        del embedded['version']
        (self.bundle / 'preparation-plan.json').write_text(json.dumps(embedded))
        result = self.run_bundle()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_refuses_to_grant_kafka_role_cluster_admin(self):
        path = self.bundle / 'preparation-plan.json'
        plan = json.loads(path.read_text())
        plan['roles'][1]['arn'] = plan['roles'][0]['arn']
        path.write_text(json.dumps(plan))
        failed = self.run_bundle()
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('dedicated Console IAM role', failed.stderr)
        self.assertEqual(self.aws_state.with_suffix('.log').read_text().splitlines(), ['get-caller-identity'])

    def test_selected_pod_identity_agent_is_prepared_with_the_rest(self):
        target = cluster()
        call = Mock(side_effect=[{'cluster': target}, None, {'addon': {'status': 'CREATING'}}, {}])
        prepare_identity_provider(call, {}, {'cluster': target, 'method': 'pod'})
        self.assertEqual([item.args[:2] for item in call.call_args_list],
                         [('eks', 'describe-cluster'), ('eks', 'describe-addon'),
                          ('eks', 'create-addon'), ('eks', 'wait')])

    def test_irsa_provider_and_audience_are_prepared_in_the_same_run(self):
        target = cluster()
        issuer = target['identity']['oidc']['issuer']
        call = Mock(side_effect=[{'cluster': target}, None, {'ClientIDList': []}, {},
                                 {'ClientIDList': ['sts.amazonaws.com']}])
        with patch('deployment_preparation.run') as run:
            prepare_identity_provider(call, {'account': '123456789012', 'region': 'us-east-1'},
                                      {'cluster': target, 'method': 'irsa', 'issuer': issuer})
        run.assert_called_once_with(['eksctl', 'utils', 'associate-iam-oidc-provider', '--cluster', target['name'],
                                     '--region', 'us-east-1', '--approve'])
        self.assertIn('add-client-id-to-open-id-connect-provider', call.call_args_list[-2].args)
