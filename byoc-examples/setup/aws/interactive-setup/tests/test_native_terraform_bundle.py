"""Actual bundle export/dispatch and ordered lifecycle with synthetic Terraform."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import setup
from native_terraform_bundle import bundle_lifecycle, MARKER
from native_terraform_lifecycle import lifecycle
from test_native_terraform_handoff import request
from test_native_terraform_lifecycle import FakeTerraform, private


class NativeBundleTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bundle = self.root / "bundle"
        self.review = self.root / "manifest.json"
        self.console_vars = self.root / "console.json"
        self.kafka_vars = self.root / "kafka.json"
        private(self.console_vars, b"{}")
        private(self.kafka_vars, b"{}")
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.invocations = []

    def export(self, mode="new_console", platform="eks"):
        data = {"schema_version": 1, "kind": "ordinary-terraform-handoff", "execution_status": "not_executable",
                "input_source": "wizard_review", "mode": mode, "platform": platform,
                "ordinary_request": request(mode, platform)}
        if mode == "new_console" and platform == "eks":
            data["reviewed_console_stage"] = {
                "artifact_directory": ".", "kube_context": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
                "namespace": "fixture", "chart_version": "1.2.3", "image_repository": "registry.example/console",
                "image_tag": "8.4.13", "values_sha256": "1" * 64, "chart_files": {"Chart.yaml": "2" * 64}}
        if mode == "direct_eks":
            data["ordinary_request"]["ordinary"]["schema_registry"] = None
            data["reviewed_target"] = {"kube_context": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
                                       "namespace": "fixture", "reviewed_values_sha256": "1" * 64}
        private(self.review, json.dumps(data).encode())
        with patch("setup.run_setup", side_effect=AssertionError("legacy entry")):
            return setup.main(["--ui", "plain", "--terraform-native-bundle", str(self.bundle),
                               "--terraform-input", str(self.review)])

    def prepare(self):
        self.runners = {}
        stages = json.loads((self.bundle / "bundle.json").read_text())["stages"]
        for row in stages:
            name = row["name"]
            directory = self.bundle / name
            address = json.loads((directory / "manifest.json").read_text())["owned_resource"]
            private(directory / ".terraform.lock.hcl", b"synthetic lock")
            self.runners[name] = FakeTerraform(directory, address)

    def invoke(self, ui, directory, operation, variables, **kwargs):
        self.invocations.append((directory.name, operation))
        return lifecycle(ui, directory, operation, variables, runner=self.runners[directory.name],
                         dependency_check=lambda _: ("metadata_matches", {}), **kwargs)

    def call(self, operation, **kwargs):
        return bundle_lifecycle(self.ui, self.bundle, operation, self.kafka_vars,
                                console_variables=self.console_vars if "console" in self.runners else None,
                                invoke=self.invoke, **kwargs)

    def test_ordered_install_preview_resume_and_reverse_uninstall(self):
        self.assertEqual(self.export(), 0)
        self.prepare()
        self.assertEqual(self.call("deploy", preview=True), 0)
        self.assertEqual(self.invocations, [("console", "deploy")])
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.invocations, [("console", "deploy"), ("console", "resume"), ("kafka", "deploy")])
        self.assertEqual(self.call("status"), 0)
        self.assertEqual(self.call("uninstall", preview=True), 0)
        self.assertEqual(self.invocations[-1], ("kafka", "uninstall"))
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.call("uninstall"), 0)
        self.assertEqual(self.invocations[-1], ("console", "uninstall"))
        self.assertEqual(self.runners["console"].applied, ["create", "delete"])
        self.assertEqual(self.runners["kafka"].applied, ["create", "delete"])

    def test_cancel_and_uncertain_stop_without_advancing(self):
        self.assertEqual(self.export(), 0)
        self.prepare()
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.invocations, [("console", "deploy")])
        self.ui.confirm_dialog.return_value = True
        self.runners["console"].fail_apply = True
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.call("uninstall"), 1)
        self.assertFalse(self.runners["kafka"].calls)

    def test_ambiguous_manifest_is_rejected_before_any_stage(self):
        self.assertEqual(self.export(), 0)
        self.prepare()
        manifest = self.bundle / 'bundle.json'
        manifest.write_text('{"mode":"existing_console",' + manifest.read_text().lstrip()[1:])
        self.assertEqual(self.call('deploy'), 1)
        self.assertFalse(self.invocations)

    def test_stage_cannot_be_executed_outside_bundle_or_after_tamper(self):
        self.assertEqual(self.export(), 0)
        self.prepare()
        self.assertEqual(lifecycle(self.ui, self.bundle / "kafka", "deploy", self.kafka_vars,
                                   runner=self.runners["kafka"]), 1)
        self.assertFalse(self.runners["kafka"].calls)
        private(self.bundle / "kafka" / "README.md", b"changed")
        self.assertEqual(self.call("deploy"), 1)
        self.assertFalse(self.invocations)

    def test_single_stage_existing_console_and_direct_eks(self):
        for mode, platform in (("existing_console", "ec2"), ("direct_eks", "eks")):
            with self.subTest(mode=mode):
                self.bundle = self.root / mode
                self.assertEqual(self.export(mode, platform), 0)
                self.prepare()
                self.invocations.clear()
                self.assertEqual(self.call("deploy"), 0)
                self.assertEqual(self.call("uninstall"), 0)
                self.assertEqual(self.invocations, [("kafka", "deploy"), ("kafka", "uninstall")])

    def test_unsupported_new_ec2_console_cannot_fabricate_bundle(self):
        self.assertEqual(self.export("new_console", "ec2"), 1)
        self.assertFalse(self.bundle.exists())

    def test_actual_cli_dispatch_bundle(self):
        self.assertEqual(self.export(), 0)
        with patch("native_terraform_bundle.bundle_lifecycle", return_value=0) as call:
            result = setup.main(["--ui", "plain", "--terraform-native-deploy", str(self.bundle),
                                 "--terraform-vars", str(self.kafka_vars), "--terraform-console-vars",
                                 str(self.console_vars), "--preview"])
        self.assertEqual(result, 0)
        self.assertEqual(call.call_args.args[1:3], (self.bundle, "deploy"))
        self.assertEqual(call.call_args.kwargs["console_variables"], self.console_vars)
        self.assertTrue(call.call_args.kwargs["preview"])
