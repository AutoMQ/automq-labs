"""Explicit local native package preflight; no init, plan, provider or cloud call."""
from hashlib import sha256
import os
import shutil
import subprocess
import tempfile

from i18n import tr
from native_terraform_metadata import decode_json as _json, normalize_cli, normalize_lock
from native_terraform_package import PROVIDER_VERSION, DIRECT_HELM_PROVIDER_VERSION
from native_endpoint_rule import RULE, check_root
from native_terraform_ec2_console import (
    KIND as EC2_KIND, VERSION as EC2_VERSION, ADDRESSES as EC2_ADDRESSES,
    PUBLIC_KIND, PUBLIC_ADDRESSES, GROUP_KIND, GROUP_ADDRESSES, BOTH_KIND, KEY_KIND, KEY_ADDRESSES, key_path,
)

from native_eks_resources import KINDS as EKS_AWS, HELM as EKS_HELM
from native_storage import KINDS as STORAGE_KINDS, VOLUME, mounts
from native_private_zone import ADDRESS as DNS_ADDRESS, KIND as DNS_KIND
from native_runtime_secret import KIND as SECRET_KIND, ADDRESSES as SECRET_ADDRESSES, CLI as SECRET_CLI
from native_runtime_iam import KINDS as IAM_KINDS
from native_data_bucket import KIND as DATA_KIND, ADDRESSES as DATA_ADDRESSES
from native_terraform_foundation import KIND as SG_KIND, ADDRESS as SG_ADDRESS, VERSION as SG_VERSION

MAX_BYTES = 256 * 1024
FILES = {"main.tf.json", "ordinary.auto.tfvars.json", "README.md"}
VERIFY_KIND = 'native_verification_client'
KINDS = {
    **{k: ('hashicorp/aws', SG_VERSION, v) for k, v in EKS_AWS.items()},
    **{k: ('hashicorp/helm', DIRECT_HELM_PROVIDER_VERSION, v) for k, v in EKS_HELM.items()},
    **{kind: ('hashicorp/aws', SG_VERSION, addresses) for kind, addresses in STORAGE_KINDS.items()},
    'native_helm_with_volume': ('hashicorp/helm', DIRECT_HELM_PROVIDER_VERSION, VOLUME),
    DNS_KIND: ('hashicorp/aws', SG_VERSION, DNS_ADDRESS),
    SECRET_KIND: ('hashicorp/aws', SG_VERSION, SECRET_ADDRESSES),
    VERIFY_KIND: ("hashicorp/aws", SG_VERSION, "aws_instance.verifier"),
    "native_terraform_kafka_phase": ("automq/automq", PROVIDER_VERSION, "automq_kafka_instance.kafka"),
    "native_terraform_helm_phase": ("hashicorp/helm", DIRECT_HELM_PROVIDER_VERSION, "helm_release.kafka"),
    "native_terraform_console_helm_phase": ("hashicorp/helm", DIRECT_HELM_PROVIDER_VERSION, "helm_release.console"),
    **{kind: ('hashicorp/aws', SG_VERSION, addresses) for kind, addresses in IAM_KINDS.items()},
    DATA_KIND: ("hashicorp/aws", SG_VERSION, DATA_ADDRESSES),
    SG_KIND: ("hashicorp/aws", SG_VERSION, SG_ADDRESS),
    EC2_KIND: ("hashicorp/aws", EC2_VERSION, list(EC2_ADDRESSES)),
    GROUP_KIND: ("hashicorp/aws", EC2_VERSION, list(GROUP_ADDRESSES)),
    BOTH_KIND: ("hashicorp/aws", EC2_VERSION, list(PUBLIC_ADDRESSES)),
    KEY_KIND: ("hashicorp/aws", EC2_VERSION, list(KEY_ADDRESSES)),
    PUBLIC_KIND: ("hashicorp/aws", EC2_VERSION, list(PUBLIC_ADDRESSES)),
}


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or nonregular metadata file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Metadata file too large")
    return data


for _kind in (EC2_KIND, GROUP_KIND, BOTH_KIND, KEY_KIND, PUBLIC_KIND):
    _base = [r for r in KINDS[_kind][2] if r not in EC2_ADDRESSES] + ['aws_instance.console']
    for _suffix, _owned in (('', KINDS[_kind][2]), ('_retained', sorted(_base + ['aws_volume_attachment.console_data'])),
                            ('_efs', sorted(_base + mounts(1))), ('_reuse', sorted(_base))):
        KINDS[_kind + _suffix] = ('hashicorp/aws', EC2_VERSION, _owned)
        if _kind in (GROUP_KIND, BOTH_KIND, PUBLIC_KIND):
            KINDS[_kind + _suffix + '_endpoint'] = ('hashicorp/aws', EC2_VERSION, sorted([*_owned, RULE]))


