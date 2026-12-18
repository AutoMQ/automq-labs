"""Offline tests for real ordinary field shapes, not executable configuration."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from native_terraform_config import (OrdinaryParameters, compile_ordinary, assess_configuration_preflight,
                                      render_configuration_review, verify_configuration_review)
from native_terraform_preflight import render_preflight_review, verify_preflight_review
from native_terraform_review import ReviewIntent
from test_native_terraform_preflight import PATHS, ready_observations
from test_native_terraform_review import fixture_v2


def intent(mode="new_console", platform="ec2", language="en", **kwargs):
    return ReviewIntent.from_fixture(fixture_v2(mode, platform, language, **kwargs))


SAMPLE = OrdinaryParameters("fixture-kafka", "5.5.16", 6, "m7g.xlarge", True)


class CompileTests(unittest.TestCase):
    def test_all_five_paths_exact_requested_values(self):
        for mode, platform in PATHS:
            with self.subTest(mode=mode, platform=platform):
                plan = compile_ordinary(intent(mode, platform), SAMPLE)
                self.assertEqual(plan["ordinary_request"], SAMPLE.as_dict())
                self.assertEqual(plan["execution_status"], "not_executable")
                native = plan["native_fragment"]
                if mode == "direct_eks":
                    self.assertEqual(native["chart_values"]["controller"]["replicas"], 3)
                    self.assertEqual(native["chart_values"]["broker"]["replicas"], 3)
                    self.assertIsNone(plan["example_inputs"])
                    self.assertIn("direct_schema_registry", plan["unmapped"])
                else:
                    self.assertEqual(native["version"], "5.5.16")
                    self.assertEqual(native["name"], "fixture-kafka")
                    self.assertEqual(native["compute_specs"]["reserved_node_count"], 6)
                    self.assertEqual(native["compute_specs"]["instance_types"], ["m7g.xlarge"])
                    self.assertIs(native["features"]["schema_registry_enabled"], True)
                    self.assertEqual(plan["example_inputs"]["automq_version"], "5.5.16")
                    if platform == "ec2":
                        self.assertIn("ec2_example_node_count", plan["unmapped"])
                        self.assertNotIn("instance_node_count", plan["example_inputs"])
                    else:
                        self.assertEqual(plan["example_inputs"]["instance_node_count"], 6)
                        self.assertIn("eks_example_schema_registry", plan["unmapped"])

    def test_wal_no_default_substitution(self):
        for mode, platform in (("new_console", "ec2"), ("existing_console", "ec2")):
            f = intent(mode, platform, wal="fsx")
            plan = compile_ordinary(f, SAMPLE)
            self.assertEqual(plan["native_fragment"]["compute_specs"]["file_system_param"]["file_system_type"], "ONTAP_V2")
            self.assertNotIn("wal_mode", plan["example_inputs"])
            self.assertIn("ec2_example_fsx", plan["unmapped"])
        plan = compile_ordinary(intent("existing_console", "eks", wal="efs"), SAMPLE)
        self.assertEqual(plan["native_fragment"]["features"]["wal_mode"], "FSWAL")
        self.assertNotIn("wal_mode", plan["example_inputs"])
        self.assertIn("eks_example_wal", plan["unmapped"])
        self.assertIn("efs_throughput_required", plan["unmapped"])
        self.assertNotIn("throughput_mibps_per_file_system", plan["native_fragment"]["compute_specs"]["file_system_param"])
        plan = compile_ordinary(intent(wal="efs"), replace(SAMPLE, efs_throughput=42))
        self.assertEqual(plan["example_inputs"]["efs_wal_throughput_mibps_per_file_system"], 42)
        self.assertEqual(plan["native_fragment"]["compute_specs"]["file_system_param"]["throughput_mibps_per_file_system"], 42)

    def test_strict_input_and_no_sensitive_field_echo(self):
        for fields in ({"node_count": True}, {"node_count": 2}, {"node_count": 101},
                       {"version": "8.4.13"}, {"instance_type": "arbitrary secret"},
                       {"name": "bad name"}, {"schema_registry": 1}, {"efs_throughput": 0}):
            with self.assertRaises(ValueError):
                replace(SAMPLE, **fields)
        with self.assertRaises(ValueError):
            compile_ordinary(intent(wal="s3"), replace(SAMPLE, efs_throughput=10))
        with self.assertRaises(ValueError) as caught:
            OrdinaryParameters.from_dict(dict(SAMPLE.as_dict(), raw_secret="SYNTHETIC_MARKER"))
        self.assertNotIn("SYNTHETIC_MARKER", str(caught.exception))

    def test_deterministic_bilingual_bundle_and_local_handoff_identity(self):
        for mode, platform in PATHS:
            pairs = []
            for language in ("en", "zh-CN"):
                obj = intent(mode, platform, language)
                bundle = render_configuration_review(obj, SAMPLE)
                self.assertTrue(verify_configuration_review(bundle))
                self.assertEqual(bundle, render_configuration_review(obj, SAMPLE))
                manifest = json.loads(bundle["manifest.json"])
                self.assertEqual(manifest["execution_status"], "not_executable")
                self.assertEqual(manifest["schema_version"], 4)
                self.assertEqual(assess_configuration_preflight(bundle, {})["status"], "unknown")
                check = assess_configuration_preflight(bundle, ready_observations(obj))
                self.assertTrue(check["local_metadata_ready"])
                self.assertFalse(check["execution_available"])
                screen = json.loads(bundle["review/presentation.json"])
                self.assertEqual(screen["ordinary_configuration"]["parameters"], SAMPLE.as_dict())
                self.assertEqual(manifest["prerequisites"], json.loads(bundle["terraform/prerequisites.json"]))
                for doc in ("README.md", "OPERATIONS.md"):
                    self.assertIn("terraform/ordinary-config.json", bundle[doc])
                self.assertFalse(any(name.endswith((".tf", ".tf.json", ".tfvars", ".sh")) for name in bundle))
                original = render_preflight_review(obj)
                self.assertTrue(verify_preflight_review(original))
                self.assertRaises(ValueError, verify_configuration_review, original)
                self.assertRaises(ValueError, verify_preflight_review, bundle)
                pairs.append(bundle)
            self.assertEqual(pairs[0]["terraform/ordinary-config.json"], pairs[1]["terraform/ordinary-config.json"])
            self.assertEqual(json.loads(pairs[0]["manifest.json"])["intent_id"],
                             json.loads(pairs[1]["manifest.json"])["intent_id"])
            self.assertNotEqual(json.loads(pairs[0]["manifest.json"])["intent_id"],
                                json.loads(render_configuration_review(intent(mode, platform), replace(SAMPLE, node_count=7))["manifest.json"])["intent_id"])

    def test_tampered_or_missing_fragments_rejected(self):
        bundle = render_configuration_review(intent(), SAMPLE)
        for name in ("terraform/ordinary-input.json", "terraform/ordinary-config.json", "manifest.json"):
            changed = dict(bundle)
            changed[name] += " "
            self.assertRaises(ValueError, verify_configuration_review, changed)
            del changed[name]
            self.assertRaises(ValueError, verify_configuration_review, changed)

    def test_no_io_or_execution(self):
        obj = intent()
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            self.assertTrue(verify_configuration_review(render_configuration_review(obj, SAMPLE)))
