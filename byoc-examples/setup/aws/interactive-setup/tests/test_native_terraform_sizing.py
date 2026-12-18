"""Offline ordinary sizing parity, not actual capacity or runtime validation."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from native_terraform_sizing import review_workload_sizing
from software_deployment import sizing_values
from test_native_terraform_unified import bundle, PATHS


def fixture_spec(**changes):
    return dict({"type": "m7g.xlarge", "cpu": 4, "memoryGiB": 16,
                 "bandwidthMiBps": 240}, **changes)


class SizingReviewTests(unittest.TestCase):
    def test_direct_sizing_exact_source_parity(self):
        files = bundle("direct_eks", "eks")
        for spec in (fixture_spec(), fixture_spec(cpu=8, memoryGiB=64, bandwidthMiBps=1200.5),
                     fixture_spec(cpu=2, memoryGiB=7.5, bandwidthMiBps=13.25)):
            result = review_workload_sizing(files, spec)
            resources, env, config = sizing_values({"instance_spec": spec})
            derived = result["chart_sizing_fragment"]
            self.assertEqual(derived["controller"], {"resources": resources, "env": env})
            self.assertEqual(derived["broker"], {"resources": resources, "env": env})
            self.assertEqual(derived["instance_config_fragment"], config)
            self.assertEqual(result["status"], "source_mapped")
            self.assertEqual(result["runtime_compatibility"], "unverified")
            self.assertFalse(result["execution_available"])

    def test_missing_or_wrong_spec_never_uses_defaults(self):
        files = bundle("direct_eks", "eks")
        for spec, expected in ((None, "unknown"), ({"type": "m7g.xlarge", "cpu": 4}, "unknown"),
                               (fixture_spec(type="m7g.large"), "instance_mismatch"),
                               (fixture_spec(cpu=True), "invalid"), (fixture_spec(memoryGiB=float("nan")), "invalid"),
                               (fixture_spec(bandwidthMiBps=-1), "invalid"), (fixture_spec(cpu=0), "invalid"),
                               (fixture_spec(memoryGiB=10**1000), "invalid")):
            result = review_workload_sizing(files, spec)
            self.assertEqual(result["status"], expected)
            self.assertIsNone(result["chart_sizing_fragment"])
            self.assertFalse(result["execution_available"])
        self.assertEqual(review_workload_sizing(files, {"type": "m7g.xlarge", "cpu": 4})["missing_evidence"],
                         ["memoryGiB", "bandwidthMiBps"])

    def test_console_modes_no_unsupported_provider_sizing_mapping(self):
        for mode, platform in PATHS[:-1]:
            result = review_workload_sizing(bundle(mode, platform), fixture_spec())
            self.assertEqual(result["status"], "provider_mapping_unresolved")
            self.assertIsNone(result["chart_sizing_fragment"])
            self.assertEqual(result["requested"], {"instance_type": "m7g.xlarge", "node_count": 6})
            self.assertFalse(result["execution_available"])

    def test_bilingual_all_modes_and_immutable_package(self):
        for mode, platform in PATHS:
            files = bundle(mode, platform)
            before = deepcopy(files)
            en = review_workload_sizing(files, fixture_spec(), "en")
            zh = review_workload_sizing(files, fixture_spec(), "zh-CN")
            self.assertEqual(en["intent_id"], json.loads(files["manifest.json"])["intent_id"])
            self.assertNotEqual(en["message"], zh["message"])
            self.assertEqual(en["chart_sizing_fragment"], zh["chart_sizing_fragment"])
            self.assertEqual(files, before)

    def test_invalid_bundle_and_raw_evidence_rejected_without_echo(self):
        files = bundle("direct_eks", "eks")
        changed = dict(files, **{"manifest.json": files["manifest.json"] + " "})
        with self.assertRaises(ValueError):
            review_workload_sizing(changed, fixture_spec())
        result = review_workload_sizing(files, fixture_spec(extra="SYNTHETIC_PRIVATE_MARKER"))
        self.assertEqual(result["status"], "invalid")
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(result))

    def test_pure_adapter_no_file_process_network(self):
        files = bundle("direct_eks", "eks")
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            self.assertEqual(review_workload_sizing(files, fixture_spec())["status"], "source_mapped")
