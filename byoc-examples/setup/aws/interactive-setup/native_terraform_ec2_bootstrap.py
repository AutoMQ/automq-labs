"""Verify declared EC2 first boot against the exact Terraform-owned instance.

Current bundles use cloud-init and read-only Console readiness. The former
SSH bootstrap format is recognized for historical records only.
"""
from contextlib import contextmanager
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess

from configuration_checkpoint import locked
from core import SetupError
from deployment_layout import records_directory, section_directory
from i18n import tr
from native_terraform_ec2_console import ADDRESSES, PUBLIC_ADDRESSES, KEY_ADDRESSES, GROUP_ADDRESSES, PUBLIC_KIND, key_path
from native_terraform_lifecycle import (
    CONTROL, NativeError, SENSITIVE_STATE_WARNING, _control, _digest, _exists, _match_record, _package,
    _private_regular, _read_journal, _runner, _state_hash,
)

SCRIPT = "bootstrap-console-ec2-native.sh"
ARTIFACTS = (SCRIPT, "install-console.sh", "automq-console-check-mount", "automq-console.service", "runtime.env")
BOOTSTRAP = "native-bootstrap.json"
LAUNCH = "native-console-launch.json"
KAFKA_VARS = "native-kafka-inputs.json"


def _read_private(path):
    _private_regular(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _write_private(path, value):
    raw = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    if _exists(path):
        if _digest(path, private=True) != sha256(raw).hexdigest():
            raise ValueError("Native record changed")
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


def _paths(source, cloud=False):
    records = records_directory(source)
    console = section_directory(records, "console")
    cluster = section_directory(records, "cluster")
    credentials = section_directory(records, "credentials")
    artifacts = ("automq-console.service", "runtime.env") if cloud else ARTIFACTS
    paths = {f"console/{name}": console / name for name in artifacts}
    paths.update({"cluster-request": cluster / "cluster-request.json",
                  "cmp-credentials": credentials / "cmp-credentials.json",
                  "review": records / "review.json",
                  "handoff": source / "terraform-ordinary-handoff" / "manifest.json"})
    return paths


def bind_source(handoff, *, cloud=False):
    handoff = Path(handoff).absolute()
    if handoff.name != "manifest.json" or handoff.parent.name != "terraform-ordinary-handoff":
        raise ValueError("Original EC2 review directory required")
    source = handoff.parent.parent
    with locked(source):
        paths = _paths(source, cloud)
        if any(path.resolve() != path or source not in path.parents for path in paths.values()):
            raise ValueError("Invalid original artifact path")
        hashes = {name: _digest(path, private=True) for name, path in paths.items()}
    return {"source": str(source), "sha256": hashes}


def verify_source(binding):
    if type(binding) is not dict or set(binding) != {"source", "sha256"}:
        raise ValueError("Invalid native source binding")
    source = Path(binding["source"])
    if not source.is_absolute() or source.resolve() != source:
        raise ValueError("Invalid original review directory")
    paths = _paths(source, 'console/' + SCRIPT not in binding['sha256'])
    if set(binding["sha256"]) != set(paths):
        raise ValueError("Incomplete native source binding")
    if any(path.resolve() != path or source not in path.parents
           or _digest(path, private=True) != binding["sha256"][name]
           for name, path in paths.items()):
        raise ValueError("Original EC2 review or installation artifacts changed")
    return source, paths


def _pairs_to_map(rows, name_field, value_field):
    if type(rows) is not list:
        raise ValueError("Invalid reviewed key/value collection")
    result = {}
    for row in rows:
        if (type(row) is not dict or set(row) != {name_field, value_field}
                or type(row[name_field]) is not str or not row[name_field]
                or type(row[value_field]) is not str or row[name_field] in result):
            raise ValueError("Invalid or duplicate reviewed key/value entry")
        result[row[name_field]] = row[value_field]
    return result


def _map_prometheus(exporter):
    """Provider 0.4.10 builds the same enabled Prometheus API object."""
    if type(exporter) is not dict or set(exporter) != {"prometheus"}:
        raise ValueError("Unsupported metrics exporter")
    row = exporter["prometheus"]
    auth_fields = {"noauth": set(), "basic": {"username", "password"},
                   "bearer": {"token"}, "sigv4": {"prometheusArn"}}
    if type(row) is not dict or row.get("authType") not in auth_fields:
        raise ValueError("Unsupported Prometheus authentication")
    required = {"enabled", "authType", "endPoint", "labels"} | auth_fields[row["authType"]]
    if set(row) != required or row["enabled"] is not True:
        raise ValueError("Incomplete reviewed Prometheus configuration")
    if any(type(row[name]) is not str or not row[name] for name in required - {"enabled", "labels"}):
        raise ValueError("Invalid reviewed Prometheus configuration")
    names = {"authType": "auth_type", "endPoint": "endpoint", "prometheusArn": "prometheus_arn",
             "username": "username", "password": "password", "token": "token"}
    result = {name: row[key] for key, name in names.items() if key in row}
    labels = _pairs_to_map(row["labels"], "name", "value")
    if labels:
        result["labels"] = labels
    return {"prometheus": result}


def sensitive_state_required(request):
    """Only classify the original private input; never expose any value."""
    features = request["features"]
    security = features["security"]
    metrics = features.get("metricsExporter", {}).get("prometheus", {})
    return bool(security.get("privateKey") or metrics.get("password") or metrics.get("token")
                or features.get("instanceConfigs"))


def prepared_kafka_inputs(request, review, endpoint, ordinary=None, *, platform='IAAS', deferred=()):
    """Map provider-supported VM review fields without changing the original request.

    Public DNS and managed Kafka listener rules are genuine Provider gaps.
    The automatic bridge does not substitute another network/security choice.
    """
    spec, features = request["spec"], request["features"]
    required_spec = {"pricingMode", "reservedNodeCount", "nodeConfig", "provider", "region", "scope",
                     "vpc", "deployType", "networks", "dataBuckets", "instanceRole", "dnsZone", "securityGroups"}
    pending_zone = "dnsZoneName" in spec
    if pending_zone:
        from native_private_zone import validate_name
        if validate_name(spec["dnsZoneName"]) != spec["dnsZoneName"]:
            raise ValueError("Unexpected private DNS name")
        required_spec.remove("dnsZone")
        required_spec.add("dnsZoneName")
    optional_spec = {"fileSystemForFsWal"}
    kubernetes = {"kubernetesClusterId": "kubernetes_cluster_id",
                  "kubernetesNamespace": "kubernetes_namespace",
                  "kubernetesServiceAccount": "kubernetes_service_account",
                  "kubernetesLoadBalancerSubnets": "kubernetes_load_balancer_subnets",
                  "scheduleSpec": "schedule_spec"}
    if deferred and ((platform != "IAAS" and not (platform == 'K8S' and set(deferred) == {'fs-sg'}))
                     or not set(deferred) <= {"cluster-sg", "fs-sg"}
                     or ("fs-sg" in deferred and features["walMode"] != "FSWAL")):
        raise ValueError("Unexpected group binding")
    if "cluster-sg" in deferred:
        required_spec.remove("securityGroups")
    if platform == "K8S":
        required_spec.remove("securityGroups")
        required_spec.update(kubernetes.keys() - {"scheduleSpec"})
        optional_spec.update(("scheduleSpec", "securityGroups"))
    elif platform != "IAAS":
        raise ValueError("Unexpected platform")
    required_features = {"walMode", "schemaRegistryEnabled", "security"}
    optional_features = {"metricsExporter", "instanceConfigs"}
    if (not required_spec <= set(spec) <= required_spec | optional_spec
            or not required_features <= set(features) <= required_features | optional_features):
        raise ValueError("The reviewed VM request contains an unmapped feature or target")
    if (spec["provider"] != "aws" or spec["deployType"] != platform or spec["pricingMode"] != "UsageBased"
            or spec["scope"] != review["account"] or spec["region"] != review["region"] or spec["vpc"] != review["vpc"]
            or features["walMode"] not in ("S3WAL", "EBSWAL", "FSWAL")):
        raise ValueError("The reviewed VM request does not match the native EC2 target")
    if ordinary is not None:
        compute = ordinary["compute_specs"]
        if (request["name"] != ordinary["name"] or request["version"] != ordinary["version"]
                or spec["reservedNodeCount"] != compute["reserved_node_count"]
                or spec["nodeConfig"] != {"paymentType": "ON_DEMAND", "instanceTypes": compute["instance_types"]}
                or features["walMode"] != ordinary["features"]["wal_mode"]
                or features["schemaRegistryEnabled"] != ordinary["features"]["schema_registry_enabled"]):
            raise ValueError("The reviewed Kafka request differs from the native ordinary configuration")
    sec = features["security"]
    required_sec = {"authenticationMethods", "transitEncryptionModes", "dataEncryptionMode", "tlsHostnameValidationEnabled"}
    certificate_fields = {"certificateChain", "privateKey", "certificateAuthority"}
    if (type(sec) is not dict or not required_sec <= set(sec) <= required_sec | certificate_fields
            or sec["dataEncryptionMode"] != "CPMK" or sec["tlsHostnameValidationEnabled"] is not True):
        raise ValueError("Invalid reviewed Kafka security configuration")
    auth, transport = sec["authenticationMethods"], sec["transitEncryptionModes"]
    if (type(auth) is not list or type(transport) is not list
            or not all(type(value) is str for value in auth + transport)
            or len(auth) != len(set(auth)) or len(transport) != len(set(transport))):
        raise ValueError("Invalid reviewed Kafka authentication or transport")
    # Preserve exactly the original wizard's supported listener combinations.
    from model import listeners
    listeners(transport, auth)
    if "tls" in transport:
        if not {"certificateChain", "privateKey"} <= set(sec) or ("mtls" in auth and "certificateAuthority" not in sec):
            raise ValueError("The original reviewed TLS certificate material is incomplete")
        if any(type(sec[name]) is not str or not sec[name].strip() for name in certificate_fields & set(sec)):
            raise ValueError("The original reviewed TLS certificate material is incomplete")
    elif set(sec) & certificate_fields:
        raise ValueError("Unexpected certificate material without TLS")
    if (not spec["networks"] or len(spec["dataBuckets"]) != 1 or (platform == "IAAS" and "cluster-sg" not in deferred and not spec.get("securityGroups"))
            or (not pending_zone and not re.fullmatch(r"Z[A-Z0-9]+", spec["dnsZone"]))):
        raise ValueError("The reviewed VM request is missing required prepared references")
    if any(set(row) != {"zone", "zoneId", "subnet"} for row in spec["networks"]):
        raise ValueError("Unsupported VM network shape")
    if any(set(row) != {"bucketName"} for row in spec["dataBuckets"]):
        raise ValueError("Unsupported VM bucket shape")
    if any(not re.fullmatch(r"sg-[a-f0-9]+", group) for group in spec.get("securityGroups", [])):
        raise ValueError("Invalid reviewed VM security group")
    compute = {"networks": [{"zone": row["zone"], "subnets": [row["subnet"]]} for row in spec["networks"]],
               "data_buckets": [{"bucket_name": row["bucketName"]} for row in spec["dataBuckets"]],
               "instance_role": spec["instanceRole"], "dns_zone": spec.get("dnsZone")}
    if "cluster-sg" in deferred:
        compute["security_groups"] = None  # template only, never supplied to Terraform
    elif spec.get("securityGroups"):
        compute["security_groups"] = spec["securityGroups"]
    if platform == "K8S":
        compute.update({field: spec[key] for key, field in kubernetes.items() if key in spec})
    security_names = {"authenticationMethods": "authentication_methods",
                      "transitEncryptionModes": "transit_encryption_modes",
                      "dataEncryptionMode": "data_encryption_mode",
                      "tlsHostnameValidationEnabled": "tls_hostname_validation_enabled",
                      "certificateChain": "certificate_chain", "privateKey": "private_key",
                      "certificateAuthority": "certificate_authority"}
    security = {dst: sec[src] for src, dst in security_names.items() if src in sec}
    prepared_features = {"security": security}
    if "metricsExporter" in features:
        prepared_features["metrics_exporter"] = _map_prometheus(features["metricsExporter"])
    if "instanceConfigs" in features:
        prepared_features["instance_configs"] = _pairs_to_map(features["instanceConfigs"], "key", "value")
    result = {"console_endpoint": endpoint, "prepared_compute_specs": compute,
              "prepared_features": prepared_features}
    if features["walMode"] == "FSWAL":
        fs = spec.get("fileSystemForFsWal")
        required_fs = {"fileSystemType", "fileSystemCount", "throughputMiBpsPerFileSystem", "securityGroups"}
        if "fs-sg" in deferred:
            if platform == 'K8S' and (not isinstance(fs, dict) or fs.get('fileSystemType') != 'EFS_PROVISIONED'):
                raise ValueError('Expected EKS EFS WAL')
            required_fs.remove("securityGroups")
        if type(fs) is not dict or not required_fs <= set(fs) <= required_fs | {"subnetIds"}:
            raise ValueError("Native filesystem WAL requires the original reviewed existing groups")
        if (fs["fileSystemType"] not in ("EFS_PROVISIONED", "ONTAP_V2")
                or type(fs["fileSystemCount"]) is not int or type(fs["throughputMiBpsPerFileSystem"]) is not int
                or ("fs-sg" not in deferred and not fs["securityGroups"])
                or any(not re.fullmatch(r"sg-[a-f0-9]+", group) for group in fs.get("securityGroups", []))):
            raise ValueError("Invalid reviewed filesystem WAL")
        fs_ordinary = {"file_system_type": fs["fileSystemType"], "file_system_count": fs["fileSystemCount"],
                       "throughput_mibps_per_file_system": fs["throughputMiBpsPerFileSystem"]}
        if ordinary is not None and ordinary["compute_specs"].get("file_system_param") != fs_ordinary:
            raise ValueError("Original filesystem sizing differs from native review")
        refs = {"security_groups": fs.get("securityGroups")}
        if "subnetIds" in fs:
            if not fs["subnetIds"] or any(not re.fullmatch(r"subnet-[a-f0-9]+", subnet) for subnet in fs["subnetIds"]):
                raise ValueError("Invalid reviewed filesystem subnets")
            refs["subnet_ids"] = fs["subnetIds"]
        if fs["fileSystemType"] == "EFS_PROVISIONED" and not refs.get("subnet_ids"):
            raise ValueError("Original reviewed EFS mount-target subnets are required")
        result["prepared_filesystem"] = refs
    elif "fileSystemForFsWal" in spec:
        raise ValueError("Unexpected filesystem settings")
    return result


def _launch(directory, run, public=False):
    raw = json.loads(run(["output", "-json"], 60))
    mapping = {"instance_id": "InstanceId", "private_ip": "PrivateIp", "data_volume_id": "DataVolumeId"}
    efs = 'file_system_id' in raw
    if efs:
        if not _read_private(directory / 'ordinary.auto.tfvars.json')['ordinary']['efs']:
            raise ValueError('Unexpected EFS output')
        del mapping['data_volume_id']
        mapping['file_system_id'] = 'FileSystemId'
    if public:
        mapping["public_ip"] = "PublicIp"
    if set(raw) != set(mapping):
        raise ValueError("Invalid native output")
    result = {}
    for key, name in mapping.items():
        item = raw[key]
        if type(item) is not dict or item.get("sensitive") is not False or type(item.get("value")) is not str:
            raise ValueError("Invalid native output")
        result[name] = item["value"]
    if not re.fullmatch(r"i-[0-9a-f]+", result["InstanceId"]) or not (
            re.fullmatch(r'fs-[0-9a-f]{8,17}', result['FileSystemId']) if efs else
            re.fullmatch(r"vol-[0-9a-f]+", result["DataVolumeId"])):
        raise ValueError("Invalid native launch identifiers")
    result["PrivateIp"] = str(ipaddress.IPv4Address(result["PrivateIp"]))
    if public:
        address = ipaddress.IPv4Address(result["PublicIp"])
        if not address.is_global or address.is_multicast:
            raise ValueError("Invalid native public IPv4")
        result["PublicIp"] = str(address)
    return result


def bootstrap_status(directory):
    path = directory / BOOTSTRAP
    if not _exists(path):
        return "new"
    record = _read_private(path)
    fields = {"status", "launch_sha256", "state_sha256"}
    if 'AUTOMQ_CONSOLE_HOST_V1' in (directory / 'main.tf.json').read_text():
        # Both access modes publish the host key for the administrator's
        # Terraform connection. Only the wizard's public tunnel pins a local
        # known_hosts file. Require the package and launch to agree.
        public = _public_console(directory, _package(directory)[0])
        if public != ('PublicIp' in _read_private(directory / LAUNCH)):
            raise ValueError('Console access mode changed')
        if public:
            fields.add('host_sha256')
            if record.get('host_sha256') != _digest(directory.parent.parent / 'state/console/.console-known-hosts', private=True):
                raise ValueError('Console host key changed')
    if set(record) != fields or record["status"] not in ("uncertain", "completed"):
        raise ValueError("Invalid native bootstrap record")
    if _digest(directory / LAUNCH, private=True) != record["launch_sha256"] or _state_hash(directory) != record["state_sha256"]:
        raise ValueError("Native bootstrap receipt changed")
    return record["status"]


def _public_console(directory, address):
    # A private deployment may own the same five resources as a public tunnel.
    from native_endpoint_rule import RULE
    from native_terraform_ec2_console import compute_addresses
    kind = json.loads((directory / 'manifest.json').read_text())['kind'].removesuffix('_endpoint')
    return (compute_addresses([item for item in address if item != RULE]) == list(PUBLIC_ADDRESSES)
            and kind.removesuffix('_retained').removesuffix('_efs').removesuffix('_reuse') == PUBLIC_KIND)


def _verified_launch(directory, binding):
    with locked(directory):
        address, package_hash = _package(directory)
        record = _read_journal(directory / CONTROL)
        state_hash = _state_hash(directory)
        if not record or record['stage'] != 'installed' or 'console/' + SCRIPT in binding['sha256']:
            raise ValueError('Unverified EC2 initialization')
        _match_record(record, address, package_hash, state_hash)
        launch = _launch(directory, _runner(directory, _control(directory)), _public_console(directory, address))
        _write_private(directory / LAUNCH, launch)
    return launch, state_hash


def _initialize(ui, root, binding, invoke, preview):
    from native_terraform_bundle import _status
    from native_console_init import INPUT, delivery_agent, legacy
    from native_transfer_pin import connection_pin, PIN_ERROR
    from native_console_host import pin
    from native_terraform_delivery import load
    child = root / 'console-init'
    status = _status(child)
    if status == 'installed':
        return 0
    if status not in ('new', 'planned_create', 'delivery_failed'):
        raise ValueError('Unresolved Console initialization')
    source, paths = verify_source(binding)
    launch, _ = _verified_launch(root / 'console', binding)
    pinned = pin(ui, paths['console/runtime.env'].parent, launch, load(root))
    variables = records_directory(source) / INPUT
    with delivery_agent(child) as sock:
        anchor = pinned.strip().split(' ', 1)[1]
        known = paths['console/runtime.env'].parent / '.console-known-hosts'
        retry = status == 'delivery_failed'
        transfer = connection_pin(known, pinned, sock, retry=retry)
        values = dict(host_key=anchor, instance_id=launch['InstanceId'])
        old = legacy(child)
        if not old:
            values['transfer_host_key'] = transfer or anchor
        _write_private(variables, values)

        def recheck():
            if (_read_private(variables) != values or known.read_text() != pinned or
                    (retry and connection_pin(known, pinned, sock, retry=True) != transfer)):
                raise NativeError(PIN_ERROR)

        return invoke(ui, child, 'deploy', variables, preview=preview, bundle_root=root,
                      provider_env={'SSH_AUTH_SOCK': sock}, transfer_pin=transfer if old else None,
                      check_delivery=recheck, retry=retry)


def observe_console(ui, directory, binding, *, native_init=False):
    from cmp_sign import console_requirements, service_credentials
    from final_deployment import wait_for_console_metadata
    from native_terraform_bundle import _status
    source, paths = verify_source(binding)
    launch, state_hash = _verified_launch(directory, binding)
    requirements = console_requirements(_read_private(paths['cluster-request']), _read_private(paths['review']))
    ui.explain(tr('EC2 is initializing Console from the declared cloud-init configuration. Checking the Console API without running a remote installer.'))
    trusted = {}
    try:
        if 'PublicIp' in launch and 'AUTOMQ_CONSOLE_HOST_V1' in (directory / 'main.tf.json').read_text():
            from native_console_host import pin
            from native_terraform_delivery import load
            home = paths['console/runtime.env'].parent
            info = load(directory.parent)
            if native_init:
                from native_console_init import INPUT
                child = directory.parent / 'console-init'
                public = source / 'state/records' / INPUT
                if (not info.get('console_init_sha256') or _status(child) != 'installed'
                        or _digest(public, private=True) != _read_journal(child / CONTROL)['variables_sha256']):
                    raise ValueError('Missing initialization receipt')
                saved = _read_private(public)
                known = home / '.console-known-hosts'
                _private_regular(known)
                if (saved['instance_id'] != launch['InstanceId']
                        or known.read_text() != launch['PublicIp'] + ' ' + saved['host_key'] + '\n'):
                    raise ValueError('Changed initialization target')
            else:
                pinned = pin(ui, home, launch, info)
            if not native_init and info.get('runtime_delivery') == 'ssh-stdin-v1':
                from native_console_host import deliver
                ui.explain(tr('Sending the approved Console settings through the verified SSH connection.'))
                deliver(directory, launch, paths['console/runtime.env'], binding['sha256']['console/runtime.env'], pinned)
            trusted['host_sha256'] = _digest(home / '.console-known-hosts', private=True)
        with console_connection(directory.parent, binding, initializing=True) as url:
            wait_for_console_metadata(ui, url, service_credentials(paths['cmp-credentials']),
                                      requirements, new_console=True)
    except SetupError as error:
        ui.show_error(tr('Console is not ready yet'), error)
        ui.explain(tr('Keep the deployment folder. Check first boot, delivery of the Console settings and the EBS attachment. Resume to check again without reinstalling Console.'))
        return 1
    if _status(directory) != 'installed' or _state_hash(directory) != state_hash:
        raise ValueError('Console state changed')
    verify_source(binding)
    _write_private(directory / BOOTSTRAP, dict(status='completed', state_sha256=state_hash,
                                              launch_sha256=_digest(directory / LAUNCH, private=True), **trusted))
    return 0


def bootstrap_console(ui, directory, binding, key=None, *, runner=None, execute=None):
    """Exercise the old journal format with an injected simulation only."""
    if execute is None or runner is None:
        return 1
    try:
        with locked(directory):
            source, paths = verify_source(binding)
            address, package_hash = _package(directory)
            record = _read_journal(directory / CONTROL)
            state_hash = _state_hash(directory)
            if address not in (list(ADDRESSES), list(PUBLIC_ADDRESSES)) or record is None or record["stage"] != "installed":
                raise ValueError("Native Console compute stage is not installed")
            _match_record(record, address, package_hash, state_hash)
            status = bootstrap_status(directory)
            if status == "completed":
                return 0
            if status == "uncertain":
                ui.explain(tr("The original Console application initialization is uncertain. Check the recorded EC2 instance; the wizard will not rerun it automatically."))
                return 1
            if not ui.confirm_dialog(tr("Initialize the new EC2 Console application"),
                                     tr("The wizard will use the original reviewed SSH installation files on the exact Terraform-owned instance. No cloud resources will be created by this step."),
                                     accept=tr("Confirm and continue"), decline=tr("Keep the files and stop")):
                return 0
            run = runner or _runner(directory, _control(directory))
            public = address == list(PUBLIC_ADDRESSES)
            if public:
                if key is not None:
                    raise ValueError("The generated native Console must use its original key")
                key = key_path(directory)
                _private_regular(key)
            launch = _launch(directory, run, public)
            if _state_hash(directory) != state_hash:
                raise ValueError("Native state changed while reading the launch receipt")
            _write_private(directory / LAUNCH, launch)
            journal = {"status": "uncertain", "launch_sha256": _digest(directory / LAUNCH, private=True),
                       "state_sha256": state_hash}
            verify_source(binding)
            if _state_hash(directory) != state_hash:
                raise ValueError("Native state changed before application initialization")
            _write_private(directory / BOOTSTRAP, journal)
            command = ["bash", str(paths[f"console/{SCRIPT}"]), str(directory / LAUNCH)]
            if key is not None:
                command.append(str(key))
            # Output may contain private diagnostic context; do not render it.
            status = execute(command)
            if status != 0:
                ui.explain(tr("The Console application initialization did not complete. Check the original EC2 instance and keep the native deployment directory. No automatic retry was started."))
                return 1
            # The record was uncertain before any external effect. Atomic
            # replacement is confined to this private bundle.
            target = directory / BOOTSTRAP
            temp = directory / (BOOTSTRAP + ".complete")
            _write_private(temp, {**journal, "status": "completed"})
            os.replace(temp, target)
            ui.explain(tr("Console application initialization recorded. Verify Console and its subscription before creating Kafka."))
            return 0
    except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        ui.explain(tr("The native Console application initialization could not be verified. No automatic retry was started."))
        return 1
    except KeyboardInterrupt:
        ui.explain(tr("Native bundle operation interrupted. Check native lifecycle status before continuing."))
        return 130


def kafka_inputs(bundle, binding, endpoint, *, approval=None):
    """The ordinary VM inputs come from the original private request; no prompts."""
    source, paths = verify_source(binding)
    directory = bundle / "console"
    if bootstrap_status(directory) != "completed":
        raise ValueError("Console application initialization is not complete")
    review = _read_private(paths["review"])
    request = _read_private(paths["cluster-request"])
    ordinary = json.loads((bundle / "kafka" / "ordinary.auto.tfvars.json").read_text())["ordinary"]
    from native_terraform_foundation import bound_groups, installed_group
    pins = _read_private(paths["handoff"]).get("terraform_groups", {})
    for name, child in bound_groups(bundle, pins).items():
        target = request["spec"]
        if name == "fs-sg":
            target = target["fileSystemForFsWal"]
        if "securityGroups" in target:
            raise ValueError("Cannot replace existing security groups")
        target["securityGroups"] = [installed_group(child)]
    if 'dnsZoneName' in request['spec']:
        from native_private_zone import installed
        from native_terraform_delivery import load
        info = load(bundle)
        if request['spec'].pop('dnsZoneName') != info['private_zone']['name']:
            raise ValueError('Wrong Kafka DNS target')
        request['spec']['dnsZone'] = installed(bundle, info)
    inputs = prepared_kafka_inputs(request, review, endpoint, ordinary)
    # The environment ID is already bound in the native Kafka root.
    destination = (records_directory(source) if _exists(bundle / '.wizard-delivery') else bundle) / KAFKA_VARS
    _write_private(destination, inputs)
    if approval is not None:
        approval.check_target()
        # Bind the derived values, not a later read of a potentially replaced file.
        approval.inputs['kafka'] = sha256((json.dumps(inputs, sort_keys=True, indent=2) + "\n").encode()).hexdigest()
    from cmp_sign import service_credentials
    ak, sk = service_credentials(paths["cmp-credentials"])
    return destination, {"AUTOMQ_BYOC_ACCESS_KEY": ak, "AUTOMQ_BYOC_SECRET_KEY": sk}


@contextmanager
def console_connection(bundle, binding, *, initializing=False):
    source, _ = verify_source(binding)
    directory = bundle / "console"
    address, _ = _package(directory)
    if _exists(bundle / '.wizard-delivery'):
        from native_terraform_bundle import _status
        if (_status(directory) != 'installed' or
                bootstrap_status(directory) != ('new' if initializing else 'completed')):
            raise ValueError('Console installation and launch records do not match')
    launch = _read_private(directory / LAUNCH)
    from native_endpoint_rule import RULE
    from native_terraform_ec2_console import compute_addresses
    address = compute_addresses([item for item in address if item != RULE])
    if address in (list(ADDRESSES), list(KEY_ADDRESSES), list(GROUP_ADDRESSES)) or (
            address == list(PUBLIC_ADDRESSES) and not _public_console(directory, address)):
        yield "http://" + launch["PrivateIp"] + ":8080"
        return
    if address != list(PUBLIC_ADDRESSES):
        raise ValueError("Unsupported Console connection")
    port_file = directory / "native-console-port.json"
    if not _exists(port_file):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        _write_private(port_file, {"port": port})
    row = _read_private(port_file)
    if set(row) != {"port"} or type(row["port"]) is not int or not 1024 <= row["port"] <= 65535:
        raise ValueError("Invalid native Console tunnel record")
    from console import public_console_tunnel
    from deployment_preparation import PreparationError
    from native_console_ssh import problem
    opened = False
    try:
        with public_console_tunnel(records_directory(source), native_receipt=directory / LAUNCH,
                                   native_key=key_path(directory), local_port=row["port"]) as endpoint:
            if endpoint != f'http://127.0.0.1:{row["port"]}':
                raise ValueError("Native Console tunnel did not use its recorded endpoint")
            opened = True
            yield endpoint
    except (PreparationError, FileNotFoundError) as error:
        if opened:
            raise  # A downstream failure is not a tunnel failure.
        if _exists(bundle / '.wizard-delivery'):
            if isinstance(error, FileNotFoundError):
                raise problem('missing' if error.filename == 'ssh' else 'identity') from None
            raise problem(error.category) from None
        raise ValueError("The original native Console SSH tunnel could not start") from None


def _legacy_started(source):
    records = records_directory(source)
    console = section_directory(records, "console")
    return (any(records.glob("signed-create*"))
            or any(_exists(console / name) for name in ("console-launch.json", "console-installed.json", "console-eks.uid"))
            or _exists(records / "kafka-connection.json"))


def ec2_bundle_lifecycle(ui, root, binding, statuses, operation, variables, console_variables, preview,
                         console_ssh_key, invoke, bootstrap=None, *, approval=None, native_init=False):
    """Check first boot after the native compute phase, then deploy VM Kafka."""
    from deployment_operation import operation_lock, DeploymentBusy, NATIVE_CLAIM
    cloud = 'console/' + SCRIPT not in binding['sha256']
    if cloud:
        required = json.loads((root / 'console/manifest.json').read_text())['required_external_inputs']
        if console_ssh_key is not None or (operation != 'status' and bool(required) != bool(console_variables)):
            raise ValueError('Only the reviewed cloud-init references may be supplied')
    if variables is not None or (console_variables is not None and not cloud):
        ui.explain(tr("This EC2 bundle uses the original reviewed inputs automatically; do not supply replacement variable files."))
        return 1
    source, paths = verify_source(binding)
    console = root / "console"
    kafka = root / "kafka"
    from native_terraform_bundle import _status
    from native_terraform_foundation import bound_foundation, bound_groups, group_id, installed_group
    review = _read_private(paths["handoff"])
    foundation = bound_foundation(records_directory(source), review, _read_private(paths["cluster-request"]))
    deferred = bound_groups(root, review.get("terraform_groups", {}))
    if deferred:
        from native_terraform_delivery import load
        if (not cloud or set(deferred) & set(foundation)
                or load(root).get("terraform_groups") != review["terraform_groups"]):
            raise ValueError("Inconsistent group ownership")
        foundation.update(deferred)
    from native_runtime_iam import STAGE
    if cloud and _exists(root / "delivery.json"):
        from native_terraform_delivery import load
        if load(root).get('runtime_iam'):
            deferred[STAGE] = foundation[STAGE] = root / STAGE
    foundation_status = {name: _status(child) for name, child in foundation.items()}
    if approval is None and operation != "uninstall":
        for name, value in foundation_status.items():
            ui.explain(tr("Native preparation {0}: {1}", name, value))
    if any(name not in deferred and value == "installed" and group_id(foundation[name]) != next(
            row["group_id"] for row in review["native_foundation"] if row["purpose"] == name)
           for name, value in foundation_status.items()):
        raise ValueError("Native preparation output differs from review")
    for name, status in foundation_status.items():
        if status == "installed":
            if name in deferred and name != STAGE:
                installed_group(deferred[name])
            continue
        if operation == "deploy" and (name not in deferred or status not in ("new", "planned_create")
                                      or any(s != "new" for s in statuses.values())):
            raise ValueError("Native preparation is not installed")
        if (operation == "resume" and "planned_destroy" not in (*statuses.values(), *foundation_status.values())
                and (name not in deferred or status not in ("new", "planned_create")
                     or any(s != "new" for s in statuses.values()))):
            raise ValueError("Missing prerequisite group")
    app = bootstrap_status(console) if statuses["console"] == "installed" else "not_applicable"
    init = root / 'console-init'
    init_status = _status(init) if native_init else None
    if native_init:
        if statuses['kafka'] not in ('new', 'destroyed') and init_status != 'installed':
            raise ValueError('Kafka requires recorded Console initialization')
        if init_status not in ('new', 'destroyed') and statuses['console'] != 'installed':
            raise ValueError('Unexpected initialization order')
        if operation == 'resume' and init_status in ('planned_create', 'planned_destroy'):
            operation = 'deploy' if init_status == 'planned_create' else 'uninstall'
    if approval is None and operation != "uninstall":
        ui.explain(tr("Console application initialization: {0}", app))
    if operation == "status":
        return 0
    if operation not in ("deploy", "resume", "uninstall"):
        raise ValueError("Invalid EC2 native operation")
    records = records_directory(source)
    try:
        with operation_lock(records):
            if _legacy_started(source):
                raise ValueError("The original legacy deployment has already started")
            claim = records / NATIVE_CLAIM
            expected = {"bundle": str(root), "bundle_sha256": _digest(root / "bundle.json")}
            sensitive = sensitive_state_required(_read_private(paths["cluster-request"]))
            if sensitive:
                expected["sensitive_state_acknowledged"] = True
            if approval is not None:
                if not (cloud and operation == "deploy" and not preview and approval.confirmed and approval.root == root):
                    raise ValueError("Invalid deployment scope")
                approval.check_target()
            if not _exists(claim):
                if operation != "deploy" or statuses != {"console": "new", "kafka": "new"}:
                    raise ValueError("The original native deployment claim is missing")
                if approval is None and not ui.confirm_dialog(tr("Use the native Terraform lifecycle for this review"),
                                         tr("The original deployment folder will be reserved for this native bundle. Existing network and identity prerequisites remain externally owned. Do not use the legacy deploy or cleanup for this bundle."),
                                         accept=tr("Confirm and continue"), decline=tr("Keep the files and stop")):
                    return 0
                if sensitive and approval is None and not ui.confirm_dialog(
                        tr("Review sensitive Terraform state"),
                        tr(SENSITIVE_STATE_WARNING),
                        accept=tr("Confirm and continue"), decline=tr("Keep the files and stop")):
                    return 0
            _write_private(claim, expected)
            if operation == "resume" and any(foundation_status[k] == "planned_create" for k in deferred):
                pending = [v for v in (*statuses.values(), *foundation_status.values()) if v.startswith("planned_")]
                if len(pending) != 1 or any(s != "new" for s in statuses.values()):
                    raise ValueError("No unique security group plan")
                operation = "deploy"
            if operation == "resume":
                pending = [name for name, value in {**statuses, **foundation_status}.items() if value in ("planned_create", "planned_destroy")]
                if len(pending) != 1:
                    raise ValueError("No unique native plan")
                name = pending[0]
                if name in foundation:
                    if name != STAGE and foundation_status.get(STAGE) not in (None, 'new', 'destroyed'):
                        raise ValueError('Remove runtime IAM before removing security groups')
                    if foundation_status[name] != "planned_destroy" or any(
                            value not in ("new", "destroyed") for value in statuses.values()):
                        raise ValueError("Native preparation cannot be removed until Kafka and Console are removed")
                    return invoke(ui, foundation[name], "resume", None, preview=preview, bundle_root=root)
                if name == "console":
                    if statuses["kafka"] not in ("new", "destroyed"):
                        raise ValueError("Kafka must not be owned when resuming Console")
                    return invoke(ui, console, "resume", console_variables, preview=preview, bundle_root=root)
                if app != "completed":
                    raise ValueError("Console bootstrap is not confirmed")
                with console_connection(root, binding) as endpoint:
                    inputs, env = kafka_inputs(root, binding, endpoint)
                    return invoke(ui, kafka, "resume", inputs, preview=preview, bundle_root=root, provider_env=env, sensitive_state_acknowledged=sensitive)
            if operation == "uninstall":
                if statuses["kafka"] in ("installed", "planned_destroy"):
                    with console_connection(root, binding) as endpoint:
                        inputs, env = kafka_inputs(root, binding, endpoint)
                        code = invoke(ui, kafka, "uninstall", inputs, preview=preview, bundle_root=root, provider_env=env, sensitive_state_acknowledged=sensitive)
                    if code != 0 or preview or _status(kafka) != "destroyed":
                        return code
                elif statuses["kafka"] not in ("new", "destroyed"):
                    raise ValueError("Kafka creation is not yet resolved")
                if native_init and init_status not in ('new', 'destroyed'):
                    from native_console_init import INPUT
                    if init_status not in ('installed', 'planned_destroy', 'delivery_failed'):
                        raise ValueError('Unconfirmed Console initialization')
                    code = invoke(ui, init, 'uninstall', records / INPUT, preview=preview, bundle_root=root)
                    if code or preview or _status(init) != 'destroyed':
                        return code
                if statuses["console"] in ("installed", "planned_destroy"):
                    code = invoke(ui, console, "uninstall", console_variables, preview=preview, bundle_root=root)
                    if code != 0 or preview or _status(console) != "destroyed":
                        return code
                elif statuses["console"] not in ("new", "destroyed"):
                    raise ValueError("Console installation is not yet resolved")
                elif not foundation:
                    raise ValueError("No successfully recorded EC2 Console resources are eligible for uninstall")
                for name in reversed(list(foundation)):
                    if foundation_status[name] == "destroyed":
                        continue
                    # No apply was authorized for this stage. Never create a
                    # pending group during cleanup or discard its audit record.
                    if name in deferred and foundation_status[name] in ("new", "planned_create"):
                        continue
                    if foundation_status[name] not in ("installed", "planned_destroy"):
                        raise ValueError("Native preparation ownership is not resolved")
                    code = invoke(ui, foundation[name], "uninstall", None, preview=preview, bundle_root=root)
                    if code != 0 or preview or _status(foundation[name]) != "destroyed":
                        return code
                return 0
            for name, child in deferred.items():
                if foundation_status[name] != "installed":
                    code = invoke(ui, child, "deploy", None, preview=preview, bundle_root=root)
                    if code != 0 or preview or _status(child) != "installed":
                        return code
                if name == STAGE:
                    continue
                identifier = installed_group(child, verify=True)
                if name == "cluster-sg":
                    target = _read_private(paths["review"])
                    arn = f"arn:aws:ec2:{target['region']}:{target['account']}:security-group/{identifier}"
                    _write_private(source / "iam" / "console-cluster-sg.json", {
                        "Version": "2012-10-17", "Statement": [
                            {"Effect": "Allow", "Action": "ec2:RunInstances", "Resource": arn}]})
            if statuses["console"] != "installed":
                if statuses["console"] not in ("new", "planned_create"):
                    raise ValueError("Native EC2 Console cannot be installed")
                code = invoke(ui, console, "deploy", console_variables, preview=preview, bundle_root=root)
                if code != 0 or preview or _status(console) != "installed":
                    return code
            if statuses["kafka"] == "installed":
                return 0
            if statuses["kafka"] not in ("new", "planned_create"):
                raise ValueError("Native Kafka stage cannot be installed")
            if native_init and init_status != 'installed':
                if bootstrap_status(console) != 'new':
                    raise ValueError('Refuse to repeat initialization')
                if preview:
                    ui.explain(tr("Initialize the Console application before planning Kafka. Preview did not start application initialization."))
                    return 0
                try:
                    code = _initialize(ui, root, binding, invoke, preview)
                except (SetupError, NativeError) as error:
                    ui.explain(tr(str(error)))
                    return 1
                if code or _status(init) != 'installed':
                    return code
            if bootstrap_status(console) != "completed":
                if preview:
                    ui.explain(tr("Initialize the Console application before planning Kafka. Preview did not start application initialization."))
                    return 0
                if cloud:
                    code = observe_console(ui, console, binding, native_init=native_init)
                elif bootstrap is not None:
                    code = bootstrap(ui, console, binding, console_ssh_key)
                else:
                    raise ValueError('Legacy application initialization is read-only')
                if code != 0 or bootstrap_status(console) != "completed":
                    return code
            with console_connection(root, binding) as endpoint:
                inputs, env = kafka_inputs(root, binding, endpoint, approval=approval)
                if not cloud:
                    ui.explain(tr("Open the new Console: {0}", endpoint + "/auth/login"))
                if not cloud and not ui.confirm_dialog(tr("Verify the new Console before creating Kafka"),
                                         tr("Confirm the new Console API is reachable from this machine, the environment is active and a subscription or trial is available. No Kafka request has been submitted by this step."),
                                         accept=tr("Confirm and continue"), decline=tr("Keep the files and stop")):
                    return 0
                return invoke(ui, kafka, "deploy", inputs, preview=preview, bundle_root=root, provider_env=env, sensitive_state_acknowledged=sensitive)
    except DeploymentBusy:
        ui.explain(tr("Another wizard is operating on the original deployment. No native stage was started."))
        return 1
