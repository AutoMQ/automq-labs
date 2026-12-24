"""Unified non-executable review package and injected dependency evidence.

Combines existing frozen review contracts; no real local inventory reader,
Terraform command, provider, deployment, or execution authorization.
"""
import json
import re

from native_terraform_contract import _digest, _json
from native_terraform_review import ReviewIntent
from native_terraform_preflight import LocalObservation, Requirement, dependency_status, STATUS
from native_terraform_config import OrdinaryParameters, render_configuration_review
from native_terraform_console import ConsoleRequest, render_console_review, GAPS as CONSOLE_GAPS
from native_terraform_metadata import metadata_review, PROVIDERS, MODULES


def _semver(text):
    if type(text) is not str or not re.fullmatch(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})(\.(0|[1-9][0-9]{0,8}))?", text):
        return None
    parts = tuple(int(p) for p in text.split("."))
    return parts if len(parts) == 3 else (*parts, 0)


def _version_text(value):
    return ".".join(str(v) for v in value)


def _interval(constraint):
    """Small subset of the fixed source declarations, not a general parser."""
    value = _semver(constraint)
    if value is not None:
        return value, None, value
    low, high = None, None
    if constraint.startswith("~> "):
        raw = constraint[3:].strip()
        low = _semver(raw)
        if low is None:
            return None
        high = ((low[0]+1, 0, 0) if raw.count(".") == 1 else (low[0], low[1]+1, 0))
        return low, high, None
    for part in constraint.split(","):
        match = re.fullmatch(r"(>=|<)\s*(\d+\.\d+(?:\.\d+)?)", part.strip())
        if not match:
            return None
        value = _semver(match[2])
        if value is None:
            return None
        if match[1] == ">=":
            low = max(low, value) if low is not None else value
        else:
            high = min(high, value) if high is not None else value
    return low, high, None


def _merge_version_constraints(declarations):
    parsed = [_interval(item["constraint"]) for item in declarations]
    if any(item is None for item in parsed):
        return "unresolved", None
    bounds_low = [p[0] for p in parsed if p[0] is not None]
    bounds_high = [p[1] for p in parsed if p[1] is not None]
    pins = {p[2] for p in parsed if p[2] is not None}
    low = max(bounds_low) if bounds_low else None
    high = min(bounds_high) if bounds_high else None
    if len(pins) > 1 or (low is not None and high is not None and low >= high):
        return "conflict", None
    if pins:
        pin = next(iter(pins))
        if (low is not None and pin < low) or (high is not None and pin >= high):
            return "conflict", None
        return "combined", {"pin": _version_text(pin)}
    if low is None or high is None:
        return "unresolved", None
    return "combined", {"minimum": _version_text(low), "maximum": _version_text(high)}


def merge_dependencies(kafka_rows, console_rows, chart=None):
    """Retain both declarations; conflicts are not resolved by precedence."""
    grouped = {}
    for source, rows in (("kafka_blueprint", kafka_rows), ("console_example", console_rows)):
        for row in rows:
            kind = "module_reference" if row["kind"] == "source_reference" else row["kind"]
            grouped.setdefault(row["id"], []).append(
                {"source": source, "kind": kind, "constraint": row["constraint"]})
    if chart and chart["requested_version"] is not None:
        grouped.setdefault(chart["name"], []).append(
            {"source": "console_request", "kind": "chart_source", "constraint": chart["requested_version"]})
    result = []
    for name, declarations in sorted(grouped.items()):
        kinds = {row["kind"] for row in declarations}
        constraint = None
        kind = next(iter(kinds)) if len(kinds) == 1 else "unresolved"
        if len(kinds) != 1:
            status = "conflict"
        elif kind in ("cli", "provider"):
            status, constraint = _merge_version_constraints(declarations)
        elif kind in ("module_reference", "chart_source", "image_reference"):
            values = {row["constraint"] for row in declarations}
            if len(values) != 1:
                status = "conflict"
            elif "unresolved" in values:
                status = "unresolved"
            else:
                pin = next(iter(values))
                if kind == "module_reference" and not re.fullmatch(r"[0-9a-f]{40}", pin):
                    status = "unresolved"
                else:
                    status, constraint = "combined", {"pin": pin}
        else:
            status = "unresolved"
        result.append({"id": name, "kind": kind, "constraint_status": status,
                       "effective_constraint": constraint, "declarations": declarations})
    return result