def inspect_package(directory):
    """Verify only the expected fixed files and declared native resource type."""
    manifest = _json(_read(directory / "manifest.json"))
    kind = manifest["kind"]
    provider, version, owned = KINDS[kind]
    kind = kind.removesuffix("_endpoint").removesuffix('_retained').removesuffix('_efs').removesuffix('_reuse') if kind.startswith('native_terraform_ec2_') else kind
    deferred = manifest.get("operator_key") == "ed25519-v1"
    expected_files = FILES | {"prepare-console-key.py"} if deferred else FILES
    if (("operator_key" in manifest and not deferred)
            or (deferred and kind not in (KEY_KIND, BOTH_KIND, PUBLIC_KIND)) or (kind in (KEY_KIND, BOTH_KIND) and not deferred)
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or manifest["status"] != "requires_prepared_target" or manifest["owned_resource"] != owned
            or manifest["provider_version"] != version or set(manifest["file_sha256"]) != expected_files):
        raise ValueError("Invalid native package")
    files = {name: _read(directory / name) for name in expected_files}
    if any(sha256(text).hexdigest() != manifest["file_sha256"][name] for name, text in files.items()):
        raise ValueError("Native package file mismatch")
    root = _json(files["main.tf.json"])
    auto = _json(files["ordinary.auto.tfvars.json"])
    addresses = [owned] if isinstance(owned, str) else owned
    actual = sorted(resource + "." + name for resource, definitions in root["resource"].items()
                    for name in definitions)
    if (actual != sorted(addresses)
            or root["terraform"]["required_version"] != (SECRET_CLI if kind == SECRET_KIND else ">= 1.9.0, < 2.0.0")):
        raise ValueError("Invalid native root")
    declared = root["terraform"]["required_providers"]
    if declared != {provider.split("/")[1]: {"source": provider, "version": "= " + version}}:
        raise ValueError("Invalid provider declaration")
    allowed = ({"ordinary", "environment_id", "console_endpoint", "prepared_compute_specs", "prepared_features"}
               if provider == "automq/automq" else
               {"ordinary", "kubeconfig_path", "kube_context", "namespace",
                "reviewed_values_path", "reviewed_values_sha256"})
    if kind == "native_terraform_console_helm_phase":
        allowed = {"ordinary", "kubeconfig_path", "reviewed_chart_path", "reviewed_values_path"}
    elif kind == SECRET_KIND:
        path = root["variable"].pop("runtime_path")
        if path.get("ephemeral") is not True or not path.get("default"):
            raise ValueError("Missing ephemeral runtime path")
        allowed = {"ordinary"}
    elif kind in EKS_HELM:
        allowed = {'ordinary', 'kubeconfig_path'}
    elif kind in STORAGE_KINDS or kind in EKS_AWS:
        allowed = {'ordinary'}
    elif kind in IAM_KINDS:
        from native_runtime_iam import _patterns
        allowed = {'ordinary', *_patterns(auto['ordinary'])}
    elif kind in (EC2_KIND, GROUP_KIND, BOTH_KIND, KEY_KIND, PUBLIC_KIND, SG_KIND, VERIFY_KIND, DATA_KIND, DNS_KIND):
        allowed = {"ordinary"}
        if kind in (EC2_KIND, GROUP_KIND, BOTH_KIND, KEY_KIND, PUBLIC_KIND) and (directory.parent / '.wizard-delivery').is_file():
            from native_terraform_cloud_init import RECEIVER
            if RECEIVER not in root['resource']['aws_instance']['console']['user_data']:
                allowed.update(('runtime_secret_arn', 'runtime_secret_version'))
            if not root['resource']['aws_instance']['console']['user_data'].startswith('#cloud-config'):
                raise ValueError('Missing instance initialization')
    if RULE in addresses:
        check_root(directory, root)
    elif "route53_ingress" in auto["ordinary"]:
        raise ValueError("Missing endpoint rule")
    if deferred:
        if (not (directory.parent / ".wizard-delivery").is_file()
                or auto["ordinary"]["generated_key"] is not True
                or root["resource"]["aws_key_pair"]["console"]["key_name"] != "${var.ordinary.key_name}"
                or root["resource"]["aws_instance"]["console"]["key_name"] != "${aws_key_pair.console.key_name}"
                or root["resource"]["aws_key_pair"]["console"]["public_key"] != '${trimspace(file("${path.module}/${var.ordinary.key_name}.pub"))}'):
            raise ValueError("Unexpected key binding")
    elif kind == PUBLIC_KIND:
        from native_terraform_lifecycle import _digest, NativeError
        try:
            if _digest(key_path(directory), private=True) != manifest.get("private_key_sha256"):
                raise ValueError("The native Console SSH key differs from its original review")
        except NativeError:
            raise ValueError("The native Console SSH key could not be verified") from None
    if provider == "automq/automq" and "file_system_param" in auto["ordinary"]["compute_specs"]:
        allowed.add("prepared_filesystem")
    if (set(root["variable"]) != allowed or "ordinary" not in auto
            or not set(auto) <= allowed or set(manifest["required_external_inputs"]) != allowed - set(auto)):
        raise ValueError("Inconsistent native inputs")
    return provider, version, sorted(allowed - set(auto))


