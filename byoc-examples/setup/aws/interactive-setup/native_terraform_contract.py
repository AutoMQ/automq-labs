"""Non-executable, synthetic review contract for a future native Terraform wizard.

This module intentionally has no production entry point, filesystem writes, provider
clients, process execution, deployable HCL, or connection to legacy wizard state.
The source references are evidence, not executable module sources.  A future
version must explicitly introduce reviewed live inputs and execution support.
"""

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Mapping, Tuple


SCHEMA_VERSION = 1
BUNDLE_KIND = "native-terraform-blueprint-preview-v1"
MAIN_REVISION = "9a5ed7cb3d2deba57b2945d1af6a52db3c09dd4a"
EKS_EXAMPLE_REVISION = "02fc745fe944927d5e94c1a27c760c496887b170"
AUTOMQ_PROVIDER_REVISION = "c991200250a5f607d9d2a7b270c9443de2a2a176"

MODES = ("new_console", "existing_console", "direct_eks")
OWNERSHIPS = ("reference", "proposed_managed", "external", "unknown", "not_applicable")
TRANSPORTS = {"plaintext": ("plaintext",), "tls": ("tls",), "mixed": ("plaintext", "tls"),
              "unknown": ()}
AUTH_METHODS = {
    "anonymous": ("anonymous",), "sasl": ("sasl",), "mtls": ("mtls",),
    "anonymous_sasl": ("anonymous", "sasl"), "anonymous_mtls": ("anonymous", "mtls"),
    "sasl_mtls": ("sasl", "mtls"), "all": ("anonymous", "sasl", "mtls"), "unknown": (),
}
DIRECT_PROTOCOLS = {("plaintext", "anonymous"): "PLAINTEXT", ("tls", "sasl"): "SASL_SSL",
                    ("tls", "mtls"): "SSL"}
RESOURCE_KEYS = (
    "vpc", "eks_cluster", "console", "kafka", "console_identity", "kafka_identity",
    "ops_bucket", "data_bucket", "private_dns_zone", "route53_endpoint", "wal_storage",
)


def _enum(value, options, field):
    if type(value) is not str or value not in options:
        raise ValueError("Unsupported value for " + field)
    return value


def _keys(value, expected, field):
    if not isinstance(value, Mapping) or set(value) != set(expected):
        # Do not include arbitrary supplied values or key names in diagnostics.
        raise ValueError("Invalid fields for " + field)


