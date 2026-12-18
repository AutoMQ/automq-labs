"""Collect a direct Helm deployment using the wizard's Kafka EKS checks."""
import os
import ipaddress
import json
from functools import partial
import re
from pathlib import Path
import tempfile
import uuid

from core import AWSReadError, SetupError, aws_command
from i18n import tr
from candidate_filter import inventory
from option_details import recommendation_label
from manual_resource_values import bucket_name, ec2_id
from manual_verification import VerificationCommand
from model import DIRECT_HELM_DEFAULT_VERSION, DIRECT_HELM_MINIMUM_VERSION, filesystem, filesystem_peak_limit, supports_direct_helm_version
from resources import read_aws_list, s3_bucket_choices
from step_info import DATA_PLANE_RELEASES


SOFTWARE_STEPS = {
    'software_target': ('home', 'Helm Chart, image and AWS Region'),
    'software_wal': ('wal', 'Kafka WAL storage'),
    'software_access': ('lb_subnets', 'Kafka client access and security'),
    'software_client_security': ('eks_prerequisites', 'Kafka TLS and authentication files'),
    'software_storage': ('data_bucket', 'Kafka S3 buckets'),
    'software_metadata_storage': ('data_bucket', 'Kafka metadata disk'),
    'software_identity': ('cluster_binding', 'Kafka workload identity'),
    'software_review': ('review', 'Review and deploy Kafka on EKS'),
}

SOFTWARE_COMMON = frozenset({
    'configuration_mode', 'console_choice', 'discovery_account', 'discovery_preflight',
    'context', 'cluster_name', 'eks_target', 'layout', 'sizing', 'network',
    'workload_namespace', 'workload_serviceaccount', 'eks_capacity',
    'eks_prerequisites', 'eks_schedule',
})


