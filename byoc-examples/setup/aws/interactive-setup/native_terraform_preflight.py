"""Pure, non-executable dependency preflight for a future Terraform bundle.

An approved future caller may supply normalized local inventory/version metadata.
No command runner, installer, filesystem reader, or production entry point exists
here. A passing metadata assessment never authorizes Terraform execution.
"""
from dataclasses import dataclass
import json
import re
from typing import Mapping, Optional

from native_terraform_contract import _digest, _json, stage_blueprint
from native_terraform_review import ReviewIntent, render_review_v2


# Proposed common CLI constraint based on the pinned EKS infrastructure example.
# These are review constraints, not an approved production compatibility matrix.
CLI_RANGE = ("1.9.0", "2.0.0")
PROVIDER_RANGES = {
    "hashicorp/aws": ("5.0.0", "7.0.0"),
}
PROVIDER_PINS = {
    "automq/automq": "0.4.10",
    "hashicorp/kubernetes": "2.38.0",
    "hashicorp/helm": "2.17.0",
}


@dataclass(frozen=True)
class Requirement:
    id: str
    kind: str
    pin: str = ""
    minimum: str = ""
    maximum: str = ""

    def constraint(self):
        return self.pin or (">= " + self.minimum + ", < " + self.maximum)

    def as_dict(self):
        return {"id": self.id, "kind": self.kind, "constraint": self.constraint()}


def requirements(intent):
    """Derive applicable candidates, not a released native dependency graph."""
    rows = [Requirement("terraform", "cli", minimum=CLI_RANGE[0], maximum=CLI_RANGE[1])]
    seen = set()
    for stage in stage_blueprint(intent.base):
        for provider in stage.provider_candidates:
            name = provider.split("@")[0].lower()
            if name in seen:
                continue
            seen.add(name)
            if name == "hashicorp/aws" and intent.base.kafka_platform == "eks":
                rows.append(Requirement(name, "provider", pin="6.13.0"))
            elif name in PROVIDER_PINS:
                rows.append(Requirement(name, "provider", pin=PROVIDER_PINS[name]))
            else:
                low, high = PROVIDER_RANGES[name]
                rows.append(Requirement(name, "provider", minimum=low, maximum=high))
        for ref in stage.evidence_refs:
            # The provider source is not a Terraform module.
            if ref.repository != "AutoMQ/automq-labs":
                continue
            name = ref.path
            if name not in seen:
                seen.add(name)
                rows.append(Requirement(name, "module_reference", pin=ref.revision))
    return tuple(rows)


@dataclass(frozen=True)
class LocalObservation:
    """Normalized evidence only. None means not checked/unknown.

    present is executable availability for CLI, local inventory for other
    dependencies; version must come from a controlled query or verified metadata,
    not a file name. Cache and lock are provider metadata only. A module's
    revision is the observed source revision, not the name of its directory.
    """
    present: Optional[bool] = None
    version: Optional[str] = None
    initialized: Optional[bool] = None
    cached: Optional[bool] = None
    lock_version: Optional[str] = None


def _release(value):
    if not isinstance(value, str) or not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value):
        return None
    # Bound conversion; reject untrusted oversized metadata.
    if len(value) > 32:
        return None
    return tuple(int(part) for part in value.split("."))


def _version_status(req, version):
    if req.kind == "module_reference":
        if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{40}", version):
            return "unknown"
        return "ready" if version == req.pin else "version_mismatch"
    parsed = _release(version)
    if parsed is None:
        return "unknown"
    valid = (parsed == _release(req.pin) if req.pin else
             _release(req.minimum) <= parsed < _release(req.maximum))
    return "ready" if valid else "version_mismatch"


def dependency_status(req, observation):
    if not isinstance(observation, LocalObservation):
        return "unknown"
    if observation.present is False:
        return "not_installed" if req.kind == "cli" else "dependency_unprepared"
    if observation.present is not True:
        return "unknown"
    version = _version_status(req, observation.version)
    if version == "version_mismatch":
        return version
    if req.kind == "cli":
        return version
    if observation.initialized is False:
        return "dependency_unprepared"
    if req.kind == "provider":
        if observation.cached is False or observation.lock_version == "":
            return "dependency_unprepared"
        locked = _version_status(req, observation.lock_version)
        if locked == "version_mismatch":
            return locked
        if (locked == "ready" and version == "ready"
                and observation.lock_version != observation.version):
            return "version_mismatch"
        if observation.cached is not True or locked != "ready":
            return "unknown"
    if observation.initialized is not True:
        return "unknown"
    return version


