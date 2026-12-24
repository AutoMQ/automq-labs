"""AWS Console and Kafka configuration workflow."""
import ipaddress
import json
import math
import os
import re
import shlex
import unicodedata
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from console import CONSOLE_EC2_INSTANCE_TYPE, PUBLIC_EC2_MODES
from handoff import show_deployment_handoff
from i18n import tr
from candidate_filter import inventory, security_groups, subnet_reason
from option_details import recommendation_label, wal_options
from deployment_layout import bundle_root, section_directory
from setup import Wizard
from core import AWSReadError, Back, ManualEntry, RetryNode, SetupError, aws_command, name_of, write_private, validate_network, validate_vpc
from manual_resource_values import (bucket_name, dns_name, ec2_id, hosted_zone_id, https_endpoint,
                                    integer_at_least, ipv4_cidr, nonempty_name, pattern)
from manual_verification import VerificationCommand
from model import MAX_NODE_COUNT, TARGET_UTILIZATION, cluster_version, estimated_node_count, filesystem, filesystem_peak_limit, listeners
from wizard_diagnostics import record_named_choice
from progress import ReportingAWS, operation
from resources import read_aws_list
from software_flow import SoftwareFlow, SOFTWARE_STEPS
import resource_strategy as resources_plan

EKS_TAINT_EFFECTS = {'NO_SCHEDULE': 'NoSchedule', 'NO_EXECUTE': 'NoExecute', 'PREFER_NO_SCHEDULE': 'PreferNoSchedule'}


def valid_managed_nodegroup_taints(taints):
    return isinstance(taints, list) and all(
        isinstance(taint, dict) and isinstance(taint.get('key'), str)
        and isinstance(taint.get('value', ''), str)
        and isinstance(taint.get('effect'), str) and taint['effect'] in EKS_TAINT_EFFECTS
        for taint in taints
    )


