"""Source-backed ordinary workload sizing addendum for a review package.

This adapter takes explicit synthetic sizing evidence. It never discovers
instance types, recommends capacity, writes a Helm root or executes anything.
"""
import json
import math
from copy import deepcopy

from native_terraform_unified import verify_unified_review
from native_terraform_contract import MAIN_REVISION


SOURCE = {"repository": "AutoMQ/automq-labs", "revision": MAIN_REVISION,
          "path": "byoc-examples/setup/aws/interactive-setup/software_deployment.py",
          "symbols": ["sizing_values", "chart_values"], "status": "source_review_only"}
FIELDS = ("type", "cpu", "memoryGiB", "bandwidthMiBps")
MESSAGES = {
    "unknown": ("Instance specification evidence is incomplete. Supply explicit CPU, memory and baseline bandwidth; no sizing defaults were inserted.",
                "机型规格证据不完整。请提供明确的 CPU、内存和网络基线带宽；未代填容量默认值。"),
    "invalid": ("Instance specification evidence is invalid. Review the ordinary numeric values before deriving settings.",
                "机型规格证据无效。请先核对普通数值，再推导配置。"),
    "instance_mismatch": ("The supplied specification does not match the requested instance type. No derived configuration was generated.",
                          "所提供的规格与请求机型不匹配，未生成推导配置。"),
    "source_mapped": ("Direct EKS sizing fields match the existing source formula for the supplied synthetic specification. Actual capacity and runtime compatibility are not verified.",
                      "直接 EKS 容量字段依据现有源码公式及合成规格推导；实际容量和运行兼容性尚未核验。"),
    "provider_mapping_unresolved": ("Console-managed deployments use the reviewed provider node count and instance type. No verified provider mapping for these per-Pod settings is available.",
                                    "Console 管理模式使用已评审的 Provider 节点数和机型；尚无已验证的逐 Pod 容量参数映射。"),
}


def _numeric(value, minimum, maximum):
    return type(value) in (int, float) and minimum <= value <= maximum and math.isfinite(value)


def _validate_spec(spec, instance_type):
    if spec is None:
        return "unknown", list(FIELDS), None
    if type(spec) is not dict or any(key not in FIELDS for key in spec):
        return "invalid", [], None
    missing = [key for key in FIELDS if spec.get(key) is None]
    if missing:
        return "unknown", missing, None
    if type(spec["type"]) is not str:
        return "invalid", [], None
    if spec["type"] != instance_type:
        return "instance_mismatch", [], None
    # Finite explicit synthetic bounds prevent invalid arithmetic, not a
    # capacity or supported-instance-type assertion.
    if (type(spec["cpu"]) is not int or not 1 <= spec["cpu"] <= 1024
            or not _numeric(spec["memoryGiB"], 1, 65536)
            or not _numeric(spec["bandwidthMiBps"], 0.001, 1000000)):
        return "invalid", [], None
    return "source_mapped", [], {key: spec[key] for key in FIELDS}


def _direct_sizing(spec):
    # Ordinary source parity only. The frozen production source is not
    # imported by this adapter; parity is checked by offline tests.
    limit = int(spec["memoryGiB"] * 0.8 * 1024)
    request = min(limit, int(spec["memoryGiB"] * 0.7 * 1024))
    heap = int(limit * 0.40)
    direct = int(limit * 0.40)
    resources = {"requests": {"cpu": f'{int(spec["cpu"] * 750)}m', "memory": f"{request}Mi"},
                 "limits": {"cpu": str(spec["cpu"]), "memory": f"{limit}Mi"}}
    env = [{"name": "KAFKA_HEAP_OPTS",
            "value": f"-Xms{heap}m -Xmx{heap}m -XX:MaxDirectMemorySize={direct}m"}]
    tuning = {
        "s3.wal.cache.size": direct * 1024 * 1024 // 4,
        "s3.block.cache.size": direct * 1024 * 1024 // 8,
        "s3.wal.upload.threshold": min(512, direct // 8) * 1024 * 1024,
        "s3.network.baseline.bandwidth": int(spec["bandwidthMiBps"] * 1024 * 1024),
    }
    return {"controller": {"resources": resources, "env": env},
            "broker": {"resources": deepcopy(resources), "env": deepcopy(env)},
            "instance_config_fragment": tuning}


def review_workload_sizing(files, spec=None, language="en"):
    """Bind an addendum to a verified immutable v5 preview.

    Unknown or mismatched specification never produces derived fields. The
    addendum is separate from the package and has no execution semantics.
    """
    if language not in ("en", "zh-CN"):
        raise ValueError("Unsupported language")
    verify_unified_review(files)
    manifest = json.loads(files["manifest.json"])
    params = json.loads(files["terraform/ordinary-input.json"])
    mode = manifest["mode"]
    status, missing, normalized = _validate_spec(spec, params["instance_type"])
    fragment = None
    if status == "source_mapped":
        if mode == "direct_eks":
            fragment = _direct_sizing(normalized)
        else:
            status = "provider_mapping_unresolved"
    return {
        "schema_version": 1, "kind": "ordinary-workload-sizing-review",
        "intent_id": manifest["intent_id"], "mode": mode,
        "language": language, "status": status, "message": MESSAGES[status][int(language == "zh-CN")],
        "requested": {"instance_type": params["instance_type"], "node_count": params["node_count"]},
        "missing_evidence": missing, "synthetic_specification": normalized,
        "chart_sizing_fragment": fragment,
        "source_reference": deepcopy(SOURCE), "runtime_compatibility": "unverified",
        "execution_available": False, "execution_status": "not_executable",
    }
