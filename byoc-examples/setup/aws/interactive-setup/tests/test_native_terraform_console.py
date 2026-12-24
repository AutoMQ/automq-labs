"""Standalone synthetic Console review tests; no live module execution."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

from native_terraform_console import (ConsoleRequest, PATHS, CHART_VERSION, compile_console,
                                       render_console_review, verify_console_review)


def request(mode, platform, language="en"):
    if mode != "new_console":
        return ConsoleRequest(mode, platform, language)
    if platform == "ec2":
        return ConsoleRequest(mode, platform, language, "8.4.13", "fixture-console", "t3.xlarge")
    return ConsoleRequest(mode, platform, language, "8.4.13", chart_version=CHART_VERSION)


class ConsoleReviewTests(unittest.TestCase):
    def test_ec2_preserves_explicit_values(self):
        result = compile_console(request("new_console", "ec2"))
        self.assertEqual(result["configuration"], {
            "console_image": "automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws",
            "name_prefix": "fixture-console", "console_instance_type": "t3.xlarge"})
        self.assertEqual(result["source_reference"]["revision"], "9a5ed7cb3d2deba57b2945d1af6a52db3c09dd4a")
        self.assertIn("console_release_availability", result["unmapped"])
        self.assertEqual({d["id"] for d in result["dependencies"] if d["kind"] == "provider"},
                         {"hashicorp/aws", "hashicorp/http", "hashicorp/random"})
        self.assertTrue(all(d["local_status"] == "unknown" for d in result["dependencies"]))

    def test_missing_ec2_values_never_default(self):
        result = compile_console(ConsoleRequest("new_console", "ec2"))
        self.assertEqual(result["configuration"], {})
        self.assertIn("console_release_unknown", result["unmapped"])
        self.assertIn("ec2_name_prefix_unknown", result["unmapped"])
        self.assertIn("ec2_instance_type_unknown", result["unmapped"])
        self.assertEqual(next(d for d in result["dependencies"] if d["id"] == "console_image")["constraint"], "unresolved")

    def test_eks_explicit_chart_and_mismatch(self):
        obj = request("new_console", "eks")
        result = compile_console(obj)
        self.assertEqual(result["configuration"]["console_image"],
                         "automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws")
        self.assertEqual(result["chart"]["status"], "source_pin_matches")
        self.assertEqual(result["source_reference"]["revision"], "02fc745fe944927d5e94c1a27c760c496887b170")
        self.assertEqual({d["id"] for d in result["dependencies"] if d["kind"] == "provider"},
                         {"hashicorp/kubernetes", "hashicorp/helm"})
        self.assertEqual(result["execution_status"], "not_executable")
        for version, status, gap in ((None, "unknown", "chart_version_unknown"),
                                     ("8.4.0", "version_mismatch", "chart_version_mismatch")):
            changed = compile_console(replace(obj, chart_version=version))
            self.assertEqual(changed["chart"]["requested_version"], version)
            self.assertEqual(changed["chart"]["status"], status)
            self.assertIn(gap, changed["unmapped"])
            self.assertNotIn("chart_version", changed["configuration"])
        changed = compile_console(replace(obj, name_prefix="fixture-console", instance_type="t3.xlarge"))
        self.assertIn("eks_name_prefix_unmapped", changed["unmapped"])
        self.assertIn("eks_instance_type_unmapped", changed["unmapped"])
        self.assertNotIn("console_instance_type", changed["configuration"])

    def test_existing_and_direct_no_new_console(self):
        for mode, platform in PATHS:
            if mode == "new_console":
                continue
            obj = request(mode, platform)
            result = compile_console(obj)
            self.assertEqual(result["status"], "not_applicable")
            self.assertIsNone(result["configuration"])
            self.assertEqual(result["dependencies"], [])
            with self.assertRaises(ValueError):
                replace(obj, release="8.4.13")

    def test_input_rejections_without_raw_echo(self):
        obj = request("new_console", "ec2")
        for change in ({"release": "latest"}, {"release": "5.5.16"}, {"name_prefix": "Upper Case"},
                       {"instance_type": "SYNTHETIC_PRIVATE_MARKER"}, {"chart_version": "8.3.28"},
                       {"language": "unknown"}, {"mode": "invalid"}):
            with self.assertRaises(ValueError) as caught:
                replace(obj, **change)
            self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            ConsoleRequest.from_dict(dict(obj.as_dict(), secret="SYNTHETIC_PRIVATE_MARKER"))
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", str(caught.exception))

    def test_all_five_modes_dual_languages_and_canonical_bundle(self):
        for mode, platform in PATHS:
            results = []
            for language in ("en", "zh-CN"):
                obj = request(mode, platform, language)
                bundle = render_console_review(obj)
                self.assertTrue(verify_console_review(bundle))
                self.assertEqual(bundle, render_console_review(obj))
                self.assertFalse(any(p.endswith((".tf", ".tf.json", ".sh", ".tfvars")) for p in bundle))
                manifest = json.loads(bundle["manifest.json"])
                self.assertEqual(manifest["execution_status"], "not_executable")
                self.assertEqual(manifest["dependencies"], json.loads(bundle["console-config.json"])["dependencies"])
                for doc in ("README.md", "OPERATIONS.md"):
                    self.assertIn("console-config.json", bundle[doc])
                    self.assertIn("候选依赖" if language == "zh-CN" else "Candidate dependencies", bundle[doc])
                for name in bundle:
                    self.assertRaises(ValueError, verify_console_review, dict(bundle, **{name: bundle[name] + " "}))
                results.append(bundle)
            self.assertEqual(results[0]["console-config.json"], results[1]["console-config.json"])
            self.assertEqual(json.loads(results[0]["manifest.json"])["intent_id"],
                             json.loads(results[1]["manifest.json"])["intent_id"])

    def test_pure_no_file_process_network(self):
        obj = request("new_console", "eks")
        with patch("builtins.open", side_effect=AssertionError("unexpected file")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected process")), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            self.assertTrue(verify_console_review(render_console_review(obj)))
