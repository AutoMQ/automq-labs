"""Standalone ordinary Console configuration review, not a deployment module.

Only explicit nonsecret parameters are accepted. These references are source
evidence, not an approved executable dependency tree or release availability.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Optional


EC2_REVISION = "9a5ed7cb3d2deba57b2945d1af6a52db3c09dd4a"
EKS_REVISION = "02fc745fe944927d5e94c1a27c760c496887b170"
EC2_PATH = "byoc-examples/setup/aws/ec2/automq-console"
EKS_PATH = "byoc-examples/setup/aws/aws-automq-env/console"
IMAGE_REPOSITORY = "automq.azurecr.io/automq/automq-byoc-console"
CHART_VERSION = "8.3.28"
PATHS = (("new_console", "ec2"), ("new_console", "eks"),
         ("existing_console", "ec2"), ("existing_console", "eks"), ("direct_eks", "eks"))


def _matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value) is not None


@dataclass(frozen=True)
class ConsoleRequest:
    mode: str
    platform: str
    language: str = "en"
    release: Optional[str] = None
    name_prefix: Optional[str] = None
    instance_type: Optional[str] = None
    chart_version: Optional[str] = None

    def __post_init__(self):
        if (self.mode, self.platform) not in PATHS:
            raise ValueError("Unsupported Console deployment path")
        if self.language not in ("en", "zh-CN"):
            raise ValueError("Unsupported language")
        params = (self.release, self.name_prefix, self.instance_type, self.chart_version)
        if self.mode != "new_console" and any(p is not None for p in params):
            raise ValueError("Only a new Console accepts installation parameters")
        if self.release is not None and not _matches(self.release, r"8\.[0-9]{1,3}\.[0-9]{1,3}"):
            raise ValueError("Enter an exact AWS Console release version")
        if self.name_prefix is not None and not _matches(self.name_prefix, r"[a-z0-9][a-z0-9-]{1,22}[a-z0-9]"):
            raise ValueError("Name prefix must contain 3–24 lowercase letters, numbers, or hyphens")
        if self.instance_type is not None and not _matches(self.instance_type, r"[a-z0-9]{1,15}\.[a-z0-9]{1,15}"):
            raise ValueError("Invalid EC2 instance type")
        if self.chart_version is not None and not _matches(self.chart_version, r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}"):
            raise ValueError("Enter an exact Chart version")
        if self.platform == "ec2" and self.chart_version is not None:
            raise ValueError("Chart version applies only to EKS Console")
        # EKS example has no name_prefix or instance_type inputs. Preserve
        # supplied ordinary values but surface that mismatch in compilation.

    def as_dict(self):
        return {"mode": self.mode, "platform": self.platform, "language": self.language,
                "release": self.release, "name_prefix": self.name_prefix,
                "instance_type": self.instance_type, "chart_version": self.chart_version}

    @classmethod
    def from_dict(cls, value):
        fields = ("mode", "platform", "language", "release", "name_prefix", "instance_type", "chart_version")
        if type(value) is not dict or set(value) != set(fields):
            raise ValueError("Invalid Console request fields")
        return cls(**value)


GAPS = {
    "console_release_unknown": ("Select the exact Console release. No default was inserted.",
                                "请选择确切的 Console 版本；未代填默认版本。"),
    "console_release_availability": ("The image reference uses the requested release. Image availability and runtime compatibility are not verified.",
                                     "镜像引用包含所选版本；镜像可用性和运行兼容性尚未核实。"),
    "ec2_name_prefix_unknown": ("Enter the EC2 Console name prefix.", "请输入 EC2 Console 名称前缀。"),
    "ec2_instance_type_unknown": ("Select an EC2 Console instance type.", "请选择 EC2 Console 实例规格。"),
    "eks_name_prefix_unmapped": ("The EKS example has no name-prefix input. The requested value is retained.",
                                 "EKS 示例没有名称前缀输入项；已保留请求值。"),
    "eks_instance_type_unmapped": ("The EKS example has no Console instance-type input. The requested value is retained.",
                                   "EKS 示例没有 Console 实例规格输入项；已保留请求值。"),
    "chart_version_unknown": ("The requested Chart version is unknown. The source example pin is shown separately.",
                              "请求的 Chart 版本未知；源码示例的固定版本单独列出。"),
    "chart_version_mismatch": ("The requested Chart version differs from the source example pin. No replacement was generated.",
                               "请求的 Chart 版本与源码示例固定版本不一致；未生成替代版本。"),
    "chart_compatibility_unverified": ("Chart and Console image version compatibility still requires verification.",
                                       "Chart 与 Console 镜像版本的兼容性仍需核验。"),
    "source_only": ("The native Console dependency graph and execution compatibility are unresolved.",
                    "原生 Console 依赖图和执行兼容性仍待核验。"),
}


def _dependency(name, kind, constraint):
    return {"id": name, "kind": kind, "constraint": constraint, "local_status": "unknown"}


def compile_console(request):
    """Generate ordinary source input fragments; no new Console for reuse/direct."""
    if request.mode != "new_console":
        return {"schema_version": 1, "status": "not_applicable",
                "mode": request.mode, "platform": request.platform,
                "configuration": None, "source_reference": None, "dependencies": [], "chart": None,
                "unmapped": [], "execution_status": "not_executable"}
    ec2 = request.platform == "ec2"
    revision, path = (EC2_REVISION, EC2_PATH) if ec2 else (EKS_REVISION, EKS_PATH)
    gaps = ["source_only"]
    config = {}
    if request.release is None:
        gaps.append("console_release_unknown")
    else:
        config["console_image"] = IMAGE_REPOSITORY + ":" + request.release + "-aws"
        gaps.append("console_release_availability")
    deps = [_dependency("terraform", "cli", ">= 1.5.7, < 2.0.0" if ec2 else ">= 1.9.0"),
            _dependency(path, "source_reference", revision),
            _dependency("console_image", "image_reference", config.get("console_image", "unresolved"))]
    if ec2:
        deps.extend(_dependency(name, "provider", version) for name, version in (
            ("hashicorp/aws", ">= 5.0, < 7.0"), ("hashicorp/http", "~> 3.5"), ("hashicorp/random", "~> 3.6")))
        for field, gap in (("name_prefix", "ec2_name_prefix_unknown"),
                           ("instance_type", "ec2_instance_type_unknown")):
            value = getattr(request, field)
            if value is None:
                gaps.append(gap)
            else:
                config["name_prefix" if field == "name_prefix" else "console_instance_type"] = value
        chart = None
    else:
        deps.extend(_dependency(name, "provider", version) for name, version in (
            ("hashicorp/kubernetes", "2.38.0"), ("hashicorp/helm", "2.17.0")))
        deps.append(_dependency("automq-byoc-console-chart", "chart_source", CHART_VERSION))
        chart = {"name": "automq-byoc-console-chart", "source_example_version": CHART_VERSION,
                 "requested_version": request.chart_version,
                 "status": ("unknown" if request.chart_version is None else
                            "source_pin_matches" if request.chart_version == CHART_VERSION else "version_mismatch")}
        if request.chart_version is None:
            gaps.append("chart_version_unknown")
        elif request.chart_version != CHART_VERSION:
            gaps.append("chart_version_mismatch")
        gaps.append("chart_compatibility_unverified")
        if request.name_prefix is not None:
            gaps.append("eks_name_prefix_unmapped")
        if request.instance_type is not None:
            gaps.append("eks_instance_type_unmapped")
    return {"schema_version": 1, "status": "source_review_only", "mode": request.mode,
            "platform": request.platform, "configuration": config,
            "source_reference": {"repository": "AutoMQ/automq-labs", "revision": revision, "path": path,
                                 "status": "merged_example_not_reusable_as_is" if ec2 else "open_pr_183_not_merged"},
            "dependencies": deps, "chart": chart, "unmapped": gaps,
            "execution_status": "not_executable"}


def _json(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def render_console_review(request):
    """One deterministic review artifact for local and handoff, no host data."""
    result = compile_console(request)
    loc = int(request.language == "zh-CN")
    if request.mode == "existing_console":
        status = ("继续复用已有 Console，不生成新 Console 配置。" if loc else
                  "The existing Console is referenced; no new Console configuration is generated.")
    elif request.mode == "direct_eks":
        status = ("直接 EKS 不需要 Console，不生成 Console 配置。" if loc else
                  "Direct EKS does not require Console. No Console configuration is generated.")
    else:
        status = ("仅供评审。根据已固定源码映射所选普通参数，缺失参数不会代填。"
                  if loc else "Review only. Explicit ordinary parameters are mapped against pinned source. Missing values are not defaulted.")
    lines = [status, "",
             ("本文件不包含可执行部署或卸载配置。依赖声明仅来自源码证据，本机状态尚未核验。"
              if loc else "This package is not executable deployment or uninstall configuration. Dependency declarations are source evidence only; local readiness has not been checked."),
             "", "## 候选依赖" if loc else "## Candidate dependencies"]
    lines.extend("- " + dep["id"] + ": " + dep["constraint"] for dep in result["dependencies"])
    if not result["dependencies"]:
        lines.append("无新 Console 依赖。" if loc else "No new Console dependencies.")
    if result["unmapped"]:
        lines += ["", "## 未完成的检查" if loc else "## Remaining checks"]
        lines.extend("- " + GAPS[gap][loc] for gap in result["unmapped"])
    lines += ["", ("本机和交接执行人核对同一份 console-config.json；未来执行入口启用前须核验真实依赖。"
                  if loc else
                  "Local and handoff operators review the same console-config.json. Verify actual dependencies before a future execution entry point is enabled."), ""]
    files = {"console-request.json": _json(request.as_dict()), "console-config.json": _json(result),
             "README.md": ("# Console 配置评审\n\n" if loc else "# Console configuration review\n\n") + "\n".join(lines),
             "OPERATIONS.md": ("# Console 评审说明\n\n" if loc else "# Console review operations\n\n") + "\n".join(lines)}
    semantic = request.as_dict()
    del semantic["language"]
    files["manifest.json"] = _json({"schema_version": 1, "bundle_kind": "console-ordinary-review-preview",
                                    "intent_id": _digest(_json(semantic)), "mode": request.mode,
                                    "platform": request.platform, "language": request.language,
                                    "execution_status": "not_executable",
                                    "dependencies": result["dependencies"],
                                    "artifacts": {name: _digest(content) for name, content in sorted(files.items())}})
    return files


def verify_console_review(files):
    try:
        canonical = render_console_review(ConsoleRequest.from_dict(json.loads(files["console-request.json"])))
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid Console review bundle") from None
    if dict(files) != canonical:
        raise ValueError("Console review bundle differs from its canonical content")
    return True
