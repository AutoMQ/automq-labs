"""Version 2 synthetic review artifacts for the native Terraform design.

No Terraform or legacy runtime entry point consumes this contract. Its resource
inventory and evidence are review data, not a deployable graph or approval.
"""

from dataclasses import dataclass
import json
from typing import Tuple

from native_terraform_contract import (
    AUTOMQ_PROVIDER_REVISION, MAIN_REVISION, CAPABILITY_TEXT, Intent, OWNERSHIPS, _digest, _enum, _json, _keys,
    capability_gaps, parameter_contract, stage_blueprint,
)

SCHEMA_VERSION = 2
BUNDLE_KIND = "native-terraform-blueprint-preview-v2"
CHOICE_KEYS = ("sizing", "capacity", "console_access", "console_storage", "kafka_identity_method")
DETAIL_KEYS = (
    "console_ec2", "console_helm", "console_storage", "console_security_group", "console_ssh_key",
    "console_ingress", "console_namespace", "console_service_account", "kafka_security_group", "kafka_metadata_storage_class", "workload_namespace",
    "workload_service_account", "eks_oidc_provider", "eks_pod_identity_agent", "eks_addons",
    "eks_node_capacity", "public_dns_environment", "cloud_subscription", "client_access_service",
    "client_security_material", "verification_job", "controller_owned_resources",
)
REFERENCE_ONLY = ("reference", "external", "unknown", "not_applicable")


@dataclass(frozen=True)
class Coverage:
    id: str
    legacy: str
    candidate: str
    status: str
    source: str
    issue: str
    source_revision: str = AUTOMQ_PROVIDER_REVISION

    def as_dict(self):
        return {"id": self.id, "legacy": self.legacy, "candidate": self.candidate,
                "status": self.status, "source": self.source, "issue": self.issue,
                "source_revision": self.source_revision}


# The checked-in public release source was audited at the fixed revision.
# These are source-level observations only, not runtime acceptance or permission.
PROVIDER_COVERAGE = (
    Coverage("provider_config", "Console URL and service account", "provider configuration",
             "source_mapped_unverified", "provider.go:79–208", "provider_configuration_gate"),
    Coverage("environment_target", "spec.provider/region/scope/vpc", "environment_id",
             "semantics_unverified", "provider.go:79; kafka_instance.go:640–780", "environment_identity_gate"),
    Coverage("compute", "spec.pricingMode/reservedNodeCount/nodeConfig/deployType", "compute_specs",
             "source_mapped_unverified", "resource_instance.go:130–198; kafka_instance.go:664–690", "version_compatibility_gate"),
    Coverage("network", "spec.networks.zone/zoneId/subnet", "compute_specs.networks.zone/subnets",
             "semantics_unverified", "resource_instance.go:207; kafka_instance.go:744–762", "network_identity_gate"),
    Coverage("private_dns", "spec.dnsZone", "compute_specs.dns_zone",
             "source_mapped_unverified", "resource_instance.go:198; kafka_instance.go:692–694", "route53_access_gate"),
    Coverage("public_dns", "spec.dnsZoneType + Home public DNS", "",
             "mapping_absent", "resource_instance.go:186–207; kafka_instance.go:692–694; model_kafka_instance.go:17–41",
             "public_dns_provider_gap"),
    Coverage("listener_cidrs", "features.inboundRules", "",
             "mapping_absent", "model_kafka_instance.go:100; resource_instance.go:410–595; kafka_instance.go:867–966",
             "client_cidr_provider_gap"),
    Coverage("buckets", "spec.dataBuckets", "compute_specs.data_buckets",
             "semantics_unverified", "kafka_instance.go:764–779; model_kafka_instance.go:40",
             "bucket_ownership_gate"),
    Coverage("role", "spec.instanceRole", "compute_specs.instance_role",
             "semantics_unverified", "resource_instance.go:313; kafka_instance.go:720–722", "role_identifier_gate"),
    Coverage("security_groups", "spec.securityGroups/keyPair", "compute_specs.security_groups/key_pair",
             "source_mapped_unverified", "resource_instance.go:322–341; kafka_instance.go:724–726,782–788",
             "resource_ownership_gate"),
    Coverage("k8s_placement", "spec.kubernetesClusterId/Namespace/ServiceAccount/LoadBalancerSubnets/scheduleSpec",
             "compute_specs.kubernetes_cluster_id/kubernetes_namespace/kubernetes_service_account/kubernetes_load_balancer_subnets/schedule_spec",
             "source_mapped_unverified", "resource_instance.go:273–310; kafka_instance.go:696–718",
             "kubernetes_compatibility_gate"),
    Coverage("wal", "features.walMode + spec.fileSystemForFsWal", "features.wal_mode + compute_specs.file_system_param",
             "source_mapped_unverified", "resource_instance.go:344,410; kafka_instance.go:791–831",
             "version_compatibility_gate"),
    Coverage("tls", "features.security.*", "features.security",
             "security_review_required", "resource_instance.go:472–495; kafka_instance.go:898–927",
             "tls_secret_state_gap"),
    Coverage("features", "features.instanceConfigs/metricsExporter/schemaRegistryEnabled", "features.instance_configs/metrics_exporter/schema_registry_enabled",
             "source_mapped_unverified", "resource_instance.go:419,496,587; kafka_instance.go:938–966",
             "feature_parity_gate"),
    Coverage("create_result", "signed creation receipt", "automq_kafka_instance.Create",
             "semantics_unverified", "resource_instance.go:972–1040; client.go:111; api_kafka_instance.go:18",
             "automq_create_reconciliation_gap"),
    Coverage("read_delete", "verified instance absence", "automq_kafka_instance.Read/Delete",
             "semantics_unverified", "resource_instance.go:1043–1064,1162–1201; error.go:5–8",
             "typed_absence_gate"),
    Coverage("wait_cancel", "bounded readiness observations", "provider wait and HTTP transport",
             "semantics_unverified", "util_wait.go:14–46; resource_instance.go:44–46; client.go:74,91–130,158–189",
             "provider_wait_gate"),
    Coverage("diagnostics", "safe diagnostic category", "provider error string",
             "security_review_required", "client.go:52–68,207; resource_instance.go:1002–1005",
             "provider_diagnostics_gate"),
    Coverage("import", "legacy deployment records", "ImportState",
             "not_authorized", "resource_instance.go:1204–1224", "legacy_adoption_excluded"),
    Coverage("home_account", "Console/Cloud/Service Account lifecycle", "",
             "external", "provider.go:210–229", "external_account_gate"),
)

