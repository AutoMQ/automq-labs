"""Only synthetic exports, fresh local files and simulated Terraform outputs."""
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from rich.cells import cell_len
from rich.console import Console
from display import Display
from flows import AWSWizard
from i18n import catalog
from setup import UI, main
from test_verification_local import export_tls, ManualJourneyUI
from test_verification_client import Probe


def render(folder, language='zh-CN', width=54, tty=True, no_color=False, supplied=False):
    original = AWSWizard.review
    output = StringIO()

    def localized(wizard):
        wizard.ui.show = Display(Console(file=output, width=width, force_terminal=tty, no_color=no_color))
        wizard.ui.prompt = lambda *a, **kw: 'yes'
        wizard.ui.confirm = lambda *a, **kw: UI.confirm(wizard.ui, *a, **kw)
        if supplied:
            for field in ('test_mtls', 'local_test_tls', 'test_tls_binding'):
                wizard.state.pop(field, None)
        original(wizard)

    # Keep a single language for the whole CLI journey, including the reviewed group hashes.
    lookup = {v.replace('{0}', '1'): k.replace('{0}', '1') for k, v in catalog(language).items()}

    def translated(ui, title, *args, **kwargs):
        return prompt(ui, lookup.get(title, title), *args, **kwargs)

    prompt, choose = ManualJourneyUI.prompt, ManualJourneyUI.choose

    def select(ui, title, *args, **kwargs):
        return choose(ui, lookup.get(title, title), *args, **kwargs)

    multi = ManualJourneyUI.multi

    def multiple(ui, title, *args, **kwargs):
        return {'Kafka transport': '2', 'Kafka authentication': '1,2'}.get(
            lookup.get(title, title), multi(ui, title, *args, **kwargs))

    with patch.object(AWSWizard, 'review', localized), patch.object(ManualJourneyUI, 'prompt', translated), \
            patch.object(ManualJourneyUI, 'choose', select), patch.object(ManualJourneyUI, 'multi', multiple), \
            patch('test_native_delivery.main', lambda args: main([*args, '--lang', language])):
        export_tls(folder, public=False)
    return output.getvalue()


