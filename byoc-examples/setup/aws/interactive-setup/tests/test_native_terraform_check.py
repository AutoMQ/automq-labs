import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

import setup
from native_terraform_package import render_package
from native_terraform_check import inspect_package, preflight, local_version
from test_native_terraform_handoff import request


def save(directory, mode="existing_console", platform="ec2"):
    value = request(mode, platform)
    if mode == "direct_eks":
        value["ordinary"]["schema_registry"] = None
    for name, data in render_package(value).items():
        (directory / name).write_text(data, encoding="utf-8")


def version(provider, selected, cli="1.9.8"):
    return json.dumps({"terraform_version": cli, "provider_selections": {"registry.terraform.io/" + provider: selected}})


def lock(provider, selected):
    return 'provider "registry.terraform.io/' + provider + '" {\n  version = "' + selected + '"\n}\n'


class NativeCheckTests(unittest.TestCase):
    def test_all_native_package_metadata_states(self):
        for mode, platform, provider, required in (("existing_console", "ec2", "automq/automq", "0.4.10"),
                                                     ("direct_eks", "eks", "hashicorp/helm", "2.17.0")):
            with TemporaryDirectory() as folder:
                root = Path(folder)
                save(root, mode, platform)
                self.assertEqual(inspect_package(root)[:2], (provider, required))
                self.assertEqual(preflight(root, query=lambda _: (False, None))[0], "not_installed")
                self.assertEqual(preflight(root, query=lambda _: (True, None))[0], "unknown")
                self.assertEqual(preflight(root, query=lambda _: (True, version(provider, required, "1.8.0")))[0], "version_mismatch")
                self.assertEqual(preflight(root, query=lambda _: (True, version(provider, required)))[0], "dependency_unprepared")
                target = root / ".terraform.lock.hcl"
                target.write_text("not a lock")
                self.assertEqual(preflight(root, query=lambda _: (True, version(provider, required)))[0], "metadata_invalid")
                target.write_text(lock(provider, "0.1.0"))
                self.assertEqual(preflight(root, query=lambda _: (True, version(provider, required)))[0], "version_mismatch")
                target.write_text(lock(provider, required))
                status, report = preflight(root, query=lambda _: (True, version(provider, required)))
                self.assertEqual(status, "metadata_matches")
                self.assertFalse(report["local_runtime_verified"])
                self.assertFalse(report["prepared_target_verified"])
                self.assertEqual(preflight(root, query=lambda _: (True, version(provider, "0.1.0")))[0], "version_mismatch")
                (root / "main.tf.json").write_text("{}")
                probe = Mock(side_effect=AssertionError("tampered root must not query"))
                self.assertEqual(preflight(root, query=probe)[0], "package_invalid")
                probe.assert_not_called()

    def test_only_version_query_with_clean_environment(self):
        with TemporaryDirectory() as folder, patch("native_terraform_check.shutil.which", return_value="/fake/terraform"), patch("native_terraform_check.subprocess.run") as run:
            run.return_value = Mock(returncode=0, stdout=b'{"terraform_version":"1.9.8"}')
            self.assertEqual(local_version(Path(folder)), (True, '{"terraform_version":"1.9.8"}'))
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/fake/terraform", "version", "-json"])
            self.assertEqual(kwargs["timeout"], 5)
            self.assertEqual(kwargs["env"]["CHECKPOINT_DISABLE"], "1")
            self.assertNotIn("AWS_ACCESS_KEY_ID", kwargs["env"])

    def test_real_cli_dispatch_no_old_execution(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as output:
            with patch("native_terraform_check.preflight", return_value=("metadata_matches", {"provider": "automq/automq", "required": "0.4.10"})), patch("setup.run_setup", side_effect=AssertionError("legacy entry")):
                self.assertEqual(setup.main(["--lang", "zh-CN", "--terraform-native-check", folder]), 0)
            self.assertIn("尚未核验", output.getvalue())


    def test_filesystem_package_local_check_retains_required_reference_input(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            value = request("existing_console", "eks", "efs", 3)
            storage = {"file_system_type": "EFS_PROVISIONED", "file_system_count": 1,
                       "throughput_mibps_per_file_system": 25}
            for name, data in render_package(value, {"environment_id": "env-fixture"}, storage).items():
                (root / name).write_text(data, encoding="utf-8")
            provider, required, external = inspect_package(root)
            self.assertIn("prepared_filesystem", external)
            self.assertNotIn("environment_id", external)
            status, report = preflight(root, query=lambda _: (False, None))
            self.assertEqual(status, "not_installed")
            self.assertIn("prepared_filesystem", report["required_external_inputs"])
