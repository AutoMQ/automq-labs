"""Native Helm Console phase for a reviewed, independently prepared EKS target.

The original wizard chart/values are the source of truth. Never read or copy
the Console secret; the reviewed Secret, namespace, identity and storage
prerequisites must already be prepared by an authorized operator.
"""
from hashlib import sha256
import json
from pathlib import Path
import re

import yaml

from i18n import tr

VERSION = "2.17.0"
KIND = "native_terraform_console_helm_phase"
ADDRESS = "helm_release.console"


def _json(value):
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _sha(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Invalid reviewed Console artifact")
    return sha256(path.read_bytes()).hexdigest()


def chart_hashes(chart):
    if chart.is_symlink() or not chart.is_dir():
        raise ValueError("Invalid reviewed Console chart")
    result = {}
    for path in sorted(chart.rglob("*")):
        if path.is_symlink():
            raise ValueError("Invalid reviewed Console chart member")
        if path.is_file():
            name = path.relative_to(chart).as_posix()
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", name) or any(part == ".." for part in name.split("/")):
                raise ValueError("Invalid reviewed Console chart member")
            result[name] = _sha(path)
    if "Chart.yaml" not in result or len(result) > 200:
        raise ValueError("Invalid reviewed Console chart inventory")
    return result


def reviewed_console_stage(directory, state):
    from deployment_layout import bundle_root, section_directory
    root = bundle_root(directory)
    source = section_directory(directory, "console")
    chart = source / "console-chart"
    hashes = chart_hashes(chart)
    chart_version = yaml.safe_load((chart / "Chart.yaml").read_text(encoding="utf-8"))["version"]
    repository, tag = state["home"]["image"].rsplit(":", 1)
    return {
        "artifact_directory": source.relative_to(root).as_posix(),
        "kube_context": state["console_eks"]["arn"],
        "namespace": state.get("console_namespace", "automq-console"),
        "chart_version": chart_version,
        "image_repository": repository,
        "image_tag": tag,
        "values_sha256": _sha(source / "console-values.json"),
        "chart_files": hashes,
    }


def _validate(stage):
    fields = {"artifact_directory", "kube_context", "namespace", "chart_version",
              "image_repository", "image_tag", "values_sha256", "chart_files"}
    if (type(stage) is not dict or set(stage) != fields
            or any(type(stage[key]) is not str for key in fields - {"chart_files"})
            or stage["artifact_directory"] not in (".", "state/console")
            or not re.fullmatch(r"arn:aws(?:-cn|-us-gov)?:eks:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+", stage["kube_context"])
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", stage["namespace"])
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", stage["chart_version"])
            or not re.fullmatch(r"[A-Za-z0-9._/-]+", stage["image_repository"])
            or not re.fullmatch(r"[A-Za-z0-9._-]+", stage["image_tag"])
            or not re.fullmatch(r"[a-f0-9]{64}", stage["values_sha256"])):
        raise ValueError("Invalid reviewed Console stage")
    hashes = stage["chart_files"]
    if (type(hashes) is not dict or "Chart.yaml" not in hashes or len(hashes) > 200
            or any(type(name) is not str or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)
                   or name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/"))
                   or type(digest) is not str or not re.fullmatch(r"[a-f0-9]{64}", digest)
                   for name, digest in hashes.items())):
        raise ValueError("Invalid reviewed Console chart inventory")