STATUS = {
    "not_installed": ("Terraform CLI is not installed or executable. Install a compatible release before asking the wizard to execute.",
                      "Terraform CLI 未安装或不可执行。请先准备符合版本要求的 CLI，再请求向导代执行。"),
    "version_mismatch": ("The local version differs from the declared constraint. Prepare the required version and check again.",
                         "本地版本与声明的要求不符。请准备所需版本后重新检查。"),
    "dependency_unprepared": ("A required dependency or initialization, cache, or lock record is missing. Prepare the declared dependencies before continuing.",
                              "必需依赖或初始化、缓存、锁定记录尚未准备好。请先准备已声明的依赖，再继续。"),
    "unknown": ("Not checked or metadata is inconclusive. Check the local version and dependency inventory before continuing.",
                "尚未检查或本地元数据不足以确认。请核对本地版本和依赖清单后再继续。"),
    "ready": ("Local metadata matches the declared candidate. Execution compatibility is not verified.",
              "本地元数据符合候选声明，但尚未验证实际执行兼容性。"),
}


def assess_preflight(intent, observations: Mapping[str, LocalObservation]):
    """Evaluate supplied evidence; no access to any machine or Terraform state."""
    loc = int(intent.base.language == "zh-CN")
    rows = []
    for req in requirements(intent):
        status = dependency_status(req, observations.get(req.id))
        rows.append({**req.as_dict(), "status": status, "message": STATUS[status][loc]})
    ready = all(row["status"] == "ready" for row in rows)
    unchecked = all(row["status"] == "unknown" for row in rows)
    return {"status": "ready" if ready else "unknown" if unchecked else "not_ready",
            "local_metadata_ready": ready,
            "native_dependency_graph": "unresolved",
            "execution_available": False,
            "execution_status": "not_executable",
            "execution_message": ("当前仅为评审蓝图。本地预检通过也不能执行部署。" if loc else
                                  "Review blueprint only. Passing local checks does not enable deployment."),
            "checks": rows}


def render_preflight_review(intent):
    """Version 3 preview wraps unchanged v2 intent and review semantics.

    Local host observations are deliberately excluded from immutable handoff files.
    """
    files = render_review_v2(intent)
    manifest = json.loads(files.pop("manifest.json"))
    rows = requirements(intent)
    declaration = {"schema_version": 1, "status": "source_review_only",
                   "mode": intent.base.mode, "platform": intent.base.kafka_platform,
                   "runtime_compatibility": "unverified",
                   "native_dependency_graph": "unresolved",
                   "requirements": [row.as_dict() for row in rows]}
    files["terraform/prerequisites.json"] = _json(declaration)
    files["review/preflight.json"] = _json(assess_preflight(intent, {}))
    zh = intent.base.language == "zh-CN"
    lines = ["", "## Terraform 运行先决条件（候选声明）" if zh else "## Terraform prerequisites (candidate declaration)",
             "",
             ("本机代执行前必须核对 CLI 版本、适用模块、Provider 版本、初始化状态以及 Provider 缓存和锁定记录。"
              if zh else
              "Before local execution becomes available, check the CLI version, applicable modules, provider versions, initialization, and provider cache and lock records."),
             ("交接执行人须在自己的机器上重新检查。缺少依赖时请先准备，版本不符时请使用声明的版本；未知状态不能视为通过。"
              if zh else
              "The handoff operator must check their own machine. Prepare missing dependencies, use matching versions, and resolve unknown results before proceeding."),
             ("以下是源码评审候选，不是已发布的兼容性矩阵。文件存在不表示已经验证运行，当前蓝图仍不可执行。"
              if zh else
              "These are source-review candidates, not a released compatibility matrix. File presence does not verify execution; this blueprint remains non-executable."),
             ""]
    lines += ["- " + row.id + ": " + row.constraint() for row in rows]
    lines += ["", ("详细声明见 terraform/prerequisites.json。本地预检尚未执行，review/preflight.json 为初始未知状态。"
                   if zh else "See terraform/prerequisites.json. Local checks have not run; review/preflight.json contains the initial unknown state."), ""]
    for name in ("README.md", "OPERATIONS.md"):
        files[name] += "\n".join(lines)
    manifest.update(schema_version=3, bundle_kind="native-terraform-blueprint-preview-v3",
                    prerequisites=declaration,
                    artifacts={name: _digest(content) for name, content in sorted(files.items())})
    files["manifest.json"] = _json(manifest)
    return files


def verify_preflight_review(files):
    try:
        canonical = render_preflight_review(ReviewIntent.from_fixture(json.loads(files["intent.json"])))
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid preflight review bundle") from None
    if dict(files) != canonical:
        raise ValueError("Preflight review bundle differs from its canonical content")
    return True


def assess_bundle_preflight(files, observations):
    """Check the immutable manifest before evaluating fresh machine-local evidence."""
    verify_preflight_review(files)
    intent = ReviewIntent.from_fixture(json.loads(files["intent.json"]))
    return assess_preflight(intent, observations)
