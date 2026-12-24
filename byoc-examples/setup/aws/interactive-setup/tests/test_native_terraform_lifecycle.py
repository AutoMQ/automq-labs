"""Offline tests of actual lifecycle orchestration; fake Terraform only."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import setup
from native_terraform_lifecycle import CONTROL, JOURNAL, lifecycle, NativeError, validate_plan
from native_terraform_package import render_package
from test_native_terraform_handoff import request


def private(path, content):
    path.write_bytes(content)
    path.chmod(0o600)


def plan_json(address, action, **changes):
    plan = {"applyable": True, "errored": False, "complete": True,
            "resource_changes": [{"address": address, "mode": "managed", "change": {"actions": [action]}}]}
    if address == "aws_security_group.group":
        plan["checks"] = [{"status": "pass", "address": {"kind": "resource", "mode": "managed",
                           "name": "group", "type": "aws_security_group", "to_display": address}}]
    plan.update(changes)
    return json.dumps(plan).encode()


class FakeTerraform:
    def __init__(self, directory, address):
        self.directory, self.address = directory, address
        self.calls = []
        self.action = None
        self.fail_apply = False
        self.bad_plan = None
        self.mutate_on_plan = None
        self.state_list = address
        self.applied = []

    def __call__(self, args, timeout):
        self.calls.append(tuple(args))
        if args[0] == "plan":
            self.action = "delete" if "-destroy" in args else "create"
            path = next(Path(arg.split("=", 1)[1]) for arg in args if arg.startswith("-out="))
            private(path, self.action.encode())
            if self.mutate_on_plan:
                self.mutate_on_plan()
            return b""
        if args[0] == "show":
            action = Path(args[-1]).read_text()
            return self.bad_plan if self.bad_plan is not None else plan_json(self.address, action)
        if args[0] == "apply":
            journal = json.loads((self.directory / CONTROL / JOURNAL).read_text())
            assert journal["stage"] == "uncertain"
            self.applied.append(Path(args[-1]).read_text())
            if self.fail_apply:
                raise subprocess.TimeoutExpired("fake Terraform", timeout)
            self.state_list = self.address if self.applied[-1] == "create" else ""
            private(self.directory / "terraform.tfstate", b"synthetic-opaque-state-" + self.state_list.encode())
            return b""
        if args[:2] == ["state", "list"]:
            return self.state_list.encode()
        raise AssertionError(args)


class NativeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.directory = self.base / "native"
        self.directory.mkdir(mode=0o700)
        for name, text in render_package(request("existing_console", "ec2")).items():
            private(self.directory / name, text.encode())
        private(self.directory / ".terraform.lock.hcl", b"synthetic lock")
        self.vars = self.base / "prepared.json"
        private(self.vars, b'{"synthetic":"opaque"}')
        self.address = "automq_kafka_instance.kafka"
        self.runner = FakeTerraform(self.directory, self.address)
        self.ui = Mock()
        self.ui.confirm_dialog.return_value = True
        self.dependency = Mock(return_value=("metadata_matches", {}))

    def call(self, operation, *, preview=False, vars=None):
        return lifecycle(self.ui, self.directory, operation, vars or self.vars, preview=preview,
                         runner=self.runner, dependency_check=self.dependency)

    def journal(self):
        return json.loads((self.directory / CONTROL / JOURNAL).read_text())

    def test_preview_resume_install_and_destroy_exact_owned_state(self):
        self.assertEqual(self.call("deploy", preview=True), 0)
        saved = self.journal()
        self.assertEqual(saved["stage"], "planned_create")
        self.assertEqual(self.runner.applied, [])
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.runner.applied, ["create"])
        self.assertEqual(self.journal()["stage"], "installed")
        self.assertEqual(sum(call[0] == "plan" for call in self.runner.calls), 1)
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.call("uninstall", preview=True), 0)
        self.assertEqual(self.journal()["stage"], "planned_destroy")
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.runner.applied, ["create", "delete"])
        self.assertEqual(self.journal()["stage"], "destroyed")
        self.assertEqual(self.call("uninstall"), 1)

    def test_decline_and_dependency_failure_never_execute(self):
        self.dependency.return_value = ("dependency_unprepared", {})
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.runner.calls, [])
        self.dependency.return_value = ("metadata_matches", {})
        self.ui.confirm_dialog.return_value = False
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.runner.calls, [])
        self.ui.confirm_dialog.side_effect = [True, False]
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.journal()["stage"], "planned_create")
        self.assertEqual(self.runner.applied, [])

    def test_only_explicit_route53_connect_timeout_is_classified(self):
        from native_terraform_lifecycle import _runner, Route53ConnectTimeout, route53_connect_timeout
        for unrelated in (b'AccessDenied route53.amazonaws.com:443',
                          b'connect timed out for ec2.amazonaws.com:443',
                          b'route53.amazonaws.com:443 read timed out',
                          b'route53.amazonaws.com:4430 connect timed out',
                          b'route53.amazonaws.com:443\nother endpoint connection timeout'):
            self.assertFalse(route53_connect_timeout(unrelated))
        folder = self.base / 'kafka'
        folder.mkdir()
        with patch('shutil.which', return_value='/fixture'), patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 1, b'', stderr=(
                b'Connect to route53.amazonaws.com:443 failed: connect timed out OPAQUE'))
            execute = _runner(folder, folder)
            with self.assertRaises(Route53ConnectTimeout) as failure:
                execute(['apply'], 30)
            self.assertNotIn('OPAQUE', str(failure.exception))
            with self.assertRaises(NativeError) as other:
                execute(['plan'], 30)
            self.assertNotIsInstance(other.exception, Route53ConnectTimeout)

    def test_failed_apply_is_uncertain_and_no_retries_or_delete(self):
        self.runner.fail_apply = True
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.journal()["stage"], "uncertain")
        calls = list(self.runner.calls)
        for op in ("deploy", "resume", "uninstall", "status"):
            self.assertEqual(self.call(op), 1)
        self.assertEqual(self.runner.calls, calls)

    def test_changed_vars_lock_state_and_plan_fail_closed(self):
        self.assertEqual(self.call("deploy", preview=True), 0)
        saved = self.journal()
        plan = self.directory / CONTROL / saved["plan_file"]
        private(plan, b"changed")
        self.assertEqual(self.call("resume"), 1)
        private(plan, b"create")
        private(self.vars, b"changed")
        self.assertEqual(self.call("resume"), 1)
        private(self.vars, b'{"synthetic":"opaque"}')
        private(self.directory / ".terraform.lock.hcl", b"changed")
        self.assertEqual(self.call("resume"), 1)
        private(self.directory / ".terraform.lock.hcl", b"synthetic lock")
        private(self.directory / "terraform.tfstate", b"unexpected")
        self.assertEqual(self.call("resume"), 1)
        self.assertEqual(self.runner.applied, [])

    def test_no_unowned_state_or_additional_configuration(self):
        private(self.directory / "terraform.tfstate", b"foreign")
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.runner.calls, [])
        (self.directory / "terraform.tfstate").unlink()
        private(self.directory / "extra.tf.json", b"{}")
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.runner.calls, [])

    def test_plan_rejects_unknown_replacement_other_resource_and_drift(self):
        base = plan_json(self.address, "create")
        validate_plan(base, self.address, "create")
        bad = [plan_json("other.resource", "create"), plan_json(self.address, "delete"),
               plan_json(self.address, "create", resource_drift=[{}]),
               plan_json(self.address, "create", checks=[{"status": "unknown"}]),
               plan_json(self.address, "create", complete=False),
               plan_json(self.address, "create", checks=[dict(status="pass", instances=[dict(status="unknown")])]),
               plan_json(self.address, "create", diagnostics=[{}]),
               plan_json(self.address, "create", action_invocations=[{}]),
               plan_json(self.address, "create", resource_changes=[{"address": self.address, "mode": "managed", "change": {"actions": ["delete", "create"]}}])]
        for candidate in bad:
            with self.subTest(candidate=candidate), self.assertRaises(NativeError):
                validate_plan(candidate, self.address, "create")
        self.runner.bad_plan = bad[0]
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.runner.applied, [])

    def test_mutation_during_plan_not_reviewed(self):
        self.runner.mutate_on_plan = lambda: private(self.vars, b"changed")
        self.assertEqual(self.call("deploy"), 1)
        self.assertEqual(self.runner.applied, [])
        self.assertFalse((self.directory / CONTROL / JOURNAL).exists())

    def test_standalone_native_tls_state_acknowledgement_is_bound_and_not_repeated(self):
        private(self.vars, b'{"prepared_features":{"security":{"private_key":"SYNTHETIC_PRIVATE_KEY"}}}')
        self.ui.confirm_dialog.side_effect = [True, False]
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("SYNTHETIC_PRIVATE_KEY", str(self.ui.mock_calls))
        self.ui.confirm_dialog.side_effect = None
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.call("deploy", preview=True), 0)
        consent = list((self.directory / CONTROL).glob("sensitive-state-consent-*.json"))
        self.assertEqual(len(consent), 1)
        self.assertEqual(consent[0].stat().st_mode & 0o777, 0o600)
        self.ui.reset_mock()
        self.ui.confirm_dialog.return_value = True
        self.assertEqual(self.call("resume"), 0)
        self.assertEqual(self.ui.confirm_dialog.call_count, 2)
        self.assertNotIn("SYNTHETIC_PRIVATE_KEY", consent[0].read_text())

    def test_changed_vars_after_install_cannot_destroy(self):
        self.assertEqual(self.call("deploy"), 0)
        private(self.vars, b"changed")
        self.assertEqual(self.call("uninstall"), 1)
        self.assertEqual(self.runner.applied, ["create"])

    def test_real_cli_dispatch(self):
        with patch("native_terraform_lifecycle.lifecycle", return_value=0) as call, patch("setup.run_setup", side_effect=AssertionError("legacy execution")):
            self.assertEqual(setup.main(["--ui", "plain", "--terraform-native-uninstall", str(self.directory),
                                         "--terraform-vars", str(self.vars), "--preview"]), 0)
            self.assertEqual(call.call_args.args[2], "uninstall")
            self.assertTrue(call.call_args.kwargs["preview"])


    def test_actual_runner_makes_generated_plan_private_without_mutating_process_umask(self):
        import os
        from native_terraform_lifecycle import _runner, _control
        executable = self.base / "terraform"
        executable.write_text("#!/bin/sh\nprintf synthetic > \"$1\"\n")
        executable.chmod(0o700)
        plan = self.directory / "test-plan"
        old = os.umask(0o022)
        try:
            with patch("native_terraform_lifecycle.shutil.which", return_value=str(executable)):
                _runner(self.directory, _control(self.directory))([str(plan)], 5)
            self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
            observed = os.umask(0o022)
            self.assertEqual(observed, 0o022)
        finally:
            os.umask(old)

    def test_console_helm_phase_uses_same_lifecycle_without_extra_ownership(self):
        from native_terraform_console_package import render_console_helm_package
        stage = {"artifact_directory": ".", "kube_context": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
                 "namespace": "fixture", "chart_version": "1.2.3", "image_repository": "registry.example/console",
                 "image_tag": "8.4.13", "values_sha256": "1" * 64, "chart_files": {"Chart.yaml": "2" * 64}}
        for name, text in render_console_helm_package(stage).items():
            private(self.directory / name, text.encode())
        self.runner = FakeTerraform(self.directory, "helm_release.console")
        self.assertEqual(self.call("deploy"), 0)
        self.assertEqual(self.journal()["address"], "helm_release.console")
        self.assertEqual(self.call("uninstall"), 0)
        self.assertEqual(self.runner.applied, ["create", "delete"])
