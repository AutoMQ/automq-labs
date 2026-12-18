"""Pinned example declaration comparison, not native compatibility proof.

Only ordinary Terraform/Provider version declarations from reviewed source
references are represented. The candidate package and original examples are
unchanged. No provider, Terraform, registry or environment access.
"""
import json

from native_terraform_contract import MAIN_REVISION, EKS_EXAMPLE_REVISION, AUTOMQ_PROVIDER_REVISION
from native_terraform_unified import merge_dependencies, verify_unified_review


EC2 = "byoc-examples/setup/aws/ec2/"
EKS = "byoc-examples/setup/aws/aws-automq-env/"
DIRECT = "byoc-examples/setup/aws/interactive-setup/software_deployment.py"

# Exact public fixed source version declarations; source references only.
# Each row: dependency ID, kind, literal constraint, version line.
SOURCE_DECLARATIONS = {
    (MAIN_REVISION, EC2 + "automq-console"): ("versions.tf", (
        ("terraform", "cli", ">= 1.5.7, < 2.0.0", 2),
        ("hashicorp/aws", "provider", ">= 5.0, < 7.0", 7),
        ("hashicorp/http", "provider", "~> 3.5", 11),
        ("hashicorp/random", "provider", "~> 3.6", 15),
    )),
    (MAIN_REVISION, EC2 + "automq-cluster"): ("versions.tf", (
        ("terraform", "cli", ">= 1.5.7, < 2.0.0", 2),
        ("automq/automq", "provider", "= 0.4.6", 7),
        ("hashicorp/http", "provider", "~> 3.5", 11),
    )),
    (EKS_EXAMPLE_REVISION, EKS + "infrastructure"): ("versions.tf", (
        ("terraform", "cli", ">= 1.9.0, < 2.0.0", 2),
        ("hashicorp/aws", "provider", "= 6.13.0", 6),
        ("hashicorp/tls", "provider", "= 4.1.0", 10),
    )),
    (EKS_EXAMPLE_REVISION, EKS + "console"): ("versions.tf", (
        ("terraform", "cli", ">= 1.9.0", 2),
        ("hashicorp/kubernetes", "provider", "= 2.38.0", 4),
        ("hashicorp/helm", "provider", "= 2.17.0", 5),
    )),
    (EKS_EXAMPLE_REVISION, EKS + "automq-example/instance"): ("main.tf", (
        ("terraform", "cli", ">= 1.9.0", 2),
        ("automq/automq", "provider", "= 0.4.8", 4),
    )),
}
NON_ROOT_REFERENCES = {
    (MAIN_REVISION, DIRECT): "legacy_chart_reference",
    (AUTOMQ_PROVIDER_REVISION, "internal/provider/resource_instance.go"): "provider_source_reference",
}

MESSAGES = {
    "overlap": ("The declared candidate and example constraints overlap. This is not proof of runtime compatibility.",
                "候选约束与示例声明存在交集，但不能据此证明运行兼容性。"),
    "conflict": ("The fixed example and candidate declarations conflict. The example cannot be assumed reusable unchanged.",
                 "固定示例与候选版本声明冲突，不能假定该示例可直接原样复用。"),
    "source_only": ("This dependency appears in the reference example, not the candidate declaration. Its applicability to the native graph is unresolved.",
                    "此依赖仅出现于参考示例，未出现在候选声明中；其是否适用于原生依赖图仍待核验。"),
    "unresolved": ("The declaration comparison is inconclusive. Keep both source and candidate constraints for review.",
                    "声明对照尚无定论；请保留源码和候选约束供评审。"),
    "legacy_chart_reference": ("This is legacy chart source evidence, not a native Terraform root.",
                               "这是旧 Chart 的源码证据，不是原生 Terraform 根模块。"),
    "provider_source_reference": ("This is Provider resource source evidence, not an executable example root.",
                                  "这是 Provider 资源源码证据，不是可执行示例根模块。"),
    "unknown_source": ("No fixed declaration evidence is recorded for this source reference.",
                       "此源码引用尚无固定版本声明证据。"),
}


def _candidate_text(candidate):
    if candidate["constraint_status"] != "combined":
        return None
    value = candidate["effective_constraint"]
    if "pin" in value:
        return value["pin"]
    return ">= " + value["minimum"] + ", < " + value["maximum"]


def _comparison(name, kind, source_constraint, candidate):
    if candidate is None:
        return "source_only", None
    if candidate["kind"] != kind:
        return "conflict", None
    text = _candidate_text(candidate)
    if text is None:
        status = candidate["constraint_status"]
        return ("conflict" if status == "conflict" else "unresolved"), None
    # Existing merge parser accepts bare exact constraints. Preserve original
    # '= ...' spelling in the report, normalize only for comparison.
    source = source_constraint[2:] if source_constraint.startswith("= ") else source_constraint
    merged = merge_dependencies([{"id": name, "kind": kind, "constraint": text}],
                                [{"id": name, "kind": kind, "constraint": source}])[0]
    status = merged["constraint_status"]
    return ("overlap" if status == "combined" else status), merged["effective_constraint"]


def review_source_constraints(files, language="en"):
    """Compare reference-example declarations without changing the candidate."""
    if language not in ("en", "zh-CN"):
        raise ValueError("Unsupported language")
    verify_unified_review(files)
    manifest = json.loads(files["manifest.json"])
    blueprint = json.loads(files["terraform/blueprint.json"])
    loc = int(language == "zh-CN")
    candidates = {row["id"]: row for row in manifest["prerequisites"]["requirements"]}
    references = {}
    for stage in blueprint["stages"]:
        for ref in stage["evidence_refs"]:
            key = (ref["revision"], ref["path"])
            entry = references.setdefault(key, {"reference": ref, "stages": []})
            if stage["id"] not in entry["stages"]:
                entry["stages"].append(stage["id"])
    rows, others = [], []
    for key, entry in references.items():
        ref = entry["reference"]
        if key not in SOURCE_DECLARATIONS:
            status = NON_ROOT_REFERENCES.get(key, "unknown_source")
            others.append({**entry, "status": status, "message": MESSAGES[status][loc]})
            continue
        filename, declarations = SOURCE_DECLARATIONS[key]
        for name, kind, literal, line in declarations:
            candidate = candidates.get(name)
            status, intersection = _comparison(name, kind, literal, candidate)
            rows.append({
                "id": name, "kind": kind, "stages": entry["stages"],
                "reference": ref, "source_file": ref["path"] + "/" + filename,
                "source_line": line, "source_constraint": literal,
                "candidate_constraint": candidate["effective_constraint"] if candidate else None,
                "candidate_declaration_status": candidate["constraint_status"] if candidate else "not_declared",
                "status": status, "intersection": intersection,
                "message": MESSAGES[status][loc],
            })
    counts = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"schema_version": 1, "kind": "source-constraint-review",
            "intent_id": manifest["intent_id"], "language": language, "mode": manifest["mode"],
            "status": "source_conflict" if counts.get("conflict") else "source_review_only",
            "checks": rows, "counts": counts, "non_root_references": others,
            "native_dependency_graph": "unresolved", "runtime_compatibility": "unverified",
            "execution_available": False, "execution_status": "not_executable"}
