"""Pure integration tests for the unified native Terraform review package."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from native_terraform_config import render_configuration_review, verify_configuration_review
from native_terraform_console import render_console_review, verify_console_review
from native_terraform_unified import (render_unified_review, verify_unified_review,
                                      assess_unified_preflight, merge_dependencies)
from test_native_terraform_config import intent, SAMPLE, PATHS
from test_native_terraform_console import request


def bundle(mode="new_console", platform="ec2", language="en"):
    return render_unified_review(intent(mode, platform, language), SAMPLE, request(mode, platform, language))


def rows(files):
    return {row["id"]: row for row in json.loads(files["manifest.json"])["prerequisites"]["requirements"]}


def report_rows(report):
    return {row["id"]: row for row in report["checks"]}


def matching_metadata(files):
    requirements = rows(files)
    providers, modules, blocks = {}, {}, []
    cli = requirements["terraform"]["effective_constraint"]
    for name, row in requirements.items():
        value = row["effective_constraint"]
        if row["kind"] == "provider":
            v = value.get("pin", value.get("minimum"))
            providers[name] = {"present": True, "version": v, "initialized": True, "cached": True}
            blocks.append('provider "registry.terraform.io/' + name + '" {\n  version = "' + v + '"\n}')
        elif row["kind"] == "module_reference":
            modules[name] = {"present": True, "version": value["pin"], "initialized": True}
    version = cli.get("pin", cli.get("minimum"))
    return {"cli": {"present": True, "query_succeeded": True,
                    "version_json": json.dumps({"terraform_version": version})},
            "lock": {"present": True, "text": "\n".join(blocks)},
            "provider_records": providers, "module_records": modules}


class UnifiedTests(unittest.TestCase):
    def test_all_modes_single_manifest_deterministic_handoff(self):
        for mode, platform in PATHS:
            bilingual = []
            for lang in ("en", "zh-CN"):
                with self.subTest(mode=mode, platform=platform, language=lang):
                    obj, con = intent(mode, platform, lang), request(mode, platform, lang)
                    kafka_v4, console_v1 = render_configuration_review(obj, SAMPLE), render_console_review(con)
                    actual = render_unified_review(obj, SAMPLE, con)
                    self.assertTrue(verify_unified_review(actual))
                    self.assertEqual(actual, render_unified_review(obj, SAMPLE, con))
                    self.assertEqual([name for name in actual if name.endswith("manifest.json")], ["manifest.json"])
                    self.assertEqual(json.loads(actual["manifest.json"])["schema_version"], 5)
                    self.assertEqual(json.loads(actual["manifest.json"])["execution_status"], "not_executable")
                    self.assertEqual(actual["terraform/ordinary-config.json"], kafka_v4["terraform/ordinary-config.json"])
                    self.assertEqual(actual["console/console-config.json"], console_v1["console-config.json"])
                    self.assertTrue(verify_configuration_review(kafka_v4))
                    self.assertTrue(verify_console_review(console_v1))
                    self.assertRaises(ValueError, verify_configuration_review, actual)
                    con_config = json.loads(actual["console/console-config.json"])
                    self.assertEqual(con_config["configuration"] is None, mode != "new_console")
                    self.assertFalse(any(name.endswith((".tf", ".tf.json", ".tfvars", ".sh")) for name in actual))
                    for doc in ("README.md", "OPERATIONS.md"):
                        self.assertIn("console/console-config.json", actual[doc])
                        self.assertIn("统一依赖清单" if lang == "zh-CN" else "Unified dependency inventory", actual[doc])
                    self.assertEqual(json.loads(actual["terraform/prerequisites.json"]),
                                     json.loads(actual["manifest.json"])["prerequisites"])
                    bilingual.append(actual)
            self.assertEqual(bilingual[0]["terraform/prerequisites.json"], bilingual[1]["terraform/prerequisites.json"])
            self.assertEqual(json.loads(bilingual[0]["manifest.json"])["intent_id"],
                             json.loads(bilingual[1]["manifest.json"])["intent_id"])

    def test_dependencies_union_source_provenance_and_compatibility(self):
        for mode, platform in PATHS:
            result = rows(bundle(mode, platform))
            self.assertEqual("automq/automq" in result, mode != "direct_eks")
            self.assertEqual("hashicorp/random" in result, mode == "new_console" and platform == "ec2")
            self.assertEqual("hashicorp/http" in result, mode == "new_console" and platform == "ec2")
            self.assertEqual("console_image" in result, mode == "new_console")
            self.assertEqual("automq-byoc-console-chart" in result, mode == "new_console" and platform == "eks")
            self.assertEqual(result["terraform"]["effective_constraint"], {"minimum": "1.9.0", "maximum": "2.0.0"})
        result = rows(bundle())
        self.assertEqual(result["hashicorp/random"]["effective_constraint"], {"minimum": "3.6.0", "maximum": "4.0.0"})
        self.assertEqual({v["source"] for v in result["hashicorp/aws"]["declarations"]},
                         {"kafka_blueprint", "console_example"})

    def test_conflicting_constraints_never_default(self):
        a = [{"id": "hashicorp/aws", "kind": "provider", "constraint": "6.13.0"}]
        b = [{"id": "hashicorp/aws", "kind": "provider", "constraint": "5.1.0"}]
        row = merge_dependencies(a, b)[0]
        self.assertEqual(row["constraint_status"], "conflict")
        self.assertIsNone(row["effective_constraint"])
        self.assertEqual(len(row["declarations"]), 2)
        b[0]["constraint"] = ">= 7.0, < 8.0"
        self.assertEqual(merge_dependencies(a, b)[0]["constraint_status"], "conflict")
        b[0]["constraint"] = "unsupported"
        self.assertEqual(merge_dependencies(a, b)[0]["constraint_status"], "unresolved")
        obj = intent("new_console", "eks")
        con = replace(request("new_console", "eks"), chart_version="8.4.0")
        files = render_unified_review(obj, SAMPLE, con)
        chart = rows(files)["automq-byoc-console-chart"]
        self.assertEqual(chart["constraint_status"], "conflict")
        self.assertEqual(report_rows(assess_unified_preflight(files))["automq-byoc-console-chart"]["status"], "conflict")

    def test_synthetic_metadata_bridge_all_modes_and_immutable_package(self):
        for mode, platform in PATHS:
            files = bundle(mode, platform)
            initial = dict(files)
            self.assertEqual(assess_unified_preflight(files)["status"], "unknown")
            report = assess_unified_preflight(files, **matching_metadata(files))
            self.assertFalse(report["execution_available"])
            self.assertEqual(report["execution_status"], "not_executable")
            checked = report_rows(report)
            self.assertTrue(all(row["status"] == ("artifact_unverified" if row["kind"] in
                                                  ("image_reference", "chart_source") else "ready")
                                for row in checked.values()))
            self.assertEqual(report["local_metadata_ready"], mode != "new_console")
            self.assertEqual(files, initial)

    def test_missing_mismatch_invalid_unknown_and_unsupported_states(self):
        files = bundle()
        injected = matching_metadata(files)
        injected["cli"] = {"present": False, "query_succeeded": None, "version_json": None}
        self.assertEqual(report_rows(assess_unified_preflight(files, **injected))["terraform"]["status"], "not_installed")
        injected["cli"] = {"present": True, "query_succeeded": True, "version_json": '{"terraform_version":"1.8.0"}'}
        self.assertEqual(report_rows(assess_unified_preflight(files, **injected))["terraform"]["status"], "version_mismatch")
        injected["provider_records"]["hashicorp/random"]["version"] = "3.7.0"
        self.assertEqual(report_rows(assess_unified_preflight(files, **injected))["hashicorp/random"]["status"], "version_mismatch")
        injected["provider_records"]["hashicorp/http"]["cached"] = False
        self.assertEqual(report_rows(assess_unified_preflight(files, **injected))["hashicorp/http"]["status"], "dependency_unprepared")
        del injected["provider_records"]["automq/automq"]
        self.assertEqual(report_rows(assess_unified_preflight(files, **injected))["automq/automq"]["status"], "unknown")
        injected["lock"] = {"present": True, "text": "SYNTHETIC_INVALID"}
        report = assess_unified_preflight(files, **injected)
        self.assertEqual(report_rows(report)["hashicorp/aws"]["status"], "metadata_invalid")
        self.assertNotIn("SYNTHETIC_INVALID", json.dumps(report))
        self.assertFalse(report["local_metadata_ready"])

    def test_tampering_mismatched_mode_and_no_io(self):
        obj, con = intent(), request("new_console", "ec2")
        files = render_unified_review(obj, SAMPLE, con)
        for name in ("manifest.json", "console/console-config.json", "terraform/prerequisites.json", "review/preflight.json"):
            changed = dict(files, **{name: files[name] + " "})
            self.assertRaises(ValueError, assess_unified_preflight, changed)
        for other in (request("existing_console", "ec2"), request("new_console", "eks"),
                      request("new_console", "ec2", "zh-CN")):
            self.assertRaises(ValueError, render_unified_review, obj, SAMPLE, other)
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            self.assertFalse(assess_unified_preflight(files)["execution_available"])
