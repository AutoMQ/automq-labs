"""Native Terraform module for an explicitly prepared Console environment.

No provisioning of the environment, identities, network, buckets, or Console.
No Terraform execution, credential reads, import, or legacy state adoption.
The operator must supply the existing independently reviewed target inputs.
"""
from hashlib import sha256
import json
import re
import unicodedata
from types import SimpleNamespace

from i18n import tr
from native_terraform_config import OrdinaryParameters, compile_ordinary
from native_terraform_console import PATHS

PROVIDER_VERSION = "0.4.10"
PROVIDER_REVISION = "c991200250a5f607d9d2a7b270c9443de2a2a176"
DIRECT_HELM_PROVIDER_VERSION = "2.17.0"


def _json(value):
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _variable(description, type_expression="any", *, sensitive=False):
    entry = {"description": description, "type": type_expression, "nullable": False}
    if sensitive:
        entry["sensitive"] = True
    return entry


def _reviewed_storage(request, storage, binding):
    """Only exact ordinary filesystem settings from an existing review."""
    wal, zones = request["wal"], request["availability_zones"]
    if wal not in ("efs", "fsx"):
        if storage is not None:
            raise ValueError("Unexpected reviewed filesystem settings")
        return None
    if zones != 3 or not binding:
        raise ValueError("Filesystem WAL requires the original three-zone wizard review")
    direct = request["mode"] == "direct_eks"
    keys = {"file_system_type", "file_system_count", "throughput_mibps_per_file_system"}
    if direct:
        keys.add("claim_name")
    if type(storage) is not dict or set(storage) != keys:
        raise ValueError("Missing or invalid reviewed filesystem settings")
    expected_type = "EFS_PROVISIONED" if wal == "efs" else "ONTAP_V2"
    if storage["file_system_type"] != expected_type:
        raise ValueError("Reviewed filesystem type does not match WAL")
    count, throughput = storage["file_system_count"], storage["throughput_mibps_per_file_system"]
    if type(count) is not int or type(throughput) is not int:
        raise ValueError("Invalid reviewed filesystem sizing")
    if wal == "efs":
        if count != 1 or not 10 <= throughput <= 1024 or request["ordinary"]["efs_throughput"] != throughput:
            raise ValueError("Reviewed EFS sizing does not match original request")
    else:
        from model import FSX_TIERS, FSX_MAX_FILE_SYSTEMS
        if (request["ordinary"]["efs_throughput"] is not None
                or throughput not in {tier for tier, _ in FSX_TIERS}
                or not 1 <= count <= FSX_MAX_FILE_SYSTEMS
                or (direct and count != 1)
                or (not direct and request["platform"] == "eks")):
            raise ValueError("Unsupported reviewed FSx sizing or platform")
    if direct:
        claim = storage["claim_name"]
        if type(claim) is not str or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", claim):
            raise ValueError("Invalid reviewed persistent volume claim")
    return storage


def _ordinary_metadata(metadata):
    if metadata is None:
        return {}
    if type(metadata) is not dict or set(metadata) != {"description", "tags"}:
        raise ValueError("Invalid reviewed instance metadata")
    description, tags = metadata["description"], metadata["tags"]
    if type(description) is not str or (description and not re.fullmatch(r"[A-Za-z0-9_ -]{3,256}", description)):
        raise ValueError("Unsupported native description")
    if type(tags) is not list:
        raise ValueError("Invalid reviewed tags")
    data = {}
    for row in tags:
        if type(row) is not dict or set(row) != {"name", "value"}:
            raise ValueError("Invalid reviewed tag")
        name, value = row["name"], row["value"]
        if (type(name) is not str or type(value) is not str or not 1 <= len(name) <= 128
                or len(value) > 256 or name in data or name.lower().startswith(("aws:", "automq"))
                or value.lower().startswith("aws:")):
            raise ValueError("Invalid reviewed tag")
        if any(not (char.isalnum() or unicodedata.category(char) == "Zs" or char in "_.:/=+-@")
               for char in name + value):
            raise ValueError("Unsupported native tag")
        data[name] = value
    result = {}
    if description:
        result["description"] = description
    if data:
        result["tags"] = data
    return result


