"""Read-only unified preview result and bilingual text presentation.

The input bundle must pass the existing compatibility verifier. No CLI, host
collector, artifact rewrite, confirmation, deployment, or resume action exists.
"""
import json

from native_terraform_compatibility import inspect_review_artifacts
from native_terraform_unified import assess_unified_preflight
from native_terraform_review import MODE_LABELS, REVIEW_TEXT
from native_terraform_config import GAP_TEXT
from native_terraform_console import GAPS as CONSOLE_GAPS


STATUS_LABELS = {
    "ready": ("Metadata matches", "元数据匹配"),
    "not_installed": ("Not installed", "未安装"),
    "dependency_unprepared": ("Dependency not prepared", "依赖未准备"),
    "version_mismatch": ("Version mismatch", "版本不匹配"),
    "metadata_invalid": ("Invalid metadata", "元数据无效"),
    "unknown": ("Not checked or unknown", "尚未检查或未知"),
    "conflict": ("Conflicting declarations", "声明冲突"),
    "unresolved": ("Constraint unresolved", "约束未确定"),
    "artifact_unverified": ("Artifact not verified", "制品未核验"),
}
NEXT_STEPS = {
    "ready": ("Retain this evidence for review; matching metadata does not verify execution.",
              "保留本次证据供评审；元数据匹配不代表实际执行已验证。"),
    "not_installed": ("Prepare a compatible Terraform CLI before a future execution path can be reviewed.",
                      "请先准备兼容的 Terraform CLI，再评审未来执行路径。"),
    "dependency_unprepared": ("Prepare the declared dependency, initialization, cache or lock record, then review again.",
                              "请准备相应依赖、初始化、缓存或锁定记录，然后重新评审。"),
    "version_mismatch": ("Compare the observed and declared versions. Resolve the mismatch before continuing.",
                         "请核对观测版本和声明版本，解决不匹配后再继续。"),
    "metadata_invalid": ("Check the supplied version or dependency metadata and provide a valid record.",
                         "请核对提供的版本或依赖元数据，并提供有效记录。"),
    "unknown": ("Obtain explicit local evidence before treating this dependency as prepared.",
                "请先取得明确的本地证据，不要将未知状态视为依赖已准备。"),
    "conflict": ("Review the component-specific declarations. Do not substitute one version automatically.",
                 "请核对各组件的版本声明，不要自动替换其中一个版本。"),
    "unresolved": ("Resolve the missing candidate constraint before assessing this dependency.",
                   "请先确定缺失的候选约束，再评估此依赖。"),
    "artifact_unverified": ("Verify the specified image or Chart separately; this review has not checked its availability.",
                            "请单独核验指定镜像或 Chart；此次评审尚未检查其可用性。"),
}
ACTIONS = {
    "retain_original": ("Retain the original artifact", "保留原始产物",
                        "Use the original review format or workflow; do not automatically upgrade or adopt resources.",
                        "请使用原有评审格式或流程，不自动升级或接管资源。"),
    "correct_bundle": ("Obtain a valid review package", "取得有效评审包",
                       "Use the complete original package or generate a fresh review; do not edit the manifest to pass verification.",
                       "请使用完整原始评审包或重新生成评审，不要修改 Manifest 以通过校验。"),
    "resolve_dependency_issues": ("Resolve dependency issues", "解决依赖问题",
                                  "Review failed or conflicting checks before other pending items.",
                                  "请先核对失败或冲突的检查，再处理其他待办。"),
    "review_unknown_dependencies": ("Review unverified dependencies", "核对待验证依赖",
                                    "Collect explicit evidence for dependencies that are unknown or unverified.",
                                    "请为未知或尚未验证的依赖补充明确证据。"),
    "review_configuration_gaps": ("Review configuration gaps", "核对配置缺口",
                                  "Declared dependency metadata matches, but unresolved configuration and native execution remain.",
                                  "已声明的依赖元数据匹配，但配置缺口和原生执行仍待解决。"),
}


def _action(name, loc):
    parts = ACTIONS[name]
    return {"id": name, "label": parts[loc], "reason": parts[loc + 2]}


def _safe_gap_rows(manifest, loc):
    groups = (
        ("capability", "capability_gaps", REVIEW_TEXT),
        ("kafka", "ordinary_mapping_gaps", GAP_TEXT),
        ("console", "console_mapping_gaps", CONSOLE_GAPS),
    )
    return [{"category": category, "id": gap, "label": translations[gap][loc]}
            for category, key, translations in groups
            for gap in manifest.get(key, ()) if gap in translations]


