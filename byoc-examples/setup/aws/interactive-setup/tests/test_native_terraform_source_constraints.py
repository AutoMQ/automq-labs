"""Fixed source ordinary constraint comparison, no runtime operations."""
import json
import unittest
from unittest.mock import patch

from native_terraform_source_constraints import review_source_constraints, _comparison
from test_native_terraform_unified import bundle, PATHS


class SourceConstraintTests(unittest.TestCase):
    def test_actual_auto_mq_example_pins_conflict_with_candidate(self):
        for mode, platform in PATHS[:-1]:
            report = review_source_constraints(bundle(mode, platform))
            rows = [r for r in report["checks"] if r["id"] == "automq/automq"]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["source_constraint"], "= 0.4.6" if platform == "ec2" else "= 0.4.8")
            self.assertEqual(row["candidate_constraint"], {"pin": "0.4.10"})
            self.assertEqual(row["status"], "conflict")
            self.assertIsNone(row["intersection"])
            self.assertEqual(report["status"], "source_conflict")
            self.assertFalse(report["execution_available"])

    def test_no_fake_required_source_only_dependencies(self):
        existing = review_source_constraints(bundle("existing_console", "ec2"))
        http = [r for r in existing["checks"] if r["id"] == "hashicorp/http"]
        self.assertTrue(http)
        self.assertTrue(all(r["status"] == "source_only" and r["candidate_constraint"] is None for r in http))
        new = review_source_constraints(bundle("new_console", "eks"))
        tls = next(r for r in new["checks"] if r["id"] == "hashicorp/tls")
        self.assertEqual(tls["source_constraint"], "= 4.1.0")
        self.assertEqual(tls["status"], "source_only")

    def test_direct_mode_no_automq_or_native_helm_assertion(self):
        result = review_source_constraints(bundle("direct_eks", "eks"))
        self.assertFalse(any(r["id"] == "automq/automq" for r in result["checks"]))
        self.assertTrue(any(r["status"] == "legacy_chart_reference" for r in result["non_root_references"]))
        self.assertEqual(result["runtime_compatibility"], "unverified")
        self.assertEqual(result["native_dependency_graph"], "unresolved")
        self.assertFalse(result["execution_available"])

    def test_merge_overlap_not_runtime_compatibility(self):
        row = next(r for r in review_source_constraints(bundle())["checks"] if r["id"] == "terraform")
        self.assertEqual(row["status"], "overlap")
        self.assertEqual(row["intersection"], {"minimum":"1.9.0","maximum":"2.0.0"})
        self.assertEqual(_comparison("hashicorp/aws", "provider", "unsupported",
                                     {"kind":"provider","constraint_status":"combined",
                                      "effective_constraint":{"pin":"6.13.0"}}), ("unresolved", None))

    def test_all_modes_bilingual_source_refs_and_immutable_bundle(self):
        for mode, platform in PATHS:
            files = bundle(mode, platform)
            before = dict(files)
            en = review_source_constraints(files)
            zh = review_source_constraints(files, "zh-CN")
            self.assertEqual(en["intent_id"], json.loads(files["manifest.json"])["intent_id"])
            self.assertEqual([(r["source_file"],r["source_line"],r["status"]) for r in en["checks"]],
                             [(r["source_file"],r["source_line"],r["status"]) for r in zh["checks"]])
            self.assertNotEqual(en["checks"][0]["message"],zh["checks"][0]["message"])
            self.assertEqual(files,before)

    def test_tampered_bundle_rejected_and_no_io(self):
        files = bundle()
        with self.assertRaises(ValueError):
            review_source_constraints(dict(files, **{"manifest.json":files["manifest.json"]+" "}))
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            self.assertFalse(review_source_constraints(files)["execution_available"])
