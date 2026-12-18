"""Explicit operator-owned native Kafka phase lifecycle.

The legacy deployment paths remain independent. Only an exact, independently
prepared native package and a saved, reviewed plan may execute. There are no
blind retries or imports. Approved recovery runs separately before this
lifecycle, with a fresh Terraform plan and the original ownership checks.
"""
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import uuid

from configuration_checkpoint import locked
from native_endpoint_rule import RULE, READS, check_plan as check_ingress
from core import SetupError
from i18n import tr
from native_terraform_metadata import decode_json as _json
from native_terraform_check import inspect_package, preflight, MESSAGES, KINDS

CONTROL = ".automq-native-lifecycle"
JOURNAL = "journal.json"
STATE = "terraform.tfstate"
PLAN_TIMEOUT = 300
APPLY_TIMEOUT = 3600
QUERY_TIMEOUT = 60
MAX_JSON = 32 * 1024 * 1024
STAGES = {"new", "planned_create", "planned_destroy", "installed", "destroyed", "uncertain"}
SENSITIVE_STATE_WARNING = "The pinned AutoMQ Provider can retain Kafka TLS private keys, metrics credentials or custom configuration in Terraform plan and state files. The wizard keeps them in private owner-only files and does not print their values, but Terraform state is not encrypted by this wizard. Continue only if this storage is approved; do not share these files."


class NativeError(Exception):
    pass


class KafkaCreateUnconfirmed(NativeError):
    """An earlier create attempt is recorded, but its outcome is unknown."""


class Route53ConnectTimeout(NativeError):
    """Only the failure category may leave the provider subprocess boundary."""


def route53_connect_timeout(stderr):
    # Require a specific destination and a connect timeout in the same
    # diagnostic. A generic provider timeout or IAM denial is insufficient.
    return any(re.search(rb'(?<![a-z0-9.-])route53[.]amazonaws[.]com:443(?![a-z0-9.])', line)
               and re.search(rb'connect(?:ion)? (?:timed out|timeout)|connecttimeoutexception', line)
               for line in (stderr or b'').lower().splitlines())


def explain_kafka_create(ui, *, timeout=False):
    from wizard_diagnostics import record_event
    record_event('deployment_check_failed', phase='kafka',
                 reason='route53-connect-timeout' if timeout else 'create-unconfirmed')
    ui.section(tr('Kafka creation is unconfirmed'))
    if timeout:
        ui.explain('! ' + tr('The connection to the Route 53 API timed out on TCP port 443.'))
    ui.explain('→ ' + tr('Check the cluster name and creation task in Console. Keep this folder and the Terraform state. Do not resubmit the request.'))
    if not timeout:
        ui.explain('• ' + tr('For private DNS, check the Console logs for a GetHostedZone timeout before changing network settings.'))
    ui.explain('• ' + tr('If Console uses a Route 53 interface endpoint, check that its security group allows TCP 443 from Console. Allowing the Kafka subnets alone may be insufficient.'))
    ui.explain('→ ' + tr('An operator must reconcile the Console result with Terraform state. Restarting the wizard will not retry this request.'))


def _fail(message):
    raise NativeError(message)


def _exists(path):
    return os.path.lexists(path)


def _private_regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        _fail("A native input, plan or state file is not an owner-only regular file.")
    return info


def _digest(path, *, private=False):
    if private:
        _private_regular(path)
    elif path.is_symlink() or not path.is_file():
        _fail("A native package file is missing or changed.")
    digest = sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _state_hash(directory):
    state = directory / STATE
    if _exists(state):
        return _digest(state, private=True)
    return None


def _addresses(address):
    return [address] if isinstance(address, str) else address


def _known_address(address):
    return address == "terraform_data.delivery" or any(address == resource for _, _, resource in KINDS.values())


def _lock_hash(directory):
    # The built-in terraform_data provider has no download or dependency lock.
    if directory.name == 'console-init':
        return _package(directory)[1]
    return _digest(directory / '.terraform.lock.hcl')


