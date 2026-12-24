"""Synthetic Terraform 1.11 destroy including the static, instance-less check."""
import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from zipfile import ZipFile

from native_terraform_foundation import ADDRESS, render_security_group
from native_terraform_lifecycle import CONTROL, NativeError, lifecycle, validate_plan
from resources import sg_rules
from test_native_terraform_foundation import state
from test_native_terraform_lifecycle import FakeTerraform, private


class GroupDestroyTests(unittest.TestCase):
    def setUp(self):
        self.prepare_group('cluster-sg', state())

    def prepare_group(self, purpose, settings):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve() / purpose
        root.mkdir(mode=0o700)
        files = render_security_group(settings, root.name, sg_rules(settings, purpose == 'fs-sg'))
        for name, text in files.items():
            private(root / name, text.encode())
        private(root / ".terraform.lock.hcl", b"synthetic")
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.tf = FakeTerraform(root, ADDRESS)
        self.shows = 0
        self.corrupt_archive = False
        self.target = dict(mode="managed", type="aws_security_group", name="group")
        provider = "registry.terraform.io/hashicorp/aws"
        ordinary = json.loads(files["ordinary.auto.tfvars.json"])["ordinary"]
        group = json.loads(files["main.tf.json"])["resource"]["aws_security_group"]["group"]
        identifier = "sg-abcdef01234567890"
        attrs = dict(id=identifier, region=ordinary["region"], owner_id=ordinary["account"],
                     arn=f"arn:aws:ec2:us-east-1:123456789012:security-group/{identifier}",
                     name=ordinary["name"], vpc_id=ordinary["vpc"], tags_all=group["tags"],
                     **{k: group[k] for k in ("description", "ingress", "egress", "tags", "revoke_rules_on_delete")})
        attrs["ingress"].reverse()
        output = dict(type="string", value=identifier)
        resource = dict(self.target, provider=f'provider["{provider}"]',
                        instances=[dict(schema_version=1, attributes=attrs)])
        self.state = dict(version=4, resources=[resource], outputs=dict(group_id=output),
                          check_results=[dict(object_kind="resource", config_addr=ADDRESS, status="pass",
                                              objects=[dict(object_addr=ADDRESS, status="pass")])])
        self.attrs = attrs
        self.ordinary = ordinary
        self.assertEqual(self.call("deploy"), 0)
        row = dict(self.target, address=ADDRESS, provider_name=provider)
        before = dict(row, schema_version=1, values=attrs, sensitive_values={})
        prior = dict(root_module=dict(resources=[before]), outputs=dict(group_id=dict(output, sensitive=False)))
        change = dict(actions=["delete"], before=deepcopy(attrs), after=None, after_unknown={},
                      before_sensitive={}, after_sensitive=False)
        self.plan = dict(format_version="1.2", applyable=True, complete=True, errored=False,
                         variables=dict(ordinary=dict(value=ordinary)), planned_values=dict(root_module={}),
                         prior_state=dict(values=prior), resource_changes=[dict(row, change=change)],
                         output_changes=dict(group_id=dict(actions=["delete"], before=identifier, after=None,
                                                           after_unknown=False, before_sensitive=False, after_sensitive=False)),
                         checks=[dict(address=dict(self.target, kind="resource", to_display=ADDRESS), status="unknown")])

    def run_tf(self, args, timeout):
        if args[0] == 'show' and self.tf.action == 'create' and self.root.name == 'fs-sg':
            value = json.loads(self.tf(args, timeout))
            value['variables'] = dict(ordinary=dict(value=self.ordinary))
            value['resource_changes'][0]['change']['after'] = self.attrs
            return json.dumps(value).encode()
        if args[0] == "show" and self.tf.action == "delete":
            self.shows += 1
            return json.dumps(self.plan).encode()
        if args[0] == "apply" and self.tf.action == "delete":
            self.tf.applied.append("delete")
            self.tf.state_list = ""
            private(self.root / "terraform.tfstate", b'{"version":4,"resources":[],"outputs":{}}')
            return b""
        result = self.tf(args, timeout)
        if args[0] == "apply":
            private(self.root / "terraform.tfstate", json.dumps(self.state).encode())
        if args[0] == "plan" and self.tf.action == "delete":
            path = next(arg.split("=", 1)[1] for arg in args if arg.startswith("-out="))
            with ZipFile(path, "w") as archive:
                archive.writestr("tfconfig/m-/main.tf.json", b"{}" if self.corrupt_archive else
                                 (self.root / "main.tf.json").read_bytes())
                archive.writestr("tfconfig/modules.json", '[{"Key":"","Dir":"."}]')
                archive.writestr(".terraform.lock.hcl", b"synthetic")
                for member in ("tfplan", "tfstate", "tfstate-prev"):
                    archive.writestr(member, b"fixture")
        return result

    def call(self, operation, **kw):
        return lifecycle(self.ui, self.root, operation, runner=self.run_tf,
                         dependency_check=lambda _: ("metadata_matches", {}), **kw)

    def test_direct_uninstall_checks_saved_plan_three_times(self):
        self.assertEqual(self.call("uninstall"), 0)
        self.assertEqual(self.shows, 3)
        self.assertEqual(self.tf.applied, ["create", "delete"])

    def test_eks_efs_destroy_proves_exact_group_source(self):
        self.prepare_group('fs-sg', dict(state(), deploy_type='K8S', efs_node_source='sg-00000001'))
        self.assertEqual(self.call('uninstall'), 0)
        self.assertEqual(self.tf.applied, ['create', 'delete'])

    def test_decline_keeps_the_verified_plan_without_apply(self):
        self.ui.confirm_dialog.side_effect = [True, False]
        self.assertEqual(self.call("uninstall"), 0)
        self.assertEqual(self.tf.applied, ["create"])
        self.assertEqual(json.loads((self.root / CONTROL / "journal.json").read_text())["stage"], "planned_destroy")

    def test_changed_file_after_approval_blocks_apply(self):
        def confirm(title, *args, **kwargs):
            if "Terraform plan" in title:
                private(self.root / "ordinary.auto.tfvars.json", b"{}")
            return True
        self.ui.confirm_dialog.side_effect = confirm
        self.assertEqual(self.call("uninstall"), 1)
        self.assertEqual(self.tf.applied, ["create"])

    def test_unrelated_target_or_creation_never_uses_destroy_proof(self):
        for address, action in ((ADDRESS, "create"), ("aws_instance.verifier", "delete")):
            plan = deepcopy(self.plan)
            plan["resource_changes"][0]["address"] = address
            plan["resource_changes"][0]["change"]["actions"] = [action]
            with self.assertRaises(NativeError):
                validate_plan(json.dumps(plan), address, action, directory=self.root, saved_plan=self.root / "unused")

    def test_preview_then_resume_exact_delete(self):
        with self.assertRaises(NativeError):
            validate_plan(json.dumps(self.plan), ADDRESS, "delete")
        self.assertEqual(self.call("uninstall", preview=True), 0)
        self.assertEqual(self.tf.applied, ["create"])
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.tf.applied, ["create", "delete"])
        self.assertEqual(json.loads((self.root / CONTROL / "journal.json").read_text())["stage"], "destroyed")
        self.assertEqual(self.shows, 4)

    def test_recheck_after_confirmation(self):
        def confirm(title, *args, **kwargs):
            if "Terraform plan" in title:
                self.plan["checks"][0]["status"] = "fail"
            return True
        self.ui.confirm_dialog.side_effect = confirm
        self.assertEqual(self.call("uninstall"), 1)
        self.assertGreaterEqual(self.shows, 3)
        self.assertEqual(self.tf.applied, ["create"])

    def test_rehashed_package_does_not_authorize_another_expression_or_rules(self):
        # Even a self-consistent fixture with recomputed file hashes must
        # match the known generator and both exact preconditions.
        main = self.root / "main.tf.json"
        manifest = self.root / "manifest.json"
        journal = self.root / CONTROL / "journal.json"
        original = json.loads(main.read_text())
        for field in ("file", "variable", "extra", "rules"):
            with self.subTest(field=field):
                value = deepcopy(original)
                group = value["resource"]["aws_security_group"]["group"]
                conditions = group["lifecycle"]["precondition"]
                if field == "rules":
                    group["ingress"].pop()
                elif field == "extra":
                    conditions.append(deepcopy(conditions[0]))
                else:
                    conditions[int(field == "variable")]["condition"] = "true"
                private(main, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())
                metadata = json.loads(manifest.read_text())
                metadata["file_sha256"][main.name] = sha256(main.read_bytes()).hexdigest()
                private(manifest, json.dumps(metadata).encode())
                record = json.loads(journal.read_text())
                record["package_sha256"] = sha256(manifest.read_bytes()).hexdigest()
                private(journal, json.dumps(record).encode())
                self.assertEqual(self.call("uninstall"), 1)
                self.assertEqual(self.tf.applied, ["create"])
                self.assertEqual(self.shows, 1)
                self.shows = 0

    def test_invalid_evidence_never_applies(self):
        original = self.plan
        for mutate in (
            lambda p: p["checks"][0].update(status="fail"),
            lambda p: p["checks"][0].update(status="error"),
            lambda p: p["checks"][0].update(instances=[]),
            lambda p: p["checks"][0].update(diagnostics=[]),
            lambda p: p.update(complete=False),
            lambda p: p.update(errored=True),
            lambda p: p["resource_changes"].append(deepcopy(p["resource_changes"][0])),
            lambda p: p["resource_changes"][0]["change"].update(after_sensitive=0),
            lambda p: p["resource_changes"][0]["change"]["before"].update(revoke_rules_on_delete=0),
            lambda p: p["checks"][0].update(instances=[{"status": "unknown"}]),
            lambda p: p["checks"][0].update(instances=None),
            lambda p: p["checks"][0].update(problems=["diagnostic"]),
            lambda p: p["checks"][0]["address"].update(name="other"),
            lambda p: p["checks"].append({"status": "pass"}),
            lambda p: p.update(checks={}),
            lambda p: p.update(checks=[]),
            lambda p: p.pop("checks"),
            lambda p: p.update(diagnostics=[{}]),
            lambda p: p.update(resource_drift=[{}]),
            lambda p: p["planned_values"]["root_module"].update(resources=[{}]),
            lambda p: p["variables"]["ordinary"]["value"].update(region="us-west-2"),
            lambda p: p["resource_changes"][0].update(provider_name="other"),
            lambda p: p["resource_changes"][0]["change"].update(actions=["create"]),
            lambda p: p["resource_changes"][0]["change"].update(actions=["delete", "create"]),
            lambda p: p["resource_changes"][0]["change"].update(after={}),
            lambda p: p["resource_changes"][0]["change"]["before"].update(id="sg-11111111"),
            lambda p: p["resource_changes"][0]["change"]["before"].update(ingress=[]),
            lambda p: p["prior_state"]["values"]["root_module"]["resources"].clear(),
            lambda p: p["output_changes"]["group_id"].update(before="sg-11111111"),
        ):
            with self.subTest(line=mutate.__code__.co_firstlineno):
                self.plan = deepcopy(original)
                mutate(self.plan)
                self.assertEqual(self.call("uninstall"), 1)
                self.assertEqual(self.tf.applied, ["create"])
        self.plan = original
        self.corrupt_archive = True
        self.assertEqual(self.call("uninstall"), 1)
        self.assertEqual(self.tf.applied, ["create"])