DIRECT_COVERAGE = (
    Coverage("direct_chart", "software_plan + chart_values", "helm_release",
             "chart_source_unverified", "software_deployment.py:361–493", "direct_helm_pending", MAIN_REVISION),
    Coverage("direct_storage", "metadata class, S3/EBS/EFS/FSx WAL", "AWS/Kubernetes resource references",
             "chart_source_unverified", "software_deployment.py:1050–1116; software_flow.py:74–96,575–753",
             "resource_ownership_gate", MAIN_REVISION),
    Coverage("direct_identity", "workload namespace and service account references", "Kubernetes/identity review",
             "chart_source_unverified", "software_deployment.py:206–283,1018–1049",
             "kubernetes_compatibility_gate", MAIN_REVISION),
    Coverage("direct_access", "cluster-local or internal NLB access", "Helm/Service reference",
             "chart_source_unverified", "software_deployment.py:494–510,1136–1171; software_flow.py:319–345",
             "external_access_review", MAIN_REVISION),
    Coverage("direct_verification", "message traffic and temporary Job", "separate verification lifecycle",
             "not_migrated", "software_smoke.py:98; eks.py:49; software_deployment.py:1364",
             "verification_mutation_unmigrated", MAIN_REVISION),
)


REVIEW_TEXT = {
    **CAPABILITY_TEXT,
    "provider_configuration_gate": ("Provider configuration requires an available Console and a service account.",
                                    "配置 Provider 前须已有可访问的 Console 和服务账号。"),
    "environment_identity_gate": ("The original environment, account, Region and VPC equivalence is unverified.",
                                 "原环境、AWS 账号、Region 和 VPC 的一致性尚未核验。"),
    "version_compatibility_gate": ("The proposed version and configuration require compatibility checks.",
                                  "拟用版本及配置仍需兼容性检查。"),
    "network_identity_gate": ("Subnet and availability-zone identity mapping is unverified.",
                             "子网及可用区标识映射尚未核验。"),
    "route53_access_gate": ("A private zone does not prove Route 53 API connectivity.",
                           "存在私有托管区不代表 Route 53 API 可达。"),
    "bucket_ownership_gate": ("Bucket omission and empty-list semantics are unverified.",
                             "省略桶与传入空列表的语义尚未核验。"),
    "role_identifier_gate": ("Role identifier semantics must be verified with the pinned version.",
                            "IAM 角色标识语义需按固定版本核验。"),
    "resource_ownership_gate": ("Shared resource ownership must be confirmed before management.",
                               "纳管前须确认共享资源的归属。"),
    "kubernetes_compatibility_gate": ("The Kubernetes namespace, service account and scheduling contract must be verified.",
                                     "仍须核验 Kubernetes 命名空间、服务账号和调度契约。"),
    "feature_parity_gate": ("Feature and configuration parity has not been verified.",
                            "功能参数与配置的等价性尚未核验。"),
    "typed_absence_gate": ("An unrelated HTTP 404 cannot be used as proof of Kafka deletion.",
                          "与集群无关的 HTTP 404 不能证明 Kafka 已删除。"),
    "provider_wait_gate": ("Provider timeout and request cancellation behavior is unverified.",
                          "Provider 请求超时与取消行为尚未核验。"),
    "provider_diagnostics_gate": ("Raw provider errors are not approved for shareable diagnostics.",
                                 "未经处理的 Provider 错误不可直接用于可分享的诊断信息。"),
    "legacy_adoption_excluded": ("Existing deployment folders must stay on their original lifecycle path.",
                                 "已有部署目录必须继续使用原有生命周期管理方式。"),
    "external_account_gate": ("Home and service-account lifecycle are external prerequisites.",
                              "Home 和服务账号的生命周期属于外部前置条件。"),
    "detail_ownership_unknown": ("One or more detailed resource ownership choices are incomplete.",
                                 "部分资源的详细归属尚未确定。"),
    "review_choices_unknown": ("One or more review choices are unresolved.", "部分评审选项尚未确定。"),
    "console_access_review": ("The selected Console access requires a separate connectivity and security review.",
                              "所选 Console 访问方式需要独立核对网络连通性与安全边界。"),
    "external_access_review": ("Existing access and shared cluster settings remain externally managed.",
                               "已有访问方式及共享集群设置仍由原所有者管理。"),
    "verification_mutation_unmigrated": ("A verification Job or traffic test has a separate lifecycle and is not enabled.",
                                         "验证 Job 或消息收发测试具有独立生命周期，本蓝图不会启用。"),
}