def _security_choice_conditions(choices):
    """Bind previously chosen enum values, never credentials/security material."""
    if choices is None:
        return []
    if type(choices) is not dict or set(choices) != {"authentication_methods", "transit_encryption_modes",
                                                     "certificate_authority_required"}:
        raise ValueError("Invalid reviewed security choices")
    auth, transport = choices["authentication_methods"], choices["transit_encryption_modes"]
    ca = choices["certificate_authority_required"]
    for values, allowed in ((auth, {"anonymous", "sasl", "mtls"}), (transport, {"plaintext", "tls"})):
        if (type(values) is not list or not values or any(type(v) is not str or v not in allowed for v in values)
                or len(values) != len(set(values))):
            raise ValueError("Invalid reviewed security choices")
    if (type(ca) is not bool or ("mtls" in auth and (not ca or "tls" not in transport))
            or ("anonymous" in auth and "plaintext" not in transport)):
        raise ValueError("Invalid reviewed certificate requirement")
    # Preserve the choices already made using the original wizard; operator
    # supplies original material separately. This is not a new security setup.
    sec = "var.prepared_features.security"
    checks = [(f"try(toset({sec}.{field}) == toset(" + json.dumps(value) + "), false)",
               "The prepared security choices must match the original wizard review.")
              for field, value in (("authentication_methods", auth), ("transit_encryption_modes", transport))]
    checks.append((f'try({sec}.data_encryption_mode == "CPMK" && {sec}.tls_hostname_validation_enabled == true, false)',
                   "The original data encryption and hostname validation choices must be preserved."))
    if "tls" in transport:
        checks.append((f"try(length({sec}.certificate_chain) > 0 && length({sec}.private_key) > 0, false)",
                       "The original reviewed private TLS material is required from the authorized operator."))
    if ca:
        checks.append((f"try(length({sec}.certificate_authority) > 0, false)",
                       "The original reviewed certificate authority is required from the authorized operator."))
    return checks


def _bind_provider_objects(native, prepared, conditions):
    """Provider 0.4.10 decodes nested Go structs during validate.

    Keep object boundaries known without embedding private values. The
    provider also checks the reviewed bucket name before it knows inputs.
    """
    def fields(path, values):
        if not all(re.fullmatch(r'[a-z][a-z_0-9]*', key) for key in values):
            raise ValueError("Unsupported provider field")
        if path.startswith("prepared_"):
            conditions.append(("jsonencode(keys(var." + path + ")) == jsonencode(" + json.dumps(sorted(values)) + ")",
                               "Supply exactly the reviewed provider fields."))
        return {key: "$" + "{var." + path + "." + key + "}" for key in values}

    spec = prepared["prepared_compute_specs"]
    buckets = spec["data_buckets"]
    if len(buckets) != 1 or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", buckets[0]["bucket_name"]):
        raise ValueError("Expected one reviewed S3 bucket")
    conditions.append(("jsonencode(var.prepared_compute_specs.data_buckets) == jsonencode(" +
                       json.dumps(buckets) + ")", "Use the reviewed Kafka data bucket."))
    compute = fields("ordinary.compute_specs", native["compute_specs"])
    compute.update(fields("prepared_compute_specs", spec))
    compute["data_buckets"] = buckets
    compute["networks"] = [fields(f"prepared_compute_specs.networks[{i}]", row)
                           for i, row in enumerate(spec["networks"])]
    # Provider 0.4.10 treats multiple fully unknown network objects as
    # duplicates at validate time. Bind only the reviewed zone, not subnet IDs.
    if len(compute["networks"]) > 1:
        for i, network in enumerate(compute["networks"]):
            zone = spec["networks"][i]["zone"]
            if not re.fullmatch(r"[a-z0-9-]+", zone):
                raise ValueError("Invalid reviewed availability zone")
            network["zone"] = zone
            conditions.append((f"var.prepared_compute_specs.networks[{i}].zone == {json.dumps(zone)}",
                               "Use the reviewed availability zone."))
    if "prepared_filesystem" in prepared:
        # The provider also validates WAL mode and sizing before inputs are
        # known. These values are fixed by the reviewed ordinary file.
        fs = dict(native["compute_specs"]["file_system_param"])
        fs.update(fields("prepared_filesystem", prepared["prepared_filesystem"]))
        compute["file_system_param"] = fs
    other = prepared["prepared_features"]
    features = fields("ordinary.features", native["features"])
    features.update(fields("prepared_features", other))
    if "prepared_filesystem" in prepared:
        features["wal_mode"] = native["features"]["wal_mode"]
    features["security"] = fields("prepared_features.security", other["security"])
    if "metrics_exporter" in other:
        features["metrics_exporter"] = {"prometheus": fields(
            "prepared_features.metrics_exporter.prometheus", other["metrics_exporter"]["prometheus"])}
    return compute, features


