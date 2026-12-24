"""Disposable administrator packages. No AWS identity or network required."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from native_terraform_cloud_init import DROP, RECEIVE
from native_ec2_removal import _verify_expressions
from native_terraform_lifecycle import NativeError
from native_terraform_package import protected_expressions
from test_operator_delivery import render
from test_verification_local import export_tls


class Administrator(unittest.TestCase):
    def test_exact_original_removal_inputs_and_private_tunnel_boundary(self):
        from native_terraform_delivery import load
        for public in (True, False):
            with self.subTest(public=public), TemporaryDirectory() as tmp:
                folder = Path(tmp).resolve() / 'fixture'
                tf = export_tls(folder, public=public, new_zone=True)
                path = folder / 'state/records/TERRAFORM-REMOVAL.md'
                doc = path.read_text()
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertIn(path.name, (tf / 'README.md').read_text())
                self.assertIn(path.name, (folder / 'README.md').read_text())
                self.assertNotIn('setup.py', doc)
                self.assertNotIn('prepare.py', doc)
                self.assertNotIn('18080', doc)
                self.assertEqual('native-console-port.json' in doc, public)
                self.assertEqual('StrictHostKeyChecking=yes' in doc, public)
                commands = re.findall(r'^terraform -chdir=terraform/([^ ]+) plan -destroy(.*)$', doc, re.M)
                self.assertEqual([k for k, _ in commands], ['kafka', 'console-init', 'console',
                                                            'runtime-iam', 'cluster-sg', 'dns'])
                for name, expected in [('kafka', 'native-kafka-inputs.json'), ('console-init', 'console.public.json'),
                                       ('runtime-iam', 'runtime-iam.inputs.json')]:
                    self.assertEqual(dict(commands)[name], ' -var-file=../../state/records/' + expected +
                                     ' -out=destroy.tfplan')
                for block in re.findall('~~~sh\\n(.*?)\\n~~~', doc, re.S):
                    subprocess.run(['/bin/sh', '-n'], input=block, text=True, check=True)
                path.write_text('changed')
                with self.assertRaises(ValueError):
                    load(tf)

    def test_no_assistant_no_client(self):
        for lang in ('en', 'zh-CN'):
            with self.subTest(lang=lang), TemporaryDirectory() as folder:
                base = Path(folder).resolve()
                source = base / 'source'
                if lang == 'en':
                    export_tls(source)
                else:
                    render(source, lang)
                # Take the documented files only. No wizard pack/check command.
                moved = base / 'other administrator'
                tf = moved / 'terraform'
                stages = ['data', 'cluster-sg', 'runtime-iam', 'console', 'console-init', 'kafka']
                for stage in stages:
                    (tf / stage).mkdir(parents=True)
                    for path in (source / 'terraform' / stage).iterdir():
                        if path.suffix in ('.md', '.json'):
                            shutil.copy(path, tf / stage)
                for name in ('README.md', '.gitignore', 'terraform/README.md', 'terraform/delivery.json', 'terraform/permissions.json',
                             'secrets/inventory.json'):
                    (moved / name).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy(source / name, moved / name)
                for name in ('iam', 'secrets/console', 'secrets/kafka'):
                    shutil.copytree(source / name, moved / name)
                source.rename(base / 'unavailable')
                self.assertFalse(list(moved.rglob('*.py')))
                self.assertFalse((tf / 'verification').exists())
                self.assertFalse((moved / 'state').exists())
                docs = '\n'.join(p.read_text() for p in moved.rglob('README.md'))
                self.assertNotRegex(docs, r'prepare\.py|prepare-console-key|setup\.py|--verify-from|--deploy-from|< secrets/console|--with-client')
                self.assertEqual(docs.count('verification/README.md'), 1)
                self.assertEqual(docs.count(' plan -destroy'), 5)
                self.assertNotIn('terraform/data plan -destroy', docs)
                self.assertIn('AUTOMQ_BYOC_SECRET_KEY', docs)
                if lang == 'en':
                    self.assertIn('StrictHostKeyChecking=yes', docs)
                # Check the commands, not just whether each stage is mentioned
                # somewhere (a matching destroy command can mask a bad path).
                guide = (tf / 'README.md').read_text()
                commands = re.findall(r'^terraform -chdir=terraform/([^ ]+) (.*)$', guide, re.M)
                self.assertEqual([name for name, cmd in commands if cmd == 'init'], stages)
                self.assertEqual([name for name, cmd in commands if cmd == 'validate'], stages)
                self.assertEqual([name for name, cmd in commands if cmd.startswith('plan -destroy')],
                                 list(reversed(stages[1:])))
                for action in ('show destroy.tfplan', 'apply destroy.tfplan'):
                    self.assertEqual([name for name, cmd in commands if cmd == action], list(reversed(stages[1:])))
                for name, cmd in commands:
                    self.assertIn(name, stages)
                    if cmd.startswith('plan -destroy'):
                        self.assertTrue(cmd.endswith('-out=destroy.tfplan'))
                        if name == 'kafka':
                            self.assertIn('-var-file=../../secrets/kafka.public.json', cmd)
                    if cmd.startswith('output '):
                        self.assertIn(cmd.split()[2], json.loads((tf / name / 'main.tf.json').read_text())['output'])
                    if name == 'console-init' and cmd.startswith('plan '):
                        self.assertIn('-var-file=../../secrets/console.public.json', cmd)
                for name in stages:
                    text = (tf / name / 'main.tf.json').read_text()
                    self.assertNotRegex(text, 'local-exec|remote-exec|null_resource|setup.py|fixture-only|PRIVATE KEY|/Users/')
                    self.assertIn('terraform -chdir=terraform/' + name + ' apply review.tfplan', docs)
                # The user may transfer a newly generated public key. The key
                # name must never take the place of the Console stage name.
                self.assertEqual([name for name, cmd in commands if cmd.startswith('plan ')
                                  and '-destroy' not in cmd and '-replace=' not in cmd], stages)
                boot = json.loads((tf / 'console/main.tf.json').read_text())['resource']['aws_instance']['console']['user_data']
                self.assertIn('openssh-clients', boot)
                self.assertIn('ConditionFileNotEmpty=' + DROP, boot)
                self.assertIn('root -g ec2-user -m 0710 /var/lib/automq-transfer', boot)
                self.assertIn('root -g ec2-user -m 0620 /dev/null ' + DROP, boot)
                self.assertLess(boot.index('enable --now automq-transfer.path'), boot.index('AUTOMQ_CONSOLE_HOST_V1'))
                init = json.loads((tf / 'console-init/main.tf.json').read_text())
                row = init['resource']['terraform_data']['delivery']
                self.assertEqual(set(init['resource']), {'terraform_data'})
                example, = [json.loads(block) for block in re.findall(r'~~~json\n(.*?)\n~~~', guide, re.S)
                            if '"transfer_host_key"' in block]
                self.assertEqual(set(example), {'instance_id', 'host_key', 'transfer_host_key'})
                self.assertEqual(row['connection']['host_key'], '${var.transfer_host_key}')
                self.assertEqual(set(init['variable']), {'instance_id', 'host_key', 'transfer_host_key'})
                checks = [p['condition'] for p in row['lifecycle']['precondition']]
                self.assertTrue(any('var.transfer_host_key == var.host_key' in c and 'ecdsa-sha2-nistp256' in c
                                    for c in checks))
                self.assertNotIn('private_key', row['connection'])
                self.assertTrue(row['connection']['agent'])
                self.assertEqual(row['triggers_replace']['host'], row['connection']['host'])
                self.assertEqual(row['triggers_replace']['host_key'], '${var.host_key}')
                self.assertEqual(row['triggers_replace']['transfer_host_key'], row['connection']['host_key'])
                self.assertEqual(row['triggers_replace']['instance'], '${var.instance_id}')
                self.assertEqual(row['triggers_replace']['digest'], hashlib.sha256(
                    (moved / 'secrets/console/runtime.env').read_bytes()).hexdigest())
                self.assertEqual(row['provisioner'], [{'file': dict(
                    source='${path.module}/../../secrets/console/runtime.env', destination=DROP)}])
                self.assertNotIn('${self.', str(row))
                self.assertIn('cluster-sg.outputs.group_id', str(init['output']))
                self.assertEqual(set(init['data']['terraform_remote_state']), set(stages[:4]))
                for key in init['data']['terraform_remote_state']:
                    self.assertIn('../' + key + '/terraform.tfstate', str(init['data']['terraform_remote_state'][key]))
                kafka = json.loads((tf / 'kafka/main.tf.json').read_text())['resource']['automq_kafka_instance']['kafka']
                field = kafka['features']['security']['private_key']
                self.assertIn('sensitive(file(', field)
                self.assertIn('secrets/kafka/server.key', field)
                self.assertNotIn('verification', str(kafka))
                self.assertIsNone(json.loads((tf / 'kafka/inputs.example.json').read_text())['prepared_features']['security']['private_key'])
                # The destroy exception must reject file-dependent or changed proofs.
                raw = (tf / 'kafka/ordinary.auto.tfvars.json').read_bytes()
                for changed in ({}, {'prepared_features': {'security': {'private_key': None}}}):
                    with self.assertRaises(NativeError):
                        _verify_expressions(kafka, raw, True, changed)
                self.assertIn('var.prepared_features.security.private_key', protected_expressions())

    def test_transfer_rejects_partial_replacement_and_repeat_empty_close(self):
        # Run only the generated local receiver against disposable files as our own uid.
        with TemporaryDirectory() as folder:
            base = Path(folder)
            inbox = base / 'inbox'
            target = base / 'etc/runtime.env'
            good = b'example\n'
            code = RECEIVE.replace('/etc/automq-console', str(target.parent)).replace(DROP, str(inbox))
            code = code.replace('meta.st_uid == 0', 'meta.st_uid == os.getuid()')
            code = code.replace('@HASH@', hashlib.sha256(good).hexdigest())
            receiver = base / 'receive'
            receiver.write_text(code)

            def receive(expected):
                result = subprocess.run([sys.executable, '-IB', str(receiver), '--file'],
                                        env={}, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, expected)
                self.assertFalse(result.stdout or result.stderr)

            inbox.touch()
            inbox.chmod(0o620)
            before = inbox.stat().st_mtime_ns
            receive(0)
            self.assertEqual(inbox.stat().st_mtime_ns, before)
            self.assertNotIn('O_RDWR', RECEIVE)
            inbox.write_bytes(good[:3])
            receive(1)
            self.assertFalse(target.exists())
            self.assertEqual(inbox.read_bytes(), b'')
            inbox.write_bytes(good)
            receive(0)
            self.assertEqual(target.read_bytes(), good)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            original = target.stat().st_ino
            inbox.write_bytes(good)
            receive(0)
            self.assertEqual(original, target.stat().st_ino)
            target.write_bytes(b'other')
            inbox.write_bytes(good)
            receive(1)
            self.assertEqual(target.read_bytes(), b'other')
            inbox.chmod(0o644)
            receive(1)