OWNER_LABELS = {
    "reference": ("Reference only", "仅引用"),
    "proposed_managed": ("Proposed for management", "拟纳管"),
    "external": ("Externally managed", "外部管理"),
    "unknown": ("Ownership unknown", "归属未知"),
    "not_applicable": ("Not applicable", "不适用"),
}

RESOURCE_LABELS = {
    "vpc": ("VPC", "VPC"), "eks_cluster": ("EKS cluster", "EKS 集群"),
    "console": ("Console", "Console"), "kafka": ("Kafka", "Kafka"),
    "console_identity": ("Console workload identity", "Console 工作负载身份"),
    "kafka_identity": ("Kafka workload identity", "Kafka 工作负载身份"),
    "ops_bucket": ("Ops bucket", "运维桶"), "data_bucket": ("Data bucket", "数据桶"),
    "private_dns_zone": ("Private DNS zone", "私有 DNS 托管区"),
    "route53_endpoint": ("Route 53 endpoint", "Route 53 端点"),
    "wal_storage": ("Kafka WAL storage", "Kafka WAL 存储"),
    "console_ec2": ("Console EC2 instance", "Console EC2 实例"),
    "console_helm": ("Console Helm release", "Console Helm Release"),
    "console_storage": ("Console data storage", "Console 数据存储"),
    "console_security_group": ("Console security group", "Console 安全组"),
    "console_ssh_key": ("Console SSH key pair", "Console SSH 密钥对"),
    "console_ingress": ("Console ingress", "Console Ingress"),
    "console_namespace": ("Console namespace", "Console 命名空间"),
    "console_service_account": ("Console service account", "Console 服务账号"),
    "kafka_security_group": ("Kafka security group", "Kafka 安全组"),
    "kafka_metadata_storage_class": ("Kafka metadata StorageClass", "Kafka 元数据 StorageClass"),
    "workload_namespace": ("Kafka namespace", "Kafka 命名空间"),
    "workload_service_account": ("Kafka service account", "Kafka 服务账号"),
    "eks_oidc_provider": ("EKS OIDC provider", "EKS OIDC 提供商"),
    "eks_pod_identity_agent": ("EKS Pod Identity Agent", "EKS Pod Identity Agent"),
    "eks_addons": ("Shared EKS add-ons", "共享 EKS Add-on"),
    "eks_node_capacity": ("Existing EKS node capacity", "已有 EKS 节点容量"),
    "public_dns_environment": ("Home-managed public DNS", "Home 管理的公共 DNS"),
    "cloud_subscription": ("Cloud subscription", "Cloud 订阅"),
    "client_access_service": ("Kafka client Service", "Kafka 客户端 Service"),
    "client_security_material": ("Client security material", "客户端安全材料"),
    "verification_job": ("Verification Job", "验证 Job"),
    "controller_owned_resources": ("Controller-managed resources", "控制器管理的资源"),
}
MODE_LABELS = {
    "new_console": ("New Console", "新建 Console"), "existing_console": ("Existing Console", "已有 Console"),
    "direct_eks": ("Direct EKS", "直接 EKS"),
}


