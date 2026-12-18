"""Native AWS preparation is exercised only with synthetic plans and inventory."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from core import SetupError
from native_terraform_check import inspect_package
from native_terraform_foundation import (ADDRESS, DIRECTORY, render_security_group, prepare_security_group,
                                         reviewed_foundation, bound_foundation, group_id)
from native_terraform_lifecycle import lifecycle
from resources import sg_rules
from test_native_terraform_lifecycle import FakeTerraform, private


def state():
    return {"name": "fixture", "account": "123456789012", "home": {"region": "us-east-1"},
            "vpc": {"VpcId": "vpc-12345678", "CidrBlock": "10.0.0.0/16"},
            "client_cidrs": ["10.0.10.0/24"], "listeners": [{"port": 9102, "protocol": "SASL_PLAINTEXT"}],
            "auth": ["sasl"], "filesystem": {"fileSystemType": "EFS_PROVISIONED"}}


class GroupTerraform(FakeTerraform):
    group_output = {"value": "sg-12345678", "sensitive": False}

    def __call__(self, args, timeout):
        result = super().__call__(args, timeout)
        if args[0] == "apply":
            outputs = {"group_id": self.group_output} if self.applied[-1] == "create" else {}
            value = {"version": 4, "outputs": outputs}
            private(self.directory / "terraform.tfstate", json.dumps(value).encode())
        return result


class FoundationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.wizard = Mock()
        self.wizard.directory = self.directory
        self.wizard.state = state()
        self.wizard.ui.confirm_dialog.return_value = True
        self.identifier = "sg-12345678"
        self.rules = sg_rules(self.wizard.state)
        self.group = {"GroupId": self.identifier, "VpcId": "vpc-12345678", "IpPermissions": [
            {"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "IpRanges": [{"CidrIp": cidr}]}
            for port, cidr, _ in self.rules]}
        self.wizard.aws.read.return_value = {"SecurityGroups": [self.group]}
        self.fake = None

    def invoke(self, ui, directory, operation):
        if self.fake is None:
            private(directory / ".terraform.lock.hcl", b"synthetic")
            self.fake = GroupTerraform(directory, ADDRESS)
        return lifecycle(ui, directory, operation, runner=self.fake, dependency_check=lambda _: ("metadata_matches", {}))

    def prepare(self):
        # Reproduce a pre-migration session without keeping a writer in the menu.
        from native_terraform_bundle import _status
        root = self.directory / DIRECTORY / "cluster-sg"
        if not root.exists():
            root.mkdir(mode=0o700, parents=True)
            for name, text in render_security_group(self.wizard.state, "cluster-sg", self.rules).items():
                private(root / name, text.encode())
        if self.fake is None or not self.fake.applied:
            if self.invoke(self.wizard.ui, root, "deploy") or _status(root) != "installed":
                raise SetupError("Synthetic legacy setup cancelled")
        return prepare_security_group(self.wizard, "cluster-sg", self.rules)

    def test_exact_original_rules_and_provider_target(self):
        for purpose in ("cluster-sg", "fs-sg"):
            rules = sg_rules(self.wizard.state, purpose == "fs-sg")
            files = render_security_group(self.wizard.state, purpose, rules)
            root = json.loads(files["main.tf.json"])
            group = root["resource"]["aws_security_group"]["group"]
            self.assertEqual({(r["from_port"], r["cidr_blocks"][0]) for r in group["ingress"]},
                             {(port, cidr) for port, cidr, _ in rules})
            empty = {"description": "", "ipv6_cidr_blocks": [], "prefix_list_ids": [],
                     "security_groups": [], "self": False}
            self.assertCountEqual(group["ingress"], [
                {**empty, "protocol": "tcp", "from_port": port, "to_port": port, "cidr_blocks": [cidr]}
                for port, cidr in set((port, cidr) for port, cidr, _ in rules)])
            self.assertEqual(group["egress"], [
                {**empty, "protocol": "-1", "from_port": 0, "to_port": 0, "cidr_blocks": ["0.0.0.0/0"]}])
            self.assertEqual(root["provider"]["aws"]["allowed_account_ids"], ["${var.ordinary.account}"])
            self.assertFalse(group["revoke_rules_on_delete"])
            self.assertEqual(root["output"]["group_id"]["value"], "${aws_security_group.group.id}")
        with self.assertRaises(ValueError):
            render_security_group({**self.wizard.state, "client_cidrs": []}, "cluster-sg", self.rules)

    def test_create_once_then_verify_existing_inventory_and_record_ownership(self):
        self.assertEqual(self.prepare(), [self.group])
        self.assertEqual(self.prepare(), [self.group])
        self.assertEqual(self.fake.applied, ["create"])
        group_root = self.directory / DIRECTORY / "cluster-sg"
        self.assertEqual(inspect_package(group_root), ("hashicorp/aws", "6.13.0", []))
        self.assertEqual(group_id(group_root), self.identifier)
        self.wizard.aws.read.assert_called_with("ec2", "describe-security-groups", "--group-ids", self.identifier)
        self.wizard.state["cluster_security_groups"] = [self.group]
        rows = reviewed_foundation(self.directory, self.wizard.state)
        self.assertEqual(bound_foundation(self.directory, {"native_foundation": rows},
                                         {"spec": {"securityGroups": [self.identifier], "scope": "123456789012", "region": "us-east-1", "vpc": "vpc-12345678"}}), {"cluster-sg": group_root})
        with self.assertRaises(ValueError):
            bound_foundation(self.directory, {"native_foundation": rows}, {"spec": {"securityGroups": []}})
        self.wizard.state["cluster_security_groups"] = []
        with self.assertRaises(ValueError):
            reviewed_foundation(self.directory, self.wizard.state)

    def test_resume_installed_v4_group_without_sensitive_flag_only_reads_inventory(self):
        with patch.object(GroupTerraform, "group_output", {"type": "string", "value": self.identifier}):
            self.assertEqual(self.prepare(), [self.group])
        root = self.directory / DIRECTORY / "cluster-sg"
        self.assertEqual(group_id(root), self.identifier)
        self.wizard.aws.reset_mock()
        self.wizard.ui.reset_mock()
        with patch("native_terraform_lifecycle.lifecycle") as deploy, patch("native_terraform_check.preflight") as check:
            self.assertEqual(prepare_security_group(self.wizard, "cluster-sg", self.rules), [self.group])
            deploy.assert_not_called()
            check.assert_not_called()
        self.wizard.ui.confirm_dialog.assert_not_called()
        self.wizard.aws.read.assert_called_once_with("ec2", "describe-security-groups", "--group-ids", self.identifier)
        self.assertEqual(self.fake.applied, ["create"])

    def test_reject_sensitive_and_malformed_installed_outputs_before_inventory(self):
        valid = {"type": "string", "value": self.identifier}
        bad = [{**valid, "sensitive": flag} for flag in (True, None, 0, "false")]
        bad.extend([None, [], {**valid, "value": 123}, {**valid, "type": "number"}, {"value": self.identifier}])
        for item in bad:
            with self.subTest(output=item), TemporaryDirectory() as temp, patch.object(GroupTerraform, "group_output", item):
                self.directory = self.wizard.directory = Path(temp).resolve()
                self.fake = None
                with self.assertRaises(SetupError):
                    self.prepare()
                with self.assertRaises(SetupError):
                    self.prepare()
                self.assertEqual(self.fake.applied, ["create"])
                self.wizard.aws.read.assert_not_called()

    def test_cancellation_and_changed_rules_do_not_create_replacement(self):
        self.wizard.ui.confirm_dialog.return_value = False
        with self.assertRaises(SetupError):
            self.prepare()
        self.assertEqual(self.fake.applied, [])
        self.wizard.ui.confirm_dialog.return_value = True
        self.assertEqual(self.prepare(), [self.group])
        self.rules = [*self.rules, (12345, "10.0.10.0/24", "changed")]
        with self.assertRaises(SetupError):
            self.prepare()
        self.assertEqual(self.fake.applied, ["create"])

    def test_state_tampering_stops_without_recreating(self):
        self.prepare()
        root = self.directory / DIRECTORY / "cluster-sg"
        private(root / "terraform.tfstate", b'{"outputs":{}}')
        with self.assertRaises(SetupError):
            self.prepare()
        self.assertEqual(self.fake.applied, ["create"])

    def test_existing_rule_verification_still_required(self):
        self.group["IpPermissions"] = []
        with self.assertRaises(SetupError):
            self.prepare()
        self.assertEqual(self.fake.applied, ["create"])


if __name__ == "__main__":
    unittest.main()
