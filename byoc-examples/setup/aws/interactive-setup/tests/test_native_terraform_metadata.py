"""Offline synthetic Terraform metadata normalization tests."""
import json
import unittest
from unittest.mock import patch

from native_terraform_metadata import (MODULES, metadata_review, normalize_cli,
                                        normalize_inventory, normalize_lock)

PROVIDERS = ("hashicorp/aws", "automq/automq")
MODULE = "byoc-examples/setup/aws/ec2/automq-cluster"
REV = "a" * 40
LOCK = '''# This file is maintained automatically.
provider "registry.terraform.io/hashicorp/aws" {
  version = "6.13.0"
  constraints = ">= 5.0, < 7.0"
  hashes = [
    "synthetic-hash"
  ]
}
provider "registry.terraform.io/automq/automq" {
  version = "0.4.10"
}
'''


class MetadataTests(unittest.TestCase):
    def test_cli_absent_unknown_and_valid(self):
        for args, expected in (
            ((False, None, None), "missing"),
            ((True, None, None), "unknown"),
            ((True, False, '{"terraform_version":"1.9.0"}'), "unknown"),
            ((True, True, '{"terraform_version":"1.10.0","platform":"fixture"}'), "known"),
            ((True, True, '{"terraform_version":"1.9.0-beta"}'), "invalid"),
            ((True, True, '{"terraform_version":"1.9.0","terraform_version":"2.0.0"}'), "invalid"),
            ((True, True, '[]'), "invalid"),
            ((1, True, '{}'), "invalid"),
        ):
            result = normalize_cli(*args)
            self.assertEqual(result["status"], expected)
            self.assertEqual(result["version"], "1.10.0" if expected == "known" else None)

    def test_lock_version_metadata(self):
        actual = normalize_lock(PROVIDERS, True, LOCK)
        self.assertEqual(actual["status"], "known")
        self.assertEqual(actual["providers"]["hashicorp/aws"], {"status": "known", "version": "6.13.0"})
        self.assertEqual(actual["providers"]["automq/automq"]["version"], "0.4.10")
        self.assertNotIn("synthetic-hash", json.dumps(actual))
        missing = normalize_lock(PROVIDERS + ("hashicorp/helm",), True, LOCK)
        self.assertEqual(missing["providers"]["hashicorp/helm"], {"status": "missing", "version": None})
        self.assertEqual(normalize_lock(PROVIDERS, False)["status"], "missing")
        self.assertEqual(normalize_lock(PROVIDERS)["status"], "unknown")

    def test_lock_invalid_no_partial_matches(self):
        for raw in (LOCK[:-2], LOCK + 'provider "registry.terraform.io/hashicorp/aws" {\n version = "6.0.0"\n}',
                    LOCK.replace('version = "6.13.0"', 'version = "6.13.0"\n version = "6.12.0"'),
                    LOCK + "arbitrary = 1", LOCK.replace('"0.4.10"', '"not-a-version"'),
                    LOCK.replace('hashes = [', 'unexpected = ['), "x" * 262145):
            result = normalize_lock(PROVIDERS, True, raw)
            self.assertEqual(result["status"], "invalid")
            self.assertTrue(all(row["version"] is None for row in result["providers"].values()))

    def test_lock_hash_list_requires_separators_between_items(self):
        for content in ('"first"\n    "second"',
                        '"first"\n    # comment\n\n    "second",',
                        '"first",\n    "second"\n    "third"'):
            with self.subTest(content=content):
                raw = LOCK.replace('"synthetic-hash"', content)
                result = normalize_lock(PROVIDERS, True, raw)
                self.assertEqual(result["status"], "invalid")
                self.assertTrue(all(row["status"] == "invalid" and row["version"] is None
                                    for row in result["providers"].values()))
        # A comma is required BETWEEN items; the final item may omit it.
        for content in ('"first",\n    "second"', '"first",\n    "second",',
                        '"first",\n    # comment\n    "second"'):
            with self.subTest(content=content):
                result = normalize_lock(PROVIDERS, True, LOCK.replace('"synthetic-hash"', content))
                self.assertEqual(result["status"], "known")
                self.assertEqual(result["providers"]["hashicorp/aws"]["version"], "6.13.0")

    def test_invalid_lock_list_propagates_to_review_and_next_action(self):
        # Entirely synthetic ordinary metadata; the previous parser incorrectly
        # marked the otherwise matching set as ready.
        from native_terraform_unified import assess_unified_preflight
        from native_terraform_presentation import present_review_result
        from test_native_terraform_unified import bundle, matching_metadata
        for mode, platform in (("existing_console", "ec2"), ("direct_eks", "eks")):
            files = bundle(mode, platform)
            evidence = matching_metadata(files)
            self.assertTrue(assess_unified_preflight(files, **evidence)["local_metadata_ready"])
            evidence["lock"]["text"] = evidence["lock"]["text"].replace(
                "\n}", '\n  hashes = [\n    "first"\n    "second"\n  ]\n}', 1)
            report = assess_unified_preflight(files, **evidence)
            self.assertEqual(report["metadata"]["lock"]["status"], "invalid")
            self.assertFalse(report["local_metadata_ready"])
            self.assertFalse(report["execution_available"])
            providers = [row for row in report["checks"] if row["kind"] == "provider"]
            self.assertTrue(providers)
            self.assertTrue(all(row["status"] == "metadata_invalid" for row in providers))
            for language in ("en", "zh-CN"):
                with self.subTest(mode=mode, platform=platform, language=language):
                    screen = present_review_result(files, language, **evidence)
                    self.assertEqual(screen["status"], "review_requires_attention")
                    self.assertEqual(screen["next_action"]["id"], "resolve_dependency_issues")
                    self.assertEqual(screen["dependency_counts"]["metadata_invalid"], len(providers))
                    self.assertFalse(screen["local_metadata_ready"])
                    self.assertFalse(screen["execution_available"])

    def test_inventory_requires_explicit_data(self):
        modules = {MODULE: {"present": True, "initialized": True, "version": REV}}
        providers = {"hashicorp/aws": {"present": True, "initialized": True,
                                      "cached": True, "version": "6.13.0"}}
        actual = normalize_inventory(PROVIDERS, (MODULE,), providers, modules)
        self.assertEqual(actual["providers"]["hashicorp/aws"]["status"], "known")
        self.assertEqual(actual["providers"]["automq/automq"]["status"], "unknown")
        self.assertEqual(actual["modules"][MODULE]["status"], "known")
        for fields, expected in (({"cached": False}, "missing"), ({"initialized": None}, "unknown"),
                                 ({"version": None}, "unknown"), ({"present": "yes"}, "invalid"),
                                 ({"version": "/not/version"}, "invalid")):
            supplied = {"hashicorp/aws": dict(providers["hashicorp/aws"], **fields)}
            self.assertEqual(normalize_inventory(PROVIDERS, (), supplied)["providers"]["hashicorp/aws"]["status"],
                             expected)
        self.assertEqual(normalize_inventory((), (MODULE,), module_records={MODULE: {
            "present": True, "initialized": True, "version": "directory-name"}})["modules"][MODULE]["status"], "invalid")

    def test_preserve_version_mismatch_and_bilingual_review(self):
        args = {"cli": {"present": True, "query_succeeded": True, "version_json": '{"terraform_version":"1.9.0"}'},
                "lock": {"present": True, "text": LOCK},
                "provider_records": {"hashicorp/aws": {"present": True, "initialized": True,
                                                       "cached": True, "version": "6.12.0"}},
                "module_records": {MODULE: {"present": True, "initialized": False, "version": REV}}}
        en = metadata_review(PROVIDERS, (MODULE,), **args)
        zh = metadata_review(PROVIDERS, (MODULE,), language="zh-CN", **args)
        self.assertFalse(en["execution_available"])
        self.assertFalse(en["providers"]["hashicorp/aws"]["version_matches_lock"])
        self.assertEqual(en["providers"]["hashicorp/aws"]["version"], "6.12.0")
        self.assertEqual(en["providers"]["hashicorp/aws"]["lock_version"], "6.13.0")
        self.assertEqual(en["modules"][MODULE]["status"], "missing")
        self.assertNotEqual(en["messages"], zh["messages"])
        self.assertEqual({k:v for k,v in en.items() if k != "messages"},
                         {k:v for k,v in zh.items() if k != "messages"})

    def test_whitelist_and_raw_values_never_echo(self):
        marker = "SYNTHETIC_PRIVATE_MARKER"
        with self.assertRaises(ValueError) as caught:
            normalize_inventory((marker,), ())
        self.assertNotIn(marker, str(caught.exception))
        result = metadata_review(PROVIDERS, (MODULE,), cli={"present": True,
            "query_succeeded": True, "version_json": json.dumps({"terraform_version":"1.9.0","unrelated":marker})},
            provider_records={marker: {"version": marker}})
        self.assertNotIn(marker, json.dumps(result))
        self.assertEqual(result["providers"]["hashicorp/aws"]["status"], "unknown")

    def test_declared_dependency_subsets_do_not_leak_other_records(self):
        # These are synthetic expected subsets, not a native module graph.
        for providers in (("hashicorp/aws", "hashicorp/http", "hashicorp/random", "automq/automq"),
                          ("hashicorp/aws", "hashicorp/kubernetes", "hashicorp/helm", "automq/automq"),
                          ("hashicorp/aws", "automq/automq"),
                          ("hashicorp/aws", "automq/automq"),
                          ("hashicorp/aws", "hashicorp/kubernetes", "hashicorp/helm")):
            result = metadata_review(providers, (), lock={"present": True, "text": LOCK},
                                     provider_records={"automq/automq": {"present": True,
                                         "initialized": True, "cached": True, "version": "0.4.10"}})
            self.assertEqual(set(result["providers"]), set(providers))
            self.assertEqual(set(result["lock"]["providers"]), set(providers))
            self.assertFalse(result["execution_available"])

    def test_pure_no_file_process_or_network(self):
        with patch("builtins.open", side_effect=AssertionError("file access")), \
                patch("subprocess.run", side_effect=AssertionError("process")), \
                patch("socket.create_connection", side_effect=AssertionError("network")):
            self.assertFalse(metadata_review(PROVIDERS, tuple(sorted(MODULES)))["execution_available"])