def protected_expressions():
    """Only these field-level expressions have a second, file-backed input.
    The wizard always provides the full reviewed values as before.
    """
    from terraform_operator import TLS_FILES
    result = {}
    for name, filename in TLS_FILES.items():
        field = 'var.prepared_features.security.' + name
        result[field] = '(' + field + ' != null ? ' + field + ' : sensitive(file("${path.module}/../../secrets/kafka/' + filename + '")))'
    for name in ('instance_configs', 'metrics_exporter'):
        field = 'var.prepared_features.' + name
        result[field] = ('(' + field + ' != null ? ' + field +
                         ' : sensitive(jsondecode(file("${path.module}/../../secrets/kafka/features.json")).' + name + '))')
    return result


def _file_features(features, prepared, conditions):
    """Keep the original typed provider object and all reviewed preconditions."""
    from terraform_operator import TLS_FILES
    other = prepared['prepared_features']
    expressions = protected_expressions()
    for name, filename in TLS_FILES.items():
        if name not in other['security']:
            continue
        field = 'var.prepared_features.security.' + name
        expr = expressions[field]
        features['security'][name] = '${' + expr + '}'
        conditions[:] = [(check.replace(field, expr), message) for check, message in conditions]
        digest = sha256(other['security'][name].encode()).hexdigest()
        conditions.append(('sensitive(sha256(' + expr + ')) == "' + digest + '"',
                           'Use the original reviewed server TLS files.'))
    extra = {k: other[k] for k in ('metrics_exporter', 'instance_configs') if k in other}
    if extra:
        digest = sha256(json.dumps(extra).encode()).hexdigest()
        for name in extra:
            field = 'var.prepared_features.' + name
            expr = expressions[field]
            if name == 'metrics_exporter':
                # Provider 0.4.10 rejects an all-unknown Prometheus object at
                # validate time. Bind the reviewed non-secret discriminator only.
                auth = extra[name]['prometheus']['auth_type']
                if auth not in ('sigv4', 'basic', 'bearer', 'noauth'):
                    raise ValueError('Unsupported Prometheus authentication')
                for key in features[name]['prometheus']:
                    features[name]['prometheus'][key] = (auth if key == 'auth_type' else
                                                         '${' + expr + '.prometheus.' + key + '}')
                conditions.append((field + '.prometheus.auth_type == ' + json.dumps(auth),
                                   'Use the reviewed Prometheus authentication method.'))
            else:
                features[name] = '${' + expr + '}'
            conditions[:] = [(check.replace(field, expr), message) for check, message in conditions]
            conditions.append(('(' + field + ' != null ? true : filesha256("${path.module}/../../secrets/kafka/features.json") == "' + digest + '")',
                               'Restore the reviewed optional settings.'))


