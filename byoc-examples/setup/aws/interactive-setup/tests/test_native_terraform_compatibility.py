"""All historic/current review formats through one read-only inspection API."""
import json
import unittest
from unittest.mock import patch

from native_terraform_contract import Intent, render_review_bundle
from native_terraform_review import render_review_v2
from native_terraform_preflight import render_preflight_review
from native_terraform_config import render_configuration_review
from native_terraform_console import render_console_review
from native_terraform_unified import render_unified_review
from native_terraform_compatibility import inspect_review_artifacts, FORMATS
from test_native_terraform_contract import fixture
from test_native_terraform_config import intent, SAMPLE, PATHS
from test_native_terraform_console import request


def bundles(mode="new_console", platform="ec2", language="en"):
    obj = intent(mode, platform, language)
    con = request(mode, platform, language)
    return (render_review_bundle(Intent.from_fixture(fixture(mode, platform, language))),
            render_review_v2(obj), render_preflight_review(obj), render_configuration_review(obj, SAMPLE),
            render_unified_review(obj, SAMPLE, con), render_console_review(con))


def replace_manifest(files, **changes):
    doc = json.loads(files["manifest.json"])
    doc.update(changes)
    return dict(files, **{"manifest.json": json.dumps(doc)})


class CompatibilityTests(unittest.TestCase):
    def test_all_six_formats_five_paths_bilingual(self):
        statuses = ["verified_historical"] * 4 + ["verified_unified", "verified_console"]
        for mode, platform in PATHS:
            for language in ("en", "zh-CN"):
                for files, state in zip(bundles(mode, platform, language), statuses):
                    with self.subTest(mode=mode, platform=platform, language=language, state=state):
                        before = dict(files)
                        report = inspect_review_artifacts(files, language)
                        manifest = json.loads(files["manifest.json"])
                        self.assertEqual(report["status"], state)
                        self.assertTrue(report["verified"])
                        self.assertEqual(report["bundle_kind"], manifest["bundle_kind"])
                        self.assertEqual(report["schema_version"], manifest["schema_version"])
                        self.assertEqual(report["mode"], mode)
                        self.assertFalse(report["execution_available"])
                        self.assertEqual(report["execution_status"], "not_executable")
                        self.assertEqual(files, before)
        self.assertEqual(len(FORMATS), 6)

    def test_missing_or_unsupported_format_is_not_legacy_adoption(self):
        for files in ({}, {"existing-deployment.json": "{}"}):
            result = inspect_review_artifacts(files)
            self.assertEqual(result["status"], "no_manifest")
            self.assertIn("original workflow", result["message"])
            self.assertFalse(result["verified"])
        files = bundles()[0]
        result = inspect_review_artifacts(replace_manifest(files, bundle_kind="SYNTHETIC_UNKNOWN", schema_version=99))
        self.assertEqual(result["status"], "unsupported_format")
        self.assertNotIn("SYNTHETIC_UNKNOWN", json.dumps(result))
        self.assertIsNone(result["bundle_kind"])

    def test_version_kind_mismatch_and_nonexecutable_boundary(self):
        for files in bundles():
            meta = json.loads(files["manifest.json"])
            result = inspect_review_artifacts(replace_manifest(files, schema_version=meta["schema_version"] + 1))
            self.assertEqual(result["status"], "version_kind_mismatch")
            self.assertFalse(result["verified"])
            self.assertEqual(result["schema_version"], meta["schema_version"] + 1)
            self.assertEqual(result["expected_schema_version"], meta["schema_version"])
            self.assertEqual(inspect_review_artifacts(replace_manifest(files, execution_status="executable"))["status"],
                             "invalid_manifest")
            self.assertEqual(inspect_review_artifacts(replace_manifest(files, schema_version=True))["status"],
                             "invalid_manifest")

    def test_missing_extra_and_altered_files(self):
        for files in bundles():
            for name in files:
                if name == "manifest.json":
                    continue
                missing = dict(files)
                del missing[name]
                self.assertEqual(inspect_review_artifacts(missing)["status"], "artifact_set_mismatch")
                changed = dict(files, **{name: files[name] + " "})
                result = inspect_review_artifacts(changed)
                self.assertEqual(result["status"], "invalid_bundle")
                self.assertFalse(result["verified"])
            self.assertEqual(inspect_review_artifacts(dict(files, **{"extra.tf": "fixture"}))["status"],
                             "artifact_set_mismatch")

    def test_forged_manifest_still_rejects_noncanonical_content(self):
        files = bundles()[-2]
        meta = json.loads(files["manifest.json"])
        forged = dict(meta["artifacts"])
        forged["README.md"] = "0" * 64
        result = inspect_review_artifacts(replace_manifest(files, artifacts=forged))
        self.assertEqual(result["status"], "invalid_bundle")
        artifact = files["console/console-config.json"] + " "
        from hashlib import sha256
        forged = dict(meta["artifacts"], **{"console/console-config.json": sha256(artifact.encode()).hexdigest()})
        forged_files = replace_manifest(dict(files, **{"console/console-config.json": artifact}), artifacts=forged)
        self.assertEqual(inspect_review_artifacts(forged_files)["status"], "invalid_bundle")

    def test_malformed_manifest_and_raw_data_never_echo(self):
        for raw in ("SYNTHETIC_PRIVATE_MARKER", "null", "[]",
                    '{"bundle_kind":"a","bundle_kind":"b"}',
                    '{"bundle_kind":{},"schema_version":1}'):
            result = inspect_review_artifacts({"manifest.json": raw})
            self.assertEqual(result["status"], "invalid_manifest")
            self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(result))
        self.assertEqual(inspect_review_artifacts({"manifest.json": 1})["status"], "invalid_bundle")

    def test_language_is_explicit_and_no_io(self):
        files = bundles(language="zh-CN")[-2]
        self.assertEqual(inspect_review_artifacts(files)["language"], "en")
        zh = inspect_review_artifacts(files, "zh-CN")
        self.assertIn("统一评审包", zh["message"])
        self.assertRaises(ValueError, inspect_review_artifacts, files, "unknown")
        with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
                patch("subprocess.run", side_effect=AssertionError("unexpected process")), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            self.assertTrue(inspect_review_artifacts(files)["verified"])