@dataclass(frozen=True)
class Intent:
    """Finite-choice fixture input. No environment IDs or raw secret fields."""

    mode: str
    console_platform: str
    kafka_platform: str
    language: str
    availability_zones: int
    wal: str
    dns: str
    transport: str
    auth: str
    client_access: str
    discovery: str
    ownership: Tuple[Tuple[str, str], ...]

    def __post_init__(self):
        _enum(self.mode, MODES, "mode")
        _enum(self.console_platform, ("ec2", "eks", "existing", "none"), "console_platform")
        _enum(self.kafka_platform, ("ec2", "eks"), "kafka_platform")
        _enum(self.language, ("en", "zh-CN"), "language")
        if type(self.availability_zones) is not int or self.availability_zones not in (1, 3):
            raise ValueError("Unsupported availability_zones")
        _enum(self.wal, ("ebs", "s3", "efs", "fsx"), "wal")
        _enum(self.dns, ("private", "public", "unknown", "not_applicable"), "dns")
        _enum(self.transport, TRANSPORTS, "transport")
        _enum(self.auth, AUTH_METHODS, "auth")
        _enum(self.client_access, ("existing_security_group", "managed_cidrs", "cluster_local",
                                   "internal_nlb", "unknown", "not_applicable"), "client_access")
        _enum(self.discovery, ("read_only_review", "manual", "unknown"), "discovery")

        if type(self.ownership) is not tuple or any(type(row) is not tuple or len(row) != 2
                                                   for row in self.ownership):
            raise ValueError("Invalid ownership records")
        if tuple(key for key, _ in self.ownership) != RESOURCE_KEYS:
            raise ValueError("Invalid ownership resource keys")
        owners = dict(self.ownership)
        for value in owners.values():
            _enum(value, OWNERSHIPS, "ownership")
        if owners["vpc"] != "reference" or owners["kafka"] != "proposed_managed":
            raise ValueError("The VPC must be referenced and Kafka must be the proposed managed workload")
        expected_eks = "reference" if self.kafka_platform == "eks" else "not_applicable"
        if owners["eks_cluster"] != expected_eks:
            raise ValueError("The existing EKS cluster must not be managed by this contract")
        if self.mode == "new_console":
            if self.console_platform != self.kafka_platform or owners["console"] != "proposed_managed":
                raise ValueError("New Console and Kafka must use the same platform")
            if owners["console_identity"] not in ("reference", "proposed_managed", "unknown"):
                raise ValueError("Invalid new Console identity ownership")
        elif self.mode == "existing_console":
            if self.console_platform != "existing" or owners["console"] != "reference":
                raise ValueError("Existing Console is reference-only")
            if owners["console_identity"] not in ("reference", "external", "unknown"):
                raise ValueError("Existing Console identity must not be managed")
        else:
            if (self.kafka_platform != "eks" or self.console_platform != "none"
                    or owners["console"] != "not_applicable" or owners["console_identity"] != "not_applicable"):
                raise ValueError("Direct EKS does not install or manage Console")
        if self.mode == "direct_eks":
            if self.dns != "not_applicable" or owners["private_dns_zone"] != "not_applicable":
                raise ValueError("Direct EKS has no Console DNS zone")
            if self.client_access not in ("cluster_local", "internal_nlb", "unknown"):
                raise ValueError("Invalid direct EKS client access")
            if self.wal == "ebs" and self.availability_zones != 1:
                raise ValueError("Direct EKS EBS WAL requires one availability zone")
            if "unknown" not in (self.transport, self.auth) and (self.transport, self.auth) not in DIRECT_PROTOCOLS:
                raise ValueError("Unsupported direct EKS client protocol")
        else:
            allowed_access = (("not_applicable", "unknown") if self.kafka_platform == "eks" else
                              ("existing_security_group", "managed_cidrs", "unknown"))
            if self.dns == "not_applicable" or self.client_access not in allowed_access:
                raise ValueError("Invalid Console-managed Kafka DNS or client access")
            if self.dns == "public" and owners["private_dns_zone"] != "not_applicable":
                raise ValueError("Public DNS is not a wizard-owned private zone")
            if self.dns == "private" and owners["private_dns_zone"] == "not_applicable":
                raise ValueError("A private DNS zone must have an explicit ownership classification")
            if self.kafka_platform == "eks" and self.wal == "fsx":
                raise ValueError("Console-managed EKS file system WAL supports EFS only")
        if self.wal in ("efs", "fsx") and self.availability_zones != 3:
            raise ValueError("File system WAL requires three availability zones")
        if self.auth != "unknown" and self.transport != "unknown":
            transports, methods = TRANSPORTS[self.transport], AUTH_METHODS[self.auth]
            if ("mtls" in methods and "tls" not in transports
                    or "anonymous" in methods and "plaintext" not in transports
                    or "plaintext" in transports and not {"anonymous", "sasl"}.intersection(methods)
                    or "tls" in transports and not {"sasl", "mtls"}.intersection(methods)):
                raise ValueError("Authentication and transport selections do not cover each other")
        for resource in ("kafka_identity", "ops_bucket", "data_bucket"):
            if owners[resource] == "not_applicable":
                raise ValueError("Missing required ownership classification: " + resource)
        if self.wal in ("efs", "fsx") and owners["wal_storage"] == "not_applicable":
            raise ValueError("Missing file system WAL ownership classification")

    @classmethod
    def from_fixture(cls, source):
        expected = ("schema_version", "mode", "console_platform", "kafka_platform", "language",
                    "availability_zones", "wal", "dns", "transport", "auth", "client_access",
                    "discovery", "ownership")
        _keys(source, expected, "intent")
        if type(source["schema_version"]) is not int or source["schema_version"] != SCHEMA_VERSION:
            raise ValueError("Unsupported intent schema version")
        _keys(source["ownership"], RESOURCE_KEYS, "ownership")
        return cls(**{key: source[key] for key in expected if key not in ("schema_version", "ownership")},
                   ownership=tuple((key, source["ownership"][key]) for key in RESOURCE_KEYS))

    def as_dict(self):
        return {
            "schema_version": SCHEMA_VERSION, "mode": self.mode, "console_platform": self.console_platform,
            "kafka_platform": self.kafka_platform, "language": self.language,
            "availability_zones": self.availability_zones, "wal": self.wal, "dns": self.dns,
            "transport": self.transport, "auth": self.auth, "client_access": self.client_access,
            "discovery": self.discovery, "ownership": dict(self.ownership),
        }


@dataclass(frozen=True)
class SourceReference:
    repository: str
    revision: str
    path: str
    status: str

    def as_dict(self):
        return {"repository": self.repository, "revision": self.revision,
                "path": self.path, "status": self.status}


