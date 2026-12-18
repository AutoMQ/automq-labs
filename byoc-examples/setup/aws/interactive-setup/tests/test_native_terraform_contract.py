"""Synthetic, no-credential behavioral tests for the non-executable contract."""
import copy
import json
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from native_terraform_contract import (
    Intent, RESOURCE_KEYS, SCHEMA_VERSION, capability_gaps, render_review_bundle,
    stage_blueprint, verify_review_bundle,
)


def fixture(mode="new_console", platform="ec2", language="en", **changes):
    direct = mode == "direct_eks"
    new = mode == "new_console"
    ownership = dict(zip(RESOURCE_KEYS, (
        "reference", "reference" if platform == "eks" else "not_applicable",
        "proposed_managed" if new else "not_applicable" if direct else "reference",
        "proposed_managed",
        "proposed_managed" if new else "not_applicable" if direct else "reference",
        "proposed_managed", "reference", "proposed_managed",
        "not_applicable" if direct else "reference", "reference", "external",
    )))
    result = {
        "schema_version": SCHEMA_VERSION, "mode": mode,
        "console_platform": platform if new else "none" if direct else "existing",
        "kafka_platform": platform, "language": language, "availability_zones": 3,
        "wal": "s3", "dns": "not_applicable" if direct else "private", "transport": "plaintext",
        "auth": "anonymous" if direct else "sasl",
        "client_access": "cluster_local" if direct else "not_applicable" if platform == "eks" else "existing_security_group",
        "discovery": "manual", "ownership": ownership,
    }
    result.update(changes)
    return result