def _package(directory):
    builtin = directory.name == 'console-init'
    if not builtin:
        inspect_package(directory)
        address = _json((directory / "manifest.json").read_bytes())["owned_resource"]
    # No extra Terraform configuration, default variable files, workspace or
    # externally supplied state. The only extra inputs are explicit -var-file.
    for path in directory.iterdir():
        name = path.name
        if (name.endswith((".tf", ".tf.json", ".tfvars", ".tfvars.json"))
                and name not in ("main.tf.json", "ordinary.auto.tfvars.json")) or name == "terraform.tfstate.d":
            _fail("Native package contains unexpected Terraform configuration or workspace files.")
    data = directory / ".terraform"
    if _exists(data) and (data.is_symlink() or not data.is_dir()):
        _fail("The native Terraform data directory is not a local directory.")
    if _exists(data / "terraform.tfstate"):
        _fail("Cached Terraform backend configuration is not allowed in the native local package.")
    env_file = data / "environment"
    if _exists(env_file):
        if env_file.is_symlink() or not env_file.is_file() or env_file.read_text(encoding="utf-8").strip() != "default":
            _fail("Only the native package's default local Terraform workspace is supported.")
    if builtin:
        from native_console_init import package
        if _exists(directory / 'ordinary.auto.tfvars.json') or _exists(directory / '.terraform.lock.hcl'):
            _fail("Unexpected Console initialization input or provider lock.")
        return package(directory)
    # A generated root is not a signature; treat the local package as trusted
    # user-owned input, but refuse hidden backend, resource or provisioner paths.
    root = _json((directory / "main.tf.json").read_bytes())
    from native_storage import LOCAL
    storage_read = 'terraform_remote_state' in root.get('data', {})
    if storage_read:
        from native_eks_resources import DNS
        if directory.name == 'workload-iam':
            if root['data']['terraform_remote_state'] != DNS:
                _fail('Unexpected DNS dependency.')
        elif directory.name == 'runtime-iam':
            from native_runtime_iam import GROUP_STATE
            if root['data']['terraform_remote_state'] != GROUP_STATE:
                _fail('Unexpected IAM dependency.')
        elif root['data']['terraform_remote_state'] != LOCAL or directory.name not in ('console', 'kafka', 'mounts'):
            _fail('Unexpected storage dependency.')
        if RULE not in _addresses(address) and set(root['data']) != {'terraform_remote_state'}:
            _fail('Unexpected storage dependency.')
    tf = root.get("terraform", {})
    if set(tf) != {"required_version", "required_providers"} or set(root) != (
            {"terraform", "variable", "provider", "resource", "output"}
            | ({"data"} if storage_read or RULE in _addresses(address) else set())):
        _fail("Native package does not have the expected isolated resource root.")
    for owned in _addresses(address):
        resource, name = owned.split(".")
        definition = root["resource"][resource][name]
        if any(key in definition for key in ("provisioner", "connection", "provider", "count", "for_each")):
            _fail("Native package contains an unsupported execution or resource override.")
    return address, _digest(directory / "manifest.json")


def _control(directory):
    path = directory / CONTROL
    if not _exists(path):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        _fail("The native lifecycle folder must be private and owned by the current user.")
    return path


