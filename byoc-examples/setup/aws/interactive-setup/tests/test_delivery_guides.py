"""Follow the Markdown links and command paths from a fresh, offline export."""
import json
from pathlib import Path
import re
import shlex
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from i18n import catalog
from native_terraform_delivery import load
from setup import main
from test_native_delivery import journey, ManualJourneyUI


def export(path, platform, mode, language):
    ui = ManualJourneyUI(platform, mode)
    if (platform, mode) == ('K8S', 'new'):
        ui.home_tags = ['8.4.19-aws']
        ui.selections['How will you open Console?'] = 'local'

    def run(argv):
        # Translate questions back to the English keys of the offline answers.
        lookup = {v.replace('{0}', '1'): k.replace('{0}', '1') for k, v in catalog(language).items()}
        for method in ('choose', 'prompt', 'multi'):
            answer = getattr(ui, method)
            setattr(ui, method, lambda title, *a, fn=answer, **kw: fn(lookup.get(title, title), *a, **kw))
        return main([*argv, '--lang', language])

    with patch('test_native_delivery.main', run):
        return journey(path, platform, mode, ui)


class Guides(unittest.TestCase):
    def test_dependency_order_is_independent_of_map_order_and_legacy_directories(self):
        from native_stages import removal_order, sequence
        info = dict(stages=[dict(name='console'), dict(name='kafka')], private_zone=True,
                    retained_data_bucket=True, storage_roots={'mounts': {}, 'storage': {}},
                    eks_roots={'accounts': {}, 'workload-iam': {}, 'buckets': {}, 'oidc': {}},
                    terraform_groups={'fs-sg': {}})
        self.assertEqual(sequence(info), ['data', 'dns', 'storage', 'mounts', 'oidc', 'buckets',
                                          'workload-iam', 'accounts', 'fs-sg', 'console', 'kafka'])
        self.assertEqual(removal_order(sequence(info)),
                         ['kafka', 'console', 'fs-sg', 'accounts', 'workload-iam', 'mounts', 'dns'])
        ec2 = dict(stages=info['stages'], runtime_iam={'names': {'cluster': 'role'}},
                   terraform_groups={'fs-sg': {}, 'cluster-sg': {}})
        self.assertEqual(removal_order(sequence(ec2, managed_secret=True)),
                         ['kafka', 'console', 'runtime-iam', 'fs-sg', 'cluster-sg', 'runtime-secret'])
        self.assertEqual(sequence(dict(ec2, console_init_sha256='a' * 64))[-3:],
                         ['console', 'console-init', 'kafka'])
        with self.assertRaises(ValueError):
            sequence(dict(ec2, terraform_groups={'not-owned': {}}))

    def test_five_routes_in_both_languages(self):
        routes = [('K8S', 'new'), ('K8S', 'existing'), ('K8S', 'software'),
                  ('IAAS', 'new'), ('IAAS', 'existing')]
        for lang in ('en', 'zh-CN'):
            for platform, mode in routes:
                with self.subTest(lang=lang, platform=platform, mode=mode), TemporaryDirectory() as tmp:
                    source = Path(tmp).resolve() / 'export'
                    result, messages = export(source, platform, mode, lang)
                    self.assertEqual(result, 0, messages[-300:])
                    folder = source.rename(source.with_name('new operator'))
                    tf = folder / 'terraform'
                    info = load(tf)
                    self.assertEqual(info['mode'], {'new': 'new_console', 'existing': 'existing_console',
                                                    'software': 'direct_eks'}[mode])
                    self.check_links(folder)
                    self.check_commands(tf, lang, mode, platform)
                    if mode != 'new':
                        # Earlier non-portable exports had no navigation page.
                        (folder / 'README.md').unlink()
                        self.assertEqual(load(tf), info)

    def test_eks_pod_route_and_all_listeners(self):
        from test_verification_eks import fixture
        tf, info = fixture(self)
        self.check_links(tf.parent)
        guide = (tf / 'verification/README.md').read_text()
        self.assertIn('broker Pods', guide)
        self.assertIn('--verification-client auto', (tf / 'OPTIONAL.md').read_text())
        target = json.loads(re.search(r'~~~json\n(.*?)\n~~~', guide, re.S)[1])
        self.assertEqual(set(target['endpoints']), {'PLAINTEXT', 'SASL_PLAINTEXT', 'SASL_SSL', 'SSL'})
        self.assertNotIn('setup.py', guide)
        self.assertIn('cleanup=incomplete', guide)
        self.assertIn(f" {info['eks_forward']['port']}:8080", (tf / 'README.md').read_text())

    def test_fixed_eks_https_has_no_forwarding(self):
        ui = ManualJourneyUI('K8S', 'new')
        ui.selections['How will you open Console?'] = 'url'
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve() / 'export'
            result, messages = journey(folder, 'K8S', 'new', ui)
            self.assertEqual(result, 0, messages[-300:])
            tf = folder / 'terraform'
            self.assertTrue(load(tf)['console_origin'].startswith('https://'))
            text = (tf / 'README.md').read_text()
            self.assertIn('console_origin', text)
            self.assertIn('/auth/login', text)
            self.assertNotIn('18079:8080', text)

    def test_ec2_browser_and_api_are_distinct(self):
        from test_verification_local import export_tls
        for web in (True, False):
            with self.subTest(web=web), TemporaryDirectory() as tmp:
                tf = export_tls(Path(tmp).resolve() / 'out', web=web)
                self.check_links(tf.parent)
                guide = (tf / 'README.md').read_text()
                self.assertEqual('http://<public_ip>:8080/auth/login' in guide, web)
                self.assertEqual('http://127.0.0.1:18080/auth/login' in guide, not web)
                self.assertIn('StrictHostKeyChecking=yes', guide)
                from test_operator_delivery import operator
                tools = operator(tf.parent)
                inventory = tools.checked_files()
                self.assertIn('terraform/OPTIONAL.md', inventory['files'])
                packed = tf.parent.with_name('admin')
                tools.pack(packed, inventory, False, False)
                self.check_links(packed)
                self.assertFalse((packed / 'state').exists())
                self.assertFalse((packed / 'secrets/verification/SSL.json').exists())

    def check_links(self, folder):
        paths = ['README.md', 'terraform/README.md', 'terraform/OPTIONAL.md',
                 'terraform/verification/README.md']
        if (folder / 'OPTIONAL.md').exists():
            paths.append('OPTIONAL.md')
        for name in paths:
            path = folder / name
            text = path.read_text()
            self.assertNotRegex(text, r'/Users/|fixture-only|fixture-password|BEGIN .*PRIVATE KEY')
            for target in re.findall(r'\]\(([^)]+\.md(?:#[\w-]+)?)\)', text):
                doc, _, anchor = target.partition('#')
                linked = (path.parent / doc).resolve()
                self.assertTrue(linked.is_relative_to(folder) and linked.is_file(), (name, target))
                if anchor:
                    self.assertIn(f'id="{anchor}"', linked.read_text())
            for block in re.findall(r'(?:~~~|```)sh\n(.*?)\n(?:~~~|```)', text, re.S):
                subprocess.run(['/bin/sh', '-n'], input=block, text=True, check=True)

    def check_commands(self, tf, lang, mode, platform):
        home = (tf.parent / 'README.md').read_text()
        native = (tf / 'README.md').read_text()
        optional = (tf / 'OPTIONAL.md').read_text()
        checks = (tf / 'verification/README.md').read_text()
        self.assertIn('](terraform/OPTIONAL.md)', home)
        self.assertIn('](OPTIONAL.md)', native)
        # Compare the actual instructions against the moved roots, not a copy of the generator.
        roots = {p.parent.name for p in tf.glob('*/main.tf.json')}
        destroy = re.findall(r'terraform -chdir=terraform/([a-z-]+) plan -destroy', native)
        self.assertCountEqual(destroy, roots - {'data', 'storage', 'oidc', 'buckets'})
        self.assertEqual(destroy[0], 'kafka')
        if 'console-init' in roots:
            self.assertEqual(destroy[1:3], ['console-init', 'console'])
        self.assertNotRegex(native, r'setup\.py|prepare\.py|--verify-from')
        self.assertIn('](verification/README.md)', native)
        self.assertIn('](../OPTIONAL.md#verification)', checks)
        self.assertNotRegex(checks, r'setup\.py|--verify-from|--verification-action')
        self.assertNotIn('--verification-client', checks)
        self.assertIn('terraform/verification-runs/<RUN_ID>/report.json', checks)
        self.assertIn('verification_client.py', checks)
        self.assertIn('automq-diagnostics.jsonl', optional)
        commands = [shlex.split(line) for line in optional.splitlines() if line.startswith('python3 ')]
        args = [argv[4:] for argv in commands]
        self.assertIn(['--terraform-native-status', '$OUTPUT/terraform'], args)
        for argv in commands:
            self.assertEqual(argv[:4], ['python3', '$WIZARD/setup.py', '--lang', lang])
        for action in ('status', 'cleanup', 'retry'):
            self.assertIn(['--verify-from', '$OUTPUT', '--verification-action', action, '--run-id', '$RUN_ID'], args)
        self.assertIn(['--deploy-from', '$OUTPUT', '--preview'], args)
        self.assertIn(['--deploy-from', '$OUTPUT'], args)
        self.assertIn('](terraform/OPTIONAL.md#uninstall)', home)
        self.assertIn('](terraform/README.md#removal)', home)
        uninstall = optional.split('OUTPUT="$(pwd -P)"')[0]
        self.assertEqual(optional.count('--cleanup-from'), 1)
        self.assertIn(f'\n../.venv/bin/python ../setup.py --lang {lang} --cleanup-from .\n', uninstall)
        self.assertIn('`--preview`', uninstall)
        self.assertNotRegex(uninstall, r'\$WIZARD|\$OUTPUT')
        self.assertIn(['--check-ready-from', '$OUTPUT'], args)
        self.assertEqual(['--open-console-from', '$OUTPUT'] in args, mode == 'new')
        self.assertEqual('#console-access' in home, mode != 'software')
        outputs = json.loads((tf / 'kafka/main.tf.json').read_text())['output']
        for key in (['release_status'] if mode == 'software' else ['instance_id', 'endpoints']):
            self.assertIn(key, outputs)
            self.assertRegex(native, 'terraform -chdir=terraform/kafka output -(raw|json) ' + key)
        if mode == 'software':
            self.assertIn('.svc:9092', native)
            self.assertNotIn('output -json endpoints', native)
        if mode == 'new' and platform == 'K8S':
            self.assertIn('如何访问 Console' if lang == 'zh-CN' else 'Open Console', native)
            self.assertIn('port-forward --address 127.0.0.1 pod/automq-console-0 18079:8080', native)
            self.assertIn('http://127.0.0.1:18079/auth/login', native)
            self.assertIn('stringData.password', native)
        else:
            self.assertNotIn('18079:8080', native)
