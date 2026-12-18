"""Synthetic local metadata only; no executable Terraform or live resources."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from native_terraform_preflight import (
    LocalObservation, assess_bundle_preflight, assess_preflight, dependency_status, requirements,
    render_preflight_review, verify_preflight_review,
)
from native_terraform_review import ReviewIntent, render_review_v2, verify_review_v2
from test_native_terraform_review import fixture_v2


PATHS = (("new_console", "ec2"), ("new_console", "eks"), ("existing_console", "ec2"),
         ("existing_console", "eks"), ("direct_eks", "eks"))


def fixture(mode="new_console", platform="ec2", lang="en"):
    return ReviewIntent.from_fixture(fixture_v2(mode, platform, lang))


def ready_observations(intent):
    return {r.id: LocalObservation(True, r.pin or r.minimum, True, True, r.pin or r.minimum)
            for r in requirements(intent)}


class PreflightTests(unittest.TestCase):
    def test_five_path_manifest_candidates_and_readiness(self):
        for mode, platform in PATHS:
            for lang in ("en", "zh-CN"):
                with self.subTest(mode=mode, platform=platform, lang=lang):
                    intent = fixture(mode, platform, lang)
                    req = {r.id: r for r in requirements(intent)}
                    self.assertEqual("automq/automq" in req, mode != "direct_eks")
                    self.assertEqual("hashicorp/helm" in req,
                                     mode == "direct_eks" or (mode == "new_console" and platform == "eks"))
                    self.assertEqual(len(req), len(requirements(intent)))
                    self.assertEqual(req["hashicorp/aws"].pin, "6.13.0" if platform == "eks" else "")
                    if mode != "direct_eks":
                        self.assertEqual(req["automq/automq"].pin, "0.4.10")
                    result = assess_preflight(intent, ready_observations(intent))
                    self.assertTrue(result["local_metadata_ready"])
                    self.assertFalse(result["execution_available"])
                    self.assertEqual(result["execution_status"], "not_executable")
                    for row in req:
                        missing = ready_observations(intent)
                        del missing[row]
                        self.assertFalse(assess_preflight(intent, missing)["local_metadata_ready"])

    def test_cli_states_and_version_boundaries(self):
        req = requirements(fixture())[0]
        for observation, expected in (
            (LocalObservation(False), "not_installed"),
            (LocalObservation(True), "unknown"),
            (LocalObservation(True, "1.8.9"), "version_mismatch"),
            (LocalObservation(True, "2.0.0"), "version_mismatch"),
            (LocalObservation(True, "1.9.0"), "ready"),
            (LocalObservation(True, "1.10.0"), "ready"),
            (LocalObservation(True, "1.9.0-beta"), "unknown"),
            (LocalObservation(True, "9" * 100 + ".0.0"), "unknown"),
        ):
            self.assertEqual(dependency_status(req, observation), expected)

    def test_provider_cache_lock_init_and_mismatch(self):
        req = next(r for r in requirements(fixture()) if r.id == "automq/automq")
        valid = LocalObservation(True, "0.4.10", True, True, "0.4.10")
        for fields, expected in (
            ({}, "ready"), ({"present": False}, "dependency_unprepared"),
            ({"version": "0.4.8"}, "version_mismatch"),
            ({"cached": False}, "dependency_unprepared"), ({"cached": None}, "unknown"),
            ({"initialized": False}, "dependency_unprepared"), ({"initialized": None}, "unknown"),
            ({"lock_version": ""}, "dependency_unprepared"), ({"lock_version": None}, "unknown"),
            ({"lock_version": "0.4.8"}, "version_mismatch"),
        ):
            self.assertEqual(dependency_status(req, replace(valid, **fields)), expected)
        aws = next(r for r in requirements(fixture()) if r.id == "hashicorp/aws")
        self.assertEqual(dependency_status(aws, LocalObservation(True, "5.1.0", True, True, "5.2.0")),
                         "version_mismatch")

    def test_module_reference_presence_not_enough(self):
        req = next(r for r in requirements(fixture()) if r.kind == "module_reference")
        self.assertEqual(dependency_status(req, LocalObservation(True)), "unknown")
        self.assertEqual(dependency_status(req, LocalObservation(True, "0" * 40, True)), "version_mismatch")
        self.assertEqual(dependency_status(req, LocalObservation(True, req.pin, False)), "dependency_unprepared")
        self.assertEqual(dependency_status(req, LocalObservation(True, req.pin)), "unknown")
        self.assertEqual(dependency_status(req, LocalObservation(True, req.pin, True)), "ready")

    def test_v3_handoff_canonical_and_legacy_isolated(self):
        for mode, platform in PATHS:
            for language in ("en", "zh-CN"):
                intent = fixture(mode, platform, language)
                v2 = render_review_v2(intent)
                v3 = render_preflight_review(intent)
                self.assertTrue(verify_review_v2(v2))
                self.assertTrue(verify_preflight_review(v3))
                self.assertEqual(v3, render_preflight_review(intent))
                self.assertEqual(v2["intent.json"], v3["intent.json"])
                manifest = json.loads(v3["manifest.json"])
                self.assertEqual(manifest["execution_status"], "not_executable")
                self.assertEqual(manifest["prerequisites"], json.loads(v3["terraform/prerequisites.json"]))
                self.assertEqual(manifest["prerequisites"]["native_dependency_graph"], "unresolved")
                self.assertTrue(all(row["status"] == "unknown"
                                    for row in json.loads(v3["review/preflight.json"])["checks"]))
                for doc in ("README.md", "OPERATIONS.md"):
                    self.assertIn("terraform/prerequisites.json", v3[doc])
                    self.assertIn("运行先决条件" if language == "zh-CN" else "Terraform prerequisites", v3[doc])
                self.assertFalse(any(name.endswith((".tf", ".tf.json", ".sh")) for name in v3))
                self.assertRaises(ValueError, verify_review_v2, v3)
                self.assertRaises(ValueError, verify_preflight_review, v2)
                for name in ("terraform/prerequisites.json", "review/preflight.json", "manifest.json"):
                    self.assertRaises(ValueError, verify_preflight_review, dict(v3, **{name: v3[name] + " "}))

    def test_manifest_binding_and_fresh_host_observations(self):
        intent = fixture("direct_eks", "eks")
        bundle = render_preflight_review(intent)
        self.assertEqual(assess_bundle_preflight(bundle, {})["status"], "unknown")
        self.assertTrue(assess_bundle_preflight(bundle, ready_observations(intent))["local_metadata_ready"])
        manifest = json.loads(bundle["manifest.json"])
        manifest["prerequisites"]["requirements"][0]["constraint"] = "0.0.0"
        with self.assertRaises(ValueError):
            assess_bundle_preflight(dict(bundle, **{"manifest.json": json.dumps(manifest)}),
                                    ready_observations(intent))

    def test_fake_evidence_no_raw_output_or_io(self):
        intent = fixture()
        marker = "SYNTHETIC_RAW_PRIVATE_MARKER"
        with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected process")), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            result = assess_preflight(intent, {"terraform": LocalObservation(True, marker)})
            self.assertNotIn(marker, json.dumps(result))
            self.assertFalse(result["local_metadata_ready"])
            self.assertTrue(verify_preflight_review(render_preflight_review(intent)))