def _read_journal(control):
    path = control / JOURNAL
    if not _exists(path):
        return None
    _private_regular(path)
    if path.stat().st_size > 65536:
        _fail("The native lifecycle record is invalid.")
    value = _json(path.read_bytes())
    if (type(value) is not dict or type(value.get("schema_version")) is not int or value["schema_version"] != 1
            or value.get("stage") not in STAGES - {"new"}):
        _fail("The native lifecycle record is invalid.")
    stage = value["stage"]
    common = {"schema_version", "stage", "address", "package_sha256", "state_sha256", "variables_sha256", "lock_sha256"}
    planned = stage in ("planned_create", "planned_destroy", "uncertain")
    recovery = 'rejection_sha256' in value
    if recovery:
        common.add('rejection_sha256')
    if (set(value) != common | ({"plan_file", "plan_sha256"} if planned else set())
            or not _known_address(value["address"])
            or any(type(value[key]) is not str or not re.fullmatch(r"[0-9a-f]{64}", value[key])
                   for key in ("package_sha256", "variables_sha256", "lock_sha256"))
            or (value["state_sha256"] is not None and (type(value["state_sha256"]) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", value["state_sha256"])))
            or (stage in ("installed", "destroyed", "planned_destroy") and value["state_sha256"] is None)
            or (stage == "planned_create" and not recovery and value["state_sha256"] is not None)
            or (planned and (type(value["plan_file"]) is not str or
                not re.fullmatch(r"plan-[0-9a-f]{32}\.tfplan", value["plan_file"]) or
                type(value["plan_sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", value["plan_sha256"])))):
        _fail("The native lifecycle record is invalid.")
    if recovery:
        from native_kafka_recovery import verify_recovery
        verify_recovery(control, value)
    return value


def _write_journal(control, value):
    fd, name = tempfile.mkstemp(prefix=".journal-", dir=control)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"schema_version": 1, **value}, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(name, control / JOURNAL)
    fd = os.open(control, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _runner(directory, control, provider_env=None):
    executable = shutil.which("terraform")
    if not executable:
        _fail("Terraform CLI was not found. Install a supported version before continuing.")
    config = control / "empty.tfrc"
    if not _exists(config):
        fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    _private_regular(config)
    if config.stat().st_size:
        _fail("Native Terraform CLI configuration has changed.")
    env = {k: v for k, v in os.environ.items() if not k.startswith("TF_")}
    if provider_env is not None:
        expected = {'SSH_AUTH_SOCK'} if directory.name == 'console-init' else {"AUTOMQ_BYOC_ACCESS_KEY", "AUTOMQ_BYOC_SECRET_KEY"}
        if set(provider_env) != expected:
            _fail("Unexpected native provider credential fields.")
        env.update(provider_env)
    env.update({"TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "CHECKPOINT_DISABLE": "1",
                "TF_CLI_CONFIG_FILE": str(config), "TF_DATA_DIR": str(directory / ".terraform"),
                "TF_WORKSPACE": "default"})

    def run(args, timeout):
        # Operator's already authorized provider identity remains unchanged;
        # raw Terraform output is never rendered or written to diagnostics.
        result = subprocess.run([str(Path(executable).absolute()), *args], cwd=directory,
                                env=env, capture_output=True, timeout=timeout, check=False, umask=0o077)
        if result.returncode != 0:
            if directory.name == 'console' and args[0] == 'apply':
                diagnostic = (result.stderr or b'').lower()
                if ((b'context deadline exceeded' in diagnostic or b'timed out waiting' in diagnostic)
                        and _package(directory)[0] == 'helm_release.console'):
                    _fail('Helm timed out waiting for EKS Console. Check the release and workload status before proceeding.')
            if directory.name == 'console-init' and args[0] == 'apply':
                diagnostic = (result.stderr or b'').lower()
                if b'key mismatch' in diagnostic or b'host key verification failed' in diagnostic:
                    _fail('Terraform rejected the SSH host key during Console delivery. Verify this instance and the SSH host keys. No Kafka creation was attempted.')
                if b'authentication failed' in diagnostic or b'unable to authenticate' in diagnostic:
                    _fail('SSH authentication failed during Console delivery. Check the original EC2 key and SSH agent. Kafka has not started.')
                _fail('Terraform could not confirm Console file delivery. Check SSH access, SCP and the receiver before resuming. Kafka has not started.')
            if directory.name == 'kafka' and args[0] == 'apply' and route53_connect_timeout(result.stderr):
                raise Route53ConnectTimeout("Connection to the Route 53 API timed out.")
            _fail("Terraform did not complete the requested operation. No raw provider output was saved.")
        if len(result.stdout) > MAX_JSON:
            _fail("Terraform returned an oversized response.")
        return result.stdout
    return run


def _check_operator_key(directory, changes, action):
    from native_console_key import location, prepare, public_value
    key, public = location(directory)
    values = {row["address"]: row["change"]["after" if action == "create" else "before"]
              for row in changes}
    pair = values["aws_key_pair.console"]
    if pair["key_name"] != key.parent.name or values["aws_instance.console"]["key_name"] != key.parent.name:
        _fail("Console key name changed.")
    if action == "create":
        prepare(directory)
        if pair["public_key"] != public_value(public):
            _fail("Console public key changed.")
    else:
        # A name can be reused. Check the immutable AWS key pair ID in the
        # journal-bound state, without requiring the operator's private key.
        resources = _json((directory / STATE).read_bytes())["resources"]
        owned = [r for r in resources if r["mode"] == "managed" and r["type"] == "aws_key_pair"
                 and r["name"] == "console" and not r.get("module")]
        if len(owned) != 1 or len(owned[0]["instances"]) != 1:
            _fail("Unconfirmed Console key ownership.")
        saved = owned[0]["instances"][0]["attributes"]
        if (not re.fullmatch(r"key-[a-f0-9]{8,17}", pair["key_pair_id"])
                or pair["key_pair_id"] != saved["key_pair_id"] or pair["key_name"] != saved["key_name"]):
            _fail("Unconfirmed Console key ownership.")


def complete_plan(plan, *, legacy=False):
    """Old saved plans may omit completion flags. Never infer a successful refresh."""
    return (isinstance(plan, dict) and plan.get('complete', legacy) is True
            and plan.get('errored', not legacy) is False
            and not any(plan.get(k) for k in ('resource_drift', 'deferred_changes', 'action_invocations',
                                               'diagnostics', 'problems')))


def exact_changes(changes, expected):
    """Only top-level managed resources, one row per reviewed address."""
    return (type(changes) is list and len(changes) == len(expected)
            and all(isinstance(r, dict) and r.get('mode') == 'managed'
                    and isinstance(r.get('change'), dict) and isinstance(r.get('address'), str)
                    and not any(r.get(k) for k in ('previous_address', 'deposed', 'module_address'))
                    for r in changes)
            and {r['address'] for r in changes} == set(expected))


def validate_plan(raw, address, action, *, directory=None, saved_plan=None, transfer_pin=None, retry=False, archived_zone=False):
    """Reject replacements except a proven tainted local delivery receipt."""
    try:
        plan = _json(raw)
        if not complete_plan(plan, legacy=True) or plan.get('applyable') is not True:
            _fail("The Terraform plan is incomplete, ambiguous or contains drift.")
        changes = plan["resource_changes"]
        expected = sorted(_addresses(address))
        if not exact_changes(changes, expected):
            _fail("The Terraform plan does not contain exactly the expected native resource.")
        if retry and (expected != ['terraform_data.delivery'] or action != 'create'):
            _fail("Unexpected native retry target.")
        for row in changes:
            change = row["change"]
            if (change.get("importing") is not None or (change.get("replace_paths") and not retry)
                    or change.get("actions") != (["delete", "create"] if retry else [action])):
                _fail("The Terraform plan contains an unexpected resource or action; no apply is allowed.")
        from native_terraform_foundation import ADDRESS as GROUP_ADDRESS
        from native_runtime_iam import KINDS as IAM_KINDS, check_plan
        from native_runtime_secret import ADDRESSES as SECRET_ADDRESSES, check_plan as check_secret
        from native_private_zone import ADDRESS as DNS, check_plan as check_dns
        if expected == ['terraform_data.delivery']:
            from native_console_init import check_plan as check_init
            if directory is None or saved_plan is None:
                _fail("Missing original Console initialization plan.")
            check_init(directory, plan, action, saved_plan, transfer_pin=transfer_pin, retry=retry)
            return
        if RULE in expected:
            if directory is None or saved_plan is None:
                _fail("Missing original endpoint rule plan.")
            try:
                check_ingress(directory, plan, action, saved_plan)
            except (ValueError, SetupError, KeyError, TypeError, AttributeError, OSError):
                _fail("Cannot verify the Route 53 endpoint, its exclusive security group or the reviewed TCP 443 rule. Stop and check ownership, network interfaces and permissions.")
        if expected == [DNS]:
            if directory is None:
                _fail('Missing original DNS stage.')
            check_dns(directory, plan, action, archived=archived_zone)
        if expected == SECRET_ADDRESSES:
            if directory is None:
                _fail("Missing original Console runtime stage.")
            check_secret(directory, plan, action)
        from native_eks_resources import KINDS as EKS_KINDS, check_grant
        if expected == EKS_KINDS['eks_console_access']:
            if directory is None:
                _fail('Missing EKS access grant.')
            check_grant(directory, plan, action)
        if expected in IAM_KINDS.values():
            if directory is None:
                _fail("Cannot verify the original IAM deployment.")
            check_plan(directory, plan, action)
        if directory is not None and "aws_key_pair.console" in expected:
            manifest = _json((directory / "manifest.json").read_bytes())
            if manifest.get("operator_key"):
                _check_operator_key(directory, changes, action)
        if address == GROUP_ADDRESS and directory is not None and directory.name == 'fs-sg':
            from native_terraform_foundation import check_efs_plan
            check_efs_plan(directory, plan, action)
        group_delete = address == GROUP_ADDRESS and action == "delete"
        checks = plan.get("checks", [])
        if type(checks) is not list or (group_delete and not checks):
            _fail("The Terraform plan contains an unverified check.")
        if any(check.get("status") != "pass" or type(check.get("instances", [])) is not list
               or any(item.get("status") != "pass" for item in check.get("instances", [])) for check in checks):
            if action != "delete" or directory is None or saved_plan is None:
                _fail("The Terraform plan contains an unverified check.")
            if group_delete:
                from native_group_destroy import prove_group_destroy
                prove_group_destroy(directory, saved_plan, plan)
            else:
                from native_ec2_removal import prove_destroy
                prove_destroy(directory, saved_plan, plan)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError):
        _fail("Terraform did not return a verifiable saved plan.")


def _match_record(record, address, package_hash, state_hash):
    if record["address"] != address or record["package_sha256"] != package_hash:
        _fail("The native package differs from its lifecycle record.")
    if record["stage"] == "uncertain":
        if address == 'automq_kafka_instance.kafka' and record.get('state_sha256') is None:
            raise KafkaCreateUnconfirmed("Kafka creation is unconfirmed")
        _fail("The previous native operation is uncertain. Verify the original target and Terraform state with an authorized operator; the wizard will not retry or adopt automatically.")
    if record.get("state_sha256") != state_hash:
        _fail("The local Terraform state differs from its lifecycle record. No operation was started.")


def _confirm(ui, action, message):
    return ui.confirm_dialog(tr(action), tr(message), accept=tr("Confirm and continue"),
                             decline=tr("Keep the files and stop"))


def _state_warning_needed(directory, variables):
    if directory.name == "console-init":
        return False
    if _json((directory / "manifest.json").read_bytes()).get("kind") != "native_terraform_kafka_phase":
        return False
    # The original private variable file is already required for this operation.
    # Never print values; unparseable/large input cannot be classified safely.
    try:
        if variables.stat().st_size > MAX_JSON:
            return True
        features = _json(variables.read_bytes()).get("prepared_features", {})
        security = features.get("security", {})
        prometheus = features.get("metrics_exporter", {}).get("prometheus", {})
        return bool(security.get("private_key") or prometheus.get("password") or prometheus.get("token")
                    or features.get("instance_configs"))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return True


def _acknowledge_state_warning(ui, directory, control, package_hash, variables, acknowledged):
    if acknowledged or not _state_warning_needed(directory, variables):
        return True
    digest = _digest(variables, private=True)
    path = control / ("sensitive-state-consent-" + digest + ".json")
    expected = {"package_sha256": package_hash, "variables_sha256": digest, "acknowledged": True}
    if _exists(path):
        _private_regular(path)
        if path.stat().st_size > 4096 or _json(path.read_bytes()) != expected:
            _fail("The sensitive Terraform state acknowledgement differs from the reviewed input.")
        return True
    if not _confirm(ui, "Review sensitive Terraform state", SENSITIVE_STATE_WARNING):
        return False
    if _digest(variables, private=True) != digest:
        _fail("The original external variable file changed during review.")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(expected, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return True


def _plan_record(directory, control, run, address, package_hash, state_hash, variables, action, *, transfer_pin=None, retry=False):
    variables_hash = _digest(variables, private=True)
    lock_hash = _lock_hash(directory)
    path = control / ("plan-" + uuid.uuid4().hex + ".tfplan")
    args = ["plan", "-input=false", "-no-color", "-lock-timeout=30s",
            "-out=" + str(path), "-var-file=" + str(variables)]
    if action == "delete":
        args.append("-destroy")
    if transfer_pin is not None:
        from native_transfer_pin import planning
        with planning(directory, transfer_pin):
            run(args, PLAN_TIMEOUT)
    else:
        run(args, PLAN_TIMEOUT)
    _private_regular(path)
    if (_state_hash(directory) != state_hash or _package(directory) != (address, package_hash)
            or _digest(variables, private=True) != variables_hash or _lock_hash(directory) != lock_hash):
        _fail("The native package, external input, provider lock or state changed while preparing the plan.")
    plan_hash = _digest(path, private=True)
    validate_plan(run(["show", "-json", str(path)], QUERY_TIMEOUT), address, action,
                  directory=directory, saved_plan=path, transfer_pin=transfer_pin, retry=retry)
    if _digest(path, private=True) != plan_hash:
        _fail("The native package, plan, external input, provider lock or state changed after review.")
    return {"stage": "planned_create" if action == "create" else "planned_destroy",
            "address": address, "package_sha256": package_hash, "state_sha256": state_hash,
            "plan_file": path.name, "plan_sha256": plan_hash,
            "variables_sha256": variables_hash, "lock_sha256": lock_hash}


def verify_state_list(directory, address, action, run):
    listed = run(["state", "list"], QUERY_TIMEOUT).decode("utf-8").splitlines()
    expected = sorted(_addresses(address)) if action == "create" else []
    if action == 'create':
        from native_console_init import reads
        expected = sorted([*expected, *reads(directory)])
    if RULE in expected:
        expected = sorted([*expected, *READS])
    if sorted(line.strip() for line in listed if line.strip()) != expected:
        _fail("Terraform state does not match the expected native resource. The result remains uncertain.")


def lifecycle(ui, directory, operation, variables=None, *, preview=False, runner=None,
              dependency_check=preflight, bundle_root=None, provider_env=None, sensitive_state_acknowledged=False, verification_owner=None,
              verify_client_plan=None, review_delivery=None, transfer_pin=None, check_delivery=None, retry=False):
    """Explicit caller; injectable runner and dependency probe for offline tests."""
    batch = False
    try:
        directory = Path(directory).absolute()
        from native_terraform_foundation import ADDRESS as GROUP_ADDRESS, DIRECTORY
        if directory.parent.name == DIRECTORY:
            from deployment_operation import NATIVE_CLAIM
            claim = directory.parent.parent / NATIVE_CLAIM
            if _exists(claim):
                _private_regular(claim)
                owner = _json(claim.read_bytes())
                if bundle_root is None or str(bundle_root) != owner.get("bundle") or _digest(
                        bundle_root / "bundle.json") != owner.get("bundle_sha256"):
                    _fail("This native preparation belongs to a bundle. Use the bundle directory to preserve stage ordering.")
        if _exists(directory.parent / ".automq-native-bundle") and bundle_root != directory.parent:
            _fail("This native stage belongs to a bundle. Use the bundle directory to preserve stage ordering.")
        with locked(directory):
            address, package_hash = _package(directory)
            builtin = address == 'terraform_data.delivery'
            if builtin and operation != 'status':
                from native_console_init import INPUT
                if (not review_delivery or directory.parent != bundle_root
                        or variables != bundle_root.parent / 'state/records' / INPUT):
                    _fail("Use the original deployment to initialize Console.")
            control = _control(directory)
            from native_data_bucket import ADDRESSES as DATA_ADDRESSES
            from native_runtime_iam import KINDS as IAM_KINDS, STAGE
            from native_runtime_secret import ADDRESSES as SECRET_ADDRESSES, STAGE as SECRET_STAGE
            if address == SECRET_ADDRESSES and operation != 'status' and (
                    operation != 'uninstall' or not review_delivery or directory.name != SECRET_STAGE or directory.parent != bundle_root
                    or variables is not None):
                _fail("Use the original delivery to manage Console settings.")
            iam_stage = address in IAM_KINDS.values()
            if iam_stage and operation != 'status' and (
                    not review_delivery or directory.name != STAGE or directory.parent != bundle_root):
                _fail("Use the original bundle to manage the runtime IAM identities.")
            from native_private_zone import ADDRESS as DNS
            if RULE in _addresses(address) and operation != "status" and (
                    not review_delivery or directory.name != 'console' or bundle_root != directory.parent):
                _fail('Use the original deployment to manage the Route 53 endpoint rule.')
            if address == DNS and operation != 'status' and (
                    not review_delivery or directory.name != 'dns' or bundle_root != directory.parent
                    or variables is not None):
                _fail('Use the original deployment to manage its private zone.')
            from native_eks_resources import HELM, KINDS as EKS_AWS, RETAIN
            if operation != 'status' and (address in HELM.values() or address in EKS_AWS.values()):
                from native_terraform_delivery import load
                if (not review_delivery or bundle_root != directory.parent
                        or load(bundle_root)['eks_roots'].get(directory.name) != package_hash
                        or (directory.name in RETAIN and operation != 'deploy')):
                    _fail('Use the original EKS delivery. Shared providers and data buckets are retained.')
            from native_storage import KINDS as STORAGE_KINDS, EFS, EBS
            if address in STORAGE_KINDS.values() and operation != 'status':
                retained = address in (EFS, EBS)
                if (not review_delivery or bundle_root != directory.parent or variables is not None
                        or directory.name != ('storage' if retained else 'mounts')
                        or (retained and operation != 'deploy')):
                    _fail('Use the original deployment and keep retained storage.')
            if address == DATA_ADDRESSES and operation != 'status' and (
                    operation != 'deploy' or not review_delivery or directory.name != 'data'
                    or bundle_root != directory.parent):
                _fail('This data bucket is retained. Only its original deployment can create it.')
            if address == "aws_instance.verifier" and (
                    verification_owner != directory.parent or directory.name != 'client'
                    or not re.fullmatch('[a-f0-9]{32}', directory.parent.name)):
                _fail("Use the verification commands for this temporary client.")
            record = _read_journal(control)
            state_hash = _state_hash(directory)
            if ((retry or transfer_pin is not None) and not check_delivery or
                    check_delivery and (not builtin or operation != 'deploy' or preview)):
                _fail("Unexpected native retry target.")
            from native_removal_review import RemovalReview
            retire_failed = (builtin and operation == 'uninstall' and isinstance(review_delivery, RemovalReview)
                             and review_delivery.failed_state is not None)
            if retire_failed:
                from native_console_init import failed_receipt
                if (record != review_delivery.original.get('console-init') or not state_hash
                        or state_hash != review_delivery.failed_state or review_delivery.pending[0] != 'console-init'):
                    _fail("The native package differs from its lifecycle record.")
                failed_receipt(directory, record)
                original = record
            elif retry:
                from native_console_init import failed_receipt
                from native_deployment_review import DeploymentApproval
                if (not isinstance(review_delivery, DeploymentApproval) or not review_delivery.confirmed
                        or not state_hash or state_hash != review_delivery.delivery_retry
                        or not record or record != review_delivery.pending.get('console-init')):
                    _fail("The native package differs from its lifecycle record.")
                failed_receipt(directory, record)
                original = record
            elif record is not None:
                _match_record(record, address, package_hash, state_hash)
            elif state_hash is not None or _exists(directory / "terraform.tfstate.backup"):
                _fail('This directory contains Terraform state the wizard cannot attribute to this deployment. Use the original package directory.')
            stage = record["stage"] if record else "new"
            if operation == "status":
                ui.explain(tr("Native lifecycle status: {0}", stage))
                return 0
            if variables is None:
                if _json((directory / "manifest.json").read_bytes())["required_external_inputs"]:
                    _fail("Supply the original independently reviewed external Terraform variable file.")
                variables = control / "empty-input.json"
                if not _exists(variables):
                    fd = os.open(variables, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(b"{}\n")
                if _digest(variables, private=True) != sha256(b"{}\n").hexdigest():
                    _fail("The native generated input file changed.")
            variables = Path(variables).absolute()
            _private_regular(variables)
            # Never use generated auto variables as the operator response.
            if variables == directory / "ordinary.auto.tfvars.json":
                _fail("Supply a separate independently reviewed external Terraform variable file.")
            if operation == "resume":
                if stage not in ("planned_create", "planned_destroy"):
                    _fail('No saved Terraform plan is available to resume. Check --terraform-native-status in the original package directory.')
                action = "create" if stage == "planned_create" else "delete"
            elif operation == "deploy":
                if not retry and stage not in ("new", "planned_create"):
                    _fail("The native package has already been used. Check its status or use the explicit uninstall entry.")
                action = "create"
            elif operation == "uninstall":
                if not retire_failed and stage not in ("installed", "planned_destroy"):
                    _fail("No successfully recorded native resource is eligible for uninstall.")
                action = "delete"
            else:
                _fail("Unknown native lifecycle operation.")
            if record is not None and _digest(variables, private=True) != record["variables_sha256"]:
                _fail("The external variable file differs from the original native lifecycle record.")
            if not builtin and (metadata := dependency_check(directory)[0]) != "metadata_matches":
                _fail(MESSAGES.get(metadata, 'Cannot verify Terraform dependencies. Check the CLI version, provider lock and initialization records in this directory.'))
            if record is not None and _lock_hash(directory) != record["lock_sha256"]:
                _fail("The provider lock differs from the original native lifecycle record.")
            from native_deployment_review import DeploymentApproval, explain_mismatch
            removal = isinstance(review_delivery, RemovalReview)
            if removal and (operation != 'uninstall' or action != 'delete' or review_delivery.root != bundle_root):
                _fail("The native package differs from its lifecycle record.")
            batch = isinstance(review_delivery, DeploymentApproval)
            if record and 'rejection_sha256' in record and not batch:
                _fail('Use the original deployment review to resume the Kafka plan.')
            if batch and (not review_delivery.confirmed or preview or operation != "deploy"
                          or action != "create" or review_delivery.root != bundle_root):
                _fail("The native package differs from its lifecycle record.")
            scoped = verify_client_plan is not None
            if scoped and (address != "aws_instance.verifier" or verification_owner != directory.parent):
                _fail("Use the verification commands for this temporary client.")
            if review_delivery and (not bundle_root or directory.parent != bundle_root or scoped):
                _fail("The native package differs from its lifecycle record.")
            if not scoped and not review_delivery and not _confirm(ui, "Review prepared native target",
                            "Confirm you independently verified the original target, permissions, dependencies and ownership. Do not use the legacy deploy or cleanup path for this native resource."):
                ui.explain(tr("Native operation cancelled before planning. No resource was changed."))
                return 0
            if not _acknowledge_state_warning(ui, directory, control, package_hash, variables, sensitive_state_acknowledged or batch):
                ui.explain(tr("Native operation cancelled before planning. No resource was changed."))
                return 0
            execute = runner or _runner(directory, control, provider_env)
            from wizard_diagnostics import terraform_step

            def run(args, timeout):
                if review_delivery:
                    terraform_step(directory, args[0], 'uncertain' if args[0] == 'apply' else None)
                return execute(args, timeout)

            if retry or retire_failed:
                prior = control / original['plan_file']
                validate_plan(run(['show', '-json', str(prior)], QUERY_TIMEOUT), address, 'create',
                              directory=directory, saved_plan=prior)
            if builtin and not preview and stage == 'new':
                run(['init', '-backend=false', '-input=false', '-no-color'], QUERY_TIMEOUT)
            if batch:
                index = len(review_delivery.packages) - len(review_delivery.pending) + 1
                if index == 1:
                    ui.explain(tr('For exact plan paths after this run, use --terraform-native-status with the terraform folder.'))
                ui.section(tr('[{0}/{1}] Checking the {2} plan', index, len(review_delivery.packages), directory.name))
            staged = removal and directory.name in review_delivery.plans
            if staged:
                # Keep consumers bound to installed dependencies until their turn.
                if (not review_delivery.confirmed or record != review_delivery.original[directory.name]
                        or stage != "installed"):
                    _fail("The native package differs from its lifecycle record.")
                record = review_delivery.plans[directory.name][0]
            elif stage not in ("planned_create", "planned_destroy"):
                if removal and record != review_delivery.original.get(directory.name):
                    _fail("The native package differs from its lifecycle record.")
                record = _plan_record(directory, control, run, address, package_hash, state_hash, variables, action,
                                      transfer_pin=transfer_pin, retry=retry)
                if removal and _read_journal(control) != review_delivery.original[directory.name]:
                    _fail("The native package differs from its lifecycle record.")
                if not (retry or retire_failed) and (not removal or not review_delivery.collecting):
                    _write_journal(control, record)
            plan = control / record["plan_file"]
            if (not isinstance(record["plan_file"], str) or not record["plan_file"].startswith("plan-")
                    or "/" in record["plan_file"] or not record["plan_file"].endswith(".tfplan")
                    or _digest(plan, private=True) != record["plan_sha256"]
                    or _digest(variables, private=True) != record["variables_sha256"]
                    or _lock_hash(directory) != record["lock_sha256"]):
                _fail("The saved native plan, provider lock or external variable file differs from the reviewed record.")
            details = run(["show", "-json", str(plan)], QUERY_TIMEOUT)
            validate_plan(details, address, action, directory=directory, saved_plan=plan, transfer_pin=transfer_pin, retry=retry)
            ordinary = (dict(name='Console') if builtin else
                        _json((directory / "ordinary.auto.tfvars.json").read_bytes())["ordinary"])
            name = ordinary.get("name", ordinary.get("release"))
            if removal:
                if not review_delivery.review(ui, directory, record, _json(details), variables, preview):
                    return 0
                if staged:
                    if _read_journal(control) != review_delivery.original[directory.name]:
                        _fail("The native package differs from its lifecycle record.")
                    _write_journal(control, record)
            elif retry:
                ui.explain(tr('Console initialization · Replace one failed local delivery receipt. No AWS resources change in this stage.'))
            elif batch:
                ui.explain(tr('{0} · Create {1} Terraform resources · {2}', directory.name,
                              len(_addresses(address)), name))
            else:
                ui.explain(tr("Native plan: {0} · {1} · {2}", tr("Create") if action == "create" else tr("Delete"),
                              ", ".join(_addresses(address)), name))
            if review_delivery and not batch and not removal:
                ui.explain(tr('Review the saved plan privately before approval. File: {0}', plan))
            if preview:
                ui.explain(tr('This plan has not been applied. Continue with the same deployment folder and action after review.')
                           if review_delivery else tr('Terraform plan saved. No resources were changed. Review it before resuming with --terraform-native-resume.'))
                return 0
            if scoped:
                verify_client_plan(action, _json(details)["resource_changes"][0]["change"])
                approved = True
            elif batch:
                try:
                    approved = review_delivery.check_plan(directory, action, record, _json(details), variables, transfer_pin=transfer_pin) == record["plan_sha256"]
                except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, NativeError):
                    explain_mismatch(ui, directory)
                    return 1
            elif removal:
                approved = (review_delivery.confirmed and review_delivery.pending[0] == directory.name
                            and review_delivery.plans[directory.name][0]["plan_sha256"] == record["plan_sha256"])
            elif review_delivery:
                approved = review_delivery(directory, action, record["plan_sha256"])
            else:
                approved = _confirm(ui, "Review native Terraform plan",
                                    "Apply exactly the saved plan for the displayed native resource? This may create or permanently delete that resource.")
            if not approved:
                ui.explain(tr('This plan has not been applied. Continue with the same deployment folder and action after review.')
                           if review_delivery else tr('Terraform plan saved. No resources were changed. Review it before resuming with --terraform-native-resume.'))
                return 0
            if 'rejection_sha256' in record:
                from native_kafka_recovery import check_before_retry
                check_before_retry(directory, record, variables, provider_env, review_delivery.info)
            # Re-read after confirmation and before any effect. A change
            # results in a hard stop, never an implicit replan.
            if removal or batch or builtin or directory.name == 'console-access' or RULE in _addresses(address) or address == DNS or address == SECRET_ADDRESSES or iam_stage or (action == "delete" and (address == GROUP_ADDRESS or _json(details).get("checks"))) or (address == GROUP_ADDRESS and directory.name == "fs-sg") or "aws_key_pair.console" in _addresses(address):
                if check_delivery:
                    check_delivery()
                reviewed = run(["show", "-json", str(plan)], QUERY_TIMEOUT)
                validate_plan(reviewed, address, action, directory=directory, saved_plan=plan, transfer_pin=transfer_pin, retry=retry)
                if (_json(reviewed) != _json(details)
                        or _read_journal(control) != (original if retry or retire_failed else {"schema_version": 1, **record})):
                    _fail("The native package, plan, external input, provider lock or state changed after review.")
            if (_package(directory) != (address, package_hash) or _state_hash(directory) != state_hash
                    or _digest(plan, private=True) != record["plan_sha256"]
                    or _digest(variables, private=True) != record["variables_sha256"]
                    or _lock_hash(directory) != record["lock_sha256"]):
                _fail("The native package, plan, external input, provider lock or state changed after review.")
            if directory.name == 'accounts' and action == 'delete':
                from native_terraform_delivery import load
                from eks_console_rbac import check_installed
                from verification_runners import read
                try:
                    info = load(directory.parent)
                    if info.get('console_rbac'):
                        check_installed(directory.parent, info, read)
                except (KeyError, ValueError, OSError, SetupError, subprocess.SubprocessError):
                    _fail("Check the reviewed service account and RBAC ownership before removing Console permissions.")
            if directory.name == 'console-access':
                from native_eks_resources import before_access_apply
                from verification_runners import read
                try:
                    before_access_apply(directory, action, read)
                except (KeyError, ValueError, OSError, SetupError, subprocess.SubprocessError):
                    _fail("Verify the EKS entry, role and service account before changing Console access.")
            if retry or retire_failed:
                from native_terraform_ec2_bootstrap import _write_private
                _write_private(control / 'failed-first-delivery.json', dict(journal=original, state_sha256=state_hash))
            if retry:
                ui.explain(tr('Replacing only the failed local delivery receipt. The Console instance is unchanged.'))
            _write_journal(control, {**record, "stage": "uncertain"})
            try:
                run(["apply", "-input=false", "-no-color", "-lock-timeout=30s", str(plan)], 300 if builtin else APPLY_TIMEOUT)
            except (NativeError, subprocess.TimeoutExpired) as error:
                if builtin and action == 'create':
                    if isinstance(error, NativeError):
                        ui.explain(tr(str(error)))
                    ui.explain(tr('Console delivery failed. Preserve the original folder and use --deploy-from to review a guarded retry. Kafka has not started.') if not retry else
                               tr('Console initialization cannot be confirmed. Keep the original state and inspect the delivery receipt and Console service. Do not resend the file or replace the instance.'))
                    return 1
                if address != 'automq_kafka_instance.kafka' or action != 'create':
                    raise
                explain_kafka_create(ui, timeout=isinstance(error, Route53ConnectTimeout))
                return 1
            state_after = _state_hash(directory)
            if state_after is None:
                _fail('Terraform returned without verifiable local state. The outcome is unknown. Check the original state and the target resources before retrying.')
            verify_state_list(directory, address, action, run)
            _write_journal(control, {"stage": "installed" if action == "create" else "destroyed",
                                     "address": address, "package_sha256": package_hash,
                                     "state_sha256": state_after, "variables_sha256": record["variables_sha256"],
                                     "lock_sha256": record["lock_sha256"]})
            if review_delivery:
                terraform_step(directory, 'state', 'installed' if action == 'create' else 'destroyed')
            if removal:
                review_delivery.completed(ui, directory)
            elif batch:
                ui.explain(tr('Done · {0}', directory.name))
            elif action == "create":
                ui.explain(tr('Terraform recorded the installation locally. Check that the service is running before using it.'))
            else:
                ui.explain(tr('Terraform completed this deletion and verified that the stage state is empty.'))
            return 0
    except KeyboardInterrupt:
        ui.explain(tr('Terraform was interrupted. Check --terraform-native-status and verify the target resources before continuing.'))
        return 130
    except KafkaCreateUnconfirmed:
        explain_kafka_create(ui)
        return 1
    except NativeError as error:
        if batch:
            explain_mismatch(ui, directory)
        ui.explain(tr(str(error)))
        return 1
    except (SetupError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired) as exc:
        from native_private_zone import ZoneConflict
        if isinstance(exc, ZoneConflict):
            ui.explain(str(exc))
            return 1
        ui.explain(tr('The Terraform result could not be verified. Check --terraform-native-status and the target resources. The wizard will not retry automatically.'))
        return 1