@dataclass(frozen=True)
class ReviewIntent:
    base: Intent
    choices: Tuple[Tuple[str, str], ...]
    details: Tuple[Tuple[str, str], ...]

    def __post_init__(self):
        if not isinstance(self.base, Intent):
            raise ValueError("Invalid base intent")
        for rows, keys, label in ((self.choices, CHOICE_KEYS, "choices"), (self.details, DETAIL_KEYS, "resource details")):
            if type(rows) is not tuple or any(type(row) is not tuple or len(row) != 2 for row in rows):
                raise ValueError("Invalid " + label)
            if tuple(key for key, _ in rows) != keys:
                raise ValueError("Invalid " + label + " keys")
        choices, details = dict(self.choices), dict(self.details)
        for value in details.values():
            _enum(value, OWNERSHIPS, "resource detail ownership")
        _enum(choices["sizing"], ("quick", "workload", "unknown"), "sizing")
        _enum(choices["capacity"], ("managed_nodegroup", "karpenter", "not_applicable", "unknown"), "capacity")
        access = ("url", "private", "public-https", "public-ssh", "public-http", "api", "unknown") if self.base.console_platform == "ec2" else (
            "url", "ingress", "local", "api", "unknown") if self.base.console_platform == "eks" else ("reference",) if self.base.mode == "existing_console" else ("not_applicable",)
        _enum(choices["console_access"], access, "console_access")
        _enum(choices["console_storage"], ("ebs", "create_efs", "existing_efs", "unknown") if self.base.mode == "new_console" else
              ("reference",) if self.base.mode == "existing_console" else ("not_applicable",), "console_storage")
        _enum(choices["kafka_identity_method"], ("pod_identity", "irsa", "unknown") if self.base.kafka_platform == "eks" else
              ("instance_profile", "unknown"), "kafka_identity_method")
        eks = self.base.kafka_platform == "eks"
        _enum(choices["capacity"], ("managed_nodegroup", "karpenter", "unknown") if eks else ("not_applicable",), "capacity")
        mode = self.base.mode
        is_new = mode == "new_console"
        ec2_console = is_new and self.base.console_platform == "ec2"
        eks_console = is_new and self.base.console_platform == "eks"
        for field, expected in (("console_ec2", "proposed_managed" if ec2_console else "not_applicable"),
                                ("console_helm", "proposed_managed" if eks_console else "not_applicable")):
            if details[field] != expected:
                raise ValueError("Invalid dedicated Console ownership")
        for field in ("console_storage", "console_security_group", "console_ssh_key", "console_ingress"):
            if not is_new and details[field] != "not_applicable":
                raise ValueError("Existing or absent Console must not have installation details")
        if not ec2_console and any(details[name] != "not_applicable" for name in ("console_security_group", "console_ssh_key")):
            raise ValueError("EC2 Console details do not apply")
        for key in ("console_namespace", "console_service_account"):
            if eks_console and details[key] == "not_applicable" or not eks_console and details[key] != "not_applicable":
                raise ValueError("Console Kubernetes ownership does not match the platform")
        if not eks_console and details["console_ingress"] != "not_applicable":
            raise ValueError("Console ingress details do not apply")
        if eks_console and choices["console_access"] == "ingress" and details["console_ingress"] not in ("proposed_managed", "unknown"):
            raise ValueError("Private Console ingress ownership is unresolved")
        if eks_console and choices["console_access"] != "ingress" and details["console_ingress"] != "not_applicable":
            raise ValueError("No private Console ingress is proposed")
        if ec2_console and any(details[key] not in ("reference", "proposed_managed", "unknown")
                               for key in ("console_security_group", "console_ssh_key")):
            raise ValueError("EC2 Console security group and key classification is required")
        if eks and details["kafka_security_group"] != "not_applicable":
            raise ValueError("EC2 Kafka security group does not apply to EKS")
        if not eks and self.base.client_access == "existing_security_group" and details["kafka_security_group"] not in ("reference", "unknown"):
            raise ValueError("Existing Kafka security group must remain a reference")
        if not eks and self.base.client_access == "managed_cidrs" and details["kafka_security_group"] not in ("external", "unknown"):
            raise ValueError("Console-owned Kafka security group must not be adopted")
        if is_new:
            storage = choices["console_storage"]
            expected = {"ebs": "proposed_managed" if ec2_console else "external",
                        "create_efs": "proposed_managed", "existing_efs": "reference", "unknown": "unknown"}[storage]
            if details["console_storage"] != expected:
                raise ValueError("Console storage ownership does not match its choice")
        for field in ("eks_oidc_provider", "eks_pod_identity_agent", "eks_addons", "eks_node_capacity"):
            if details[field] not in REFERENCE_ONLY or (not eks and details[field] != "not_applicable"):
                raise ValueError("Shared EKS prerequisites must be reference-only or externally managed")
        if not eks and any(details[field] != "not_applicable" for field in
                           ("workload_namespace", "workload_service_account", "kafka_metadata_storage_class")):
            raise ValueError("Kubernetes resources do not apply to EC2")
        if eks and any(details[field] == "not_applicable" for field in
                       ("workload_namespace", "workload_service_account")):
            raise ValueError("Kafka Kubernetes ownership classification is required")
        if mode == "direct_eks" and details["kafka_metadata_storage_class"] == "not_applicable":
            raise ValueError("Direct EKS metadata storage classification is required")
        if choices["kafka_identity_method"] == "irsa" and details["eks_oidc_provider"] == "not_applicable":
            raise ValueError("IRSA prerequisite classification is required")
        if choices["kafka_identity_method"] == "pod_identity" and details["eks_pod_identity_agent"] == "not_applicable":
            raise ValueError("Pod Identity prerequisite classification is required")
        if details["public_dns_environment"] != ("external" if self.base.dns == "public" else
                                                 "unknown" if self.base.dns == "unknown" else "not_applicable"):
            raise ValueError("Public DNS must remain external")
        if details["cloud_subscription"] != ("not_applicable" if mode == "direct_eks" else "external"):
            raise ValueError("Subscription is an external prerequisite")
        if details["controller_owned_resources"] not in ("external", "unknown"):
            raise ValueError("Controller-owned resources must not be adopted")
        if details["client_security_material"] not in REFERENCE_ONLY:
            raise ValueError("Client secret material is outside the fixture contract")
        if self.base.transport == "plaintext" and details["client_security_material"] != "not_applicable":
            raise ValueError("Client TLS material is not applicable")
        if self.base.transport in ("tls", "mixed") and details["client_security_material"] == "not_applicable":
            raise ValueError("TLS material ownership is unresolved")
        if mode != "direct_eks" and details["client_access_service"] != "not_applicable":
            raise ValueError("The direct EKS client service is not applicable")
        if mode == "direct_eks" and self.base.client_access == "cluster_local" and details["client_access_service"] != "not_applicable":
            raise ValueError("No additional load balancer is planned for cluster-local access")
        if mode == "direct_eks" and self.base.client_access == "internal_nlb" and details["client_access_service"] not in ("proposed_managed", "unknown"):
            raise ValueError("Internal NLB access requires a reviewed Service classification")

    @classmethod
    def from_fixture(cls, source):
        _keys(source, ("schema_version", "intent_v1", "choices", "resource_details"), "review intent")
        if type(source["schema_version"]) is not int or source["schema_version"] != SCHEMA_VERSION:
            raise ValueError("Unsupported review schema version")
        _keys(source["choices"], CHOICE_KEYS, "choices")
        _keys(source["resource_details"], DETAIL_KEYS, "resource details")
        return cls(Intent.from_fixture(source["intent_v1"]),
                   tuple((k, source["choices"][k]) for k in CHOICE_KEYS),
                   tuple((k, source["resource_details"][k]) for k in DETAIL_KEYS))

    def as_dict(self):
        return {"schema_version": SCHEMA_VERSION, "intent_v1": self.base.as_dict(),
                "choices": dict(self.choices), "resource_details": dict(self.details)}


