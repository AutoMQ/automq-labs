"""Exercise the real setup entry without AWS or Terraform operations."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import setup
from i18n import use_language
from native_terraform_handoff import make_handoff, reviewed_request, save_review_handoff


def request(mode="new_console", platform="ec2", wal="s3", zones=1):
    return {
        "mode": mode, "platform": platform, "availability_zones": zones, "wal": wal,
        "ordinary": {"name": "fixture-kafka", "version": "5.5.16", "node_count": 3,
                     "instance_type": "m7g.xlarge", "schema_registry": True,
                     "efs_throughput": 25 if wal == "efs" else None},
        "console": {"release": "8.4.13" if mode == "new_console" and platform == "ec2" else None,
                    "name_prefix": "fixture-console" if mode == "new_console" and platform == "ec2" else None,
                    "instance_type": "t3.large" if mode == "new_console" and platform == "ec2" else None,
                    "chart_version": None},
    }


class HandoffTests(unittest.TestCase):
    def test_source_variables_and_no_executable_root(self):
        for mode in ("new_console", "existing_console"):
            for wal, zones in (("s3", 1), ("ebs", 1), ("efs", 3)):
                with self.subTest(mode=mode, wal=wal):
                    files, ready = make_handoff(request(mode, "ec2", wal, zones), "en")
                    self.assertTrue(ready)
                    manifest = json.loads(files["manifest.json"])
                    self.assertEqual(manifest["execution_status"], "not_executable")
                    self.assertEqual(manifest["candidate_compatibility"], "conflict")
                    self.assertEqual(manifest["dependency_status"], "not_checked")
                    self.assertEqual(json.loads(files["kafka.ordinary.tfvars.json"]),
                                     dict(instance_name="fixture-kafka", automq_version="5.5.16",
                                          broker_instance_type="m7g.xlarge", availability_zone_count=zones,
                                          schema_registry_enabled=True, wal_mode={"s3": "S3WAL", "ebs": "EBSWAL", "efs": "FSWAL"}[wal],
                                          **({"efs_wal_throughput_mibps_per_file_system": 25} if wal == "efs" else {})))
                    self.assertEqual("console.ordinary.tfvars.json" in files, mode == "new_console")
                    if mode == "new_console":
                        self.assertEqual(json.loads(files["console.ordinary.tfvars.json"]),
                                         {"console_image": "automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws",
                                          "name_prefix": "fixture-console", "console_instance_type": "t3.large"})
                    self.assertFalse(any(n.endswith((".tf", ".tf.json", ".sh", ".tfstate")) for n in files))
                    self.assertIn("= 0.4.6", files["manifest.json"])

    def test_incompatible_fields_never_generate_variables(self):
        cases = [request("new_console", "eks"), request("existing_console", "eks"),
                 request("direct_eks", "eks"), request(wal="fsx"), request(wal="efs", zones=1),
                 request(wal="ebs", zones=3)]
        count = request()
        count["ordinary"]["node_count"] = 6
        missing = request()
        missing["console"]["release"] = None
        cases.extend((count, missing))
        for value in cases:
            with self.subTest(value=value):
                files, ready = make_handoff(value, "en")
                self.assertFalse(ready)
                self.assertEqual(set(files), {"README.md", "manifest.json"})
                self.assertTrue(json.loads(files["manifest.json"])["errors"])

    def test_real_cli_bilingual_all_paths_and_failure_codes(self):
        for lang in ("en", "zh-CN"):
            for mode, platform in (("new_console", "ec2"), ("existing_console", "ec2"),
                                   ("new_console", "eks"), ("existing_console", "eks"), ("direct_eks", "eks")):
                with self.subTest(lang=lang, mode=mode, platform=platform), tempfile.TemporaryDirectory() as tmp:
                    target, source = Path(tmp) / "out", Path(tmp) / "input.json"
                    source.write_text(json.dumps(request(mode, platform)), encoding="utf-8")
                    output = io.StringIO()
                    with patch("setup.run_setup", side_effect=AssertionError("legacy entry called")), contextlib.redirect_stdout(output):
                        result = setup.main(["--lang", lang, "--ui", "plain", "--terraform-handoff", str(target),
                                             "--terraform-input", str(source)])
                    self.assertEqual(result, 0 if platform == "ec2" else 1)
                    self.assertTrue((target / "manifest.json").is_file())
                    doc = (target / "README.md").read_text()
                    self.assertIn("不是可部署" if lang == "zh-CN" else "not a deployable", doc)

    def test_invalid_input_no_overwrite_or_raw_values(self):
        with tempfile.TemporaryDirectory() as t, contextlib.redirect_stdout(io.StringIO()) as output:
            source, target = Path(t) / "input.json", Path(t) / "out"
            source.write_text('{"unexpected":"SYNTHETIC_PRIVATE_MARKER"}')
            args = ["--ui", "plain", "--terraform-handoff", str(target), "--terraform-input", str(source)]
            self.assertEqual(setup.main(args), 1)
            self.assertFalse(target.exists())
            self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", output.getvalue())
            source.write_text(json.dumps(request()))
            target.mkdir()
            (target / "keep").write_text("old")
            self.assertEqual(setup.main(args), 1)
            self.assertEqual(list(target.iterdir()), [target / "keep"])

    def test_interactive_entry_and_cancel(self):
        with tempfile.TemporaryDirectory() as t, patch("setup.UI") as mocked:
            out = Path(t) / "out"
            ui = mocked.return_value
            ui.choose.side_effect = [(v, "") for v in ("existing_console", "ec2", "1", "s3", "yes")]
            ui.prompt.side_effect = ["fixture-kafka", "5.5.16", "3", "m7g.xlarge"]
            with patch("setup.run_setup", side_effect=AssertionError("legacy entry called")):
                self.assertEqual(setup.main(["--ui", "plain", "--terraform-handoff", str(out)]), 0)
                self.assertTrue((out / "kafka.ordinary.tfvars.json").exists())
                ui.choose.side_effect = setup.Back
                cancelled = Path(t) / "cancelled"
                self.assertEqual(setup.main(["--ui", "plain", "--terraform-handoff", str(cancelled)]), 130)
                self.assertFalse(cancelled.exists())

    def test_incompatible_arguments(self):
        for args in (["--output", "unused", "--terraform-input", "unused"],
                     ["--terraform-handoff", "unused", "--preview"],
                     ["--terraform-handoff", "unused", "--instance-configs", "unused"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                setup.main(args)
            self.assertEqual(error.exception.code, 2)


    def test_reviewed_handoff_is_additive_and_never_reads_protected_fields(self):
        state = {"console_mode": "new", "deploy_type": "IAAS", "az_count": 1,
                 "name": "fixture-kafka", "node_count": 3, "instance_type": "m7g.xlarge",
                 "wal": "S3WAL", "schema": True,
                 "home": {"image": "automq.azurecr.io/automq/automq-byoc-console:8.4.13-aws",
                          "secret": "SYNTHETIC_PRIVATE_MARKER"},
                 "api_credentials": "SYNTHETIC_PRIVATE_MARKER"}
        with tempfile.TemporaryDirectory() as tmp, use_language("zh-CN"):
            directory = Path(tmp)
            ui = Mock()
            save_review_handoff(ui, directory, state, kafka_version="5.5.9")
            target = directory / "terraform-ordinary-handoff"
            files = {p.name: p.read_bytes() for p in target.iterdir()}
            manifest = json.loads(files["manifest.json"])
            self.assertEqual(manifest["status"], "partial_ordinary_variables")
            self.assertIsNone(manifest["ordinary_request"]["console"]["name_prefix"])
            self.assertEqual(json.loads(files["console.ordinary.tfvars.json"])["console_image"],
                             state["home"]["image"])
            self.assertNotIn("name_prefix", json.loads(files["console.ordinary.tfvars.json"]))
            self.assertNotIn(b"SYNTHETIC_PRIVATE_MARKER", b"".join(files.values()))
            self.assertIn("没有代填", files["README.md"].decode())
            state["name"] = "changed-kafka"
            save_review_handoff(ui, directory, state, kafka_version="5.5.9")
            self.assertEqual(files, {p.name: p.read_bytes() for p in target.iterdir()})
            self.assertIn("没有替换已有文件", str(ui.explain.call_args))
        with tempfile.TemporaryDirectory() as tmp:
            state.pop("node_count")
            save_review_handoff(Mock(), Path(tmp), state, kafka_version="5.5.9")
            self.assertFalse((Path(tmp) / "terraform-ordinary-handoff").exists())


    def test_review_only_records_nonsecret_choice_and_unmapped_markers(self):
        from native_terraform_handoff import reviewed_console_metadata, reviewed_console_security_choices
        state = {"description": "Fixture description", "tags": [{"name": "Team", "value": "Dev"}],
                 "deploy_type": "IAAS", "dns_mode": "public", "client_cidrs": ["10.0.0.0/8"],
                 "metrics": {"password": "SYNTHETIC_PRIVATE_MARKER"},
                 "instance_configs": {"unknown": "SYNTHETIC_PRIVATE_MARKER"},
                 "auth": ["mtls"], "transport": ["tls"],
                 "tls_material": {"certificateAuthority": "SYNTHETIC_PRIVATE_MARKER"}}
        metadata, gaps = reviewed_console_metadata(state)
        choices = reviewed_console_security_choices(state)
        self.assertEqual(metadata, {"description": state["description"], "tags": state["tags"]})
        self.assertEqual(set(gaps), {"public_dns", "managed_inbound_rules", "metrics", "instance_configs"})
        self.assertEqual(choices, {"authentication_methods": ["mtls"], "transit_encryption_modes": ["tls"],
                                   "certificate_authority_required": True})
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps([metadata, gaps, choices]))
