"""Native EC2 Console resource graph; no AWS/SSH/Terraform calls."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import setup
from native_terraform_ec2_console import ADDRESSES, PUBLIC_ADDRESSES, VERSION, reviewed_ec2_console, render_ec2_console_package
from native_terraform_check import inspect_package
from native_terraform_lifecycle import NativeError, lifecycle, validate_plan
from test_native_terraform_lifecycle import private


def review():
    state = {
        "name": "fixture-kafka", "account": "123456789012",
        "home": {"region": "us-east-1", "config": "SYNTHETIC_NOT_FOR_TERRAFORM"},
        "vpc": {"VpcId": "vpc-12345678"},
        "console_subnet": {"SubnetId": "subnet-12345678", "AvailabilityZone": "us-east-1a"},
        "console_config": {"security_group": {"GroupId": "sg-12345678"},
                           "key_name": "fixture-key", "ami": {"ImageId": "ami-12345678", "RootDeviceName": "/dev/xvda"},
                           "password": "SYNTHETIC_NOT_FOR_TERRAFORM"},
        "console_role_profile": {"Arn": "arn:aws:iam::123456789012:instance-profile/fixture-console"},
        "console_key_pair": {"KeyName": "fixture-key"},
        "console_web_access": {"mode": "private"},
        "api_credentials": "SYNTHETIC_NOT_FOR_TERRAFORM",
    }
    return reviewed_ec2_console(state)


def plan(action, addresses=ADDRESSES):
    if addresses == ("aws_security_group.group",):
        from test_native_terraform_lifecycle import plan_json
        return plan_json(addresses[0], action)
    return json.dumps({"applyable": True, "complete": True, "errored": False,
                       "resource_changes": [{"address": address, "mode": "managed",
                                             "change": {"actions": [action]}} for address in addresses]}).encode()


class EC2NativeConsoleTests(unittest.TestCase):
    def test_exact_resource_graph_and_original_target(self):
        files = render_ec2_console_package(review())
        self.assertNotIn("SYNTHETIC_NOT_FOR_TERRAFORM", "".join(files.values()))
        root = json.loads(files["main.tf.json"])
        self.assertEqual(root["provider"]["aws"]["allowed_account_ids"], ["${var.ordinary.account}"])
        instance = root["resource"]["aws_instance"]["console"]
        self.assertFalse(instance["associate_public_ip_address"])
        self.assertEqual(instance["iam_instance_profile"], "fixture-console")
        self.assertEqual(instance["metadata_options"]["http_tokens"], "required")
        self.assertEqual(instance["root_block_device"]["volume_size"], 20)
        self.assertTrue(instance["root_block_device"]["encrypted"])
        self.assertNotIn("user_data", instance)
        self.assertNotIn("provisioner", instance)
        self.assertEqual(set(root["resource"]), {"aws_instance", "aws_ebs_volume", "aws_volume_attachment"})
        volume = root["resource"]["aws_ebs_volume"]["console_data"]
        self.assertTrue(volume["encrypted"])
        self.assertEqual(volume["tags"]["automq-purpose"], "console-volume")
        attach = root["resource"]["aws_volume_attachment"]["console_data"]
        self.assertFalse(attach["force_detach"])
        self.assertTrue(attach["stop_instance_before_detaching"])
        self.assertEqual(attach["device_name"], "/dev/sdf")
        self.assertEqual(json.loads(files["manifest.json"])["owned_resource"], list(ADDRESSES))
        with tempfile.TemporaryDirectory() as temp:
            for name, contents in files.items():
                private(Path(temp) / name, contents.encode())
            self.assertEqual(inspect_package(Path(temp)), ("hashicorp/aws", VERSION, []))

    def test_unsupported_review_fails_closed(self):
        for changes in ({"generated_group": True}, {"generated_key": True}, {"access_mode": "public-ssh"},
                        {"efs": True}, {"security_group": None}, {"region": "us-west-2"},
                        {"profile_arn": "arn:aws:iam::000000000000:instance-profile/fixture"},
                        {"root_device": "/dev/sdf"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                render_ec2_console_package({**review(), **changes})

    def test_exact_plan_rejects_missing_or_extra_or_replacement(self):
        validate_plan(plan("create"), list(ADDRESSES), "create")
        validate_plan(plan("delete", reversed(ADDRESSES)), list(ADDRESSES), "delete")
        for addresses in (ADDRESSES[:2], (*ADDRESSES, "aws_vpc.other"), (*ADDRESSES[:2], ADDRESSES[0])):
            with self.subTest(addresses=addresses), self.assertRaises(NativeError):
                validate_plan(plan("create", addresses), list(ADDRESSES), "create")
        with self.assertRaises(NativeError):
            validate_plan(plan("delete"), list(ADDRESSES), "create")

    def test_actual_cli_export_and_multi_resource_lifecycle(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = base / "review.json"
            target = base / "native"
            private(source, json.dumps({"kind": "ordinary-terraform-handoff", "input_source": "wizard_review",
                                       "mode": "new_console", "platform": "ec2",
                                       "reviewed_ec2_console": review()}).encode())
            with patch("setup.run_setup", side_effect=AssertionError("legacy entry")):
                self.assertEqual(setup.main(["--terraform-native-console-package", str(target),
                                             "--terraform-input", str(source)]), 0)
            private(target / ".terraform.lock.hcl", b"synthetic")
            external = base / "empty.json"
            private(external, b"{}")
            ui = Mock()
            ui.confirm_dialog.return_value = True
            applied = []
            calls = []
            def fake(args, timeout):
                calls.append(args[0])
                if args[0] == "plan":
                    path = Path(next(x.split("=", 1)[1] for x in args if x.startswith("-out=")))
                    private(path, b"delete" if "-destroy" in args else b"create")
                    return b""
                if args[:2] == ["show", "-json"]:
                    return plan(Path(args[-1]).read_text())
                if args[0] == "apply":
                    action = Path(args[-1]).read_text()
                    applied.append(action)
                    private(target / "terraform.tfstate", b"synthetic-" + action.encode())
                    return b""
                if args[:2] == ["state", "list"]:
                    return "\n".join(reversed(ADDRESSES)).encode() if applied[-1] == "create" else b""
                raise AssertionError(args)

            def call(op, preview=False):
                return lifecycle(ui, target, op, external, preview=preview, runner=fake,
                                 dependency_check=lambda _: ("metadata_matches", {}))
            self.assertEqual(call("deploy", True), 0)
            self.assertFalse(applied)
            self.assertEqual(call("resume"), 0)
            self.assertEqual(call("uninstall", True), 0)
            self.assertEqual(call("resume"), 0)
            self.assertEqual(applied, ["create", "delete"])
            self.assertEqual(calls.count("plan"), 2)


def make_original(base, public=False):
    from console import generate_console
    from test_native_terraform_handoff import request as ordinary_request
    source = base / "original"
    source.mkdir(mode=0o700)
    config = {
        "name": "fixture-kafka", "account": "123456789012",
        "home": {"region": "us-east-1", "config": "SYNTHETIC_CONFIG", "image": "registry.example/console:8.4.13-aws"},
        "vpc": {"VpcId": "vpc-12345678"},
        "console_subnet": {"SubnetId": "subnet-12345678", "AvailabilityZone": "us-east-1a"},
        "subnet": {"SubnetId": "subnet-12345678", "AvailabilityZone": "us-east-1a"},
        "console_config": {"security_group": {"GroupId": "sg-12345678"}, "key_name": "fixture-key",
                           "ami": {"ImageId": "ami-12345678", "RootDeviceName": "/dev/xvda"},
                           "password": "SYNTHETIC_PASSWORD"},
        "console_role_profile": {"Arn": "arn:aws:iam::123456789012:instance-profile/fixture-console"},
        "console_key_pair": {"KeyName": "fixture-key"},
        "console_web_access": {"mode": "private"},
        "api_credentials": {"accessKey": "SyntheticAccess", "secretKey": "SyntheticSecret"},
    }
    if public:
        config["console_config"]["security_group"] = {"GroupName": "fixture-console-sg", "VpcId": "vpc-12345678",
                                                         "SourceCidr": "8.8.8.8/32", "CreateAtInstall": True, "PublicSSH": True}
        config["console_key_pair"]["CreateAtInstall"] = True
        config["console_web_access"]["mode"] = "public-ssh"
    generate_console(source, config)
    review_json = {"account": "123456789012", "region": "us-east-1", "vpc": "vpc-12345678", "environmentId": "fixture-env"}
    private(source / "review.json", json.dumps(review_json).encode())
    private(source / "cmp-credentials.json", json.dumps(config["api_credentials"]).encode())
    ordinary = ordinary_request("new_console", "ec2")
    request = {"name": ordinary["ordinary"]["name"], "version": ordinary["ordinary"]["version"],
               "spec": {"pricingMode": "UsageBased", "reservedNodeCount": 3,
                        "nodeConfig": {"paymentType": "ON_DEMAND", "instanceTypes": ["m7g.xlarge"]},
                        "provider": "aws", "region": "us-east-1", "scope": "123456789012", "vpc": "vpc-12345678",
                        "deployType": "IAAS", "networks": [{"zone": "us-east-1a", "zoneId": "use1-az1", "subnet": "subnet-12345678"}],
                        "dataBuckets": [{"bucketName": "fixture-bucket"}], "instanceRole": "fixture-role",
                        "dnsZone": "ZFIXTURE", "securityGroups": ["sg-12345678"]},
               "features": {"walMode": "S3WAL", "schemaRegistryEnabled": True,
                            "security": {"authenticationMethods": ["sasl"], "transitEncryptionModes": ["plaintext"],
                                         "dataEncryptionMode": "CPMK", "tlsHostnameValidationEnabled": True}}}
    private(source / "cluster-request.json", json.dumps(request).encode())
    handoff = source / "terraform-ordinary-handoff"
    handoff.mkdir(mode=0o700)
    manifest = {"schema_version": 1, "kind": "ordinary-terraform-handoff", "execution_status": "not_executable",
                "input_source": "wizard_review", "mode": "new_console", "platform": "ec2",
                "ordinary_request": ordinary, "reviewed_ec2_console": reviewed_ec2_console(config),
                "reviewed_target": {"environment_id": "fixture-env"},
                "reviewed_security_choices": {"authentication_methods": ["sasl"],
                                              "transit_encryption_modes": ["plaintext"],
                                              "certificate_authority_required": False}}
    private(handoff / "manifest.json", json.dumps(manifest).encode())
    return source, handoff / "manifest.json", request


class EC2BundleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.public = False
        self.source, self.handoff, self.request = make_original(self.base)
        self.bundle = self.base / "native"
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.actions = []
        self.bootstrap_calls = []
        self.fail_bootstrap = False
        self.applied = {}
        self.confirmed_provider_env = False

    def export(self):
        with patch("setup.run_setup", side_effect=AssertionError("legacy entry")):
            return setup.main(["--terraform-native-bundle", str(self.bundle), "--terraform-input", str(self.handoff)])

    def prepare(self):
        self.assertEqual(self.export(), 0)
        for name in ("console", "kafka"):
            private(self.bundle / name / ".terraform.lock.hcl", b"synthetic")

    def invoke(self, ui, directory, operation, inputs, **kwargs):
        name = directory.name
        self.actions.append((name, operation))
        addresses = ((PUBLIC_ADDRESSES if self.public else ADDRESSES) if name == "console" else
                     ("aws_security_group.group",) if name in ("cluster-sg", "fs-sg") else ("automq_kafka_instance.kafka",))
        if name == "kafka":
            endpoint = json.loads(inputs.read_text())["console_endpoint"]
            if self.public:
                self.assertTrue(endpoint.startswith("http://127.0.0.1:"))
            else:
                self.assertEqual(endpoint, "http://10.0.0.8:8080")
            self.assertEqual(kwargs["provider_env"], {"AUTOMQ_BYOC_ACCESS_KEY": "SyntheticAccess",
                                                       "AUTOMQ_BYOC_SECRET_KEY": "SyntheticSecret"})
            self.confirmed_provider_env = True
        else:
            self.assertIsNone(inputs)

        def fake(args, timeout):
            if args[0] == "plan":
                path = Path(next(x.split("=", 1)[1] for x in args if x.startswith("-out=")))
                private(path, b"delete" if "-destroy" in args else b"create")
                return b""
            if args[:2] == ["show", "-json"]:
                return plan(Path(args[-1]).read_text(), addresses)
            if args[0] == "apply":
                action = Path(args[-1]).read_text()
                self.applied.setdefault(name, []).append(action)
                if name in ("cluster-sg", "fs-sg"):
                    value = {"outputs": {"group_id": {"value": "sg-12345678", "sensitive": False}}} if action == "create" else {"outputs": {}}
                    private(directory / "terraform.tfstate", json.dumps(value).encode())
                else:
                    private(directory / "terraform.tfstate", b"synthetic-" + action.encode())
                return b""
            if args[:2] == ["state", "list"]:
                return "\n".join(addresses).encode() if self.applied[name][-1] == "create" else b""
            raise AssertionError(args)
        return lifecycle(ui, directory, operation, inputs, runner=fake,
                         dependency_check=lambda _: ("metadata_matches", {}), **kwargs)

    def bootstrap(self, ui, directory, binding, key):
        from native_terraform_ec2_bootstrap import bootstrap_console
        def run(args, timeout):
            self.assertEqual(args, ["output", "-json"])
            values = {"instance_id": "i-12345678", "private_ip": "10.0.0.8", "data_volume_id": "vol-12345678"}
            if self.public:
                values["public_ip"] = "8.8.4.4"
            return json.dumps({name: {"sensitive": False, "value": value} for name, value in values.items()}).encode()
        def execute(command):
            self.bootstrap_calls.append(command)
            self.assertEqual(command[1], str(self.source / "bootstrap-console-ec2-native.sh"))
            self.assertEqual(json.loads(Path(command[2]).read_text())["DataVolumeId"], "vol-12345678")
            return 1 if self.fail_bootstrap else 0
        return bootstrap_console(ui, directory, binding, key, runner=run, execute=execute)

    def run_bundle(self, operation, preview=False):
        from native_terraform_bundle import bundle_lifecycle
        return bundle_lifecycle(self.ui, self.bundle, operation, preview=preview,
                                invoke=self.invoke, bootstrap=self.bootstrap)

    def test_actual_ec2_bundle_bootstrap_then_vm_install_and_reverse_destroy(self):
        from deployment_operation import NATIVE_CLAIM, operation_lock, DeploymentBusy
        self.prepare()
        self.assertEqual(self.run_bundle("deploy", True), 0)
        self.assertFalse(self.applied)
        self.assertFalse(self.bootstrap_calls)
        self.assertEqual(self.run_bundle("resume"), 0)
        self.assertEqual(self.applied, {"console": ["create"]})
        self.assertEqual(self.run_bundle("deploy", True), 0)
        self.assertFalse(self.bootstrap_calls)
        self.assertEqual(self.run_bundle("deploy"), 0)
        self.assertEqual(len(self.bootstrap_calls), 1)
        self.assertEqual(self.applied, {"console": ["create"], "kafka": ["create"]})
        self.assertTrue(self.confirmed_provider_env)
        self.assertTrue((self.source / NATIVE_CLAIM).is_file())
        with self.assertRaises(DeploymentBusy), operation_lock(self.source, legacy_mutation=True):
            self.fail("legacy mutation started")
        self.assertEqual(self.run_bundle("uninstall"), 0)
        self.assertEqual(self.actions[-2:], [("kafka", "uninstall"), ("console", "uninstall")])
        self.assertEqual(self.applied, {"console": ["create", "delete"], "kafka": ["create", "delete"]})
        self.assertEqual(self.run_bundle("status"), 0)
        self.assertFalse((self.source / "console-launch.json").exists())
        for path in self.bundle.rglob("*.json"):
            self.assertNotIn("SYNTHETIC_PASSWORD", path.read_text())
            self.assertNotIn("SyntheticSecret", path.read_text())

    def test_native_preparation_is_bound_and_removed_after_kafka_and_console(self):
        from native_terraform_foundation import DIRECTORY, render_security_group
        from native_terraform_lifecycle import lifecycle, _digest
        from resources import sg_rules
        from test_native_terraform_foundation import state
        group_root = self.source / DIRECTORY / "cluster-sg"
        group_root.parent.mkdir(mode=0o700)
        group_root.mkdir(mode=0o700)
        for name, text in render_security_group(state(), "cluster-sg", sg_rules(state())).items():
            private(group_root / name, text.encode())
        private(group_root / ".terraform.lock.hcl", b"synthetic")
        self.assertEqual(self.invoke(self.ui, group_root, "deploy", None), 0)
        manifest = json.loads(self.handoff.read_text())
        manifest["native_foundation"] = [{"purpose": "cluster-sg", "group_id": "sg-12345678",
                                          "manifest_sha256": _digest(group_root / "manifest.json")}]
        private(self.handoff, json.dumps(manifest).encode())
        self.prepare()
        self.assertEqual(self.run_bundle("deploy"), 0)
        self.assertEqual(self.applied["cluster-sg"], ["create"])
        self.assertEqual(lifecycle(self.ui, group_root, "uninstall"), 1)
        self.assertEqual(self.run_bundle("uninstall"), 0)
        self.assertEqual(self.actions[-3:], [("kafka", "uninstall"), ("console", "uninstall"), ("cluster-sg", "uninstall")])
        self.assertEqual(self.applied["cluster-sg"], ["create", "delete"])
        self.assertEqual(self.run_bundle("status"), 0)

    def test_bootstrap_uncertain_never_retries_or_creates_kafka_but_owned_compute_can_uninstall(self):
        self.prepare()
        self.fail_bootstrap = True
        self.assertEqual(self.run_bundle("deploy"), 1)
        self.assertEqual(self.run_bundle("deploy"), 1)
        self.assertEqual(len(self.bootstrap_calls), 1)
        self.assertNotIn("kafka", self.applied)
        self.assertEqual(self.run_bundle("uninstall"), 0)
        self.assertEqual(self.applied, {"console": ["create", "delete"]})

    def test_source_tamper_and_legacy_start_are_blocked(self):
        self.prepare()
        private(self.source / "console-launch.json", b"{}")
        self.assertEqual(self.run_bundle("deploy"), 1)
        self.assertFalse(self.actions)
        (self.source / "console-launch.json").unlink()
        private(self.source / "install-console.sh", b"changed")
        self.assertEqual(self.run_bundle("deploy"), 1)
        self.assertFalse(self.actions)

    def test_native_bootstrap_script_has_no_resource_creation_fallback(self):
        import subprocess
        path = self.source / "bootstrap-console-ec2-native.sh"
        script = path.read_text()
        self.assertNotIn("prepare-console-ec2.sh", script)
        self.assertNotIn("run-instances", script)
        self.assertNotIn("console-installed.json", script)
        self.assertIn("The current instance or attachment differs", script)
        self.assertEqual(subprocess.run(["bash", "-n", str(path)], capture_output=True).returncode, 0)

    def test_missing_tls_material_is_rejected_before_export(self):
        self.request["features"]["security"]["transitEncryptionModes"] = ["tls"]
        private(self.source / "cluster-request.json", json.dumps(self.request).encode())
        self.assertEqual(self.export(), 1)
        self.assertFalse(self.bundle.exists())

    def test_public_ssh_preserves_single_source_key_and_stable_tunnel(self):
        from contextlib import contextmanager
        from hashlib import sha256
        import subprocess
        self.public = True
        another = self.base / "public-case"
        another.mkdir()
        self.source, self.handoff, self.request = make_original(another, public=True)
        self.bundle = another / "native"

        def fake_keygen(directory):
            key = directory / ".console-ssh-key"
            private(key, b"SYNTHETIC_LOCAL_SSH_PRIVATE_KEY")
            private(directory / ".console-ssh-key.pub", b"ssh-ed25519 AAAATEST")
            return "ssh-ed25519 AAAATEST", sha256(key.read_bytes()).hexdigest()

        @contextmanager
        def fake_tunnel(directory, *, native_receipt, native_key, local_port):
            self.assertEqual(directory, self.source)
            self.assertEqual(native_key, self.bundle / "console" / ".console-ssh-key")
            self.assertEqual(json.loads(native_receipt.read_text())["PublicIp"], "8.8.4.4")
            ports.append(local_port)
            yield f"http://127.0.0.1:{local_port}"

        ports = []
        with patch("native_terraform_ec2_console.generate_local_key", side_effect=fake_keygen):
            self.prepare()
        root = json.loads((self.bundle / "console" / "main.tf.json").read_text())
        group = root["resource"]["aws_security_group"]["console"]
        empty = {"description": "", "ipv6_cidr_blocks": [], "prefix_list_ids": [],
                 "security_groups": [], "self": False}
        self.assertEqual(group["ingress"], [{**empty, "protocol": "tcp", "from_port": 22, "to_port": 22,
                                              "cidr_blocks": ["${var.ordinary.group_plan.source}"]}])
        self.assertEqual(group["egress"], [{**empty, "protocol": "-1", "from_port": 0, "to_port": 0,
                                             "cidr_blocks": ["0.0.0.0/0"]}])
        self.assertTrue(root["resource"]["aws_instance"]["console"]["associate_public_ip_address"])
        self.assertNotIn("SYNTHETIC_LOCAL_SSH_PRIVATE_KEY", json.dumps(root))
        script = self.source / "bootstrap-console-ec2-native.sh"
        self.assertEqual(subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode, 0)
        self.assertNotIn("prepare-console-ec2.sh", script.read_text())
        self.assertNotIn("prepare-console-ssh-key.sh", script.read_text())
        self.assertIn("StrictHostKeyChecking=accept-new", script.read_text())
        with patch("console.public_console_tunnel", side_effect=fake_tunnel):
            self.assertEqual(self.run_bundle("deploy"), 0)
            self.assertEqual(self.run_bundle("uninstall", True), 0)
            self.assertEqual(self.run_bundle("resume"), 0)
            self.assertEqual(self.run_bundle("uninstall"), 0)
        self.assertEqual(len(set(ports)), 1)
        self.assertEqual(self.applied, {"console": ["create", "delete"], "kafka": ["create", "delete"]})
        self.assertEqual(len(self.bootstrap_calls), 1)

    def _update_review(self, update_request, *, feature_choices=None, storage=None):
        manifest = json.loads(self.handoff.read_text())
        update_request(self.request, manifest)
        if feature_choices is not None:
            manifest["reviewed_feature_choices"] = feature_choices
        if storage is not None:
            manifest["reviewed_storage"] = storage
        private(self.source / "cluster-request.json", json.dumps(self.request).encode())
        private(self.handoff, json.dumps(manifest).encode())

    def test_tls_original_material_and_explicit_state_consent(self):
        from deployment_operation import NATIVE_CLAIM
        from native_terraform_ec2_bootstrap import KAFKA_VARS

        def tls(request, manifest):
            request["features"]["security"].update(authenticationMethods=["sasl", "mtls"],
                                                   transitEncryptionModes=["tls"],
                                                   certificateChain="SYNTHETIC_SERVER_CHAIN",
                                                   privateKey="SYNTHETIC_KAFKA_PRIVATE_KEY",
                                                   certificateAuthority="SYNTHETIC_CLIENT_CA")
            manifest["reviewed_security_choices"] = {"authentication_methods": ["sasl", "mtls"],
                                                     "transit_encryption_modes": ["tls"],
                                                     "certificate_authority_required": True}

        self._update_review(tls)
        self.prepare()
        # State warning before the first Terraform or application operation.
        self.ui.confirm_dialog.side_effect = [True, False]
        self.assertEqual(self.run_bundle("deploy"), 0)
        self.assertFalse(self.actions)
        self.assertFalse((self.source / NATIVE_CLAIM).exists())
        self.assertFalse((self.bundle / KAFKA_VARS).exists())
        self.ui.confirm_dialog.side_effect = None
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.run_bundle("deploy"), 0)
        self.assertTrue(json.loads((self.source / NATIVE_CLAIM).read_text())["sensitive_state_acknowledged"])
        inputs = json.loads((self.bundle / KAFKA_VARS).read_text())
        self.assertEqual(inputs["prepared_features"]["security"], {
            "authentication_methods": ["sasl", "mtls"], "transit_encryption_modes": ["tls"],
            "data_encryption_mode": "CPMK", "tls_hostname_validation_enabled": True,
            "certificate_chain": "SYNTHETIC_SERVER_CHAIN", "private_key": "SYNTHETIC_KAFKA_PRIVATE_KEY",
            "certificate_authority": "SYNTHETIC_CLIENT_CA"})
        self.assertEqual((self.bundle / KAFKA_VARS).stat().st_mode & 0o777, 0o600)
        root = json.loads((self.bundle / "kafka" / "main.tf.json").read_text())
        self.assertTrue(root["variable"]["prepared_features"]["sensitive"])
        for filename in ("main.tf.json", "ordinary.auto.tfvars.json", "manifest.json"):
            self.assertNotIn("SYNTHETIC_KAFKA_PRIVATE_KEY", (self.bundle / "kafka" / filename).read_text())
        self.assertNotIn("SYNTHETIC_KAFKA_PRIVATE_KEY", str(self.ui.mock_calls))
        self.assertEqual(self.run_bundle("uninstall"), 0)

    def test_sasl_ssl_mtls_and_dual_transport_map_original_listener_choices(self):
        from native_terraform_ec2_bootstrap import prepared_kafka_inputs
        from core import SetupError
        original = json.loads((self.source / "review.json").read_text())
        for auth, transport in ((["sasl"], ["tls"]), (["mtls"], ["tls"]),
                                (["sasl"], ["plaintext", "tls"]),
                                (["anonymous", "mtls"], ["plaintext", "tls"])):
            with self.subTest(auth=auth, transport=transport):
                sec = {"authenticationMethods": auth, "transitEncryptionModes": transport,
                       "dataEncryptionMode": "CPMK", "tlsHostnameValidationEnabled": True,
                       "certificateChain": "SYNTHETIC_CHAIN", "privateKey": "SYNTHETIC_KEY"}
                if "mtls" in auth:
                    sec["certificateAuthority"] = "SYNTHETIC_CA"
                self.request["features"]["security"] = sec
                result = prepared_kafka_inputs(self.request, original, "")["prepared_features"]["security"]
                self.assertEqual(result["authentication_methods"], auth)
                self.assertEqual(result["transit_encryption_modes"], transport)
                self.assertEqual(result["private_key"], "SYNTHETIC_KEY")
                self.assertEqual("certificate_authority" in result, "mtls" in auth)
        self.request["features"]["security"].pop("certificateAuthority")
        with self.assertRaises(ValueError):
            prepared_kafka_inputs(self.request, original, "")
        self.request["features"]["security"].update(authenticationMethods=["anonymous"], transitEncryptionModes=["tls"])
        with self.assertRaises(SetupError):
            prepared_kafka_inputs(self.request, original, "")

    def test_original_prometheus_modes_and_configs_are_mapped_without_public_values(self):
        from native_terraform_ec2_bootstrap import prepared_kafka_inputs, sensitive_state_required
        original = json.loads((self.source / "review.json").read_text())
        for auth, fields, expected in (
            ("noauth", {}, {}),
            ("basic", {"username": "fixture-user", "password": "SYNTHETIC_METRICS_PASSWORD"},
             {"username": "fixture-user", "password": "SYNTHETIC_METRICS_PASSWORD"}),
            ("bearer", {"token": "SYNTHETIC_METRICS_TOKEN"}, {"token": "SYNTHETIC_METRICS_TOKEN"}),
            ("sigv4", {"prometheusArn": "arn:aws:aps:us-east-1:123456789012:workspace/ws-fixture"},
             {"prometheus_arn": "arn:aws:aps:us-east-1:123456789012:workspace/ws-fixture"}),
        ):
            with self.subTest(auth=auth):
                self.request["features"]["metricsExporter"] = {"prometheus": {
                    "enabled": True, "authType": auth, "endPoint": "https://metrics.example/write",
                    "labels": [{"name": "team", "value": "fixture"}], **fields}}
                row = prepared_kafka_inputs(self.request, original, "")
                self.assertEqual(row["prepared_features"]["metrics_exporter"]["prometheus"], {
                    "auth_type": auth, "endpoint": "https://metrics.example/write", "labels": {"team":"fixture"}, **expected})
                self.assertEqual(sensitive_state_required(self.request), auth in ("basic", "bearer"))
        def update(req, manifest):
            req["features"]["instanceConfigs"] = [{"key": "fixture.setting", "value": "SYNTHETIC_CONFIG_VALUE"}]
        self._update_review(update, feature_choices={"metrics_exporter": True, "instance_configs": True})
        self.prepare()
        self.assertEqual(self.run_bundle("deploy"), 0)
        inputs = json.loads((self.bundle / "native-kafka-inputs.json").read_text())
        self.assertEqual(inputs["prepared_features"]["instance_configs"], {"fixture.setting":"SYNTHETIC_CONFIG_VALUE"})
        self.assertIn("metrics_exporter", inputs["prepared_features"])
        self.assertNotIn("SYNTHETIC_CONFIG_VALUE", str(self.ui.mock_calls))
        for filename in ("main.tf.json", "ordinary.auto.tfvars.json", "manifest.json"):
            self.assertNotIn("SYNTHETIC_CONFIG_VALUE", (self.bundle / "kafka" / filename).read_text())

    def test_filesystem_vm_wal_retains_exact_sizing_and_references(self):
        from native_terraform_ec2_bootstrap import prepared_kafka_inputs
        from native_terraform_package import render_package
        original = json.loads((self.source / "review.json").read_text())
        for wal, fs_type, throughput, count in (("efs", "EFS_PROVISIONED", 25, 1), ("fsx", "ONTAP_V2", 384, 2)):
            with self.subTest(wal=wal):
                manifest = json.loads(self.handoff.read_text())
                req = json.loads(json.dumps(self.request))
                ordinary_req = manifest["ordinary_request"]
                ordinary_req["wal"] = wal
                ordinary_req["availability_zones"] = 3
                ordinary_req["ordinary"]["efs_throughput"] = throughput if wal == "efs" else None
                req["features"]["walMode"] = "FSWAL"
                req["spec"]["networks"] = [{"zone": "us-east-1" + zone, "zoneId": "use1-az" + str(i+1),
                                          "subnet": "subnet-" + str(i+1)*8} for i, zone in enumerate("abc")]
                fs = {"fileSystemType": fs_type, "fileSystemCount": count,
                      "throughputMiBpsPerFileSystem": throughput, "securityGroups": ["sg-12345678"]}
                if wal == "efs":
                    fs["subnetIds"] = [row["subnet"] for row in req["spec"]["networks"]]
                req["spec"]["fileSystemForFsWal"] = fs
                storage = {"file_system_type": fs_type, "file_system_count": count,
                           "throughput_mibps_per_file_system": throughput}
                files = render_package(ordinary_req, binding=manifest["reviewed_target"], storage=storage)
                ordinary = json.loads(files["ordinary.auto.tfvars.json"])["ordinary"]
                result = prepared_kafka_inputs(req, original, "", ordinary)
                self.assertEqual(result["prepared_filesystem"]["security_groups"], ["sg-12345678"])
                self.assertEqual("subnet_ids" in result["prepared_filesystem"], wal == "efs")
                self.assertEqual(ordinary["compute_specs"]["file_system_param"], storage)
                req["spec"]["fileSystemForFsWal"]["fileSystemCount"] += 1
                with self.assertRaises(ValueError):
                    prepared_kafka_inputs(req, original, "", ordinary)

    def test_provider_gap_is_reported_before_output(self):
        import contextlib
        import io
        def update(req, manifest):
            req["spec"]["dnsZoneType"] = "PUBLIC"
            req["spec"].pop("dnsZone")
            manifest["native_unmapped"] = ["public_dns"]
        self._update_review(update)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.export(), 1)
        self.assertIn("public DNS", out.getvalue())
        self.assertFalse(self.bundle.exists())


class NativeCapabilityPresentationTests(unittest.TestCase):
    def test_unsupported_public_dns_and_managed_cidr_remain_selectable_in_both_languages(self):
        from flows import AWSWizard
        from i18n import use_language
        for lang in ("en", "zh-CN"):
            with self.subTest(lang=lang), use_language(lang):
                wizard = Mock()
                wizard.state = {"deploy_type": "IAAS", "console_mode": "new", "console_deploy": "IAAS",
                                "transport": ["plaintext"]}
                wizard.option.return_value = "public"
                AWSWizard.dns_mode(wizard)
                options = dict(wizard.option.call_args.args[1])
                self.assertEqual(set(options), {"private", "public"})
                self.assertEqual(wizard.state["dns_mode"], "public")
                self.assertIn("不支持" if lang == "zh-CN" else "Not supported", options["public"])
                wizard.option.return_value = "managed"
                wizard.manual_enabled.return_value = False
                wizard.state["dns_mode"] = "private"
                wizard.state["data_bucket"] = "fixture-bucket"
                with patch("resources.sg_rules", return_value=[]):
                    self.assertEqual(AWSWizard.security_group(wizard), [])
                options = dict(wizard.option.call_args.args[1])
                self.assertEqual(set(options), {"terraform", "managed", "existing"})
                self.assertEqual(wizard.option.call_args.args[1][0][0], "terraform")
                self.assertIn("不支持" if lang == "zh-CN" else "Not supported", options["managed"])
                wizard.confirm_deferred_permissions.assert_called_once()