def render_console_helm_package(stage, source_root=None, *, portable=False):
    _validate(stage)
    ordinary = {key: value for key, value in stage.items() if key != "artifact_directory"}
    ordinary["release"] = "automq-console"
    auto = {"ordinary": ordinary}
    if source_root is not None:
        source = Path(source_root) / stage["artifact_directory"]
        chart, values = source / "console-chart", source / "console-values.json"
        if chart.is_dir() and values.is_file():
            if chart_hashes(chart) != stage["chart_files"] or _sha(values) != stage["values_sha256"]:
                raise ValueError("Original reviewed Console artifacts changed")
            for field, path in (("reviewed_chart_path", chart), ("reviewed_values_path", values)):
                resolved = str(path.resolve())
                if not any(token in resolved for token in ("$" + "{", "%{", "\n", "\r")):
                    auto[field] = "../../state/console/" + path.name if portable else resolved
    ordinary_text = _json(auto)
    expected = sha256(ordinary_text.encode()).hexdigest()
    variables = {key: {"type": "any" if key == "ordinary" else "string", "nullable": False}
                 for key in ("ordinary", "kubeconfig_path", "reviewed_chart_path", "reviewed_values_path")}
    checks = [
        ('filesha256("${path.module}/ordinary.auto.tfvars.json") == ' + json.dumps(expected),
         "The original Console review file changed."),
        ('var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary',
         "The reviewed Console configuration must not be overridden."),
        ('try(filesha256(var.reviewed_values_path) == var.ordinary.values_sha256, false)',
         "Restore the original reviewed Console values."),
        ('try(toset(fileset(var.reviewed_chart_path, "**")) == toset(keys(var.ordinary.chart_files)) && '
         'alltrue([for name, digest in var.ordinary.chart_files : filesha256("${var.reviewed_chart_path}/${name}") == digest]), false)',
         "Restore the original reviewed Console chart."),
        ('try(tostring(yamldecode(file("${var.reviewed_chart_path}/Chart.yaml")).version) == var.ordinary.chart_version && '
         'jsondecode(file(var.reviewed_values_path)).image.repository == var.ordinary.image_repository && '
         'jsondecode(file(var.reviewed_values_path)).image.tag == var.ordinary.image_tag && '
         'jsondecode(file(var.reviewed_values_path)).automqByocConsole.config.existingSecret == "automq-console-config", false)',
         "The original Console image, chart and prepared configuration reference must match."),
        ('length(trimspace(var.kubeconfig_path)) > 0', "Supply the authorized kubeconfig for the reviewed EKS target."),
    ]
    root = {
        "terraform": {"required_version": ">= 1.9.0, < 2.0.0",
                      "required_providers": {"helm": {"source": "hashicorp/helm", "version": "= " + VERSION}}},
        "variable": variables,
        "provider": {"helm": {"kubernetes": {"config_path": "${var.kubeconfig_path}",
                                             "config_context": "${var.ordinary.kube_context}"}}},
        "resource": {"helm_release": {"console": {
            "name": "${var.ordinary.release}", "namespace": "${var.ordinary.namespace}",
            "chart": "${var.reviewed_chart_path}", "values": ["${sensitive(file(var.reviewed_values_path))}"],
            "create_namespace": False, "wait": True, "timeout": 600,
            "lifecycle": {"precondition": [{"condition": "${" + expr + "}", "error_message": msg}
                                           for expr, msg in checks]},
        }}},
        "output": {"release_name": {"value": "${helm_release.console.name}"},
                   "release_status": {"value": "${helm_release.console.status}"}},
    }
    if "templates/console-storage.yaml" in stage['chart_files'] and source_root is not None:
        # This template is covered by the reviewed chart digest. No sidecar
        # preparation receipt is required after moving a native package.
        if '.Values.efsId' in (chart / 'templates/console-storage.yaml').read_text():
            from native_storage import helm_values, upstream
            upstream(root)
            root['resource']['helm_release']['console']['values'].append(helm_values({'source': 'create'}))
    files = {"main.tf.json": _json(root), "ordinary.auto.tfvars.json": ordinary_text}
    files["README.md"] = "\n\n".join([
        "# " + tr("Native EKS Console phase"),
        tr("This native Helm root uses the original reviewed Console chart and values, not the legacy installation script."),
        tr("This root installs Console only. In a full export with terraform/accounts managing the Console identity, apply accounts first. Its Helm release creates the Console ServiceAccount and automq-console-config Secret, creating the namespace only if missing. Otherwise have the operator prepare these prerequisites. Verify CSI and cluster access in either case."),
        tr("After native installation, independently verify Console and its API before starting the Kafka phase. After uninstall, verify the actual Console removal and handle retained data separately."),
        tr("The native lifecycle owns only the new Console Helm release. Do not mix it with the legacy install or cleanup path. Protect Terraform state and saved plans."),
        tr("Check the required versions and provider locks. Run terraform init and terraform validate in this directory."),
    ]) + "\n"
    files["manifest.json"] = _json({
        "schema_version": 1, "kind": KIND, "status": "requires_prepared_target",
        "provider_version": VERSION, "owned_resource": ADDRESS, "mode": "new_console", "platform": "eks",
        "required_external_inputs": [key for key in variables if key not in auto],
        "bound_review_fields": sorted(set(auto) - {"ordinary"}),
        "file_sha256": {name: sha256(value.encode()).hexdigest() for name, value in files.items()},
    })
    return files