def kafka_package(request, binding=None, storage=None, metadata=None, security_choices=None, feature_choices=None, prepared=None):
    """Generate a real native root for the Kafka phase of a prepared Console.

    Exact ordinary fields are fixed by the input. All environment-specific
    settings are required from the operator's reviewed prepared target, never
    inferred from sample defaults. Filesystem WAL requires reviewed sizing.
    """
    mode, platform = request["mode"], request["platform"]
    if (mode, platform) not in PATHS or mode == "direct_eks":
        raise ValueError("Console Kafka module requires a Console deployment path")
    wal, zones = request["wal"], request["availability_zones"]
    if wal not in ("s3", "ebs", "efs", "fsx") or type(zones) is not int or zones not in (1, 3) or (wal == "ebs" and zones != 1):
        raise ValueError("Unsupported native Console WAL placement")
    storage = _reviewed_storage(request, storage, binding)
    params = OrdinaryParameters.from_dict(request["ordinary"])
    base = SimpleNamespace(mode=mode, kafka_platform=platform, availability_zones=zones, wal=wal)
    native = compile_ordinary(SimpleNamespace(base=base), params)["native_fragment"]
    native.update(_ordinary_metadata(metadata))
    if storage is not None:
        native["compute_specs"]["file_system_param"] = dict(storage)
    bound = binding or {}
    ordinary_text = _json({"ordinary": native, **bound})
    # Variables have no defaults. Do not auto-select resources or allow the
    # provider to fall back to an environment supplied by the sample.
    variables = {
        "ordinary": _variable("Exact ordinary instance configuration generated by the wizard."),
        "environment_id": _variable("Independently reviewed existing AutoMQ BYOC environment identifier.", "string"),
        "console_endpoint": _variable("Independently reviewed existing Console API endpoint.", "string"),
        "prepared_compute_specs": _variable("Remaining reviewed compute settings and existing target references; no ordinary keys."),
        "prepared_features": _variable("Remaining reviewed feature settings, including the explicit security configuration; no ordinary keys.", sensitive=True),
    }
    # Fail closed for missing target references and mismatched ordinary values;
    # the source provider validates the full object. No new permissions.
    conditions = [
        ("filesha256(\"\u0024{path.module}/ordinary.auto.tfvars.json\") == " +
         json.dumps(sha256(ordinary_text.encode()).hexdigest()),
         "The ordinary input file differs from the generated handoff."),
        ("var.ordinary == jsondecode(file(\"\u0024{path.module}/ordinary.auto.tfvars.json\")).ordinary",
         "The ordinary configuration must not be overridden."),
        ("length(setintersection(keys(var.prepared_compute_specs), keys(var.ordinary.compute_specs))) == 0",
         "Prepared compute inputs must not override the reviewed ordinary configuration."),
        ("length(setintersection(keys(var.prepared_features), keys(var.ordinary.features))) == 0",
         "Prepared feature inputs must not override the reviewed ordinary configuration."),
        ("try(length(var.prepared_compute_specs.networks) == " + str(zones) +
         " && alltrue([for n in var.prepared_compute_specs.networks : length(n.subnets) == 1]) && length(var.prepared_compute_specs.data_buckets) > 0 && length(var.prepared_compute_specs.instance_role) > 0 && length(var.prepared_compute_specs.dns_zone) > 0, false)",
         "Prepared placement, bucket, identity and DNS references must be explicit."),
        ("try(length(var.prepared_features.security.authentication_methods) > 0 && length(var.prepared_features.security.transit_encryption_modes) > 0 && length(var.prepared_features.security.data_encryption_mode) > 0 && var.prepared_features.security.tls_hostname_validation_enabled != null, false)",
         "The reviewed security configuration must be explicit."),
        ("length(trimspace(var.environment_id)) > 0 && length(trimspace(var.console_endpoint)) > 0",
         "The prepared environment and Console endpoint must be explicit."),
    ]
    conditions.extend(_security_choice_conditions(security_choices))
    if "environment_id" in bound:
        conditions.append(("var.environment_id == " + json.dumps(bound["environment_id"]),
                           "The prepared environment must match the original wizard review."))
    if platform == "ec2":
        conditions.append(("try(length(var.prepared_compute_specs.security_groups) > 0, false)",
                           "Prepared EC2 security groups must be explicitly referenced."))
    else:
        conditions.append(("try(length(var.prepared_compute_specs.kubernetes_cluster_id) > 0 && length(var.prepared_compute_specs.kubernetes_namespace) > 0 && length(var.prepared_compute_specs.kubernetes_service_account) > 0 && length(var.prepared_compute_specs.kubernetes_load_balancer_subnets) > 0 && length(var.prepared_compute_specs.schedule_spec) > 0, false)",
                           "Prepared EKS placement and workload references must be explicit."))
    # Do not silently discard extra attributes when Terraform converts an
    # object to the provider's schema. These are the fixed source's remaining
    # input names for the supported S3/EBS phase only.
    compute_keys = ["networks", "data_buckets", "instance_role", "dns_zone", "security_groups", "key_pair"]
    if platform == "eks":
        compute_keys += ["kubernetes_cluster_id", "kubernetes_namespace",
                         "kubernetes_service_account", "kubernetes_load_balancer_subnets", "schedule_spec"]
    feature_keys = ["security", "instance_configs"]
    if feature_choices is not None:
        if (type(feature_choices) is not dict or set(feature_choices) != {"metrics_exporter", "instance_configs"}
                or any(type(value) is not bool for value in feature_choices.values())):
            raise ValueError("Invalid reviewed optional feature choices")
        feature_keys = ["security"] + [key for key, enabled in feature_choices.items() if enabled]
        for key, enabled in feature_choices.items():
            conditions.append((f'contains(keys(var.prepared_features), "{key}") == ' + str(enabled).lower(),
                               "The optional native feature configuration must match the original review."))
    security_keys = ["authentication_methods", "transit_encryption_modes", "data_encryption_mode",
                     "tls_hostname_validation_enabled", "certificate_authority", "certificate_chain", "private_key"]
    for path, allowed in (("var.prepared_compute_specs", compute_keys),
                          ("var.prepared_features", feature_keys),
                          ("var.prepared_features.security", security_keys)):
        conditions.append(("try(length(setsubtract(toset(keys(" + path + ")), toset(" +
                           json.dumps(allowed) + "))) == 0, false)",
                           "The prepared input contains an unsupported attribute."))
    # Storage references are supplied by the operator; no new security
    # groups or subnet settings are planned by this generator.
    compute_expression = "merge(var.prepared_compute_specs, var.ordinary.compute_specs)"
    if storage is not None:
        variables["prepared_filesystem"] = _variable("Explicit reviewed filesystem references; no sizing overrides.")
        conditions.extend([
            ("try(length(setsubtract(toset(keys(var.prepared_filesystem)), toset([\"security_groups\", \"subnet_ids\"]))) == 0 && length(var.prepared_filesystem.security_groups) > 0 && alltrue([for group in var.prepared_filesystem.security_groups : length(trimspace(group)) > 0]), false)",
             "Explicit reviewed filesystem references are required; sizing must not be overridden."),
        ])
        if platform == "eks":
            conditions.append(("try(length(distinct(var.prepared_filesystem.subnet_ids)) >= 3 && alltrue([for subnet in var.prepared_filesystem.subnet_ids : length(trimspace(subnet)) > 0]), false)",
                               "Prepared EKS filesystem subnet references must cover all three zones."))
        compute_expression = ("merge(var.prepared_compute_specs, var.ordinary.compute_specs, "
                              "{file_system_param = merge(var.ordinary.compute_specs.file_system_param, var.prepared_filesystem)})")
    compute = "$" + "{" + compute_expression + "}"
    features = "$" + "{merge(var.prepared_features, var.ordinary.features)}"
    if prepared is not None:
        compute, features = _bind_provider_objects(native, prepared, conditions)
        if mode == "new_console" and platform == "ec2":
            _file_features(features, prepared, conditions)
    # Terraform JSON strings use interpolation expressions for typed values.
    root = {
        "terraform": {"required_version": ">= 1.9.0, < 2.0.0",
                      "required_providers": {"automq": {"source": "automq/automq", "version": "= " + PROVIDER_VERSION}}},
        "variable": variables,
        "provider": {"automq": {"automq_byoc_endpoint": "${var.console_endpoint}"}},
        "resource": {"automq_kafka_instance": {"kafka": {
            "environment_id": "${var.environment_id}", "name": "${var.ordinary.name}",
            "version": "${var.ordinary.version}",
            **{field: "${var.ordinary." + field + "}" for field in ("description", "tags") if field in native},
            "compute_specs": compute,
            "features": features,
            "timeouts": {"create": "30m", "delete": "30m"},
            "lifecycle": {"precondition": [{"condition": "${" + expr + "}", "error_message": msg}
                                           for expr, msg in conditions]},
        }}},
        "output": {"instance_id": {"value": "${automq_kafka_instance.kafka.id}"},
                   "instance_status": {"value": "${automq_kafka_instance.kafka.status}"},
                   "endpoints": {"value": "${automq_kafka_instance.kafka.endpoints}", "sensitive": True}},
    }
    # The fixed source provider is the native resource owner, not the wizard's
    # legacy receipt. Never include credentials, placeholder target IDs or state.
    files = {"main.tf.json": _json(root), "ordinary.auto.tfvars.json": ordinary_text}
    files["README.md"] = "\n\n".join([
        "# " + tr("Native Terraform Kafka phase"),
        tr("This is a native Terraform root for the Kafka phase of an already installed and prepared Console. It is not the complete deployment."),
        tr("Keep ordinary.auto.tfvars.json unchanged. Check required_external_inputs in manifest.json. For this root alone, supply those inputs in a protected local variable file. For a full export, follow the deployment guide and use the prepared inputs and upstream outputs."),
        *([tr("Keep the reviewed authentication and transport settings. This root alone omits server keys. In a full export, check state/records/kafka.inputs.json under the export directory for prepared_features.security. It can contain the server certificate chain, private key and CA. Never replace it with a redacted example or a client key.")] if security_choices is not None else []),
        tr("Use the Provider's existing authorized credentials without placing them in the generated files. Complete all original deployment prerequisite and ownership reviews before planning; the root does not perform those checks."),
        tr("Terraform owns only the new Kafka instance in this separate state. Do not adopt an existing deployment or use the legacy wizard to deploy or clean up the same instance. Terraform state can contain sensitive values; retain it securely."),
        tr("Check the required versions and provider locks. Run terraform init and terraform validate in this directory."),
        *([tr("Filesystem WAL retains the reviewed type, count and throughput. Supply independently reviewed filesystem references in prepared_filesystem. AutoMQ Console manages the Kafka WAL file systems; this root does not prepare the external network or permissions.") ] if storage is not None else []),
        tr("Sensitive feature inputs are marked for Terraform plan redaction. This does not encrypt Terraform state or guarantee that provider diagnostics are redacted."),
        tr("Pinned AutoMQ Provider: 0.4.10. Runtime compatibility and real deployment are not verified."),
    ]) + "\n"
    if prepared is not None and mode == 'new_console' and platform == 'ec2':
        from native_operator_guide import say
        files["README.md"] = "\n\n".join([
            "# Kafka · AutoMQ 0.4.10",
            say("Start with [the deployment guide](../README.md). Wait until Console is ready. Use the bound outputs from console-init. Terraform reads the reviewed server files directly.",
                "请先阅读[部署说明](../README.md)。等 Console 就绪后，使用 console-init 的输出。Terraform 直接读取受保护的服务端文件。"),
            say("Check instance_id, instance_status and endpoints before verification. Protect plan and state. Remove Kafka before Console.",
                "核对 instance_id、instance_status 和 endpoints。请保护计划及状态，卸载时先删除 Kafka，再删除 Console。")
        ]) + "\n"
    files["manifest.json"] = _json({"schema_version": 1, "kind": "native_terraform_kafka_phase",
                                   "status": "requires_prepared_target", "provider_version": PROVIDER_VERSION,
                                   "provider_revision": PROVIDER_REVISION, "mode": mode, "platform": platform,
                                   "owned_resource": "automq_kafka_instance.kafka",
                                   "required_external_inputs": [key for key in variables if key != "ordinary" and key not in bound],
                                   "bound_review_fields": sorted(bound),
                                   "file_sha256": {name: sha256(value.encode()).hexdigest() for name, value in files.items()}})
    return files


