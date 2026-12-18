"""Offline v2 review contract tests with synthetic finite choices only."""
from dataclasses import FrozenInstanceError
import copy
import json
import unittest
from unittest.mock import patch

from native_terraform_contract import Intent, render_review_bundle, verify_review_bundle
from native_terraform_review import (
    DETAIL_KEYS, PROVIDER_COVERAGE, ReviewIntent, applicable_coverage, presentation,
    render_review_v2, review_gaps, verify_review_v2,
)
from test_native_terraform_contract import fixture


def fixture_v2(mode="new_console", platform="ec2", language="en", **base_changes):
    base = fixture(mode, platform, language, **base_changes)
    eks = platform == "eks"
    new = mode == "new_console"
    direct = mode == "direct_eks"
    ec2_console = new and not eks
    eks_console = new and eks
    choices = {
        "sizing": "quick", "capacity": "managed_nodegroup" if eks else "not_applicable",
        "console_access": "local" if eks_console else "private" if ec2_console else "not_applicable" if direct else "reference",
        "console_storage": "ebs" if new else "not_applicable" if direct else "reference",
        "kafka_identity_method": "pod_identity" if eks else "instance_profile",
    }
    details = dict.fromkeys(DETAIL_KEYS, "not_applicable")
    details.update(
        console_ec2="proposed_managed" if ec2_console else "not_applicable",
        console_helm="proposed_managed" if eks_console else "not_applicable",
        console_storage="proposed_managed" if ec2_console else "external" if eks_console else "not_applicable",
        console_security_group="reference" if ec2_console else "not_applicable",
        console_ssh_key="reference" if ec2_console else "not_applicable",
        console_namespace="proposed_managed" if eks_console else "not_applicable",
        console_service_account="proposed_managed" if eks_console else "not_applicable",
        kafka_security_group=("external" if base["client_access"] == "managed_cidrs" else "reference") if not eks else "not_applicable",
        kafka_metadata_storage_class="reference" if direct else "not_applicable",
        workload_namespace="proposed_managed" if eks else "not_applicable",
        workload_service_account="reference" if eks else "not_applicable",
        eks_pod_identity_agent="reference" if eks else "not_applicable",
        eks_addons="external" if eks else "not_applicable",
        eks_node_capacity="reference" if eks else "not_applicable",
        cloud_subscription="not_applicable" if direct else "external",
        public_dns_environment="external" if base["dns"] == "public" else "unknown" if base["dns"] == "unknown" else "not_applicable",
        client_security_material="external" if base["transport"] in ("tls", "mixed") else "not_applicable",
        client_access_service="proposed_managed" if direct and base["client_access"] == "internal_nlb" else "not_applicable",
        verification_job="unknown" if eks else "not_applicable",
        controller_owned_resources="external",
    )
    return {"schema_version": 2, "intent_v1": base, "choices": choices, "resource_details": details}


