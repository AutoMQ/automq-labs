"""Read-only recognition of existing non-executable review artifacts.

Dispatches only to the existing canonical verifiers. No directory discovery,
file changes, conversion, state adoption, CLI entry or lifecycle execution.
"""
import re

from native_terraform_metadata import decode_json
from native_terraform_contract import verify_review_bundle
from native_terraform_review import verify_review_v2
from native_terraform_preflight import verify_preflight_review
from native_terraform_config import verify_configuration_review
from native_terraform_console import verify_console_review
from native_terraform_unified import verify_unified_review


FORMATS = {
    "native-terraform-blueprint-preview-v1": (1, verify_review_bundle),
    "native-terraform-blueprint-preview-v2": (2, verify_review_v2),
    "native-terraform-blueprint-preview-v3": (3, verify_preflight_review),
    "native-terraform-blueprint-preview-v4": (4, verify_configuration_review),
    "native-terraform-blueprint-preview-v5": (5, verify_unified_review),
    "console-ordinary-review-preview": (1, verify_console_review),
}
LATEST = "native-terraform-blueprint-preview-v5"
MODES = ("new_console", "existing_console", "direct_eks")
MESSAGES = {
    "no_manifest": (
        "No review manifest found. This may be an existing deployment or a different artifact. Use its original workflow; do not adopt it as a new review package.",
        "未找到评审 Manifest。这可能是已有部署或其他产物，请使用原流程，不要将其接管为新版评审包。"),
    "invalid_manifest": (
        "The review manifest is invalid. Obtain the original complete review package; do not edit its manifest to continue.",
        "评审 Manifest 无效。请取得原始完整评审包，不要修改 Manifest 后继续。"),
    "unsupported_format": (
        "This review format is not supported by this reader. Use the matching review version or obtain a fresh review export.",
        "当前读取器不支持此评审格式。请使用对应的评审版本，或重新生成评审包。"),
    "version_kind_mismatch": (
        "The schema version does not match the declared review format. Obtain the original package without changing its version.",
        "Schema 版本与声明的评审格式不匹配。请取得原始评审包，不要修改版本号。"),
    "artifact_set_mismatch": (
        "Review artifacts are missing or unexpected files are present. Obtain the complete original package without adding or removing files.",
        "评审产物缺失或包含额外文件。请取得完整原始评审包，不要增删文件。"),
    "invalid_bundle": (
        "The review package does not match its canonical content. Obtain the original package or generate a new review; do not overwrite the existing copy.",
        "评审包与规范内容不一致。请取得原始评审包或重新生成评审，不要覆盖已有副本。"),
    "verified_historical": (
        "Historical review package verified. Keep the original version for review. It cannot deploy, uninstall, resume, or adopt resources.",
        "历史评审包校验通过。请保留原版本用于评审；它不能部署、卸载、恢复或接管资源。"),
    "verified_console": (
        "Standalone Console review verified. It covers only Console configuration and is not an executable deployment package.",
        "独立 Console 评审包校验通过。它仅包含 Console 配置评审，不是可执行部署包。"),
    "verified_unified": (
        "Unified review package verified. Review its configuration and unresolved dependencies. It is not executable.",
        "统一评审包校验通过。请核对配置及尚未确定的依赖；当前产物不可执行。"),
}


def _report(status, language, kind=None, version=None, mode=None, expected_version=None):
    verified = status in ("verified_historical", "verified_console", "verified_unified")
    return {
        "status": status,
        "verified": verified,
        "bundle_kind": kind,
        "schema_version": version,
        "expected_schema_version": expected_version,
        "mode": mode,
        "language": language,
        "execution_available": False,
        "execution_status": "not_executable",
        "message": MESSAGES[status][int(language == "zh-CN")],
    }


def inspect_review_artifacts(files, language="en"):
    """Inspect an in-memory artifact map; never open a supplied path.

    All unsupported or malformed preview inputs are non-verified. Only an
    exact known kind/version pair selects a canonical verifier. Untrusted
    metadata or exception text is not included in the user-visible result.
    """
    if language not in ("en", "zh-CN"):
        raise ValueError("Unsupported language")
    if type(files) is not dict or any(type(k) is not str or type(v) is not str for k, v in files.items()):
        return _report("invalid_bundle", language)
    if "manifest.json" not in files:
        return _report("no_manifest", language)
    try:
        manifest = decode_json(files["manifest.json"])
    except (ValueError, RecursionError):
        return _report("invalid_manifest", language)
    if type(manifest) is not dict:
        return _report("invalid_manifest", language)
    kind, version = manifest.get("bundle_kind"), manifest.get("schema_version")
    if type(kind) is not str or type(version) is not int:
        return _report("invalid_manifest", language)
    if kind not in FORMATS:
        return _report("unsupported_format", language)
    expected, verifier = FORMATS[kind]
    if version != expected:
        return _report("version_kind_mismatch", language, kind,
                       version if 0 <= version <= 10000 else None, expected_version=expected)
    if manifest.get("execution_status") != "not_executable":
        return _report("invalid_manifest", language, kind, expected)
    artifacts = manifest.get("artifacts")
    if (type(artifacts) is not dict or "manifest.json" in artifacts or
            any(type(name) is not str or type(digest) is not str or
                not re.fullmatch(r"[0-9a-f]{64}", digest) for name, digest in artifacts.items())):
        return _report("invalid_manifest", language, kind, expected)
    if set(files) != set(artifacts) | {"manifest.json"}:
        return _report("artifact_set_mismatch", language, kind, expected)
    try:
        if verifier(files) is not True:
            return _report("invalid_bundle", language, kind, expected)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, OverflowError):
        return _report("invalid_bundle", language, kind, expected)
    status = "verified_unified" if kind == LATEST else (
        "verified_console" if kind == "console-ordinary-review-preview" else "verified_historical")
    # The mode is read only after exact canonical verification.
    mode = manifest.get("mode")
    return _report(status, language, kind, expected, mode if mode in MODES else None)