def _observation(row, metadata):
    kind, name = row["kind"], row["id"]
    if kind == "cli":
        cli = metadata["cli"]
        if cli["status"] == "invalid":
            return LocalObservation()
        return LocalObservation(present=cli["present"], version=cli["version"])
    group = "providers" if kind == "provider" else "modules"
    evidence = metadata[group].get(name)
    if evidence is None or evidence["status"] == "invalid":
        return LocalObservation()
    if kind == "provider":
        locked = evidence["lock_status"]
        return LocalObservation(present=evidence["present"], version=evidence["version"],
                                initialized=evidence["initialized"], cached=evidence["cached"],
                                lock_version=("" if locked == "missing" else evidence["lock_version"]))
    return LocalObservation(present=evidence["present"], version=evidence["version"],
                            initialized=evidence["initialized"])


def _assess(dependencies, language, **injected):
    providers = tuple(row["id"] for row in dependencies if row["kind"] == "provider" and row["id"] in PROVIDERS)
    modules = tuple(row["id"] for row in dependencies if row["kind"] == "module_reference" and row["id"] in MODULES)
    metadata = metadata_review(providers, modules, language=language, **injected)
    loc = int(language == "zh-CN")
    special = {
        "conflict": ("Source dependency declarations conflict. Review the declared versions.",
                     "源码依赖声明存在冲突；请核对各自声明的版本。"),
        "unresolved": ("The dependency constraint is unresolved. Do not treat this as ready.",
                       "依赖版本约束尚未确定，不应视为已就绪。"),
        "artifact_unverified": ("Image or Chart availability has not been checked.",
                                "镜像或 Chart 可用性尚未核验。"),
        "metadata_invalid": ("Local dependency metadata is invalid. Check the supplied records.",
                             "本地依赖元数据无效，请核对所提供的记录。"),
    }
    checks = []
    for row in dependencies:
        kind, name = row["kind"], row["id"]
        if row["constraint_status"] != "combined":
            status = row["constraint_status"]
        elif kind in ("chart_source", "image_reference"):
            status = "artifact_unverified"
        elif ((kind == "cli" and metadata["cli"]["status"] == "invalid") or
              (kind == "provider" and name in metadata["providers"] and
               (metadata["providers"][name]["status"] == "invalid" or
                metadata["providers"][name]["lock_status"] == "invalid")) or
              (kind == "module_reference" and name in metadata["modules"] and
               metadata["modules"][name]["status"] == "invalid")):
            status = "metadata_invalid"
        else:
            req = Requirement(name, kind, **row["effective_constraint"])
            status = dependency_status(req, _observation(row, metadata))
        checks.append({**row, "status": status,
                       "message": (special[status] if status in special else STATUS[status])[loc]})
    ready = bool(checks) and all(row["status"] == "ready" for row in checks)
    unchecked = all(row["status"] in ("unknown", "artifact_unverified") for row in checks)
    return {"status": "metadata_match" if ready else "unknown" if unchecked else "not_ready",
            "local_metadata_ready": ready, "native_dependency_graph": "unresolved",
            "execution_available": False, "execution_status": "not_executable",
            "checks": checks, "metadata": metadata,
            "message": ("本次仅为合成评审，不能执行部署。" if loc else
                        "Synthetic review only; deployment is unavailable.")}