class AWSWizard(SoftwareFlow, Wizard):
    # Keep retired steps in the node sequence so existing checkpoints can resume.
    RETIRED_NODES = frozenset({'payment', 'payment_term'})
    NODE_TITLES = {
        'console_choice': 'Choose a deployment method', 'home': 'Get the Console installation command', 'context': 'Choose VPC',
        'cluster_name': 'AutoMQ Kafka cluster name', 'description': 'Kafka cluster description', 'deployment': 'Kafka cluster deployment',
        'eks_target': 'EKS cluster for Kafka',
        'layout': 'Kafka cluster availability zones', 'sizing': 'Kafka cluster sizing', 'network': 'Kafka node subnets',
        'peak': 'Kafka peak write rate', 'read_peak': 'Kafka peak read rate', 'wal': 'Kafka write-ahead log (WAL)', 'fs_type': 'Kafka WAL file system',
        'instance_type': 'Kafka node instance type', 'payment': 'Kafka EC2 purchase option', 'payment_term': 'Kafka EC2 reservation term',
        'client_network': 'Kafka client network', 'transport': 'Kafka transport', 'authentication': 'Kafka authentication',
        'dns_mode': 'Kafka DNS mode', 'dns': 'Kafka DNS resources', 'certificate': 'Server certificate',
        'private_key': 'Server private key', 'client_ca': 'CA bundle for Kafka TLS',
        'schema': 'Schema Registry', 'metrics_mode': 'Kafka metrics export', 'metrics_target': 'Kafka metrics destination',
        'custom_tags': 'Custom tags', 'workload_namespace': 'Kafka Kubernetes namespace', 'workload_serviceaccount': 'Kafka Kubernetes service account', 'eks_capacity': 'EKS capacity for Kafka',
        'lb_subnets': 'Kafka NLB subnets', 'eks_prerequisites': 'EKS checks for Kafka', 'eks_schedule': 'Kafka Pod placement',
        'data_bucket': 'Kafka data bucket', 'cluster_sg': 'Cluster security group',
        'fs_subnets': 'EFS mount target subnets', 'fs_sg': 'WAL file system security group',
        'console_subnet': 'Console subnet',
        'console_source': 'Console network access', 'console_sg': 'Console security group',
        'console_key': 'Console SSH key pair', 'console_eks': 'EKS cluster for Console', 'console_eks_subnets': 'Console node subnets on EKS',
        'console_web': 'Console Web UI access',
        'console_storage': 'Console data storage',
        'console_password': 'Console initial admin password', 'service_access': 'AWS network access for Console and Kafka',
        'cluster_binding': 'AWS identity for Kafka on EKS', 'cluster_identity': 'Kafka cluster IAM role',
        'console_binding': 'AWS identity for Console on EKS', 'console_identity': 'Console IAM role',
        'review': 'Review and prepare the deployment',
    }

    NODE_PURPOSES = {
        'console_choice': (
            'AutoMQ Console is the web interface in your AWS account for managing Kafka clusters.'
        ),
        'home': 'The installation command identifies your AutoMQ Cloud environment and AWS Region. The wizard reads it here without running it.',
        'context': 'Choose the virtual private cloud (VPC) where Kafka will run. The wizard uses it to narrow down the subnet choices.',
        'cluster_name': (
            'Pick a name you can recognize in Console and on the AWS resources for this cluster. For example, orders-test.'
        ),
        'description': (
            'Add a note for teammates, such as the application or team using this cluster. Leave it blank to skip.'
        ),
        'deployment': '• EC2 · Run Kafka on virtual machines.\n• EKS · Run Kafka as Pods in an existing Kubernetes cluster.',
        'layout': (
            'An Availability Zone (AZ) is an isolated location within an AWS Region. Each zone you use needs '
            'its own subnet.'
        ),
        'network': (
            'Kafka nodes get their private IP addresses from these subnets. Make sure each subnet has enough '
            'free addresses.'
        ),
        'sizing': (
            '• First trial · Start with three nodes if you have no traffic estimates.\n'
            '• Existing workload · Size the cluster using peak read and write rates.'
        ),
        'peak': (
            'Add the data all producers send in the same peak second. For example, 10 and 20 MiB/s together '
            'give 30 MiB/s. This helps size the cluster and any WAL file system.'
        ),
        'read_peak': (
            '• Normal reads · Add all consumer groups at peak time. Two groups reading 20 MiB/s each total 40 MiB/s.\n'
            '• Replay · Enter only extra traffic that overlaps the peak.'
        ),
        'wal': (
            'AutoMQ records incoming messages in a write-ahead log (WAL) before moving them into long-term '
            'storage in S3. Choose where to keep that log.'
        ),
        'fs_type': (
            'The wizard uses your peak write rate to estimate how many file systems you need and how much data '
            'each must handle per second.'
        ),
        'instance_type': (
            'Each Kafka node uses this EC2 instance type. Choose one that provides enough CPU and memory and is'
            ' offered in every selected zone.'
        ),
        'client_network': (
            'Use the network your producers and consumers connect from. Its address ranges determine who can '
            'reach the Kafka client ports.'
        ),
        'transport': (
            'TLS encrypts data in transit. Plaintext does not. If you enable both, clients can connect on '
            'separate ports.'
        ),
        'authentication': (
            'Choose how Kafka checks client identity. The available methods depend on the transport you just '
            'selected.'
        ),
        'dns_mode': 'DNS translates Kafka hostnames into IP addresses for clients.',
        'dns': 'A hosted zone stores the DNS records for the cluster. Check that it covers the domain your Kafka clients will use.',
        'certificate': (
            'Clients use this certificate to check that the Kafka server they reach matches the private DNS '
            'name.'
        ),
        'private_key': (
            'Use the private key that matches the server certificate. Enter only its file path. Never paste the key.'
        ),
        'client_ca': (
            'A certificate authority (CA) bundle lists trusted issuers. For mutual TLS, include the CAs that '
            'signed the client certificates.'
        ),
        'schema': (
            'Schema Registry stores descriptions of Kafka message formats for producers and consumers.'
        ),
        'metrics_mode': (
            'Kafka can send metrics to your monitoring service using Prometheus Remote Write.'
        ),
        'metrics_target': (
            'Use the Remote Write URL from your monitoring service, not the URL you use to view dashboards.'
        ),
        'custom_tags': (
            'Tags such as team or project help you find this cluster’s AWS resources. Skip this step if you do not need extra tags.'
        ),
        'eks_target': 'Kafka Pods run on worker nodes in the selected EKS cluster. Check the cluster name and VPC together.',
        'workload_namespace': 'A namespace groups this deployment’s Kubernetes resources. Use the namespace your team has set aside for Kafka.',
        'workload_serviceaccount': (
            'Kafka Pods use a Kubernetes service account to access AWS resources such as S3. It belongs to the namespace you just chose.'
        ),
        'eks_capacity': (
            'A managed node group provides existing worker nodes. With Karpenter, the NodePool sets the types '
            'and limits of nodes it can provision for Kafka.'
        ),
        'lb_subnets': (
            'These subnets host the Network Load Balancer (NLB) that clients connect to. Check DNS and routing '
            'from the client network.'
        ),
        'eks_prerequisites': 'Check that EKS can schedule Kafka Pods and provide the networking and storage they need. Ask the cluster administrator for any checks you cannot run.',
        'eks_schedule': (
            'Kubernetes uses these rules to place Kafka Pods on eligible nodes. Match the labels and taints on '
            'the node group or NodePool.'
        ),
        'data_bucket': 'Kafka writes messages and metadata to this S3 bucket. If you supply a bucket, use one dedicated to Kafka in the deployment Region.',
        'cluster_sg': (
            'Security groups control traffic to Kafka on EC2. Check the client address ranges and ports below '
            'against your application’s connection settings.'
        ),
        'fs_subnets': (
            'Kafka reaches EFS through a mount target in each zone. Choose one subnet per Kafka zone for those '
            'mount targets.'
        ),
        'fs_sg': (
            'Kafka nodes need to reach the shared file system to write the WAL. Check that the file system’s '
            'security group allows those connections.'
        ),
        'console_subnet': (
            'Console and Kafka share a VPC. Identify the subnet for Console so you can check its access to AWS services separately from Kafka.'
        ),
        'console_source': (
            'Enter the IPv4 network range (CIDR) administrators connect from. They need SSH on TCP 22 and the '
            'private Console web page on TCP 8080.'
        ),
        'console_sg': (
            'This group controls access to the Console instance. Check the management addresses you selected, '
            'separately from Kafka client access.'
        ),
        'console_key': (
            'Keep the private key. Terraform checks the EC2 host key and delivers the initial settings over SSH.'
        ),
        'console_eks': (
            'Console runs alongside Kafka in the same EKS cluster. Allow room for the Console Pod and a volume '
            'for its data.'
        ),
        'console_eks_subnets': (
            'Select the subnets of the worker nodes that can run Console. This determines which zones the '
            'Console Pod can use.'
        ),
        'console_web': 'Choose how administrators will open Console. For private access, their machines must be able to resolve and reach the address.',
        'console_storage': 'Choose storage for Console data. Kafka messages stay in S3.',
        'console_password': 'This account is for the Console web interface. Kafka clients use separate credentials.',
        'service_access': (
            'Check each subnet’s route to S3 and how it reaches other AWS services. A listed endpoint alone '
            'does not prove connectivity.'
        ),
        'cluster_binding': (
            'Choose how to link the Kafka service account to an AWS role. Check which method your EKS cluster '
            'supports.'
        ),
        'cluster_identity': (
            'This IAM role lets Kafka read and write its S3 bucket and use the other AWS services you selected.'
        ),
        'console_binding': 'Link the Console service account to its own AWS role. This is separate from the role used by Kafka Pods.',
        'console_identity': (
            'Console uses this IAM role to prepare and manage Kafka resources in AWS. Review it separately from Kafka’s data access.'
        ),
        'review': (
            'Check the target account, Region, cluster settings and required permissions. If an administrator '
            'will deploy, share the reviewed files and instructions.'
        ),
    }

    # Keep overviews that guide a choice or state a constraint at normal emphasis.
    NODE_BACKGROUND_OVERVIEWS = frozenset({
        'console_choice', 'home', 'context', 'cluster_name', 'wal', 'fs_type', 'instance_type',
        'dns', 'certificate', 'private_key', 'metrics_target', 'eks_target', 'workload_namespace',
        'workload_serviceaccount', 'eks_capacity', 'eks_prerequisites', 'data_bucket', 'console_subnet',
        'console_eks', 'console_password', 'service_access',
    })

    def console_choice(self):
        # Keep these labels compact so all three choices remain visible even on a narrow terminal.
        options = [('new', tr('Install a new Console (recommended for first setup)')),
                   ('existing', tr('Use an existing Console (team-managed)'))]
        if vars(self).get('delivery') and self.state.get('instance_configs'):
            options = [row for row in options if row[0] != 'existing']
        if 'software_target' in self.nodes:
            self.ui.explain('• ' + tr('If your team already runs Kubernetes and Helm, you can deploy directly to EKS and manage upgrades and scaling yourself.'))
            options.append(('software', tr('Deploy to EKS without Console')))
        else:
            self.ui.explain(tr('If you need a Console, choose Install a new Console.'))
        current = next((row for row in options if row[0] == self.state.get('console_mode')), options[0])
        while True:
            mode, label = self.ui.choose(tr('How do you want to deploy AutoMQ?'), lambda: options,
                                         lambda row: row[1], lambda row: row[0], current,
                                         refresh=False, announce_selection=False)
            if mode != 'software':
                break
            if self.ui.confirm_dialog(
                tr('Deploy Kafka without Console?'),
                tr('This option is for advanced teams that need extensive control over how they deploy and manage Kafka '
                   'and are familiar with Helm and Kubernetes.\n\n'
                   'You deploy Kafka to EKS with Helm. Your team handles upgrades, scaling, monitoring and access '
                   'policies, which increases your operations and governance costs.\n\n'
                   'If you want a managed experience with less day-to-day work, go back and install AutoMQ Console '
                   'or use an existing Console.'),
                accept=tr('Continue to EKS configuration'),
                decline=tr('Back to choices'),
            ):
                self.state['deploy_type'] = 'K8S'
                break
        self.state['console_mode'] = mode
        self.ui.explain(tr('\nSelected: {0}', label))

    def enable_configuration_modes(self):
        super().enable_configuration_modes()
        if vars(self).get('delivery'):
            self.NODE_TITLES['resource_strategy'] = 'Dedicated deployment resources'
            self.nodes.insert(self.nodes.index('dns'), 'resource_strategy')
        for node, (before, title) in SOFTWARE_STEPS.items():
            self.NODE_TITLES[node] = title
            self.nodes.insert(self.nodes.index(before), node)

    def eks_first(self):
        return self.state.get('configuration_mode') == 'automatic' and self.state.get('deploy_type') == 'K8S'

    def step_text(self, node):
        if node == 'console_eks_subnets' and self.local_console_placement():
            return self.NODE_TITLES[node], tr('Choose one subnet to set the zone for the Console Pod. If you choose EFS for Console storage later, you can add zones.')
        if node == 'context' and self.eks_first():
            return self.NODE_TITLES['eks_target'], 'Choose an existing EKS cluster in this Region. The wizard checks its VPC and DNS settings.'
        if node == 'console_key' and resources_plan.source(self.state, 'console.ssh.source') == 'create':
            return 'Console EC2 image', 'Enter the Amazon Linux image for Console. The operator generates the SSH key locally at deployment.'
        return super().step_text(node)

    def show_step(self, node):
        if node == 'fs_subnets' and self.efs_default_subnets():
            return False
        if node == 'fs_sg' and resources_plan.eks_efs(self.state):
            return True  # May require a source choice or a return to EKS checks.
        return not resources_plan.automatic(self, node)

    def resource_strategy(self):
        resources_plan.select_strategy(self)

    def node_enabled(self, node):
        if node == 'eks_target' and self.eks_first():
            return False
        if node == 'resource_strategy':
            return self.state.get('console_mode') in ('new', 'existing')
        if node in self.RETIRED_NODES:
            return False
        s = self.state
        if node in SOFTWARE_STEPS:
            return s.get('console_mode') == 'software' and (
                node != 'software_client_security' or s.get('software_protocol') in ('SSL', 'SASL_SSL'))
        if s.get('console_mode') == 'software':
            return self.software_step_enabled(node)
        if s.get('resource_strategy'):
            if node in ('schema', 'custom_tags'):
                return False
            if node in ('metrics_mode', 'metrics_target'):
                # Older sessions can finish an in-progress destination or go
                # back to the method. New edits complete both in one transaction.
                return s.get('metrics_auth', 'off') != 'off' and not s.get('metrics')
        eks = s.get('deploy_type') == 'K8S'
        new = s.get('console_mode') == 'new'
        from certificates import using_test_tls
        local_test_tls = node in ('private_key', 'client_ca') and using_test_tls(s)
        rules = {'peak': s.get('sizing_mode') == 'plan', 'read_peak': s.get('sizing_mode') == 'plan',
                 'fs_type': s.get('wal') == 'FSWAL', 'fs_subnets': s.get('wal') == 'FSWAL' and s.get('filesystem', {}).get('fileSystemType') == 'EFS_PROVISIONED',
                 'fs_sg': s.get('wal') == 'FSWAL', 'instance_type': not eks, 'client_network': not eks,
                 'certificate': s.get('dns_mode') == 'private' and 'tls' in s.get('transport', []),
                 'private_key': not local_test_tls and s.get('dns_mode') == 'private' and 'tls' in s.get('transport', []),
                 'client_ca': not local_test_tls and ('mtls' in s.get('auth', []) or
                              (s.get('dns_mode') == 'private' and 'tls' in s.get('transport', []))),
                 'metrics_target': s.get('metrics_auth') != 'off',
                 'console_eks': new and eks, 'console_eks_subnets': new and eks,
                 'console_subnet': not (new and eks),
                 'console_source': new and not eks, 'console_sg': new and not eks,
                 'console_key': new and not eks, 'console_password': new, 'console_web': new, 'console_storage': new,
                 'console_binding': new and eks,
                 'cluster_sg': not eks}
        for key in ['eks_target', 'workload_namespace', 'workload_serviceaccount', 'eks_capacity', 'eks_schedule', 'lb_subnets', 'eks_prerequisites', 'cluster_binding']:
            rules[key] = eks
        return rules.get(node, True)

    def option(self, title, options, current=None, *, option_id=None, legacy_titles=(),
               require_selection=False, reselect=False, single=False, fixed_step=False, focus_first=False):
        if not options:
            self.ui.explain(tr('No compatible choices. Go back and change the previous settings.'))
            raise Back()
        planned = resources_plan.resolved(self, option_id, options)
        if planned is not None:
            return planned
        saved = self.state.setdefault('_choices', {})
        key = option_id or title
        missing = object()
        remembered = self.ui.remembered_input('option', key, saved.get(key, missing))
        if option_id and remembered is missing:
            # Stable draft > stable saved value > legacy draft > legacy saved value.
            # Canonical legacy titles precede their translations. Keep old
            # records intact, and never let them override a stable value.
            from i18n import catalog
            aliases = tuple(dict.fromkeys(
                alias for old_title in (*legacy_titles, title)
                for alias in (old_title, catalog('zh-CN').get(old_title, old_title))
            ))
            for alias in aliases:
                remembered = self.ui.remembered_input('option', alias, missing)
                if remembered is not missing:
                    break
            if remembered is missing:
                remembered = next((saved[alias] for alias in aliases if alias in saved), missing)
        preferred = current if remembered is missing else remembered
        if len(options) == 1 and (single or fixed_step):
            choice, label = options[0]
            if remembered is not missing and remembered != choice:
                self.ui.explain(tr('Your previous choice no longer applies to this configuration.'))
            self.ui.explain(tr('{0} · {1}', title, tr(label)))
            if fixed_step:
                self._fixed_step = True
            saved[key] = choice
            self.ui.remember_input('option', key, choice)
            record_named_choice(choice)
            return choice
        selected = next((row for row in options if row[0] == preferred), None)
        if selected is None and ((remembered is not missing and (option_id or vars(self).get('delivery')))
                                 or (require_selection and preferred is not None)):
            self.ui.explain(tr('Your saved selection is no longer available. Choose an available option to continue.'))
            require_selection = True
        elif selected is None and not require_selection:
            selected = options[0]
        if selected is None and focus_first and self.ui.forms:
            selected = options[0]
        if reselect:
            selected = None
        choice = self.ui.choose(title, lambda: options, lambda row: tr(row[1]), lambda row: row[0],
                                selected, refresh=False, require_selection=require_selection)[0]
        if choice not in {row[0] for row in options}:
            raise SetupError(tr('Your saved selection is no longer available. Choose an available option to continue.'))
        saved[key] = choice
        self.ui.remember_input('option', key, choice)
        record_named_choice(choice)
        return choice

    def file(self, title, current=None):
        return self.ui.file(title, current)

    def secret(self, title):
        value = self.ui.secret(title)
        while not value or any(unicodedata.category(c) == 'Cc' for c in value):
            self.ui.explain(tr('{0} must be on one line. Paste the complete value without control characters, then press Enter.', title))
            value = self.ui.secret(title)
        return value

    def multi(self, title, rows, label, current=None, count=None, fetch=None, prepare=None, prepare_label=None):
        previous=self.state.get('_multi_choices',{}).get(title)
        selected_labels = self.ui.remembered_input('multi', title, [label(row) for row in previous or ()])
        if not selected_labels and current:
            selected_labels = [label(rows[int(index) - 1]) for index in current.split(',')
                               if index.isdigit() and 1 <= int(index) <= len(rows)]
        while True:
            labels = [label(row) for row in rows]
            current = None
            if selected_labels and (count is None or count == len(selected_labels)) and all(x in labels for x in selected_labels):
                current = ','.join(str(labels.index(value) + 1) for value in selected_labels)
            elif selected_labels:
                self.ui.explain(tr("The previous selection is no longer available. Choose again."))
                selected_labels = []
            actions = []
            if fetch:
                actions.append(tr('r. Refresh resources'))
            if prepare and not vars(self).get('delivery'):
                actions.append(prepare_label or tr('c. Create a new resource'))
            manual_action = self.ui.manual_action() if self.manual_supported else None
            if manual_action:
                actions.append(manual_action)
            with self.ui.option_view(title, zip(rows, labels), actions):
                raw = self.ui.multi(title, labels, current, count, actions)
            if raw == 'm' and manual_action:
                raise ManualEntry()
            if raw == 'r' and fetch:
                rows = fetch()
                continue
            if raw == 'c' and prepare and not vars(self).get('delivery'):
                if self.ui.preparation(prepare()) == 'r' and fetch:
                    rows = fetch()
                continue
            try:
                numbers = [int(x) for x in raw.split(',')]
                if len(set(numbers)) != len(numbers) or any(x < 1 or x > len(rows) for x in numbers): raise ValueError()
                if count and len(numbers) != count: raise ValueError()
            except (ValueError, AttributeError):
                if count:
                    self.ui.explain(tr('Enter exactly {0} different numbers from the list, separated by commas, then press Enter.', count))
                else:
                    self.ui.explain(tr('Enter one or more different numbers from the list, separated by commas, then press Enter.'))
                continue
            selected = [rows[index - 1] for index in numbers]
            self.state.setdefault('_multi_choices', {})[title] = selected
            self.ui.remember_input('multi', title, [label(row) for row in selected])
            return selected

    def subnets(self, title, count=None, azs=None, min_ips=None, *, require_nat=False,
                check_selection=None, manual_checks=(), kafka_nodes=False, ip_budget=None, console_nodes=False):
        if require_nat:
            self.ui.explain(tr('EKS workload subnets need an active IPv4 default route to a public NAT gateway.'))
        return self.resource('network',
                             lambda: self.discover_subnets(title, count, azs, min_ips, require_nat=require_nat,
                                                           check_selection=check_selection, kafka_nodes=kafka_nodes, ip_budget=ip_budget,
                                                           console_nodes=console_nodes),
                             lambda: self.manual_subnets(title, count, azs, min_ips, require_nat=require_nat,
                                                         checks_to_add=manual_checks, ip_budget=ip_budget))

    @staticmethod
    def validate_subnet_zones(selected, azs):
        zone_counts = Counter(subnet['AvailabilityZone'] for subnet in selected)
        selected_zones = set(zone_counts)
        if azs and selected_zones != set(azs):
            raise SetupError(tr('The selected subnets do not cover {0}. Choose one subnet in each required availability zone: {1}.',
                                ', '.join(sorted(set(azs) - selected_zones)), ', '.join(azs)))
        if len(selected_zones) != len(selected):
            duplicates = ', '.join(sorted(zone for zone, count in zone_counts.items() if count > 1))
            raise SetupError(tr('The {0} selected subnets cover {1} availability zones.',
                                len(selected), len(selected_zones)),
                             recovery=(tr('Keep only one subnet per availability zone in {0}.', duplicates),))

    def manual_subnets(self, title, count, azs, min_ips, *, require_nat=False, checks_to_add=(), ip_budget=None):
        vpc = self.state['vpc']['VpcId']
        region = self.aws.region
        minimum = min_ips or 1
        subnet_source = tr('In Amazon VPC → Subnets, switch to {0}, filter by VPC ID {1}, and open the subnet you plan to use.', region, vpc)
        subnet_lookup = aws_command(
            region, 'ec2', 'describe-subnets', '--filters', f'Name=vpc-id,Values={vpc}',
            '--query', "Subnets[?State=='available']."
                       '[SubnetId, AvailabilityZone, AvailabilityZoneId, CidrBlock, AvailableIpAddressCount]',
            '--output', 'json',
        )
        ids = ()
        if count is None:
            selection_source = (
                subnet_source,
                tr('Copy the IDs of the subnets you plan to use and separate them with commas.'),
                'https://docs.aws.amazon.com/cli/latest/reference/ec2/describe-subnets.html',
            )
            self.show_input_source(selection_source, None)
            ids = self.manual_input(
                tr('Subnet IDs separated by commas'), None,
                lambda value: tuple(ec2_id('subnet')(item) for item in value.split(',')),
                source=selection_source,
            )
            count = len(ids)

        fields = []
        for index in range(count):
            zone = azs[index] if azs else None
            keys = (
                ('SubnetId', tr('Subnet {0} ID', index + 1), ids[index] if ids else None, ec2_id('subnet')),
                ('AvailabilityZone', tr('Subnet {0} availability zone name', index + 1), zone,
                 pattern(rf'{re.escape(region)}(?:[a-z]|(?:-[a-z0-9]+)+)', region + 'a')),
                ('AvailabilityZoneId', tr('Subnet {0} availability zone ID', index + 1), None,
                 pattern(r'[a-z0-9]+(?:-[a-z0-9]+)*-(?:az|wlz)[0-9]+', 'use1-az1')),
                ('CidrBlock', tr('Subnet {0} IPv4 CIDR', index + 1), None, ipv4_cidr),
                ('AvailableIpAddressCount', tr('Subnet {0} available IPv4 address count', index + 1), None,
                 integer_at_least(minimum)),
            )
            fields.extend((f'{index}.{key}', label, default, parse) for key, label, default, parse in keys)

        def rows(values):
            return [{key.partition('.')[2]: value for key, value in values.items() if key.startswith(f'{index}.')}
                    for index in range(count)]

        def checks(values):
            selected = rows(values)
            self.validate_subnet_zones(selected, azs)
            if ip_budget and any(r['AvailableIpAddressCount'] < ip_budget(r['SubnetId']) for r in selected):
                raise SetupError(tr('Not enough free addresses for the workloads sharing this subnet. Choose another subnet.'))
            zone_ids = {row['AvailabilityZoneId'] for row in selected}
            ids = {row['SubnetId'] for row in selected}
            if len(ids) != count or len(zone_ids) != count:
                raise SetupError(tr('Enter a different subnet and availability zone for each row.'))
            return [tr('In Amazon VPC → Subnets, select each subnet and open Details, Route table and Network ACL.'),
                    *checks_to_add]

        def commands(values):
            ids = [row['SubnetId'] for row in rows(values)]
            route_check = tr('In RouteTables, find Associations.SubnetId for each subnet. If there is no explicit association, use the table with Main set to true. Under Routes, the routes for the required destinations must be active.')
            if require_nat:
                route_check += ' ' + tr('Each workload table also needs an active 0.0.0.0/0 route with a NatGatewayId.')
            verification = [
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-subnets', '--subnet-ids', *ids, '--output', 'json'),
                    tr('In Subnets, match each SubnetId, VpcId, AvailabilityZone, AvailabilityZoneId and CidrBlock. State must be available. AvailableIpAddressCount must match your input and be at least {0}.', minimum)),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-route-tables', '--filters', f'Name=vpc-id,Values={vpc}', '--output', 'json'),
                    route_check),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-network-acls', '--filters', f'Name=vpc-id,Values={vpc}', '--output', 'json'),
                    tr('In NetworkAcls, find the ACL whose Associations contain the subnet. Under Entries, the first matching RuleNumber in each direction must have RuleAction allow for the required traffic and its replies. Ask the network team to confirm if the rules are unclear.')),
            ]
            if require_nat:
                verification.append(VerificationCommand(
                    aws_command(region, 'ec2', 'describe-nat-gateways', '--filter', f'Name=vpc-id,Values={vpc}', '--output', 'json'),
                    tr('Match the route NatGatewayId to a gateway with State available and ConnectivityType public. In the route table output, confirm the NAT subnet or regional NAT route table has an active 0.0.0.0/0 route to an Internet Gateway (igw-…).')))
            return verification

        values = self.manual_fields(title, fields, checks, commands, source=(
            subnet_source,
            tr('From each subnet’s Details tab, copy the subnet ID, availability zone name and ID, IPv4 CIDR, and available IPv4 address count. The lookup lists those five values in the same order.'),
        ), lookup=subnet_lookup)
        return [dict(row, VpcId=vpc) for row in rows(values)]

    def _suggest_eks_subnets(self, rows, count, *, nat_verified=False):
        """Suggest a single managed group across AZs. Karpenter may use different subnets."""
        from deployment_preparation import PreparationError, eligible_node_counts, nodes_per_zone
        from eks import _node_scheduling_fields, read_eks_nodes
        from endpoints import inspect_eks_subnet_nat

        cluster = self.state['eks']
        if self.state.get('eks_access_handoff') == cluster['arn']:
            return
        try:
            with operation(self.ui.show, tr('Checking available nodes for subnet recommendations'), stage='eks.ready_nodes'):
                nodes = read_eks_nodes(self.aws.region, cluster, 'eks.amazonaws.com/nodegroup')['nodes']['items']
            types = {item['type'] for item in self.instance_types_for_wal(self.instance_catalog())}
            candidates = set()
            for node in nodes:
                fields = _node_scheduling_fields(node)
                if not fields:
                    self.ui.explain(tr('Could not check Ready nodes. Verify workload placement before selecting subnets.'))
                    return
                labels = fields[0]
                name = labels.get('eks.amazonaws.com/nodegroup')
                spec = labels.get('node.kubernetes.io/instance-type')
                if name and spec in types:
                    candidates.add((name, spec))
            required = max(3, self.state.get('node_count', 3))
            minimum = nodes_per_zone(required, count)
            zones = sorted({row['AvailabilityZone'] for row in rows})
            blocked = set() if nat_verified else None
            for name, spec in sorted(candidates):
                settings = dict(nodeGroup=name, instanceType=spec, schedule={},
                                networks=[{'zone': zone} for zone in zones])
                counts = eligible_node_counts(settings, nodes)
                if sum(amount >= minimum for amount in counts.values()) < count:
                    continue
                payload = self.aws.read('eks', 'describe-nodegroup', '--cluster-name', cluster['name'], '--nodegroup-name', name)
                group = payload.get('nodegroup') if isinstance(payload, dict) else None
                if (not isinstance(group, dict) or group.get('nodegroupName') != name
                        or group.get('clusterName') != cluster['name'] or group.get('status') != 'ACTIVE'
                        or not isinstance(group.get('subnets'), list)
                        or not isinstance(group.get('scalingConfig'), dict)
                        or type(group['scalingConfig'].get('maxSize')) is not int
                        or group['scalingConfig']['maxSize'] < required):
                    continue
                if blocked is None:
                    blockers = inspect_eks_subnet_nat(self.aws, self.state['vpc']['VpcId'], [row['SubnetId'] for row in rows])
                    if any(not issue.get('subnetIds') for issue in blockers):
                        self.ui.explain(tr('Could not verify NAT routes for all candidates. The wizard will check your selection.'))
                        return
                    blocked = {subnet for issue in blockers for subnet in issue['subnetIds']}
                by_zone = {}
                for row in sorted(rows, key=lambda r: (-r['AvailableIpAddressCount'], r['SubnetId'])):
                    subnet, zone = row['SubnetId'], row['AvailabilityZone']
                    if counts[zone] >= minimum and subnet in group['subnets'] and subnet not in blocked:
                        by_zone.setdefault(zone, subnet)
                if len(by_zone) >= count:
                    choices = ', '.join(f'{zone} · {subnet}' for zone, subnet in sorted(list(by_zone.items())[:count]))
                    self.ui.explain(tr('Suggested for node group {0} · {1}', name, choices))
                    self.ui.explain(tr('These zones have schedulable Ready nodes. The suggested subnets have NAT routes and available IPs.'))
                    return
        except SetupError as error:
            self.ui.explain(tr('No subnet recommendation. {0}', error.message))
            return
        except PreparationError:
            self.ui.explain(tr('Could not check Ready nodes. Verify workload placement before selecting subnets.'))
            return
        self.ui.explain(tr('No verified managed node group placement. Check Ready nodes and NAT routes, or use the subnets and zones allowed by Karpenter.'))

    def discover_subnets(self, title, count, azs, min_ips, *, require_nat=False, check_selection=None,
                         kafka_nodes=False, ip_budget=None, console_nodes=False):
        from endpoints import inspect_eks_subnet_nat

        vpc = self.state['vpc']['VpcId']

        def fetch():
            subnets = read_aws_list(self.aws, 'ec2', 'describe-subnets', 'Subnets',
                                   '--filters', f'Name=vpc-id,Values={vpc}',
                                   required={'SubnetId': str, 'VpcId': str, 'AvailabilityZone': str, 'State': str})
            reasons = {row['SubnetId']: subnet_reason(row, vpc,
                       ip_budget(row['SubnetId']) if ip_budget else min_ips or 1, azs) for row in subnets}
            ids = [sid for sid, why in reasons.items() if not why]
            uncertain = False
            if require_nat and ids:
                try:
                    for issue in inspect_eks_subnet_nat(self.aws, vpc, ids):
                        if not issue.get('subnetIds'):
                            uncertain = True
                            self.ui.explain(issue['message'])
                        for sid in issue.get('subnetIds', []):
                            reasons[sid] = tr('No usable public NAT gateway route')
                except SetupError as error:
                    uncertain = True
                    self.ui.explain(error.message)
                if uncertain:
                    self.ui.explain(tr('Could not verify NAT routes for all candidates. The wizard will check your selection.'))
            if console_nodes:
                candidates = [row for row in subnets if not reasons[row['SubnetId']]]
                priority = self.console_zone_priority(candidates, inventory_subnets=subnets) if candidates else {}
                for row in candidates:
                    zone = row['AvailabilityZone']
                    if zone not in priority:
                        reasons[row['SubnetId']] = tr('{0} · No suitable Console node or scale-out pool', zone)
            eligible = inventory(self.ui, subnets, lambda row: reasons[row['SubnetId']],
                                 unknown=lambda row: uncertain)
            if console_nodes:
                if not eligible:
                    if candidates:
                        self.ui.explain(tr('Provide a schedulable node in a listed zone, then refresh or go back.'))
                        return []
                    self.ui.explain(tr('Prepare the subnets in Amazon VPC or ask your network team. Then refresh the list or go back to change the deployment settings.'))
                    return []
                kafka_ids = {row['SubnetId'] for row in self.state.get('subnets', [])}
                return sorted(eligible, key=lambda row: (priority[row['AvailabilityZone']],
                                                         row['SubnetId'] not in kafka_ids, row['SubnetId']))
            covered = {row['AvailabilityZone'] for row in eligible}
            missing = [zone for zone in azs or () if zone not in covered]
            if eligible and not missing and (count is None or len(covered) >= count):
                if kafka_nodes and self.eks_first() and not self.manual_enabled('eks') and not uncertain:
                    self._suggest_eks_subnets(eligible, count, nat_verified=require_nat)
                return eligible
            if not eligible:
                self.ui.explain(tr('No subnets match this step in VPC {0}.', vpc))
                if count and count > 1 and not azs:
                    self.ui.explain(tr('This step needs one subnet in each of {0} different availability zones.', count))
            elif count and len(covered) < count:
                self.ui.explain(tr('VPC {0} has eligible subnets in only {1} availability zones. This step needs {2}.',
                                   vpc, len(covered), count))
            if missing:
                self.ui.explain(tr('Missing an eligible subnet in {0}.', ', '.join(missing)))
            if min_ips is not None:
                self.ui.explain(tr('Each subnet needs at least {0} available IPv4 addresses.', min_ips))
            self.ui.explain(tr('Prepare the subnets in Amazon VPC or ask your network team. Then refresh the list or go back to change the deployment settings.'))
            return []

        def label(row):
            return f'{name_of(row)} | {row["SubnetId"]} | {row["CidrBlock"]} | {row["AvailabilityZone"]}'

        while True:
            if console_nodes and count == 1:
                previous = self.state.get('_multi_choices', {}).get(title) or self.state.get('console_eks_subnets')
                selected = [self.ui.choose(title, fetch, label, lambda row: row['SubnetId'],
                                           current=previous[0] if previous and len(previous) == 1 else None,
                                           default_first=True, empty_text='')]
                self.state.setdefault('_multi_choices', {})[title] = selected
            else:
                selected = self.multi(title, fetch(), label, count=count, fetch=fetch)
            try:
                self.validate_subnet_zones(selected, azs)
                for subnet in selected:
                    validate_network(self.aws, self.state['vpc'], subnet, min_ips=min_ips or 1)
                if require_nat:
                    blockers = inspect_eks_subnet_nat(self.aws, vpc, [subnet['SubnetId'] for subnet in selected])
                    if blockers:
                        raise SetupError('\n'.join(issue['message'] for issue in blockers),
                                         recovery=tuple(dict.fromkeys(issue['recovery'] for issue in blockers)))
                if check_selection:
                    check_selection(selected)
            except SetupError as error:
                self.ui.show_error(tr('Subnet check failed'), error, expand=False,
                                   recovery=(tr('Change the selected subnets, or submit the same selection again after the issue is resolved.'),))
            else:
                return selected

    def description(self):
        title = tr('Optional cluster description')
        value = self.ui.prompt(title, self.state.get('description', ''))
        while len(value) > 256:
            self.ui.explain(tr('The description has {0} characters. Shorten it to 256 characters or fewer, or clear it to skip.', len(value)))
            value = self.ui.prompt(title, initial=value if value.isprintable() else '')
        self.state['description'] = value

    def deployment(self):
        if self.state['console_mode'] == 'existing':
            self.ui.explain('• ' + tr('Choose where Kafka will run. Terraform needs the fixed HTTPS address of your existing Console and an authorized service account before deployment.')
                            if vars(self).get('delivery') else
                            tr('Choose where to run Kafka. At deployment, the wizard submits the Kafka creation'
                               ' request through the existing Console OpenAPI.'))
            title = tr('Choose the deployment platform for Kafka')
            options = [('IAAS', recommendation_label('Run Kafka on EC2', tr('you do not have suitable EKS infrastructure'))),
                       ('K8S', recommendation_label('Run Kafka on an existing EKS cluster', tr('your team has suitable EKS infrastructure')))]
        else:
            self.ui.explain('• ' + tr('The new Console and Kafka use the same platform. Choose EC2 for both, or run '
                               'both on the same EKS cluster.'))
            title = tr('Choose the deployment platform for Kafka and Console')
            options = [('IAAS', recommendation_label('EC2 for Kafka and Console', tr('you do not have suitable EKS infrastructure'))),
                       ('K8S', recommendation_label('One EKS cluster for Kafka and Console', tr('your team has suitable EKS infrastructure')))]
        custom = vars(self).get('delivery') and self.state.get('instance_configs')
        if custom and self.state['console_mode'] == 'existing':
            self.ui.explain(tr('To use --instance-configs, go back and install a new Console on EC2 or choose direct EKS.'))
            raise Back(target='console_choice')
        if custom:
            options = [row for row in options if row[0] == 'IAAS']
        platform = self.option(title, options, self.state.get('deploy_type'), fixed_step=bool(custom))
        if custom and platform != 'IAAS':
            raise SetupError(tr('This Console path cannot include --instance-configs. To keep those settings, use a new EC2 Console with VM Kafka. Otherwise start in a new output folder without that option.'))
        self.state['deploy_type'] = platform
        if self.state['console_mode'] == 'new':
            self.state['console_deploy'] = platform
            from eks_console_rbac import check_version
            check_version(self.state)
        else:
            self.state.pop('console_deploy', None)

    def layout(self):
        if self.eks_first():
            self.ui.explain(tr('For three zones, use one managed node group or a Karpenter configuration that covers all three.'))
        zones = None
        if self.state.get('configuration_mode') == 'automatic' and self.state.get('deploy_type') == 'IAAS':
            target = (self.state.get('account'), self.state.get('home', {}).get('region'), self.state.get('vpc', {}).get('VpcId'))
            zones = self._vm_coverage.get(target)
        options = [('1', recommendation_label('Single AZ', tr('a trial can tolerate a zone outage')))]
        if zones is not None and zones < 3:
            self.ui.explain(tr('AZs with available subnets · {0}. A single-zone outage can interrupt service. For three AZs, choose another VPC or add subnets and refresh the list.', zones))
            options.append(('vpc', tr('Return to VPC selection')))
        else:
            self.ui.explain(tr('• Single AZ · Simpler for a trial. An outage in that zone can interrupt service.\n• Three AZs · Spread nodes across zones. Write durability also depends on WAL storage.'))
            options.append(('3', recommendation_label('Three AZs', tr('you need zone diversity and have three suitable subnets'))))
        choice = self.option(tr('How many availability zones should the Kafka cluster run in?'),
                             options, str(self.state.get('az_count', 1)), option_id='kafka.availability_zones',
                             legacy_titles=('How many availability zones should the Kafka cluster run in?',))
        if choice == 'vpc':
            raise Back(target='context')
        self.state['az_count'] = int(choice)

    def network(self):
        az_count = self.state['az_count']
        if az_count > 1:
            self.ui.explain(tr('This step needs one subnet in each of {0} different availability zones.', az_count))
        quick_eks = self.state.get('deploy_type') == 'K8S' and self.state.get('sizing_mode') == 'quick'
        check_capacity_here = quick_eks and az_count == 1 and not self.manual_enabled('eks')
        if quick_eks:
            from deployment_preparation import nodes_per_zone

            minimum = nodes_per_zone(3, az_count)
            self.ui.explain(tr('If you use a managed node group, each selected availability zone needs at least {0} eligible Ready nodes.', minimum))
        selected = self.subnets(tr('Kafka node subnets'), az_count, require_nat=self.state.get('deploy_type') == 'K8S',
                                kafka_nodes=True)
        if check_capacity_here:
            mode = self.choose_eks_capacity_mode()
            if mode == 'managed':
                self.check_quick_start_eks_subnet_capacity(selected[0]['AvailabilityZone'], minimum)
            self.state['subnet_capacity_mode'] = mode
        dns = 'passed' if all(item.get('State') == 'available' for item in selected) else 'user confirmed'
        self.state.update(subnets=selected, subnet=selected[0], network={'dns': dns, 'connectivity': 'user review required'})

    def check_quick_start_eks_subnet_capacity(self, zone, minimum):
        from deployment_preparation import PreparationError, ready_schedulable_node
        from eks import _node_scheduling_fields, read_eks_nodes

        selector = f'eks.amazonaws.com/nodegroup,topology.kubernetes.io/zone={zone}'
        try:
            with operation(self.ui.show, tr('Checking Ready nodes in the selected Kafka availability zones'), stage='eks.ready_nodes'):
                nodes = read_eks_nodes(self.aws.region, self.state['eks'], selector)['nodes']['items']
        except PreparationError:
            nodes = None
        if nodes is None or any(_node_scheduling_fields(node) is None for node in nodes):
            self.ui.explain(tr('Could not read managed nodes in {0}. The wizard can check again when you select the Kafka compute resources.', zone))
            return

        types = {entry['type'] for entry in self.instance_types_for_wal(self.instance_catalog())}
        counts = Counter()
        for node in nodes:
            labels = node['metadata']['labels']
            group = labels.get('eks.amazonaws.com/nodegroup')
            instance_type = labels.get('node.kubernetes.io/instance-type')
            if (group and instance_type and labels.get('topology.kubernetes.io/zone') == zone
                    and ready_schedulable_node(node)):
                counts[group, instance_type] += 1
        most_ready = max((count for (_, instance_type), count in counts.items() if instance_type in types), default=0)
        if counts and not most_ready:
            running_types = ', '.join(sorted({instance_type for _, instance_type in counts}))
            raise SetupError(
                tr('Ready managed nodes in {0} use {1}. None of those instance types are eligible in the wizard.',
                   zone, running_types),
                recovery=(self.instance_catalog_hint(),
                          tr('Choose a subnet in another availability zone or use a managed node group with an eligible instance type.')),
            )
        if most_ready < minimum:
            raise SetupError(
                tr('Managed node capacity is too low in {0}. A single node group has at most {1} schedulable Ready nodes of the same supported instance type. Kafka needs {2}.',
                   zone, most_ready, minimum),
                recovery=(tr('Add Ready nodes to a managed node group or select a subnet in an availability zone with enough capacity. Then select the subnet again to recheck.'),),
            )

    def sizing(self):
        mode = self.option(tr('How do you want to size Kafka?'),
                           [('quick', recommendation_label('Quick start with three nodes',
                                                         tr('a trial has no workload estimates'))),
                            ('plan', recommendation_label('Plan capacity from workload',
                                                          tr('you have workload estimates')))],
                           option_id='kafka.sizing', legacy_titles=('How do you want to size Kafka?',))
        self.state.update(sizing_mode=mode, node_count=3)

    def read_peak(self):
        read = self.read_rate(tr('Peak Kafka read rate across all consumer groups (MiB/s)'),
                              self.state.get('read_peak'))
        replay = self.read_rate(tr('Additional concurrent replay read rate (MiB/s, optional)'),
                                self.state.get('replay_peak', 0))
        self.state.update(read_peak=read, replay_peak=replay)

    def read_rate(self, title, default):
        while True:
            raw = self.ui.prompt(title, default)
            try:
                rate = float(raw)
                if math.isfinite(rate) and rate >= 0:
                    return rate
            except (TypeError, ValueError):
                pass
            self.ui.explain(tr('Enter a finite rate of 0 or more in MiB/s, such as 20.'))

    def choose_wal(self, title, options, current, option_id, *, filesystems=()):
        single = self.state['az_count'] == 1
        ebs = next((key for key, _ in options if key in ('EBSWAL', 'ebs')), None)
        if single and ebs:
            self.ui.explain(tr('• EBS WAL · Low write latency in one zone.\n• S3 WAL · No separate WAL disk.'))
        rows = wal_options(self.ui, options, recommend_ebs=single, filesystems=filesystems)
        # Earlier checkpoints have no zone marker. Keep their usable choices;
        # an accepted single-zone default must not carry over to three zones.
        previous_zones = self.ui.remembered_input('wal_zones', option_id)
        if single and current is None:
            current = ebs
        result = self.option(tr(title), rows, current,
                             option_id=option_id, legacy_titles=(title,), require_selection=True,
                             reselect=not single and previous_zones == 1,
                             fixed_step=bool(vars(self).get('delivery')))
        self.ui.remember_input('wal_zones', option_id, self.state['az_count'])
        return result

    def wal(self):
        choices = []
        current = self.state.get('wal')
        options = [('EBSWAL', 'EBS WAL'), ('S3WAL', 'S3 WAL')]
        if self.state['az_count'] == 3:
            if vars(self).get('delivery'):
                options = [row for row in options if row[0] != 'EBSWAL']
            else:
                self.ui.explain(tr('Native Terraform packages support EBS WAL in one zone only.'))
                self.ui.explain(tr('An availability zone outage can cause loss of writes acknowledged by EBS WAL before they reach S3.'))
            eks = self.state['deploy_type'] == 'K8S'
            choices = self.wal_filesystems()
            recommend_efs = (eks and bool(vars(self).get('delivery'))
                             and [kind for kind, _ in choices] == ['EFS_PROVISIONED'])
            if recommend_efs:
                self.ui.explain(tr('For lower write latency on EKS, choose EFS. Choose S3 if you prefer not to manage a shared file system.'))
            elif eks:
                self.ui.explain(tr('For Kafka on EKS, file system WAL supports only Amazon EFS. To use FSx for NetApp ONTAP, go back to Kafka cluster deployment and select EC2.'))
            if not choices:
                limit = filesystem_peak_limit('EFS_PROVISIONED' if eks else 'ONTAP_V2')
                self.ui.explain(tr('File system WAL supports up to {0} MiB/s of peak Kafka writes for this deployment. Go back to Kafka peak write rate to correct your estimate, or choose a different WAL.', limit))
            elif recommend_efs:
                options.append(('FSWAL', recommendation_label('EFS WAL')))
                if current is None:
                    current = 'FSWAL'
            elif eks:
                options.append(('FSWAL', 'File system WAL with EFS'))
            elif len(choices) == 1:
                limit = filesystem_peak_limit('EFS_PROVISIONED')
                self.ui.explain(tr('The estimated peak write rate exceeds the EFS limit of {0} MiB/s. To use EFS, go back to Kafka peak write rate and correct your estimate if needed.', limit))
                options.append(('FSWAL', 'File system WAL with FSx for NetApp ONTAP'))
            else:
                options.append(('FSWAL', 'Shared file system WAL'))
        else:
            self.ui.explain(tr('File system WAL requires multiple availability zones. To use it, go back to Kafka cluster availability zones and select Three AZs.'))
        self.state['wal'] = self.choose_wal('WAL storage', options, current,
                                            'kafka.console.wal', filesystems=choices)

    def wal_filesystems(self):
        options = [('EFS_PROVISIONED', 'EFS')]
        if self.state['deploy_type'] == 'IAAS':
            options.append(('ONTAP_V2', 'FSx for NetApp ONTAP'))
        peak = self.state.get('peak', 0)
        return [(kind, label) for kind, label in options if peak <= filesystem_peak_limit(kind)]

    def fs_type(self):
        previous_peak = 'peak' in self.state
        if not previous_peak:
            self.ui.explain(tr('The selected file system WAL needs your peak write rate to calculate file system throughput and count.'))
            self.peak()
        options = self.wal_filesystems()
        if not options:
            kind = 'EFS_PROVISIONED' if self.state['deploy_type'] == 'K8S' else 'ONTAP_V2'
            self.ui.explain(tr('The peak write rate is {0} MiB/s. This deployment supports up to {1} MiB/s with file system WAL. Select a different WAL or correct the workload estimate.',
                               self.state['peak'], filesystem_peak_limit(kind)))
            raise Back()
        kind, label = options[0]
        if len(options) == 1 and previous_peak and vars(self).get('delivery'):
            self._fixed_step = True
        if self.state['deploy_type'] == 'K8S':
            self.ui.explain(tr('Amazon EFS is the only file system AutoMQ supports for Kafka WAL on EKS.'))
        elif len(options) == 1:
            if self.state.get('sizing_mode') == 'quick':
                self.ui.explain(tr('EFS supports up to {0} MiB/s of peak Kafka writes for this deployment.',
                                   filesystem_peak_limit('EFS_PROVISIONED')))
            self.ui.explain(tr('{0} meets the estimated peak write rate.', label))
        else:
            self.ui.explain('• ' + tr('EFS uses provisioned throughput. Choose FSxN if your team uses NetApp ONTAP.'))
            kind = self.option(tr('File system'), wal_options(self.ui, options),
                               self.state.get('filesystem', {}).get('fileSystemType'),
                               option_id='kafka.console.wal_filesystem', legacy_titles=('File system',),
                               require_selection=True)
        plan = filesystem(self.state['peak'], kind)
        self.state['filesystem'] = plan
        self.ui.explain(tr('Planned file systems: {0} · Throughput per file system: {1} MiB/s',
                           plan['fileSystemCount'], plan['throughputMiBpsPerFileSystem']))
        if kind == 'EFS_PROVISIONED':
            self.ui.explain(tr('EFS provisioned throughput is 2.5 times the peak write rate plus 8 MiB/s, rounded up to a whole MiB/s. The minimum is 10 MiB/s.'))
        else:
            self.ui.explain('• ' + tr('An FSx for NetApp ONTAP file system with 384 MiB/s of throughput supports a peak write rate of 150 MiB/s. Higher throughput tiers scale proportionally. AutoMQ supports up to 16 file systems per cluster.'))
        try:
            self.confirm_deferred_permissions(tr('AutoMQ Console will create and manage the WAL file systems when it deploys Kafka. The deployment plan includes the required file system and network permissions.'))
        except RetryNode:
            if len(options) == 1:
                raise Back() from None
            raise

    def instance_catalog(self):
        return json.loads(Path(__file__).with_name('instance-catalog.json').read_text())

    def selected_wal_label(self):
        wal = self.state.get('wal')
        if wal == 'FSWAL':
            filesystem_type = self.state.get('filesystem', {}).get('fileSystemType')
            return tr({'EFS_PROVISIONED': 'EFS WAL', 'ONTAP_V2': 'FSx for NetApp ONTAP WAL'}
                      .get(filesystem_type, 'File system WAL'))
        if wal in ('EBSWAL', 'S3WAL'):
            return tr({'EBSWAL': 'EBS WAL', 'S3WAL': 'S3 WAL'}[wal])
        return None

    def instance_catalog_hint(self, catalog=None):
        entries = self.instance_types_for_wal(self.instance_catalog() if catalog is None else catalog)
        types = ', '.join(entry['type'] for entry in entries)
        wal = self.selected_wal_label()
        if wal:
            return tr('Instance types in the wizard catalog for {0} · {1}', wal, types)
        return tr('The AutoMQ instance catalog in this wizard includes {0}.', types)

    def offered_instance_types(self):
        available = None
        for subnet in self.state['subnets']:
            rows = read_aws_list(self.aws, 'ec2', 'describe-instance-type-offerings', 'InstanceTypeOfferings',
                                 '--location-type', 'availability-zone', '--filters',
                                 f'Name=location,Values={subnet["AvailabilityZone"]}', required={'InstanceType': str})
            offered = {x['InstanceType'] for x in rows}
            available = offered if available is None else available & offered
        return [entry for entry in self.instance_catalog() if entry['type'] in available]

    def available_instance_types_for_wal(self):
        offered = self.offered_instance_types()
        eligible = self.instance_types_for_wal(offered)
        if not eligible:
            zones = ', '.join(sorted({subnet['AvailabilityZone'] for subnet in self.state['subnets']}))
            raise SetupError(
                tr('AWS does not offer any instance type for {0} in every selected availability zone ({1}).',
                   self.selected_wal_label(), zones),
                recovery=(self.instance_catalog_hint(),
                          tr('Return to Kafka node subnets and choose availability zones that offer a listed instance type.')),
            )
        return eligible

    def choose_instance_type(self, title, candidates):
        current = next((entry for entry in candidates if entry['type'] == self.state.get('instance_type')), None)
        return self.ui.choose(title, lambda: candidates,
                              lambda x: f'{x["type"]} | {x["cpu"]} vCPU | {x["memoryGiB"]} GiB | {x["architecture"]}',
                              lambda x: x['type'], current, refresh=False,
                              no_match=tr('No matching instance type. Choose from the available types ({0}).',
                                          ', '.join(item['type'] for item in candidates)))

    def instance_types_for_wal(self, candidates):
        wal = self.state.get('wal')
        if wal is None:
            # The subnet check runs before direct EKS WAL selection. Accept any
            # instance type eligible for a WAL offered in the selected layout.
            if self.state.get('console_mode') != 'software':
                return candidates
            modes = {'S3WAL', 'EBSWAL'} if self.state.get('az_count') == 1 else {'S3WAL', 'FSWAL'}
        else:
            modes = {wal}
        return [item for item in candidates if modes.intersection(item.get('walModes', ()))]

    def check_wal_instance_types(self, candidates, target, catalog):
        eligible = self.instance_types_for_wal(candidates)
        if not eligible:
            raise SetupError(
                tr('{0} matches these instance types: {1}. None can be used for {2} in the wizard.',
                   target, ', '.join(item['type'] for item in candidates), self.selected_wal_label()),
                recovery=(self.instance_catalog_hint(catalog),
                          tr('Choose a node group or NodePool that allows one of the listed instance types.')),
            )
        return eligible

    def compute_options(self, candidates):
        candidates = self.instance_types_for_wal(candidates)
        mode = self.state.get('sizing_mode')
        if mode != 'plan':
            count = self.state.get('node_count', 3)
            if mode == 'quick':
                candidates = sorted(candidates, key=lambda item: (
                    item['cpu'], item['memoryGiB'], item['bandwidthMiBps'], item['type']))
            return [(item, count) for item in candidates] if count <= MAX_NODE_COUNT else []

        plans = []
        for item in candidates:
            count = estimated_node_count(item, self.state['wal'], self.state['peak'], self.state['read_peak'],
                                         self.state['replay_peak'], self.state['az_count'])
            if count is not None:
                plans.append((item, count))
        return sorted(plans, key=lambda plan: (plan[0]['cpu'] * plan[1], plan[1],
                                               plan[0]['memoryGiB'] * plan[1], plan[0]['type']))

    def capacity_plans(self, candidates):
        plans = self.compute_options(candidates)
        if not plans:
            raise SetupError(
                tr('The compatible instance types need more than {0} Kafka nodes for the current workload.',
                   MAX_NODE_COUNT),
                recovery=(self.instance_catalog_hint(candidates),
                          tr('Choose larger instances or go back to review the workload estimate.')),
            )
        return plans

    def plans_with_subnet_capacity(self, plans, max_nodes):
        fitting = [(item, count) for item, count in plans if count <= max_nodes]
        if not fitting:
            item, count = min(plans, key=lambda plan: plan[1])
            raise SetupError(
                tr('The selected subnets have enough free IPv4 addresses for at most {0} Kafka nodes with even placement. The smallest plan needs {1} nodes of type {2}.',
                   max_nodes, count, item['type']),
                recovery=(tr('Choose subnets with more free IPv4 addresses or go back to review the workload estimate.'),),
            )
        return fitting

    def select_compute(self, title, plans, *, always_choose=False):
        mode = self.state.get('sizing_mode')
        if mode == 'quick' or (len(plans) == 1 and not always_choose):
            return plans[0]
        if mode != 'plan':
            chosen = self.choose_instance_type(title, [item for item, _ in plans])
            return next(plan for plan in plans if plan[0]['type'] == chosen['type'])
        return self.ui.choose(
            title, lambda: plans,
            lambda plan: tr('{0} nodes × {1} · {2} vCPU and {3} GiB per node',
                            plan[1], plan[0]['type'], plan[0]['cpu'], plan[0]['memoryGiB']),
            lambda plan: plan[0]['type'], current=plans[0], refresh=False,
            no_match=tr('No matching instance type. Choose from the available types ({0}).',
                        ', '.join(item['type'] for item, _ in plans)))

    def manual_compute_options(self, max_nodes=None):
        catalog = self.instance_catalog()
        self.ui.explain(self.instance_catalog_hint(catalog))
        try:
            plans = self.capacity_plans(catalog)
            if max_nodes is not None:
                plans = self.plans_with_subnet_capacity(plans, max_nodes)
        except SetupError as error:
            self.ui.show_error(tr('No Kafka capacity option fits'), error)
            raise Back() from None
        if self.state.get('sizing_mode') == 'plan':
            self.ui.explain('• ' + tr('The estimates use your peak writes, reads, replay traffic, WAL and availability zones at {0}% modeled utilization.',
                               int(TARGET_UTILIZATION * 100)))
        else:
            self.ui.explain(tr('Quick start uses {0} Kafka nodes. For a workload-based recommendation, go back to Kafka cluster sizing and choose Plan capacity from workload.',
                               plans[0][1]))
        self.ui.explain(tr('Choose from the AutoMQ instance catalog. Verify that the selected AWS or EKS resources can provide the type and node count before confirming.'))
        choices = []
        for index, (item, count) in enumerate(plans):
            architecture = 'arm64' if item['architecture'] == 'arm' else 'x86_64'
            label = tr('{0} nodes × {1} · {2} vCPU, {3} GiB per node · {4}',
                       count, item['type'], item['cpu'], item['memoryGiB'], architecture)
            if index == 0:
                label = tr('{0} · Recommended by sizing model (verify availability)', label)
            choices.append((item['type'], label))
        by_type = {item['type']: (item, count) for item, count in plans}
        return by_type, choices

    def instance_type(self):
        return self.resource('ec2', self.discover_instance_type, self.manual_instance_type)

    def manual_instance_type(self):
        max_nodes = min(subnet['AvailableIpAddressCount'] for subnet in self.state['subnets']) * self.state['az_count']
        plans_by_type, choices = self.manual_compute_options(max_nodes=max_nodes)
        previous_type = self.state.get('instance_type')
        default = previous_type if previous_type in plans_by_type else choices[0][0]
        fields = [('type', tr('Kafka EC2 instance type'), default, str)]

        def checks(values):
            item, count = plans_by_type[values['type']]
            return [tr('In EC2, check Instance Types and AMIs. In Service Quotas, confirm that the applicable EC2 vCPU quota has room for {0} Kafka nodes of type {1}. The instance offering does not reserve capacity.', count, item['type'])]

        def commands(values):
            region = self.aws.region
            chosen, _ = plans_by_type[values['type']]
            zones = ','.join(subnet['AvailabilityZone'] for subnet in self.state['subnets'])
            version = cluster_version(self.state['home'])
            arch = 'arm64' if chosen['architecture'] == 'arm' else 'x86_64'
            return [
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-instance-type-offerings', '--location-type', 'availability-zone',
                                '--filters', f'Name=location,Values={zones}', f'Name=instance-type,Values={chosen["type"]}',
                                '--output', 'json'),
                    tr('In InstanceTypeOfferings, look for InstanceType {0} with a Location row for every selected availability zone ({1}). Choose another type if any zone is missing.', chosen["type"], zones)),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-images', '--filters',
                                f'Name=name,Values=AutoMQ-automq-kafka-Prod-{version}-{arch}', 'Name=state,Values=available',
                                '--output', 'json'),
                    tr('Images should contain at least one ImageId with State available and Architecture {0}. If Images is empty, ask AutoMQ to verify the image is available to your account in this Region.', arch)),
            ]

        values = self.manual_fields(
            tr('Kafka node instance type'), fields, checks, commands, choices={'type': choices},
            source=(
                tr('In EC2 → Instance Types, check that your choice is offered in every selected availability zone. The deployment account needs access to an AutoMQ AMI for that CPU architecture.'),
                'https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-discovery.html',
            ),
        )
        chosen, count = plans_by_type[values['type']]
        self.ui.explain(tr('Selected Kafka capacity: {0} nodes × {1}', count, chosen['type']))
        self.state.update(instance_type=chosen['type'], instance_spec=chosen, node_count=count)

    def discover_instance_type(self):
        max_nodes = min(subnet['AvailableIpAddressCount'] for subnet in self.state['subnets']) * self.state['az_count']
        self.ui.explain(self.instance_catalog_hint())
        offered = self.available_instance_types_for_wal()
        plans = self.plans_with_subnet_capacity(self.capacity_plans(offered), max_nodes)
        version = cluster_version(self.state['home'])
        image_available = {}
        available = []
        for item, count in plans:
            arch = 'arm64' if item['architecture'] == 'arm' else 'x86_64'
            if arch not in image_available:
                images = self.aws.read('ec2', 'describe-images', '--filters',
                                       f'Name=name,Values=AutoMQ-automq-kafka-Prod-{version}-{arch}',
                                       'Name=state,Values=available')['Images']
                image_available[arch] = bool(images)
            if image_available[arch]:
                available.append((item, count))
                if self.state.get('sizing_mode') == 'quick':
                    break
        if not available:
            raise SetupError(
                tr('No AutoMQ {0} machine image is available to this AWS account in {1} for the candidate instance architectures ({2}).',
                   version, self.aws.region, ', '.join(image_available)),
                recovery=(tr('Ask the AWS administrator to verify access to the required AutoMQ machine image.'),),
            )
        chosen, count = self.select_compute(tr('Instance type available in every selected AZ'), available)
        self.ui.explain(tr('Selected Kafka capacity: {0} nodes × {1}', count, chosen['type']))
        self.state.update(instance_type=chosen['type'], instance_spec=chosen, node_count=count)

    def client_network(self):
        options = [('vpc', 'Same VPC as the Kafka cluster'), ('other', 'Another VPC, data center or other network')]
        location = self.option(tr('Where do your Kafka clients connect from?'), options)
        if location == 'vpc':
            cidr = self.state['vpc']['CidrBlock']
            self.state['client_cidrs'] = [cidr]
            self.ui.explain(tr('The Kafka VPC range {0} will be used as the client source.', cidr))
            return
        self.ui.explain(tr('Enter the IPv4 ranges the brokers will see as connection sources, such as 10.20.0.0/16. Verify routing and DNS from the client network.'))
        prompt = tr('Client IPv4 CIDRs, separated by commas')
        raw = self.ui.prompt(prompt)
        while True:
            try:
                networks = [ipaddress.IPv4Network(item.strip(), strict=True) for item in raw.split(',')]
                break
            except ValueError:
                self.ui.explain(tr('Use IPv4 network addresses with prefix lengths, such as 10.20.0.0/16,10.30.1.0/24. Separate ranges with commas and remove any trailing comma.'))
                raw = self.ui.prompt(prompt, initial=raw if raw.isprintable() else '')
        self.state['client_cidrs'] = list(dict.fromkeys(str(network) for network in networks))

    def transport(self):
        labels = {'plaintext': tr('Plaintext'), 'tls': tr('TLS encryption')}
        self.state['transport'] = self.multi(tr('Kafka transport'), list(labels), labels.get, current='1')
        if 'tls' in self.state['transport']:
            self.ui.explain(tr('! Protect the files · Terraform plans and state may contain Kafka TLS private keys. Limit access to authorized operators.'))

    def authentication(self):
        transport = self.state['transport']
        labels = {'sasl': tr('SASL (username and password)')}
        if 'plaintext' in transport:
            labels['anonymous'] = tr('Anonymous (no credentials)')
            self.ui.explain(tr('! Anonymous access · Any client that can reach the Kafka port can connect without credentials.'))
        else:
            self.ui.explain(tr('Anonymous access requires plaintext. To enable it, go back to Kafka transport and select Plaintext.'))
        if 'tls' in transport:
            labels['mtls'] = tr('Mutual TLS (client certificate)')
        else:
            self.ui.explain(tr('Mutual TLS (mTLS) requires TLS encryption. To use client certificates, go back to Kafka transport and enable TLS.'))
        if 'plaintext' in transport and 'tls' in transport:
            self.ui.explain(tr('With both transports enabled, choose SASL or select both Anonymous and Mutual TLS so each transport has a client listener.'))
        choices = list(labels)
        default = 'sasl' if 'tls' in transport else 'anonymous'
        auth = self.multi(tr('Kafka authentication'), choices, labels.get, current=str(choices.index(default) + 1))
        self.state.update(auth=auth, listeners=listeners(transport, auth))
        self.ui.section(tr('Kafka client ports'))
        for row in self.state['listeners']:
            self.ui.explain('• ' + tr('{0}: TCP {1}', row['protocol'], row['port']))

    def dns_mode(self):
        from endpoints import public_dns_egress_requirement

        self.ui.explain(tr('With private DNS, you manage a Route 53 private hosted zone. Clients resolve names through a VPC associated with that zone or through private DNS forwarding.'))
        tls = 'tls' in self.state.get('transport', [])
        options = [('private', tr('Private DNS'))]
        if not vars(self).get('delivery'):
            self.ui.explain(tr('With public DNS, AutoMQ Cloud manages the domain. Clients resolve Kafka names through public DNS.'))
            self.ui.explain(public_dns_egress_requirement())
            self.ui.explain(tr('In either mode, client connections depend on network routes and security rules.'))
            if tls:
                self.ui.explain(tr('Private DNS with TLS requires a server certificate chain and private key. With public DNS, AutoMQ Console requests the server certificate.'))
                if 'mtls' in self.state.get('auth', []):
                    self.ui.explain(tr('Mutual TLS requires a client CA bundle with either DNS mode.'))
            self.ui.explain(tr('For Terraform, choose Private DNS. AutoMQ Provider 0.4.10 does not support public DNS.'))
            options.append(('public', tr('{0} · Not supported by native Terraform Provider 0.4.10', tr('Public DNS — platform managed'))))
        else:
            self.ui.explain('• ' + tr('Clients need network routes and security rules that allow access to Kafka.'))
            if tls:
                self.ui.explain('• ' + tr('TLS requires a server certificate chain and private key. For a trial, you can generate test certificates in the wizard.'))
                if 'mtls' in self.state.get('auth', []):
                    self.ui.explain('• ' + tr('For mutual TLS, Kafka also needs the CA bundle that verifies client certificates.'))
        mode = self.option(tr('DNS mode'), options, fixed_step=True)
        if tls and mode == 'private':
            from certificates import openssl_binary
            openssl_binary()
        self.state['dns_mode'] = mode

    def dns(self):
        if self.state['dns_mode'] == 'private':
            if vars(self).get('delivery'):
                from core import private_zone_name
                from native_private_zone import validate_name
                previous = self.state.get('zone', {})
                if not self.state.get('resource_strategy'):
                    self.ui.explain(tr('A dedicated zone isolates Kafka names in the selected VPC. Route 53 charges apply after deployment. Reuse a zone only if your team manages it.'))
                    self.ui.explain(tr('Console and brokers still need network access to the Route 53 API. A private zone does not provide this connection.'))
                source = self.option(tr('How should Kafka get a private hosted zone?'), [
                    ('terraform', tr('Create a dedicated private hosted zone at deployment (recommended)')),
                    ('reuse', tr('Use an existing private hosted zone'))],
                    'reuse' if previous.get('Id') else 'terraform', option_id='kafka.zone.source')
                if source == 'terraform':
                    default = previous['Name'].rstrip('.') if previous.get('terraform_owner') else private_zone_name(self.state)
                    automatic = bool(self.state.get('resource_strategy'))
                    if automatic:
                        name = validate_name(self.state.get('private_zone_override', default))
                        self._fixed_step = True
                    else:
                        name = validate_name(self.ui.prompt(tr('Private domain for Kafka'), default))
                    if not self.manual_enabled('dns'):
                        from native_private_zone import ZoneConflict, conflicts
                        try:
                            rows = self.aws.read('route53', 'list-hosted-zones-by-vpc', '--vpc-id',
                                                 self.state['vpc']['VpcId'], '--vpc-region', self.aws.region)
                            while True:
                                try:
                                    overlap = conflicts(name, rows['HostedZoneSummaries'])
                                    break
                                except ZoneConflict as error:
                                    if not automatic:
                                        raise
                                    self.ui.explain(str(error))
                                    self._fixed_step = False
                                    name = validate_name(self.ui.prompt(tr('Private domain for Kafka'), name))
                                    self.state['private_zone_override'] = name
                            if overlap:
                                self.ui.explain(tr('Overlapping zones: {0}. The most specific zone wins. Check for records that would stop resolving before you confirm.', ', '.join(overlap)))
                        except AWSReadError as error:
                            self.ui.explain(tr('DNS lookup failed. Check for conflicting names before deployment.') + ' ' + str(error))
                    elif not automatic:
                        self.ui.explain(tr('Check for duplicate names and overlapping parent or child zones before deployment.'))
                    self.state['zone'] = {'Name': name + '.', 'terraform_owner':
                                          previous.get('terraform_owner') or uuid.uuid4().hex}
                    return
                if previous.get('terraform_owner'):
                    self.state.pop('zone', None)
            return self.resource('dns', super().dns, self.manual_private_dns)
        return self.resource('dns', self.discover_public_dns, self.manual_public_dns)

    def manual_private_dns(self):
        from certificates import supports_wildcard_zone

        region, vpc = self.aws.region, self.state['vpc']['VpcId']
        prior = self.state.get('zone', {})

        def zone_name(value):
            name = dns_name(value)
            if 'tls' in self.state.get('transport', []) and not supports_wildcard_zone(name):
                raise SetupError(tr('TLS needs a zone with at least two labels, such as kafka.example.internal, so broker wildcard names can be verified.'))
            return name

        fields = [('Id', tr('Route 53 private hosted zone ID'), prior.get('Id'), hosted_zone_id),
                  ('Name', tr('Route 53 private hosted zone name'), prior.get('Name'), zone_name)]
        checks = [
            tr('In Route 53 → Hosted zones, open the zone. Confirm its type is Private and that Associated VPCs lists {0} in {1}.', vpc, region),
            tr('If the VPC is missing, ask the DNS administrator to add the association or choose a private hosted zone already associated with this VPC.'),
        ]

        def commands(values):
            zone, name = values['Id'], values['Name'].rstrip('.')
            target = f"VPCs[?VPCId == '{vpc}' && VPCRegion == '{region}']"
            query = (f"(HostedZone.Id == '/hostedzone/{zone}' || HostedZone.Id == '{zone}') && "
                     f"(HostedZone.Name == '{name}.' || HostedZone.Name == '{name}') && "
                     f"HostedZone.Config.PrivateZone == `true` && length({target} || `[]`) > `0`")
            return [
                VerificationCommand(
                    aws_command(region, 'route53', 'get-hosted-zone', '--id', zone, '--query', query, '--output', 'json'),
                    tr('Expected output: true. This checks that the Zone ID and domain match your inputs, the zone is private, and it is directly associated with VPC {0} in {1}. If you get false, open the zone in Route 53 and compare the name and Associated VPCs with the values above.', vpc, region),
                    expected_output='true'),
                VerificationCommand(
                    aws_command(region, 'route53', 'list-tags-for-resource', '--resource-type', 'hostedzone',
                                '--resource-id', zone, '--output', 'json'),
                    tr('In ResourceTagSet.Tags, look for Key automqVendor with Value automq. If present, select another zone your team manages.')),
            ]

        source = (
            tr('In Route 53 → Hosted zones, select the private zone your team manages. Copy Hosted zone ID and Domain name from the same zone.'),
            tr('For example, the hosted zone ID looks like Z0123456789ABCDEFGH and the domain name looks like kafka.example.internal.'),
            tr('The command lists private hosted zones directly associated with VPC {0} in {1}. Choose a zone your deployment account owns. Copy HostedZoneId and Name from the same result.',
               vpc, region),
            tr('Go back to create a dedicated private zone at deployment, or refresh after your administrator associates a zone with this VPC.'),
        )
        lookup = aws_command(region, 'route53', 'list-hosted-zones-by-vpc', '--vpc-id', vpc, '--vpc-region', region,
                             '--query', 'HostedZoneSummaries[].{HostedZoneId:HostedZoneId,Name:Name,Owner:Owner}',
                             '--output', 'json')
        self.state['zone'] = self.manual_fields(tr('Kafka private DNS'), fields, checks, commands,
                                               source=source, lookup=lookup)

    def manual_public_dns(self):
        previous = self.state.get('public_dns', {})
        source = (
            tr('Ask the AutoMQ team responsible for the environment linked by your Console installation command to provide its public DNS hostedZoneId and crossAccountRole.'),
            tr('If these values are unavailable, go back and choose Private DNS to use a hosted zone your team manages.'),
        )
        fields = [
            ('hostedZoneId', tr('AutoMQ public DNS hosted zone ID'), previous.get('hostedZoneId'), hosted_zone_id),
            ('crossAccountRole', tr('AutoMQ public DNS IAM role ARN'), previous.get('crossAccountRole'),
             pattern(r'arn:aws:iam::[0-9]{12}:role/(?:[A-Za-z0-9_+=,.@-]+/)*[A-Za-z0-9_+=,.@-]+',
                     'arn:aws:iam::123456789012:role/environment-dns')),
        ]
        checks = [tr('Ask the AutoMQ team to check these resources in the owning AWS account. They must confirm that the public hosted zone and IAM role belong to this environment and that the role can manage its DNS records.')]

        def commands(values):
            return [
                VerificationCommand(
                    aws_command(self.aws.region, 'route53', 'get-hosted-zone', '--id', values['hostedZoneId'],
                                '--output', 'json'),
                    tr('HostedZone.Id must match the supplied zone ID. Ignore the /hostedzone/ prefix. HostedZone.Config.PrivateZone must be false.')),
                VerificationCommand(
                    aws_command(self.aws.region, 'iam', 'get-role', '--role-name', values['crossAccountRole'].rsplit('/', 1)[1],
                                '--output', 'json'),
                    tr('Role.Arn must match the ARN entered. Ask the owning team to verify its trust and DNS permissions in IAM.')),
            ]

        result = self.manual_fields(tr('Kafka public DNS'), fields, checks, commands,
                                    source=source,
                                    owner_account=lambda values: values['crossAccountRole'].split(':')[4])
        self.state.update(public_dns=result, zone={'Id': result['hostedZoneId']})

    def discover_public_dns(self):
        from home import prepare_public_dns
        try:
            self.ui.confirm(tr('After you confirm, the wizard asks AutoMQ Cloud to prepare the public DNS zone and IAM role for this environment. With TLS enabled, AutoMQ Console requests a server certificate when it creates Kafka.'))
        except RetryNode:
            raise Back() from None
        with operation(self.ui.show, tr('Preparing public DNS in AutoMQ Cloud'), stage='dns.public_prepare'):
            result = prepare_public_dns(self.state['home'])
        self.state['public_dns'] = result
        self.state['zone'] = {'Id': result['hostedZoneId']}

    def certificate(self):
        from certificates import certificate_info, local_test_tls, preparation, prepared_private_key_path
        domain = self.state['zone']['Name'].rstrip('.')
        self.ui.explain('• ' + tr('Use a PEM chain with the server certificate first and intermediate certificates after it. The server certificate needs DNS SAN *.{0}.', domain))
        self.ui.explain('• ' + tr('If you supply a CA bundle, it must verify the server chain through 30 days from now.'))
        mutual = 'mtls' in self.state.get('auth', [])
        self.ui.explain(tr('• Certificate request · Your CA must sign the CSR before you can continue.'))
        if mutual:
            self.ui.explain(tr('• Test only · Generate a test CA and separate server and client certificates here. No file paths are needed. Keep your existing CSR and keys.'))
        else:
            self.ui.explain('• ' + tr('For a trial, the wizard can generate and validate the certificate, private key and test CA on this machine. No certificate files need to be entered.'))
        options = [('file', tr('Use existing certificate files')),
                   ('command', tr('Generate a CSR for your CA to sign')),
                   ('test', tr('Generate server and mTLS client certificates (test only)') if mutual else
                    tr('Generate test certificates automatically (test only)'))]
        choice = self.option(tr('TLS server certificate'), options,
                             current='file',
                             option_id='kafka.mtls_server_certificate' if mutual else 'kafka.tls_server_certificate',
                             legacy_titles=('TLS server certificate',))
        if choice == 'test':
            from certificates import test_binding
            from hashlib import sha256
            import secrets
            client_id = secrets.token_hex(16) if mutual else None
            path, material = local_test_tls(self.directory, domain, client_id=client_id)
            self.state['tls_material'] = material
            self.state['local_test_tls'] = True
            self.state.pop('test_mtls', None)
            if mutual:
                identity = path / 'SSL.json'
                self.state['test_mtls'] = dict(id=client_id, sha256=sha256(identity.read_bytes()).hexdigest())
                self.ui.explain(tr('Server and client certificates verified. Private test client file: {0}', identity))
                self.ui.explain(tr('Keep the client key separate. No Kafka access is granted. See terraform/verification/README.md after export.'))
            self.state['test_tls_binding'] = test_binding(self.state)
            self.state['certificate_path'] = str(path / 'server.pem')
            self.state.pop('prepared_private_key_path', None)
            self.ui.explain(tr('Local test certificates are ready. They are valid for up to 90 days and are not publicly trusted. Use them only for evaluation.'))
            self.ui.explain(tr('Kafka client CA certificate: {0}. Trust this CA only in the test clients. Keep server.key private.', path / 'ca.pem'))
            return
        if choice == 'file':
            self.ui.explain(tr('Get the issued server certificate chain from the certificate authority or the team that issues certificates for your Kafka domain.'))
        if choice == 'command':
            self.ui.explain(tr('Have your CA sign the CSR for server authentication. The preparation script creates the CSR and private key. Run it as the same user who started the guide, without sudo.'))
            self.ui.explain(tr('Send only server.csr to your CA. Keep server.key local. After signing, return to the guide with the issued PEM chain and server.key.'))
            action = self.ui.preparation(preparation(self.directory, domain), tr('Back to certificate options'),
                                         continue_label=tr('r. Continue with the issued certificate'), execution='local')
            if action == 'b':
                raise RetryNode()
        path, pem = self.file(tr('Certificate chain file path'))
        certificate_info(pem, domain)
        self.state['tls_material'] = {'certificateChain': pem}
        self.state.pop('local_test_tls', None)
        self.state.pop('test_tls_binding', None)
        self.state.pop('test_mtls', None)
        self.state['certificate_path'] = str(path)
        if choice == 'command':
            self.state['prepared_private_key_path'] = str(prepared_private_key_path(self.directory, domain))
        else:
            self.state.pop('prepared_private_key_path', None)

    def private_key(self):
        from certificates import validate_key
        default = None
        prepared = self.state.get('prepared_private_key_path')
        if prepared:
            try:
                path = Path(prepared)
                available = path.is_file() and not path.is_symlink() and os.access(path, os.R_OK)
            except OSError:
                available = False
            if available:
                self.ui.explain(tr('The wizard found the private key created for your certificate signing request. '
                                   'Press Enter to use it, or enter another path.'))
                default = prepared
            else:
                self.ui.explain(tr('The prepared private key is not available on this machine: {0}. '
                                   'Enter the path to the matching private key.', prepared))
        else:
            self.ui.explain(tr('• File format · Use an unencrypted PEM file that you can read.'))
            self.ui.explain(tr('• Certificate request · If you used the wizard to generate the CSR, use the matching server.key in the output directory.'))
        _, pem = self.file(tr('Private key file path'), current=default)
        validate_key(self.state['tls_material']['certificateChain'], pem)
        self.state['tls_material']['privateKey'] = pem

    def client_ca(self):
        from certificates import certificate_info, verify_server_chain
        private = self.state['dns_mode'] == 'private'
        if 'mtls' not in self.state['auth']:
            self.ui.explain(tr('For a private CA, provide its PEM bundle so the guide can check the server chain. Kafka clients also need to trust the server CA.'))
            if self.option(tr('Server CA'), [('skip', tr('Skip CA upload')), ('file', tr('Provide a server CA bundle'))]) == 'skip':
                return
        elif private:
            self.ui.explain(tr('• Mutual TLS · Combine the server and client CA certificates in one PEM file.'))
        else:
            self.ui.explain(tr('Provide the PEM certificates for the CA that signs your Kafka client certificates.'))
        self.ui.explain('• ' + tr('Get the root and any intermediate CA certificates from the team that manages your certificate authority.'))
        _, pem = self.file(tr('CA trust bundle PEM path'))
        if private:
            verify_server_chain(self.state['tls_material']['certificateChain'], pem, self.state['zone']['Name'])
        else:
            certificate_info(pem, ca=True)
        self.state.setdefault('tls_material', {})['certificateAuthority'] = pem

    def schema(self):
        self.ui.explain(tr('Leave this disabled unless your applications need AutoMQ to manage message schemas.'))
        if self.state.get('resource_strategy') and self.state.get('deploy_type') == 'IAAS':
            self.ui.explain(tr('Enabling Schema Registry requires TCP 8081 from your Kafka client networks. Review the security group rules before deployment.'))
        self.state['schema'] = self.option(tr('Schema Registry'),
                                           [('off', recommendation_label('Disabled', tr('your applications do not need a schema registry'))),
                                            ('on', tr('Enabled'))], current='on' if self.state.get('schema') else 'off',
                                           option_id='kafka.schema_registry', legacy_titles=('Schema Registry',)) == 'on'

    def metrics_mode(self):
        from native_terraform_handoff import native_ec2_vm
        limited = vars(self).get('delivery') and not native_ec2_vm(self.state)
        if limited:
            self.ui.explain(tr('This deployment keeps Prometheus Remote Write disabled.'))
        else:
            self.ui.explain(tr('For Amazon Managed Service for Prometheus (AMP), use your AWS identity. For other destinations, check which authentication method they accept.'))
            self.ui.explain(tr('If you have no metrics destination, leave export disabled.'))
        options = [('off', recommendation_label('Disabled', tr('you do not need an external metrics destination'))), ('sigv4', tr('Amazon Managed Service for Prometheus (AMP)')),
                   ('basic', tr('Basic authentication')), ('bearer', tr('Bearer token')), ('noauth', tr('No authentication'))]
        if limited:
            options = [('off', tr('Disabled'))]
        self.state['metrics_auth'] = self.option(tr('Prometheus Remote Write'), options, current=self.state.get('metrics_auth', 'off'), fixed_step=True)
        if self.state['metrics_auth'] == 'off':
            self.state.pop('metrics', None)
        if self.state['metrics_auth'] == 'sigv4':
            self.ui.explain(tr('Kafka needs permission to write to the selected AMP workspace. Review the Kafka role before deploying.'))
        if self.state['metrics_auth'] in ('basic', 'bearer'):
            self.ui.explain('! ' + tr('Native Terraform plan and state files can retain metrics credentials. Keep those files private if using native Terraform.'))

    def metrics_target(self):
        auth = self.state['metrics_auth']; result = {'enabled': True, 'authType': auth}
        if auth == 'sigv4':
            ws = self.resource('metrics', self.discover_metrics_workspace, self.manual_metrics_workspace)
            result.update(prometheusArn=ws['arn'], endPoint=ws['prometheusEndpoint'].rstrip('/')+'/api/v1/remote_write')
        else:
            manual = self.manual_enabled('metrics')
            if manual:
                self.show_input_source((
                    tr('Ask the metrics platform administrator for the complete Prometheus remote write URL that Kafka should use. Copy the URL, including its write path.'),
                ), None)
            while True:
                endpoint = self.ui.prompt(tr('Remote Write URL'), remember=False)
                try:
                    parsed = urlparse(endpoint)
                    port = parsed.port
                    if (parsed.scheme in ('https', 'http') and parsed.hostname and port != 0
                            and parsed.username is None and parsed.password is None
                            and not any(char.isspace() or unicodedata.category(char) == 'Cc' for char in endpoint)):
                        break
                except ValueError:
                    pass
                self.ui.explain(tr('Enter the complete HTTP or HTTPS remote write URL, such as https://metrics.example.com/api/v1/write. Provide authentication separately.'))
            result['endPoint'] = endpoint
            if manual and auth in ('basic', 'bearer'):
                self.ui.explain(tr('Use a credential with permission to write metrics. Retrieve it from your team’s approved secret store and enter it when prompted.'))
            if auth == 'basic': result.update(username=self.ui.prompt(tr('Username')), password=self.secret(tr('Password')))
            if auth == 'bearer': result['token'] = self.secret(tr('Bearer token'))
        result['labels'] = self.label_input(tr('Metrics labels as JSON (optional)'))
        self.state['metrics'] = result

    def discover_metrics_workspace(self):
        def fetch():
            rows = read_aws_list(self.aws, 'amp', 'list-workspaces', 'workspaces',
                                 required={'workspaceId': str, 'arn': str})
            def status(row):
                value = row.get('status')
                return value.get('statusCode') if isinstance(value, dict) else None
            return inventory(self.ui, rows,
                             lambda row: tr('Workspace is not ACTIVE') if status(row) and status(row) != 'ACTIVE' else None,
                             unknown=lambda row: not status(row))
        row = self.ui.choose(tr('AMP Workspace'), fetch,
                             lambda x: f'{x.get("alias", "-")} | {x["workspaceId"]} | {x["arn"]}', lambda x: x['workspaceId'],
                             require_selection=bool(self.state.get('resource_strategy')))
        workspace_id = row['workspaceId']
        args = ('--workspace-id', workspace_id)
        payload = self.aws.read('amp', 'describe-workspace', *args)
        ws = payload.get('workspace') if isinstance(payload, dict) else None
        status_info = ws.get('status') if isinstance(ws, dict) else None
        status = status_info.get('statusCode') if isinstance(status_info, dict) else None
        if not isinstance(status, str) or not status or (status == 'ACTIVE' and not all(
            isinstance(ws.get(key), str) and ws[key] for key in ('arn', 'prometheusEndpoint')
        )):
            raise SetupError(tr('AWS did not report the status or endpoint needed for Prometheus workspace {0}. Verify it with the read-only command and select it again, or select a different workspace.',
                                workspace_id),
                             details=(aws_command(self.aws.region, 'amp', 'describe-workspace', *args),))
        if status != 'ACTIVE':
            raise SetupError(tr('Prometheus workspace {0} is {1}. Select an ACTIVE workspace, or refresh the list when this workspace becomes ACTIVE.',
                                workspace_id, status))
        return ws

    def manual_metrics_workspace(self):
        region = self.aws.region
        workspace = r'ws-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}'
        example = f'arn:aws:aps:{region}:123456789012:workspace/ws-01234567-89ab-cdef-0123-456789abcdef'
        fields = [('arn', tr('AMP workspace ARN'), None,
                   pattern(rf'arn:(aws(?:-[a-z0-9]+)*):aps:{re.escape(region)}:[0-9]{{12}}:workspace/{workspace}', example)),
                  ('prometheusEndpoint', tr('Prometheus endpoint from AMP workspace details'), None, https_endpoint)]

        checks = [tr('In Amazon Managed Service for Prometheus → Workspaces, open the workspace details. Confirm that Kafka can reach the endpoint and has permission to write metrics.')]

        def commands(values):
            return [
                VerificationCommand(
                    aws_command(region, 'amp', 'describe-workspace', '--workspace-id', values['arn'].rsplit('/', 1)[1],
                                '--output', 'json'),
                    tr('Under workspace, arn and prometheusEndpoint must match your inputs. status.statusCode must be ACTIVE. If the workspace is still creating, wait for ACTIVE and check again.')),
            ]

        return self.manual_fields(tr('AMP Workspace'), fields, checks, commands, source=(
            tr('In Amazon Managed Service for Prometheus → All workspaces, open the active workspace in {0} and copy its ARN and Remote write URL.', region),
            tr('Use the base workspace URL. Remove /api/v1/remote_write from the Remote write URL, or copy workspace.prometheusEndpoint from the AWS CLI.'),
            'https://docs.aws.amazon.com/prometheus/latest/userguide/AMP-find-workspace-details.html',
        ))

    def label_input(self, title):
        self.ui.explain(tr('Press Enter on an empty input to skip. Paste a JSON object for one label or a JSON array for several labels.'))
        self.ui.label(tr('One label'))
        self.ui.show('{"name":"Environment","value":"dev"}')
        self.ui.label(tr('Several labels'))
        self.ui.show('[{"name":"Environment","value":"dev"},{"name":"Team","value":"platform"}]')
        raw = self.ui.prompt(title, '[]')
        while True:
            try:
                return self.parse_label_pairs(raw)
            except SetupError as error:
                self.ui.explain(str(error))
                raw = self.ui.prompt(title, '[]', initial=raw if raw.isprintable() else '')

    @staticmethod
    def parse_label_pairs(raw, *, allow_assignments=False):
        if not raw:
            return []
        if allow_assignments and not raw.startswith(('{', '[')):
            rows = []
            for index, entry in enumerate(raw.split(','), 1):
                name, separator, value = entry.partition('=')
                if not separator:
                    raise SetupError(tr('Tag {0} needs an equals sign. Enter it as Name=Value, for example Team=platform.', index))
                rows.append({'name': name.strip(), 'value': value.strip()})
        else:
            def unique_fields(pairs):
                fields = {}
                for field, value in pairs:
                    if field in fields:
                        raise SetupError(tr('JSON field {0} appears twice in one object. Keep a single occurrence.',
                                            repr(field)))
                    fields[field] = value
                return fields

            try:
                rows = json.loads(raw, object_pairs_hook=unique_fields)
            except json.JSONDecodeError as error:
                raise SetupError(tr('Invalid JSON at line {0}, column {1}. Check double quotes and commas, or copy one of the examples above.',
                                    error.lineno, error.colno)) from None
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list) or len(rows) > 20:
            raise SetupError(tr('Enter up to 20 labels using one of the formats shown above.'))
        names = set()
        for index, row in enumerate(rows, 1):
            if not isinstance(row, dict) or set(row) != {'name', 'value'} or not all(
                isinstance(value, str) and value.strip() for value in row.values()
            ):
                if allow_assignments:
                    raise SetupError(tr('Tag {0} needs a non-empty name and value. Use Name=Value, or use "name" and "value" as JSON string fields.',
                                        index))
                raise SetupError(tr('Label {0} needs exactly two fields, "name" and "value", both non-empty strings. Fix or remove that label.', index))
            name = row['name']
            if name in names:
                raise SetupError(tr('Label name {0} is repeated. Rename or remove the duplicate.', name))
            names.add(name)
        return rows

    def custom_tags(self):
        tags = self.state.get('tags')
        if tags:
            self.ui.explain(tr('Enter replacement tags, press Enter to keep the current tags, or enter [] to remove all custom tags.'))
        else:
            self.ui.explain(tr('Enter Name=Value. Separate multiple tags with commas. Press Enter on an empty input to skip.'))
        self.ui.show('Environment=dev,Team=platform')
        self.ui.explain(tr('You can also paste JSON using "name" and "value", as one object or an array.'))
        self.ui.show('{"name":"Environment","value":"dev"}')
        entered = ''
        while True:
            entered = self.ui.prompt(tr('AWS resource tags (optional)'), initial=entered)
            if not entered and tags:
                return
            try:
                rows = self.parse_label_pairs(entered, allow_assignments=True)
                for index, row in enumerate(rows, 1):
                    self.validate_resource_tag(row, index)
            except SetupError as error:
                self.ui.explain(tr('\nERROR: {0}\n', error))
                continue
            self.state['tags'] = rows
            return

    @staticmethod
    def validate_resource_tag(row, index):
        for field, limit in [('name', 128), ('value', 256)]:
            text = row[field]
            if len(text) > limit:
                raise SetupError(tr('Tag {0}: shorten "{1}" to {2} characters or fewer. It currently has {3}.',
                                    index, field, limit, len(text)))
            invalid = next((char for char in text if not (
                char.isalnum() or unicodedata.category(char) == 'Zs' or char in '_.:/=+-@'
            )), None)
            if invalid:
                raise SetupError(tr('Tag {0}: remove {1} from "{2}". Use letters, numbers, spaces or _ . : / = + - @.',
                                    index, repr(invalid), field))
        name = row['name']
        if name.lower().startswith(('aws:', 'automq')):
            raise SetupError(tr('Tag name {0} uses a reserved prefix. Rename it to a name without aws: or automq, such as Team.', name))
        if row['value'].lower().startswith('aws:'):
            raise SetupError(tr('Tag {0} starts its value with the reserved aws: prefix. Enter a different value.', index))

    def data_bucket(self):
        native = bool(vars(self).get('delivery'))
        if native:
            if not self.state.get('resource_strategy'):
                self.ui.explain(tr('! Data retention · Terraform creates a new bucket only at apply. Uninstall keeps the bucket and its data. S3 charges may continue.'))
            options = [('terraform', tr('Create a dedicated S3 bucket (recommended)')),
                       ('existing', tr('Use an existing S3 data bucket'))]
        else:
            from native_terraform_handoff import native_ec2_vm
            existing = (tr('Enter an existing Kafka data bucket name') if self.manual_enabled('buckets')
                        else tr('Select or create a Kafka data bucket'))
            managed = tr('Let AutoMQ Console create and manage the Kafka data bucket (recommended)')
            if native_ec2_vm(self.state):
                managed = tr('{0} · Unavailable with Terraform on EC2', tr('Console-managed Kafka data bucket'))
                self.ui.explain(tr('For Terraform on EC2, enter or select a dedicated Kafka bucket. A bucket managed by Console is not supported.'))
            else:
                self.ui.explain(tr('If another team manages your S3 storage, ask them for the bucket name.'))
            options = [('managed', managed), ('existing', existing)]
        mode = self.option(tr('Data Bucket'), options, 'terraform' if native else None,
                           option_id='kafka.bucket.source', legacy_titles=('Data Bucket',))
        if mode == 'terraform':
            self._fixed_step = bool(self.state.get('resource_strategy'))
            key = 'kafka.bucket.generated'
            name = self.ui.remembered_input('generated', key, self.state.get('terraform_data_bucket'))
            if not name:
                name = 'automq-data-' + uuid.uuid4().hex
            self.ui.remember_input('generated', key, name)
            self.state.update(data_bucket=name, terraform_data_bucket=name)
            if not self.state.get('resource_strategy'):
                self.ui.explain(tr('New Kafka data bucket · {0} (retained after uninstall)', name))
            return
        if self.state.pop('terraform_data_bucket', None):
            self.state.pop('data_bucket', None)
        if mode == 'managed':
            super().data_bucket()
            self.state['data_bucket'] = None
            return
        return self.resource('buckets', self.discover_data_bucket, self.manual_data_bucket)

    def manual_data_bucket(self):
        region = self.aws.region
        ops = self.state['home']['opsBucket']['bucketName']

        def name(value):
            value = bucket_name(value)
            if value == ops:
                raise SetupError(tr('The Ops Bucket stores operational data. Enter the name of a different bucket for Kafka data.'))
            return value

        fields = [('name', tr('Existing Kafka data bucket name'), self.state.get('data_bucket'), name)]
        checks = [tr('In Amazon S3, open the bucket and check its Region, tags and Management → Lifecycle rules. If it uses a customer-managed KMS key, ask its owner to verify that the Kafka role can use the key.')]

        def commands(values):
            bucket = values['name']
            return [
                VerificationCommand(
                    aws_command(region, 's3api', 'get-bucket-location', '--bucket', bucket, '--output', 'json'),
                    tr('LocationConstraint must indicate {0}. AWS can return null for us-east-1 or EU for eu-west-1.', region)),
                VerificationCommand(
                    aws_command(region, 's3api', 'get-bucket-tagging', '--bucket', bucket, '--output', 'json'),
                    tr('TagSet must not contain Key automqVendor with Value automq. NoSuchTagSet means no tags are configured and meets this check.'),
                    expected_error='NoSuchTagSet'),
                VerificationCommand(
                    aws_command(region, 's3api', 'get-bucket-lifecycle-configuration', '--bucket', bucket,
                                '--output', 'json'),
                    tr('In Rules, check each rule with Status Enabled for Expiration, NoncurrentVersionExpiration, Transitions, NoncurrentVersionTransitions or AbortIncompleteMultipartUpload. If any appear, ask the owner to review the rules or use another bucket. NoSuchLifecycleConfiguration means no rules are configured.'),
                    expected_error='NoSuchLifecycleConfiguration'),
            ]

        values = self.manual_fields(tr('Data Bucket'), fields, checks, commands, source=(
            tr('In Amazon S3 → General purpose buckets, find a Kafka data bucket in {0} and copy its bucket name from the list.', region),
            tr('Use a different bucket from the operations bucket {0}.', ops) if vars(self).get('delivery') else
            tr('Choose a bucket separate from the Ops Bucket {0}. If you need a new data bucket, return to the previous step and let AutoMQ Console create it.', ops),
            'https://docs.aws.amazon.com/AmazonS3/latest/userguide/view-bucket-properties.html',
        ))
        self.state['data_bucket'] = values['name']

    def discover_data_bucket(self):
        from resources import bucket_command, s3_bucket_choices

        ops_bucket = self.state['home']['opsBucket']['bucketName']
        row = self.ui.choose(tr('Data Bucket'),
            lambda: s3_bucket_choices(self.aws, excluded=(ops_bucket,), region=self.aws.region, ui=self.ui),
            lambda x: f'{x["Name"]} | arn:aws:s3:::{x["Name"]}', lambda x: x['Name'],
            require_selection=bool(self.state.get('resource_strategy')),
            prepare=lambda: bucket_command(self.directory, self.state),
            prepare_label=tr('c. Create a Kafka data bucket'))
        name = row['Name']
        with operation(self.ui.show,tr('Checking Bucket Region and lifecycle'), stage='s3.bucket_checks'):
            region = self.aws.read('s3api','get-bucket-location','--bucket',name).get('LocationConstraint') or 'us-east-1'
            if region == 'EU': region = 'eu-west-1'
            if region != self.aws.region:
                if vars(self).get('delivery'):
                    raise SetupError(tr('Data bucket {0} is in {1}. Select an existing bucket in {2}.', name, region, self.aws.region))
                raise SetupError(tr('Data bucket {0} is in {1}. Kafka requires a data bucket in {2}. Select a bucket in that Region or go back to let Console create one.',
                                    name, region, self.aws.region))
            bucket_tags = read_aws_list(self.aws, 's3api', 'get-bucket-tagging', 'TagSet', '--bucket', name,
                                       required={'Key': str, 'Value': str})
            if any(tag['Key'] == 'automqVendor' and tag['Value'] == 'automq' for tag in bucket_tags):
                if vars(self).get('delivery'):
                    raise SetupError(tr('Console manages bucket {0}. Choose a different bucket managed by your team.', name))
                raise SetupError(tr('Data bucket {0} is tagged as managed by AutoMQ Console. Select a different bucket you manage, or let Console create a new one.',
                                    name))
            rules = read_aws_list(self.aws, 's3api', 'get-bucket-lifecycle-configuration', 'Rules', '--bucket', name,
                                  required={'Status': str})
            incompatible_actions = ('Expiration', 'NoncurrentVersionExpiration', 'AbortIncompleteMultipartUpload',
                                    'Transitions', 'NoncurrentVersionTransitions')
            actions = sorted({action for rule in rules if rule.get('Status') == 'Enabled'
                              for action in incompatible_actions if action in rule})
            if actions:
                raise SetupError(tr('Data bucket {0} has enabled lifecycle actions that can affect Kafka data: {1}. Use a different bucket or ask its owner to review the lifecycle rules before selecting this bucket again.',
                                    name, ', '.join(actions)))
        self.ui.explain(tr('If the bucket uses a customer-managed KMS key, ask the key administrator to check both the Kafka IAM role’s permissions and the KMS key policy before deployment.'))
        self.state['data_bucket'] = name

    def security_group(self, fs=False):
        from resources import sg_rules
        rules = sg_rules(self.state,fs)
        if not resources_plan.automatic(self, 'fs_sg' if fs else 'cluster_sg'):
            # Group only identical sources. Each port keeps its reviewed purpose.
            for source in dict.fromkeys(cidr for _, cidr, _ in rules):
                self.ui.label(tr('Allowed source · {0}', source))
                for port, cidr, purpose in rules:
                    if cidr == source:
                        self.ui.explain('• ' + tr('TCP {0} · {1}', port, tr(purpose)))
            self.ui.show('')
        existing = (tr('Enter existing security group IDs') if self.manual_enabled('network')
                    else tr('Select existing security groups in this VPC') if vars(self).get('delivery')
                    else tr('Select or create security groups in this VPC'))
        managed = tr('Let AutoMQ Console create the security group at deployment (recommended)')
        from native_terraform_handoff import native_ec2_vm
        delivery = bool(vars(self).get('delivery'))
        native_mode = (native_ec2_vm(self.state) and (delivery or not self.manual_enabled('network'))) or (
            delivery and self.state.get('console_mode') == 'existing' and self.state.get('deploy_type') == 'IAAS')
        eks_group = bool(fs and vars(self).get('delivery') and resources_plan.eks_efs(self.state)
                         and self.state.get('efs_node_source'))
        native = (native_mode or eks_group) and bool(self.state.get('data_bucket')) and self.state.get('dns_mode') == 'private'
        if native_mode and not native:
            self.ui.explain(tr('To create a security group with Terraform, first select private DNS and a dedicated Kafka data bucket. Otherwise, choose an existing group.'))
        if not fs and self.state.get('deploy_type') == 'IAAS':
            managed = tr('Let AutoMQ Console create the security group at deployment')
            managed = tr('{0} · Not supported by native Terraform Provider 0.4.10', managed)
            if not self.state.get('resource_strategy'):
                self.ui.explain(tr('AutoMQ Provider 0.4.10 cannot pass the Kafka client network rules to Console. Use a group that allows the listed traffic or, when offered, create one with the AWS provider.'))
        elif fs and native_ec2_vm(self.state):
            managed = tr('Let AutoMQ Console create the security group at deployment')
            managed = tr('{0} · Unavailable with Terraform on EC2', managed)
        options = [('managed', managed), ('existing', existing)]
        purpose = 'fs-sg' if fs else 'cluster-sg'
        status = None
        if native:
            from native_terraform_foundation import legacy_status
            from native_terraform_lifecycle import NativeError
            try:
                status = legacy_status(self.directory, purpose) if vars(self).get('delivery') else None
            except (NativeError, OSError, ValueError, KeyError, TypeError):
                status = 'unknown'
            if status not in (None, 'installed', 'destroyed'):
                raise SetupError(tr('An earlier security group operation is unresolved. Keep the original folder and check its lifecycle status before continuing.'))
            if status == 'installed':
                options = [('terraform', tr('Verify and reuse the security group created by this deployment'))]
            else:
                if status == 'destroyed':
                    self.ui.explain(tr('The previous group was deleted. Choose again. A new group requires a separate deployment plan and your approval. The old records stay unchanged.'))
                if not self.state.get('resource_strategy'):
                    self.ui.explain(tr('Configuration and export do not create a security group. Review its rules before applying the Terraform plan.'))
                label = (tr('Create a dedicated security group at deployment (recommended)')
                         if vars(self).get('delivery') else tr('Create a dedicated security group at deployment'))
                options.insert(0, ('terraform', label))
        prepared = vars(self).get('delivery') and (fs or self.state.get('deploy_type') == 'IAAS')
        if prepared:
            options = [row for row in options if row[0] != 'managed']
        default = 'terraform' if native and vars(self).get('delivery') else None
        mode = self.option(tr('Security group preparation'), options, default,
                           option_id=('kafka.sg.' + purpose) if native or (fs and resources_plan.eks_efs(self.state)) else None, single=True)
        self.state.get('terraform_groups', {}).pop(purpose, None)
        if mode == 'terraform':
            self._fixed_step = bool(self.state.get('resource_strategy')) and not eks_group
            from native_terraform_foundation import prepare_security_group
            return prepare_security_group(self, purpose, rules)
        if mode == 'managed':
            self.confirm_deferred_permissions(tr('AutoMQ Console will create a security group with the rules shown above when it deploys Kafka.'))
            return []
        return self.resource('network', lambda: self.discover_security_groups(fs, rules),
                             lambda: self.manual_security_groups(fs, rules))

    def manual_security_groups(self, fs, rules):
        vpc = self.state['vpc']['VpcId']

        def group_ids(value):
            groups = [ec2_id('sg')(item) for item in value.split(',')]
            if len(set(groups)) != len(groups):
                raise SetupError(tr('Enter each security group ID once. Separate multiple IDs with commas.'))
            return groups

        def checks(values):
            return [tr('In Amazon EC2 → Security Groups, review the VPC ID and inbound rules for each group. Together they must allow these sources and ports. Confirm the required outbound connections as well.'),
                    *(tr('TCP {0} | {1} | {2}', port, cidr, purpose) for port, cidr, purpose in rules)]

        def commands(values):
            if fs and self.state.get('efs_node_source'):
                return [VerificationCommand(
                    aws_command(self.aws.region, 'ec2', 'describe-security-groups', '--group-ids', *values['ids']),
                    tr('Check TCP 2049 from source group {0} in UserIdGroupPairs.', self.state['efs_node_source']))]
            return [
                VerificationCommand(
                    aws_command(self.aws.region, 'ec2', 'describe-security-groups', '--group-ids', *values['ids'],
                                '--output', 'json'),
                    tr('In SecurityGroups, match each GroupId and check VpcId is {0}. For each required rule, IpPermissions must contain TCP (IpProtocol tcp or 6) with FromPort and ToPort covering the port and IpRanges.CidrIp covering its source. An all-protocol rule (IpProtocol -1) can also cover it. Ask the network team to add any missing rules or choose another group.', vpc)),
            ]

        title = tr('WAL file system security group') if fs else tr('Cluster security group')
        values = self.manual_fields(title,
                                    [('ids', tr('Security group IDs separated by commas'), None, group_ids)],
                                    checks, commands, source=(
                                        tr('In EC2 → Security Groups, filter by VPC ID {0}. Copy the IDs from the Security group ID column of the groups that allow the required traffic.', vpc),
                                        'https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html',
                                    ))
        return [{'GroupId': group, 'VpcId': vpc} for group in values['ids']]

    def discover_security_groups(self, fs, rules):
        from resources import sg_command, validate_sg

        def fetch():
            vpc = self.state['vpc']['VpcId']
            rows = read_aws_list(self.aws, 'ec2', 'describe-security-groups', 'SecurityGroups',
                                 '--filters', f'Name=vpc-id,Values={vpc}',
                                 required={'GroupId': str, 'GroupName': str, 'VpcId': str})
            return security_groups(self.ui, rows, vpc, rules)
        groups=self.multi(tr('Security groups'),fetch(),lambda x:f'{x["GroupName"]} | {x["GroupId"]}',fetch=fetch,
            prepare=lambda:sg_command(self.directory,self.state,'fs-sg' if fs else 'cluster-sg',rules),
            prepare_label=tr('c. Create a security group with the displayed rules'))
        mismatched = [group['GroupId'] for group in groups if group['VpcId'] != self.state['vpc']['VpcId']]
        if mismatched:
            raise SetupError(tr('Security groups {0} are outside the selected VPC {1}. Choose groups in that VPC.',
                                ', '.join(mismatched), self.state['vpc']['VpcId']))
        combined={'VpcId':self.state['vpc']['VpcId'],'IpPermissions':[r for g in groups for r in g.get('IpPermissions',[])],
                  'IpPermissionsEgress':[r for g in groups for r in g.get('IpPermissionsEgress',[])]}
        with operation(self.ui.show,tr('Checking selected security-group rules'), stage='network.security_group_rules'):
            validate_sg(combined,self.state['vpc']['VpcId'],rules)
        self.ui.explain(tr('The selected security groups allow the required inbound traffic. Test connectivity from the client and workload networks after deployment.'))
        return groups

    def cluster_sg(self):
        self.state['cluster_security_groups'] = self.security_group()

    def efs_default_subnets(self):
        s = self.state
        rows = s.get('subnets', [])
        if (not s.get('resource_strategy') or s.get('resource_overrides', {}).get('fs_subnets')
                or not rows or len(rows) != s.get('az_count')
                or len({r.get('AvailabilityZone') for r in rows}) != len(rows)
                or not all(r.get('AvailabilityZone') and r.get('SubnetId') for r in rows)
                or len({r['SubnetId'] for r in rows}) != len(rows)
                or s['filesystem'].get('subnetIds') not in (None, [], [r['SubnetId'] for r in rows])):
            return None
        for row in rows:
            if (row.get('VpcId') != s['vpc']['VpcId']
                    or row.get('State', 'available' if self.manual_enabled('network') else None) != 'available'
                    or not row.get('CidrBlock') or type(row.get('AvailableIpAddressCount')) is not int
                    or row['AvailableIpAddressCount'] < self.efs_budget(row['SubnetId'])):
                return None
        return rows

    def efs_budget(self, identifier):
        s = self.state
        nodes = math.ceil(s.get('node_count', 3) / len(s['subnets']))
        compute = nodes if identifier in {r['SubnetId'] for r in s['subnets']} else 0
        lb = 8 if identifier in {r['SubnetId'] for r in s.get('lb_subnets', [])} else 0
        console = int(identifier == s.get('console_subnet', {}).get('SubnetId')
                      and s.get('console_mode') == 'new' and s.get('deploy_type') == 'IAAS')
        return compute + lb + console + 1

    def fs_subnets(self):
        azs = [x['AvailabilityZone'] for x in self.state['subnets']]
        rows = self.efs_default_subnets()
        if not rows:
            if self.state.get('resource_strategy'):
                self.ui.explain(tr('Choose one mount target per Kafka zone. Reserve one free IP in addition to Kafka and load balancer capacity.'))
            rows = self.subnets(tr('EFS mount-target subnets'), len(azs), azs, ip_budget=self.efs_budget)
        self.state['filesystem']['subnetIds'] = [x['SubnetId'] for x in rows]

    def fs_sg(self):
        s = self.state
        s.pop('efs_node_source', None)
        derived = False
        if resources_plan.eks_efs(s) and vars(self).get('delivery') and s.get('resource_strategy'):
            try:
                if (self.manual_enabled('network') or self.manual_enabled('eks')
                        or s.get('capacity_mode') not in ('managed', 'karpenter')
                        or (s['capacity_mode'] == 'karpenter' and not s.get('karpenter_nodepool'))):
                    raise SetupError(tr('Manual entry cannot verify the node security group.'))
                sources = self.verified_software_efs_source_groups(s['vpc']['VpcId'])
                if len(sources) == 1:
                    source = sources[0]['GroupId']
                    derived = True
                else:
                    source = self.ui.choose(tr('Which shared node group may access EFS on TCP 2049?'),
                        lambda: sources, lambda g: g['GroupName'] + ' | ' + g['GroupId'],
                        lambda g: g['GroupId'], refresh=False, require_selection=True)['GroupId']
                s['efs_node_source'] = source
                self.ui.explain(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', source))
            except SetupError as error:
                self.ui.explain(error.message)
                self.ui.explain(tr('Cannot verify the EFS source. Check the node group or provide the source group ID approved by your administrator.'))
                if not (self.manual_enabled('network') or self.manual_enabled('eks')):
                    action = self.option(tr('EFS access'), [('retry', tr('Refresh node security groups')),
                        ('manual', tr('Enter a reviewed source group ID')), ('back', tr('Return to EKS checks'))],
                        require_selection=True)
                    if action == 'retry':
                        raise RetryNode()
                    if action == 'back':
                        raise Back(target='eks_prerequisites')
                label = tr('EFS source security group')
                fields = [('source', tr('Kafka node security group ID'), None, ec2_id('sg'))]
                values = self.manual_fields(label, fields, lambda v: [
                    tr('Check that every Kafka node uses {0} in VPC {1}. All members of this group can reach EFS on TCP 2049.',
                       v['source'], s['vpc']['VpcId'])], lambda v: [VerificationCommand(
                    aws_command(self.aws.region, 'ec2', 'describe-security-groups', '--group-ids', v['source']),
                    tr('Verify VpcId and the node group or EC2NodeClass attachment before deployment.'))])
                s['efs_node_source'] = values['source']
        groups = self.security_group(True)
        if derived and 'fs-sg' in s.get('terraform_groups', {}):
            self._fixed_step = True
        if groups:
            self.state['filesystem']['securityGroups'] = [x['GroupId'] for x in groups]
        else:
            self.state['filesystem'].pop('securityGroups', None)

    def console_subnet(self):
        vpc = self.state['vpc']['VpcId']
        if self.state['console_mode'] == 'existing':
            self.ui.explain(tr('Select the subnet where the existing Console actually runs in VPC {0}. The wizard uses it to check the Console network path.', vpc))
            self.state['console_subnet'] = self.subnets(tr('Console subnet'), 1, require_nat=self.state.get('deploy_type') == 'K8S')[0]
            return

        kafka_subnets = self.state['subnets']
        shared_min_ips = math.ceil(self.state.get('node_count', 3) / len(kafka_subnets)) + 1
        mount_ids = set(self.state.get('filesystem', {}).get('subnetIds', []))
        kafka_ids = {row['SubnetId'] for row in kafka_subnets}
        previous_id = self.state.get('console_subnet', {}).get('SubnetId')
        reusable = [row for row in kafka_subnets if row.get('VpcId') == vpc
                    and isinstance(row.get('AvailableIpAddressCount'), int)
                    and row['AvailableIpAddressCount'] >= shared_min_ips + int(row['SubnetId'] in mount_ids)]
        default = next((row for row in reusable if row['SubnetId'] == previous_id), reusable[0] if reusable else None)
        if default:
            self.ui.explain(tr('The suggested Kafka subnet is {0} in {1}. Its recorded free IPv4 addresses cover the planned nodes in this Availability Zone and one Console instance.',
                               default['SubnetId'], default['AvailabilityZone']))
            choice = self.option(tr('Where should the EC2 Console run?'), [
                ('reuse', recommendation_label('Reuse the suggested Kafka subnet', tr('your network team allows both workloads in one subnet'))),
                ('separate', 'Choose a different subnet in the deployment VPC'),
            ], 'separate' if previous_id and previous_id != default['SubnetId'] else 'reuse')
            if choice == 'reuse':
                self.state['console_subnet'] = default
                return
        else:
            self.ui.explain(tr('The selected Kafka subnets do not show enough free IPv4 addresses for Kafka and Console together. Choose a separate subnet in VPC {0}.', vpc))

        while True:
            subnet = self.subnets(tr('Console subnet'), 1, ip_budget=lambda sid:
                                  (shared_min_ips if sid in kafka_ids else 1) + int(sid in mount_ids))[0]
            required = (shared_min_ips if subnet['SubnetId'] in kafka_ids else 1) + int(subnet['SubnetId'] in mount_ids)
            if subnet['AvailableIpAddressCount'] >= required:
                self.state['console_subnet'] = subnet
                return
            self.ui.show_error(tr('The selected subnet has too few free IP addresses for Console'), SetupError(
                tr('Subnet {0} has {1} free IPv4 addresses. The Kafka and Console plan needs at least {2} in this subnet.',
                   subnet['SubnetId'], subnet['AvailableIpAddressCount'], required),
                recovery=(tr('Select a separate subnet in the same VPC, or use a Kafka subnet with enough free addresses and try again.'),),
            ))

    def console_source(self):
        if self.manual_enabled('network'):
            self.show_input_source((
                tr('Ask your network team for the IPv4 CIDR that will reach the private Console over SSH and from the browser. Use the office or VPN source range as seen from the Console subnet.'),
            ), None)
        super().console_source()
        self.ui.show(tr('Console subnet: {0}', self.state["console_subnet"]["SubnetId"]))

    def console_sg(self):
        from native_terraform_handoff import native_ec2_vm
        native = bool(vars(self).get('delivery')) and native_ec2_vm(self.state)
        if native and not self.state.get('resource_strategy'):
            self.ui.explain(tr('Terraform creates only the group for your final access method. For a public trial, only the approved IPv4 address can reach SSH and the web page.'))
        previous = self.state.get('console_security_group', {})
        while True:
            reuse = (tr('Enter an existing Console security group ID') if self.manual_enabled('network')
                     else tr('Use an existing Console security group'))
            options = [('existing', reuse)]
            if not vars(self).get('delivery'):
                options.append(('create', 'Let the wizard create a dedicated Console security group at installation (recommended)'))
            if native:
                options.insert(0, ('create', tr('Create a dedicated security group at deployment (recommended)')))
            choice = self.option(tr('How should Console get its security group?') if native else
                                 tr('How will you prepare the Console security group?'), options,
                                 'existing' if previous.get('GroupId') else 'create', single=True,
                                 option_id='console.sg.source' if native else None)
            if choice == 'create':
                vpc, source = self.state['vpc']['VpcId'], self.state['console_source']
                self._fixed_step = bool(self.state.get('resource_strategy'))
                name = previous.get('GroupName') if previous.get('CreateAtInstall') else self.ui.remembered_input('generated', 'console.sg.name')
                if not name or not re.fullmatch('automq-setup-' + re.escape(self.state['name']) + '-console-sg-[0-9a-f]{12}', name):
                    name = self.new_console_group_name()
                self.ui.remember_input('generated', 'console.sg.name', name)
                if not self.state.get('resource_strategy'):
                    self.ui.explain(tr('The installer will create security group {0} in VPC {1}. It will allow SSH (TCP 22) and the Console web interface (TCP 8080) from {2}.', name, vpc, source))
                    self.ui.explain(tr('The security group uses the default AWS outbound rule, which allows all outbound traffic.'))
                    self.ui.explain(tr('The installation AWS identity needs ec2:DescribeSecurityGroups, ec2:CreateSecurityGroup, ec2:CreateTags and ec2:AuthorizeSecurityGroupIngress.'))
                self.state['console_security_group'] = {
                    'GroupName': name, 'VpcId': vpc, 'SourceCidr': source, 'CreateAtInstall': True,
                }
                return
            try:
                if self.state.get('console_security_group', {}).get('CreateAtInstall'):
                    self.state.pop('console_security_group')
                return self.resource('network', super().console_sg, self.manual_console_sg)
            except Back:
                if self.state.get('resource_strategy') or (vars(self).get('delivery') and not native):
                    raise
                continue

    def manual_console_sg(self):
        vpc, source = self.state['vpc']['VpcId'], self.state['console_source']
        previous = self.state.get('console_security_group', {})
        fields = [('GroupId', tr('Console security group ID'), previous.get('GroupId'), ec2_id('sg'))]
        checks = [tr('In Amazon EC2 → Security Groups, inspect the group’s Details, Inbound rules and Outbound rules.')]
        values = self.manual_fields(
            tr('Console security group'), fields, checks,
            lambda values: [
                VerificationCommand(
                    aws_command(self.aws.region, 'ec2', 'describe-security-groups', '--group-ids', values['GroupId'],
                                '--output', 'json'),
                    tr('In SecurityGroups, match the GroupId and check VpcId is {0}. In IpPermissions, verify TCP 22 (SSH) and TCP 8080 (Console) allow source {1}. In IpPermissionsEgress, verify TCP 443 to the required HTTPS destinations. Ask the network team to correct missing rules.', vpc, source)),
            ], source=(
                tr('In EC2 → Security Groups, filter by VPC ID {0}. Copy the Security group ID for a group that allows SSH and Console access from {1}.', vpc, source),
                'https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html',
            ),
        )
        self.state['console_security_group'] = dict(values, VpcId=vpc)

    def new_console_group_name(self):
        return f'automq-setup-{self.state["name"]}-console-sg-{uuid.uuid4().hex[:12]}'

    def console_key(self, *, key_only=False):
        previous = self.state.get('console_key_pair', {})
        from native_terraform_handoff import native_ec2_vm
        if vars(self).get('delivery') and native_ec2_vm(self.state):
            if not self.state.get('resource_strategy'):
                self.ui.explain('• ' + tr('A dedicated key keeps Console access separate. Configuration and export create no keys.'))
                self.ui.explain('• ' + tr('At deployment the operator keeps the private key in ~/.automq-console-keys/. Terraform imports only the public key after approval.'))
            while True:
                choice = self.option(tr('How should Console get its SSH key pair?'), [
                    ('create', tr('Let the wizard create a dedicated SSH key pair (recommended)')),
                    ('existing', tr('Use an existing EC2 key pair'))],
                    'existing' if previous.get('KeyName') and not previous.get('CreateAtInstall') else 'create',
                    option_id='console.ssh.source')
                key = None
                if choice == 'create':
                    name = self.ui.remembered_input('generated', 'console.ssh.name')
                    if previous.get('CreateAtInstall'):
                        name = previous.get('KeyName')
                    if not isinstance(name, str) or not re.fullmatch(r'automq-console-[0-9a-f]{16}', name):
                        name = 'automq-console-' + uuid.uuid4().hex[:16]
                    self.ui.remember_input('generated', 'console.ssh.name', name)
                    key = {'KeyName': name, 'CreateAtInstall': True}
                try:
                    if key_only:
                        # Reviewing a key must not silently select a newer AMI.
                        return self.resource('ec2', lambda: super(AWSWizard, self).console_key(key, key_only=True),
                                             lambda: self.manual_console_key(key, key_only=True))
                    return self.resource('ec2', lambda: self.discover_console_key(key), lambda: self.manual_console_key(key))
                except Back:
                    if self.state.get('resource_strategy'):
                        raise
                    continue
        while True:
            options = [('existing', tr('Use an existing EC2 key pair'))]
            if not vars(self).get('delivery'):
                options.append(('create', tr('Let the wizard create an SSH key pair at installation')))
            choice = self.option(tr('How will you provide the Console SSH key?'), options,
                                 'create' if previous.get('CreateAtInstall') else 'existing', single=True)
            key = None
            if choice == 'create':
                key = previous if previous.get('CreateAtInstall') else {
                    'KeyName': f'automq-console-{uuid.uuid4().hex[:16]}', 'CreateAtInstall': True,
                }
                self.ui.explain(tr('At installation, the installer will create {0} in AWS Region {1}. It saves the private key as {2} in the installation folder and uses it for SSH automatically.',
                                   key['KeyName'], self.aws.region, '.console-ssh-key'))
                self.ui.explain(tr('The installation AWS identity needs ec2:ImportKeyPair and ec2:DescribeKeyPairs.'))
            try:
                return self.resource('ec2', lambda: self.discover_console_key(key), lambda: self.manual_console_key(key))
            except Back:
                if vars(self).get('delivery'):
                    raise
                continue

    def manual_console_key(self, key=None, *, key_only=False):
        region = self.aws.region
        zone = self.state['console_subnet']['AvailabilityZone']
        previous_key = self.state.get('console_key_pair', {})
        previous_ami = self.state.get('console_ami', {})
        fields = [('ImageId', tr('Amazon Linux 2023 x86_64 AMI ID for Console'), previous_ami.get('ImageId'), ec2_id('ami')),
                  ('RootDeviceName', tr('AMI root device name'), previous_ami.get('RootDeviceName', '/dev/xvda'),
                   pattern(r'/dev/(?:xvd|sd)[a-z][0-9]*', '/dev/xvda'))]
        checks = [tr('In EC2, check AMIs and Instance Types in this Region.')]
        source = [
            tr('In EC2 → AMIs, select an available Amazon Linux 2023 x86_64 image and copy its AMI ID and root device name. The lookup returns the current Amazon Linux 2023 x86_64 AMI ID for this Region.'),
            'https://docs.aws.amazon.com/linux/al2023/ug/ec2.html',
        ]
        if key_only:
            fields.clear()
            checks.append(tr('Keep the reviewed AMI {0} and root device {1}.',
                             previous_ami['ImageId'], previous_ami['RootDeviceName']))
        if key is None:
            default = previous_key.get('KeyName') if not previous_key.get('CreateAtInstall') else None
            fields.insert(0, ('KeyName', tr('EC2 SSH key pair name for Console'), default, nonempty_name))
            checks.append(tr('Confirm the key pair is in this Region and your administrator retains the matching private key for management access.'))
            source[:0] = [
                tr('In EC2 → Key Pairs in {0}, copy the name of the approved management key pair. Console starts on first boot without an SSH installer.', region),
                'https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-key-pairs.html',
            ]

        def commands(values):
            if key_only:
                values = {**previous_ami, **values}
            key_check = []
            if key is None:
                key_check.append(VerificationCommand(
                    aws_command(region, 'ec2', 'describe-key-pairs', '--key-names', values['KeyName'], '--output', 'json'),
                    tr('KeyPairs must contain an entry whose KeyName matches your input. If the key pair is missing, check the Region and name or choose an existing key pair.')))
            return key_check + [
                VerificationCommand(
                    aws_command(region, 'ssm', 'get-parameter', '--name',
                                '/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64', '--output', 'json'),
                    tr('Parameter.Value is the ID of the current AWS-published Amazon Linux 2023 x86_64 AMI. Use it if you need an AMI ID. For a different ID, verify the image details in the next check.')),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-images', '--image-ids', values['ImageId'], '--output', 'json'),
                    tr('In Images, find your ImageId. Check State is available and Architecture is x86_64. Verify from the image Name that it is Amazon Linux 2023 and match RootDeviceName to your input.')),
                VerificationCommand(
                    aws_command(region, 'ec2', 'describe-instance-type-offerings', '--location-type', 'availability-zone',
                                '--filters', f'Name=location,Values={zone}', f'Name=instance-type,Values={CONSOLE_EC2_INSTANCE_TYPE}',
                                '--output', 'json'),
                    tr('InstanceTypeOfferings must contain {0} with Location {1}. If empty, return to the Console subnet step and select a subnet in a zone that offers {0}.',
                       CONSOLE_EC2_INSTANCE_TYPE, zone)),
            ]

        values = self.manual_fields(tr('Console SSH key pair'), fields, checks, commands, source=source,
                                    lookup=aws_command(region, 'ssm', 'get-parameter', '--name',
                              '/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64',
                              '--query', 'Parameter.Value', '--output', 'text'))
        self.state['console_key_pair'] = key or {'KeyName': values['KeyName']}
        if not key_only:
            self.state['console_ami'] = {field: values[field] for field in ('ImageId', 'RootDeviceName')}

    def discover_console_key(self, key=None):
        original = self.state['subnet']
        try:
            self.state['subnet'] = self.state['console_subnet']
            super().console_key(key)
        finally: self.state['subnet'] = original

    def console_password(self):
        super().console_password()
        if vars(self).get('delivery'):
            if self.state['console_deploy'] == 'IAAS':
                from native_terraform_delivery import runtime_notice
                public = self.state.get('console_web_access', {}).get('mode') in ('public-ssh', 'public-http')
                self.ui.explain(runtime_notice('ssh-stdin-v1' if public else 'admin-stdin-v1'))
            else:
                self.ui.explain('• ' + tr('If Terraform manages the Console ServiceAccount, it also creates the configuration Secret. Otherwise have your EKS administrator prepare it before installing Console.'))

    def console_web(self):
        from console_access import https_origin

        private_settings = self.state.pop('console_private_settings', None)
        if private_settings:
            self.state.update(private_settings)
        eks = self.state.get('console_deploy') == 'K8S'
        from native_terraform_handoff import native_ec2_vm
        native = native_ec2_vm(self.state)
        url_label = tr('Use an existing HTTPS address') if native else recommendation_label(
            'Use an existing HTTPS address', tr('you already have a reachable HTTPS address'))
        options = [('url', url_label)]
        previous = self.state.get('console_web_access', {})
        if eks:
            if vars(self).get('delivery'):
                self.ui.explain('• ' + tr('For a trial, use EKS port forwarding for Console and Terraform. You need EKS API access and permission to forward ports. No ALB or Console domain is needed.'))
                local = recommendation_label('Use EKS port forwarding', tr('testing from this computer'))
                options = [('local', local), ('url', tr('Use an existing HTTPS address')),
                           ('ingress', 'Create a private HTTPS entry on EKS')]
            else:
                self.ui.explain(tr('For a short trial on one computer, choose a temporary connection. For regular team access, reuse an HTTPS address or set up a private entry.'))
                local = recommendation_label('Open a temporary Console connection with EKS port forwarding', tr('a trial uses one machine with EKS port-forward access'))
                options.extend([('ingress', 'Create a private HTTPS entry on EKS'), ('local', local)])
        else:
            if not native:
                self.ui.explain(tr('Use the private EC2 address for a short trial from the private network. Use a stable HTTPS address for regular team access.'))
            private = (recommendation_label('Use the private EC2 address', tr('you can reach the Console subnet'))
                       if native and vars(self).get('delivery') else 'Use the private EC2 address')
            options.append(('private', private))
            options.append(('public-https', 'Set up direct public HTTPS on EC2'))
            options.append(('public-ssh', 'Test from a public IP through an SSH tunnel'))
            options.append(('public-http', 'Try Console directly over HTTP using the EC2 public IP'))
        options.append(('api', 'Use OpenAPI only'))
        if native:
            if vars(self).get('delivery'):
                options = [row for row in options if row[0] == 'private']
                options.append(('public-http', 'Direct public IP access (testing only)'))
                # An older checkpoint can explicitly retain its SSH-only choice.
                saved = self.state.get('_choices', {})
                aliases = ('console.web', 'How will you open Console?', tr('How will you open Console?'))
                if previous.get('mode') == 'public-ssh' or any(
                        self.ui.remembered_input('option', k, saved.get(k)) == 'public-ssh' for k in aliases):
                    options.append(('public-ssh', 'Keep the previous SSH tunnel (no public web access)'))
            else:
                self.ui.explain(tr('For Terraform on EC2, use the private address or the SSH tunnel.'))
                options = [(key, tr('{0} · Unavailable with Terraform on EC2', tr(label))
                            if key not in ('private', 'public-ssh') else label) for key, label in options]
        if native and self.state.get('resource_strategy') and not (
                self.state.get('console_key_pair', {}).get('CreateAtInstall')
                and self.state.get('console_security_group', {}).get('CreateAtInstall')):
            self.ui.explain(tr('Reusing a Console key or security group requires private access. Direct public access requires a dedicated key and group.'))
            options = [row for row in options if row[0] not in ('public-ssh', 'public-http')]
        elif native and vars(self).get('delivery') and not self.state.get('console_key_pair', {}).get('CreateAtInstall'):
            self.ui.explain(tr('Public access needs a dedicated key. Go back to the SSH key step to choose one.'))
            options = [row for row in options if row[0] not in ('public-ssh', 'public-http')]
        if native and vars(self).get('delivery') and any(key == 'public-http' for key, _ in options):
            from console_access import web_warning
            self.ui.explain(web_warning())
        default = 'local' if eks else 'private'
        if (native and vars(self).get('delivery') and previous.get('mode') == 'public-ssh'
                and any(key == 'public-ssh' for key, _ in options)):
            default = 'public-ssh'
        mode = self.option(tr('How will you open Console?'), options, default, option_id='console.web',
                           legacy_titles=('How will you open Console?',), fixed_step=bool(vars(self).get('delivery')))
        access = {'mode': mode}
        if mode == 'url':
            title = tr('Console HTTPS address, for example https://console.example.com')
            if self.manual_enabled('network'):
                source = (tr('Use the fixed HTTPS address provided by the team that hosts Console. Copy https:// and the hostname, including the port if your team specifies one.'),)
                self.show_input_source(source, None)
                access['origin'] = self.manual_input(title, previous.get('origin'), https_origin, source=source)
            else:
                access['origin'] = https_origin(self.ui.prompt(title, previous.get('origin')))
        elif mode == 'ingress':
            access = self.resource('acm', lambda: self.discover_console_ingress(previous),
                                   lambda: self.manual_console_ingress(previous))
            subnets = self.subnets(tr('Private ALB subnets in two different availability zones'), 2, min_ips=8)
            if len({subnet['AvailabilityZone'] for subnet in subnets}) != 2:
                raise SetupError(tr('Select two ALB subnets in different availability zones.'))
            access['subnets'] = [subnet['SubnetId'] for subnet in subnets]
            self.ui.explain(tr('After installation, point {0} at the internal ALB. The access check will show its DNS name. Connect your computer to the private network before opening Console.', access['host']))
        elif mode in PUBLIC_EC2_MODES:
            access = self.public_console_access(previous, mode)
        if mode != 'public-https':
            self.state.pop('console_https_tls', None)
        self.state['console_web_access'] = access

    def console_storage(self, *, edit=None):
        from templates.console_efs import ACCESS_POINT, EFSError, FILE_SYSTEM, check_existing

        previous = self.state.get('console_efs', {})
        options = [
            ('ebs', recommendation_label('Use the default EBS data volume', tr('you do not need shared Console storage'))),
            ('create', 'Let the wizard create dedicated Console EFS and a mount target security group at deployment'),
            ('existing', 'Use an existing EFS file system and Access Point'),
        ]
        native = bool(vars(self).get('delivery'))
        if native:
            policy = self.state.get('resource_overrides', {}).get('console_storage')
            if not policy:
                policy = 'create' if self.state.get('resource_strategy') == 'create' else 'existing'
            if previous.get('fileSystemId') and not edit:
                policy = 'existing'
            options = [options[0], ('efs', tr('Create dedicated EFS storage at deployment')
                                    if policy == 'create' else tr(options[2][1]))]
            mode = edit or self.option(tr('Where should Console store its data?'), options,
                                       'efs' if previous else 'ebs', fixed_step=True)
            if mode == 'efs':
                mode = policy
        else:
            mode = self.option(tr('Where should Console store its data?'), options, previous.get('source', 'ebs'), fixed_step=True)
        eks = self.state.get('console_deploy') == 'K8S'
        if mode == 'ebs':
            if eks and self.local_console_placement() and len(self.state.get('console_eks_subnets', [])) > 1:
                # Coming back from EFS or resuming an older multi-zone draft.
                self.console_eks_subnets()
            self.state.pop('console_efs', None)
            if native and eks:
                self.ui.explain(tr('Check the EBS CSI driver and controller. Helm creates a dedicated encrypted gp3 StorageClass and a 20 GiB claim. Wait for the Pod to schedule and the claim to bind. Uninstall retains the PV and disk.'))
            if native and not eks:
                self.state['retain_console_volume'] = True
            return
        self.state.pop('retain_console_volume', None)
        subnets = self.state['console_eks_subnets'] if eks else [self.state['console_subnet']]
        if eks and not native and self.local_console_placement():
            self.ui.explain(tr('For EFS, keep the selected zone or add one subnet per additional zone where the Console Pod can restart.'))
            subnets = self.select_console_subnets(efs=True)
        by_zone = {}
        for subnet in subnets:
            by_zone.setdefault(subnet['AvailabilityZone'], subnet['SubnetId'])
        plan = {'source': mode, 'name': self.state['name'], 'region': self.state['home']['region'],
                'vpc': self.state['vpc']['VpcId'], 'account': self.state['account'],
                'subnets': [{'zone': zone, 'id': value} for zone, value in sorted(by_zone.items())]}
        if eks:
            self.ui.explain(tr('The EFS CSI driver is required. Console runs one Pod and reuses the same data on restart.')
                            if self.local_console_placement() else
                            tr('The EFS CSI driver must be installed. A single Console Pod can restart on another eligible node using the same data. For cross-zone recovery, select Console node subnets in multiple availability zones.'))
            if not self.manual_enabled('eks') and self.state.get('eks_access_handoff') == self.state['console_eks']['arn']:
                evidence = self.state.get('console-eks_evidence', {})
                drivers = evidence.get('drivers', {}).get('items', [])
                if (evidence.get('clusterArn') != self.state['console_eks']['arn']
                        or not any(item.get('metadata', {}).get('name') == 'efs.csi.aws.com' for item in drivers)):
                    raise SetupError(tr('The imported EKS results must confirm the EFS CSI driver for this cluster. Ask the EKS administrator to install the driver and collect fresh results before choosing Console EFS.'))
            elif not self.manual_enabled('eks'):
                from eks_console import check_efs_driver

                with operation(self.ui.show, tr('Checking the EFS CSI driver'), stage='eks.efs_driver'):
                    check_efs_driver(plan['region'], self.state['console_eks'])
        else:
            self.ui.explain(tr('The EC2 Console will mount this EFS file system at /data. Keep the original data and recovery records if the Console instance needs replacing.'))
        if native:
            if eks:
                if self.manual_enabled('eks'):
                    plan['securityGroup'] = self.manual_console_efs_node_group(previous)
                else:
                    plan['securityGroup'] = self.resource('network',
                        lambda: self.discover_console_efs_node_group(previous),
                        lambda: self.manual_console_efs_node_group(previous),
                        read_errors=(AWSReadError, SetupError))
            elif not self.state['console_security_group'].get('CreateAtInstall'):
                plan['securityGroup'] = self.state['console_security_group']['GroupId']
            if mode == 'existing':
                cidrs = {row['SubnetId']: row.get('CidrBlock') for row in subnets}
                # EKS node affinity pins zones, not subnets. A subnet rule
                # alone cannot establish access for a rescheduled Pod.
                if not eks:
                    plan['clientCidrs'] = [cidrs[row['id']] for row in plan['subnets']]
                plan.update(self.select_software_efs(plan, previous, console=True))
            elif mode == 'create':
                for row in subnets:
                    sid = row['SubnetId']
                    required = self.efs_budget(sid) + int(eks) + int(sid in self.state.get('filesystem', {}).get('subnetIds', []))
                    free = row.get('AvailableIpAddressCount')
                    if type(free) is int and free < required:
                        raise SetupError(tr('Subnet {0} needs {1} free IPv4 addresses including the EFS mount target. Go back to select another subnet or use EBS.', sid, required))
            else:
                raise SetupError(tr('Choose Console storage again.'))
            self.ui.explain(tr('Uninstall keeps the file system and access point. Storage charges continue.'))
        elif mode == 'existing':
            self.ui.explain(tr('Provide an encrypted Regional EFS file system and a dedicated Access Point with POSIX UID and GID 1000. Configure mount targets in the selected zones and permit TCP 2049 from the Console nodes.'))
            for key, label, pattern in (
                    ('fileSystemId', tr('Console EFS file system ID'), FILE_SYSTEM),
                    ('accessPointId', tr('Console EFS Access Point ID'), ACCESS_POINT)):
                while True:
                    value = self.ui.prompt(label, previous.get(key)).strip()
                    if re.fullmatch(pattern, value):
                        plan[key] = value
                        break
                    self.ui.explain(tr('Enter a valid identifier for this EFS resource.'))
            if not self.manual_enabled('network'):
                try:
                    check_existing(plan, self.aws.read)
                except EFSError as error:
                    raise SetupError(tr(error.message, *error.values)) from None
        elif eks:
            if self.manual_enabled('eks'):
                plan['securityGroup'] = self.manual_console_efs_node_group(previous)
            else:
                plan['securityGroup'] = self.resource('network',
                    lambda: self.discover_console_efs_node_group(previous),
                    lambda: self.manual_console_efs_node_group(previous))
        elif not self.state['console_security_group'].get('CreateAtInstall'):
            plan['securityGroup'] = self.state['console_security_group']['GroupId']
        if eks:
            self.state['console_eks_subnets'] = subnets
        self.state['console_efs'] = plan

    def discover_console_efs_node_group(self, previous):
        from console_node_network import console_node_security_groups

        cluster = self.state['console_eks']
        if not vars(self).get('delivery'):
            self.ui.explain(tr('Choose a security group shared by the eligible Console nodes in the selected availability zones. EFS will allow TCP 2049 from this group.'))

        def fetch():
            nodes = None
            if self.state.get('eks_access_handoff') == cluster['arn']:
                evidence = self.state.get('console-eks_evidence', {})
                if evidence.get('clusterArn') != cluster['arn']:
                    raise SetupError(tr('Collect current EKS results for the selected Console cluster before choosing its node security group.'))
                nodes = evidence.get('nodes', {}).get('items', [])
            with operation(self.ui.show, tr('Checking security groups attached to eligible Console nodes'), stage='eks.console_node_security_groups'):
                return console_node_security_groups(self.state['home']['region'], cluster,
                                                    self.state['console_eks_subnets'], self.aws.read, nodes=nodes)

        initial = [fetch()] if vars(self).get('delivery') else []
        if initial and len(initial[0]) == 1 and previous.get('securityGroup') in (None, initial[0][0]['GroupId']):
            group_id = initial[0][0]['GroupId']
            self.ui.explain(tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', group_id))
            return group_id

        def candidates():
            groups = initial.pop() if initial else fetch()
            if len(groups) > 1:
                self.ui.explain(tr('Several security groups match. Choose the group dedicated to your Console nodes if one is available.'))
            return [dict(group, recommended=len(groups) == 1) for group in groups]

        def label(group):
            value = f'{group["GroupName"]} | {group["GroupId"]}'
            return tr('{0} (recommended)', value) if group['recommended'] else value

        current = previous.get('securityGroup')
        selected = self.ui.choose(tr('EKS node security group for Console EFS'), candidates, label,
            lambda group: group['GroupId'], current={'GroupId': current} if current else None)
        if selected['GroupId'] not in {group['GroupId'] for group in fetch()}:
            raise SetupError(tr('The selected security group no longer covers the eligible Console nodes. Refresh and select a verified group.'))
        return selected['GroupId']

    def manual_console_efs_node_group(self, previous):
        cluster, region = self.state['console_eks'], self.state['home']['region']
        vpc = self.state['vpc']['VpcId']
        zones = sorted({subnet['AvailabilityZone'] for subnet in self.state['console_eks_subnets']})
        config = '"$automq_console_sg_dir/kubeconfig"'
        setup = aws_command(region, 'eks', 'update-kubeconfig', '--name', cluster['name'],
                            '--alias', cluster['arn'], '--kubeconfig') + ' ' + config
        nodes = (
            '( automq_console_sg_dir=$(mktemp -d) || exit 1; '
            'trap \'rm -f -- "$automq_console_sg_dir/kubeconfig"; rmdir -- "$automq_console_sg_dir"\' EXIT; '
            + setup + ' && ' + shlex.join(['kubectl', '--context', cluster['arn'], '--request-timeout=8s',
                'get', 'nodes', '-l', 'topology.kubernetes.io/zone in (' + ','.join(zones) + ')', '-o', 'json'])
            + ' --kubeconfig ' + config + ' )')

        def commands(values):
            return [
                VerificationCommand(aws_command(region, 'ec2', 'describe-security-groups', '--group-ids', values['id'], '--output', 'json'),
                    tr('SecurityGroups must contain the entered GroupId and VpcId {0}.', vpc)),
                VerificationCommand(nodes,
                    tr('Find every Ready, uncordoned node in the selected zones that accepts Console without extra tolerations. Record each spec.providerID instance ID.')),
                VerificationCommand(aws_command(region, 'ec2', 'describe-instances', '--filters',
                    f'Name=vpc-id,Values={vpc}', f'Name=instance.group-id,Values={values["id"]}',
                    'Name=instance-state-name,Values=running', 'Name=availability-zone,Values=' + ','.join(zones), '--output', 'json'),
                    tr('Every eligible Console node instance ID from the node query must appear in Reservations.Instances and include the entered GroupId in SecurityGroups.')),
            ]

        values = self.manual_fields(tr('EKS node security group for Console EFS'), [
            ('id', tr('EKS node security group for Console EFS'), previous.get('securityGroup'), ec2_id('sg')),
        ], [tr('Verify that this security group exists in VPC {0} and is attached to every eligible Console node across the selected availability zones ({1}). The EKS cluster security group is valid only if those nodes actually use it.', vpc, ', '.join(zones)),
            tr('EFS mount targets will allow TCP 2049 from this group. Keep the same access when adding or replacing Console nodes.')], commands)
        return values['id']

    def public_console_access(self, previous, mode='public-ssh'):
        from deployment_preparation import PreparationError
        from eks_endpoint_access import current_public_ipv4
        https = mode == 'public-https'
        if https:
            from certificates import supports_wildcard_zone, validate_console_certificate
            from urllib.parse import urlsplit

            self.ui.explain(tr('Use a public DNS hostname and a matching certificate trusted by your browser. Point the DNS A record at the EC2 public address after installation.'))
            default = urlsplit(previous.get('origin', '')).hostname if previous.get('mode') == 'public-https' else None
            host = self.ui.prompt(tr('Public Console hostname'), default).strip().rstrip('.').lower()
            if not supports_wildcard_zone(host) or not re.search('[a-z]', host.rsplit('.', 1)[-1]):
                raise SetupError(tr('Enter a public DNS hostname such as console.example.com.'))
            _, chain = self.file(tr('Console TLS certificate chain PEM path'))
            _, private_key = self.file(tr('Console TLS private key PEM path'))
            validate_console_certificate(chain, private_key, host)

        title = tr('Public IPv4 address of the machine that will install and open Console')
        lookup = 'https://checkip.amazonaws.com'

        def public_ip(raw):
            try:
                address = ipaddress.IPv4Address(raw.removesuffix('/32'))
            except ipaddress.AddressValueError:
                raise SetupError(tr('Enter one public IPv4 address for the installation machine.')) from None
            if not address.is_global or address.is_multicast:
                raise SetupError(tr('Enter one public IPv4 address for the installation machine.'))
            return str(address)

        def enter_public_ip(default=None):
            instructions = (tr('Open the AWS IP check page on the machine that will install and open Console. Enter the IPv4 address shown there.'),)
            self.show_input_source(instructions, None)
            self.ui.show(lookup)
            return self.manual_input(title, default, public_ip, source=instructions, lookup=lookup)

        if previous.get('sourceCidr'):
            address = public_ip(previous['sourceCidr'])
        elif self.state.get('resource_strategy') and self.manual_enabled('network'):
            address = enter_public_ip()
        else:
            try:
                with operation(self.ui.show, tr('Detecting this machine’s public IPv4 address'), stage='network.public_source_ip'):
                    address = str(current_public_ipv4())
            except PreparationError:
                self.ui.explain(tr('The wizard could not detect this machine’s public IPv4 address.'))
                address = enter_public_ip()
            else:
                self.ui.explain(tr('Detected public IPv4 {0}.', address))
        self.ui.explain(tr('Choose a Console subnet in the deployment VPC whose route table has an active default IPv4 route to an Internet Gateway.'))
        subnet = self.resource('network', self.discover_public_console_subnet,
                               lambda: self.manual_subnets(tr('Public subnet for Console'), 1, None, None)[0])
        self.resource('ec2', lambda: self.verify_console_instance_type(subnet),
                      lambda: self.manual_console_public_subnet(subnet))
        group = self.state['console_security_group']
        if self.state.get('resource_strategy') and not group.get('CreateAtInstall'):
            raise SetupError(tr('Reusing a Console key or security group requires private access. Direct public access requires a dedicated key and group.'))
        name = group['GroupName'] if group.get('CreateAtInstall') else self.new_console_group_name()
        key = self.state['console_key_pair']
        if not key.get('CreateAtInstall'):
            if vars(self).get('delivery'):
                raise SetupError(tr('Public access needs a dedicated key. Go back to the SSH key step to choose one.'))
            key = {'KeyName': f'automq-console-{uuid.uuid4().hex[:16]}', 'CreateAtInstall': True}
        while True:
            source = f'{address}/32'
            if https:
                preview = tr('The installer assigns a public IPv4 address in subnet {0}. Security group {1} allows HTTPS on TCP 443 and installation over SSH on TCP 22 from {2}. Open Console at https://{3}.',
                             subnet['SubnetId'], name, source, host)
            elif mode == 'public-http':
                preview = tr('The installer assigns a public IPv4 address in subnet {0}. Security group {1} allows SSH on TCP 22 for installation and HTTP on TCP 8080 for browser access, both only from {2}. Use this for a short trial. HTTP sends login credentials and session data without TLS encryption.',
                             subnet['SubnetId'], name, source)
            else:
                preview = tr('The installer will assign a public IPv4 address to Console in {0}. It will use dedicated security group {1}, allow only SSH from {2}, and use dedicated SSH key pair {3}. The browser opens Console through a local SSH tunnel.',
                             subnet['SubnetId'], name, source, key['KeyName'])
            adjustment = self.ui.confirm(
                preview,
                edit_label=tr('Enter a different source IPv4 address'))
            if adjustment != 'edit':
                break
            address = enter_public_ip(address)
        self.ui.explain(tr('The installation AWS identity needs ec2:DescribeSecurityGroups, ec2:CreateSecurityGroup, ec2:CreateTags and ec2:AuthorizeSecurityGroupIngress.'))
        self.ui.explain(tr('The installation AWS identity needs ec2:ImportKeyPair and ec2:DescribeKeyPairs.'))
        group = {'GroupName': name, 'VpcId': self.state['vpc']['VpcId'], 'SourceCidr': source,
                 'CreateAtInstall': True, 'PublicSSH': True}
        if https:
            group['PublicHTTPS'] = True
        elif mode == 'public-http':
            group['PublicHTTP'] = True
        self.state['console_private_settings'] = {field: self.state[field] for field in (
            'console_subnet', 'console_security_group', 'console_key_pair')}
        self.state.update(console_subnet=subnet, console_security_group=group, console_key_pair=key)
        if https:
            self.state['console_https_tls'] = {'host': host, 'chain': chain, 'key': private_key}
            return {'mode': 'public-https', 'origin': f'https://{host}', 'sourceCidr': source}
        return {'mode': mode, 'sourceCidr': source}

    def discover_public_console_subnet(self):
        from endpoints import default_egress, subnet_route_table

        vpc = self.state['vpc']
        scope = ('--filters', f'Name=vpc-id,Values={vpc["VpcId"]}')
        kafka = self.state.get('subnets', ())
        kafka_order = {row['SubnetId']: index for index, row in enumerate(kafka)}
        kafka_zones = {row['AvailabilityZone'] for row in kafka}
        shared_min_ips = math.ceil(self.state.get('node_count', 3) / max(1, len(kafka))) + 1

        def fetch():
            rows = read_aws_list(self.aws, 'ec2', 'describe-subnets', 'Subnets', *scope,
                                 required={'SubnetId': str, 'VpcId': str, 'AvailabilityZone': str, 'State': str})
            tables = read_aws_list(self.aws, 'ec2', 'describe-route-tables', 'RouteTables', *scope,
                                   required={'RouteTableId': str})
            def reason(row):
                subnet_id = row['SubnetId']
                minimum = (shared_min_ips if subnet_id in kafka_order else 1) + int(
                    subnet_id in self.state.get('filesystem', {}).get('subnetIds', ()))
                why = subnet_reason(row, vpc['VpcId'], minimum)
                if why:
                    return why
                table = subnet_route_table(tables, subnet_id)
                if not table:
                    return tr('Cannot verify the subnet route table')
                if default_egress(table)['kind'] != 'igw':
                    return tr('No active Internet Gateway default route')
            selectable = inventory(self.ui, rows, reason)
            return sorted(selectable, key=lambda row: (
                kafka_order.get(row['SubnetId'], len(kafka_order)),
                row['AvailabilityZone'] not in kafka_zones,
                row['SubnetId'],
            ))

        def label(row):
            value = f'{name_of(row)} | {row["SubnetId"]} | {row["CidrBlock"]} | {row["AvailabilityZone"]}'
            return value + (' · ' + tr('Selected Kafka subnet') if row['SubnetId'] in kafka_order else '')

        title = tr('Public subnet for Console')
        previous = self.state.get('_multi_choices', {}).get(title) or [None]
        subnet = self.ui.choose(title, fetch, label, lambda row: row['SubnetId'], current=previous[0],
                                default_first=True,
                                empty_text=tr('No eligible public subnet in VPC {0}. Ask your network administrator for a subnet with an active Internet Gateway default route and free IPv4 addresses, then refresh. You can also go back and choose private Console access.', vpc['VpcId']))
        validate_network(self.aws, vpc, subnet, min_ips=shared_min_ips if subnet['SubnetId'] in kafka_order else 1)
        return subnet

    def manual_console_public_subnet(self, subnet):
        zone = subnet['AvailabilityZone']
        self.manual_fields(tr('Console EC2 instance type in the public subnet'), [], [], lambda _: [
            VerificationCommand(
                aws_command(self.aws.region, 'ec2', 'describe-instance-type-offerings', '--location-type', 'availability-zone',
                            '--filters', f'Name=location,Values={zone}', f'Name=instance-type,Values={CONSOLE_EC2_INSTANCE_TYPE}', '--output', 'json'),
                tr('InstanceTypeOfferings must contain {0} with Location {1}. If empty, choose another public subnet in a zone that offers {0}.',
                   CONSOLE_EC2_INSTANCE_TYPE, zone)),
        ])

    def pick_reference(self, title, candidates, previous):
        # A listing is optional. The usual selected-reference checks still apply.
        rows = candidates()
        if rows:
            selected, _ = self.ui.choose(title, lambda: rows + [('', tr('Enter manually'))],
                                         lambda row: row[1], lambda row: row[0],
                                         (previous, '') if previous else None, refresh=False,
                                         require_selection=True, allow_manual_entry=False)
            if selected:
                return selected
        return self.ui.prompt(title, previous)

    def discover_console_ingress(self, previous):
        from console_access import private_ingress

        host = self.ui.prompt(tr('Console DNS name, for example console.example.com'), previous.get('host'))
        title = tr('ARN of the issued ACM certificate for this DNS name')
        name = host.lower().rstrip('.')
        names = {name, '*.' + name.partition('.')[2]}

        def certificates():
            try:
                rows = read_aws_list(self.aws, 'acm', 'list-certificates', 'CertificateSummaryList',
                                     '--certificate-statuses', 'ISSUED',
                                     required={'CertificateArn': str, 'DomainName': str})
            except (AWSReadError, SetupError):
                self.ui.explain(tr('Could not list ACM certificates. Enter an ARN to check it directly.'))
                return []

            def reason(row):
                domains = [row['DomainName'], *row.get('SubjectAlternativeNameSummaries', [])]
                if not names.intersection(d.lower() for d in domains) and row.get('HasAdditionalSubjectAlternativeNames') is False:
                    return tr('DNS name not covered')

            return [(r['CertificateArn'], r['DomainName'] + ' · ' + r['CertificateArn'])
                    for r in inventory(self.ui, rows, reason)]

        certificate = self.pick_reference(title, certificates, previous.get('certificate'))
        sources = self.ui.prompt(tr('IPv4 networks allowed on HTTPS, separated by commas, for example 10.20.0.0/16'), previous.get('sources'))
        return private_ingress(host, certificate, sources, self.state, self.aws)

    def manual_console_ingress(self, previous):
        from console_access import private_ingress

        fields = [('host', tr('Console DNS name, for example console.example.com'), previous.get('host'), dns_name),
                  ('certificate', tr('ARN of the issued ACM certificate for this DNS name'), previous.get('certificate'),
                   pattern(r'arn:aws(?:-[a-z0-9]+)*:acm:[a-z0-9-]+:[0-9]{12}:certificate/[A-Za-z0-9-]+',
                           'arn:aws:acm:us-east-1:123456789012:certificate/01234567-89ab-cdef-0123-456789abcdef')),
                  ('sources', tr('IPv4 networks allowed on HTTPS, separated by commas, for example 10.20.0.0/16'),
                   previous.get('sources'), lambda value: value.strip())]

        def checks(values):
            private_ingress(**values, state=self.state)
            return [tr('In AWS Certificate Manager, open the certificate details. Confirm that the EKS cluster has AWS Load Balancer Controller and the DNS team can point the Console hostname to the internal ALB. The allowed HTTPS CIDRs must cover the browser networks that need access.')]

        def commands(values):
            host = values['host'].rstrip('.')
            wildcard = '*.' + host.split('.', 1)[1]
            return [
                VerificationCommand(
                    aws_command(self.aws.region, 'acm', 'describe-certificate', '--certificate-arn',
                                values['certificate'], '--output', 'json'),
                    tr('Certificate.Status must be ISSUED. Certificate.DomainName or Certificate.SubjectAlternativeNames must contain {0} or {1}. If the name is missing, choose an issued certificate that covers the Console hostname.', host, wildcard)),
            ]

        values = self.manual_fields(tr('Private HTTPS entry for Console'), fields, checks, commands, source=(
            tr('Ask your DNS team for the hostname that users will open for Console, such as console.example.com. Enter the hostname alone.'),
            tr('In AWS Certificate Manager → List certificates, open an Issued certificate for that hostname in the deployment account and Region. Copy the Certificate ARN.'),
            'https://docs.aws.amazon.com/acm/latest/userguide/gs-acm-describe.html',
            tr('Ask your network team for the office or VPN IPv4 CIDRs that should be allowed to open Console. Separate multiple CIDRs with commas.'),
        ))
        return private_ingress(**values, state=self.state)

    def service_access(self):
        subnet_ids = [x['SubnetId'] for x in self.state['subnets']]
        subnet_ids += [x['SubnetId'] for x in self.state['console_eks_subnets']] if self.state.get('console_eks') else [self.state['console_subnet']['SubnetId']]
        subnet_ids = list(dict.fromkeys(subnet_ids))
        self.resource('network', lambda: self.check_service_access(subnet_ids),
                      lambda: self.manual_service_access(subnet_ids))

    def manual_service_access(self, subnet_ids):
        from endpoints import public_dns_egress_requirement
        from manual_verification import network_runtime_checks

        region = self.state['home']['region']
        vpc = self.state['vpc']['VpcId']
        scope = ('--filters', f'Name=vpc-id,Values={vpc}')
        checks = [
            tr('In Amazon VPC, open Route tables and Endpoints for {0}. Check S3 and EC2 access from these workload subnets: {1}.',
               vpc, ', '.join(subnet_ids)),
        ]
        if self.state.get('dns_mode') == 'public':
            checks.append(public_dns_egress_requirement())
        elif self.state.get('dns_mode') == 'private':
            checks.append(tr('For private DNS, check Route 53 API access from Console and TLS brokers separately. If the endpoint uses private DNS, check TCP 443 ingress from each source, including the Console subnet or group.'))
        eks = self.state.get('deploy_type') == 'K8S'
        routes = tr('Find each subnet under Associations[].SubnetId. If it has no explicit association, use the table with Associations[].Main set to true. Under Routes, look for an active DestinationPrefixListId route whose GatewayId matches the S3 endpoint ID.')
        if eks:
            routes += ' ' + tr('Each workload table also needs an active 0.0.0.0/0 route with a NatGatewayId.')
        elif self.state.get('dns_mode') == 'public':
            routes += ' ' + tr('For Public DNS, check the active IPv4 default route for every Kafka workload subnet '
                               'and confirm that its target provides outbound internet access.')
        if self.state.get('console_web_access', {}).get('mode') in PUBLIC_EC2_MODES:
            routes += ' ' + tr('For Console subnet {0}, check for an active 0.0.0.0/0 route to an Internet Gateway (igw-…).',
                               self.state['console_subnet']['SubnetId'])
        commands = [
            VerificationCommand(aws_command(region, 'ec2', 'describe-route-tables', *scope, '--output', 'json'), routes),
            VerificationCommand(
                aws_command(region, 'ec2', 'describe-vpc-endpoints', *scope, '--output', 'json'),
                tr('Under VpcEndpoints, find com.amazonaws.{0}.s3 with VpcEndpointType Gateway, State available, and all workload route tables in RouteTableIds. For com.amazonaws.{0}.ec2, look for an available Interface endpoint with PrivateDnsEnabled true and a subnet in each workload Availability Zone.', region)),
            VerificationCommand(
                aws_command(region, 'ec2', 'describe-security-groups', *scope, '--output', 'json'),
                tr('Match SecurityGroups[].GroupId to the EC2 endpoint Groups[].GroupId. Its inbound IpPermissions must allow TCP 443 from the workload networks.')),
        ]
        if eks:
            commands.append(VerificationCommand(
                aws_command(region, 'ec2', 'describe-nat-gateways', '--filter', f'Name=vpc-id,Values={vpc}', '--output', 'json'),
                tr('Match the route NatGatewayId to a gateway with State available and ConnectivityType public. In the route table output, confirm the NAT subnet or regional NAT route table has an active 0.0.0.0/0 route to an Internet Gateway (igw-…).')))
        self.manual_fields(tr('Network access for Console and Kafka'), (), checks, commands)
        for check in network_runtime_checks(self.state):
            self.ui.explain(check)
        self.state['service_access'] = {'userConfirmed': True, 'verification': 'operator-attested',
                                        'subnetIds': subnet_ids}

    def context(self):
        if not self.eks_first():
            return super().context()
        self._check_discovery_identity()
        self._eks_access_env = None
        while True:
            cluster = self.discover_eks(regional=True)
            self.state.pop('eks', None)
            self.state.pop('eks_access_handoff', None)
            vpc_id = cluster['resourcesVpcConfig']['vpcId']
            self.ui.explain(tr('EKS cluster {0} · VPC {1}', cluster['name'], vpc_id))
            if self.state.get('vpc', {}).get('VpcId') != vpc_id:
                self.state.pop('vpc', None)
                self.state.get('manual_confirmations', {}).pop('VPC', None)
                if self.ui.step_inputs is not None:
                    self.ui.step_inputs.pop(('manual', 'VPC'), None)

            def manual():
                self._manual_context(cluster_vpc=vpc_id)

            if self.state.get('manual_vpc'):
                manual()
            else:
                self.resource('network', lambda: self._use_eks_vpc(vpc_id), manual)
            if self.state['console_mode'] == 'existing':
                self.ui.confirm(tr('Confirm the existing Console manages this VPC. You will provide its address and service-account credentials before submitting the cluster request.'))
            if self.precheck_eks_access(cluster):
                self.state['eks'] = cluster
                return

    def _use_eks_vpc(self, vpc_id):
        rows = read_aws_list(self.aws, 'ec2', 'describe-vpcs', 'Vpcs', '--vpc-ids', vpc_id,
                             required={'VpcId': str, 'CidrBlock': str})
        if len(rows) != 1 or rows[0]['VpcId'] != vpc_id or not rows[0]['CidrBlock']:
            raise SetupError(tr('Could not verify VPC {0}. Refresh the EKS list or check your VPC read access.', vpc_id),
                             details=(aws_command(self.aws.region, 'ec2', 'describe-vpcs', '--vpc-ids', vpc_id),))
        validate_vpc(self.aws, rows[0], retry_hint=tr(
            'Retry after the VPC checks pass, or select an EKS cluster in another VPC.'))
        self.state['vpc'] = rows[0]
        self.ui.explain(tr('VPC {0} is available. DNS resolution and DNS hostnames are enabled.', vpc_id))

    def cluster_name(self):
        super().cluster_name()
        if self.eks_first():
            self._eks_workload_defaults()

    def choose_eks(self):
        if self.state.get('configuration_mode') == 'manual':
            return self.manual_eks()
        cluster = self.discover_eks()
        if 'eks' in self.state.get('manual_groups', ()):
            self.state['manual_groups'].remove('eks')
        return cluster

    def manual_eks(self):
        from deployment_preparation import eks_probe_command

        region, account = self.state['home']['region'], self.state['account']
        vpc = self.state['vpc']['VpcId']
        from eks_console_rbac import local_console
        no_entry = self.state.get('console_mode') == 'software' or local_console(self.state)
        prefix = f'arn:aws:eks:{region}:{account}:cluster/'

        def cluster_arn(raw):
            if not raw.startswith(prefix) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', raw.removeprefix(prefix)):
                raise SetupError(tr('Copy the full EKS cluster ARN from the selected account and Region. It starts with {0}.', prefix))
            return raw

        def commands(values):
            cluster = {'arn': values['arn'], 'name': values['arn'].removeprefix(prefix)}
            kubeconfig = '"$automq_eks_check_dir/kubeconfig"'
            setup = aws_command(region, 'eks', 'update-kubeconfig', '--name', cluster['name'],
                                '--alias', cluster['arn'], '--kubeconfig') + ' ' + kubeconfig
            probes = [
                ['auth', 'can-i', 'list', 'nodes'],
                ['-n', 'kube-system', 'auth', 'can-i', 'list', 'daemonsets.apps'],
                ['-n', 'kube-system', 'auth', 'can-i', 'list', 'deployments.apps'],
                ['auth', 'can-i', 'list', 'csidrivers.storage.k8s.io'],
            ]
            if self.state.get('console_mode') == 'new':
                probes.append(['auth', 'can-i', 'list', 'pods', '--all-namespaces'])
            read_access = (
                '( automq_eks_check_dir=$(mktemp -d) || exit 1; '
                'trap \'rm -f -- "$automq_eks_check_dir/kubeconfig"; rmdir -- "$automq_eks_check_dir"\' EXIT; '
                + setup + ' && ' + ' && '.join(
                    shlex.join(['kubectl', '--context', cluster['arn'], '--request-timeout=8s', *probe])
                    + ' --kubeconfig ' + kubeconfig for probe in probes) + ' )'
            )
            return [
                VerificationCommand(
                    aws_command(region, 'eks', 'describe-cluster', '--name', cluster['name'],
                                '--query', 'cluster.{Arn:arn,Status:status,Vpc:resourcesVpcConfig.vpcId,Authentication:accessConfig.authenticationMode,Version:version,Endpoint:endpoint,PublicAccess:resourcesVpcConfig.endpointPublicAccess,PrivateAccess:resourcesVpcConfig.endpointPrivateAccess,PublicCidrs:resourcesVpcConfig.publicAccessCidrs}',
                                '--output', 'json'),
                    tr('Match the ARN and confirm that the cluster is ACTIVE in VPC {0}. Check that your Kafka release supports this Kubernetes version.', vpc)
                    if no_entry else tr('Match Arn to the ARN you entered. Vpc must be {0}, Status must be ACTIVE, and Authentication must be API or API_AND_CONFIG_MAP. Use Version to check AutoMQ compatibility. If Authentication shows CONFIG_MAP, ask the EKS administrator for a cluster with access entries enabled.', vpc)),
                VerificationCommand(
                    eks_probe_command(region, cluster),
                    tr('Run this on the machine that will deploy Kafka. The temporary kubeconfig must return Kubernetes version information.')
                    if no_entry else tr('Run this on the machine that will collect EKS results or deploy AutoMQ. It must return Kubernetes version JSON containing gitVersion. A timeout means that machine cannot reach the Kubernetes API. An authentication or permission error needs the EKS administrator to check the AWS identity and cluster access. The temporary kubeconfig leaves your default context intact.')),
                VerificationCommand(
                    read_access,
                    tr('After kubeconfig setup, all five permission checks must return yes. They cover read access to nodes, kube-system DaemonSets and Deployments, CSI drivers, and Pods across all namespaces for Console capacity checks. If a check returns no, ask the EKS administrator to grant that access or collect EKS results from an authorized machine.')
                    if self.state.get('console_mode') == 'new' else
                    tr('After kubeconfig setup, all four permission checks must return yes. They cover read access to nodes, kube-system DaemonSets and Deployments, and CSI drivers. If a check returns no, ask the EKS administrator to grant that access or collect EKS results from an authorized machine.')),
            ]

        values = self.manual_fields(tr('Existing EKS cluster'), [
            ('arn', tr('EKS cluster ARN'), self.state.get('eks', {}).get('arn'), cluster_arn),
        ], [
            *([] if no_entry else [
                tr('In the cluster details, check that it is Active. Under Networking, check the VPC. Under Access → Access entries, check Authentication mode. AutoMQ Console needs EKS access entries to manage Kafka.'),
                tr('Check that your AutoMQ release supports the Kubernetes version. Ask your network administrator to confirm that the Console workload can reach the Kubernetes API on TCP 443.'),
            ]),
            tr('Confirm Kubernetes API access from the actual execution machine before continuing. For a public endpoint, its public access CIDRs must include the machine’s actual outbound IP, including its proxy exit if a proxy is used. Ask the EKS administrator to allow the required /32 address. For a private endpoint, use a machine with VPC, VPN or other private network access.'),
            tr('Confirm that the execution identity can authenticate to this EKS cluster and read nodes, kube-system DaemonSets and Deployments, and CSI drivers. The commands below verify connectivity and permissions before you confirm this resource.'),
            *([tr('Confirm that the execution identity can also list Pods across all namespaces to check capacity for the new Console.')]
              if self.state.get('console_mode') == 'new' else []),
        ], commands, source=(
            tr('In Amazon EKS → Clusters, select the cluster. Copy ARN from its Cluster info panel.'),
        ))
        return {'arn': values['arn'], 'name': values['arn'].removeprefix(prefix)}

    def discover_eks(self, *, regional=False):
        from eks import cluster_blocker, format_vpc, validate_cluster

        vpc = None if regional else self.state['vpc']['VpcId']
        from eks_console_rbac import local_console
        require_access_entry = self.state.get('console_mode') != 'software' and not local_console(self.state)
        region = self.aws.region
        vpc_names = dict(self.state.get('vpc_names', {}))
        if not regional:
            vpc_names.setdefault(vpc, name_of(self.state['vpc']))
            current_vpc = format_vpc(vpc, vpc_names)
            self.ui.explain(tr('Selected VPC: {0} · AWS Region: {1}', current_vpc, region))
        exclusions = []
        inventory = self.aws.client if isinstance(self.aws, ReportingAWS) else self.aws
        recovery_actions = []

        def describe(name, client):
            args = ('--name', name)
            payload = client.read('eks', 'describe-cluster', *args)
            cluster = payload.get('cluster') if isinstance(payload, dict) else None
            if (not isinstance(cluster, dict) or cluster.get('name') != name
                    or not all(isinstance(cluster.get(key), str) and cluster[key] for key in ('arn', 'version'))
                    or any(not isinstance(cluster.get(key, {}), dict) for key in ('accessConfig', 'resourcesVpcConfig'))):
                raise SetupError(tr('AWS did not return a usable configuration for EKS cluster {0}. Verify the cluster in this account and Region, then refresh, or choose another cluster.', name),
                                 details=(aws_command(region, 'eks', 'describe-cluster', *args),))
            if regional and cluster['arn'] != f"arn:aws:eks:{region}:{self.state['account']}:cluster/{name}":
                raise SetupError(tr('Cluster {0} does not match the target account or Region. Check the AWS profile.', name))
            target = cluster.get('resourcesVpcConfig', {}).get('vpcId')
            if regional and target is not None and (not isinstance(target, str) or not re.fullmatch(r'vpc-[0-9a-f]{8}(?:[0-9a-f]{9})?', target)):
                raise SetupError(tr('AWS did not return a VPC. Check eks:DescribeCluster and retry.'))
            return cluster

        def show_blockers(blockers, alternatives, unreadable, examples, *, empty_inventory=False):
            incomplete = bool(unreadable or blockers['missing_vpc'])
            title = (tr('Could not verify EKS clusters') if incomplete
                     else tr('Blocked · No EKS cluster in the selected VPC meets the requirements'))
            reasons = []
            recovery = []
            if empty_inventory:
                reasons.append(tr('AWS listed no EKS clusters in {0}.', region))
                recovery.extend((tr('Verify the current AWS account and Region.'),
                                 aws_command(region, 'sts', 'get-caller-identity')))
            if unreadable:
                reasons.append(tr('The wizard could not read the configuration of {0} EKS clusters.', sum(unreadable.values())))
                for error in examples.values():
                    reasons.append(error.message)
                    recovery.extend((*error.recovery, *error.details))
            reasons.extend((
                tr('This step requires an EKS cluster that meets all of these conditions.'),
                '• ' + tr('It belongs to the deployment AWS account, Region {0}, and VPC {1}.', region, current_vpc),
                '• ' + tr('Its status is ACTIVE.'),
            ))
            if require_access_entry:
                reasons.append('• ' + tr('Its authentication mode is API or API_AND_CONFIG_MAP so AutoMQ Console can use EKS access entries.'))
            for reason, message in (
                ('waiting', '{0} clusters in this VPC are being created or updated. Recheck when they are ACTIVE.'),
                ('inactive', '{0} clusters in this VPC are in another non-ACTIVE state. Ask your EKS administrator to check their status or prepare an ACTIVE cluster.'),
                ('config_map', '{0} clusters in this VPC use CONFIG_MAP. Ask the EKS administrator to open Access → Access entries → Manage access and set API_AND_CONFIG_MAP. Recheck when the cluster returns to ACTIVE.'),
                ('authentication', 'AWS did not report a supported authentication mode for {0} clusters in this VPC. Ask your EKS administrator to verify that the mode is API or API_AND_CONFIG_MAP.'),
                ('missing_vpc', 'AWS did not report the VPC for {0} clusters. Ask your EKS administrator to verify which VPC they belong to.'),
            ):
                if blockers[reason]:
                    recovery.append(tr(message, blockers[reason]))
            if alternatives:
                ranked = sorted(alternatives, key=lambda target: (-alternatives[target], target))
                suggested = ', '.join(format_vpc(target, vpc_names) for target in ranked[:3])
                recovery.append(tr('Use an EKS cluster in a different VPC. Choose Reselect VPC, select {0}, then choose a cluster that passes the checks.', suggested))
                recovery_actions.append(tr('v. Reselect VPC'))
                if len(ranked) > 3:
                    recovery.append(tr('{0} more VPCs also have matching EKS clusters.', len(ranked) - 3))
            if not incomplete:
                recovery.append(tr('Prepare an EKS cluster in this VPC. If you need a new cluster, open Amazon EKS → Clusters → Create cluster in the AWS console. Follow the requirements above and choose a Kubernetes version supported by AutoMQ.'))
            recovery.extend((tr('After resolving the issue, choose Recheck EKS clusters.'),
                             tr('A verified EKS cluster is required to continue.')))
            self.ui.show_error(title, SetupError('\n'.join(reasons), recovery=tuple(recovery)), expand=False)

        def clusters():
            recovery_actions.clear()
            exclusions.clear()
            try:
                names = read_aws_list(self.aws, 'eks', 'list-clusters', 'clusters', item_type=str)
            except SetupError as error:
                self.ui.show_error(tr('Could not verify EKS clusters'), error,
                                   recovery=(*error.details, tr('After resolving the issue, choose Recheck EKS clusters.')),
                                   expand=False)
                return []
            if not names:
                if regional:
                    self.ui.explain(tr('AWS listed no EKS clusters in {0}.', region))
                    self.ui.explain(tr('Verify the current AWS account and Region.'))
                else:
                    show_blockers(Counter(), {}, {}, {}, empty_inventory=True)
                return []

            eligible, blockers, alternatives = [], Counter(), Counter()
            unreadable, examples = Counter(), {}
            with operation(self.ui.show, tr('Checking the VPC, status and authentication of {0} EKS clusters', len(names)), stage='eks.cluster_inventory'):
                for name in names:
                    try:
                        cluster = describe(name, inventory)
                    except SetupError as error:
                        reason = error.reason if isinstance(error, AWSReadError) else 'response'
                        if regional:
                            exclusions.append(f'{name} · {error.message}')
                            if isinstance(error, AWSReadError) and error.action:
                                exclusions.append('  ' + error.action)
                        unreadable[reason] += 1
                        examples.setdefault(reason, error)
                        continue
                    target = cluster.get('resourcesVpcConfig', {}).get('vpcId') if regional else vpc
                    blocker = cluster_blocker(cluster, target, require_access_entry=require_access_entry)
                    if regional and blocker:
                        if blocker == 'missing_vpc':
                            reason = tr('AWS did not return a VPC. Check eks:DescribeCluster and retry.')
                        elif blocker in ('config_map', 'authentication'):
                            reason = tr('Authentication {0} · Console requires API or API_AND_CONFIG_MAP.',
                                        cluster.get('accessConfig', {}).get('authenticationMode') or tr('unknown'))
                        else:
                            reason = tr('Status {0} · An ACTIVE cluster is required.', cluster.get('status') or tr('unknown'))
                        exclusions.append(f'{name} · {reason}')
                    if blocker is None:
                        eligible.append(cluster)
                    elif blocker == 'other_vpc':
                        target = cluster['resourcesVpcConfig']['vpcId']
                        if cluster_blocker(cluster, target, require_access_entry=require_access_entry) is None:
                            alternatives[target] += 1
                    else:
                        blockers[blocker] += 1
            self.ui.explain(tr('Checked {0} · Selectable {1} · Excluded {2}', len(names), len(eligible), len(names) - len(eligible)))
            if eligible:
                reasons = {'other_vpc': tr('Outside the selected VPC'), 'missing_vpc': tr('Cannot verify the VPC'),
                           'authentication': tr('Incompatible EKS access mode'), 'config_map': tr('Incompatible EKS access mode')}
                for code, amount in blockers.items():
                    self.ui.explain(tr('• {0} · {1}', reasons.get(code, tr('Cluster is not ACTIVE')), amount))
                if alternatives:
                    self.ui.explain(tr('• {0} · {1}', reasons['other_vpc'], sum(alternatives.values())))
                if unreadable:
                    self.ui.explain(tr('• {0} · {1}', tr('Cluster details unavailable'), sum(unreadable.values())))
            if not eligible:
                if not regional:
                    show_blockers(blockers, alternatives, unreadable, examples)
                else:
                    self.ui.section(tr('Could not verify EKS clusters') if unreadable or blockers['missing_vpc']
                                    else tr('No eligible EKS clusters in {0}', region))
                    for line in exclusions:
                        self.ui.explain('• ' + line)
                    for error in examples.values():
                        for hint in error.recovery:
                            self.ui.explain(hint)
                    self.ui.explain(tr('Fix the reported issue and refresh, or go back to change the Region or deployment method.'))
                    exclusions.clear()
            return eligible

        def label(item):
            text = tr('{0} · Kubernetes {1}', item['name'], item['version'])
            return text + ' · ' + item['resourcesVpcConfig']['vpcId'] if regional else text

        while True:
            selected = self.ui.choose(tr('Existing EKS cluster'), clusters, label,
                                      lambda item: item['name'], empty_text='', check_details=exclusions,
                                      announce_selection=not regional,
                                      shortcuts=recovery_actions, refresh_label=tr('r. Recheck EKS clusters'),
                                      allow_manual_entry=False)
            if selected == ('v', None):
                raise Back(target='context')
            try:
                cluster = describe(selected['name'], self.aws)
                if regional:
                    vpc = selected['resourcesVpcConfig']['vpcId']
                    if cluster.get('resourcesVpcConfig', {}).get('vpcId') != vpc:
                        raise SetupError(tr('The cluster VPC changed. Refresh the list and select the cluster again.'))
                validate_cluster(cluster, vpc, region, vpc_names, require_access_entry=require_access_entry)
            except SetupError as error:
                self.ui.show_error(tr('Could not confirm the selected EKS cluster {0}', selected['name']), error,
                                   recovery=error.details, expand=False)
            else:
                break
        if not regional:
            self.ui.show(tr('{0} | {1} | Kubernetes {2}', cluster["name"], cluster["arn"], cluster["version"]))
        return cluster

    def eks_target(self):
        while True:
            cluster = self.choose_eks()
            if self.manual_enabled('eks') or self.precheck_eks_access(cluster):
                break
        self.state['eks'] = cluster
        self._eks_workload_defaults()

    def _eks_workload_defaults(self):
        namespace = self.state['name'] if self.state.get('console_mode') == 'software' else 'automq'
        self.state.update(namespace=namespace, service_account='automq-sa')

    def precheck_eks_access(self, cluster, *, allow_handoff=True):
        import tempfile
        from deployment_preparation import (CHECK_PROCESS_TIMEOUT, EKSPreparationCheckError,
                                             PreparationError, kube_check_category, run, verify_eks_api)
        from final_deployment import eks_preparation_failure

        region = self.state['home']['region']
        while True:
            try:
                with operation(self.ui.show, tr('Checking Kubernetes API access and read permissions for {0}', cluster['name']), stage='eks.api_and_read_permissions'):
                    with tempfile.TemporaryDirectory(prefix='automq-eks-selection-') as temp:
                        config = Path(temp) / 'kubeconfig'
                        route = verify_eks_api(region, cluster, kubeconfig_path=config)
                        command = ['kubectl', '--kubeconfig', str(config), '--context', cluster['arn'],
                                   '--request-timeout=8s', 'auth', 'can-i', 'list']
                        checks = [['nodes'], ['daemonsets', '-n', 'kube-system'],
                                  ['deployments', '-n', 'kube-system'], ['csidrivers.storage.k8s.io']]
                        if self.state.get('console_mode') == 'new':
                            checks.append(['pods', '--all-namespaces'])
                        for arguments in checks:
                            try:
                                permitted = run([*command, *arguments], timeout=CHECK_PROCESS_TIMEOUT, env=route)
                            except PreparationError as error:
                                category = ('kube_access' if str(error).strip() in ('no', 'kubectl exited with code 1.')
                                            else kube_check_category(error))
                                raise EKSPreparationCheckError(region, cluster, category,
                                                               cluster.get('resourcesVpcConfig')) from None
                            if permitted.strip() != 'yes':
                                raise EKSPreparationCheckError(region, cluster, 'kube_access',
                                                               cluster.get('resourcesVpcConfig'))
                self._eks_access_env = route
                self.ui.explain(tr('Kubernetes API access and read permissions verified for {0}.', cluster['name']))
                self.state.pop('eks_access_handoff', None)
                return True
            except EKSPreparationCheckError as error:
                plan = {'region': region, 'roles': [{'binding': {'cluster': cluster}}]}
                diagnosis = eks_preparation_failure(error, plan)
                message = diagnosis.message if diagnosis else str(error)
                if error.category == 'kube_network':
                    message = tr('This machine could not connect to the Kubernetes API for EKS cluster {0}. The check could not read its nodes and add-ons. Connect to a network that can reach this cluster, then run the check again.', cluster['name'])
                elif error.category == 'kube_access':
                    message = (
                        tr('Kubernetes denied access to the read checks for EKS cluster {0}. Ask the EKS administrator to grant read access to nodes, kube-system DaemonSets and Deployments, CSI drivers, and Pods across all namespaces for Console capacity checks.', cluster['name'])
                        if self.state.get('console_mode') == 'new' else
                        tr('Kubernetes denied access to the read checks for EKS cluster {0}. Ask the EKS administrator to grant read access to nodes, kube-system DaemonSets and Deployments, and CSI drivers.', cluster['name']))
                recovery = [
                    tr('Verify access from the machine that will collect EKS results and run deployment. For a public endpoint, its actual outbound IP must be allowed. For a private endpoint, use a network connected to the cluster VPC.'),
                ]
                if error.category == 'kube_network':
                    from eks_endpoint_access import current_public_ipv4
                    try:
                        access = self.aws.read('eks', 'describe-cluster', '--name', cluster['name'])['cluster']
                        if access['arn'] != cluster['arn']:
                            raise ValueError()
                        endpoint = access['resourcesVpcConfig']
                        cidrs = endpoint.get('publicAccessCidrs', [])
                        if endpoint.get('endpointPublicAccess') and cidrs:
                            address = current_public_ipv4()
                            if not any(address in ipaddress.ip_network(cidr) for cidr in cidrs):
                                message += '\n' + tr('This machine’s direct public IPv4 address {0} is outside the EKS allowed ranges {1}.',
                                                     address, ', '.join(cidrs))
                                recovery.insert(0, tr('Ask the EKS administrator to allow {0}/32, or use an execution machine whose network already has access.', address))
                    except (PreparationError, SetupError, OSError, KeyError, TypeError, ValueError):
                        pass
                self.ui.show_error(tr('EKS access check failed for {0}', cluster['name']),
                                   SetupError(message, details=diagnosis.details if diagnosis else (),
                                              recovery=tuple(recovery)))
                choices = [('retry', tr('Recheck EKS access from this machine'))]
                if allow_handoff:
                    choices.extend([
                        ('select', tr('Select another EKS cluster')),
                        ('handoff', tr('Collect EKS results and deploy from another machine')),
                    ])
                else:
                    choices.append(('back', tr('Return to EKS check options')))
                action = self.option(tr('How should EKS access be verified?'), choices)
                if action == 'retry':
                    continue
                if action == 'handoff':
                    self.state['eks_access_handoff'] = cluster['arn']
                    self.ui.explain(tr('Local Kubernetes API access is unverified. Collect EKS results and run deployment on a machine with access to this cluster.'))
                    return True
                return False

    def workload_namespace(self):
        from eks import kubectl, update_kubeconfig

        if self.manual_enabled('eks') and self.state.get('eks'):
            cluster = self.state['eks']
            region = self.state['home']['region']
            self.show_input_source((
                tr('Use automq for a new Kafka workload, or enter the namespace assigned by your EKS administrator. To reuse an existing namespace, run the lookup against the selected cluster and copy its NAME.'),
            ), update_kubeconfig(region, cluster) + ' && ' + kubectl(cluster, 'get', 'namespaces'))
        self.workload_name('namespace', tr('AutoMQ Kubernetes namespace'), 'automq')

    def discover_kafka_accounts(self):
        from tempfile import TemporaryDirectory
        from deployment_preparation import verify_eks_api, run, PreparationError
        from eks_console_rbac import local_console

        cluster, namespace = self.state['eks'], self.state['namespace']
        try:
            with TemporaryDirectory() as tmp:
                path = str(Path(tmp) / 'config')
                env = verify_eks_api(self.state['home']['region'], cluster, self._eks_access_env,
                                     kubeconfig_path=path)
                raw = run(['kubectl', '--kubeconfig', path, '--context', cluster['arn'], '-n', namespace,
                           'get', 'serviceaccounts', '-o', r'jsonpath={range .items[*]}{.metadata.name}{"\n"}{end}'],
                          timeout=10, env=env)
        except PreparationError:
            self.ui.explain(tr('Could not list service accounts. Enter the Kafka account approved for this namespace.'))
            return []

        def reason(name):
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', name):
                return tr('Unsupported service account name')
            if (name == 'automq-console' and namespace == self.state.get('console_namespace', 'automq-console')
                    and local_console(self.state)):
                return tr('Reserved for Console')

        return [(name, name) for name in inventory(self.ui, raw.splitlines(), reason)]

    def workload_serviceaccount(self):
        from eks import SERVICE_ACCOUNT_YAML

        namespace, cluster = self.state['namespace'], self.state['eks']
        self.ui.explain(tr('EKS cluster {0} · namespace {1}', cluster['name'], namespace))
        direct = self.state.get('console_mode') == 'software'
        if vars(self).get('delivery') and self.state.get('resource_strategy') == 'create':
            self.state['service_account'] = 'automq-' + self.state['name'] + '-kafka'
            self._fixed_step = True
            return
        if direct and self.state.get('resource_strategy') == 'reuse':
            self.state['software_service_account_source'] = 'existing'
        managed_by_user = direct and (self.state.get('resource_strategy') == 'reuse' or self.choose_software_service_account_source() == 'existing')
        if vars(self).get('delivery'):
            if direct and not managed_by_user:
                self.ui.explain('• ' + tr('The Helm chart creates the Kafka service account. Prepare the namespace and arrange the AWS role binding with your EKS administrator.'))
            else:
                self.ui.explain('• ' + tr('Use a service account in this namespace. Your EKS administrator must prepare the account and its AWS role binding before deployment.'))
            if (self.state.get('resource_strategy') == 'reuse' and getattr(self, '_eks_access_env', None) is not None
                    and self.state.get('eks_access_handoff') != cluster['arn'] and not self.manual_enabled('eks')):
                self.workload_name('service_account', tr('Kafka service account name'), 'automq-sa',
                                   candidates=self.discover_kafka_accounts)
            else:
                self.workload_name('service_account', tr('Kafka service account name'), 'automq-sa')
            from eks_console_rbac import check_accounts
            check_accounts(self.state)
            return
        if not direct:
            self.ui.explain(tr('The prepare-deployment.sh script creates the namespace and service account if needed and connects the account to the role Kafka uses to access AWS. You can give the folder to your EKS administrator.'))
        if managed_by_user:
            self.ui.explain(tr('Enter the name of your existing Kafka service account or choose a name for the new one.'))
        self.workload_name('service_account', tr('Kafka service account name'), 'automq-sa')
        if managed_by_user:
            root = bundle_root(self.directory)
            self.ui.section(tr('Selected service account {0} in namespace {1}', self.state['service_account'], namespace))
            self.ui.explain(tr('Next, select the role Kafka uses to access AWS. When you confirm the deployment plan, the wizard will generate these files and show their paths again.'))
            self.ui.show(tr('Service account configuration: {0}', root / SERVICE_ACCOUNT_YAML))
            self.ui.show(tr('Instructions to create the account and connect its AWS role: {0}', root / 'README.md'))
            self.ui.explain(tr('The configuration file will contain your selected values. Give the whole deployment folder to your administrator so they can run the command in the README.'))
        elif not direct:
            self.ui.show(tr('Service account configuration after confirming the deployment plan: {0}',
                             self.directory / 'deployment-preparation' / 'cluster-role' / SERVICE_ACCOUNT_YAML))

    def workload_name(self, key, title, example, *, candidates=None):
        default = self.state.get(key, None if candidates else example)
        value = self.pick_reference(title, candidates, default) if candidates else self.ui.prompt(title, default)
        while not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', value):
            self.ui.explain(tr('Use 1–63 lowercase letters, digits or hyphens. Start and end with a letter or digit, as in {0}.',
                               example))
            value = self.ui.prompt(title, default, initial=value if value.isprintable() else '')
        self.state[key] = value

    def choose_eks_capacity_mode(self):
        return self.option(tr('Choose where Kafka gets its nodes'),
                           [('managed', recommendation_label('AWS managed node group', tr('you have a compatible managed node group with enough nodes'))),
                            ('karpenter', recommendation_label('Karpenter NodePool', tr('you have a compatible Karpenter NodePool')))])

    def eks_capacity(self):
        mode = self.state.get('subnet_capacity_mode') or self.choose_eks_capacity_mode()
        self.resource('eks', lambda: self.discover_eks_capacity(mode), lambda: self.manual_eks_capacity(mode))

    def manual_eks_capacity(self, mode):
        from deployment_preparation import nodes_per_zone
        from eks import evidence_collection_requirements, evidence_command, evidence_handoff, kafka_node_inventory_command

        plans_by_type, choices = self.manual_compute_options()
        previous_type = self.state.get('instance_type')
        default_type = previous_type if previous_type in plans_by_type else choices[0][0]

        def capacity_checks(values):
            _, count = plans_by_type[values['instance_type']]
            checks = [tr('Verify that {0} can supply {1} nodes of type {2} across the selected Kafka subnets and availability zones.',
                         values['name'], count, values['instance_type'])]
            if mode == 'managed':
                checks.append(tr('In the EKS cluster, open Compute → Node groups and select the node group. Check its status, subnets, instance type and maximum size. Keep the node group query results so the wizard can read its taints in the Kafka placement step.'))
            else:
                checks.append(tr('Ask the EKS administrator to confirm that this NodePool can launch enough nodes of the selected instance type in the Kafka subnets. If capacity is insufficient, choose another NodePool or review the Kafka sizing.'))
                checks.extend((evidence_collection_requirements(cluster['name']),
                               evidence_handoff('collect-automq-eks-evidence.sh', 'automq-eks-evidence.json')))
            return checks

        cluster, region = self.state['eks'], self.state['home']['region']
        if mode == 'managed':
            label, pattern = tr('Managed node group'), r'[A-Za-z0-9][A-Za-z0-9_-]{0,62}'
            default = self.state.get('nodegroup', {}).get('nodegroupName')
            source = (
                tr('In Amazon EKS → {0} → Compute → Node groups, copy the exact node group name. The lookup prints a list of names.', cluster['name']),
                tr('Open that node group and check its instance types. If it uses an EC2 launch template, check the instance type in the referenced template version. Choose a matching type from the list.'),
            )
            lookup = aws_command(region, 'eks', 'list-nodegroups', '--cluster-name', cluster['name'],
                                 '--query', 'nodegroups', '--output', 'json')

            def commands(values):
                _, count = plans_by_type[values['instance_type']]
                zones = sorted({subnet['AvailabilityZone'] for subnet in self.state['subnets']})
                minimum = nodes_per_zone(max(3, count), len(zones))
                return [
                    VerificationCommand(
                        aws_command(region, 'eks', 'describe-nodegroup', '--cluster-name', cluster['name'],
                                    '--nodegroup-name', values['name'], '--output', 'json'),
                        tr('Under nodegroup, status must be ACTIVE, subnets must include every selected Kafka subnet, and scalingConfig.maxSize must be at least {0}. Check taints for NO_SCHEDULE or NO_EXECUTE. Confirm instanceTypes includes {1}. If instanceTypes is empty, check the instance type in the EC2 launch template version shown under launchTemplate.',
                           count, values['instance_type']),
                    ),
                    VerificationCommand(
                        kafka_node_inventory_command(region, cluster, values['name'], values['instance_type']),
                        tr('In each selected availability zone ({0}), count at least {1} Ready nodes. Use the zone column and count only nodes whose status is exactly Ready, without SchedulingDisabled.',
                           ', '.join(zones), minimum),
                    ),
                ]
        else:
            label, pattern = 'Karpenter NodePool', r'(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*'
            default = self.state.get('karpenter_nodepool')
            source = (
                tr('Run the lookup with kubectl connected to {0}. Copy the selected NodePool’s NAME.', cluster['name']),
                tr('Ask your EKS administrator which Kafka instance type this NodePool can launch, or use spec.template.spec.requirements in the NodePool manifest to choose an allowed type.'),
            )
            lookup = 'kubectl get nodepools.karpenter.sh'

            def commands(values):
                path = evidence_command(section_directory(self.directory, 'diagnostics'), dict(self.state, capacity_mode=mode), cluster, 'automq-eks')
                return [VerificationCommand(
                    shlex.join(['bash', path.name]),
                    tr('Open the JSON file printed by the script. In nodepools.items, find {0} and check that spec.template.spec.requirements allows {1}. Follow spec.template.spec.nodeClassRef.name to the matching entry in nodeclasses.items. Its status.subnets must include every selected Kafka subnet ID. Compare spec.limits.cpu with status.resources.cpu and count matching nodes in each selected availability zone. Ask the EKS administrator to check that the remaining CPU can accommodate the new nodes.',
                       values['name'], values['instance_type']),
                )]

        def capacity_name(raw):
            if not re.fullmatch(pattern, raw):
                raise SetupError(tr('Copy the exact {0} name from its settings.', label))
            return raw

        values = self.manual_fields(label, [
            ('name', label, default, capacity_name),
            ('instance_type', tr('Kafka node instance type'), default_type, str),
        ], capacity_checks, commands, source=source, lookup=lookup, choices={'instance_type': choices})
        chosen, count = plans_by_type[values['instance_type']]
        self.state.update(capacity_mode=mode, instance_type=chosen['type'], instance_spec=chosen, node_count=count)
        if mode == 'managed':
            self.state['nodegroup'] = {'nodegroupName': values['name']}
            self.state.pop('karpenter_nodepool', None)
        else:
            self.state['karpenter_nodepool'] = values['name']
            self.state.pop('nodegroup', None)

    def node_group_exclusion(self, group):
        if group.get('status') and group['status'] != 'ACTIVE':
            return tr('Node group is not ACTIVE')
        subnets = group.get('subnets')
        if isinstance(subnets, list) and any(row['SubnetId'] not in subnets for row in self.state['subnets']):
            return tr('Node group does not span the Kafka subnets')
        types = group.get('instanceTypes')
        if isinstance(types, list) and types:
            plans = self.compute_options([r for r in self.instance_catalog() if r['type'] in types])
            if not plans:
                return tr('No supported instance type for this WAL and capacity')
            size = group.get('scalingConfig')
            if isinstance(size, dict) and type(size.get('maxSize')) is int and all(n > size['maxSize'] for _, n in plans):
                return tr('Node group maximum is too small')

    def discover_eks_capacity(self, mode):
        from eks import nodegroup_command

        self.ui.explain(self.instance_catalog_hint())
        if mode == 'karpenter':
            self.state['capacity_mode'] = mode
            self.state.pop('nodegroup', None)
            self.ui.explain(tr('Choose a NodePool after collecting the EKS check results. The guide uses its requirements to narrow the instance types.'))
            return

        def prepare_nodegroup():
            plans = self.capacity_plans(self.available_instance_types_for_wal())
            chosen, count = self.select_compute(tr('Instance type for the new node group'), plans, always_choose=True)
            return nodegroup_command(self.directory, dict(self.state, instance_type=chosen['type'],
                                                        instance_spec=chosen, node_count=count))

        eks = self.state['eks']['name']
        previous = self.state.get('nodegroup', {}).get('nodegroupName')
        checked = {}
        def fetch():
            checked.clear()
            names = read_aws_list(self.aws, 'eks', 'list-nodegroups', 'nodegroups',
                                  '--cluster-name', eks, item_type=str)
            if not vars(self).get('delivery'):
                return names
            # Bound the interactive read cost to a small, single-cluster inventory.
            # Larger lists and failed reads are checked at selection time.
            if len(names) <= 10:
                for candidate in names:
                    try:
                        result = self.aws.read('eks', 'describe-nodegroup', '--cluster-name', eks,
                                               '--nodegroup-name', candidate)
                    except AWSReadError as exc:
                        self.ui.explain(exc.summary)
                        break
                    item = result.get('nodegroup') if isinstance(result, dict) else None
                    if (isinstance(item, dict) and item.get('nodegroupName') == candidate
                            and item.get('clusterName', eks) == eks):
                        checked[candidate] = item
            return inventory(self.ui, names, lambda n: self.node_group_exclusion(checked.get(n, {})),
                             unknown=lambda n: not checked.get(n, {}).get('instanceTypes')
                             or not checked[n].get('status') or not checked[n].get('subnets'))

        name = self.ui.choose(tr('Select the managed node group for Kafka'), fetch,
                              str, str, current=previous, prepare=prepare_nodegroup,
                              require_selection=bool(vars(self).get('delivery')),
                              prepare_label=tr('c. Create an EKS managed node group'))
        args = ('--cluster-name', eks, '--nodegroup-name', name)
        group = checked.get(name)
        if group is None:
            payload = self.aws.read('eks', 'describe-nodegroup', *args)
            group = payload.get('nodegroup') if isinstance(payload, dict) else None
        group = group if isinstance(group, dict) and group.get('clusterName', eks) == eks else {}
        status = group.get('status')
        if isinstance(status, str) and status and status != 'ACTIVE':
            raise SetupError(tr('Node group {0} is {1}. Select an ACTIVE node group or retry when it is ready.', name, status))
        subnets, size = group.get('subnets'), group.get('scalingConfig')
        taints = group.get('taints', [])
        if (status != 'ACTIVE' or group.get('nodegroupName') != name
                or not isinstance(subnets, list) or any(not isinstance(subnet, str) for subnet in subnets)
                or not isinstance(size, dict) or not all(type(size.get(key)) is int for key in ('maxSize', 'desiredSize'))
                or not 0 <= size['desiredSize'] <= size['maxSize']
                or not valid_managed_nodegroup_taints(taints)):
            raise SetupError(tr('AWS did not return a usable configuration for node group {0} in {1}. Verify the group with the read-only command, then select it again or choose another group.', name, eks),
                             details=(aws_command(self.aws.region, 'eks', 'describe-nodegroup', *args),))
        missing = {subnet['SubnetId'] for subnet in self.state['subnets']} - set(subnets)
        if missing:
            raise SetupError(tr('Node group {0} does not include the selected Kafka subnets {1}. Choose a group that spans those subnets or return to Kafka node subnets.',
                                name, ', '.join(sorted(missing))))
        types = group.get('instanceTypes') or []
        template = group.get('launchTemplate')
        if not types and isinstance(template, dict) and template.get('id'):
            versions = read_aws_list(self.aws, 'ec2', 'describe-launch-template-versions', 'LaunchTemplateVersions',
                                     '--launch-template-id', template['id'], '--versions', template.get('version', '$Default'),
                                     required={'LaunchTemplateData': dict})
            types = [entry['LaunchTemplateData']['InstanceType'] for entry in versions if entry.get('LaunchTemplateData', {}).get('InstanceType')]
        if not isinstance(types, list) or not types or any(not isinstance(itype, str) for itype in types):
            raise SetupError(tr('Could not read a configured instance type for node group {0}. Check its configuration or select another group.', name)
                             + ' ' + self.instance_catalog_hint())
        catalog = self.instance_catalog()
        candidates = [entry for entry in catalog if entry['type'] in types]
        if not candidates:
            raise SetupError(tr('AutoMQ supports none of the instance types in node group {0} ({1}). Select another node group.', name, ', '.join(types))
                             + ' ' + self.instance_catalog_hint(catalog))
        candidates = self.check_wal_instance_types(candidates, tr('EKS managed node group {0}', name), catalog)
        plans = self.capacity_plans(candidates)
        fitting = [(item, count) for item, count in plans if count <= size['maxSize']]
        if not fitting:
            item, count = min(plans, key=lambda plan: plan[1])
            raise SetupError(
                tr('Node group {0} supports the selected WAL, but can scale to at most {1} workers. The smallest plan needs {2} workers of type {3}.',
                   name, size['maxSize'], count, item['type']),
                recovery=(tr('Choose a larger node group or ask the EKS administrator to raise its maximum size.'),),
            )
        chosen, count = self.select_compute(tr('Supported instance types in this node group'), fitting)
        selection = dict(capacity_mode=mode, nodegroup=group, instance_type=chosen['type'], instance_spec=chosen,
                         node_count=count)
        settings = self.managed_kafka_placement({**self.state, **selection, 'schedule': '{}'})
        self.check_current_managed_kafka_capacity(settings)
        self.ui.explain(tr('Kafka capacity · {0} × {1} · {2} availability zones', count, chosen['type'], len(settings['networks'])))
        self.state.update(selection)

    def choose_nodepool(self, pools, data):
        # Offerings are per AZ, independent of NodePool. Reuse one inventory for all pools.
        from functools import lru_cache
        offered = lru_cache(maxsize=1)(self.offered_instance_types)
        plans, failures = {}, {}
        def reason(pool):
            name = pool['metadata']['name']
            try:
                plans[name] = self.karpenter_compute_options(pool, data, offered)
            except AWSReadError:
                raise
            except SetupError as exc:
                failures[name] = exc
                return tr('NodePool checks failed · placement, instance type or capacity')
        eligible = inventory(self.ui, pools, reason, unknown=lambda pool: bool(plans[pool['metadata']['name']][1]))
        details = [f'{name} · {exc.message}' for name, exc in failures.items()]
        if not eligible:
            if len(failures) == 1:
                raise next(iter(failures.values()))
            raise SetupError(tr('No usable NodePool. Check the selected subnets and capacity, then refresh EKS results.'),
                             details=details)
        pool = self.ui.choose(tr('Karpenter NodePool'), lambda: eligible, lambda x: x['metadata']['name'],
                              lambda x: x['metadata']['name'], refresh=False, check_details=details,
                              require_selection=True)
        return pool, plans[pool['metadata']['name']]

    def karpenter_compute_options(self, pool, evidence, offerings=None):
        from eks import (check_karpenter_cpu_capacity, karpenter_cpu_limit,
                         karpenter_cpu_status, karpenter_instance_types, nodepool_read_command)

        name = pool['metadata']['name']
        catalog = self.instance_catalog()
        candidates, unchecked, capacity_types = karpenter_instance_types(pool, evidence, self.state, catalog)
        if not candidates:
            raise SetupError(tr('NodePool {0} does not allow any instance type in the wizard catalog.', name),
                             recovery=(self.instance_catalog_hint(catalog),))
        eligible = self.check_wal_instance_types(candidates, tr('Karpenter NodePool {0}', name), catalog)
        offered = {item['type'] for item in (offerings or self.offered_instance_types)()}
        available = [item for item in eligible if item['type'] in offered]
        if not available:
            raise SetupError(tr('AWS does not list any of the compatible instance types for NodePool {0} in every selected availability zone. Compatible types: {1}.',
                                name, ', '.join(item['type'] for item in eligible)),
                             recovery=(tr('Choose another NodePool or go back and change the Kafka availability zones.'),))
        plans = self.capacity_plans(available)
        limit = karpenter_cpu_limit(pool)
        fitting = [(item, count) for item, count in plans if item['cpu'] * count <= limit]
        if not fitting:
            item, count = min(plans, key=lambda plan: plan[0]['cpu'] * plan[1])
            raise SetupError(
                tr('NodePool {0} allows compatible instance types, but its CPU limit is {1} vCPU. The smallest plan needs {2} × {3} at {4} vCPU each ({5} vCPU total).',
                   name, f'{limit:g}', count, item['type'], item['cpu'], count * item['cpu']),
                recovery=(tr('Choose another NodePool or ask the EKS administrator to raise the NodePool CPU limit.'),),
            )
        zones = [row['AvailabilityZone'] for row in self.state['subnets']]
        feasible, failures = [], []
        for item, count in fitting:
            status = karpenter_cpu_status(pool, evidence.get('nodes', {}).get('items'),
                                          zones, item['type'], item['cpu'], count)
            try:
                check_karpenter_cpu_capacity(
                    pool, status, item['type'],
                    recovery=(nodepool_read_command(self.state['home']['region'], self.state['eks'], name),)
                    if self.state.get('home', {}).get('region') and self.state.get('eks') else (),
                )
            except SetupError as error:
                failures.append(error)
            else:
                feasible.append((item, count))
        if not feasible:
            raise failures[0]
        return feasible, unchecked, capacity_types

    def check_current_managed_kafka_capacity(self, settings):
        from deployment_preparation import PreparationError
        from eks import kafka_node_inventory_command, kafka_node_selector, read_eks_nodes

        cluster = self.state['eks']
        region, group, instance_type = self.aws.region, settings['nodeGroup'], settings['instanceType']
        selector = kafka_node_selector(group, instance_type)
        try:
            with operation(self.ui.show, tr('Checking Ready nodes in the selected Kafka availability zones'), stage='eks.ready_nodes'):
                evidence = read_eks_nodes(region, cluster, selector)
        except PreparationError:
            evidence = None
        if evidence and self.check_managed_kafka_placement(evidence, check_taints=False, settings=settings):
            return
        self.ui.explain(tr('Could not verify current Ready nodes from this machine. Run this command with Kubernetes read access to the selected EKS cluster, or import results at EKS checks for Kafka. The wizard checks capacity there before you can continue to deployment.'))
        self.ui.show(kafka_node_inventory_command(region, cluster, group, instance_type))

    def eks_schedule(self):
        from eks import kafka_scheduling_artifact

        # Placement is derived from the selected capacity. Keep genuine taint
        # and mount-source decisions, but never ask to accept the same pool twice.
        self._fixed_step = True
        self.configure_eks_schedule()
        direct_helm = self.state.get('console_mode') == 'software'
        artifact = kafka_scheduling_artifact(self.state, helm=direct_helm)
        if direct_helm:
            self.complete_software_efs_source_group()
        self.ui.show_planned_file(artifact.path(self.directory))
        self.ui.explain(tr('At the next step, open the summary to review the Kafka scheduling YAML.'))

    def configure_eks_schedule(self):
        from eks import (check_scheduling_selection, default_karpenter_scheduling, nodepool_read_command,
                         pod_scheduling, scheduling, scheduling_snapshot_message)

        evidence = self.state.get('automq-eks_evidence')
        if self.state['capacity_mode'] == 'karpenter':
            pool = self.state['karpenter_nodepool']
            if self.manual_enabled('eks') and evidence is None:
                command = nodepool_read_command(self.state['home']['region'], self.state['eks'], pool)
                self._fixed_step = False
                source = self.scheduling_taint_source()
                if source == 'results':
                    evidence = self.import_eks_scheduling_evidence()
                else:
                    self.manual_fields(tr('Scheduling checks for NodePool {0}', pool), (), (), [VerificationCommand(
                        command,
                        tr('Run the command on a machine with EKS read access. Confirm spec.template.spec.taints and spec.template.spec.startupTaints are empty. If either contains a rule, return and use the administrator’s check results.'),
                    )])
            if evidence is None and self.manual_enabled('eks'):
                normalized = scheduling('{}', nodepool=pool)
            else:
                if not evidence or evidence.get('clusterArn') != self.state['eks']['arn']:
                    raise SetupError(tr('Default NodePool scheduling needs current EKS results for the selected cluster. Return to EKS checks for Kafka and collect or import the results.'))
                normalized = default_karpenter_scheduling(pool, evidence)
            self.ui.explain(tr('Kafka Pods will use NodePool {0}.', pool))
        else:
            group = self.state['nodegroup']
            name = group['nodegroupName']
            if self.manual_enabled('eks') and 'taints' not in group and group.get('status') != 'ACTIVE':
                self._fixed_step = False
                group = self.read_nodegroup_for_scheduling(name)
            taints = group.get('taints', [])
            if not valid_managed_nodegroup_taints(taints):
                raise SetupError(tr('Node group {0} results contain invalid taints. Run the read-only node group command again.', name))
            tolerations = [{'key': taint['key'], 'value': taint.get('value', ''), 'operator': 'Equal',
                            'effect': EKS_TAINT_EFFECTS[taint['effect']]} for taint in taints]
            placement = {'key': 'eks.amazonaws.com/nodegroup', 'operator': 'In', 'values': [name]}
            normalized = scheduling(json.dumps(pod_scheduling([placement], tolerations)))
            self.ui.explain(tr('Kafka Pods will use managed node group {0}.', name))

        spec = json.loads(normalized)
        allowed = check_scheduling_selection(spec, self.state, evidence)
        self.ui.explain(scheduling_snapshot_message(spec, allowed, self.state, evidence))
        self.state['schedule'] = normalized
        if self.state['capacity_mode'] == 'managed' and not self.manual_enabled('eks') and evidence:
            self.check_managed_kafka_placement(evidence)

    def scheduling_taint_source(self):
        self.ui.explain(tr('The wizard needs the selected nodes’ taints, which are restrictions that can prevent Kafka from running on those nodes.'))
        return self.option(tr('How will you check node taints?'), [
            ('results', tr('Use the administrator’s check results')),
            ('none', tr('Verify that the nodes have no taints')),
        ])

    def read_nodegroup_for_scheduling(self, name):
        cluster = self.state['eks']
        command = aws_command(self.state['home']['region'], 'eks', 'describe-nodegroup',
                              '--cluster-name', cluster['name'], '--nodegroup-name', name)
        if self.scheduling_taint_source() == 'results':
            filename = 'automq-nodegroup.json'
            self.ui.show_verification(VerificationCommand(
                f'{command} --output json > {filename}',
                tr('Run this command using an AWS identity with eks:DescribeNodegroup in the target account. Bring back {0} and enter its path. The wizard reads the taints configured on node group {1}.',
                   filename, name),
            ))
            _, raw = self.file(tr('Node group results file path'))
            try:
                group = json.loads(raw)['nodegroup']
            except (TypeError, ValueError, KeyError):
                group = None
            arn_prefix = cluster['arn'].replace(':cluster/', ':nodegroup/', 1) + f'/{name}/'
            if (not isinstance(group, dict) or group.get('nodegroupName') != name
                    or not str(group.get('nodegroupArn', '')).startswith(arn_prefix)):
                raise SetupError(tr('The results file must describe node group {0} in EKS cluster {1}. Run the command again and select the returned file.',
                                    name, cluster['name']))
            return group
        self.manual_fields(tr('Scheduling checks for managed node group {0}', name), (), (), [VerificationCommand(
            command + ' --query nodegroup.taints --output json',
            tr('The result must be empty. If it lists any taints, return and use the administrator’s check results.'),
        )])
        return {'nodegroupName': name, 'taints': []}

    def import_eks_scheduling_evidence(self):
        from eks import evidence_collection_requirements, evidence_command, evidence_handoff, invalid_evidence_section

        cluster = self.state['eks']
        diagnostics = section_directory(self.directory, 'diagnostics')
        path = diagnostics / 'collect-automq-eks-evidence.sh'
        if not path.is_file():
            path = evidence_command(diagnostics, self.state, cluster, 'automq-eks')
        self.ui.explain(evidence_collection_requirements(cluster['name']))
        self.ui.show_verification(VerificationCommand(
            shlex.join(['bash', str(path)]), evidence_handoff(path.name, 'automq-eks-evidence.json'),
        ))
        _, raw = self.file(tr('EKS check results file path'))
        try:
            evidence = json.loads(raw)
        except ValueError:
            evidence = None
        if (not isinstance(evidence, dict) or evidence.get('clusterArn') != cluster['arn']
                or invalid_evidence_section(evidence)):
            raise SetupError(tr('The scheduling check needs a valid EKS results file from {0}. Run the read-only collector for that cluster and import the new JSON.',
                                cluster['name']))
        return evidence

    def lb_subnets(self):
        compute_subnets = self.state['subnets']
        min_ips = 8
        compute_ids = {subnet['SubnetId'] for subnet in compute_subnets}
        shared = min_ips + math.ceil(self.state.get('node_count', 3) / len(compute_subnets))
        low_ip_subnets = [subnet['SubnetId'] for subnet in compute_subnets if subnet['AvailableIpAddressCount'] < shared]
        if low_ip_subnets:
            self.ui.explain(tr('Cannot reuse Kafka node subnets {0} for the load balancer. Each subnet needs at least {1} free IP addresses.',
                               ', '.join(low_ip_subnets), shared))
        else:
            mode = self.option(tr('Kafka NLB subnets'), [
                ('reuse', recommendation_label('Reuse the Kafka node subnets', tr('the network team allows shared subnets'))),
                ('select', tr('Select other existing subnets'))])
            if mode == 'reuse':
                if self.manual_enabled('network'):
                    region = self.state['home']['region']
                    ids = [subnet['SubnetId'] for subnet in compute_subnets]
                    self.manual_fields(tr('Kafka NLB subnets'), (), [
                        tr('In Amazon VPC → Subnets, check Available IPv4 addresses for each Kafka subnet. Use different subnets if any has fewer than {0} free IPv4 addresses for the load balancer.', min_ips),
                    ], [VerificationCommand(
                        aws_command(region, 'ec2', 'describe-subnets', '--subnet-ids', *ids, '--output', 'json'),
                        tr('Subnets must include a row for each selected SubnetId. Each State must be available and each AvailableIpAddressCount must be at least {0}.', min_ips),
                    )])
                self.state['lb_subnets'] = compute_subnets
                return
        self.ui.explain(tr('Select one subnet per Kafka availability zone. The list shows subnets with at least {0} free IP addresses.', min_ips))
        zones = [subnet['AvailabilityZone'] for subnet in compute_subnets]
        self.state['lb_subnets'] = self.subnets(tr('NLB subnets'), self.state['az_count'], zones, min_ips=min_ips,
                                                ip_budget=lambda sid: shared if sid in compute_ids else min_ips)

    def collect_evidence(self,cluster,purpose,console=False):
        return self.resource('eks', lambda: self.discover_eks_evidence(cluster, purpose, console),
                             lambda: self.manual_eks_checks(cluster, purpose, console))

    def discover_eks_evidence(self, cluster, purpose, console):
        from eks import (check_evidence, component_commands, eks_component_options, evidence_command, evidence_collection_requirements,
                         invalid_evidence_section, node_is_ready, nodepool_read_command, run_evidence_check)
        path = evidence_command(section_directory(self.directory, 'diagnostics'), self.state, cluster, purpose)
        output = path.with_name(f'{purpose}-evidence.json')
        options = [
            ('local', recommendation_label(tr('Query nodes and add-ons in {0} from this machine', cluster['name']),
                                           tr('this machine can reach EKS and has read access'))),
            ('copy', recommendation_label('Show the command to run on another machine',
                                          tr('another machine has EKS read access'))),
            ('import', tr('Import an existing EKS results file')),
        ]
        current = options[1] if self.state.get('eks_access_handoff') == cluster['arn'] else options[0]
        details = ()
        collect_again = False
        self.ui.explain(tr('The check reads nodes and add-ons from {0}. It uses a kubeconfig in the output directory.', cluster['name']))
        while True:
            if collect_again:
                mode = 'local'
                collect_again = False
            else:
                shortcuts = (tr('d. View the read-only EKS diagnostic'),) if details else ()
                mode, _ = self.ui.choose(tr('How do you want to collect EKS check results?'), lambda: options,
                                         lambda row: row[1], lambda row: row[0], current=current,
                                         refresh=False, shortcuts=shortcuts)
            if mode == 'd':
                self.ui.section(tr('Check details'))
                for line in details:
                    self.ui.show(line)
                continue
            if mode == 'local':
                if not self.precheck_eks_access(cluster, allow_handoff=False):
                    current = options[1]
                    continue
                try:
                    with operation(self.ui.show, tr('Collecting read-only EKS results from {0}', cluster['name']), stage='eks.collect_evidence'):
                        raw = run_evidence_check(path, output, env=self._eks_access_env)
                except SetupError as error:
                    self.ui.show_error(tr('EKS check failed for {0}', cluster['name']), error, recovery=(
                        tr('The wizard is still checking {0}. After resolving the problem above, choose {1}. To delegate, show the command and bring back {2}.',
                           cluster['name'], options[0][1], output.name),
                    ))
                    details = error.details
                    current = options[1]
                    continue
            else:
                current = options[2]
                if mode == 'copy':
                    self.ui.explain(tr('Run the command where the Kubernetes API for {0} is reachable. The executor needs eks:DescribeCluster and permission to read the Kubernetes resources being checked. Bring back the new {1} and choose Import the results file.',
                                       cluster['name'], output.name))
                    action = self.ui.preparation(path, tr('Back to EKS check options'),
                                                 continue_label=tr('r. Import the results file'), handoff=True, execution='handoff')
                    if action != 'r':
                        continue
                try:
                    _, raw = self.file(tr('EKS check results file path'))
                except Back:
                    continue
                except SetupError as error:
                    self.ui.explain(str(error))
                    continue
            try:
                data = json.loads(raw)
            except ValueError:
                data = None
            if not isinstance(data, dict):
                self.ui.explain(tr('The wizard could not read the results as JSON. Run the collection command again and import the new {0}.', output.name))
                continue
            if data.get('clusterArn') != cluster['arn']:
                self.ui.explain(tr('The results do not match EKS cluster {0}. Run the check for this cluster, or import a results file collected for it.', cluster['name']))
                continue
            invalid = invalid_evidence_section(data)
            if invalid:
                self.ui.explain(tr('The EKS results for {0} contain invalid {1} data. Run the collection command again and import the new {2}.',
                                   cluster['name'], invalid, output.name))
                continue
            try:
                with operation(self.ui.show, tr('Checking EKS component evidence'), stage='eks.component_checks'):
                    result = check_evidence(data, cluster, self.state['wal'], console, **eks_component_options(self.state))
            except SetupError as error:
                self.ui.show_error(tr('EKS check failed for {0}', cluster['name']), error, recovery=(
                    tr('Give the failed check to the administrator of EKS cluster {0}. After they fix it, collect fresh EKS results.', cluster['name']),
                ))
                preparation = None if vars(self).get('delivery') else component_commands(path.parent, self.state, cluster, data, purpose, console,
                                                 only_for_missing_components=True)
                handoff = self.state.get('eks_access_handoff') == cluster['arn']
                if preparation:
                    self.ui.explain(tr('This script prepares supported components that are missing. Share the script and any policy and values files it references with the administrator.'))
                    action = self.ui.preparation(preparation, tr('Back to EKS checks'),
                        continue_label=tr('r. Collect fresh EKS check results'), handoff=True,
                        execution='handoff' if handoff else 'aws')
                    collect_again = action == 'r' and not handoff
                current = options[1] if handoff else options[0]
                continue
            if not console and self.state.get('capacity_mode') == 'managed':
                try:
                    self.check_managed_kafka_placement(data, check_taints=False)
                except SetupError as error:
                    self.ui.show_error(tr('Kafka cannot be scheduled in the selected availability zones'), error,
                                       recovery=(tr('Add eligible nodes in the affected availability zones and collect fresh EKS results, or go back to change Kafka subnets, instance type or Pod scheduling.'),))
                    current = options[0]
                    continue
            break
        if not vars(self).get('delivery'):
            component_commands(self.directory, self.state, cluster, data, purpose, console)
        if not console and self.state.get('capacity_mode') == 'karpenter':
            pools = data.get('nodepools', {}).get('items', [])
            if not pools:
                capacity_step = tr('Kafka node subnets') if self.state.get('subnet_capacity_mode') else tr('EKS capacity for Kafka')
                raise SetupError(tr('The check results for EKS cluster {0} contain no Karpenter NodePools. Ask the EKS administrator to verify that a NodePool exists and is readable, then collect fresh results. You can also return to {1} and choose a managed node group.',
                                    cluster['name'], capacity_step))
            pool, (plans, unchecked, capacity_types) = self.choose_nodepool(pools, data)
            name = pool['metadata']['name']
            chosen, count = self.select_compute(tr('Instance types matching the checked NodePool requirements'), plans)
            self.ui.explain(tr('Kafka node instance type for NodePool {0}: {1}', name, chosen['type']))
            self.ui.explain(tr('Selected Kafka capacity: {0} nodes × {1}', count, chosen['type']))
            from eks import check_karpenter_cpu_capacity, karpenter_cpu_status

            cpu_status = karpenter_cpu_status(pool, data['nodes']['items'],
                                              [row['AvailabilityZone'] for row in self.state['subnets']],
                                              chosen['type'], chosen['cpu'], count)
            self.ui.explain(check_karpenter_cpu_capacity(pool, cpu_status, chosen['type']))
            if capacity_types:
                labels = {'on-demand': tr('On-Demand'), 'spot': tr('Spot'), 'reserved': tr('Capacity reservation')}
                self.ui.explain(tr('EC2 capacity types allowed by {0} · {1}', name,
                                   ', '.join(labels[capacity] for capacity in capacity_types)))
            zones = sorted({subnet['AvailabilityZone'] for subnet in self.state['subnets']})
            nodes = data['nodes']['items']
            if all('labels' in node['metadata'] for node in nodes):
                ready = Counter()
                for node in nodes:
                    labels = node['metadata']['labels']
                    if (labels.get('karpenter.sh/nodepool') == name
                            and labels.get('node.kubernetes.io/instance-type') == chosen['type'] and node_is_ready(node)):
                        ready[labels.get('topology.kubernetes.io/zone')] += 1
                self.ui.explain(tr('Ready {0} nodes in {1} · {2}', chosen['type'], name,
                                   ', '.join(f'{zone} {ready[zone]}' for zone in zones)))
            if unchecked:
                self.ui.explain(tr('The wizard could not evaluate these requirements for {0} · {1}', name, ', '.join(unchecked)))
                self.ui.explain(tr('Run this read-only command from a machine with EKS access. Ask the EKS administrator to check that the values under spec.template allow Kafka to run on the selected instance type in the selected availability zones.'))
                self.ui.show(nodepool_read_command(self.state['home']['region'], cluster, name))
            self.state.update(karpenter_nodepool=name, instance_type=chosen['type'], instance_spec=chosen, node_count=count)
        self.ui.explain(tr('Ready nodes across the EKS cluster · {0}. Storage drivers found · {1}.',
                           result['readyNodes'], ', '.join(result['drivers'])))
        if mode != 'local':
            try:
                collected_at = datetime.fromisoformat(data.get('collectedAt', ''))
                collected_at = collected_at.astimezone(timezone.utc) if collected_at.tzinfo else None
            except (ValueError, TypeError, OverflowError):
                collected_at = None
            if collected_at:
                self.ui.explain(tr('Imported EKS results collected at {0}. Recheck if the cluster configuration has changed.',
                                   collected_at.strftime('%Y-%m-%d %H:%M:%S UTC')))
            else:
                self.ui.explain(tr('The imported file has no valid collection time. Run the command again for current results and import the new file.'))
                self.ui.explain(evidence_collection_requirements(cluster['name']))
                self.ui.show(shlex.join(['bash', str(path.resolve())]))
        if not console:
            if self.state.get('console_mode') == 'software':
                self.ui.explain(tr('Test Kafka from the client network after deployment.'))
            else:
                self.ui.explain(tr('Console needs TCP 443 to the EKS API, TCP 9090 for Pod metrics, and TCP 9102 to the brokers. Kafka clients need access to their selected ports. The load balancer must be able to route to Pod IPs in the VPC.'))
        self.state[purpose+'_evidence'] = data
        return result

    def managed_kafka_placement(self, state=None):
        state = self.state if state is None else state
        return {
            'nodeGroup': state['nodegroup']['nodegroupName'],
            'networks': [{'zone': subnet['AvailabilityZone']} for subnet in state['subnets']],
            'instanceType': state['instance_type'],
            'minimumNodes': max(3, state['node_count']),
            'schedule': json.loads(state.get('schedule') or '{}'),
        }

    def check_managed_kafka_placement(self, evidence, *, check_taints=True, settings=None):
        from deployment_preparation import eligible_node_counts, nodes_per_zone
        from eks import _node_scheduling_fields

        early = settings is not None
        nodes = evidence['nodes']['items']
        if any(_node_scheduling_fields(node) is None for node in nodes):
            if early:
                return False
            raise SetupError(tr('The EKS results do not include node labels, taints or scheduling status. Collect new results with the current wizard.'))
        settings = settings if early else self.managed_kafka_placement()
        counts = eligible_node_counts(settings, nodes, check_taints=check_taints)
        minimum = nodes_per_zone(settings['minimumNodes'], len(counts))
        rows = [tr('{0}: {1} eligible Ready nodes, {2} needed', zone, count, minimum)
                for zone, count in counts.items() if count < minimum]
        if rows:
            recovery = (tr('Add Ready nodes in the affected availability zones, choose another node group or instance type, or go back to change the Kafka subnets.') if early else
                        tr('Add eligible nodes in the affected availability zones and collect fresh EKS results, or go back to change Kafka subnets, instance type or Pod scheduling.'))
            raise SetupError(
                tr('The Kafka plan needs {0} eligible nodes of type {1} in node group {2}.',
                   settings['minimumNodes'], settings['instanceType'], settings['nodeGroup']) + ' ' + ' · '.join(rows),
                recovery=(recovery,),
            )
        return True

    def manual_eks_checks(self, cluster, purpose, console):
        from eks import eks_component_options, eks_components, evidence_collection_requirements, evidence_command, evidence_handoff
        from deployment_preparation import nodes_per_zone

        checks = []
        options = eks_component_options(self.state)
        components = eks_components(self.state['wal'], console, **options)
        if console:
            checks.append(tr('Ask the EKS administrator to confirm that a Console Pod can provision and mount an EBS volume with the selected storage driver.'))
        else:
            checks.extend([
                tr('Confirm the deployment machine can access the Kubernetes API and Kafka clients can reach the selected listener.')
                if options else tr('Confirm network access separately. Console needs TCP 443 to the EKS API, TCP 9090 for Pod metrics and TCP 9102 to brokers. Kafka clients need their selected ports, and the load balancer needs a route to Pod IPs.'),
            ])
            if self.state.get('capacity_mode') == 'karpenter' and not self.state.get('karpenter_nodepool'):
                self.manual_eks_capacity('karpenter')
            if self.state.get('capacity_mode') == 'managed':
                settings = self.managed_kafka_placement()
                zones = sorted({row['zone'] for row in settings['networks']})
                minimum = nodes_per_zone(settings['minimumNodes'], len(zones))
                checks.extend((
                    tr('Kafka needs {0} nodes of type {1} from node group {2}. Count at least {3} eligible Ready nodes in each selected availability zone ({4}). The wizard does not add nodes to the selected group.',
                       settings['minimumNodes'], settings['instanceType'], settings['nodeGroup'], minimum, ', '.join(zones)),
                    tr('In the results file, count only nodes whose metadata.labels match the selected node group, instance type, availability zone and any custom affinity rules. Ready must be True in status.conditions, spec.unschedulable must be false, and each NoSchedule or NoExecute taint needs a matching Kafka Pod toleration.'),
                    tr('If any selected availability zone has too few eligible nodes, stop here. Ask the EKS administrator to add nodes in that zone, or go back to change the selected availability zones or Kafka Pod scheduling.'),
                ))
        collector = section_directory(self.directory, 'diagnostics') / 'collect-automq-eks-evidence.sh'
        if console and self.state.get('eks_checks', {}).get('userConfirmed') and collector.is_file():
            path, result_file = collector, 'automq-eks-evidence.json'
            checks.append(tr('If you just collected results for this same EKS cluster for Kafka, you can use that JSON to verify the Console requirements below.'))
        else:
            path = evidence_command(section_directory(self.directory, 'diagnostics'), self.state, cluster, purpose)
            result_file = f'{purpose}-evidence.json'
        checks.extend((evidence_collection_requirements(cluster['name']), evidence_handoff(path.name, result_file)))
        label = tr('EKS checks for Console') if console else tr('EKS checks for Kafka')
        self.manual_fields(label, (), checks, [VerificationCommand(
            shlex.join(['bash', path.name]),
            tr('Open {0} and match clusterArn to the selected cluster. In nodes.items, look for a worker with Ready set to True in status.conditions. In daemonsets.items, aws-node needs status.numberReady of at least 1 and at least status.desiredNumberScheduled. In drivers.items, look for {1}. In deployments.items, status.availableReplicas must be at least 1 for each of {2}.',
               result_file, ', '.join(components.drivers), ', '.join(components.deployments)),
        )])
        self.state.pop(purpose + '_evidence', None)
        confirmed = not self.state.get('manual_confirmations', {}).get(label, {}).get('pending', False)
        return {'userConfirmed': confirmed}

    def eks_prerequisites(self):
        self.state['eks_checks']=self.collect_evidence(self.state['eks'],'automq-eks')

    def console_eks(self):
        cluster = self.state['eks']
        self.ui.explain(tr('AutoMQ Console will use the same EKS cluster as Kafka ({0}).', cluster['name']))
        self.state['console_eks'] = cluster
        from eks import check_evidence
        kafka_evidence = self.state.get('automq-eks_evidence', {})
        if kafka_evidence.get('clusterArn') == cluster['arn']:
            try:
                self.state['console_eks_checks'] = check_evidence(kafka_evidence, cluster, self.state['wal'], True)
            except SetupError:
                pass
            else:
                self._fixed_step = True
                self.state['console-eks_evidence'] = kafka_evidence
                self.ui.explain(tr('The Kafka EKS results also cover the Console checks for {0}.', cluster['name']))
                return
        self.state['console_eks_checks'] = self.collect_evidence(cluster, 'console-eks', True)

    def local_console_placement(self):
        return (bool(vars(self).get('delivery')) and not self.manual_enabled('network')
                and not self.manual_enabled('eks')
                and self.state.get('eks_access_handoff') != self.state.get('console_eks', {}).get('arn'))

    def console_zone_priority(self, subnets, *, recheck=False, inventory_subnets=None):
        from eks import console_scale_zones
        from eks_console import console_blocked_zones, console_capacity_by_zone, console_zone_reason

        cluster = self.state['console_eks']
        evidence = self.state.get('console-eks_evidence') or {}
        pools = {}
        refresh = (evidence.get('clusterArn') == cluster['arn'] and 'nodepools' in evidence
                   and evidence.get('collectedAt'))
        with operation(self.ui.show, tr('Checking Console node capacity'), stage='eks.console_node_capacity'):
            capacity = console_capacity_by_zone(self.aws.region, cluster, subnets, pools=pools if refresh else None)
            blocked = console_blocked_zones(self.aws, cluster, {z for z, v in capacity.items() if v is not None},
                                            inventory_subnets or subnets, pools)
        if refresh:
            evidence = dict(evidence, nodepools=pools)
        possible = console_scale_zones(evidence, cluster)
        if blocked:
            message = tr('No capacity in {0}. Check pool taints, zones and limits. The managed groups cannot supply a large enough node. Provide a node with 1 free CPU, 4 GiB free memory and a Pod slot (for example, 2 vCPU and 8 GiB).', ', '.join(sorted(blocked)))
            if recheck:
                raise SetupError(message)
            self.ui.explain(message)
        priority = {}
        for zone, missing in capacity.items():
            if zone in blocked:
                continue
            if missing is None:
                priority[zone] = 0
                continue
            priority[zone] = 1 if zone in possible else 2
            hint = tr('Karpenter may scale out') if zone in possible else tr('Confirm scaling capacity')
            self.ui.explain(tr('{0} · {1}', console_zone_reason(zone, missing), hint))
        if any(priority.values()):
            ready = [zone for zone, rank in priority.items() if rank == 0]
            if ready:
                self.ui.explain(tr('Current capacity fits Console in {0}.', ', '.join(ready)))
            if recheck or not ready:
                self.ui.explain(tr('Console may wait for capacity. The wizard does not add nodes.'))
        return priority

    def console_eks_subnets(self):
        self.state['console_eks_subnets'] = self.select_console_subnets()

    def select_console_subnets(self, *, efs=False):
        from eks_console import check_console_capacity, console_capacity_guidance

        cluster = self.state['console_eks']
        manual_checks = (console_capacity_guidance(cluster['name']),
                         tr('If no node has enough capacity, select subnets in a zone with capacity or ask the EKS administrator to add it.'))
        if self.manual_enabled('network') and self.state.get('subnets'):
            mode = self.option(tr('Console EKS workload subnets'), [
                ('reuse', tr('Reuse the selected Kafka subnets')),
                ('select', tr('Enter other subnets used by the same EKS cluster')),
            ])
            if mode == 'reuse':
                ids = [subnet['SubnetId'] for subnet in self.state['subnets']]
                region = self.state['home']['region']
                self.manual_fields(tr('Console EKS workload subnets'), (), manual_checks, [VerificationCommand(
                    aws_command(region, 'ec2', 'describe-subnets', '--subnet-ids', *ids, '--output', 'json'),
                    tr('In Subnets, match every SubnetId to the selected subnets. Each State must be available, and each VpcId must match the EKS VPC. AvailabilityZone shows where to check for worker capacity.'),
                )])
                return self.state['subnets']
        def check_selection(subnets):
            if self.manual_enabled('eks') or self.state.get('eks_access_handoff') == cluster['arn']:
                zones = sorted({subnet['AvailabilityZone'] for subnet in subnets})
                config = '"$automq_console_check_dir/kubeconfig"'
                setup = aws_command(self.state['home']['region'], 'eks', 'update-kubeconfig',
                                    '--name', cluster['name'], '--alias', cluster['arn'],
                                    '--kubeconfig') + ' ' + config
                selector = 'topology.kubernetes.io/zone in (' + ','.join(zones) + ')'
                command = (
                    '( automq_console_check_dir=$(mktemp -d) || exit 1; '
                    'trap \'rm -f -- "$automq_console_check_dir/kubeconfig"; rmdir -- "$automq_console_check_dir"\' EXIT; '
                    + setup + ' && ' + shlex.join([
                        'kubectl', '--context', cluster['arn'], '--request-timeout=8s',
                        'describe', 'nodes', '-l', selector,
                    ]) + ' --kubeconfig ' + config + ' )'
                )
                self.manual_fields(tr('Console node capacity for remote deployment'), (), [
                    tr('Run this check from the machine that will deploy Console. Selected availability zones: {0}.',
                       ', '.join(zones)),
                    *manual_checks,
                ], [VerificationCommand(command, manual_checks[0])])
                return
            if local:
                self.console_zone_priority(subnets, recheck=True)
                return
            with operation(self.ui.show, tr('Checking Console node capacity'), stage='eks.console_node_capacity'):
                check_console_capacity(self.aws.region, cluster, subnets)

        local = self.local_console_placement()
        title = tr('Console EFS restart zones') if efs else tr('Console EKS workload subnets')
        if efs:
            self.state.setdefault('_multi_choices', {}).setdefault(title, self.state['console_eks_subnets'])
        return self.subnets(
            title, count=1 if local and not efs else None, require_nat=True, console_nodes=local,
            check_selection=check_selection, manual_checks=manual_checks)

    def binding(self, purpose):
        from eks_identity import auto, choose
        if vars(self).get('delivery') and auto(self.state):
            if choose(self, purpose):
                self._fixed_step = True
                return
            self.ui.explain(tr('Identity capability is unverified. Select the prerequisite your EKS administrator will provide. Check it before applying.'))
        cluster = self.state['eks' if purpose == 'cluster' else 'console_eks']
        self.ui.explain(tr('Use the AWS identity method configured for {0}.', cluster['name']))
        self.ui.explain(tr('EKS Pod Identity uses an agent on the EKS nodes. IRSA uses an IAM OIDC provider. Deployment preparation checks the selected prerequisite.'))
        options = [('pod', 'EKS Pod Identity'), ('irsa', 'IAM roles for service accounts (IRSA)')]
        method = self.option(tr('AWS workload identity'), options, option_id='eks.binding.' + purpose, require_selection=True)
        region = self.state['home']['region']
        if method == 'irsa' and not cluster.get('identity', {}).get('oidc', {}).get('issuer'):
            prefixes = (f'https://oidc.eks.{region}.amazonaws.com/id/', f'https://oidc-eks.{region}.api.aws/id/')

            def issuer(raw):
                if not any(raw.startswith(prefix) and re.fullmatch(r'[A-Za-z0-9]+', raw.removeprefix(prefix)) for prefix in prefixes):
                    raise SetupError(tr('Copy the EKS OpenID Connect provider URL. It starts with {0} or {1}.', *prefixes))
                return raw

            if self.manual_enabled('eks'):
                lookup = aws_command(region, 'eks', 'describe-cluster', '--name', cluster['name'],
                                     '--query', 'cluster.identity.oidc.issuer', '--output', 'text')
                values = self.manual_fields(tr('EKS OIDC issuer for IRSA'), [
                    ('issuer', tr('EKS OpenID Connect provider URL'), None, issuer),
                ], (),
                    [VerificationCommand(
                        lookup,
                        tr('The command prints one HTTPS URL. It must match the entire URL you entered, including the suffix after /id/. If the result is None or empty, check the selected cluster with the EKS administrator before continuing.'),
                    )], source=(tr('In Amazon EKS, copy OpenID Connect provider URL from the Cluster info panel for {0}.', cluster['name']),),
                    lookup=lookup)
                cluster.setdefault('identity', {}).setdefault('oidc', {})['issuer'] = values['issuer']
            else:
                raise SetupError(tr('Could not read an OIDC issuer for EKS cluster {0}. Verify its OpenID Connect provider URL or choose EKS Pod Identity.', cluster['name']))
        self.state[purpose + '_binding'] = method

    def permissions_preview(self):
        state = self.state
        kafka_on_eks = state.get('deploy_type') == 'K8S'
        self.ui.section(tr('Permissions for this deployment'))
        if state.get('zone', {}).get('terraform_owner'):
            self.ui.explain(tr('Terraform will bind DNS permissions to the new zone ID. For existing roles, ask the administrator to review the DNS policies after the zone is created.'))
        self.ui.explain(tr('These IAM roles provide the runtime permissions for AutoMQ Console and Kafka. The identity that runs deployment commands needs its own execution permissions.'))
        if kafka_on_eks:
            self.ui.explain(tr('Kafka Pods on {0} → Kubernetes service account → Kafka IAM role', state['eks']['name']))
        else:
            self.ui.explain(tr('Kafka on EC2 → Instance profile → Kafka IAM role'))
        self.ui.explain('  └─ ' + tr('AWS IAM policy → Read and write the Kafka data bucket'))

        if state.get('console_mode') == 'existing':
            self.ui.explain(tr('Existing AutoMQ Console → Current Console IAM role'))
        elif state.get('console_deploy') == 'K8S':
            self.ui.explain(tr('Console Pod on {0} → Kubernetes service account → Console IAM role', state['console_eks']['name']))
        else:
            self.ui.explain(tr('Console on EC2 → Instance profile → Console IAM role'))
        branch = '  ├─ ' if kafka_on_eks else '  └─ '
        self.ui.explain(branch + tr('AWS IAM policy → Manage deployment resources'))
        if kafka_on_eks:
            from eks_console_rbac import local_console
            self.ui.explain('  └─ ' + (tr('Console ServiceAccount → Kubernetes RBAC on {0}', state['eks']['name'])
                                       if local_console(state) else
                                       tr('EKS access entry → Deploy and manage Kafka on {0}', state['eks']['name'])))

    def cluster_binding(self):
        from eks_console_rbac import check_version
        check_version(self.state)
        self.state.pop('eks_admin_consent', None)
        if vars(self).get('delivery') and self.state.get('resource_strategy') == 'create':
            # Earlier checkpoints had an externally supplied service account.
            self.state['service_account'] = 'automq-' + self.state['name'] + '-kafka'
        if self.state.get('console_mode') == 'existing':
            self.ui.explain(tr('The existing Console owner must verify cluster-wide AmazonEKSClusterAdminPolicy on the target EKS cluster. No existing access will be changed.'))
        self.permissions_preview()
        self.binding('cluster')

    def console_binding(self): self.binding('console')

    def cluster_identity(self):
        if self.state.get('deploy_type') != 'K8S' and not resources_plan.automatic(self, 'cluster_identity'):
            self.permissions_preview()
        self.identity('cluster_role', 'cluster-role')

    def console_identity(self):
        self.identity('console_role', 'console-role')
        self.refresh_attached_policies()

    def refresh_attached_policies(self):
        roles = [role for role in (self.state['cluster_role'], self.state['console_role'])
                 if not role.get('create_on_prepare') and not role.get('terraform_managed') and not role.get('eks_managed')]
        self.state['attached_policies'] = sorted(set(self.resource(
            'iam', lambda: self.discover_attached_policies(roles), lambda: self.manual_attached_policies(roles)))) if roles else []

    def discover_attached_policies(self, roles):
        return {
            policy['PolicyArn']
            for role in roles
            for policy in read_aws_list(self.aws, 'iam', 'list-attached-role-policies', 'AttachedPolicies',
                                        '--role-name', role['RoleName'], required={'PolicyArn': str})
        }

    def manual_attached_policies(self, roles):
        arns = []
        for role in roles:
            if '_manual_attached_policies' in role:
                arns.extend(role['_manual_attached_policies'])
                continue
            name = role['RoleName']
            verification = self.attached_policies_command(name)
            values = self.manual_fields(tr('Managed policies attached to {0}', name), [
                ('policies', tr('Managed policy ARNs, separated by commas'), '', self.parse_attached_policies),
            ], [self.attached_policy_check()], [verification],
                source=(self.attached_policy_source(),), lookup=verification.command)
            arns.extend(values['policies'])
        return arns

    def parse_attached_policies(self, raw):
        pattern = rf'arn:aws:iam::(?:aws|{self.state["account"]}):policy/(?:[!-~]+/)?[A-Za-z0-9_+=.@-]+'
        candidates = re.split(r',(?=\s*arn:)', raw) if raw else []
        arns = [arn.strip() for arn in candidates]
        if any(not re.fullmatch(pattern, arn) or any(char in arn for char in '*?$') for arn in arns):
            raise SetupError(tr('Enter full managed-policy ARNs in the selected AWS account or AWS-managed policy ARNs. Separate multiple ARNs with commas.'))
        return sorted(set(arns))

    def attached_policy_check(self):
        return tr('Check that you included every attached managed policy. AutoMQ Console uses the ARNs to read those policies.')

    def attached_policy_source(self):
        return tr('In the role’s Permissions tab, open each attached managed policy and copy its ARN from Summary. Enter the ARNs separated by commas. Leave the field blank if the role has no managed policies.')

    def attached_policies_command(self, name):
        return VerificationCommand(
            aws_command(self.state['home']['region'], 'iam', 'list-attached-role-policies', '--role-name', name,
                        '--query', "join(',', AttachedPolicies[].PolicyArn)", '--output', 'text'),
            tr('Copy every ARN printed by the command, separated by commas. If the query succeeds with no output, leave the field blank.'),
        )

    def identity(self, key, purpose):
        is_kafka = key == 'cluster_role'
        existing_console = not is_kafka and self.state.get('console_mode') == 'existing'
        platform = self.state.get('deploy_type' if is_kafka else 'console_deploy')
        if (platform == 'K8S' and not existing_console and vars(self).get('delivery')
                and self.state.get('resource_strategy') == 'create'):
            from eks_identity import assign
            assign(self.state, 'cluster' if is_kafka else 'console')
            if not is_kafka:
                from eks_identity import review_access
                review_access(self)
                return
            self._fixed_step = True
            return
        if platform == 'K8S' or existing_console:
            return self.resource('iam', lambda: self.discover_identity(key, purpose),
                                 lambda: self.manual_identity(key, purpose))

        from core import ec2_role_trust
        from eks import workload_role_name

        state = self.state
        account, name = state['account'], workload_role_name(state, purpose)
        component = 'Kafka' if is_kafka else 'AutoMQ Console'
        native = vars(self).get('delivery')
        from native_runtime_iam import supported
        managed = native and supported(state, key)
        if managed:
            if not state.get('resource_strategy'):
                self.ui.explain(tr('The role defines what {0} can do. The instance profile connects it to EC2. Terraform creates both only after you approve the IAM plan.', component))
                self.ui.explain(tr('If your team restricts IAM changes, hand the bundle to an administrator or use an approved role and profile.'))
            if is_kafka and state.get('console_mode') == 'existing':
                self.ui.explain(tr('Ask the Console owner to verify access to this Kafka role. The wizard cannot change the existing Console role.'))
        elif native:
            self.ui.explain(tr('Terraform references the IAM role and instance profile for {0}. Use an existing pair or have your administrator prepare the proposed names before deployment.', component))
        else:
            self.ui.explain(tr('You can finish configuring {0} now. During deployment preparation, the wizard creates the dedicated IAM role and EC2 instance profile, then applies the reviewed runtime permissions.', component))
        while True:
            choices = [
                ('new', tr('Have an administrator prepare the role and profile separately') if managed else
                 tr('Ask an administrator to prepare a dedicated role and profile (recommended if you have none)') if native
                 else tr('Create a dedicated role during deployment preparation (recommended)')),
                ('existing', tr('Use an existing role (select or enter manually)')),
            ]
            previous = state.get(key, {})
            if managed:
                choices.insert(0, ('terraform', tr('Create a dedicated IAM role and instance profile at deployment (recommended)')))
            current = ('terraform' if previous.get('terraform_managed') else 'new' if previous.get('create_on_prepare')
                       else 'existing' if previous.get('Arn') else None)
            choice = self.option(tr('How should {0} get its IAM role?', component), choices, current,
                                 option_id='ec2.' + key + '.source' if managed else None,
                                 legacy_titles=('How should {0} get its IAM role?'.format(component),))
            if choice == 'terraform':
                from native_runtime_iam import select_role
                self._fixed_step = bool(state.get('resource_strategy'))
                select_role(state, key)
                return
            if choice == 'new':
                state[key] = {'RoleName': name, 'Arn': f'arn:aws:iam::{account}:role/{name}',
                              'AssumeRolePolicyDocument': ec2_role_trust(), 'create_on_prepare': True}
                state[key + '_profile'] = {'InstanceProfileName': name, 'Arn': f'arn:aws:iam::{account}:instance-profile/{name}'}
                return
            if previous.get('terraform_managed') or previous.get('create_on_prepare'):
                state.pop(key, None)
                state.pop(key + '_profile', None)
            try:
                return self.resource('iam', lambda: self.discover_identity(key, purpose),
                                     lambda: self.manual_identity(key, purpose))
            except Back:
                if state.get('resource_strategy'):
                    raise
                continue

    def manual_identity(self, key, purpose):
        from eks import trust, workload_role_name

        state = self.state
        region, account = state['home']['region'], state['account']
        is_kafka = key == 'cluster_role'
        existing_console = not is_kafka and state.get('console_mode') == 'existing'
        on_eks = (state.get('deploy_type') if is_kafka else state.get('console_deploy')) == 'K8S'
        label = tr('Kafka cluster IAM role') if is_kafka else tr('Console IAM role')
        previous = state.get(key, {})
        checks = []
        kafka_arn = state['cluster_role']['Arn'] if not is_kafka and state.get('deploy_type') == 'K8S' else None
        if on_eks and not existing_console:
            cluster = state['eks' if is_kafka else 'console_eks']
            namespace = state['namespace'] if is_kafka else state.get('console_namespace', 'automq-console')
            service_account = state['service_account'] if is_kafka else 'automq-console'
            method = state['cluster_binding' if is_kafka else 'console_binding']
            method_label = 'EKS Pod Identity' if method == 'pod' else 'IRSA'
            role_name = workload_role_name(state, purpose)
            native = vars(self).get('delivery')
            choice = 'existing' if state.get('resource_strategy') == 'reuse' else self.option(label, [('new', tr('Ask an administrator to prepare {0} before deployment', role_name) if native
                                         else tr('Create {0} during deployment preparation', role_name)),
                                         ('existing', tr('Enter an existing IAM role'))])
            if choice == 'new':
                arn = f'arn:aws:iam::{account}:role/{role_name}'
                if arn == kafka_arn:
                    raise SetupError(tr('Kafka and Console need different IAM roles. Select a dedicated Console role before granting EKS access.'))
                if native:
                    self.ui.explain(tr('The administrator must prepare the role and its trust policy. Terraform will only reference the role.'))
                    state[key] = {'RoleName': role_name, 'Arn': arn, 'create_on_prepare': True,
                                  'AssumeRolePolicyDocument': trust(state, cluster, namespace, service_account, method)}
                    state.setdefault('workload_bindings', {})[purpose] = (cluster, namespace, service_account, method)
                    return
                self.ui.explain(tr('Deployment preparation will check the name {0} and create the role and its trust policy if it is absent.', role_name))
                self.ui.explain(tr('To check now, use AWS account {0} and search IAM → Roles for this name, or run the read-only command.', account))
                command = VerificationCommand(
                    aws_command(region, 'iam', 'list-roles', '--query', f"Roles[?RoleName=='{role_name}'].Arn", '--output', 'json'),
                    tr('An empty list ([]) means the name is available. If the result contains an ARN, choose an existing role. If access is denied, let deployment preparation check the name.'),
                )
                self.ui.show(command.command)
                self.ui.explain(command.expected)
                plan = self.option(tr('When should the name {0} be checked?', role_name), [
                    ('later', tr('Check the name and create the role during deployment preparation')),
                    ('verified', tr('I checked that the role name is available. Create it during deployment preparation')),
                    ('existing', tr('Enter an existing IAM role')),
                ])
                if plan != 'existing':
                    if plan == 'verified':
                        state.setdefault('manual_confirmations', {})[label] = {
                            'label': label, 'entered': {}, 'requirements': [], 'commands': [command],
                            'owner_account': account,
                        }
                    state[key] = {'RoleName': role_name, 'Arn': arn, 'create_on_prepare': True,
                                  'AssumeRolePolicyDocument': trust(state, cluster, namespace, service_account, method)}
                    state.setdefault('workload_bindings', {})[purpose] = (cluster, namespace, service_account, method)
                    return
            checks.append(tr('The trust policy must let {1}/{2} in EKS cluster {3} assume this role using {0}.',
                             method_label, namespace, service_account, cluster['name']))

        def iam_arn(raw, resource_type):
            prefix = f'arn:aws:iam::{account}:{resource_type}/'
            pattern = r'(?:[!-~]+/)?[A-Za-z0-9_+=,.@-]+'
            if (not raw.startswith(prefix) or not re.fullmatch(pattern, raw.removeprefix(prefix))
                    or any(char in raw for char in '*?$')):
                raise SetupError(tr('Copy the full IAM ARN from account {0}. This field expects an ARN beginning with {1}.', account, prefix))
            return raw

        def role_arn(raw):
            arn = iam_arn(raw, 'role')
            if arn == kafka_arn:
                raise SetupError(tr('Kafka and Console need different IAM roles. Select a dedicated Console role before granting EKS access.'))
            return arn

        def trust_document(raw):
            try:
                if not raw.startswith('{'):
                    path = Path(raw).expanduser()
                    if not path.is_file():
                        parts = shlex.split(raw)
                        if len(parts) == 1:
                            path = Path(parts[0]).expanduser()
                    if not path.is_file() or path.stat().st_size > 1024 * 1024:
                        raise ValueError()
                    raw = path.read_text(encoding='utf-8')
                document = json.loads(raw)
            except (OSError, ValueError, RuntimeError):
                raise SetupError(tr('Save the role trust policy as a local JSON file and enter its path, or paste the whole policy as one line of JSON.')) from None
            statements = document.get('Statement') if isinstance(document, dict) else None
            if isinstance(statements, dict):
                statements = [statements]
            if not isinstance(statements, list) or not statements or any(not isinstance(statement, dict) for statement in statements):
                raise SetupError(tr('Use the role trust policy JSON from the Trust relationships tab. The document must have a Statement object or list.'))
            return document

        trust_default = previous.get('AssumeRolePolicyDocument')
        if isinstance(trust_default, dict):
            trust_default = json.dumps(trust_default, separators=(',', ':'))
        fields = [
            ('arn', tr('IAM role ARN'), previous.get('Arn'), role_arn),
            ('trust', tr('IAM role trust policy file path or one-line JSON'), trust_default, trust_document),
            ('policies', tr('Managed policy ARNs, separated by commas'),
             ','.join(previous.get('_manual_attached_policies', [])), self.parse_attached_policies),
        ]
        source = [
            tr('In IAM → Roles, open the role for this workload. Copy its ARN from Summary.'),
            tr('On the same role, open Trust relationships. Copy the complete trust policy JSON. Save it to a local JSON file and enter its path, or paste the JSON as a single line.'),
            self.attached_policy_source(),
        ]
        checks.extend([
            tr('Deployment preparation compares the full trust policy with the role before attaching any policies.'),
            self.attached_policy_check(),
        ])
        if existing_console:
            source.insert(0, tr('Ask the operator of the existing AutoMQ Console to confirm its runtime IAM role ARN.'))
        else:
            if not on_eks:
                fields.append(('profile', tr('EC2 instance profile ARN'), state.get(key + '_profile', {}).get('Arn'),
                               lambda raw: iam_arn(raw, 'instance-profile')))
                source.append(tr('In the role’s Summary, copy Instance profile ARN. If it is missing, ask your IAM administrator which instance profile contains this role.'))
                checks.append(tr('EC2 needs an instance profile to load the role.'))

        def commands(values):
            name = values['arn'].rsplit('/', 1)[-1]
            trust_conditions = tr('The JSON must match the trust policy you entered.')
            if 'profile' in values:
                trust_conditions += ' ' + tr('Find a Statement with Effect Allow, Principal.Service containing ec2.amazonaws.com, and Action containing sts:AssumeRole.')
            elif on_eks and not existing_console:
                if method == 'pod':
                    trust_conditions += ' ' + tr('Check that an Allow statement grants sts:AssumeRole and sts:TagSession to pods.eks.amazonaws.com. Any namespace and service account conditions must allow {0}/{1}.',
                                                 namespace, service_account)
                else:
                    trust_conditions += ' ' + tr('Check that an Allow statement grants sts:AssumeRoleWithWebIdentity to this cluster’s OIDC provider. The aud and sub conditions must allow sts.amazonaws.com and system:serviceaccount:{0}:{1}.',
                                                 namespace, service_account)
            result = [
                VerificationCommand(
                    aws_command(region, 'iam', 'get-role', '--role-name', name,
                                '--query', 'Role.AssumeRolePolicyDocument', '--output', 'json'),
                    trust_conditions,
                ),
                self.attached_policies_command(name),
            ]
            if 'profile' in values:
                expected = (tr('The first ARN in the list must match {0}.', values['profile']) if is_kafka
                            else tr('The list must include {0}.', values['profile']))
                result.append(VerificationCommand(
                    aws_command(region, 'iam', 'list-instance-profiles-for-role', '--role-name', name,
                                '--query', 'InstanceProfiles[].Arn', '--output', 'json'),
                    expected + ' ' + tr('If the list is empty, choose another role or ask the IAM administrator to add this role to an instance profile.'),
                ))
            return result

        values = self.manual_fields(label, fields, checks, commands, source=source)
        arn = values['arn']
        state[key] = {'RoleName': arn.rsplit('/', 1)[-1], 'Arn': arn, 'AssumeRolePolicyDocument': values['trust'],
                      '_manual_attached_policies': values['policies']}
        if 'profile' in values:
            profile = values['profile']
            state[key + '_profile'] = {'Arn': profile, 'InstanceProfileName': profile.rsplit('/', 1)[-1]}
        if on_eks and not existing_console:
            state.setdefault('workload_bindings', {})[purpose] = (cluster, namespace, service_account, method)

    def discover_identity(self, key, purpose):
        is_kafka = key == 'cluster_role'
        kafka_on_eks = self.state.get('deploy_type') == 'K8S'
        console_on_eks = self.state.get('console_mode') == 'new' and self.state.get('console_deploy') == 'K8S'
        if not (kafka_on_eks if is_kafka else console_on_eks):
            super().identity(key, purpose, allow_create=False)
            if kafka_on_eks and self.state['cluster_role']['Arn'] == self.state['console_role']['Arn']:
                raise SetupError(tr('Kafka and Console need different IAM roles. Select a dedicated Console role before granting EKS access.'))
            return
        from eks import trust, workload_role_name, workload_trust_matches

        cluster = self.state['eks' if is_kafka else 'console_eks']
        namespace = self.state['namespace'] if is_kafka else self.state.get('console_namespace', 'automq-console')
        service_account = self.state['service_account'] if is_kafka else 'automq-console'
        method = self.state['cluster_binding' if is_kafka else 'console_binding']
        expected = trust(self.state, cluster, namespace, service_account, method)
        name = workload_role_name(self.state, purpose)
        component = 'Kafka' if is_kafka else 'AutoMQ Console'
        identity_method = 'EKS Pod Identity' if method == 'pod' else 'IRSA'
        kafka_role = None if is_kafka else self.state['cluster_role']['Arn']
        new_role = {'RoleName': name, 'Arn': f'arn:aws:iam::{self.state["account"]}:role/{name}',
                    'AssumeRolePolicyDocument': expected, 'create_on_prepare': True}
        self.ui.explain(tr('{0} Pods use the IAM role through {1}/{2} and {3}. Select a compatible role or include a new one in deployment preparation.',
                           component, namespace, service_account, identity_method))

        def choices():
            try:
                roles = read_aws_list(self.aws, 'iam', 'list-roles', 'Roles', required={'RoleName': str, 'Arn': str})
            except AWSReadError as error:
                if self.state.get('resource_strategy') == 'reuse' or not (error.code or '').startswith(('AccessDenied', 'Unauthorized')):
                    raise
                self.ui.explain(tr('The current AWS identity cannot list IAM roles. Add a dedicated role to deployment preparation for an administrator to create.'))
                roles = None
            candidates = []

            def reason(role):
                if role['Arn'] == kafka_role:
                    return tr('Already used by Kafka')
                if workload_trust_matches(role, expected) is False:
                    return tr('Workload trust does not match')
            filtered = [] if roles is None else inventory(
                self.ui, roles, reason, unknown=lambda r: workload_trust_matches(r, expected) is None)
            for role in filtered:
                compatible = workload_trust_matches(role, expected)
                label = tr('Matches the selected trust method') if compatible else tr('Trust must be verified after selection')
                candidates.append((f'{role["RoleName"]} | {role["Arn"]} · {label}', role))
            if (self.state.get('resource_strategy') != 'reuse' and
                    all(role['RoleName'] != name for role in (roles or [])) and new_role['Arn'] != kafka_role):
                candidates.insert(0, (tr('Ask an administrator to prepare {0} before deployment', name)
                                      if vars(self).get('delivery') else tr('Create {0} during deployment preparation', name), new_role))
            return candidates

        _, selected = self.ui.choose(tr('IAM Role'), choices, lambda option: option[0],
                                     lambda option: option[1]['RoleName'],
                                     require_selection=bool(self.state.get('resource_strategy')),
                                     primary=lambda option: option[1].get('create_on_prepare') is True)
        role = selected
        if not role.get('create_on_prepare'):
            role = self.aws.read('iam', 'get-role', '--role-name', selected['RoleName'])['Role']
        if role['Arn'] == kafka_role:
            raise SetupError(tr('Kafka and Console need different IAM roles. Select a dedicated Console role before granting EKS access.'))
        trust_matches = workload_trust_matches(role, expected)
        if trust_matches is None:
            raise SetupError(tr('The trust policy for IAM role {0} could not be verified. Ask the IAM administrator to check {1} trust for {2}/{3}, or select a dedicated role in deployment preparation.',
                                role['RoleName'], identity_method, namespace, service_account))
        if not trust_matches:
            raise SetupError(tr('IAM role {0} does not grant {1} trust for {2}/{3}. Choose a role that trusts this workload or select a dedicated role in deployment preparation.',
                                role['RoleName'], identity_method, namespace, service_account))
        self.state[key] = role
        self.state.setdefault('workload_bindings', {})[purpose] = (cluster, namespace, service_account, method)

    def review(self):
        from core import export, export_preparation, identity_prerequisite_notes, new_api_credentials, request_body
        from console import generate_console
        from eks_console import generate_eks_console

        catalog = self.instance_catalog()
        selected = [item for item in catalog if item['type'] == self.state['instance_type']]
        if selected and not self.instance_types_for_wal(selected):
            raise SetupError(
                tr('The saved Kafka instance type {0} cannot be used with {1}.',
                   self.state['instance_type'], self.selected_wal_label()),
                recovery=(self.instance_catalog_hint(catalog),
                          tr('Go back to the Kafka instance type or EKS compute step and choose compatible resources.')),
            )
        if self.state.get('resource_strategy'):
            resources_plan.set_feature_defaults(self.state)
        body=request_body(self.state)
        safe=json.loads(json.dumps(body))
        security=safe['features']['security']
        for key in ['certificateChain','privateKey','certificateAuthority']:
            if key in security: security[key]=tr('provided (hidden)')
        prometheus=safe['features'].get('metricsExporter',{}).get('prometheus',{})
        for key in ['username','password','token']:
            if key in prometheus: prometheus[key]=tr('provided (hidden)')
        endpoint = prometheus.get('endPoint', '')
        if endpoint and (self.state.get('resource_strategy') or '?' in endpoint or '#' in endpoint):
            prometheus['endPoint'] = tr('provided (hidden)')
        for item in safe['features'].get('instanceConfigs', []):
            item['value'] = tr('provided (hidden)')
        spec = body['spec']
        delivery = bool(vars(self).get('delivery'))

        def line(message):
            self.ui.explain(('• ' if delivery else '') + message)

        self.ui.section(tr('Deployment summary'))
        ingress = self.state.get('service_access', {}).get('route53Ingress')
        if ingress:
            from native_endpoint_rule import consent
            self.ui.section(tr('Planned change to an existing security group'))
            self.ui.explain(consent(ingress))
            line(tr('Source · New Console security group {0}', self.state['console_security_group']['GroupName']))
            self.ui.explain(tr('Saving or exporting does not authorize this change. To avoid it, use an allowed subnet or ask the owner to update access and recheck.'))
        self.ui.explain(tr('Kafka cluster: {0} · AutoMQ {1}', body['name'], body['version']))
        from model import CONSOLE_DATA_PLANE_VERSIONS, console_image_tag

        image_tag = console_image_tag(self.state['home'])
        if image_tag not in CONSOLE_DATA_PLANE_VERSIONS and delivery:
            line(tr('Version check · Confirm that your Console supports the fallback version {0}.', body['version']))
        elif image_tag not in CONSOLE_DATA_PLANE_VERSIONS:
            line(tr('The wizard has no version match for this Console image. The plan uses AutoMQ {0}, the legacy default. Check that your Console supports this version before deploying.', body['version']))
        if delivery:
            line(tr('AWS account · {0} ({1})', spec['scope'], spec['region']))
            line('VPC · ' + spec['vpc'])
        else:
            line(tr('AWS account: {0} · Region: {1} · VPC: {2}', spec['scope'], spec['region'], spec['vpc']))
        zones = ', '.join(network['zone'] for network in spec['networks'])
        line(tr('Kafka nodes: {0} × {1} · Availability zones: {2}',
                           spec['reservedNodeCount'], self.state['instance_type'], zones))
        if self.state.get('sizing_mode') == 'plan':
            line(tr('Peak Kafka traffic (MiB/s) · Write: {0} · Read: {1} · Concurrent replay: {2}',
                               self.state['peak'], self.state['read_peak'], self.state['replay_peak']))
            line(tr('The estimate targets {0}% of the modeled network and write capacity. Verify partition load, latency and capacity during failures separately.',
                               int(TARGET_UTILIZATION * 100)))
        elif not delivery and self.state.get('sizing_mode') == 'quick':
            line(tr('Quick start uses three Kafka nodes for evaluation.'))
        if delivery and not self.state.get('resource_strategy'):
            self.ui.section(tr('Storage and access'))
            if spec.get('dnsZoneName'):
                line(tr('Dedicated private zone · {0} · Route 53 charges apply', spec['dnsZoneName']))
        if self.state.get('resource_strategy'):
            for heading, lines in resources_plan.summary(self.state):
                self.ui.section(heading)
                for value in lines:
                    line(value)
            self.ui.section(tr('Storage and access'))
        elif self.state.get('terraform_data_bucket'):
            line(tr('S3 · Create a dedicated data bucket') if delivery else
                 tr('New Kafka data bucket · {0} (retained after uninstall)', self.state['data_bucket']))
        elif delivery and self.state.get('data_bucket'):
            line(tr('Existing S3 bucket · {0}', self.state['data_bucket']))
        fs = spec.get('fileSystemForFsWal')
        if fs:
            name = 'Amazon EFS' if fs['fileSystemType'] == 'EFS_PROVISIONED' else 'FSx for NetApp ONTAP'
            line(tr('WAL storage · {0} × {1} · {2} MiB/s per file system',
                               fs['fileSystemCount'], name, fs['throughputMiBpsPerFileSystem']))
        else:
            line(tr('WAL storage · {0}', {'S3WAL': 'S3 WAL', 'EBSWAL': 'EBS WAL'}[body['features']['walMode']]))
        if spec['deployType'] == 'K8S':
            line(tr('EKS cluster for Kafka: {0}', spec['kubernetesClusterId']))
        elif not delivery:
            line(tr('Kafka runs on EC2'))
        if delivery:
            from model import listeners
            line(tr('Kafka listeners · {0}', ' / '.join('mTLS (SSL)' if item['protocol'] == 'SSL' else item['protocol'] for item in
                    listeners(self.state['transport'], self.state['auth']))))
        if self.state['console_mode'] == 'existing':
            line(tr('Use the existing AutoMQ Console'))
        elif self.state['console_deploy'] == 'K8S':
            line(tr('Install AutoMQ Console on EKS: {0}', self.state['console_eks']['name']))
        else:
            line(tr('Install AutoMQ Console on EC2 in subnet {0}', self.state['console_subnet']['SubnetId']))
        if delivery and self.state.get('console_mode') == 'new' and not self.state.get('console_efs'):
            line(tr('Console · EBS 20 GiB · retained and billed after uninstall'))
        if not delivery and (storage := self.state.get('console_efs')):
            line(tr('Console data storage · {0}',
                               storage.get('fileSystemId') or tr('Create a dedicated Regional EFS file system')))
        from console_access import access_label
        access = self.state.get('console_web_access')
        if delivery and self.state.get('console_deploy') == 'IAAS' and self.state['console_mode'] == 'new' and (access or {}).get('mode', 'private') == 'private':
            line(tr('Private access · The administrator needs SSH on port 22 and Console access on port 8080.'))
        elif access:
            line(tr('Console Web UI access · {0}', access.get('origin') or access_label(access['mode'])))
            if access['mode'] == 'ingress':
                line(tr('Helm will create an internal HTTPS ALB in {0}. The listener allows {1}. AWS charges for the load balancer.', ', '.join(access['subnets']), access['sources']))
        self.ui.section(tr('Permissions and cluster creation'))
        if delivery:
            roles = {}
            for key, label in [('cluster_role', 'Kafka'), ('console_role', 'Console')]:
                role = self.state[key]
                roles[label] = role['Arn']
                if self.state.get('resource_strategy'):
                    continue
                if role.get('terraform_managed'):
                    line(label + ' · ' + tr('Create a role and instance profile'))
                else:
                    line(tr('{0} · {1} ({2})', label, tr('Use the approved role'), role['Arn'].split('/')[-1]))
            group = self.state.get('console_security_group', {})
            if group.get('CreateAtInstall'):
                line(tr('Console · Allow TCP {0} from {1}',
                        '22' if group.get('PublicSSH') and not group.get('PublicHTTP') else '22, 8080', group['SourceCidr']))
                if group.get('PublicHTTP'):
                    from console_access import web_warning
                    line(web_warning())
            rules = {}
            for purpose in self.state.get('terraform_groups', {}):
                from native_deployment_review import grouped_ports
                from resources import sg_rules
                label = tr('Cluster security group') if purpose == 'cluster-sg' else tr('WAL file system security group')
                rules[purpose] = sg_rules(self.state, purpose == 'fs-sg')
                grouped = grouped_ports(dict(protocol='tcp', from_port=port, to_port=port, cidr_blocks=[cidr])
                                        for port, cidr, _ in rules[purpose])
                for protocol, cidr, ports in grouped:
                    line(tr('{0} · {1} → {2} {3}', label, cidr, protocol, ports))
            if self.state.get('console_key_pair', {}).get('CreateAtInstall'):
                line(tr('At deployment the operator keeps the private key in ~/.automq-console-keys/. Terraform imports only the public key after approval.')
                     if self.state.get('resource_strategy') else tr('SSH key · Generate locally at deployment and import only the public key'))
            if self.state.get('resource_strategy'):
                if group.get('CreateAtInstall'):
                    line(tr('The security group uses the default AWS outbound rule, which allows all outbound traffic.'))
                if any(self.state[key].get('terraform_managed') for key in ('cluster_role', 'console_role')):
                    line(tr('EC2 instance profiles use separate roles for Kafka data access and Console resource management. Review IAM changes before applying.'))
                if self.state['zone'].get('terraform_owner'):
                    line(tr('Route 53 charges apply. Check for duplicate or overlapping private zones before deployment.'))
                line(tr('Console and brokers still need network access to the Route 53 API. A private zone does not provide this connection.'))
            self.ui.section(tr('Before saving'))
            line(tr('Deployment incurs compute, disk and S3 charges. Uninstall retains the data bucket.'))
            line(tr('Protect the export, plans and state. They may contain credentials and private keys.'))
            if self.state['console_mode'] == 'new' and self.state['console_deploy'] == 'IAAS':
                from certificates import using_test_tls
                if 'privateKey' in security and not using_test_tls(self.state):
                    line(tr('Saving copies your server private key to secrets/kafka/server.key in the local output directory. Only your user can read or write this copy. Go back to cancel.'))
                    line(tr("To transfer the key, get the key owner's approval and explicitly add --with-server-key when packing."))
                else:
                    line(tr('The private handoff includes Console settings and any selected server TLS files. Only share it with the authorized operator.'))
            details = dict(kafka=safe, roles=roles, consoleGroup={k: group[k] for k in
                           ('GroupId', 'GroupName', 'SourceCidr', 'PublicSSH', 'PublicHTTP') if k in group},
                           consoleKey=self.state.get('console_key_pair', {}).get('KeyName'))
            details['securityGroups'] = rules
            controls = {'edit_label': tr('Customize resources')} if self.state.get('resource_strategy') else {}
            result = self.ui.confirm(tr('Save the Terraform files locally? This creates no cloud resources.'),
                                     details=lambda: self.ui.show(json.dumps(details, indent=2)), **controls)
            if result == 'edit':
                resources_plan.edit(self)
                raise RetryNode()
            self.software_exit = self.delivery(self, body['version'])
            return
        self.ui.explain(tr('Kafka IAM role: {0}', self.state['cluster_role']['Arn']))
        self.ui.explain(tr('Console IAM role: {0}', self.state['console_role']['Arn']))
        self.ui.explain(tr('The preparation script configures the Kafka role to access the data bucket and the selected AWS services, and the Console role to manage this deployment.'))
        for role in (self.state['cluster_role'], self.state['console_role']):
            if role.get('create_on_prepare'):
                self.ui.explain(tr('If IAM role {0} is missing, the preparation script creates it with the selected workload trust.', role['RoleName']))
        for key in ('cluster_role', 'console_role'):
            if self.state[key].get('create_on_prepare') and key + '_profile' in self.state:
                self.ui.explain(tr('Deployment preparation will ensure EC2 instance profile {0} contains this role.',
                                   self.state[key + '_profile']['InstanceProfileName']))
        bindings = self.state.get('workload_bindings', {})
        for purpose, (cluster, namespace, service_account, method) in bindings.items():
            target = f'{cluster["name"]} · {namespace}/{service_account}'
            role = self.state[purpose.replace('-', '_')]
            self.ui.explain(tr('{0} → {1} → {2}', target, 'EKS Pod Identity' if method == 'pod' else 'IRSA',
                               role['RoleName']))
        for note in identity_prerequisite_notes({binding[3] for binding in bindings.values()}):
            self.ui.explain(note)
        if spec['deployType'] == 'K8S':
            self.ui.explain(tr('The preparation script grants {0} cluster-wide Kubernetes administration on {1} so Console can deploy and manage Kafka.',
                               self.state['console_role']['Arn'], self.state['eks']['name']))
        self.ui.confirm(
            tr('Save the deployment files? You can give them to an administrator or continue from the output folder on a machine with deployment permissions.')
            if self.state.get('configuration_mode') == 'manual' else
            tr('Generate the Kafka files and the deployment-preparation folder? This saves your plan. Preparing resources on this machine requires a separate confirmation. You can also hand the files to an administrator.'),
            details=lambda: self.ui.show(json.dumps(safe, indent=2)))
        from native_terraform_foundation import present as native_preparation_present, reviewed_foundation
        if native_preparation_present(self.directory):
            try:
                reviewed_foundation(self.directory, self.state)
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise SetupError(tr('The native preparation does not match the selected resources. Keep the original folder and resolve the native preparation before deployment.')) from error
        if self.state['console_mode']=='new':
            self.state['api_credentials']=new_api_credentials()
            console_directory = section_directory(self.directory, 'console')
            if self.state['console_deploy']=='K8S': generate_eks_console(console_directory,self.state)
            else:
                snapshot=dict(self.state);snapshot['subnet']=self.state['console_subnet']
                generate_console(console_directory,snapshot)
        export(self.directory, self.state)
        export_preparation(self.directory, self.state)
        from deployment_files import export_aws_cli, export_terraform, write_deployment_files
        from final_deployment import resume_command

        export_terraform(self.directory)
        export_aws_cli(self.directory)
        from native_terraform_handoff import save_review_handoff
        save_review_handoff(self.ui, self.directory, self.state, kafka_version=body["version"])
        if self.state.get('manual_confirmations'):
            from manual_verification import export_manual_verification
            checklist, script = export_manual_verification(self.directory, self.state)
            self.ui.explain(tr('Manual verification checklist: {0}', checklist))
            self.ui.explain(tr('Read-only AWS and Kubernetes verification script: {0}', script))
        index = write_deployment_files(self.directory, resume=resume_command(self.directory))
        self.configuration_exported()
        self.ui.show(tr('Deployment files saved to {0}', bundle_root(self.directory)))
        if self.state.get('configuration_mode') != 'manual':
            self.ui.show(tr('Deployment file guide: {0}', index))
        if bindings:
            from eks import SERVICE_ACCOUNT_YAML

            for purpose in bindings:
                self.ui.show(tr('Service account configuration: {0}',
                                 self.directory / 'deployment-preparation' / purpose / SERVICE_ACCOUNT_YAML))
        iam_guide = bundle_root(self.directory) / 'iam' / 'README.md'
        if iam_guide.is_file():
            self.ui.show(tr('IAM review by deployment phase: {0}', iam_guide))
        if native_preparation_present(self.directory):
            self.ui.explain(tr('Use the full Terraform bundle to deploy and remove these resources. The older deployment and cleanup commands do not manage them.'))
            return
        if self.state.get('configuration_mode') == 'manual':
            show_deployment_handoff(
                self.ui, guide=index,
                guidance=tr('To continue on a machine that has deployment access, copy this output folder and run the wizard with --deploy-from pointing to that folder. Verify the AutoMQ Cloud subscription or trial before deploying.'),
                resume=resume_command(self.directory))
            return
        from final_deployment import finish_deployment
        finish_deployment(self.ui, self.directory)