def local_version(directory):
    """Controlled version-only process; actual user explicitly requests check."""
    executable = shutil.which("terraform")
    if not executable:
        return False, None
    # Do not inherit credentials, CLI configuration, TF_VAR values or external
    # plugin configuration. Version is local metadata, not runtime proof.
    with tempfile.TemporaryDirectory(prefix="automq-tf-version-") as home:
        env = {"PATH": os.defpath, "HOME": home, "CHECKPOINT_DISABLE": "1",
               "TF_IN_AUTOMATION": "1", "TF_CLI_CONFIG_FILE": os.path.join(home, "empty.tfrc")}
        with open(env["TF_CLI_CONFIG_FILE"], "w", encoding="utf-8"):
            pass
        try:
            result = subprocess.run([executable, "version", "-json"], cwd=directory,
                                    env=env, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return True, None
    if result.returncode != 0 or len(result.stdout) > MAX_BYTES:
        return True, None
    try:
        return True, result.stdout.decode("utf-8")
    except UnicodeError:
        return True, None


def preflight(directory, *, query=local_version):
    try:
        provider, version, external = inspect_package(directory)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return "package_invalid", {}
    present, result = query(directory)
    cli = normalize_cli(present, result is not None, result)
    report = {"provider": provider, "required": version, "cli_version": cli["version"],
              "local_runtime_verified": False, "prepared_target_verified": False,
              "required_external_inputs": external}
    if cli["status"] == "missing":
        return "not_installed", report
    if cli["status"] != "known":
        return "unknown", report
    parts = tuple(map(int, cli["version"].split(".")))
    minimum = (1, 11, 0) if _json(_read(directory / "manifest.json"))["kind"] == SECRET_KIND else (1, 9, 0)
    if not (minimum <= parts < (2, 0, 0)):
        return "version_mismatch", report
    lock_path = directory / ".terraform.lock.hcl"
    if not lock_path.exists() and not lock_path.is_symlink():
        return "dependency_unprepared", report
    try:
        lock = normalize_lock([provider], True, _read(lock_path).decode("utf-8"))
    except (OSError, ValueError, UnicodeError):
        return "metadata_invalid", report
    if lock["status"] != "known":
        return "metadata_invalid", report
    locked = lock["providers"][provider]["version"]
    if locked is None:
        return "dependency_unprepared", report
    if locked != version:
        return "version_mismatch", report
    # Version metadata is not evidence that provider binaries are executable.
    try:
        selections = _json(result).get("provider_selections")
        selected = selections.get("registry.terraform.io/" + provider) if isinstance(selections, dict) else None
    except (ValueError, AttributeError):
        return "metadata_invalid", report
    if selected is None:
        return "unknown", report
    if selected != version:
        return "version_mismatch", report
    return "metadata_matches", report


MESSAGES = {
    "package_invalid": "Native Terraform package is invalid or has changed. Export a fresh package.",
    "not_installed": 'Terraform CLI was not found. Install a supported version and make sure this terminal can find it on PATH.',
    'Local metadata is incomplete. Check the Terraform CLI version and the provider records for this package.': "Local Terraform or provider metadata is inconclusive.",
    "version_mismatch": 'The local Terraform CLI or provider version does not match this package. Check the required versions before continuing.',
    "dependency_unprepared": 'A provider lock or initialization record is missing. Check that you prepared the dependencies in this package directory.',
    "metadata_invalid": 'Cannot read valid local dependency metadata. Check the provider lock and initialization records, then run the check again.',
    "metadata_matches": 'Recorded CLI and provider versions match. This check does not test runtime compatibility or the target environment.',
}


def run_check(directory):
    try:
        status, details = preflight(directory)
    except KeyboardInterrupt:
        print(tr("Terraform handoff cancelled."))
        return 130
    print(tr(MESSAGES[status]))
    if details:
        print(tr("Required provider: {0} {1}", details["provider"], details["required"]))
        print(tr('Before deploying, supply the remaining inputs and verify which resources this deployment owns.'))
        if details.get("required_external_inputs"):
            print(tr("Remaining package inputs: {0}", ", ".join(details["required_external_inputs"])))
    return 0 if status == "metadata_matches" else 1