def helm_package(request, binding=None, storage=None):
    """Native Helm release for independently prepared direct-EKS dependencies."""
    ordinary = request["ordinary"]
    # Direct EKS does not have a Schema Registry selection.
    params = OrdinaryParameters.from_dict({**ordinary, "schema_registry": False}
                                          if ordinary.get("schema_registry") is None else ordinary)
    if request["mode"] != "direct_eks" or request["platform"] != "eks":
        raise ValueError("Direct Helm module requires direct EKS mode")
    if (request["wal"] not in ("s3", "ebs", "efs", "fsx") or type(request["availability_zones"]) is not int
            or request["availability_zones"] not in (1, 3) or (request["wal"] == "ebs" and request["availability_zones"] != 1)
            or (request["wal"] != "efs" and params.efs_throughput is not None) or ordinary.get("schema_registry") is True):
        raise ValueError("Unsupported native Helm WAL placement")
    storage = _reviewed_storage(request, storage, binding)
    from model import supports_direct_helm_version
    if not supports_direct_helm_version(params.version):
        raise ValueError("Unsupported direct Helm chart version")
    target = {"release": params.name, "chart_version": params.version,
              "node_count": params.node_count, "wal": request["wal"]}
    if storage is not None:
        target["reviewed_storage"] = dict(storage)
    bound = binding or {}
    ordinary_text = _json({"ordinary": target, **bound})
    variables = {
        "ordinary": _variable("Exact reviewed release, chart version and node count."),
        "kubeconfig_path": _variable("Existing authorized kubeconfig for the reviewed EKS target.", "string"),
        "kube_context": _variable("Exact reviewed existing EKS context.", "string"),
        "namespace": _variable("Reviewed existing namespace.", "string"),
        "reviewed_values_path": _variable("Path to the original reviewed Helm values JSON.", "string"),
        "reviewed_values_sha256": _variable("SHA-256 of the original reviewed Helm values JSON.", "string"),
    }
    wal_prefix = {"s3": "s3.wal.path=0@s3://", "ebs": "s3.wal.path=0@block:///dev/wal",
                  "efs": "s3.wal.path=0@nfs:///mnt/automq-wal?iops=1000&iodepth=1&sharding=12&segmentSize=251658240",
                  "fsx": "s3.wal.path=0@nfs:///mnt/automq-wal?iops=1000&iodepth=4"}[request["wal"]]
    expressions = [
        ("filesha256(\"\u0024{path.module}/ordinary.auto.tfvars.json\") == " + json.dumps(sha256(ordinary_text.encode()).hexdigest()),
         "The ordinary input file differs from the generated handoff."),
        ("var.ordinary == jsondecode(file(\"\u0024{path.module}/ordinary.auto.tfvars.json\")).ordinary",
         "The ordinary configuration must not be overridden."),
        ("try(filesha256(var.reviewed_values_path) == var.reviewed_values_sha256, false)",
         "Restore the original reviewed Helm values."),
        ("try(jsondecode(file(var.reviewed_values_path)).global.image.tag == var.ordinary.chart_version && "
         "jsondecode(file(var.reviewed_values_path)).controller.replicas + jsondecode(file(var.reviewed_values_path)).broker.replicas == var.ordinary.node_count, false)",
         "The reviewed Helm values must match the ordinary chart version and node count."),
        ("try(strcontains(jsondecode(file(var.reviewed_values_path)).global.config, " +
         json.dumps(wal_prefix) + "), false)",
         "The reviewed Helm values must match the ordinary WAL choice."),
        ("length(trimspace(var.kubeconfig_path)) > 0 && length(trimspace(var.kube_context)) > 0 && length(trimspace(var.namespace)) > 0",
         "An explicit prepared EKS target and namespace are required."),
    ]
    if storage is not None:
        expressions.append(("try(length([for v in jsondecode(file(var.reviewed_values_path)).extraVolumes : v if v.name == \"kafka-wal\" && v.persistentVolumeClaim.claimName == var.ordinary.reviewed_storage.claim_name]) == 1 && "
                            "length([for v in jsondecode(file(var.reviewed_values_path)).extraVolumeMounts : v if v.name == \"kafka-wal\" && v.mountPath == \"/mnt/automq-wal\"]) == 1, false)",
                            "The original reviewed filesystem claim and mount must be preserved."))
    for key in ("kube_context", "namespace", "reviewed_values_sha256"):
        if key in bound:
            expressions.append(("var." + key + " == " + json.dumps(bound[key]),
                                "The prepared target must match the original wizard review."))
    root = {
        "terraform": {"required_version": ">= 1.9.0, < 2.0.0", "required_providers":
                      {"helm": {"source": "hashicorp/helm", "version": "= " + DIRECT_HELM_PROVIDER_VERSION}}},
        "variable": variables,
        "provider": {"helm": {"kubernetes": {"config_path": "${var.kubeconfig_path}",
                                             "config_context": "${var.kube_context}"}}},
        "resource": {"helm_release": {"kafka": {
            "name": "${var.ordinary.release}", "namespace": "${var.namespace}",
            "repository": "oci://automq.azurecr.io/helm", "chart": "automq-software-chart",
            "version": "${var.ordinary.chart_version}", "values": ["${sensitive(file(var.reviewed_values_path))}"],
            "create_namespace": False, "wait": True, "timeout": 900,
            "lifecycle": {"precondition": [{"condition": "${" + expr + "}", "error_message": msg}
                                           for expr, msg in expressions]},
        }}},
        "output": {"release_name": {"value": "${helm_release.kafka.name}"},
                   "release_status": {"value": "${helm_release.kafka.status}"}},
    }
    files = {"main.tf.json": _json(root), "ordinary.auto.tfvars.json": ordinary_text}
    files["README.md"] = "\n\n".join([
        "# " + tr("Native Terraform Helm phase"),
        tr("This is a native Terraform Helm release root for the Kafka phase of an independently prepared EKS environment. It is not the complete deployment."),
        tr("Supply the original reviewed Helm values file and digest, existing namespace and the explicit authorized Kubernetes context. Complete the original prerequisite and ownership reviews first; the root does not perform them."),
        tr("Terraform owns only the new Helm release. Do not adopt an existing release or mix this root with the legacy deployment and uninstall workflow. Kubernetes resources and external data remain under their original ownership."),
        tr("Check the required versions and provider locks. Run terraform init and terraform validate in this directory."),
        *([tr("Filesystem WAL requires the original reviewed persistent volume claim and mount, already prepared independently. This native Helm root does not create or manage the claim.")] if storage is not None else []),
        tr("Reviewed Helm values are marked sensitive for Terraform plan redaction. This does not encrypt Terraform state or guarantee that provider diagnostics are redacted."),
        tr("Pinned Helm Provider: 2.17.0. Runtime compatibility and real deployment are not verified."),
    ]) + "\n"
    files["manifest.json"] = _json({"schema_version": 1, "kind": "native_terraform_helm_phase",
                                   "status": "requires_prepared_target", "provider_version": DIRECT_HELM_PROVIDER_VERSION,
                                   "owned_resource": "helm_release.kafka", "mode": "direct_eks", "platform": "eks",
                                   "required_external_inputs": [key for key in ("kubeconfig_path", "kube_context", "namespace",
                                                                "reviewed_values_path", "reviewed_values_sha256") if key not in bound],
                                   "bound_review_fields": sorted(bound),
                                   "file_sha256": {name: sha256(value.encode()).hexdigest() for name, value in files.items()}})
    return files