class NativeTerraformContractTests(unittest.TestCase):
    def test_all_legal_mode_and_platform_paths_are_non_executable(self):
        cases = (("new_console", "ec2"), ("new_console", "eks"),
                 ("existing_console", "ec2"), ("existing_console", "eks"), ("direct_eks", "eks"))
        for mode, platform in cases:
            for language in ("en", "zh-CN"):
                with self.subTest(mode=mode, platform=platform, language=language):
                    intent = Intent.from_fixture(fixture(mode, platform, language))
                    bundle = render_review_bundle(intent)
                    self.assertTrue(verify_review_bundle(bundle))
                    manifest = json.loads(bundle["manifest.json"])
                    graph = json.loads(bundle["terraform/blueprint.json"])
                    stages = ["foundation", "console", "kafka"] if mode == "new_console" else ["foundation", "kafka"]
                    self.assertEqual([s["id"] for s in graph["stages"]], stages)
                    self.assertEqual(graph["destroy_order_proposal"], list(reversed(stages)))
                    self.assertEqual(manifest["execution_status"], "not_executable")
                    self.assertTrue(all(s["status"] == "not_migrated" for s in graph["stages"]))
                    self.assertIn("native_execution_not_implemented", manifest["capability_gaps"])
                    self.assertFalse(any("vpc" == r or "eks_cluster" == r for s in graph["stages"]
                                         for r in s["proposed_resources"]))
                    mapping = graph["parameter_contract"]
                    self.assertEqual(mapping["target"], "helm_release" if mode == "direct_eks" else "automq_kafka_instance")
                    if mode == "direct_eks":
                        self.assertEqual(mapping["known_semantics"]["chart_values.listeners.client.protocol"], "PLAINTEXT")
                    else:
                        self.assertEqual(mapping["known_semantics"]["compute_specs.deploy_type"],
                                         "IAAS" if platform == "ec2" else "K8S")
                        self.assertEqual(mapping["known_semantics"]["features.wal_mode"], "S3WAL")
                        if platform == "eks":
                            self.assertIn("compute_specs.kubernetes_service_account", mapping["unresolved_fields"])
                    providers = graph["stages"][-1]["provider_candidates"]
                    self.assertEqual("AutoMQ/automq@0.4.10" in providers, mode != "direct_eks")
                    self.assertFalse(any(name.endswith((".tf", ".tf.json", ".sh")) for name in bundle))

    def test_ownership_is_independent_of_stage_references(self):
        raw = fixture("existing_console", "eks")
        raw["ownership"]["route53_endpoint"] = "proposed_managed"
        raw["ownership"]["data_bucket"] = "external"
        intent = Intent.from_fixture(raw)
        stages = stage_blueprint(intent)
        self.assertIn("route53_endpoint", stages[0].proposed_resources)
        self.assertNotIn("data_bucket", stages[0].proposed_resources)
        self.assertNotIn("console_identity", stages[0].proposed_resources)
        self.assertIn("shared_endpoint_review", capability_gaps(intent))
        self.assertIn("existing_console_reference", capability_gaps(intent))

    def test_unsupported_features_are_explicit_and_never_dropped(self):
        raw = fixture(dns="public", transport="tls", client_access="managed_cidrs")
        raw["ownership"]["private_dns_zone"] = "not_applicable"
        raw["ownership"]["route53_endpoint"] = "unknown"
        intent = Intent.from_fixture(raw)
        manifest = json.loads(render_review_bundle(intent)["manifest.json"])
        for expected in ("public_dns_provider_gap", "client_cidr_provider_gap", "tls_secret_state_gap",
                         "ownership_unknown", "automq_create_reconciliation_gap"):
            self.assertIn(expected, manifest["capability_gaps"])
        self.assertEqual(json.loads(render_review_bundle(intent)["intent.json"])["dns"], "public")
        self.assertEqual(manifest["execution_status"], "not_executable")
        mapping = json.loads(render_review_bundle(intent)["terraform/blueprint.json"])["parameter_contract"]
        self.assertEqual(mapping["unsupported_fields"], ["spec.dnsZoneType", "features.inboundRules"])
        self.assertNotIn("spec.dnsZoneType", mapping["known_semantics"])

    def test_exact_security_mapping_preserves_multiple_listeners(self):
        raw = fixture(transport="mixed", auth="anonymous_mtls")
        mapping = json.loads(render_review_bundle(Intent.from_fixture(raw))["terraform/blueprint.json"])["parameter_contract"]
        self.assertEqual(mapping["known_semantics"]["features.security.authentication_methods"], ["anonymous", "mtls"])
        self.assertEqual(mapping["known_semantics"]["features.security.transit_encryption_modes"], ["plaintext", "tls"])
        for auth, expected in (("sasl", "SASL_SSL"), ("mtls", "SSL")):
            raw = fixture("direct_eks", "eks", transport="tls", auth=auth)
            mapping = json.loads(render_review_bundle(Intent.from_fixture(raw))["terraform/blueprint.json"])["parameter_contract"]
            self.assertEqual(mapping["known_semantics"]["chart_values.listeners.client.protocol"], expected)

    def test_wal_contracts_show_all_supported_fixture_choices(self):
        for wal, mode, filesystem in (("ebs", "EBSWAL", None), ("s3", "S3WAL", None),
                                     ("efs", "FSWAL", "EFS_PROVISIONED"), ("fsx", "FSWAL", "ONTAP_V2")):
            raw = fixture(wal=wal)
            contract = json.loads(render_review_bundle(Intent.from_fixture(raw))["terraform/blueprint.json"])["parameter_contract"]
            self.assertEqual(contract["known_semantics"]["features.wal_mode"], mode)
            self.assertEqual(contract["known_semantics"]["compute_specs.file_system_param.file_system_type"], filesystem)
            raw = fixture("direct_eks", "eks", wal=wal, availability_zones=1 if wal == "ebs" else 3)
            direct = json.loads(render_review_bundle(Intent.from_fixture(raw))["terraform/blueprint.json"])["parameter_contract"]
            self.assertEqual(direct["known_semantics"]["software_plan.wal"], wal)
            self.assertNotIn("compute_specs.deploy_type", direct["known_semantics"])

    def test_unknown_conditions_remain_visible(self):
        raw = fixture(discovery="unknown", transport="unknown", dns="unknown", auth="unknown")
        raw["ownership"]["private_dns_zone"] = "unknown"
        intent = Intent.from_fixture(raw)
        gaps = capability_gaps(intent)
        self.assertIn("manual_or_unknown_discovery", gaps)
        self.assertIn("unknown_feature_selection", gaps)
        self.assertIn("ownership_unknown", gaps)

    def test_invalid_mode_ownership_platform_and_wal_combinations_are_rejected(self):
        cases = [fixture(console_platform="eks"), fixture("direct_eks", "ec2"),
                 fixture("new_console", "eks", wal="fsx"),
                 fixture("direct_eks", "eks", wal="ebs"),
                 fixture(wal="efs", availability_zones=1), fixture(availability_zones=True),
                 fixture(auth="mtls"), fixture(schema_version=2),
                 fixture("direct_eks", "eks", auth="sasl"), fixture("new_console", "eks", client_access="managed_cidrs")]
        unsafe = fixture()
        unsafe["ownership"]["vpc"] = "proposed_managed"
        cases.append(unsafe)
        unsafe = fixture("existing_console")
        unsafe["ownership"]["console"] = "proposed_managed"
        cases.append(unsafe)
        for case in cases:
            with self.subTest(case=case["mode"]):
                with self.assertRaises(ValueError):
                    Intent.from_fixture(case)
        # Console EC2 EBS multi-AZ is retained as a planning choice, unlike direct EKS.
        self.assertEqual(Intent.from_fixture(fixture(wal="ebs")).wal, "ebs")
        self.assertEqual(Intent.from_fixture(fixture("direct_eks", "eks", wal="fsx")).wal, "fsx")

    def test_free_text_secret_fields_and_invalid_enum_are_not_echoed(self):
        sentinel = "SYNTHETIC_PRIVATE_MARKER"
        for raw in (fixture(secret=sentinel), fixture(mode=sentinel)):
            with self.assertRaises(ValueError) as caught:
                Intent.from_fixture(raw)
            self.assertNotIn(sentinel, str(caught.exception))

    def test_deterministic_immutable_contract_and_local_handoff_equivalence(self):
        raw = fixture()
        reordered = dict(reversed(list(raw.items())))
        reordered["ownership"] = dict(reversed(list(raw["ownership"].items())))
        intent = Intent.from_fixture(raw)
        equivalent = Intent.from_fixture(reordered)
        with self.assertRaises(FrozenInstanceError):
            intent.mode = "existing_console"
        self.assertEqual(render_review_bundle(intent), render_review_bundle(equivalent))
        self.assertEqual(intent.as_dict(), raw)
        raw["ownership"]["data_bucket"] = "reference"
        self.assertEqual(dict(intent.ownership)["data_bucket"], "proposed_managed")

    def test_language_affects_presentation_not_semantic_ids(self):
        en = render_review_bundle(Intent.from_fixture(fixture(language="en")))
        zh = render_review_bundle(Intent.from_fixture(fixture(language="zh-CN")))
        self.assertIn("not executable", en["README.md"])
        self.assertIn("不可执行", zh["README.md"])
        a, b = (json.loads(files["manifest.json"]) for files in (en, zh))
        for field in ("intent_id", "capability_gaps", "resource_ownership"):
            self.assertEqual(a[field], b[field])
        self.assertEqual(en["terraform/blueprint.json"], zh["terraform/blueprint.json"])

    def test_manifest_and_artifact_tampering_is_rejected(self):
        original = render_review_bundle(Intent.from_fixture(fixture()))
        for filename in original:
            changed = copy.deepcopy(original)
            changed[filename] += " "
            with self.assertRaises(ValueError):
                verify_review_bundle(changed)
        changed = dict(original, **{"execute.sh": "synthetic"})
        with self.assertRaises(ValueError):
            verify_review_bundle(changed)

    def test_renderer_no_filesystem_process_or_network(self):
        intent = Intent.from_fixture(fixture())
        with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected process")), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            bundle = render_review_bundle(intent)
            self.assertTrue(verify_review_bundle(bundle))


if __name__ == "__main__":
    unittest.main()