EC2_CONSOLE = SourceReference("AutoMQ/automq-labs", MAIN_REVISION,
                              "byoc-examples/setup/aws/ec2/automq-console", "merged_example_not_reusable_as_is")
EC2_KAFKA = SourceReference("AutoMQ/automq-labs", MAIN_REVISION,
                            "byoc-examples/setup/aws/ec2/automq-cluster", "merged_example_not_reusable_as_is")
EKS_INFRA = SourceReference("AutoMQ/automq-labs", EKS_EXAMPLE_REVISION,
                            "byoc-examples/setup/aws/aws-automq-env/infrastructure", "open_pr_183_not_merged")
EKS_CONSOLE = SourceReference("AutoMQ/automq-labs", EKS_EXAMPLE_REVISION,
                              "byoc-examples/setup/aws/aws-automq-env/console", "open_pr_183_not_merged")
EKS_KAFKA = SourceReference("AutoMQ/automq-labs", EKS_EXAMPLE_REVISION,
                            "byoc-examples/setup/aws/aws-automq-env/automq-example/instance", "open_pr_183_not_merged")
DIRECT_HELM = SourceReference("AutoMQ/automq-labs", MAIN_REVISION,
                              "byoc-examples/setup/aws/interactive-setup/software_deployment.py",
                              "legacy_chart_values_contract_not_native")
AUTOMQ_INSTANCE = SourceReference("AutoMQ/terraform-provider-automq", AUTOMQ_PROVIDER_REVISION,
                                  "internal/provider/resource_instance.go", "release_contract_unverified")


@dataclass(frozen=True)
class Stage:
    id: str
    depends_on: Tuple[str, ...]
    proposed_resources: Tuple[str, ...]
    provider_candidates: Tuple[str, ...]
    evidence_refs: Tuple[SourceReference, ...]

    def as_dict(self):
        return {
            "id": self.id, "depends_on": list(self.depends_on),
            "proposed_resources": list(self.proposed_resources),
            "provider_candidates": list(self.provider_candidates),
            "evidence_refs": [ref.as_dict() for ref in self.evidence_refs],
            "status": "not_migrated",
        }


def stage_blueprint(intent):
    """Abstract ownership and dependency graph; no Terraform source or commands."""
    owners = dict(intent.ownership)
    foundation = tuple(resource for resource in RESOURCE_KEYS
                       if resource not in ("kafka", "console") and owners[resource] == "proposed_managed")
    refs = (EKS_INFRA,) if intent.kafka_platform == "eks" else (EC2_CONSOLE,)
    stages = [Stage("foundation", (), foundation, ("hashicorp/aws",), refs)]
    dependency = "foundation"
    if intent.mode == "new_console":
        is_eks = intent.console_platform == "eks"
        stages.append(Stage("console", (dependency,), ("console",),
                            ("hashicorp/kubernetes", "hashicorp/helm") if is_eks else ("hashicorp/aws",),
                            (EKS_CONSOLE,) if is_eks else (EC2_CONSOLE,)))
        dependency = "console"
    if intent.mode == "direct_eks":
        stages.append(Stage("kafka", (dependency,), ("kafka",),
                            ("hashicorp/kubernetes", "hashicorp/helm"), (DIRECT_HELM,)))
    else:
        stages.append(Stage("kafka", (dependency,), ("kafka",), ("AutoMQ/automq@0.4.10",),
                            (EC2_KAFKA if intent.kafka_platform == "ec2" else EKS_KAFKA, AUTOMQ_INSTANCE)))
    return tuple(stages)