def _render(intent, params, console):
    if (console.mode, console.platform, console.language) != (
            intent.base.mode, intent.base.kafka_platform, intent.base.language):
        raise ValueError("Console request does not match review mode, platform, or language")
    files = render_configuration_review(intent, params)
    old_manifest = json.loads(files.pop("manifest.json"))
    console_files = render_console_review(console)
    config = json.loads(console_files["console-config.json"])
    deps = merge_dependencies(json.loads(files["terraform/prerequisites.json"])["requirements"],
                              config["dependencies"], config["chart"])
    zh = intent.base.language == "zh-CN"
    files["console/console-request.json"] = console_files["console-request.json"]
    files["console/console-config.json"] = console_files["console-config.json"]
    declaration = {"schema_version": 2, "status": "source_review_only", "native_dependency_graph": "unresolved",
                   "runtime_compatibility": "unverified", "mode": intent.base.mode,
                   "platform": intent.base.kafka_platform, "requirements": deps}
    files["terraform/prerequisites.json"] = _json(declaration)
    files["review/preflight.json"] = _json(_assess(deps, intent.base.language))
    presentation = json.loads(files["review/presentation.json"])
    presentation["console_review"] = {"status": config["status"],
                                      "unmapped": [{"id": gap, "label": CONSOLE_GAPS[gap][int(zh)]}
                                                   for gap in config["unmapped"]]}
    presentation["unified_dependencies"] = {"status": "source_review_only", "requirements": deps}
    files["review/presentation.json"] = _json(presentation)
    for name in ("README.md", "OPERATIONS.md"):
        extra = console_files[name].split("\n", 2)[2].strip().replace("console-config.json", "console/console-config.json")
        title = "## Console 评审" if zh else "## Console review"
        combined_title = "## 统一依赖清单" if zh else "## Unified dependency inventory"
        lines = [title, "", extra, "", combined_title, "",
                 ("前文为各组件源码候选；统一清单及版本冲突以 terraform/prerequisites.json 为准。"
                  if zh else "The preceding entries are component source candidates. See terraform/prerequisites.json for combined declarations and version conflicts."),
                 ("本机和交接使用同一份评审包。新采集的模拟元数据单独评估，不写入交付包。"
                  if zh else "Local and handoff operators use the same review package. Fresh synthetic evidence is assessed separately, not written into the package."), ""]
        for row in deps:
            values = "; ".join(d["source"] + ": " + d["constraint"] for d in row["declarations"])
            state = {"combined": "已合并声明", "conflict": "冲突", "unresolved": "未确定"}[row["constraint_status"]] if zh else row["constraint_status"]
            lines.append("- " + row["id"] + " — " + state + " (" + values + ")")
        files[name] += "\n" + "\n".join(lines) + "\n"
    semantic = console.as_dict()
    del semantic["language"]
    manifest = {**old_manifest, "schema_version": 5, "bundle_kind": "native-terraform-blueprint-preview-v5",
                "intent_id": _digest(_json({"kafka": old_manifest["intent_id"], "console": semantic})),
                "prerequisites": declaration, "console_mapping_gaps": config["unmapped"],
                "execution_status": "not_executable",
                "artifacts": {name: _digest(content) for name, content in sorted(files.items())}}
    files["manifest.json"] = _json(manifest)
    return files


def render_unified_review(intent, params, console):
    """One immutable bundle, identical for local and handoff review."""
    return _render(intent, params, console)


def verify_unified_review(files):
    try:
        intent = ReviewIntent.from_fixture(json.loads(files["intent.json"]))
        params = OrdinaryParameters.from_dict(json.loads(files["terraform/ordinary-input.json"]))
        console = ConsoleRequest.from_dict(json.loads(files["console/console-request.json"]))
        canonical = _render(intent, params, console)
    except (ValueError, TypeError, KeyError):
        raise ValueError("Invalid unified review bundle") from None
    if dict(files) != canonical:
        raise ValueError("Unified review bundle differs from canonical content")
    return True


def assess_unified_preflight(files, **injected):
    verify_unified_review(files)
    manifest = json.loads(files["manifest.json"])
    return _assess(manifest["prerequisites"]["requirements"], manifest["language"], **injected)