def applicable_coverage(intent):
    if intent.base.mode == "direct_eks":
        return DIRECT_COVERAGE
    rows = []
    for row in PROVIDER_COVERAGE:
        if row.id == "public_dns" and intent.base.dns != "public":
            continue
        if row.id == "private_dns" and intent.base.dns != "private":
            continue
        if row.id == "listener_cidrs" and intent.base.client_access != "managed_cidrs":
            continue
        if row.id == "k8s_placement" and intent.base.kafka_platform != "eks":
            continue
        if row.id == "tls" and intent.base.transport not in ("tls", "mixed"):
            continue
        rows.append(row)
    return tuple(rows)


def review_gaps(intent):
    gaps = list(capability_gaps(intent.base))
    gaps.extend(row.issue for row in applicable_coverage(intent))
    details, choices = dict(intent.details), dict(intent.choices)
    if "unknown" in details.values():
        gaps.append("detail_ownership_unknown")
    if "unknown" in choices.values():
        gaps.append("review_choices_unknown")
    if intent.base.kafka_platform == "eks" or intent.base.mode == "existing_console":
        gaps.append("external_access_review")
    if intent.base.mode == "new_console" and choices["console_access"] in (
            "public-https", "public-ssh", "public-http", "ingress", "unknown"):
        gaps.append("console_access_review")
    gaps.append("verification_mutation_unmigrated")
    return tuple(dict.fromkeys(gaps))