# IDs are stable; descriptions are deliberately presentation-only and contain no
# free-form user input. Every item is an unresolved capability, never a success claim.
CAPABILITY_TEXT = {
    "native_execution_not_implemented": ("Native execution has not been implemented.", "原生部署执行尚未实现。"),
    "provider_versions_unverified": ("Provider and module version compatibility is not verified.", "Provider 与模块版本兼容性尚未验证。"),
    "state_policy_pending": ("State ownership, storage and secret handling require approval.", "状态归属、存储和秘密处理尚需批准。"),
    "ownership_unknown": ("Resource ownership is incomplete.", "资源归属尚未收齐。"),
    "manual_or_unknown_discovery": ("Manual or unknown discovery is not deployment verification.", "手动或未知的发现状态不等于部署验证。"),
    "console_bootstrap_pending": ("The dedicated EC2 Console bootstrap contract is not verified.", "专用 EC2 Console 启动契约尚未验证。"),
    "console_helm_pending": ("The new EKS Console chart and storage contract is not verified.", "新建 EKS Console Chart 与存储契约尚未验证。"),
    "existing_console_reference": ("Existing Console is a reference; its identity and compatibility must be verified.", "已有 Console 仅为引用，仍须核对身份及兼容性。"),
    "automq_create_reconciliation_gap": ("An unconfirmed Kafka creation response requires a safe reconciliation contract.", "Kafka 建群响应未确认时需要可靠的对账契约。"),
    "public_dns_provider_gap": ("Home-managed public DNS does not have a verified native mapping.", "Home 管理的公共 DNS 尚无已验证的原生映射。"),
    "client_cidr_provider_gap": ("Managed listener CIDRs lack a verified provider mapping.", "由系统管理的监听器 CIDR 缺少已验证的 Provider 映射。"),
    "tls_secret_state_gap": ("TLS secret delivery and state handling are not verified.", "TLS 秘密交付和状态存储尚未验证。"),
    "unknown_feature_selection": ("One or more feature choices have not been resolved.", "一项或多项功能选择尚未确定。"),
    "direct_helm_pending": ("Direct EKS native Helm lifecycle is not verified.", "直接 EKS 的原生 Helm 生命周期尚未验证。"),
    "route53_access_pending": ("Route 53 API reachability from the selected workloads must be verified.", "仍须核验所选工作负载到 Route 53 API 的可达性。"),
    "shared_endpoint_review": ("A proposed endpoint requires explicit shared-network ownership review.", "拟创建端点需要明确审查共享网络的资源归属。"),
    "identity_review_pending": ("Proposed workload identity ownership requires explicit review.", "拟纳管的工作负载身份需明确审查。"),
}


def capability_gaps(intent):
    owners = dict(intent.ownership)
    gaps = ["native_execution_not_implemented", "provider_versions_unverified", "state_policy_pending"]
    if "unknown" in owners.values():
        gaps.append("ownership_unknown")
    if intent.discovery != "read_only_review":
        gaps.append("manual_or_unknown_discovery")
    if intent.mode == "new_console":
        gaps.append("console_bootstrap_pending" if intent.console_platform == "ec2" else "console_helm_pending")
    elif intent.mode == "existing_console":
        gaps.append("existing_console_reference")
    if intent.mode == "direct_eks":
        gaps.append("direct_helm_pending")
    else:
        gaps.append("automq_create_reconciliation_gap")
        if intent.dns == "public":
            gaps.append("public_dns_provider_gap")
        if intent.client_access == "managed_cidrs":
            gaps.append("client_cidr_provider_gap")
        if intent.dns in ("private", "public"):
            gaps.append("route53_access_pending")
    if intent.transport in ("tls", "mixed"):
        gaps.append("tls_secret_state_gap")
    if "unknown" in (intent.dns, intent.transport, intent.auth, intent.client_access):
        gaps.append("unknown_feature_selection")
    if owners["route53_endpoint"] == "proposed_managed":
        gaps.append("shared_endpoint_review")
    if "proposed_managed" in (owners["console_identity"], owners["kafka_identity"]):
        gaps.append("identity_review_pending")
    return tuple(gaps)