def present_review_result(files, language="en", *, cli=None, lock=None,
                          provider_records=None, module_records=None):
    """Summarize verified review data and synthetic preflight without mutation."""
    compatibility = inspect_review_artifacts(files, language)
    loc = int(language == "zh-CN")
    screen = {
        "language": language, "compatibility": compatibility,
        "mode": compatibility["mode"],
        "mode_label": MODE_LABELS[compatibility["mode"]][loc] if compatibility["mode"] else None,
        "execution_available": False, "execution_status": "not_executable",
        "dependency_status": "not_applicable", "dependencies": [], "configuration_gaps": [],
        "dependency_counts": {},
        "boundary": ("仅供评审，不可部署、卸载、恢复或接管资源。" if loc else
                     "Review only; cannot deploy, uninstall, resume, or adopt resources."),
    }
    if not compatibility["verified"]:
        action = "retain_original" if compatibility["status"] in ("no_manifest", "unsupported_format") else "correct_bundle"
        screen.update(status="unverified_review", next_action=_action(action, loc))
        return screen
    # Historical and standalone formats are compatible for viewing, not for
    # the v5 combined prerequisite assessor. Do not reconstruct/upgrade them.
    if compatibility["status"] != "verified_unified":
        screen.update(status="historical_review" if compatibility["status"] == "verified_historical"
                      else "console_review", next_action=_action("retain_original", loc))
        return screen

    manifest = json.loads(files["manifest.json"])
    report = assess_unified_preflight(files, cli=cli, lock=lock, provider_records=provider_records,
                                      module_records=module_records)
    # All identifiers/constraints originate from a canonical verified artifact.
    # Use stable status IDs to localize evidence without rewriting the bundle.
    rows = []
    for row in report["checks"]:
        status = row["status"]
        if row["kind"] == "cli":
            evidence = report["metadata"]["cli"]
        elif row["kind"] == "provider":
            evidence = report["metadata"]["providers"].get(row["id"], {})
        else:
            evidence = report["metadata"]["modules"].get(row["id"], {})
        rows.append({"id": row["id"], "kind": row["kind"], "status": status,
                     "status_label": STATUS_LABELS[status][loc],
                     "effective_constraint": row["effective_constraint"],
                     "observed_version": evidence.get("version"), "lock_version": evidence.get("lock_version"),
                     "declarations": row["declarations"], "next_step": NEXT_STEPS[status][loc]})
    counts = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    has_issue = any(status in counts for status in ("conflict", "metadata_invalid", "version_mismatch",
                                                    "dependency_unprepared", "not_installed"))
    pending = any(status in counts for status in ("unknown", "unresolved", "artifact_unverified"))
    action = ("resolve_dependency_issues" if has_issue else "review_unknown_dependencies" if pending else
              "review_configuration_gaps")
    screen.update(
        status="review_requires_attention" if has_issue else "review_pending" if pending else "review_only",
        dependency_status=report["status"], dependencies=rows, dependency_counts=counts,
        configuration_gaps=_safe_gap_rows(manifest, loc),
        local_metadata_ready=report["local_metadata_ready"], native_dependency_graph="unresolved",
        next_action=_action(action, loc),
    )
    return screen


def _describe_constraint(constraint):
    if constraint is None:
        return None
    if "pin" in constraint:
        return constraint["pin"]
    return ">= " + constraint["minimum"] + ", < " + constraint["maximum"]


def render_review_result_text(files, language="en", **synthetic_evidence):
    """Plain-text view of the same result, never an interactive command."""
    screen = present_review_result(files, language, **synthetic_evidence)
    zh = language == "zh-CN"
    lines = ["评审结果" if zh else "Review result", screen["compatibility"]["message"]]
    if screen["mode_label"]:
        lines.append(("部署模式：" if zh else "Deployment mode: ") + screen["mode_label"])
    lines.append(screen["boundary"])
    if screen["dependencies"]:
        lines += ["", "依赖检查" if zh else "Dependency checks"]
        for row in screen["dependencies"]:
            lines.append("- " + row["id"] + " · " + row["status_label"])
            constraint = _describe_constraint(row["effective_constraint"])
            if constraint:
                lines.append(("  声明：" if zh else "  Declared: ") + constraint)
            elif row["status"] == "conflict":
                lines.append(("  各来源声明：" if zh else "  Source declarations: ") +
                             "; ".join(d["source"] + ": " + d["constraint"] for d in row["declarations"]))
            if row["observed_version"]:
                lines.append(("  观测版本：" if zh else "  Observed: ") + row["observed_version"])
            if row["lock_version"]:
                lines.append(("  锁定版本：" if zh else "  Locked: ") + row["lock_version"])
            lines.append("  " + row["next_step"])
    if screen["configuration_gaps"]:
        lines += ["", "配置缺口" if zh else "Configuration gaps"]
        lines.extend("- " + item["label"] for item in screen["configuration_gaps"])
    action = screen["next_action"]
    lines += ["", ("下一步：" if zh else "Next step: ") + action["label"], action["reason"]]
    return "\n".join(lines) + "\n"