def presentation(intent):
    """Read-only review screen model; not a CLI action or confirmation handler."""
    zh = intent.base.language == "zh-CN"
    loc = 1 if zh else 0
    return {
        "status": "not_executable",
        "status_text": "仅供评审，不能部署" if zh else "Review only; deployment unavailable",
        "mode": intent.base.mode, "mode_label": MODE_LABELS[intent.base.mode][loc],
        "recommended_action": "review_gaps",
        "recommendation_reason": "先核对未完成的检查；本蓝图不能执行部署。" if zh else
                                 "Review remaining checks first; this blueprint cannot deploy resources.",
        "sizing_note": ("快速估算仅供规划，不代表实际容量已经核验。" if zh else
                        "Quick sizing is a planning estimate, not verified capacity.") if dict(intent.choices)["sizing"] == "quick" else
                       ("工作负载或容量数据仍需核验。" if zh else "Workload and capacity data still require verification."),
        "actions": [
            {"id": "review_blueprint", "label": "查看规划蓝图" if zh else "Review blueprint"},
            {"id": "review_gaps", "label": "查看未完成的检查" if zh else "Review remaining checks"},
            {"id": "retain_legacy", "label": "已有部署继续使用原向导" if zh else "Keep the legacy wizard for existing deployments"},
        ],
        "ownership": [{"id": key, "name": RESOURCE_LABELS[key][loc],
                       "classification": value, "label": OWNER_LABELS[value][loc]}
                      for key, value in (*intent.base.ownership, *intent.details)],
        "gaps": [{"id": item, "label": REVIEW_TEXT[item][loc]} for item in review_gaps(intent)],
    }