def parameter_contract(intent):
    """Map finite fixture choices to reviewed field names, without executable values.

    Required IDs, resource addresses, sizes, and secrets remain unresolved. This
    is not an HCL generator or API request; unsupported fields are not invented.
    """
    if intent.mode == "direct_eks":
        protocol = DIRECT_PROTOCOLS.get((intent.transport, intent.auth))
        return {
            "target": "helm_release",
            "known_semantics": {
                "software_plan.wal": intent.wal,
                "software_plan.access": {"cluster_local": "cluster", "internal_nlb": "nlb"}.get(intent.client_access),
                "chart_values.listeners.client.protocol": protocol,
                "placement.availability_zone_count": intent.availability_zones,
            },
            "unresolved_fields": [
                "release", "namespace", "artifactVersion", "dataBucket", "opsBucket", "metadataClass",
                "placement.subnets", "placement.nodeCount", "placement.instanceType", "serviceAccount",
                "identity", "role", "chart_values.global.config", "client_security",
            ],
        }
    return {
        "target": "automq_kafka_instance",
        "known_semantics": {
            "compute_specs.deploy_type": "IAAS" if intent.kafka_platform == "ec2" else "K8S",
            "compute_specs.pricing_mode": "UsageBased",
            "features.wal_mode": {"ebs": "EBSWAL", "s3": "S3WAL", "efs": "FSWAL", "fsx": "FSWAL"}[intent.wal],
            "compute_specs.file_system_param.file_system_type": {"efs": "EFS_PROVISIONED", "fsx": "ONTAP_V2"}.get(intent.wal),
            "features.security.authentication_methods": list(AUTH_METHODS[intent.auth]) or None,
            "features.security.transit_encryption_modes": list(TRANSPORTS[intent.transport]) or None,
            "placement.availability_zone_count": intent.availability_zones,
        },
        "unresolved_fields": [
            "environment_id", "name", "version", "compute_specs.networks", "compute_specs.reserved_node_count",
            "compute_specs.instance_types", "compute_specs.instance_role", "compute_specs.data_buckets",
            "compute_specs.dns_zone", "features.security.material", "features.metrics_exporter",
            "features.instance_configs", "features.schema_registry_enabled", "tags",
        ] + (["compute_specs.kubernetes_cluster_id", "compute_specs.kubernetes_namespace",
              "compute_specs.kubernetes_service_account", "compute_specs.kubernetes_load_balancer_subnets",
              "compute_specs.schedule_spec"] if intent.kafka_platform == "eks" else []),
        "unsupported_fields": (["spec.dnsZoneType"] if intent.dns == "public" else [])
                              + (["features.inboundRules"] if intent.client_access == "managed_cidrs" else []),
    }


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _readme(intent, stages, gaps):
    zh = intent.language == "zh-CN"
    lines = (["# 原生 Terraform 规划蓝图（仅合成评审）", "",
              "本包不可执行，不包含真实部署配置、凭据或 Terraform state。现有部署仍使用原向导入口。",
              "本机与交接使用同一份蓝图；没有创建、安装、卸载命令。", "", "## 拟议阶段"]
             if zh else ["# Native Terraform blueprint (synthetic review only)", "",
                         "This package is not executable. It contains no live deployment configuration, credentials, or Terraform state. Existing deployments retain the legacy wizard entry point.",
                         "Local and handoff review use the same blueprint; no install or uninstall commands are provided.", "", "## Proposed stages"])
    for stage in stages:
        deps = ", ".join(stage.depends_on) or ("无" if zh else "none")
        lines.append("- " + stage.id + ("（依赖：" if zh else " (depends on: ") + deps + ("）" if zh else ")"))
    lines.extend(["", "## 未完成的能力门槛" if zh else "## Open capability gates"])
    lines.extend("- " + CAPABILITY_TEXT[gap][1 if zh else 0] for gap in gaps)
    lines.extend(["", "计划中的资源归属见 manifest.json；已有资源不会因此被纳管。" if zh else
                  "See manifest.json for proposed ownership. Existing resources are not adopted by this blueprint.", ""])
    return "\n".join(lines)


def render_review_bundle(intent):
    """Return deterministic in-memory draft artifacts; never write or run anything."""
    stages = stage_blueprint(intent)
    gaps = capability_gaps(intent)
    semantic = intent.as_dict()
    semantic.pop("language")
    intent_id = _digest(_json(semantic))
    blueprint = {"schema_version": SCHEMA_VERSION, "status": "not_migrated",
                 "stages": [stage.as_dict() for stage in stages],
                 "parameter_contract": parameter_contract(intent),
                 "destroy_order_proposal": [stage.id for stage in reversed(stages)]}
    files = {
        "intent.json": _json(intent.as_dict()),
        "terraform/blueprint.json": _json(blueprint),
        "README.md": _readme(intent, stages, gaps),
    }
    manifest = {
        "schema_version": SCHEMA_VERSION, "bundle_kind": BUNDLE_KIND,
        "intent_id": intent_id, "language": intent.language, "mode": intent.mode,
        "execution_status": "not_executable",
        "provider_release_evidence": {"AutoMQ/automq": {"candidate_version": "0.4.10",
                                                       "source_revision": AUTOMQ_PROVIDER_REVISION,
                                                       "status": "unverified"}},
        "capability_gaps": list(gaps), "resource_ownership": dict(intent.ownership),
        "artifacts": {name: _digest(content) for name, content in sorted(files.items())},
    }
    files["manifest.json"] = _json(manifest)
    return files


def verify_review_bundle(files):
    """Check shape, immutable content and that no executable artifact was added."""
    expected = {"intent.json", "terraform/blueprint.json", "README.md", "manifest.json"}
    _keys(files, expected, "review bundle")
    try:
        intent = Intent.from_fixture(json.loads(files["intent.json"]))
        expected_files = render_review_bundle(intent)
    except (TypeError, ValueError, KeyError):
        raise ValueError("Invalid review bundle") from None
    if dict(files) != expected_files:
        raise ValueError("Review bundle differs from its canonical content")
    return True
