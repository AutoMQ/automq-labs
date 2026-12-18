"""One in-memory decision over the remaining owned roots of one wizard run."""
from copy import deepcopy
from hashlib import sha256
import json

from i18n import tr
from native_stages import removal_order
from native_terraform_lifecycle import (CONTROL, NativeError, _addresses, _digest, _json,
                                        _lock_hash, _match_record, _package, _read_journal, _state_hash)


def require(ok):
    if not ok:
        raise NativeError('Uninstall scope changed. Stop and review the remaining resources in the original folder.')


def fingerprint(plan):
    return sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).digest()


class RemovalReview:
    """Pre-plan without advancing dependent journals. Never persist authorization."""

    def __init__(self, root, info, inputs, stages, preview):
        from native_console_init import INPUT
        from native_terraform_bundle import _status
        self.root, self.info, self.preview = root, deepcopy(info), preview
        self.inputs = dict(inputs)
        self.inputs['console-init'] = root.parent / 'state/records' / INPUT
        self.inputs['runtime-iam'] = root.parent / 'state/records/runtime-iam.inputs.json'
        order = removal_order(stages)
        require(len(order) == len(stages) == len(set(order)))
        self.failed_state = None
        self.original = {}
        self.absent = {}
        for name in order:
            child = root / name
            status = _status(child)
            if status in ('new', 'destroyed') or (status == 'planned_create' and
                                                  name in (*info.get('terraform_groups', {}), *info.get('eks_roots', {}), 'runtime-iam')):
                self.absent[name] = status
                continue
            record = _read_journal(child / CONTROL)
            if name == 'console-init' and status == 'delivery_failed':
                require(not self.original and self.absent.get('kafka') == 'new')
                self.failed_state = _state_hash(child)
                require(self.failed_state and record and record['stage'] == 'uncertain')
            else:
                require(status in ('installed', 'planned_destroy') and record and record['stage'] == status)
            self.original[name] = record
        self.clients = {}
        self.pending = list(self.original)
        self.plans = {}
        self.collecting = None
        self.confirmed = False
        self.plan_stage = None
        self.zone_id, self.records = None, {}
        if 'dns' in self.pending:
            from native_dns_cleanup import inspect_records
            self.zone_id, self.records, self.snapshot = inspect_records(
                root, info, vacant='kafka' not in self.pending, active='kafka' in self.pending)

    def label(self, name):
        info = self.info
        if name == 'kafka':
            if info['mode'] == 'direct_eks':
                return tr('Kafka Helm release · {0}', info['workload'])
            return tr('Kafka cluster {0}', info['name'])
        if name == 'console-init':
            if self.failed_state:
                return tr('Failed Console delivery receipt (local only). Keep the failure record. No installation retry.')
            return tr('Console initialization receipt (local Terraform state only)')
        if name == 'console':
            if info['platform'] == 'eks':
                label = tr('Console Helm release')
                if 'storage' not in info and (self.root.parent / 'state/console/console-chart/templates/console-storage.yaml').is_file():
                    label += ' · ' + tr('Console · EBS 20 GiB · retained and billed after uninstall')
                return label
            addresses = _addresses(self.original[name]['address'])
            parts = [tr('Console instance and system disk') if 'storage' in info else tr('Console EC2 instance and its EBS volumes')]
            ordinary = _json((self.root / name / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
            if 'aws_security_group.mount' in addresses:
                parts.append(tr('EFS mount targets and dedicated security group only'))
            if 'aws_security_group.console' in addresses:
                parts.append(tr('Security group {0}', info.get('console_group') or ordinary['group_plan']['name']))
            if 'aws_key_pair.console' in addresses:
                parts.append(tr('EC2 key pair {0}', info.get('operator_key') or ordinary['key_name']))
            if info.get('route53_ingress'):
                parts.append(tr('Only the Console TCP 443 rule on {0}', info['route53_ingress']['group']))
            return ' · '.join(parts)
        if name == 'runtime-iam':
            return tr('Dedicated IAM roles, instance profiles and policies · {0}',
                      ', '.join(info['runtime_iam']['names'].values()))
        if name in ('cluster-sg', 'fs-sg'):
            ordinary = _json((self.root / name / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
            return tr('Security group {0}', ordinary['name'])
        if name == 'console-access':
            return tr('Revoke the dedicated Console cluster administrator association and access entry.')
        if name == 'accounts':
            if info.get('console_rbac'):
                return tr('Remove dedicated service accounts, settings and Console RBAC bindings and roles. Keep namespaces, data and external grants.')
            return tr('Dedicated service accounts and Helm-managed settings. Keep namespaces and persistent data.')
        if name == 'workload-iam':
            return tr('Remove only this deployment’s EKS roles and bindings.')
        if name == 'mounts':
            return tr('EFS mount targets and dedicated security group only')
        if name == 'dns':
            return tr('Private hosted zone {0}', info['private_zone']['name'])
        if name == 'runtime-secret':
            from native_runtime_secret import bound
            return tr('Schedule dedicated secret {0} for deletion (7-day recovery)', bound(self.root, info)['name'])
        raise ValueError('Unexpected removal stage')

    def check(self):
        from native_terraform_delivery import load
        from verification import unfinished_runs
        require(load(self.root) == self.info and unfinished_runs(self.root, self.info) == self.clients)
        from native_terraform_bundle import _status
        if 'runtime-secret' in self.pending and self.pending[0] != 'runtime-secret':
            from native_runtime_secret import references
            refs = self.root.parent / 'state/records/console.inputs.json'
            require(_status(self.root / 'runtime-secret') == 'installed'
                    and _json(refs.read_bytes()) == references(self.root, self.info))
        for name, status in self.absent.items():
            require(_status(self.root / name) == status)
        for name in self.pending:
            child = self.root / name
            saved = self.original[name]
            require(_read_journal(child / CONTROL) == saved and _lock_hash(child) == saved['lock_sha256'])
            if name == 'console-init' and self.failed_state:
                from native_console_init import failed_receipt
                require(_state_hash(child) == self.failed_state)
                failed_receipt(child, saved)
            else:
                _match_record(saved, *_package(child), _state_hash(child))
            if name in self.plans:
                record, _, variables = self.plans[name]
                require(_digest(child / CONTROL / record['plan_file'], private=True) == record['plan_sha256']
                        and _digest(variables, private=True) == record['variables_sha256'])

    def collect(self, ui):
        # The first root already has a plan. Keep later roots installed until
        # their consumers have actually gone. DNS needs Kafka's records gone.
        for name in self.pending[1:]:
            if name in ('dns', 'runtime-secret'):
                continue
            require(self.plan_stage is not None)
            self.collecting = name
            try:
                ui.explain(tr('Checking removal plan · {0}', self.label(name)))
                code = self.plan_stage(ui, self.root / name, 'uninstall', self.inputs.get(name),
                                       preview=True, bundle_root=self.root, review_delivery=self)
                require(code == 0 and name in self.plans)
            finally:
                self.collecting = None

    def summary(self, ui):
        info = self.info
        lines = [tr('AWS account {0} · {1} · VPC {2}', info['account'], info['region'], info['vpc'])]
        if info.get('eks_forward') and 'kafka' in self.pending:
            from native_eks_forward import notice
            lines.append(notice(info))
        if info.get('context'):
            lines.append(tr('EKS · {0} · Namespace {1}', info['context'].split('/')[-1], info['namespace']))
        if info.get('workloads'):
            lines.append(tr('Retain namespaces, shared OIDC providers, S3 buckets and persistent data.'))
        if 'storage' in info:
            from native_storage import notice
            lines.append(notice(info))
        for token in self.clients:
            topics, grants, users = self.client_scope
            lines.extend(['', tr('First clean verification run {0} · {1} test topics, {2} topic grants, {3} temporary users.',
                                 token, len(topics), sum(count for _, count in grants), len(users)),
                          tr('If cleanup fails, keep Kafka and all deployment resources.')])
        lines.extend(['', tr('Remove in this order')])
        for index, name in enumerate(self.pending, 1):
            lines.append(f'{index}. {self.label(name)}')
            if name == 'dns' and self.records:
                lines.append(tr('   Before removing the zone, Terraform may import and delete only these {0} verified broker A records if Kafka leaves them behind.', len(self.records)))
                lines.extend('   • ' + host for host in sorted(self.records))
            if name not in self.plans:
                lines.append(tr('   Plan and verify ownership after dependent resources are gone.'))
        if 'dns' in self.pending:
            if len(self.snapshot) > len(self.records):
                lines.append(tr('Only Kafka may remove the other {0} records. Terraform will not take them over.', len(self.snapshot) - len(self.records)))
            lines.append(tr('Keep the zone and stop if other records or VPC associations remain.'))
        lines.extend(['', tr('Keep all S3 data, shared resources, local keys and deployment records.')])
        if info.get('retained_data_bucket'):
            lines.append(tr('S3 bucket {0} stays in your account and may incur charges.', info['retained_data_bucket']['name']))
        if info['mode'] == 'existing_console':
            lines.append(tr('The existing Console stays in place.'))
        if info.get('route53_ingress'):
            lines.append(tr('Keep the Route 53 endpoint and its security group.'))
        lines.extend(['', tr('Deletion is irreversible. Back up any data you need. Stop if ownership or backups are unclear.')])
        if self.plans:
            ui.section(tr('Saved removal plans · Review privately in the original Terraform folder'))
        for name, (record, _, _) in self.plans.items():
            ui.show(str(self.root / name / CONTROL / record['plan_file']))
            ui.show(tr('Saved Terraform plan SHA-256: {0}', record['plan_sha256']))
        title = tr('Review uninstall · {0}', info['name'])
        if self.preview:
            ui.section(title)
            ui.explain('\n'.join(lines))
            ui.explain(tr('Preview only. No deletion was started. Run --cleanup-from again without --preview to review and confirm.'))
            return False
        message = '\n'.join(lines)
        if getattr(ui, 'forms', None):
            # Huh redraws its dialog in place. Keep the complete resource
            # list scrollable even when the terminal is only 24 lines high.
            ui.section(title)
            ui.explain(message)
            message = tr('Remove only the resources listed above in {0} · {1}? Deletion is irreversible. S3 data stays in your account.', info['account'], info['region'])
        return ui.confirm_dialog(title, message,
                                 accept=tr('Uninstall all listed resources'), decline=tr('Keep the files and stop'))

    def authorize(self, ui):
        self.check()
        if not self.summary(ui):
            if not self.preview:
                import wizard_diagnostics
                wizard_diagnostics.pause()
                ui.explain(tr('Uninstall cancelled. No delete plan was applied.'))
            return False
        if self.zone_id and self.pending[0] != 'dns':
            from native_private_zone import verify_live
            rows = verify_live(self.info, self.zone_id, inspect_records=True)
            if sorted(json.dumps(row, sort_keys=True) for row in rows) != self.snapshot:
                from native_private_zone import ZoneConflict
                raise ZoneConflict(tr('The DNS records changed after review. No deletion started. Review the new inventory with --cleanup-from.'))
        self.check()
        if self.clients:
            from verification_flow import verify
            token, = self.clients
            require(self.inspect_client() == self.client_scope)
            require(verify(ui, self.root, self.info, self.clients[token]['config'],
                           action='cleanup', previous=token, reviewed=self.clients[token]) == 0)
            self.clients = {}
            self.check()
        self.confirmed = True
        return True

    def inspect_client(self):
        from verification import load_run
        from verification_access import session
        token, = self.clients
        log = load_run(self.root / 'verification-runs' / token, self.info)
        require(log.data == self.clients[token])
        with session(self.root, self.info, log) as access:
            return access.cleanup_scope()

    def review_with_client(self, ui, runs, preview_bundle):
        # Exit the Kafka root lock and its port-forward before opening the
        # verification session. Keep the journal installed until cleanup succeeds.
        from configuration_checkpoint import locked
        self.clients = runs
        require(self.pending[0] == 'kafka' and self.original['kafka']['stage'] == 'installed')
        self.collecting = 'kafka'
        try:
            require(preview_bundle(True) == 0 and 'kafka' in self.plans)
        finally:
            self.collecting = None
        with locked(self.root):
            self.collect(ui)
            self.check()
            self.client_scope = self.inspect_client()
            return self.authorize(ui)

    def review(self, ui, child, record, details, variables, preview):
        name = child.name
        require(child.parent == self.root and name in self.pending and record['stage'] == 'planned_destroy')
        original = self.original[name]
        failed = name == 'console-init' and self.failed_state is not None
        if failed:
            original = dict(original, state_sha256=self.failed_state)
        require(all(record[k] == original[k] for k in
                    ('address', 'package_sha256', 'state_sha256', 'lock_sha256', 'variables_sha256')))
        item = (dict(record, schema_version=1), fingerprint(details), variables)
        if original['stage'] == 'planned_destroy':
            require(original == item[0])
        if self.collecting:
            require(preview and name == self.collecting and not self.confirmed and name not in self.plans)
            self.plans[name] = item
            return False
        require(name == self.pending[0] and preview == self.preview)
        if name in self.plans:
            require(self.confirmed and self.plans[name] == item)
        else:
            require(not self.confirmed or name in ('dns', 'runtime-secret'))
            self.plans[name] = item
            if not failed:
                self.original[name] = item[0]
        if not self.confirmed:
            self.collect(ui)
            if not self.authorize(ui):
                return False
        else:
            self.check()
        ui.section(tr('[{0}/{1}] Removing {2}', len(self.original) - len(self.pending) + 1,
                      len(self.original), self.label(name)))
        return True

    def completed(self, ui, child):
        require(self.confirmed and child == self.root / self.pending[0])
        name = self.pending.pop(0)
        self.absent[name] = 'destroyed'
        ui.explain(tr('Terraform confirmed removal · {0}', self.label(name)))
        if not self.pending:
            import wizard_diagnostics
            wizard_diagnostics.mark_completed()
            ui.section(tr('Uninstall complete · {0}', self.info['name']))
            ui.explain(tr('Keep the original folder. S3 data and shared resources were retained.'))