def render_package(request, binding=None, storage=None, metadata=None, security_choices=None, feature_choices=None, prepared=None):
    if binding is not None:
        if type(binding) is not dict or any(type(value) is not str for value in binding.values()):
            raise ValueError("Invalid reviewed target")
        if request["mode"] == "direct_eks":
            if (set(binding) - {"kube_context", "namespace", "reviewed_values_sha256", "reviewed_values_path"}
                    or not {"kube_context", "namespace", "reviewed_values_sha256"} <= set(binding)
                    or not re.fullmatch(r"arn:aws(?:-cn|-us-gov)?:eks:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+", binding["kube_context"])
                    or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", binding["namespace"])
                    or not re.fullmatch(r"[a-f0-9]{64}", binding["reviewed_values_sha256"])
                    or ("reviewed_values_path" in binding and binding["reviewed_values_path"] != "../../helm/values.json"
                        and not binding["reviewed_values_path"].startswith("/"))):
                raise ValueError("Invalid reviewed Helm target")
        elif set(binding) != {"environment_id"} or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", binding["environment_id"]):
            raise ValueError("Invalid reviewed Console environment")
    if request["mode"] == "direct_eks":
        if metadata is not None or security_choices is not None:
            raise ValueError("Console metadata does not apply to direct EKS")
        return helm_package(request, binding, storage)
    return kafka_package(request, binding, storage, metadata, security_choices, feature_choices, prepared)
