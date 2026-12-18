"""Offline endpoint discovery, explicit consent, and isolated saved-plan checks."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from core import AWS, Back
from endpoints import inspect_endpoints, inspect_required_network
from native_endpoint_rule import RULE, candidate, check_plan, configure
from setup import UI, Wizard
from test_network_preflight import NetworkInventory


class Inventory(NetworkInventory):
    account = '123456789012'

    def __init__(self):
        super().__init__()
        self.console['SubnetId'] = 'subnet-12345678'
        self.workload_table['Routes'][1] = dict(DestinationCidrBlock='0.0.0.0/0', GatewayId='igw-test', State='active')
        self.group = dict(self.group('sg-12345678', ['10.1.0.0/24']), OwnerId=self.account, GroupName='dedicated')
        self.groups.append(self.group)
        self.endpoint = dict(self.ec2, ServiceName='com.amazonaws.route53', VpcEndpointId='vpce-11112222',
                             Groups=[dict(GroupId=self.group['GroupId'])], OwnerId=self.account,
                             NetworkInterfaceIds=['eni-11112222'], RequesterManaged=False)
        self.enis = [dict(NetworkInterfaceId='eni-11112222', VpcId=self.vpc, OwnerId=self.account,
                          InterfaceType='vpc_endpoint', Groups=self.endpoint['Groups'])]

    def read(self, service, operation, *args, **kw):
        if (service, operation) == ('sts', 'get-caller-identity'):
            return dict(Account=self.account)
        assert service == 'ec2' and operation.startswith('describe-')
        if operation == 'describe-network-interfaces':
            return {'NetworkInterfaces': self.enis}
        if operation == 'describe-vpc-endpoints' and 'Name=service-name,Values=com.amazonaws.route53' in args:
            return {'VpcEndpoints': [self.endpoint]}
        result = super().read(service, operation, *args)
        if operation == 'describe-vpc-endpoints':
            result['VpcEndpoints'].append(self.endpoint)
        return result

    def inputs(self):
        return dict(self.state('IAAS'), dns_mode='private', home=dict(region=self.region), account=self.account,
                    name='demo', console_mode='new', console_deploy='IAAS', console_web_access={'mode': 'public-ssh'},
                    console_security_group={'CreateAtInstall': True}, transport=['tls'],
                    terraform_groups={'cluster-sg': {}}, configuration_mode='automatic')


def bind_endpoint(aws):
    """Run the actual discovery step inside the otherwise manual TLS export fixture."""
    from flows import AWSWizard
    service_access = AWSWizard.service_access

    def bind(wizard):
        state = wizard.state
        aws.account = state['account']
        aws.vpc = state['vpc']['VpcId']
        aws.kafka.update(state['subnets'][0])
        # Only Kafka's subnet already has access to the Route 53 endpoint.
        state['console_subnet'] = dict(aws.kafka, SubnetId='subnet-12345678', CidrBlock='10.20.2.0/24')
        aws.console.update(state['console_subnet'])
        for obj in [aws.endpoint, aws.ec2, aws.s3, aws.workload_table, aws.nat_table,
                    *aws.endpoint_subnets, *aws.groups, *aws.enis]:
            obj.update(OwnerId=aws.account, VpcId=aws.vpc)
        aws.group['IpPermissions'][0]['IpRanges'] = [dict(CidrIp=aws.kafka['CidrBlock'])]
        aws.groups[0]['IpPermissions'][0]['IpRanges'] = [dict(CidrIp=state['vpc']['CidrBlock'])]

        def unexpected(*args, **kwargs):
            raise AssertionError('Unexpected network question or error')

        ui = UI(unexpected, wizard.ui.show)
        ui.show_error = unexpected
        mode = state['configuration_mode']
        try:
            state['configuration_mode'] = 'automatic'
            with patch.object(wizard, 'aws', aws), patch.object(wizard, 'ui', ui):
                service_access(wizard)
        finally:
            state['configuration_mode'] = mode

    return bind


class EndpointRuleTests(unittest.TestCase):
    def setUp(self):
        self.aws = Inventory()
        self.state = self.aws.inputs()
        self.subnets = [self.aws.console['SubnetId'], self.aws.kafka['SubnetId']]
        inventory = inspect_endpoints(self.aws, self.aws.vpc, self.subnets, self.state)
        self.issues = inspect_required_network(self.aws, self.state, inventory)['blockers']
        self.spec = candidate(self.aws, self.state, self.issues)
        self.assertIsNotNone(self.spec, 'Expected an eligible Route 53 rule for the blocked Console subnet')
        self.assertEqual(self.spec['group'], self.aws.group['GroupId'])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_strategy_enter_through_network_never_interrupts(self):
        from flows import AWSWizard
        from i18n import use_language
        for lang in ('en', 'zh-CN'):
            with self.subTest(lang=lang), use_language(lang):
                screen = []
                # Only the resource strategy gets one Enter. Any subsequent read is a bug.
                answers = ['']

                def read(_):
                    if not answers:
                        self.fail('An extra question interrupted automatic resource planning')
                    return answers.pop()

                ui = UI(read, screen.append)
                wizard = AWSWizard(self.folder / lang, ui)
                wizard.delivery = True
                wizard.aws = self.aws
                wizard.state.update(self.state)
                wizard.resource_strategy()
                self.assertFalse(answers)
                self.assertEqual(wizard.state['resource_strategy'], 'create')
                with patch.object(ui, 'show_error', side_effect=AssertionError('unexpected error panel')):
                    wizard.service_access()
                access = wizard.state['service_access']
                self.assertEqual(access['verification'], 'pending-terraform')
                self.assertEqual(access['route53Ingress']['group'], self.aws.group['GroupId'])
                self.assertIn('network-preflight.md', str(screen))

    def test_create_strategy_plans_before_error_and_clears_on_recheck(self):
        messages = []
        wizard = Wizard(self.folder / 'demo', UI(lambda _: self.fail('unexpected prompt'), messages.append))
        wizard.delivery = True
        wizard.aws = self.aws
        wizard.state.update(self.state, resource_strategy='create')
        wizard.check_service_access(self.subnets)
        access = wizard.state['service_access']
        self.assertEqual(access['verification'], 'pending-terraform')
        self.assertEqual(access['route53Ingress'], self.spec)
        self.assertNotIn('Blocked', str(messages))
        report, = wizard.directory.rglob('network-preflight.md')
        text = report.read_text()
        self.assertIn('TCP 443 is currently blocked', text)
        self.assertIn('No network change has been applied', text)
        self.assertIn(self.spec['group'], text)
        self.assertNotIn('Resolve 1 blocking', text)
        self.aws.group['IpPermissions'] = NetworkInventory().group('sg', ['10.1.0.0/16'])['IpPermissions']
        wizard.check_service_access(self.subnets)
        self.assertNotIn('route53Ingress', wizard.state['service_access'])
        self.assertNotIn('pending rule', report.read_text())

    def test_no_automatic_rule_on_reuse_or_unverified_ownership_or_second_blocker(self):
        for case in ('reuse', 'override', 'choice', 'existing', 'shared', 'other', 'managed', 'denied'):
            with self.subTest(case=case):
                aws = Inventory()
                wizard = Wizard(self.folder / case, UI(lambda _: 'b', lambda _: None))
                wizard.delivery = True
                wizard.aws = aws
                wizard.state.update(deepcopy(self.state), resource_strategy='create',
                                    service_access=dict(route53Ingress=self.spec))
                if case == 'reuse':
                    wizard.state['resource_strategy'] = 'reuse'
                elif case == 'override':
                    wizard.state['resource_overrides'] = {'console_sg': 'existing'}
                elif case == 'choice':
                    wizard.state['_choices'] = {'console.sg.source': 'existing'}
                elif case == 'existing':
                    wizard.state['console_security_group'] = {'GroupId': 'sg-aaaa1111'}
                elif case == 'shared':
                    aws.enis.append(dict(aws.enis[0], NetworkInterfaceId='eni-01234567'))
                elif case == 'other':
                    aws.s3['RouteTableIds'] = []
                elif case == 'managed':
                    aws.group.update(Tags=[{'Key': 'aws:cloudformation:stack-id'}])
                else:
                    from core import SetupError
                    read = aws.read

                    def denied(service, op, *args):
                        if op == 'describe-network-interfaces':
                            raise SetupError('AccessDenied')
                        return read(service, op, *args)

                    aws.read = denied
                with self.assertRaises(Back):
                    wizard.check_service_access(self.subnets)
                self.assertNotIn('service_access', wizard.state)

    def test_menu_cancel_reenter_and_revoke(self):
        messages = []
        responses = iter(['tf', 'yes'])
        wizard = Wizard(self.folder / 'demo', UI(lambda _: next(responses), messages.append))
        wizard.delivery = True
        wizard.aws = self.aws
        wizard.state.update(self.state)
        wizard.check_service_access(self.subnets)
        self.assertEqual(wizard.state['service_access']['route53Ingress'], self.spec)
        self.assertEqual(wizard.state['service_access']['verification'], 'pending-terraform')
        self.assertIn('inline ingress', '\n'.join(messages))
        responses = iter(['tf', 'b', 'b'])
        with self.assertRaises(Back):
            wizard.check_service_access(self.subnets)
        self.assertNotIn('service_access', wizard.state)
        self.aws.group['IpPermissions'] = NetworkInventory().group('sg', ['10.1.0.0/16'])['IpPermissions']
        wizard.check_service_access(self.subnets)
        self.assertNotIn('route53Ingress', wizard.state['service_access'])

    def test_refuse_shared_unowned_ambiguous_or_external(self):
        for state in (dict(self.state, configuration_mode='manual'), dict(self.state, console_mode='existing'),
                      dict(self.state, deploy_type='K8S'),
                      dict(self.state, console_security_group={'GroupId': 'sg-aaaa1111'})):
            self.assertIsNone(candidate(self.aws, state, self.issues))
        self.assertIsNone(candidate(self.aws, self.state, self.issues + [{}]))
        for obj, changes in [('group', dict(OwnerId='999999999999')), ('group', dict(GroupName='default')),
                             ('group', dict(Tags=[{'Key': 'aws:cloudformation:stack-id'}])),
                             ('endpoint', dict(RequesterManaged=True)), ('endpoint', dict(PrivateDnsEnabled=False)),
                             ('endpoint', dict(NetworkInterfaceIds=['eni-01234567']))]:
            aws = Inventory()
            getattr(aws, obj).update(changes)
            self.assertIsNone(candidate(aws, self.state, self.issues))
        self.aws.enis.append(dict(self.aws.enis[0], NetworkInterfaceId='eni-01234567'))
        self.assertIsNone(candidate(self.aws, self.state, self.issues))

    def test_create_and_delete_are_pinned_to_source_rule_and_archive(self):
        ordinary = dict(route53_ingress=self.spec, account=self.aws.account, vpc=self.aws.vpc, region=self.aws.region,
                        generated_group=True, subnet=self.aws.console['SubnetId'], deployment='demo')
        root = {'resource': {'aws_instance': {'console': {}}}}
        configure(root, ordinary)
        self.assertEqual([RULE], root['resource']['aws_instance']['console']['depends_on'])
        directory = self.folder
        saved = directory / 'plan'
        (directory / 'main.tf.json').write_text(json.dumps(root))
        (directory / 'ordinary.auto.tfvars.json').write_text(json.dumps(dict(ordinary=ordinary)))
        (directory / '.terraform.lock.hcl').write_text('lock')
        with ZipFile(saved, 'w') as archive:
            for path, content in [('tfconfig/m-/main.tf.json', json.dumps(root)), ('.terraform.lock.hcl', 'lock'),
                                  ('tfconfig/modules.json', '[{"Key":"","Dir":"."}]'), ('tfplan', ''),
                                  ('tfstate', ''), ('tfstate-prev', '')]:
                archive.writestr(path, content)
        desired = dict(root['resource']['aws_vpc_security_group_ingress_rule']['console_https'])
        desired.pop('lifecycle')
        source = 'referenced_security_group_id'
        desired[source] = None
        delta = dict(after=desired, after_unknown={source: True})
        plan = dict(variables={'ordinary': {'value': ordinary}}, resource_changes=[dict(address=RULE, change=delta)])
        with patch.object(AWS, 'read', self.aws.read):
            check_plan(directory, plan, 'create', saved)
            for change in ({'cidr_ipv4': '0.0.0.0/0'}, {source: 'sg-aaaaaaaa'}, {'to_port': 444}, {'tags': {}}):
                with self.assertRaises(ValueError), patch.dict(desired, change):
                    check_plan(directory, plan, 'create', saved)
            before = dict(desired, id='sgr-11112222', referenced_security_group_id='sg-aabbccdd')
            delta.update(before=before, after=None, after_unknown={})
            plan['resource_changes'].append(dict(address='aws_security_group.console',
                                                 change=dict(before=dict(id='sg-aabbccdd'))))
            resources = [dict(type=RULE.split('.')[0], name='console_https', mode='managed',
                              instances=[dict(attributes=deepcopy(before))])]
            (directory / 'terraform.tfstate').write_text(json.dumps(dict(resources=resources)))
            check_plan(directory, plan, 'delete', saved)
            for change in ({'id': 'sgr-22334455'}, {source: 'sg-baabccdd'}, {'security_group_id': 'sg-ffffffff'}):
                with self.assertRaises(ValueError), patch.dict(before, change):
                    check_plan(directory, plan, 'delete', saved)
            self.aws.enis.append(dict(self.aws.enis[0], NetworkInterfaceId='eni-01234567'))
            with self.assertRaises(ValueError):
                check_plan(directory, plan, 'delete', saved)
            self.aws.enis.pop()
            self.aws.group['OwnerId'] = '222222222222'
            with self.assertRaises(ValueError):
                check_plan(directory, plan, 'delete', saved)
