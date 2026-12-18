"""Native root structure and actual product CLI; never invoke Terraform."""
from hashlib import sha256
import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import setup
from i18n import use_language
from native_terraform_handoff import make_handoff
from native_terraform_package import render_package
from test_native_terraform_handoff import request


class NativePackageTests(unittest.TestCase):
    def test_console_phases_exact_ordinary_provider_resource(self):
        for mode in ("new_console", "existing_console"):
            for platform in ("ec2", "eks"):
                for wal in ("s3", "ebs"):
                    with self.subTest(mode=mode, platform=platform, wal=wal):
                        value = request(mode, platform, wal)
                        value["ordinary"]["node_count"] = 6
                        files = render_package(value)
                        root = json.loads(files["main.tf.json"])
                        var = json.loads(files["ordinary.auto.tfvars.json"])["ordinary"]
                        manifest = json.loads(files["manifest.json"])
                        self.assertEqual(set(root["resource"]), {"automq_kafka_instance"})
                        self.assertEqual(root["terraform"]["required_providers"]["automq"],
                                         {"source": "automq/automq", "version": "= 0.4.10"})
                        self.assertEqual(var["compute_specs"]["reserved_node_count"], 6)
                        self.assertEqual(var["compute_specs"]["instance_types"], ["m7g.xlarge"])
                        self.assertEqual(var["compute_specs"]["deploy_type"], "IAAS" if platform == "ec2" else "K8S")
                        self.assertEqual(var["features"]["wal_mode"], "S3WAL" if wal == "s3" else "EBSWAL")
                        self.assertNotIn("security", var["features"])
                        self.assertTrue(root["variable"]["prepared_features"]["sensitive"])
                        self.assertEqual(manifest["status"], "requires_prepared_target")
                        self.assertEqual(set(manifest["required_external_inputs"]),
                                         set(root["variable"]) - {"ordinary"})
                        self.assertFalse(any("default" in v for v in root["variable"].values()))
                        self.assertIn("var.prepared_features.security", files["main.tf.json"])
                        self.assertNotIn("local-exec", files["main.tf.json"])
                        self.assertNotIn("remote-exec", files["main.tf.json"])
                        self.assertNotIn("automq_byoc_secret_key", files["main.tf.json"])
                        for name, digest in manifest["file_sha256"].items():
                            self.assertEqual(sha256(files[name].encode()).hexdigest(), digest)

    def test_direct_helm_native_release_and_required_reviewed_input(self):
        for wal in ("ebs", "s3"):
            value = request("direct_eks", "eks", wal)
            value["ordinary"]["schema_registry"] = None
            files = render_package(value)
            root = json.loads(files["main.tf.json"])
            self.assertEqual(set(root["resource"]), {"helm_release"})
            resource = root["resource"]["helm_release"]["kafka"]
            self.assertFalse(resource["create_namespace"])
            self.assertTrue(resource["wait"])
            self.assertEqual(resource["timeout"], 900)
            self.assertEqual(resource["chart"], "automq-software-chart")
            self.assertEqual(resource["values"], ["${sensitive(file(var.reviewed_values_path))}"])
            self.assertIn("filesha256(var.reviewed_values_path)", files["main.tf.json"])
            self.assertIn("var.kube_context", files["main.tf.json"])
            self.assertFalse(any("default" in v for v in root["variable"].values()))

    def test_unsupported_values_cannot_generate_native_package(self):
        for value in (request(wal="fsx"), request(wal="efs", zones=3),
                      request(wal="ebs", zones=3),
                      request("direct_eks", "eks")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                render_package(value)

    def test_actual_cli_reuses_saved_ordinary_manifest_both_languages(self):
        for lang in ("en", "zh-CN"):
            for mode, platform in (("new_console", "ec2"), ("existing_console", "ec2"),
                                   ("new_console", "eks"), ("existing_console", "eks"),
                                   ("direct_eks", "eks")):
                with self.subTest(lang=lang, mode=mode, platform=platform), TemporaryDirectory() as tmp, use_language(lang):
                    target, source = Path(tmp) / "native", Path(tmp) / "manifest.json"
                    value = request(mode, platform)
                    if mode == "direct_eks":
                        value["ordinary"]["schema_registry"] = None
                    handoff, _ = make_handoff(value, lang, reviewed=True)
                    source.write_text(handoff["manifest.json"])
                    args = ["--lang", lang, "--terraform-native-package", str(target),
                            "--terraform-input", str(source)]
                    with patch("setup.run_setup", side_effect=AssertionError("legacy workflow")), contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(setup.main(args), 0)
                        saved = {item.name: item.read_bytes() for item in target.iterdir()}
                        self.assertEqual(setup.main(args), 1)
                        self.assertEqual(saved, {item.name: item.read_bytes() for item in target.iterdir()})
                    self.assertIn("requires_prepared_target", saved["manifest.json"].decode())
                    self.assertIn("原生 Terraform" if lang == "zh-CN" else "Native Terraform", saved["README.md"].decode())

    def test_bad_manifest_and_invalid_arguments(self):
        with TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            source, target = Path(tmp) / "source", Path(tmp) / "target"
            source.write_text('{"kind":"unexpected","secret":"PRIVATE_MARKER"}')
            self.assertEqual(setup.main(["--terraform-native-package", str(target), "--terraform-input", str(source)]), 1)
            self.assertFalse(target.exists())
            with self.assertRaises(SystemExit):
                setup.main(["--terraform-native-package", str(target)])


    def test_review_target_binding_preserves_known_fields_without_defaults(self):
        value = request("existing_console", "ec2")
        files = render_package(value, {"environment_id": "env-fixture"})
        data = json.loads(files["ordinary.auto.tfvars.json"])
        self.assertEqual(data["environment_id"], "env-fixture")
        manifest = json.loads(files["manifest.json"])
        self.assertNotIn("environment_id", manifest["required_external_inputs"])
        self.assertIn("var.environment_id ==", files["main.tf.json"])
        value = request("direct_eks", "eks")
        value["ordinary"]["schema_registry"] = None
        with TemporaryDirectory() as folder:
            root = Path(folder)
            handoff = root / "terraform-ordinary-handoff"
            handoff.mkdir()
            helm = root / "helm"
            helm.mkdir()
            values = helm / "values.json"
            values.write_text("{}")
            ordinary, _ = make_handoff(value, "en", reviewed=True)
            manifest = json.loads(ordinary["manifest.json"])
            bound = {"namespace": "fixture", "kube_context": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
                     "reviewed_values_sha256": sha256(values.read_bytes()).hexdigest()}
            manifest["reviewed_target"] = bound
            source = handoff / "manifest.json"
            source.write_text(json.dumps(manifest))
            target = root / "native"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(setup.main(["--terraform-native-package", str(target), "--terraform-input", str(source)]), 0)
            auto = json.loads((target / "ordinary.auto.tfvars.json").read_text())
            self.assertEqual({key: auto[key] for key in bound}, bound)
            self.assertEqual(auto["reviewed_values_path"], str(values.resolve()))
            self.assertEqual(json.loads((target / "manifest.json").read_text())["required_external_inputs"], ["kubeconfig_path"])
            self.assertIn("var.kube_context ==", (target / "main.tf.json").read_text())
            manifest["reviewed_target"]["reviewed_values_path"] = "/synthetic-not-approved"
            source.write_text(json.dumps(manifest))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(setup.main(["--terraform-native-package", str(root / "invalid"), "--terraform-input", str(source)]), 1)
            self.assertFalse((root / "invalid").exists())


    def test_eks_wal_destroy_proves_only_original_filesystem_predicates(self):
        from native_ec2_removal import _verify_expressions
        from native_terraform_lifecycle import NativeError
        files = render_package(request("existing_console", "eks", "efs", 3), {"environment_id": "env-fixture"},
                               {"file_system_type": "EFS_PROVISIONED", "file_system_count": 1,
                                "throughput_mibps_per_file_system": 25})
        kafka = json.loads(files["main.tf.json"])["resource"]["automq_kafka_instance"]["kafka"]
        raw = files["ordinary.auto.tfvars.json"].encode()
        fs = dict(security_groups=["sg-12345678"], subnet_ids=["a", "b", "c"])
        _verify_expressions(kafka, raw, True, dict(prepared_filesystem=fs))
        for bad in (dict(fs, security_groups=[" "]), dict(fs, secret=True),
                    dict(fs, subnet_ids=["a", "b", "b"]), dict(fs, subnet_ids=["a", "b", ""])):
            with self.assertRaises(NativeError):
                _verify_expressions(kafka, raw, True, dict(prepared_filesystem=bad))
        check, = [c for c in kafka["lifecycle"]["precondition"] if "distinct(" in c["condition"]]
        check["condition"] = check["condition"].replace(">= 3", ">= 1")
        with self.assertRaises(NativeError):
            _verify_expressions(kafka, raw, True, dict(prepared_filesystem=fs))

    def test_filesystem_wal_uses_exact_reviewed_sizing_and_no_defaults(self):
        for platform, wal, count, throughput in (("ec2", "efs", 1, 25), ("ec2", "fsx", 2, 384), ("eks", "efs", 1, 25)):
            with self.subTest(platform=platform, wal=wal):
                value = request("existing_console", platform, wal, 3)
                storage = {"file_system_type": "EFS_PROVISIONED" if wal == "efs" else "ONTAP_V2",
                           "file_system_count": count, "throughput_mibps_per_file_system": throughput}
                files = render_package(value, {"environment_id": "env-fixture"}, storage)
                root = json.loads(files["main.tf.json"])
                auto = json.loads(files["ordinary.auto.tfvars.json"])
                self.assertEqual(auto["ordinary"]["compute_specs"]["file_system_param"], storage)
                self.assertEqual(auto["ordinary"]["features"]["wal_mode"], "FSWAL")
                self.assertIn("prepared_filesystem", root["variable"])
                self.assertNotIn("default", root["variable"]["prepared_filesystem"])
                self.assertIn("prepared_filesystem", json.loads(files["manifest.json"])["required_external_inputs"])
                self.assertIn("merge(var.ordinary.compute_specs.file_system_param, var.prepared_filesystem)", files["main.tf.json"])
                with self.assertRaises(ValueError):
                    render_package(value, {"environment_id": "env-fixture"}, {**storage, "file_system_count": 0})
                if wal == "efs":
                    with self.assertRaises(ValueError):
                        render_package(value, {"environment_id": "env-fixture"}, {**storage, "throughput_mibps_per_file_system": 26})
        with self.assertRaises(ValueError):
            render_package(request("existing_console", "eks", "fsx", 3), {"environment_id": "env-fixture"},
                           {"file_system_type": "ONTAP_V2", "file_system_count": 1, "throughput_mibps_per_file_system": 384})

    def test_direct_filesystem_root_requires_reviewed_claim_and_digest(self):
        binding = {"namespace": "fixture", "kube_context": "arn:aws:eks:us-east-1:123456789012:cluster/fixture",
                   "reviewed_values_sha256": "1" * 64}
        for wal, kind, throughput, config in (("efs", "EFS_PROVISIONED", 25, "iodepth=1"),
                                               ("fsx", "ONTAP_V2", 384, "iodepth=4")):
            value = request("direct_eks", "eks", wal, 3)
            value["ordinary"]["schema_registry"] = None
            storage = {"file_system_type": kind, "file_system_count": 1,
                       "throughput_mibps_per_file_system": throughput, "claim_name": "fixture-claim"}
            files = render_package(value, binding, storage)
            self.assertEqual(json.loads(files["ordinary.auto.tfvars.json"])["ordinary"]["reviewed_storage"], storage)
            self.assertIn(config, files["main.tf.json"])
            self.assertIn("var.ordinary.reviewed_storage.claim_name", files["main.tf.json"])
            self.assertEqual(set(json.loads(files["main.tf.json"])["resource"]), {"helm_release"})
            with self.assertRaises(ValueError):
                render_package(value, binding)
            with self.assertRaises(ValueError):
                render_package(value, binding, {**storage, "claim_name": "invalid/claim"})


    def test_console_review_metadata_and_security_choices_bound_without_material(self):
        metadata = {"description": "Reviewed test cluster", "tags": [{"name": "Team", "value": "platform"}]}
        choices = {"authentication_methods": ["sasl", "mtls"], "transit_encryption_modes": ["tls"],
                   "certificate_authority_required": True}
        files = render_package(request("existing_console", "ec2"), {"environment_id": "env-fixture"},
                               metadata=metadata, security_choices=choices)
        ordinary = json.loads(files["ordinary.auto.tfvars.json"])["ordinary"]
        self.assertEqual(ordinary["description"], metadata["description"])
        self.assertEqual(ordinary["tags"], {"Team": "platform"})
        self.assertNotIn("security", ordinary["features"])
        root = json.loads(files["main.tf.json"])["resource"]["automq_kafka_instance"]["kafka"]
        self.assertEqual(root["description"], "${var.ordinary.description}")
        self.assertEqual(root["tags"], "${var.ordinary.tags}")
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", "".join(files.values()))
        expressions = [row["condition"] for row in root["lifecycle"]["precondition"]]
        self.assertTrue(any("authentication_methods" in exp and '"mtls"' in exp for exp in expressions))
        self.assertTrue(any("certificate_chain" in exp and "private_key" in exp for exp in expressions))
        self.assertTrue(any("certificate_authority" in exp for exp in expressions))
        for invalid in ({"description": "x", "tags": []}, {"description": "", "tags": [{"name": "A", "value": "v"}, {"name": "A", "value": "w"}]}):
            with self.assertRaises(ValueError):
                render_package(request(), metadata=invalid)
        with self.assertRaises(ValueError):
            render_package(request(), security_choices={**choices, "certificate_authority_required": False})

    def test_native_export_rejects_unmapped_review_not_legacy_flow(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            ordinary, _ = make_handoff(request(), "en", reviewed=True)
            manifest = json.loads(ordinary["manifest.json"])
            manifest["native_unmapped"] = ["public_dns", "managed_inbound_rules", "metrics", "instance_configs"]
            source = root / "manifest.json"
            source.write_text(json.dumps(manifest))
            target = root / "native"
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(setup.main(["--lang", "zh-CN", "--terraform-native-package", str(target), "--terraform-input", str(source)]), 1)
            self.assertFalse(target.exists())
            self.assertIn("公网 DNS", output.getvalue())
            self.assertIn("托管入站规则", output.getvalue())
            self.assertIn("指标导出", output.getvalue())
            self.assertIn("自定义实例配置", output.getvalue())
