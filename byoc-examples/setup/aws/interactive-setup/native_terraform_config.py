"""Deterministic ordinary parameter compiler for the native Terraform review.

Generates typed configuration fragments, not executable roots. Source examples
are immutable references; missing native capabilities remain explicit. No
identity, access, credential, network, lifecycle, or execution configuration.
"""
from dataclasses import dataclass
import json
import re

from native_terraform_contract import (EC2_KAFKA, EKS_KAFKA, DIRECT_HELM,
                                       AUTOMQ_INSTANCE, _digest, _json, _keys)
from native_terraform_review import ReviewIntent
from native_terraform_preflight import assess_preflight, render_preflight_review


@dataclass(frozen=True)
class OrdinaryParameters:
    name: str
    version: str
    node_count: int
    instance_type: str
    schema_registry: bool
    efs_throughput: int = None

    def __post_init__(self):
        # Only ordinary finite-shaped fields. Reject invalid input without
        # printing arbitrary raw values.
        if (type(self.name) is not str or
                not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{1,62}[A-Za-z0-9]", self.name)):
            raise ValueError("Invalid cluster name")
        if (type(self.version) is not str or
                not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", self.version) or
                self.version.startswith("8.")):
            raise ValueError("Select an exact data-plane release version")
        if type(self.node_count) is not int or not 3 <= self.node_count <= 100:
            raise ValueError("Reserved nodes must be an integer between 3 and 100")
        if (type(self.instance_type) is not str or
                not re.fullmatch(r"[a-z][a-z0-9]{1,14}\.[a-z0-9]{1,15}", self.instance_type)):
            raise ValueError("Invalid instance type")
        if type(self.schema_registry) is not bool:
            raise ValueError("Invalid Schema Registry choice")
        if self.efs_throughput is not None and (
                type(self.efs_throughput) is not int or not 10 <= self.efs_throughput <= 1024):
            raise ValueError("EFS throughput must be an integer between 10 and 1024")

    def as_dict(self):
        return {"name": self.name, "version": self.version, "node_count": self.node_count,
                "instance_type": self.instance_type, "schema_registry": self.schema_registry,
                "efs_throughput": self.efs_throughput}

    @classmethod
    def from_dict(cls, value):
        _keys(value, ("name", "version", "node_count", "instance_type",
                      "schema_registry", "efs_throughput"), "ordinary parameters")
        return cls(**value)


WAL_MODES = {"ebs": "EBSWAL", "s3": "S3WAL", "efs": "FSWAL", "fsx": "FSWAL"}
GAP_TEXT = {
    "ec2_example_node_count": ("The EC2 example fixes the node count at 3. The requested count is retained in the provider fragment.",
                               "EC2 示例固定使用 3 个节点；请求的节点数保留在 Provider 配置片段中。"),
    "ec2_example_fsx": ("The EC2 example supports EFS, not FSx WAL. No substitute WAL mode was generated.",
                       "EC2 示例支持 EFS，不支持 FSx WAL。未生成替代 WAL 模式。"),
    "eks_example_wal": ("The EKS example fixes WAL to S3. The requested WAL is retained without substituting S3.",
                       "EKS 示例固定使用 S3 WAL。保留请求的 WAL，不替换为 S3。"),
    "eks_example_zone_count": ("The EKS example is a three-zone evaluation. The requested placement count is retained.",
                               "EKS 示例采用三个可用区；已保留请求的可用区数量。"),
    "native_placement_unresolved": ("The number of zones is retained, but actual placement references remain unresolved.",
                                    "已保留可用区数量，实际部署位置仍待确认。"),
    "filesystem_details_unresolved": ("File system count and other required storage details remain unresolved.",
                                      "文件系统数量和其他必需的存储参数仍待确认。"),
    "direct_name_unresolved": ("The requested name needs validation against the future Helm root.",
                               "请求的名称仍需与未来 Helm 根模块核验。"),
    "direct_throughput_unresolved": ("The requested EFS throughput has no verified native Helm mapping.",
                                     "请求的 EFS 吞吐量尚无已验证的原生 Helm 映射。"),
    "eks_example_schema_registry": ("The EKS example exposes no Schema Registry input. The requested value is retained.",
                                   "EKS 示例没有 Schema Registry 输入项；已保留请求值。"),
    "efs_throughput_required": ("EFS throughput is not specified. No example default was inserted.",
                               "尚未指定 EFS 吞吐量，没有代填示例默认值。"),
    "direct_schema_registry": ("Direct EKS has no verified native Schema Registry mapping.",
                              "直接 EKS 尚无经过验证的原生 Schema Registry 映射。"),
    "direct_chart_unresolved": ("The direct EKS fragment is based on existing chart values; the native Helm root remains unresolved.",
                                "直接 EKS 配置片段依据现有 Chart Values；原生 Helm 根模块尚未确定。"),
}


def compile_ordinary(intent, params):
    """Map exact requested ordinary values; never fill omitted fields from examples."""
    base = intent.base
    if params.efs_throughput is not None and base.wal != "efs":
        raise ValueError("EFS throughput applies only to EFS WAL")
    gaps = ["native_placement_unresolved"]
    if base.wal in ("efs", "fsx"):
        gaps.append("filesystem_details_unresolved")
    if base.wal == "efs" and params.efs_throughput is None:
        gaps.append("efs_throughput_required")

    if base.mode == "direct_eks":
        # software_plan and chart_values use the data-plane release and node
        # count. No raw chart root or unverified setting is synthesized.
        native = {"software_plan": {"artifactVersion": params.version,
                                    "placement": {"nodeCount": params.node_count,
                                                  "instanceType": params.instance_type},
                                    "wal": base.wal},
                  "chart_values": {"controller": {"replicas": 3},
                                   "broker": {"replicas": params.node_count - 3}}}
        gaps.extend(("direct_chart_unresolved", "direct_schema_registry", "direct_name_unresolved"))
        if params.efs_throughput is not None:
            gaps.append("direct_throughput_unresolved")
        return {"schema_version": 1, "status": "source_review_only", "target": "helm_release",
                "ordinary_request": params.as_dict(), "requested_wal": base.wal, "requested_availability_zones": base.availability_zones,
                "native_fragment": native, "example_inputs": None,
                "example_reference": DIRECT_HELM.as_dict(), "unmapped": gaps,
                "execution_status": "not_executable"}

    compute = {"deploy_type": "IAAS" if base.kafka_platform == "ec2" else "K8S",
               "pricing_mode": "UsageBased", "reserved_node_count": params.node_count,
               "instance_types": [params.instance_type]}
    features = {"wal_mode": WAL_MODES[base.wal], "schema_registry_enabled": params.schema_registry}
    if base.wal in ("efs", "fsx"):
        compute["file_system_param"] = {"file_system_type": "EFS_PROVISIONED" if base.wal == "efs" else "ONTAP_V2"}
        if params.efs_throughput is not None:
            compute["file_system_param"]["throughput_mibps_per_file_system"] = params.efs_throughput
    native = {"name": params.name, "version": params.version, "compute_specs": compute, "features": features}

    example = {"instance_name": params.name, "automq_version": params.version}
    if base.kafka_platform == "ec2":
        ref = EC2_KAFKA
        example.update(broker_instance_type=params.instance_type,
                       availability_zone_count=base.availability_zones,
                       schema_registry_enabled=params.schema_registry)
        if params.node_count != 3:
            gaps.append("ec2_example_node_count")
        if base.wal == "fsx":
            gaps.append("ec2_example_fsx")
        else:
            example["wal_mode"] = WAL_MODES[base.wal]
        if params.efs_throughput is not None:
            example["efs_wal_throughput_mibps_per_file_system"] = params.efs_throughput
    else:
        ref = EKS_KAFKA
        example.update(instance_node_count=params.node_count, instance_type=params.instance_type)
        if base.wal != "s3":
            gaps.append("eks_example_wal")
        gaps.append("eks_example_schema_registry")
        if base.availability_zones != 3:
            gaps.append("eks_example_zone_count")
    return {"schema_version": 1, "status": "source_review_only", "target": "automq_kafka_instance",
            "ordinary_request": params.as_dict(), "requested_wal": base.wal, "requested_availability_zones": base.availability_zones, "native_fragment": native,
            "provider_reference": AUTOMQ_INSTANCE.as_dict(), "example_reference": ref.as_dict(),
            "example_inputs": example, "unmapped": gaps, "execution_status": "not_executable"}


def render_configuration_review(intent, params):
    """Version 4 review bundle, same immutable artifact for local and handoff."""
    files = render_preflight_review(intent)
    manifest = json.loads(files.pop("manifest.json"))
    compiled = compile_ordinary(intent, params)
    files["terraform/ordinary-input.json"] = _json(params.as_dict())
    files["terraform/ordinary-config.json"] = _json(compiled)
    zh = intent.base.language == "zh-CN"
    screen = json.loads(files["review/presentation.json"])
    screen["ordinary_configuration"] = {"status": "source_review_only", "parameters": params.as_dict(),
                                         "unmapped": [{"id": gap, "label": GAP_TEXT[gap][int(zh)]}
                                                      for gap in compiled["unmapped"]]}
    files["review/presentation.json"] = _json(screen)
    lines = ["", "## 普通配置映射" if zh else "## Ordinary configuration mapping",
             "",
             ("配置片段保留本次请求的版本、容量及 WAL 设置。它们不是可运行的 Terraform 根模块。"
              if zh else "Configuration fragments retain the requested version, capacity, and WAL settings. They are not runnable Terraform roots."),
             ("查看 terraform/ordinary-config.json 中的原生字段、示例输入、固定源码和未映射项。不会使用示例默认值替换用户配置。"
              if zh else "See terraform/ordinary-config.json for native fields, example inputs, pinned source references, and unmapped items. Example defaults do not replace your configuration."),
             ("本机与交接使用同一产物；先解决所有未映射项并核对先决条件。" if zh else
              "Local review and administrator handoff use the same artifact. Resolve unmapped items and check prerequisites first."),
             ""]
    lines.extend("- " + GAP_TEXT[gap][int(zh)] for gap in compiled["unmapped"])
    lines.append("")
    for name in ("README.md", "OPERATIONS.md"):
        files[name] += "\n".join(lines)
    manifest.update(schema_version=4, bundle_kind="native-terraform-blueprint-preview-v4",
                    intent_id=_digest(_json({"base_intent": manifest["intent_id"], "ordinary": params.as_dict()})),
                    ordinary_mapping_gaps=compiled["unmapped"],
                    artifacts={name: _digest(content) for name, content in sorted(files.items())})
    files["manifest.json"] = _json(manifest)
    return files


def verify_configuration_review(files):
    try:
        intent = ReviewIntent.from_fixture(json.loads(files["intent.json"]))
        params = OrdinaryParameters.from_dict(json.loads(files["terraform/ordinary-input.json"]))
        canonical = render_configuration_review(intent, params)
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid configuration review bundle") from None
    if dict(files) != canonical:
        raise ValueError("Configuration review bundle differs from its canonical content")
    return True


def assess_configuration_preflight(files, observations):
    """Bind new local observations to the canonical configuration bundle."""
    verify_configuration_review(files)
    intent = ReviewIntent.from_fixture(json.loads(files["intent.json"]))
    return assess_preflight(intent, observations)