class SoftwareFlow:
    def software_step_enabled(self, node):
        if node in ('peak', 'read_peak'):
            return self.state.get('sizing_mode') == 'plan'
        if node == 'lb_subnets':
            return self.state.get('software_access_mode') == 'nlb'
        return node in SOFTWARE_COMMON

    def software_input(self, title, pattern, example, default=None):
        def parse(value):
            if not re.fullmatch(pattern, value):
                raise SetupError(tr('Enter a value such as {0}.', example))
            return value

        return self.manual_input(title, default, parse)

    def software_target(self):
        self.ui.explain(tr('Use the AWS Region of the existing EKS cluster where you want to run Kafka.'))
        prior = self.state.get('home', {})
        default_region = os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION') or 'us-east-1'
        region = self.software_input(tr('AWS Region for Kafka'), r'[a-z]{2}(?:-[a-z]+)+-[0-9]+',
                                     'us-east-1', prior.get('region', default_region))
        self.ui.explain(tr('Check the data plane release notes for the latest version. Use the same version for'
                           ' the Helm chart and Kafka image. Press Enter to keep the version shown.'))
        self.ui.show(DATA_PLANE_RELEASES[1])
        version = self.software_input(tr('Helm Chart and image version'), r'[0-9]+\.[0-9]+\.[0-9]+',
                                      DIRECT_HELM_DEFAULT_VERSION, prior.get('softwareVersion', DIRECT_HELM_DEFAULT_VERSION))
        if not supports_direct_helm_version(version):
            minimum = '.'.join(map(str, DIRECT_HELM_MINIMUM_VERSION))
            raise SetupError(tr('Choose version {0} or later for direct deployment.', minimum))
        self.state['home'] = {'region': region, 'softwareVersion': version}
        self.state.setdefault('software_instance', 'amq-' + uuid.uuid4().hex[:20])
        self.state['discovery_features'] = ['buckets']
        self.configure_aws()

    def software_wal(self):
        if vars(self).get('delivery'):
            self.resource_strategy()
        self.ui.explain(tr('The write-ahead log (WAL) holds messages before long-term storage in S3.'))
        choices = [('s3', 'S3 WAL')]
        if self.state['az_count'] == 3:
            self.ui.explain(tr('You can create or reuse EFS. FSxN requires an existing volume claim backed by NetApp ONTAP.'))
            peak = self.state.get('peak') if vars(self).get('delivery') else None
            if peak is None or peak <= filesystem_peak_limit('EFS_PROVISIONED'):
                choices.append(('efs', 'EFS WAL'))
            if peak is None or (peak <= filesystem_peak_limit('ONTAP_V2') and
                                filesystem(peak, 'ONTAP_V2')['fileSystemCount'] == 1):
                choices.append(('fsx', 'FSxN WAL'))
        else:
            choices.append(('ebs', 'EBS WAL'))
            self.ui.explain(tr('Choose three availability zones to configure file system WAL.'))
        mode = self.choose_wal('Kafka WAL storage', choices, self.state.get('software_fs'),
                               'kafka.direct_eks.wal')
        self.state.update(wal={'s3': 'S3WAL', 'ebs': 'EBSWAL', 'efs': 'FSWAL', 'fsx': 'FSWAL'}[mode],
                          software_fs=mode)
        if mode == 'ebs':
            self.ui.explain(tr('An availability zone outage can cause loss of writes acknowledged by EBS WAL before they reach S3.'))
        if mode in ('s3', 'ebs'):
            return
        if 'peak' not in self.state:
            self.peak()
        fs_type = 'EFS_PROVISIONED' if mode == 'efs' else 'ONTAP_V2'
        if self.state['peak'] > filesystem_peak_limit(fs_type):
            raise SetupError(tr('The requested peak write rate exceeds the selected file system WAL capacity.'))
        filesystem_plan = filesystem(self.state['peak'], fs_type)
        if mode == 'fsx' and filesystem_plan['fileSystemCount'] != 1:
            raise SetupError(tr('Direct deployment supports one ONTAP WAL volume. Choose another WAL or a workload that fits one file system.'))
        self.state['filesystem'] = filesystem_plan
        if mode == 'efs':
            previous = self.state.get('software_efs', {})
            options = [('existing', tr('Use an existing EFS file system and Access Point'))]
            options.insert(0, ('create', tr('Create dedicated Kafka EFS and a mount target security group')))
            source = ({'create': 'create', 'reuse': 'existing'}.get(self.state.get('resource_strategy'))
                      or self.option(tr('EFS source for the Kafka WAL'), options, previous.get('source'),
                                 require_selection=True, single=True))
            settings = {
                'source': source, 'purpose': 'kafka-wal-efs', 'name': self.state['software_instance'],
                'region': self.state['home']['region'], 'vpc': self.state['vpc']['VpcId'],
                'account': self.state['account'], 'throughput': filesystem_plan['throughputMiBpsPerFileSystem'],
                'subnets': [{'zone': row['AvailabilityZone'], 'id': row['SubnetId']} for row in self.state['subnets']],
            }
            if source == 'existing':
                settings.update(self.select_software_efs(settings, previous))
                if vars(self).get('delivery'):
                    self.ui.explain(tr('Verify TCP 2049 from the worker security group in all selected zones.'))
            else:
                from deployment_layout import bundle_root
                from software_deployment import EFS_PREPARATION

                if not vars(self).get('delivery'):
                    self.ui.show_planned_file(bundle_root(self.directory) / 'helm' / EFS_PREPARATION)
                self.ui.explain(tr('At deployment, the wizard creates a dedicated EFS mount target security '
                                   'group that allows TCP 2049 from the selected Kafka node security group.'))
                mode = 'manual'
                if not self.manual_enabled('network') and not self.manual_enabled('eks'):
                    mode = self.option(tr('How should Kafka nodes be allowed to mount EFS?'), [
                        ('auto', tr('Find a security group used by the selected Kafka nodes (recommended)')),
                        ('manual', tr('Enter the Kafka node security group manually')),
                    ])
                if mode == 'manual':
                    settings['securityGroup'] = self.manual_software_efs_source_group(
                        settings['vpc'], previous.get('securityGroup'),
                    )
                else:
                    self.ui.explain(tr('The wizard will find matching security groups after you choose the '
                                       'Kafka managed node group or Karpenter NodePool.'))
            self.state['software_efs'] = settings

    def select_software_efs(self, settings, previous, *, console=False):
        from templates import console_efs as efs

        region = settings['region']
        filesystem_title = tr('Kafka EFS file system ID')
        point_title = tr('Kafka EFS Access Point ID')
        title = tr('Existing EFS for Kafka')
        if console:
            title = tr('Console data storage')
            filesystem_title = tr('Console EFS file system ID')
            point_title = tr('Console EFS Access Point ID')
        lookup = aws_command(region, 'efs', 'describe-file-systems', '--query', 'FileSystems[].[FileSystemId,Name]',
                             '--output', 'table')

        def parse(value, pattern, example):
            if not re.fullmatch(pattern, value):
                raise SetupError(tr('Enter a value such as {0}.', example))
            return value

        def typed(defaults, *, verify=False):
            fields = [('fileSystemId', filesystem_title, defaults.get('fileSystemId'),
                       partial(parse, pattern=efs.FILE_SYSTEM, example='fs-0123456789abcdef0')),
                      ('accessPointId', point_title, defaults.get('accessPointId'),
                       partial(parse, pattern=efs.ACCESS_POINT, example='fsap-0123456789abcdef0'))]
            if verify:
                self.show_input_source((), lookup)
                values = {key: self.manual_input(label, initial, check) for key, label, initial, check in fields}
                return verified(values)
            return self.manual_fields(title, fields, (), commands, lookup=lookup,
                                      source=(tr('In Amazon EFS, copy the file system ID and the ID of its dedicated access point.'),))

        def commands(values):
            fs, point = values['fileSystemId'], values['accessPointId']
            zones = ', '.join(row['zone'] for row in settings['subnets'])
            return [
                VerificationCommand(
                    aws_command(region, 'efs', 'describe-file-systems', '--file-system-id', fs),
                    tr('Confirm an available, encrypted Regional file system owned by account {0}.', settings['account']) if console else
                    tr('Verify that {0} is encrypted, Regional, available, owned by AWS account {1}, and has at least {2} MiB/s of provisioned throughput.',
                       fs, settings['account'], settings['throughput']),
                ),
                VerificationCommand(
                    aws_command(region, 'efs', 'describe-access-points', '--access-point-id', point),
                    tr('Verify that access point {0} is available on file system {1}, uses a directory other than /, and has POSIX UID and GID 1000.',
                       point, fs),
                ),
                VerificationCommand(
                    aws_command(region, 'efs', 'describe-mount-targets', '--file-system-id', fs),
                    tr('Check that each selected zone ({0}) has an available mount target in VPC {1}. Verify TCP 2049 from the selected clients to every target.',
                       zones, settings['vpc']),
                ),
            ]

        def verified(values):
            try:
                efs.check_existing({**settings, **values}, self.aws.read)
                if console:
                    from native_storage import check_access
                    check_access(settings, self.aws.read, values['fileSystemId'])
            except efs.EFSError as error:
                raise SetupError(tr(error.message, *error.values), recovery=tuple(item.command for item in commands(values))) from error
            self.state.get('manual_confirmations', {}).pop(title, None)
            return values

        def discover():
            method = self.option(tr('How should the wizard find the existing EFS?'), [
                ('list', tr('Find an EFS file system and access point')),
                ('manual', tr('Enter the EFS file system and access point IDs')),
            ])
            if method == 'manual':
                return typed(previous, verify=True)
            rows = read_aws_list(self.aws, 'efs', 'describe-file-systems', 'FileSystems', required={'FileSystemId': str})
            access_points = {}

            def point_reason(point):
                if point.get('LifeCycleState') != 'available' or not efs.access_point_is_usable(point):
                    return tr('Requires an available non-root access point with UID/GID 1000')

            def reason(fs):
                if fs.get('LifeCycleState') != 'available':
                    return tr('EFS is not available')
                if not efs.encrypted_regional_file_system(fs, settings['account']):
                    return tr('Requires an encrypted Regional file system in this account')
                if not console and not efs.meets_provisioned_throughput(fs, settings['throughput']):
                    return tr('Insufficient provisioned throughput')
                try:
                    identifier = fs['FileSystemId']
                    if console:
                        from native_storage import check_access
                        check_access(settings, self.aws.read, identifier)
                    else:
                        efs.check_targets(settings, efs.targets(self.aws.read, identifier))
                    points = read_aws_list(self.aws, 'efs', 'describe-access-points', 'AccessPoints',
                                           '--file-system-id', identifier, required={'AccessPointId': str})
                    access_points[identifier] = points
                    if not any(not point_reason(point) for point in points):
                        return tr('Requires an available non-root access point with UID/GID 1000')
                except efs.EFSError as error:
                    if console:
                        return tr(error.message, *error.values)
                    return tr('Cannot verify mount targets in the selected VPC and zones')
            compatible = [(fs['FileSystemId'], f'{fs.get("Name") or fs["FileSystemId"]} · {fs["FileSystemId"]}')
                          for fs in inventory(self.ui, rows, reason)]
            if not compatible:
                if vars(self).get('delivery'):
                    raise SetupError(tr('Check the existing EFS and access point with your administrator. Go back to enter their IDs or change storage.'))
                raise SetupError(tr('No EFS file system matches the Kafka throughput, VPC and availability zones. Return to create a dedicated file system, or enter an existing file system with your administrator.'))
            fs = self.option(filesystem_title, compatible, previous.get('fileSystemId'))
            usable = inventory(self.ui, access_points[fs], point_reason)
            options = [(item['AccessPointId'], f'{item["AccessPointId"]} · {item["RootDirectory"]["Path"]}')
                       for item in usable]
            if not options:
                raise SetupError(tr('EFS file system {0} has no available access point with a non-root directory and POSIX UID/GID 1000. Ask the storage administrator to prepare one, or select another file system.', fs))
            point = self.option(point_title, options, previous.get('accessPointId'))
            return verified({'fileSystemId': fs, 'accessPointId': point})

        return self.resource('efs', discover, lambda: typed(previous))

    def manual_software_efs_source_group(self, vpc, previous=None):
        title = tr('Kafka node security group for EFS')

        def commands(values):
            return [VerificationCommand(
                aws_command(self.state['home']['region'], 'ec2', 'describe-security-groups',
                            '--group-ids', values['id'], '--output', 'json'),
                tr('SecurityGroups must contain the entered GroupId and VpcId {0}.', vpc),
            )]

        values = self.manual_fields(title, [('id', title, previous, ec2_id('sg'))], (
            tr('Verify with the EKS administrator that the security group belongs to VPC {0} and is attached '
               'to the Kafka worker nodes in every selected availability zone.', vpc),
        ), commands)
        return values['id']

    def complete_software_efs_source_group(self):
        efs = self.state.get('software_efs', {})
        existing = efs.get('source') == 'existing' and vars(self).get('delivery')
        if self.state.get('software_fs') != 'efs' or (not existing and (efs.get('source') != 'create' or efs.get('securityGroup'))):
            return
        self._fixed_step = False
        vpc = efs['vpc']

        def discover():
            def fetch():
                groups = self.verified_software_efs_source_groups(vpc)
                if len(groups) > 1:
                    self.ui.explain(tr('Several security groups match. Choose the group dedicated to your '
                                       'Kafka nodes if one is available.'))
                return [(group['GroupId'], group['GroupName'], len(groups) == 1) for group in groups]

            def label(row):
                identifier, name, recommended = row
                group = f'{name} | {identifier}'
                return tr('{0} (recommended)', group) if recommended else group

            group = self.ui.choose(tr('Kafka node security group for EFS'), fetch, label, lambda row: row[0],
                                   default_first=True)
            return group[0]

        if self.manual_enabled('network') or self.manual_enabled('eks'):
            efs['securityGroup'] = self.manual_software_efs_source_group(vpc)
        else:
            efs['securityGroup'] = self.resource('kafka_efs_security_group', discover,
                                                 lambda: self.manual_software_efs_source_group(vpc))

        if existing and not self.manual_enabled('network') and not self.manual_enabled('efs'):
            from native_storage import check_access
            from templates.console_efs import EFSError
            try:
                check_access(efs, self.aws.read, efs['fileSystemId'])
            except EFSError as error:
                raise SetupError(tr(error.message, *error.values)) from None

    def verified_software_efs_source_groups(self, vpc):
        evidence = self.state.get('automq-eks_evidence') or {}
        if evidence.get('clusterArn') != self.state['eks']['arn']:
            raise SetupError(tr('Collect current EKS results for Kafka or enter the EFS node security group manually.'))

        if self.state['capacity_mode'] == 'karpenter':
            pool = self.state['karpenter_nodepool']
            refs = [row.get('spec', {}).get('template', {}).get('spec', {}).get('nodeClassRef', {}).get('name')
                    for row in evidence.get('nodepools', {}).get('items', [])
                    if row.get('metadata', {}).get('name') == pool]
            classes = [row for row in evidence.get('nodeclasses', {}).get('items', [])
                       if len(refs) == 1 and refs[0] and row.get('metadata', {}).get('name') == refs[0]]
            status = classes[0].get('status') if len(classes) == 1 else None
            groups = status.get('securityGroups') if isinstance(status, dict) else None
            if not isinstance(groups, list) or not groups:
                raise SetupError(tr('The EKS results have no resolved security groups for NodePool {0}. '
                                    'Collect fresh results or verify the EC2NodeClass with your EKS administrator.', pool))
            identifiers = {ec2_id('sg')(row['id']) for row in groups
                           if isinstance(row, dict) and isinstance(row.get('id'), str)}
            if len(identifiers) != len(groups):
                raise SetupError(tr('The EKS results contain invalid Kafka node security groups. Collect fresh results.'))
        else:
            from console_node_network import node_instance_id, shared_instance_security_group_ids
            from deployment_preparation import eligible_managed_nodes

            settings = self.managed_kafka_placement()
            zones = {row['zone'] for row in settings['networks']}
            instances = {}
            nodes = evidence.get('nodes', {}).get('items', [])
            for node in eligible_managed_nodes(settings, nodes):
                zone = node['metadata']['labels']['topology.kubernetes.io/zone']
                instances[node_instance_id(node, zone)] = zone
            if set(instances.values()) != zones:
                raise SetupError(tr('The EKS results do not include eligible Kafka nodes in every selected '
                                    'availability zone. Collect fresh results or verify the security group manually.'))
            identifiers = shared_instance_security_group_ids(vpc, instances, self.aws.read, incomplete=lambda: SetupError(
                tr('The Kafka node network data is incomplete. Collect fresh EKS results and retry.'),
            ))
            if not identifiers:
                raise SetupError(tr('The eligible Kafka nodes do not share a security group. Ask your EKS '
                                    'administrator to configure a shared node security group.'))

        groups = read_aws_list(self.aws, 'ec2', 'describe-security-groups', 'SecurityGroups',
                               '--group-ids', *sorted(identifiers),
                               required={'GroupId': str, 'GroupName': str, 'VpcId': str})
        if (len(groups) != len(identifiers) or {group['GroupId'] for group in groups} != identifiers
                or any(group['VpcId'] != vpc or (self.state.get('account') and group.get('OwnerId', self.state['account'])
                       != self.state['account']) for group in groups)):
            raise SetupError(tr('The Kafka node security groups could not be verified in the selected VPC.'))
        return sorted(groups, key=lambda row: (row['GroupName'], row['GroupId']))

    def software_access(self):
        options = [('cluster', tr('Inside the EKS cluster'))]
        if not vars(self).get('delivery'):
            self.ui.explain(tr('Choose based on where your Kafka clients run. Clients outside EKS need a network path into the cluster.'))
            options = [('cluster', recommendation_label('Inside the EKS cluster', tr('all clients run inside this cluster'))),
                       ('nlb', tr('VPC access through an internal NLB'))]
        self.state['software_access_mode'] = self.option(tr('Kafka client access'), options,
                                                         self.state.get('software_access_mode'), fixed_step=True)
        if self.state['software_access_mode'] == 'nlb':
            self.ui.explain(tr('The load balancer provides the initial Kafka address. Clients also need network access to the Kafka Pod IPs returned by the cluster.'))
            self.ui.explain(tr('Only clients in the IPv4 ranges you enter can reach the internal load balancer. Use the smallest ranges that contain your clients.'))

            def cidrs(raw):
                try:
                    networks = [ipaddress.IPv4Network(item.strip()) for item in raw.split(',')]
                    if any(network.prefixlen == 0 for network in networks):
                        raise ValueError()
                    return list(dict.fromkeys(str(network) for network in networks))
                except ValueError:
                    raise SetupError(tr('Enter the client IPv4 CIDRs, separated by commas. Use specific network ranges.')) from None

            saved = self.state.get('software_client_cidrs') or [self.state['vpc']['CidrBlock']]
            self.state['software_client_cidrs'] = self.manual_input(
                tr('IPv4 CIDRs allowed to reach the Kafka NLB'), ','.join(saved), cidrs)
        protocols = [('SASL_SSL', tr('SASL with TLS')), ('SSL', tr('Mutual TLS')),
                     ('PLAINTEXT', tr('Plaintext without authentication'))]
        self.ui.explain(tr('• SASL with TLS · Encrypt traffic and authenticate with a username and password.\n• Mutual TLS · Authenticate clients with certificates.\n! Plaintext · No encryption or client authentication.'))
        self.state['software_protocol'] = self.option(tr('Kafka client security'), protocols,
                                                       self.state.get('software_protocol', 'PLAINTEXT'))

    def software_client_security(self):
        from deployment_layout import bundle_root
        from deployment_preparation import PreparationError, verify_eks_api
        from eks import get_kubernetes, update_kubeconfig
        from software_deployment import (CLIENT_SECURITY_GUIDE, automatic_test_security_names,
                                         automatic_test_security_supported, client_namespace_command,
                                         client_secret_commands, software_workload_name, verify_client_secrets)

        state = self.state
        namespace = state['namespace']
        cluster, region = state['eks'], state['home']['region']
        protocol = state['software_protocol']
        self.ui.explain(tr('Use Secrets in namespace {0} for Kafka certificates and authentication.', namespace))
        auto_supported = automatic_test_security_supported(protocol, state['software_access_mode'],
                                                          state['home']['softwareVersion'])
        options = []
        can_generate = auto_supported and state.get('resource_strategy') == 'create'
        if vars(self).get('delivery') and not can_generate:
            self.ui.explain(tr('Use existing server Secrets for Terraform. Verification uses a separate client identity and never copies your server keys.'))
        elif auto_supported:
            options.append(('auto', tr('Generate certificates and credentials for a quick EKS-only test')))
        else:
            self.ui.explain(tr('Automatic test certificates require SASL with TLS, EKS-only access and Chart 5.5.16. For NLB or other configurations, provide certificates valid for the client addresses.'))
        options.extend([
            ('prepare', tr('List the Secret names for your administrator to prepare') if vars(self).get('delivery')
             else tr('Show commands to prepare the Kafka TLS and authentication Secrets')),
            ('existing', tr('Use existing Kafka TLS and authentication Secrets')),
        ])
        source = self.option(tr('How should Kafka’s client security files be prepared?'), options,
                             state.get('software_client_security_source', 'auto' if can_generate else 'prepare'))
        state['software_client_security_source'] = source
        if vars(self).get('delivery') and source == 'auto' and not can_generate:
            raise SetupError(tr('Supply a certificate valid for the advertised broker addresses and the reviewed authentication Secrets.'))
        if source == 'auto':
            names = automatic_test_security_names(software_workload_name(state['name']))
            state.update(software_tls=names['tls'], software_sasl=names['sasl'],
                         software_client=names['clientSecret'], software_sasl_user='kafka-admin')
            state.get('manual_confirmations', {}).pop(tr('Kafka TLS and authentication Secrets'), None)
            if vars(self).get('delivery'):
                self.ui.explain(tr('The Kafka chart will generate test server Secrets. Use your own trusted material for production. No client check runs during deployment.'))
                return
            self.ui.explain(tr('Helm will generate the server certificate and password after deployment is confirmed. The wizard will create the test client Secret and verify message delivery without disabling TLS hostname checks.'))
            self.ui.show_planned_file(bundle_root(self.directory) / CLIENT_SECURITY_GUIDE)
            return
        self.ui.explain(tr('The wizard only asks for Secret names. Keep the private keys and client credentials on your own machine.'))
        if source == 'prepare' and not vars(self).get('delivery'):
            self.ui.explain(tr('Have your security administrator issue the TLS certificate for the advertised Kafka names, and provide the client configuration. Use the file names in the commands below.'))
        fields = [('software_tls', tr('Kafka TLS Secret name'), 'tls')]
        if vars(self).get('delivery'):
            # The optional native verifier uses its own runner configuration.
            state.pop('software_client', None)
        else:
            fields.append(('software_client', tr('Kafka test client Secret name'), 'test-client'))
        if protocol == 'SASL_SSL':
            fields.append(('software_sasl', tr('Kafka SASL Secret name'), 'sasl'))
        for key, title, suffix in fields:
            default = state.get(key, f'{state["name"]}-{suffix}' if source == 'prepare' else None)
            state[key] = self.software_input(title, r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', f'kafka-{suffix}', default)
        if protocol == 'SASL_SSL':
            state['software_sasl_user'] = self.software_input(tr('Kafka SASL username'), r'[A-Za-z0-9_.-]+', 'kafka-admin',
                                                              state.get('software_sasl_user', 'kafka-admin'))
        if vars(self).get('delivery'):
            self.ui.explain(tr('Have your administrator prepare the named Secrets before deployment. No keys are read here.'))
            return
        target = {'region': region, 'cluster': cluster, 'namespace': namespace, 'protocol': protocol,
                  'tls': state['software_tls'], 'clientSecret': state['software_client'], 'sasl': state.get('software_sasl')}
        self.ui.show_planned_file(bundle_root(self.directory) / CLIENT_SECURITY_GUIDE)

        def manual():
            checks = [VerificationCommand(update_kubeconfig(region, cluster) + ' && ' + check, expected)
                      for _, check, expected in client_secret_commands(target)]
            self.manual_fields(tr('Kafka TLS and authentication Secrets'), (), (), checks)

        if source == 'prepare':
            self.ui.show(update_kubeconfig(region, cluster) + ' && ' + client_namespace_command(target))
            for command, _, _ in client_secret_commands(target):
                self.ui.show(command)
            state.get('manual_confirmations', {}).pop(tr('Kafka TLS and authentication Secrets'), None)
            return

        def discover():
            with tempfile.TemporaryDirectory() as temp:
                config = Path(temp) / 'kubeconfig'
                env = verify_eks_api(region, cluster, kubeconfig_path=config)
                kube = ['kubectl', '--kubeconfig', str(config), '--context', cluster['arn']]
                verify_client_secrets(partial(get_kubernetes, kube, env, namespace), target)

        if state.get('eks_access_handoff') == cluster['arn']:
            manual()
        else:
            self.resource('eks', discover, manual, read_errors=(PreparationError,),
                          failure=tr('Could not verify the named Kafka Secrets'))


    def software_storage(self):
        from deployment_layout import bundle_root
        from software_deployment import software_bucket_names

        region = self.state['home']['region']
        account = self.state['account']
        self.ui.explain(tr('Kafka stores messages in the data bucket and diagnostic information in the operations bucket. Use two dedicated S3 buckets in AWS account {0} and Region {1}.', account, region))
        if self.state.get('resource_strategy') == 'create':
            data, ops = software_bucket_names(self.state['software_instance'])
            self.state.update(software_bucket_source='create', data_bucket=data, software_ops_bucket=ops)
            self.ui.explain(tr('Terraform will create and retain both buckets · {0} · {1}', data, ops))
            self._fixed_step = True
            return
        current = self.state.get('software_bucket_source')
        native = vars(self).get('delivery')
        if native:
            self.ui.explain(tr('Terraform uses existing data and operations buckets. Neither bucket is removed with Kafka.'))
        if current is None:
            current = 'manual' if self.manual_enabled('buckets') else 'existing'
            if not native and not self.state.get('data_bucket'):
                current = 'create'
        options = [] if native else [('create', tr('Create two dedicated S3 buckets at deployment (recommended)'))]
        if not self.manual_enabled('buckets'):
            options.append(('existing', tr('Select existing dedicated S3 buckets')))
        options.append(('manual', tr('Enter the S3 bucket names manually')))
        source = self.option(tr('How should Kafka’s S3 buckets be prepared?'), options, current, single=True)
        if native and source == 'create':
            raise SetupError(tr('Use two existing S3 buckets in the reviewed account and Region. Ask an administrator to prepare them if needed.'))
        if self.state.get('software_bucket_source') == 'create' and source != 'create':
            for key in ('data_bucket', 'software_ops_bucket'):
                self.state.pop(key, None)
        self.state['software_bucket_source'] = source
        if source == 'create':
            data, ops = software_bucket_names(self.state['software_instance'])
            self.state.update(data_bucket=data, software_ops_bucket=ops)
            for label, name in ((tr('Kafka data bucket'), data), (tr('Kafka operations bucket'), ops)):
                self.ui.show(f'{label} · {name}')
            self.ui.explain(tr('The wizard creates these buckets after you confirm deployment. You can also give the creation scripts to an AWS administrator. Uninstall includes these buckets and their data.'))
            self.ui.show_planned_file(bundle_root(self.directory) / 'aws-cli' / 'prepare-kafka-buckets.sh')
            self.state.get('manual_confirmations', {}).pop(tr('Kafka S3 buckets'), None)
        else:
            self.select_existing_software_buckets(region, account, manual_entry=source == 'manual')

    def software_metadata_storage(self):
        self.verify_software_storage()

    def choose_software_ontap_claim(self, get, lookup):
        from deployment_preparation import PreparationError, kube_check_category
        from eks import verify_wal_storage

        previous = self.state.get('software_pvc')
        title = tr('Kafka FSx for NetApp ONTAP volume claim')
        self.ui.explain(tr('Kubernetes shows the volume driver and whether the claim is ready. Ask the storage administrator to confirm which FSx file system backs the volume.'))
        options = []
        if get:
            try:
                def reason(row):
                    if row.get('status', {}).get('phase') != 'Bound' or 'ReadWriteMany' not in row.get('spec', {}).get('accessModes', ()):
                        return tr('Requires a Bound ReadWriteMany claim')
                    try:
                        verify_wal_storage(get, 'fsx', row['metadata']['name'])
                    except SetupError:
                        return tr('Cannot verify the ONTAP volume driver and binding')
                for row in inventory(self.ui, get('pvc')['items'], reason):
                    name = row['metadata']['name']
                    options.append((f'claim:{name}', tr('Use verified claim {0}', name)))
            except PreparationError as error:
                if kube_check_category(error) != 'kube_access':
                    raise
                self.ui.explain(tr('This Kubernetes identity cannot list the claims or read their volumes. Enter a claim name or ask the storage administrator to check it.'))
        options.append(('manual', tr('Enter the name of an existing ONTAP volume claim')))
        if get and len(options) == 1:
            self.ui.explain(tr('No verified ONTAP volume claim was found. Ask your storage administrator to prepare a dedicated claim in the Kafka namespace.'))
        choice = self.option(title, options, f'claim:{previous}' if previous else None)
        if choice.startswith('claim:'):
            return choice.removeprefix('claim:')

        def parse(value):
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', value):
                raise SetupError(tr('Enter the name of a volume claim in the selected Kafka namespace.'))
            if get:
                verify_wal_storage(get, 'fsx', value)
            return value

        self.show_input_source((), lookup)
        return self.manual_input(title, previous, parse, lookup=lookup)

    def select_existing_software_buckets(self, region, account, *, manual_entry=False):
        fields = [('data_bucket', tr('Existing Kafka S3 data bucket')),
                  ('software_ops_bucket', tr('Existing Kafka S3 ops bucket'))]
        lookup = aws_command(region, 's3api', 'list-buckets', '--query', 'Buckets[].Name', '--output', 'text')

        def discover():
            for key, title in fields:
                excluded = (self.state['data_bucket'],) if key == 'software_ops_bucket' else ()
                self.select_software_bucket(key, title, region, account, excluded)

        def manual():
            entered_data = None

            def data_name(value):
                nonlocal entered_data
                entered_data = bucket_name(value)
                return entered_data

            def ops_name(value):
                name = bucket_name(value)
                if name == entered_data:
                    raise SetupError(tr('The operations bucket is the same as the data bucket.'),
                                     recovery=(tr('Enter the name of a separate S3 bucket for operations.'),))
                return name

            self.state.update(self.manual_fields(
                tr('Kafka S3 buckets'),
                [(fields[0][0], fields[0][1], self.state.get('data_bucket'), data_name),
                 (fields[1][0], fields[1][1], self.state.get('software_ops_bucket'), ops_name)],
                (),
                lambda values: [VerificationCommand(
                    aws_command(region, 's3api', 'get-bucket-location', '--bucket', values[key],
                                '--expected-bucket-owner', account, '--output', 'json'),
                    tr('S3 bucket {0} must belong to account {1} and be in {2}. AWS can return null for us-east-1 or EU for eu-west-1.',
                       values[key], account, region),
                ) for key, _ in fields],
                source=(tr('In Amazon S3 → General purpose buckets, copy the bucket names for this deployment from the Name column.'),),
                lookup=lookup,
            ))

        if manual_entry:
            manual()
        else:
            self.resource('buckets', discover, manual)

    def select_software_bucket(self, key, title, region, account, excluded):
        from software_deployment import verify_bucket_region

        def describe(row):
            return f'{row["Name"]} · {row["BucketRegion"]}' if row.get('BucketRegion') else row['Name']

        current = {'Name': self.state[key]} if self.state.get(key) else None
        while True:
            row = self.ui.choose(title, lambda: s3_bucket_choices(self.aws, excluded=excluded, region=region, ui=self.ui),
                                 describe, lambda bucket: bucket['Name'], current, announce_selection=False, require_selection=True,
                                 empty_text=(tr('No matching bucket in {0}. Refresh or supply an existing bucket in this Region.', region)
                                             if vars(self).get('delivery') else
                                             tr('No matching bucket is listed in {0}. Enter an existing bucket name, or go back to have the wizard create dedicated buckets.', region)))
            name = row['Name']
            try:
                verify_bucket_region(self.aws.read, region, account, name)
            except AWSReadError as error:
                if error.code in ('NoSuchBucket', 'NotFound', '404'):
                    self.ui.show_error(tr('Could not use S3 bucket {0}', name),
                                       SetupError(tr('AWS could not find the selected bucket.'),
                                                  recovery=(tr('Refresh the bucket list and select a different bucket.'),)))
                    continue
                self.state[key] = name
                raise
            except SetupError as error:
                self.ui.show_error(tr('Could not use S3 bucket {0}', name), error,
                                   recovery=(tr('Select a bucket in {0}.', region),))
            else:
                self.state[key] = name
                self.ui.show(tr('\nSelected: {0}', f'{name} · {region}'))
                return

    def verify_software_storage(self):
        from deployment_preparation import PreparationError, kube_check_category, verify_eks_api
        from eks import get_kubernetes, kubectl, metadata_storage_issue, update_kubeconfig, verify_metadata_storage

        cluster = self.state['eks']
        region = self.state['home']['region']
        namespace = self.state['namespace']
        zones = len(self.state['subnets'])
        wal = self.state['software_fs']
        if wal == 'fsx':
            self.ui.explain(tr('Kafka uses an existing volume claim backed by FSx for NetApp ONTAP. The claim must be dedicated to Kafka, allow ReadWriteMany, and be Bound in namespace {0}. Ask the EKS storage administrator to prepare it if needed.', namespace))
        claim_lookup = update_kubeconfig(region, cluster) + ' && ' + kubectl(cluster, '-n', namespace, 'get', 'pvc')
        title = tr('Storage class for Kafka metadata')
        self.ui.explain(tr('Kafka saves cluster information, such as topic definitions, on an EBS disk. A Kubernetes StorageClass tells EKS how to create that disk.'))
        if wal == 'ebs':
            from software_deployment import EBS_WAL_SIZE

            self.ui.explain(tr('Kafka also uses this storage class to create a separate {0} EBS WAL disk for every Kafka node.', EBS_WAL_SIZE))

        def discover():
            with tempfile.TemporaryDirectory() as temp:
                config = Path(temp) / 'kubeconfig'
                env = verify_eks_api(region, cluster, kubeconfig_path=config)
                kube = ['kubectl', '--kubeconfig', str(config), '--context', cluster['arn']]
                get = partial(get_kubernetes, kube, env, namespace)
                listed = True
                try:
                    result = get('storageclass', namespaced=False)
                    rows = result.get('items') if isinstance(result, dict) else None
                    if not isinstance(rows, list) or any(
                        not isinstance(row, dict) or not isinstance(row.get('metadata'), dict)
                        or not isinstance(row['metadata'].get('name'), str) for row in rows
                    ):
                        raise PreparationError('The Kubernetes API returned an invalid StorageClass list.')
                except PreparationError as error:
                    if kube_check_category(error) != 'kube_access':
                        raise
                    listed = False
                    self.ui.explain(tr('This Kubernetes identity cannot list storage classes. You can enter a name for the wizard to check.'))
                    rows = []
                    for name in dict.fromkeys((self.state.get('software_metadata_class'), 'gp3')):
                        if name:
                            try:
                                item = get('storageclass', name, namespaced=False, optional=True)
                            except PreparationError as denied:
                                if kube_check_category(denied) != 'kube_access':
                                    raise
                            else:
                                if item:
                                    rows.append(item)
                compatible = [row for row in rows if not metadata_storage_issue(row, zones)]
                if rows and not compatible:
                    self.ui.explain(tr('The listed storage classes do not meet the EBS requirements for this Kafka deployment.'))
                while True:
                    choice = self.choose_metadata_storage_class(compatible, discovered=listed)
                    if choice == 'create':
                        self.plan_metadata_storage_class()
                        break
                    if choice == 'manual':
                        def checked_name(value):
                            name = self.metadata_storage_class_input(value)
                            verify_metadata_storage(get, name, zones)
                            return name

                        name = self.manual_input(
                            title, self.existing_metadata_storage_class(), checked_name,
                            lookup=update_kubeconfig(region, cluster) + ' && ' + kubectl(cluster, 'get', 'storageclasses'),
                        )
                    else:
                        name = choice.removeprefix('class:')
                        try:
                            verify_metadata_storage(get, name, zones)
                        except SetupError as error:
                            self.ui.show_error(tr('Could not use storage class {0}', name), error)
                            compatible = [row for row in compatible if row['metadata']['name'] != name]
                            continue
                    self.state.update(software_metadata_class=name, software_metadata_class_source='existing')
                    break
                if wal == 'fsx':
                    self.state['software_pvc'] = self.choose_software_ontap_claim(get, claim_lookup)

        def manual():
            target = update_kubeconfig(region, cluster)
            if self.choose_metadata_storage_class(()) == 'create':
                self.plan_metadata_storage_class()
                fields = []
                lookup = None
            else:
                fields = [('metadata_class', title, self.existing_metadata_storage_class(), self.metadata_storage_class_input)]
                lookup = target + ' && ' + kubectl(cluster, 'get', 'storageclasses')
            commands = []
            if wal == 'fsx':
                pvc = self.choose_software_ontap_claim(None, claim_lookup)
                self.state['software_pvc'] = pvc
                claim = kubectl(cluster, '-n', namespace, 'get', 'pvc', pvc)
                volume = kubectl(cluster, 'get', 'pv')
                commands.extend((
                    VerificationCommand(target + ' && ' + claim + ' -o json',
                                        tr('Verify that PVC {0}/{1} is Bound and includes ReadWriteMany in its access modes.',
                                           namespace, pvc)),
                    VerificationCommand(
                        target + f' && volume=$({claim} -o jsonpath={{.spec.volumeName}})'
                        f' && test -n "$volume" && {volume} "$volume" -o json',
                        tr('Verify that the volume bound to the PVC uses csi.trident.netapp.io as its CSI driver.'),
                    ),
                ))

            def checks(values):
                if not fields:
                    return commands
                name = values['metadata_class']
                expected = tr('Verify that StorageClass {0} uses the EBS CSI driver.', name)
                if zones > 1:
                    expected += ' ' + tr('Verify that volumeBindingMode is WaitForFirstConsumer for a multi-AZ deployment.')
                return [VerificationCommand(target + ' && ' + kubectl(cluster, 'get', 'storageclass', name, '-o', 'json'),
                                            expected), *commands]

            if fields or commands:
                values = self.manual_fields(tr('Kafka Kubernetes storage'), fields, (
                    tr('Run these commands where you can reach EKS and have read access to the selected storage resources.'),
                ), checks, lookup=lookup)
                if fields:
                    self.state.update(software_metadata_class=values['metadata_class'], software_metadata_class_source='existing')
            else:
                self.state.get('manual_confirmations', {}).pop(tr('Kafka Kubernetes storage'), None)

        if self.manual_enabled('eks') or self.state.get('eks_access_handoff') == cluster['arn']:
            manual()
        else:
            self.resource('storage', discover, manual, read_errors=(PreparationError,),
                          failure=tr('Could not read Kubernetes storage for this step'))

    def choose_metadata_storage_class(self, compatible, *, discovered=False):
        if self.state.get('resource_strategy') == 'create':
            return 'create'
        classes = {row['metadata']['name']: row for row in compatible}
        current = self.state.get('software_metadata_class')
        names = sorted(classes)
        gp3 = [name for name in names if classes[name].get('parameters', {}).get('type') == 'gp3']
        defaults = [name for name in names if classes[name]['metadata'].get('annotations', {}).get(
            'storageclass.kubernetes.io/is-default-class') == 'true']
        recommended = ('gp3' if 'gp3' in gp3 else gp3[0] if len(gp3) == 1 else
                       defaults[0] if len(defaults) == 1 else names[0] if len(names) == 1 else None)
        options = [(f'class:{name}', tr('Use {0} (recommended)', name) if name == recommended
                    else tr('Use {0}', name)) for name in names]
        create = tr('Create a dedicated gp3 storage class at deployment')
        if discovered and not names:
            create = tr('{0} (recommended)', create)
        if not vars(self).get('delivery'):
            options.append(('create', create))
        options.append(('manual', tr('Enter an existing storage class name')))
        if self.state.get('software_metadata_class_source') == 'create':
            default = 'create'
        elif current in classes or recommended:
            default = f'class:{current if current in classes else recommended}'
        else:
            default = 'create' if not current and not names else 'manual'
        if vars(self).get('delivery') and default == 'create':
            default = 'manual'
        if recommended:
            self.ui.explain(tr('The wizard verified the EBS driver and volume binding mode for {0}.', recommended))
        return self.option(tr('How should Kafka’s metadata disk be configured?'), options, default, single=True)

    def existing_metadata_storage_class(self):
        if self.state.get('software_metadata_class_source') != 'create':
            return self.state.get('software_metadata_class')
        return None

    @staticmethod
    def metadata_storage_class_input(value):
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', value):
            raise SetupError(tr('Enter an existing StorageClass name, using lowercase letters, digits, periods or hyphens.'))
        return value

    def plan_metadata_storage_class(self):
        from deployment_layout import bundle_root
        from software_deployment import METADATA_CLASS_YAML, metadata_class_name

        if vars(self).get('delivery') and self.state.get('resource_strategy') != 'create':
            raise SetupError(tr('Choose an existing EBS storage class or ask your administrator to prepare one first.'))
        name = metadata_class_name(self.state['software_instance'])
        self.state.update(software_metadata_class=name, software_metadata_class_source='create')
        self.ui.explain(tr('After you confirm deployment, the wizard creates storage class {0} for Kafka. It uses encrypted gp3 disks and leaves the cluster default unchanged.', name))
        if not vars(self).get('delivery'):
            self.ui.show_planned_file(bundle_root(self.directory) / METADATA_CLASS_YAML)

    def choose_software_service_account_source(self):
        self.ui.explain(tr('Reuse a dedicated Kafka service account if you have one. If you cannot create one, ask an administrator to prepare it. You can still finish configuration.'))
        self.state['software_service_account_source'] = self.option(tr('How should you prepare the Kafka service account?'), [
            ('create', tr('Let the wizard create the account at deployment (recommended)')),
            ('existing', tr('Use an existing account or prepare one with your administrator')),
        ], self.state.get('software_service_account_source'))
        return self.state['software_service_account_source']

    def software_identity(self):
        if self.state.get('resource_strategy') == 'create':
            from eks_identity import assign
            self.binding('cluster')
            assign(self.state, 'cluster')
            return
        self.ui.explain(tr('Kafka Pods use a Kubernetes service account to access AWS. Use an account dedicated to this deployment.'))
        from deployment_layout import bundle_root
        from eks import SERVICE_ACCOUNT_YAML, workload_identity_trust, workload_trust_matches
        from software_deployment import (IDENTITY_EXECUTION_POLICY, IDENTITY_PREPARATION, kafka_iam_policy,
                                         software_role_name)

        if 'software_service_account_source' not in self.state:
            self.choose_software_service_account_source()
        state = self.state
        evidence = state.get('automq-eks_evidence', {})
        if evidence.get('clusterArn') == state['eks']['arn'] and 'daemonsets' in evidence:
            agent = next((row for row in evidence['daemonsets'].get('items', [])
                          if row['metadata']['name'] == 'eks-pod-identity-agent'), {})
            if not agent.get('status', {}).get('numberReady', 0):
                self.ui.explain(tr('The EKS check did not find a ready Pod Identity Agent. Prepare the agent before deploying with Pod Identity, or choose IRSA if your cluster has an IAM OIDC provider.'))
        self.binding('cluster')
        account, region, cluster = state['account'], state['home']['region'], state['eks']
        namespace, service_account = state['namespace'], state['service_account']
        method = state['cluster_binding']
        expected = workload_identity_trust(account, namespace, service_account, method,
                                           cluster_arn=cluster['arn'],
                                           issuer=cluster.get('identity', {}).get('oidc', {}).get('issuer'))
        prefix = f'arn:aws:iam::{account}:role/'
        name = software_role_name(state['software_instance'])
        role_title = tr('Existing Kafka workload IAM role ARN')
        root = bundle_root(self.directory)
        self.ui.show_planned_file(root / 'iam' / 'cluster-trust-policy.json')
        self.ui.show_planned_file(root / 'iam' / 'cluster-permissions.json')
        self.ui.explain(tr('Kafka uses this AWS role to read and write its two S3 buckets. The role must trust service account {0}/{1} in EKS cluster {2}.',
                           namespace, service_account, cluster['name']))

        def parse(raw):
            if not re.fullmatch(re.escape(prefix) + r'(?:[A-Za-z0-9+=,.@_/-]+/)?[A-Za-z0-9+=,.@_-]+', raw):
                raise SetupError(tr('Enter the full ARN of an IAM role in AWS account {0}.', account))
            return raw

        def lookup():
            return aws_command(region, 'iam', 'list-roles', '--query', 'Roles[].[RoleName,Arn]', '--output', 'table')

        def read_role(arn):
            return self.aws.read('iam', 'get-role', '--role-name', arn.rsplit('/', 1)[-1])['Role']

        def verify(arn, role):
            if role.get('Arn') != arn or not workload_trust_matches(role, expected):
                raise SetupError(tr('IAM role {0} does not have recognizable trust for {1}/{2} using the selected identity method.',
                                    arn, namespace, service_account),
                                 recovery=(tr('Choose a dedicated role, or ask your IAM administrator to compare the role with the trust policy the wizard saves.'),))
            state.get('manual_confirmations', {}).pop(role_title, None)
            return arn

        native = vars(self).get('delivery')
        instructions = (tr('Ask your administrator for the ARN of a role that trusts this Kafka service account.') if native else
                        tr('In AWS IAM → Roles, open the Kafka role and copy its ARN from Summary. If you have no role, go back and let the wizard prepare a dedicated role.'),)
        denied = {'AccessDenied', 'AccessDeniedException', 'UnauthorizedOperation'}

        def checked(arn):
            try:
                return verify(arn, read_role(arn))
            except AWSReadError as error:
                if error.code not in denied:
                    raise
                self.ui.explain(tr('This AWS identity cannot read the role. Ask an IAM administrator to run the check shown next.'))
                return manual_role(arn)

        def manual():
            default = state.get('software_role') if not state.get('software_create_role') else None
            if self.manual_enabled('iam'):
                return manual_role(default)
            self.show_input_source(instructions, lookup())
            return self.manual_input(role_title, default, lambda raw: checked(parse(raw)),
                                     source=instructions, lookup=lookup())

        def manual_role(default):
            return self.manual_fields(role_title, [('arn', role_title, default, parse)], (), lambda values: [
                VerificationCommand(aws_command(region, 'iam', 'get-role', '--role-name', values['arn'].rsplit('/', 1)[-1],
                                                '--query', 'Role.{Arn:Arn,Trust:AssumeRolePolicyDocument}'),
                                    tr('Confirm the role ARN and compare its trust with the Kafka trust policy saved under iam. Confirm the permissions cover both Kafka S3 buckets.')),
            ], source=instructions, lookup=lookup())['arn']

        create_choice = ('create', tr('Prepare a dedicated Kafka IAM role (recommended)'))
        manual_choice = ('manual', tr('Enter an existing IAM role ARN'))
        options = [] if native else [create_choice]
        if not self.manual_enabled('iam'):
            options.append(('list', tr('Find an existing role that trusts this Kafka service account')))
        options.append(manual_choice)
        default = 'manual' if state.get('software_role') and not state.get('software_create_role') else 'create'
        if native:
            default = 'manual' if self.manual_enabled('iam') else 'list'
            self.ui.explain(tr('Use an existing role. Your administrator controls its permissions and service account binding.'))
        # Policy inspection belongs in the step's summary, not among role sources.
        if 'summary' in self.ui.step_views:
            self.ui.step_views['summary'].extend([
                '', 'cluster-trust-policy.json', *json.dumps(expected, indent=2).splitlines(),
                '', 'cluster-permissions.json',
                *json.dumps(kafka_iam_policy(state['data_bucket'], state['software_ops_bucket']), indent=2).splitlines(),
            ])
            self.ui.explain(tr('Open the summary to review the Kafka trust and permissions policies.'))
        source = self.option(tr('How should Kafka get its AWS role?'), options, default, single=True)
        if source == 'list':
            def candidates():
                try:
                    roles = read_aws_list(self.aws, 'iam', 'list-roles', 'Roles',
                                          required={'RoleName': str, 'Arn': str})
                except AWSReadError as error:
                    if error.code not in denied:
                        raise
                    self.ui.explain(tr('The current AWS identity could not read IAM roles. Ask your administrator for the role ARN.')
                                    if native else tr('The current AWS identity could not read IAM roles. Use a known role ARN, or let the wizard prepare a dedicated role.'))
                    return []
                def reason(role):
                    if not role['Arn'].startswith(prefix):
                        return tr('Role outside the selected account')
                    match = workload_trust_matches(role, expected)
                    if match is None:
                        return tr('Trust policy unavailable · verify the ARN manually')
                    if not match:
                        return tr('Workload trust does not match')
                return inventory(self.ui, roles, reason)

            def discover():
                roles = candidates()
                if not roles:
                    self.ui.explain(tr('Ask your administrator for the ARN of a role that trusts this Kafka service account.')
                                    if native else tr('No existing role with matching Kafka trust was found. You can prepare a dedicated role or enter an ARN an administrator provides.'))
                    choice = self.option(tr('No matching Kafka IAM role was found'),
                                         [manual_choice] if native else [create_choice, manual_choice], single=True)
                    return (prefix + name, True) if choice == 'create' else (manual(), False)
                selected = self.ui.choose(tr('Select an existing Kafka IAM role'), lambda: roles,
                                          lambda row: row['Arn'], lambda row: row['Arn'],
                                          refresh=False, require_selection=True)
                return checked(selected['Arn']), False

            arn, create = self.resource('iam', discover, lambda: (manual(), False))
        elif source == 'manual':
            arn, create = manual(), False
        else:
            arn, create = prefix + name, True
        if native and create:
            raise SetupError(tr('Enter a prepared role ARN or ask your administrator to create the role and review its trust policy.'))
        state.update(software_role=arn, software_create_role=create, software_identity_reviewed=True)
        if create:
            state.get('manual_confirmations', {}).pop(role_title, None)
        if create:
            self.ui.explain(tr('The wizard will create {0} after you confirm deployment. You can also send the IAM preparation folder to an AWS administrator to run this step.', arn))
        else:
            self.ui.explain(tr('Ask your IAM administrator to review this role against the saved trust and permissions policies. The deployment uses the role with its current IAM policies.'))
        if native:
            return
        self.ui.show_planned_file(root / 'iam' / IDENTITY_PREPARATION)
        self.ui.show_planned_file(root / 'iam' / IDENTITY_EXECUTION_POLICY)
        if state['software_service_account_source'] == 'existing':
            self.ui.show_planned_file(root / SERVICE_ACCOUNT_YAML)

    def software_review(self):
        self.ui.explain(tr('Check the EKS cluster, namespace and storage before saving. Saving the plan does not install Kafka.'))
        from software_deployment import deploy_software, export_software, software_summary
        for line in software_summary(self.state):
            self.ui.explain('• ' + line)
        self.ui.confirm(tr('Save this Kafka deployment plan?'))
        if vars(self).get('delivery'):
            self.software_exit = self.delivery(self, self.state['home']['softwareVersion'])
            return
        from native_terraform_handoff import save_review_handoff
        save_review_handoff(self.ui, self.directory, self.state,
                            kafka_version=self.state["home"]["softwareVersion"])
        export_software(self.directory, self.state)
        self.configuration_exported()
        self.software_exit = deploy_software(self.ui, self.directory, offer_export=True)
