"""Synthetic unified review presentation, no real UI or deployment."""
import json
import unittest
from unittest.mock import patch

from native_terraform_presentation import present_review_result, render_review_result_text
from test_native_terraform_unified import bundle, matching_metadata, PATHS
from test_native_terraform_compatibility import bundles


class PresentationTests(unittest.TestCase):
    def test_all_modes_bilingual_pending_and_immutable(self):
        for mode, platform in PATHS:
            for export_language in ("en", "zh-CN"):
                files = bundle(mode, platform, export_language)
                before = dict(files)
                en = present_review_result(files)
                zh = present_review_result(files, "zh-CN")
                for screen in (en, zh):
                    self.assertEqual(screen["mode"], mode)
                    self.assertEqual(screen["status"], "review_pending")
                    self.assertEqual(screen["next_action"]["id"], "review_unknown_dependencies")
                    self.assertFalse(screen["execution_available"])
                    self.assertTrue(screen["configuration_gaps"])
                    self.assertEqual(sum(screen["dependency_counts"].values()), len(screen["dependencies"]))
                self.assertNotEqual(en["mode_label"], zh["mode_label"])
                self.assertEqual([x["id"] for x in en["dependencies"]], [x["id"] for x in zh["dependencies"]])
                self.assertEqual([x["id"] for x in en["configuration_gaps"]], [x["id"] for x in zh["configuration_gaps"]])
                self.assertNotEqual(en["configuration_gaps"][0]["label"], zh["configuration_gaps"][0]["label"])
                self.assertEqual(before, files)

    def test_metadata_match_does_not_claim_deployment_ready(self):
        for mode, platform in PATHS:
            files = bundle(mode, platform)
            screen = present_review_result(files, **matching_metadata(files))
            self.assertEqual(screen["native_dependency_graph"], "unresolved")
            self.assertFalse(screen["execution_available"])
            if mode == "new_console":
                self.assertIn("artifact_unverified", screen["dependency_counts"])
                self.assertEqual(screen["next_action"]["id"], "review_unknown_dependencies")
            else:
                self.assertTrue(screen["local_metadata_ready"])
                self.assertEqual(screen["status"], "review_only")
                self.assertEqual(screen["next_action"]["id"], "review_configuration_gaps")

    def test_action_prioritizes_missing_mismatch_invalid(self):
        files = bundle()
        observations = matching_metadata(files)
        observations["cli"] = {"present": False, "query_succeeded": None, "version_json": None}
        observations["provider_records"]["hashicorp/random"]["version"] = "3.7.0"
        observations["provider_records"]["hashicorp/http"]["cached"] = False
        screen = present_review_result(files, **observations)
        self.assertEqual(screen["status"], "review_requires_attention")
        self.assertEqual(screen["next_action"]["id"], "resolve_dependency_issues")
        self.assertEqual(screen["dependency_counts"]["not_installed"], 1)
        self.assertEqual(screen["dependency_counts"]["version_mismatch"], 1)
        self.assertEqual(screen["dependency_counts"]["dependency_unprepared"], 1)
        row = next(r for r in screen["dependencies"] if r["id"] == "hashicorp/random")
        self.assertEqual(row["observed_version"], "3.7.0")
        self.assertEqual(row["lock_version"], "3.6.0")
        text = render_review_result_text(files, **observations)
        self.assertIn("Observed: 3.7.0", text)
        self.assertIn("Locked: 3.6.0", text)
        observations["lock"] = {"present": True, "text": "SYNTHETIC_PRIVATE_MARKER"}
        screen = present_review_result(files, **observations)
        self.assertIn("metadata_invalid", screen["dependency_counts"])
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(screen))

    def test_old_formats_no_assessment_or_upgrade(self):
        for files in bundles()[:4] + bundles()[-1:]:
            with patch("native_terraform_presentation.assess_unified_preflight",
                       side_effect=AssertionError("historical preflight must not run")):
                result = present_review_result(files, cli={"present": False})
                self.assertIn(result["status"], ("historical_review", "console_review"))
                self.assertEqual(result["dependency_status"], "not_applicable")
                self.assertEqual(result["dependencies"], [])
                self.assertEqual(result["next_action"]["id"], "retain_original")

    def test_invalid_bundle_does_not_read_untrusted_gaps_or_probe(self):
        files = bundle()
        files["review/presentation.json"] = '{"raw":"SYNTHETIC_PRIVATE_MARKER"}'
        with patch("native_terraform_presentation.assess_unified_preflight", side_effect=AssertionError("probe")):
            screen = present_review_result(files, "zh-CN")
            self.assertEqual(screen["status"], "unverified_review")
            self.assertEqual(screen["next_action"]["id"], "correct_bundle")
            self.assertIsNone(screen["mode"])
            self.assertEqual(screen["configuration_gaps"], [])
            self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(screen))
            self.assertEqual(present_review_result({})["next_action"]["id"], "retain_original")

    def test_plain_text_both_languages_no_io(self):
        files = bundle()
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            for language in ("en", "zh-CN"):
                text = render_review_result_text(files, language)
                self.assertIn("Dependency checks" if language == "en" else "依赖检查", text)
                self.assertIn("Next step:" if language == "en" else "下一步", text)
                self.assertIn("Review only" if language == "en" else "仅供评审", text)
                self.assertNotIn("terraform apply", text)