def _docs(intent, screen, stages):
    zh = intent.base.language == "zh-CN"
    if zh:
        intro = ["# 原生 Terraform 评审蓝图", "", "仅供合成配置评审。此目录没有可执行的 Terraform 配置，不会创建、安装或卸载任何资源。",
                 "本机和管理员交接使用同一份蓝图。已有部署目录使用原向导，不接管旧资源。", "",
                 "## 拟议阶段"]
        ops = ["# 评审蓝图操作说明", "", "这不是部署操作手册。不要将此目录作为已有部署的状态目录。", "",
               "## 文件", "- intent.json：版本化合成配置", "- manifest.json：文件摘要、状态及能力缺口",
               "- terraform/blueprint.json：拟议阶段与字段映射，不含 HCL",
               "- review/coverage.json：固定版本源码覆盖，不代表运行时兼容",
               "- review/ownership.json：拟议资源归属", "- review/presentation.json：评审视图", "",
               "## 如何继续", "先核对 Manifest、资源归属和未完成的检查。实际部署或卸载仍使用对应原有流程；没有新的执行入口。",
               "未确认建群结果不能视为失败或资源不存在，不自动接管或销毁。不要分享真实 state、plan 或凭据。"]
    else:
        intro = ["# Native Terraform review blueprint", "", "Synthetic review only. This folder contains no executable Terraform configuration and cannot create, install, or uninstall resources.",
                 "Local and administrator handoff use the same blueprint. Existing deployment folders retain the original wizard and are not adopted.", "",
                 "## Proposed stages"]
        ops = ["# Review blueprint operations", "", "This is not a deployment runbook. Do not use this folder as the state directory of an existing deployment.", "",
               "## Files", "- intent.json: versioned synthetic configuration", "- manifest.json: artifact digests, status, and capability gaps",
               "- terraform/blueprint.json: proposed stages and field mapping, not HCL",
               "- review/coverage.json: pinned source coverage, not runtime compatibility",
               "- review/ownership.json: proposed ownership", "- review/presentation.json: review view", "",
               "## How to continue", "Review the manifest, ownership, and remaining checks. Actual deployment or uninstall retains its existing workflow; this blueprint introduces no execution entry point.",
               "An unconfirmed creation result is not proof of failure or absence. Do not automatically adopt or destroy resources. Do not share live state, plans, or credentials."]
    intro.extend("- " + stage.id + (("（依赖：" + (", ".join(stage.depends_on) or "无") + "）") if zh else
                                   (" (depends on: " + (", ".join(stage.depends_on) or "none") + ")"))
                 for stage in stages)
    intro.extend(["", "## 未完成的检查" if zh else "## Remaining checks"])
    intro.extend("- " + gap["label"] for gap in screen["gaps"])
    intro.extend(["", "查看 OPERATIONS.md 了解文件及原流程边界。" if zh else
                  "See OPERATIONS.md for file descriptions and the legacy boundary.", ""])
    return "\n".join(intro), "\n".join(ops + [""])


def render_review_v2(intent):
    stages, screen = stage_blueprint(intent.base), presentation(intent)
    semantic = intent.as_dict()
    del semantic["intent_v1"]["language"]
    readme, operations = _docs(intent, screen, stages)
    files = {
        "intent.json": _json(intent.as_dict()),
        "README.md": readme, "OPERATIONS.md": operations,
        "terraform/blueprint.json": _json({
            "schema_version": SCHEMA_VERSION, "status": "not_migrated",
            "stages": [stage.as_dict() for stage in stages],
            "parameter_contract": parameter_contract(intent.base),
            "review_semantics": dict(intent.choices),
            "destroy_order_proposal": [stage.id for stage in reversed(stages)],
        }),
        "review/coverage.json": _json({"status": "source_review_only",
                                       "provider_applicable": intent.base.mode != "direct_eks",
                                       "fields": [row.as_dict() for row in applicable_coverage(intent)]}),
        "review/ownership.json": _json({"status": "proposed_only", "resources": {
            **dict(intent.base.ownership), **{"detail." + key: value for key, value in intent.details}}}),
        "review/presentation.json": _json(screen),
    }
    files["manifest.json"] = _json({
        "schema_version": SCHEMA_VERSION, "bundle_kind": BUNDLE_KIND, "execution_status": "not_executable",
        "intent_id": _digest(_json(semantic)), "language": intent.base.language, "mode": intent.base.mode,
        "capability_gaps": list(review_gaps(intent)), "artifacts": {key: _digest(value) for key, value in sorted(files.items())},
    })
    return files


def verify_review_v2(files):
    _keys(files, ("intent.json", "README.md", "OPERATIONS.md", "terraform/blueprint.json",
                  "review/coverage.json", "review/ownership.json", "review/presentation.json", "manifest.json"), "review bundle")
    try:
        intent = ReviewIntent.from_fixture(json.loads(files["intent.json"]))
        canonical = render_review_v2(intent)
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid review bundle") from None
    if dict(files) != canonical:
        raise ValueError("Review bundle differs from its canonical content")
    return True