class ReviewV2Tests(unittest.TestCase):
    def test_five_paths_both_languages_and_same_artifacts(self):
        for mode, platform in (("new_console", "ec2"), ("new_console", "eks"),
                               ("existing_console", "ec2"), ("existing_console", "eks"), ("direct_eks", "eks")):
            bundles = []
            for language in ("en", "zh-CN"):
                with self.subTest(mode=mode, platform=platform, language=language):
                    intent = ReviewIntent.from_fixture(fixture_v2(mode, platform, language))
                    bundle = render_review_v2(intent)
                    self.assertTrue(verify_review_v2(bundle))
                    self.assertEqual(bundle, render_review_v2(intent))
                    manifest = json.loads(bundle["manifest.json"])
                    self.assertEqual(manifest["execution_status"], "not_executable")
                    self.assertEqual(manifest["schema_version"], 2)
                    self.assertFalse(any(name.endswith((".tf", ".tf.json", ".sh")) for name in bundle))
                    coverage = json.loads(bundle["review/coverage.json"])
                    self.assertEqual(coverage["provider_applicable"], mode != "direct_eks")
                    if mode == "direct_eks":
                        self.assertTrue(all(row["id"].startswith("direct_") for row in coverage["fields"]))
                    self.assertNotIn("terraform apply", bundle["README.md"])
                    self.assertNotIn("terraform destroy", bundle["OPERATIONS.md"])
                    screen = json.loads(bundle["review/presentation.json"])
                    self.assertEqual([action["id"] for action in screen["actions"]],
                                     ["review_blueprint", "review_gaps", "retain_legacy"])
                    self.assertEqual(screen["recommended_action"], "review_gaps")
                    self.assertTrue(all(row["name"] for row in screen["ownership"]))
                    bundles.append(bundle)
            en, zh = bundles
            self.assertEqual(json.loads(en["manifest.json"])["intent_id"], json.loads(zh["manifest.json"])["intent_id"])
            self.assertEqual(en["review/coverage.json"], zh["review/coverage.json"])
            self.assertEqual(en["review/ownership.json"], zh["review/ownership.json"])
            self.assertIn("cannot create", en["README.md"])
            self.assertIn("不会创建", zh["README.md"])

    def test_read_only_source_coverage_explicitly_marks_gaps(self):
        raw = fixture_v2(dns="public", transport="tls", client_access="managed_cidrs")
        raw["intent_v1"]["ownership"]["private_dns_zone"] = "not_applicable"
        intent = ReviewIntent.from_fixture(raw)
        rows = {row.id: row for row in applicable_coverage(intent)}
        for name in ("public_dns", "listener_cidrs"):
            self.assertEqual(rows[name].status, "mapping_absent")
            self.assertEqual(rows[name].candidate, "")
        self.assertEqual(rows["tls"].status, "security_review_required")
        self.assertEqual(rows["create_result"].status, "semantics_unverified")
        self.assertEqual(rows["read_delete"].issue, "typed_absence_gate")
        self.assertIn("provider_wait_gate", review_gaps(intent))
        self.assertIn("provider_diagnostics_gate", review_gaps(intent))
        self.assertIn("environment_identity_gate", review_gaps(intent))
        self.assertNotIn("private_dns", rows)
        self.assertFalse(any(row.status == "verified" for row in PROVIDER_COVERAGE))

    def test_unknowns_and_risky_access_are_not_recommended(self):
        raw = fixture_v2()
        raw["choices"]["console_access"] = "public-http"
        raw["choices"]["sizing"] = "unknown"
        raw["resource_details"]["console_security_group"] = "unknown"
        intent = ReviewIntent.from_fixture(raw)
        gaps = review_gaps(intent)
        self.assertIn("console_access_review", gaps)
        self.assertIn("review_choices_unknown", gaps)
        self.assertIn("detail_ownership_unknown", gaps)
        screen = presentation(intent)
        self.assertTrue(all(action["id"] != "execute" for action in screen["actions"]))
        self.assertEqual(screen["recommended_action"], "review_gaps")
        self.assertIn("require verification", screen["sizing_note"])

    def test_shared_resource_and_existing_console_ownership_cannot_be_adopted(self):
        cases = []
        raw = fixture_v2("new_console", "eks")
        raw["resource_details"]["eks_addons"] = "proposed_managed"
        cases.append(raw)
        raw = fixture_v2("existing_console", "eks")
        raw["resource_details"]["console_helm"] = "proposed_managed"
        cases.append(raw)
        raw = fixture_v2("direct_eks", "eks")
        raw["resource_details"]["controller_owned_resources"] = "proposed_managed"
        cases.append(raw)
        raw = fixture_v2()
        raw["resource_details"]["console_storage"] = "reference"
        cases.append(raw)
        for raw in cases:
            with self.subTest(raw=raw["intent_v1"]["mode"]):
                with self.assertRaises(ValueError):
                    ReviewIntent.from_fixture(raw)

    def test_conditional_storage_access_and_identity_are_visible_not_executed(self):
        raw = fixture_v2("new_console", "eks")
        raw["choices"].update(console_storage="existing_efs", console_access="ingress", kafka_identity_method="irsa")
        raw["resource_details"].update(console_storage="reference", console_ingress="proposed_managed",
                                       eks_oidc_provider="reference")
        intent = ReviewIntent.from_fixture(raw)
        blueprint = json.loads(render_review_v2(intent)["terraform/blueprint.json"])
        ownership = json.loads(render_review_v2(intent)["review/ownership.json"])["resources"]
        self.assertEqual(blueprint["review_semantics"]["console_storage"], "existing_efs")
        self.assertEqual(ownership["detail.console_storage"], "reference")
        self.assertEqual(ownership["detail.console_ingress"], "proposed_managed")
        self.assertIn("console_access_review", review_gaps(intent))
        raw["resource_details"]["eks_oidc_provider"] = "not_applicable"
        with self.assertRaises(ValueError):
            ReviewIntent.from_fixture(raw)

    def test_v1_compatibility_and_no_new_execution_entry(self):
        legacy = render_review_bundle(Intent.from_fixture(fixture()))
        newer = render_review_v2(ReviewIntent.from_fixture(fixture_v2()))
        self.assertTrue(verify_review_bundle(legacy))
        self.assertTrue(verify_review_v2(newer))
        for bundle, verification in ((legacy, verify_review_v2), (newer, verify_review_bundle)):
            with self.assertRaises(ValueError):
                verification(bundle)
        self.assertFalse(any(name.endswith(".tf") for name in newer))

    def test_manifest_rejects_mutated_missing_and_extra_artifacts(self):
        bundle = render_review_v2(ReviewIntent.from_fixture(fixture_v2()))
        for key in bundle:
            changed = copy.deepcopy(bundle)
            changed[key] += " "
            with self.assertRaises(ValueError):
                verify_review_v2(changed)
            changed = dict(bundle)
            del changed[key]
            with self.assertRaises(ValueError):
                verify_review_v2(changed)
        with self.assertRaises(ValueError):
            verify_review_v2(dict(bundle, **{"run.sh": "SYNTHETIC"}))

    def test_free_data_rejected_without_echo_and_frozen_shape(self):
        raw = fixture_v2()
        raw["choices"]["sizing"] = "SYNTHETIC_PRIVATE_MARKER"
        with self.assertRaises(ValueError) as caught:
            ReviewIntent.from_fixture(raw)
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", str(caught.exception))
        raw = fixture_v2()
        raw["resource_details"]["raw_secret"] = "SYNTHETIC_PRIVATE_MARKER"
        with self.assertRaises(ValueError):
            ReviewIntent.from_fixture(raw)
        intent = ReviewIntent.from_fixture(fixture_v2())
        with self.assertRaises(FrozenInstanceError):
            intent.choices = ()

    def test_no_filesystem_process_or_network_in_review(self):
        intent = ReviewIntent.from_fixture(fixture_v2())
        with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected process")), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            self.assertTrue(verify_review_v2(render_review_v2(intent)))


if __name__ == "__main__":
    unittest.main()