def operator(folder):
    spec = importlib.util.spec_from_file_location('portable', folder / 'prepare.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Portable(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.original = self.base / 'original'
        self.moved = self.base / 'new administrator'
        self.env = dict(PATH=str(self.base) + ':/bin:/usr/bin', HOME=str(self.base))

    def cli(self, folder, *args, failure=False):
        result = subprocess.run([sys.executable, '-IB', 'prepare.py', *args], cwd=folder, env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(bool(result.returncode), failure, args)
        self.assertNotRegex(result.stderr + result.stdout, 'PRIVATE KEY|fixture-|PASSWORD=|Traceback')
        return result.stdout

    def test_transfer_and_connect_all_five_stages(self):
        export_tls(self.original, public=False)
        self.cli(self.original, 'pack', '../deploy')
        self.assertFalse((self.base / 'deploy/secrets/verification/SSL.json').exists())
        self.cli(self.base / 'deploy', 'check')
        self.cli(self.original, 'pack', '../new administrator', '--with-client')
        self.original.rename(self.base / 'not available')
        for sibling in self.base.glob('.automq-test-mtls-*'):
            sibling.rename(self.base / 'not available either')
        self.cli(self.moved, 'check')
        private = self.moved / 'secrets'
        self.assertEqual(private.stat().st_mode & 0o777, 0o700)
        for p in private.rglob('*'):
            self.assertFalse(p.is_symlink())
            self.assertEqual(p.stat().st_mode & 0o777, 0o700 if p.is_dir() else 0o600)
        self.assertEqual({str(f.relative_to(private)) for f in private.rglob('*') if f.is_file()},
                         {'inventory.json', 'console/runtime.env', 'kafka/server.pem', 'kafka/server.key',
                          'kafka/ca.pem', 'verification/SSL.json'})
        for path in self.moved.rglob('*'):
            self.assertFalse(path.is_symlink())
            if not path.is_file() or private in path.parents:
                continue
            self.assertFalse(any(s in path.read_bytes() for s in
                                 (b'PRIVATE KEY-----', b'fixture-only', str(self.base).encode())))
            if path.name == 'README.md':
                self.assertNotRegex(path.read_text(), 'setup.py|runner.example|\\.automq-test-mtls')
        self.assertFalse((self.moved / 'state').exists())
        self.assertFalse((self.moved / 'terraform-ordinary-handoff').exists())
        guide = (self.moved / 'terraform/README.md').read_text()
        for script in re.findall('~~~sh\\n(.*?)\\n~~~', guide, re.S):
            subprocess.run(['/bin/sh', '-n'], input=script, text=True, cwd=self.moved, check=True, env=self.env)
        self.assertNotIn('terraform/data plan -destroy', guide)
        init = json.loads((self.moved / 'terraform/console-init/main.tf.json').read_text())
        receipt = init['resource']['terraform_data']['delivery']
        self.assertEqual(receipt['connection']['host_key'], '${var.transfer_host_key}')
        self.assertEqual(receipt['triggers_replace']['host_key'], '${var.host_key}')
        self.assertEqual(receipt['triggers_replace']['transfer_host_key'], '${var.transfer_host_key}')
        self.assertIn('ssh_host_ecdsa_key.pub', guide)
        self.assertIn('StrictHostKeyChecking=yes', guide)
        self.assertEqual(receipt['provisioner'][0]['file']['source'], '${path.module}/../../secrets/console/runtime.env')
        self.assertNotIn('< secrets/console/runtime.env', guide)
        self.assertNotIn('prepare.py', guide)
        self.assertNotIn('setup.py', guide)
        fake = self.base / 'terraform'
        fake.write_text('#!' + sys.executable + '\n' + FAKE)
        fake.chmod(0o700)
        self.cli(self.moved, 'runtime-iam')
        self.cli(self.moved, 'kafka')
        self.cli(self.moved, 'kafka')
        iam = json.loads((private / 'runtime-iam.inputs.json').read_bytes())
        data = json.loads((private / 'kafka.inputs.json').read_bytes())
        self.assertNotIn('cluster_group_id', iam)
        cfg = json.loads((self.moved / 'terraform/runtime-iam/main.tf.json').read_bytes())
        self.assertEqual(cfg['data']['terraform_remote_state']['cluster'], {
            'backend': 'local', 'config': {'path': '${path.module}/../cluster-sg/terraform.tfstate'}})
        self.assertIn('data.terraform_remote_state.cluster.outputs.group_id',
                      cfg['resource']['aws_iam_role_policy']['console']['policy'])
        self.assertEqual(data['prepared_compute_specs']['security_groups'], ['sg-12345678'])
        self.assertEqual(data['console_endpoint'], 'http://10.0.0.4:8080')
        self.assertTrue(data['prepared_features']['security']['private_key'] == (private / 'kafka/server.key').read_text())
        self.assertTrue(json.loads((private / 'verification/SSL.json').read_bytes())['key'] not in str(data))
        self.env['BAD'] = '1'
        self.cli(self.moved, 'runtime-iam', failure=True)
        self.cli(self.moved, 'kafka', failure=True)
        self.env.pop('BAD')
        self.cli(self.moved, 'tf', 'destroy', failure=True)
        self.cli(self.moved, 'tf', 'terraform', '-chdir=terraform/kafka', 'plan', '-var-file=../../secrets/kafka.inputs.json', '-out=review.tfplan')
        data['console_endpoint'] = 'http://unapproved.invalid'
        (private / 'kafka.inputs.json').write_text(json.dumps(data))
        self.cli(self.moved, 'tf', 'terraform', '-chdir=terraform/kafka', 'plan',
                 '-var-file=../../secrets/kafka.inputs.json', '-out=review.tfplan', failure=True)
        self.cli(self.moved, 'verify', '--confirmed-cluster-id', 'kf-wrong', '--kafka-id', 'cluster-1', failure=True)
        self.assertFalse(list((private / 'verification').glob('????????????????????????????????.json')))

    def test_supplied_server_key_needs_transfer_approval_and_no_generated_client(self):
        for lang, prompt in [('zh-CN', '将Terraform文件保存到本机？'), ('en', 'SavetheTerraformfileslocally?')]:
            folder = self.original if lang == 'en' else self.base / lang
            screen = ''.join(render(folder, lang, tty=False, supplied=True).split())
            before, sep, _ = screen.partition(prompt)
            self.assertTrue(sep)
            self.assertIn('secrets/kafka/server.key', before)
            self.assertIn('--with-server-key', before)
            self.assertNotIn('PRIVATEKEY', screen)
        self.assertFalse((self.original / 'secrets/verification/SSL.json').exists())
        self.cli(self.original, 'pack', str(self.moved), failure=True)
        self.cli(self.original, 'pack', str(self.moved), '--with-server-key', '--with-client', failure=True)
        self.assertFalse(self.moved.exists())
        self.cli(self.original, 'pack', str(self.moved), '--with-server-key')
        self.cli(self.moved, 'check')
        self.assertTrue((self.moved / 'secrets/kafka/server.key').is_file())
        self.assertEqual(list((self.moved / 'secrets/verification').iterdir()), [])

    def test_standalone_readme_command_without_deployment_files(self):
        export_tls(self.original, public=False)
        source = self.original / 'terraform/verification'
        guide = (source / 'README.md').read_text()
        self.assertIn('/run/automq-client/', guide)
        spec = json.loads(re.search(r'~~~json\n(.*?)\n~~~', guide, re.S)[1])
        self.assertEqual(set(spec['endpoints']), {'SSL', 'SASL_SSL'})
        spec.update(cluster_id='cluster-1', endpoints={'SSL': 'a.invalid:9122', 'SASL_SSL': 'a.invalid:9112'})
        self.moved.mkdir()
        for name in ('verification_client.py', 'requirements.txt'):
            (self.moved / name).write_bytes((source / name).read_bytes())
        (self.moved / 'target.json').write_text(json.dumps(spec))
        self.original.rename(self.base / 'not available')
        script = re.search(r'~~~sh\n(.*?)\n~~~', guide, re.S)[1]
        # Run the printed shell command, capturing the argument before the network client starts.
        launcher = self.base / 'python3'
        launcher.write_text(f"""#!{sys.executable}
import os, sys
if sys.argv[1:3] == ['-IB', 'verification_client.py']:
    assert len(sys.argv) == 4
    print(sys.argv[3])
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
""")
        launcher.chmod(0o700)
        encoded = subprocess.check_output(['/bin/sh', '-ec', script], cwd=self.moved,
                                          env=self.env, text=True, timeout=10).strip()
        identities = self.base / 'mounted'
        identities.mkdir(mode=0o700)
        for protocol, data in [('SSL', dict(certificate='fixture', key='fixture', ca='fixture')),
                               ('SASL_SSL', dict(username='fixture', password='fixture', mechanism='PLAIN', ca='fixture'))]:
            path = identities / (protocol + '.json')
            path.write_text(json.dumps(data))
            path.chmod(0o600)
        probe = Probe()
        entry = runpy.run_path(str(self.moved / 'verification_client.py'))['main']
        with patch.dict(entry.__globals__, IDENTITIES=identities, Kafka=lambda cfg: probe), patch('sys.stdout', new_callable=StringIO) as out:
            entry(encoded)
        self.assertNotIn('fixture', out.getvalue())
        result = json.loads(out.getvalue().splitlines()[-1])
        self.assertTrue(result['done'])
        self.assertEqual(set(result['listeners']), set(spec['endpoints']))
        for row in result['listeners'].values():
            self.assertEqual((row['status'], row['count'], row['cleanup']), ('passed', 100, 'clean'))
        self.assertEqual(len(set(probe.deleted)), 2)

    def test_two_independent_identifiers_before_topic_creation(self):
        export_tls(self.original, public=False)
        op = operator(self.original)
        real_client = runpy.run_path(str(op.TF / 'verification/verification_client.py'))
        info = json.loads((op.TF / 'delivery.json').read_bytes())
        probe = Probe()
        real_client['Kafka'] = lambda cfg: probe
        endpoints = [dict(protocol=p, bootstrap_servers='broker.invalid:9092') for p in info['listeners']]

        def output(stage, name):
            return {'instance_id': 'kf-original', 'endpoints': endpoints}[name]

        with patch.object(op, 'output', output), patch('runpy.run_path', return_value=real_client), \
                patch('sys.stdout', new_callable=StringIO):
            with self.assertRaises(ValueError):
                op.verify(info, 'kf-wrong', 'cluster-1')
            self.assertEqual(op.verify(info, 'kf-original', 'wrong-broker'), 1)
            self.assertFalse(probe.sent or probe.live or probe.deleted)
            self.assertEqual(op.verify(info, 'kf-original', 'cluster-1'), 1)
            self.assertEqual(len(probe.deleted), 1)  # Missing SASL does not skip mTLS.
            op.write(op.PRIVATE / 'verification/SASL_SSL.json', json.dumps(dict(
                username='fixture-user', password='fixture-only', mechanism='PLAIN')).encode())
            self.assertEqual(op.verify(info, 'kf-original', 'cluster-1'), 0)
            self.assertEqual(len(probe.deleted), 3)
            self.assertEqual([len(rows) for rows in probe.sent], [100] * 3)
            self.assertFalse(probe.live)
        for path in (op.PRIVATE / 'verification').glob('????????????????????????????????.json'):
            self.assertNotRegex(path.read_text(), 'fixture-only|PRIVATE KEY|password')

    def test_unsafe_files_refused_and_public_tunnel_is_explicit(self):
        export_tls(self.original)
        op = operator(self.original)
        info = json.loads((op.TF / 'delivery.json').read_bytes())
        files = op.checked_files()['files']
        with patch.object(op, 'groups', return_value={'cluster-sg': 'sg-12345678'}), patch.object(
                op, 'output', lambda _, key: 'arn:aws:iam::' + info['account'] + ':instance-profile/' +
                info['runtime_iam']['names'][key.split('_')[0]]):
            with self.assertRaises(ValueError):
                op.inputs(info, 'kafka', files, None)
            self.assertEqual(op.inputs(info, 'kafka', files, 18080)['console_endpoint'], 'http://127.0.0.1:18080')
        key = self.original / 'secrets/kafka/server.key'
        key.chmod(0o644)
        self.cli(self.original, 'check', failure=True)
        key.chmod(0o600)
        key.rename(self.base / 'outside')
        key.symlink_to(self.base / 'outside')
        self.cli(self.original, 'pack', str(self.moved), failure=True)
        self.assertFalse(self.moved.exists())
        key.unlink()
        (self.base / 'outside').rename(key)
        (self.original / 'terraform/console/override.tf').write_text('# extra')
        self.cli(self.original, 'check', failure=True)

    def test_terminal_review_save_and_handoff(self):
        for index, (language, width, tty, mono) in enumerate([
                ('zh-CN', 54, True, False), ('en', 80, True, False),
                ('zh-CN', 54, True, True), ('en', 54, False, False)]):
            folder = self.base / str(index)
            screen = render(folder, language, width, tty, mono)
            if tty and not mono:
                title = '部署摘要' if language == 'zh-CN' else 'Deployment summary'
                self.assertIn(f'\033[1;36m{title}\033[0m', screen)
            else:
                self.assertNotIn('\033', screen)
            plain = re.sub(r'\033\[[0-9;]*m', '', screen)
            self.assertNotRegex(plain, 'arn:aws:iam|Prepared target inputs|fixture-only|PRIVATE KEY')
            self.assertNotIn('--with-server-key', plain)
            self.assertIn('• ', plain)
            self.assertIn('README.md', plain)
            self.assertIn('Terraform 文件已保存' if language == 'zh-CN' else 'Terraform files saved', plain)
            self.assertTrue(all(cell_len(line) <= width for line in plain.splitlines()))
            self.assertIn('prepare.py check', (folder / 'OPTIONAL.md').read_text())
            self.assertNotIn('prepare.py', (folder / 'README.md').read_text())


FAKE = r"""
import json, os, sys
from pathlib import Path
stage = Path(sys.argv[1].split('=', 1)[1]).name
info = json.loads(Path('terraform/delivery.json').read_text())
if sys.argv[2] == 'output':
    assert sys.argv[3] == '-json'
    rows = {'bucket_name': info['retained_data_bucket']['name'], 'private_ip': '10.0.0.4',
            'group_id': 'sg-12345678', 'instance_id': 'kf-original'}
    for part, name in info['runtime_iam']['names'].items():
        rows[part + '_profile'] = 'arn:aws:iam::' + info['account'] + ':instance-profile/' + name
    print(json.dumps('unexpected' if 'BAD' in os.environ else rows[sys.argv[4]]))
else:
    assert stage == 'kafka' and sys.argv[2] == 'plan'
    assert os.environ['AUTOMQ_BYOC_ACCESS_KEY'] and os.environ['AUTOMQ_BYOC_SECRET_KEY']
    assert not any(os.environ['AUTOMQ_BYOC_SECRET_KEY'] in a for a in sys.argv)
"""
