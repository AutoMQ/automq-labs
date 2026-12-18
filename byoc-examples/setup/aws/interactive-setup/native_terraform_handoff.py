"""Offline customer entry to the existing ordinary Terraform source mappings.

Exports explicit variable fragments, never an executable root or a resource
plan. No environment discovery, execution, or historical deployment access.
"""
import json
import subprocess
from hashlib import sha256
from types import SimpleNamespace

from i18n import current_language, tr
from option_details import wal_options
from native_terraform_metadata import unique_fields
from native_terraform_config import OrdinaryParameters, compile_ordinary, GAP_TEXT
from native_terraform_console import ConsoleRequest, compile_console, GAPS, IMAGE_REPOSITORY
from native_terraform_contract import DIRECT_HELM
from native_terraform_source_constraints import SOURCE_DECLARATIONS


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _fields(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ValueError("Invalid ordinary request fields")


def make_handoff(request, language, *, reviewed=False):
    """Return (files, has_ordinary_variables); never infer absent settings."""
    _fields(request, ("mode", "platform", "availability_zones", "wal", "ordinary", "console"))
    mode, platform, zones, wal = (request[k] for k in ("mode", "platform", "availability_zones", "wal"))
    if type(zones) is not int or zones not in (1, 3) or wal not in ("ebs", "s3", "efs", "fsx"):
        raise ValueError("Invalid ordinary placement or WAL")
    _fields(request["console"], ("release", "name_prefix", "instance_type", "chart_version"))
    console = ConsoleRequest(mode, platform, language, **request["console"])
    ordinary = request["ordinary"]
    # Direct Helm does not ask about Schema Registry. Do not synthesize a choice
    # or a native fragment for it; validate the other finite ordinary fields.
    if reviewed and mode == "direct_eks" and ordinary.get("schema_registry") is None:
        OrdinaryParameters.from_dict({**ordinary, "schema_registry": False})
        kafka = {"example_reference": DIRECT_HELM.as_dict(), "example_inputs": None,
                 "unmapped": ["direct_chart_unresolved", "direct_schema_registry", "direct_name_unresolved"]}
    else:
        params = OrdinaryParameters.from_dict(ordinary)
        base = SimpleNamespace(mode=mode, kafka_platform=platform, availability_zones=zones, wal=wal)
        kafka = compile_ordinary(SimpleNamespace(base=base), params)
    control = compile_console(console)
    errors = []
    if platform != "ec2":
        errors.append(tr("No merged native Terraform example has been verified for this EKS path."))
    if platform == "ec2":
        for gap in ("ec2_example_node_count", "ec2_example_fsx", "efs_throughput_required"):
            if gap in kafka["unmapped"]:
                errors.append(GAP_TEXT[gap][language == "zh-CN"])
        if (wal == "ebs" and zones != 1) or (wal == "efs" and zones != 3):
            errors.append(tr("The EC2 example requires one zone for EBS WAL and three zones for EFS WAL."))
    kafka_errors = list(errors)
    if mode == "new_console" and platform == "ec2":
        for gap in ("console_release_unknown", "ec2_name_prefix_unknown", "ec2_instance_type_unknown"):
            if gap in control["unmapped"]:
                errors.append(GAPS[gap][language == "zh-CN"])
    refs = [kafka["example_reference"]]
    if control["source_reference"]:
        refs.append(control["source_reference"])
    dependencies = []
    for ref in refs:
        declaration = SOURCE_DECLARATIONS.get((ref["revision"], ref["path"]))
        if declaration:
            dependencies.append({"source": ref, "file": declaration[0],
                                 "dependencies": [{"id": name, "kind": kind, "constraint": constraint,
                                                   "status": "unknown"}
                                                  for name, kind, constraint, _ in declaration[1]]})
    fragments = {}
    if not errors:
        fragments["kafka.ordinary.tfvars.json"] = _json(kafka["example_inputs"])
        if mode == "new_console":
            fragments["console.ordinary.tfvars.json"] = _json(control["configuration"])
    elif reviewed and not kafka_errors and platform == "ec2":
        # Existing wizard flow does not select the separate example's name
        # prefix. Do not hold otherwise exact Kafka variables hostage to it.
        fragments["kafka.ordinary.tfvars.json"] = _json(kafka["example_inputs"])
        if control["configuration"] and console.release is not None:
            fragments["console.ordinary.tfvars.json"] = _json(control["configuration"])
    manifest = {
        "schema_version": 1, "kind": "ordinary-terraform-handoff",
        "status": ("partial_ordinary_variables" if errors else "ordinary_variables_only") if fragments else "unsupported",
        "input_source": "wizard_review" if reviewed else "explicit_ordinary_input",
        "execution_status": "not_executable", "mode": mode, "platform": platform,
        "source_references": refs, "dependencies": dependencies,
        "errors": errors, "variable_files": sorted(fragments),
        "variable_sha256": {name: sha256(text.encode("utf-8")).hexdigest()
                            for name, text in sorted(fragments.items())},
        "configuration_gaps": {"kafka": kafka["unmapped"], "console": control["unmapped"]},
        "ordinary_request": request, "native_provider_candidate": "0.4.10",
        "dependency_status": "not_checked",
        "candidate_compatibility": "conflict" if platform == "ec2" else "unverified",
    }
    lines = [tr("Terraform ordinary configuration handoff"),
             tr("These files contain only ordinary input variables, not a deployable Terraform package."),
             tr("Do not use them as an execution plan. Environment inputs, ownership and protected settings remain unresolved."),
             tr("Dependencies have not been checked on this machine; source constraints are listed in manifest.json."),
             tr("The merged Kafka example declares AutoMQ Provider 0.4.6; the candidate 0.4.10 graph is not validated against it.") if platform == "ec2" else
             tr("No runnable native Terraform root is available for this path."),
             tr("The EC2 Kafka example requires Console state from its own example; existing Console linkage is not established.") if platform == "ec2" else "",
             tr("These inputs come from your reviewed wizard choices; missing example-specific inputs have not been invented.") if reviewed else "",
             *errors,
             *(f"{item['id']}: {item['constraint']} — " + tr("Not checked")
               for declaration in dependencies for item in declaration["dependencies"]),
             *(f"- {name}" for name in sorted(fragments))]
    return {"README.md": "\n\n".join(filter(None, lines)) + "\n",
            **fragments, "manifest.json": _json(manifest)}, bool(fragments) and not errors


def _select(ui, title, choices):
    return ui.choose(tr(title), lambda: choices, lambda row: row[1], lambda row: row[0],
                     refresh=False, announce_selection=False)[0]


def ask_request(ui):
    ui.explain(tr('This exports Terraform input variables only. It does not run Terraform or call AWS.'))
    mode = _select(ui, "How do you want to deploy AutoMQ?", [
        ("new_console", tr('Install a new Console (first deployment)')),
        ("existing_console", tr('Use an existing Console (team-managed)')),
        ("direct_eks", tr("Deploy to EKS without Console"))])
    platform = "eks" if mode == "direct_eks" else _select(
        ui, "Choose the deployment platform for Kafka", [("ec2", "EC2"), ("eks", "EKS")])
    zones = int(_select(ui, "How many availability zones should the Kafka cluster run in?", [("1", tr("Single AZ")), ("3", tr("Three AZs"))]))
    if platform == "ec2":
        ui.explain(tr("The EC2 example supports S3, single-zone EBS and three-zone EFS. It cannot export FSxN."))
    elif mode == "direct_eks":
        ui.explain(tr("This export records your WAL choice only. Direct EKS uses EBS in one zone or shared storage in three zones. S3 works in either layout."))
    else:
        ui.explain(tr("The EKS example uses S3 WAL across three zones. Other choices are recorded but cannot be exported to that example."))
    prefer_ebs = zones == 1 and platform == "ec2"
    choices = wal_options(ui, [("s3", "S3 WAL"), ("ebs", "EBS WAL"),
                               ("efs", "EFS WAL"), ("fsx", "FSxN WAL")],
                          recommend_ebs=prefer_ebs)
    default = next((row for row in choices if row[0] == "ebs"), None) if prefer_ebs else None
    wal = ui.choose(tr("WAL storage"), lambda: choices, lambda row: row[1], lambda row: row[0],
                    default, refresh=False, announce_selection=False, require_selection=True)[0]
    ordinary = dict(name=ui.prompt(tr("Kafka cluster name")), version=ui.prompt(tr("Exact Kafka release version")),
                    node_count=int(ui.prompt(tr("Kafka node count"))), instance_type=ui.prompt(tr("Kafka instance type")),
                    schema_registry=_select(ui, "Schema Registry", [("yes", tr("Enabled")), ("no", tr("Disabled"))]) == "yes",
                    efs_throughput=int(ui.prompt(tr("EFS throughput (MiB/s)"))) if wal == "efs" else None)
    console = dict(release=None, name_prefix=None, instance_type=None, chart_version=None)
    if mode == "new_console" and platform == "ec2":
        console.update(release=ui.prompt(tr("Exact Console release version")),
                       name_prefix=ui.prompt(tr("Console name prefix")),
                       instance_type=ui.prompt(tr("Console instance type")))
    return dict(mode=mode, platform=platform, availability_zones=zones, wal=wal,
                ordinary=ordinary, console=console)


def run_handoff(args, ui, back_exception):
    try:
        if args.terraform_input:
            with args.terraform_input.open(encoding="utf-8") as stream:
                request = json.load(stream, object_pairs_hook=unique_fields)
        else:
            request = ask_request(ui)
        files, supported = make_handoff(request, args.lang)
        directory = args.terraform_handoff
        # Exclusive new directory; never alter a deployment or existing export.
        directory.mkdir()
        for name, contents in files.items():
            with (directory / name).open("x", encoding="utf-8") as stream:
                stream.write(contents)
    except (back_exception, EOFError, KeyboardInterrupt):
        ui.explain(tr("Terraform handoff cancelled."))
        return 130
    except (ValueError, TypeError, OSError, RecursionError):
        ui.explain(tr("Terraform handoff failed. Check ordinary input fields and use a new writable output directory."))
        return 1
    ui.explain(files["README.md"])
    ui.explain(tr("Handoff files saved to {0}", str(directory)))
    return 0 if supported else 1


def reviewed_request(state, *, kafka_version):
    """Select only nonsecret ordinary fields from the completed wizard review."""
    mode = {"new": "new_console", "existing": "existing_console", "software": "direct_eks"}[state["console_mode"]]
    platform = {"IAAS": "ec2", "K8S": "eks"}[state["deploy_type"]]
    if mode == "direct_eks":
        wal = state["software_fs"]
        throughput = state["filesystem"]["throughputMiBpsPerFileSystem"] if wal == "efs" else None
        schema = None     # This choice is not offered in direct EKS.
    else:
        wal = {"S3WAL": "s3", "EBSWAL": "ebs", "FSWAL": "efs"}[state["wal"]]
        throughput = None
        if wal == "efs":
            fs = state["filesystem"]
            if fs["fileSystemType"] != "EFS_PROVISIONED":
                wal = "fsx"
            else:
                throughput = fs["throughputMiBpsPerFileSystem"]
        schema = state["schema"]
    console = dict(release=None, name_prefix=None, instance_type=None, chart_version=None)
    if mode == "new_console" and platform == "ec2":
        from console import CONSOLE_EC2_INSTANCE_TYPE
        # The source example requires its own prefix; the wizard did not ask
        # for it. Export only the exact image if it matches the known interface.
        image = state["home"].get("image", "")
        prefix = IMAGE_REPOSITORY + ":"
        release = image[len(prefix):-4] if image.startswith(prefix) and image.endswith("-aws") else None
        console.update(release=release, instance_type=CONSOLE_EC2_INSTANCE_TYPE)
    return dict(mode=mode, platform=platform, availability_zones=state["az_count"], wal=wal,
                ordinary=dict(name=state["name"], version=kafka_version, node_count=state["node_count"],
                              instance_type=state["instance_type"], schema_registry=schema,
                              efs_throughput=throughput), console=console)


NATIVE_UNMAPPED = {
    "public_dns": 'This Terraform package does not support public DNS. Check the network requirements for private DNS.',
    "managed_inbound_rules": 'This package cannot pass the inbound rules to Console. Select a reviewed security group that allows the required traffic.',
    "metrics": 'This package cannot configure metrics export and its credentials. If export is optional, turn it off before exporting the package.',
    "instance_configs": 'This package cannot preserve custom instance settings. The wizard did not copy them. Review the instance settings before proceeding.',
    "managed_bucket": 'For Terraform on EC2, use an existing Kafka data bucket instead of asking Console to create one.',
    "filesystem_managed_groups": 'For Terraform on EC2, select a verified security group for the WAL file system. Console cannot create it in this workflow.',
}


def native_ec2_vm(state):
    return (state.get("console_mode") == "new" and state.get("console_deploy") == "IAAS"
            and state.get("deploy_type") == "IAAS")


def reviewed_console_metadata(state):
    """Only ordinary customer-supplied metadata and finite unmapped markers.

    Never include credential-bearing settings or arbitrary request data.
    """
    metadata = {"description": state.get("description", ""), "tags": state.get("tags", [])}
    gaps = []
    if state.get("dns_mode") == "public":
        gaps.append("public_dns")
    deferred = state.get("terraform_groups", {})
    if (state.get("deploy_type") == "IAAS" and state.get("client_cidrs")
            and not state.get("cluster_security_groups") and "cluster-sg" not in deferred):
        gaps.append("managed_inbound_rules")
    ec2_vm = native_ec2_vm(state)
    if not ec2_vm:
        if state.get("metrics"):
            gaps.append("metrics")
        if state.get("instance_configs"):
            gaps.append("instance_configs")
    else:
        if not state.get("data_bucket"):
            gaps.append("managed_bucket")
        if state.get("wal") == "FSWAL" and not state.get("filesystem", {}).get("securityGroups") and "fs-sg" not in deferred:
            gaps.append("filesystem_managed_groups")
    return metadata, gaps


def reviewed_console_security_choices(state):
    # Same nonsecret choice IDs as model.request; never read PEM contents.
    auth = state.get("auth", ["sasl"])
    transport = state.get("transport", ["plaintext"])
    return {"authentication_methods": auth, "transit_encryption_modes": transport,
            "certificate_authority_required": "mtls" in auth or
            ("tls" in transport and "certificateAuthority" in state.get("tls_material", {}))}


def save_review_handoff(ui, directory, state, *, kafka_version, native_only=False):
    """Save an additive ordinary export after the existing review confirmation.

    Never write into a prior handoff, read historical state, or prevent the
    existing deployment flow from completing if the optional export fails.
    """
    from deployment_layout import bundle_root
    target = bundle_root(directory) / "terraform-ordinary-handoff"
    try:
        request = reviewed_request(state, kafka_version=kafka_version)
        files, complete = make_handoff(request, current_language(), reviewed=True)
        manifest = json.loads(files["manifest.json"])
        if request["wal"] in ("efs", "fsx"):
            fs = state["filesystem"]
            manifest["reviewed_storage"] = {
                "file_system_type": fs["fileSystemType"],
                "file_system_count": fs["fileSystemCount"],
                "throughput_mibps_per_file_system": fs["throughputMiBpsPerFileSystem"],
            }
        if request["mode"] == "direct_eks":
            # Bind only the already-reviewed target and original values digest.
            # No credential, kubeconfig contents, or raw values are copied.
            from software_deployment import software_plan, chart_values
            plan = software_plan(state)
            if request["wal"] in ("efs", "fsx"):
                manifest["reviewed_storage"]["claim_name"] = plan["pvc"]
            values = chart_values(plan, state)
            manifest["reviewed_target"] = {
                "kube_context": plan["cluster"]["arn"], "namespace": plan["namespace"],
                "reviewed_values_sha256": sha256((json.dumps(values, indent=2) + "\n").encode()).hexdigest(),
            }
        else:
            metadata, native_unmapped = reviewed_console_metadata(state)
            manifest["reviewed_metadata"] = metadata
            manifest["native_unmapped"] = native_unmapped
            manifest["reviewed_security_choices"] = reviewed_console_security_choices(state)
            environment_id = state["home"].get("environmentId")
            if environment_id:
                manifest["reviewed_target"] = {"environment_id": environment_id}
            if state.get("console_mode") == "new" and state.get("console_deploy") == "K8S":
                from native_terraform_console_package import reviewed_console_stage
                manifest["reviewed_console_stage"] = reviewed_console_stage(directory, state)
            if state.get("console_mode") == "new" and state.get("console_deploy") == "IAAS":
                # Only actual reviewed deployment records with the complete
                # launch selection can produce a native compute root.
                if all(key in state for key in ("console_config", "console_subnet", "console_role_profile", "account", "vpc")):
                    from native_terraform_ec2_console import reviewed_ec2_console
                    manifest["reviewed_ec2_console"] = reviewed_ec2_console(state)
                    if state.get("deploy_type") == "IAAS":
                        manifest["reviewed_feature_choices"] = {
                            "metrics_exporter": bool(state.get("metrics")),
                            "instance_configs": bool(state.get("instance_configs")),
                        }
        from native_terraform_foundation import present, reviewed_foundation
        if state.get("terraform_groups"):
            from resource_strategy import eks_efs
            if not native_only or not (native_ec2_vm(state) or (state['console_mode'] == 'existing' and state['deploy_type'] == 'IAAS') or (
                    eks_efs(state) and set(state['terraform_groups']) == {'fs-sg'} and state.get('efs_node_source'))):
                raise ValueError("Deferred security groups require the wizard bundle")
            manifest["terraform_groups"] = state["terraform_groups"]
        if present(directory):
            if not native_ec2_vm(state):
                raise ValueError("Native preparation requires native EC2 VM workflow")
            manifest["native_foundation"] = reviewed_foundation(directory, state)
        files["manifest.json"] = _json(manifest)
        target.mkdir(mode=0o700)
        for name, contents in files.items():
            if native_only and name != "manifest.json":
                continue
            with (target / name).open("x", encoding="utf-8") as stream:
                stream.write(contents)
            (target / name).chmod(0o600)
    except (KeyError, ValueError, TypeError, OSError):
        ui.explain(tr('Could not save the Terraform inputs. Check the output folder and the selected settings. Existing files are unchanged.'))
        return
    if native_only:
        return target / 'manifest.json'
    ui.explain(tr('Terraform inputs and next steps: {0}', target / "README.md"))
    ui.explain(tr('To export only the Kafka stage, specify a new directory with --terraform-native-package and point --terraform-input to manifest.json in the handoff folder. Prepare the target first.'))
    if request["mode"] != "new_console" or "reviewed_console_stage" in manifest or "reviewed_ec2_console" in manifest:
        ui.explain(tr('For the full bundle, specify a new directory with --terraform-native-bundle and pass the same manifest.json to --terraform-input. Check prerequisites in the guide. Exporting does not change resources.'))
    if not complete:
        ui.explain(tr('These inputs are not ready for deployment. Check the handoff README for missing values or unsupported options before using Terraform.'))


def review_handoff_link(root):
    """Link to a saved report, never a new deployment or execution command."""
    target = root / "terraform-ordinary-handoff"
    if not (target / "manifest.json").is_file() or not (target / "README.md").is_file():
        return None
    return f'[{tr("Terraform ordinary variable handoff (not a deployment package)")}](terraform-ordinary-handoff/README.md)'


def run_native_package(args):
    """Explicit local export into an independent directory. Never execute Terraform."""
    from native_terraform_package import render_package

    try:
        with args.terraform_input.open(encoding="utf-8") as stream:
            manifest = json.load(stream, object_pairs_hook=unique_fields)
        if (type(manifest) is not dict or manifest.get("kind") != "ordinary-terraform-handoff"
                or manifest.get("schema_version") != 1
                or manifest.get("execution_status") != "not_executable"):
            raise ValueError("Invalid ordinary handoff")
        if (manifest.get("native_foundation") or manifest.get("terraform_groups")) and not getattr(args, "bundle_export", False):
            print(tr("This review owns Terraform preparation resources. Export the ordered native deployment bundle instead."))
            return 1
        request = manifest["ordinary_request"]
        _fields(request, ("mode", "platform", "availability_zones", "wal", "ordinary", "console"))
        if (request["mode"], request["platform"]) != (manifest.get("mode"), manifest.get("platform")):
            raise ValueError("Inconsistent handoff mode")
        binding = manifest.get("reviewed_target") if manifest.get("input_source") == "wizard_review" else None
        if binding is not None and request["mode"] == "direct_eks":
            # The original review file remains in its own deployment folder.
            # The root checks its digest; moving it to another machine is allowed.
            if type(binding) is not dict or set(binding) != {"kube_context", "namespace", "reviewed_values_sha256"}:
                raise ValueError("Invalid reviewed target")
            values = args.terraform_input.parent.parent / "helm" / "values.json"
            if args.terraform_input.parent.name == "terraform-ordinary-handoff" and values.is_file() and not values.is_symlink():
                resolved = str(values.resolve())
                if not any(token in resolved for token in ("$" + "{", "%{", "\n", "\r")):
                    binding = {**binding, "reviewed_values_path": "../../helm/values.json"
                               if getattr(args, 'portable', False) else resolved}
        reviewed = manifest.get("input_source") == "wizard_review"
        storage = manifest.get("reviewed_storage") if reviewed else None
        metadata = manifest.get("reviewed_metadata") if reviewed else None
        gaps = manifest.get("native_unmapped", []) if reviewed else []
        if (type(gaps) is not list or any(type(gap) is not str or gap not in NATIVE_UNMAPPED for gap in gaps)
                or len(gaps) != len(set(gaps)) or (request["mode"] == "direct_eks" and gaps)):
            raise ValueError("Invalid unmapped feature record")
        if gaps:
            print(tr('Some Console settings are not supported. No Terraform package was generated. Review the settings below.'))
            for gap in gaps:
                print(tr(NATIVE_UNMAPPED[gap]))
            return 1
        security_choices = manifest.get("reviewed_security_choices") if reviewed else None
        feature_choices = manifest.get("reviewed_feature_choices") if reviewed else None
        files = render_package(request, binding=binding, storage=storage, metadata=metadata,
                               security_choices=security_choices, feature_choices=feature_choices,
                               prepared=getattr(args, 'prepared', None))
        target = args.terraform_native_package
        target.mkdir(mode=0o700)
        for name, text in files.items():
            with (target / name).open("x", encoding="utf-8") as stream:
                stream.write(text)
    except (EOFError, KeyboardInterrupt):
        print(tr("Terraform handoff cancelled."))
        return 130
    except (ValueError, KeyError, TypeError, OSError, RecursionError):
        print(tr("Native Terraform phase could not be exported. Check the ordinary manifest, supported WAL and a new output directory."))
        return 1
    if not getattr(args, "portable", False):
        print(tr("Native Terraform phase files saved to {0}", str(target)))
        print(tr("Prepared target inputs are required. No Terraform command or cloud operation was executed."))
    return 0


def run_native_console_package(args):
    from native_terraform_console_package import render_console_helm_package
    try:
        with args.terraform_input.open(encoding="utf-8") as stream:
            manifest = json.load(stream, object_pairs_hook=unique_fields)
        if (type(manifest) is not dict or manifest.get("kind") != "ordinary-terraform-handoff"
                or manifest.get("input_source") != "wizard_review" or manifest.get("mode") != "new_console"
                or manifest.get("platform") not in ("ec2", "eks")):
            raise ValueError("Missing original reviewed EKS Console stage")
        if (manifest.get("native_foundation") or manifest.get("terraform_groups")) and not getattr(args, "bundle_export", False):
            print(tr("This review owns Terraform preparation resources. Export the ordered native deployment bundle instead."))
            return 1
        source = args.terraform_input.parent.parent if args.terraform_input.parent.name == "terraform-ordinary-handoff" else None
        target = args.terraform_native_console_package
        if "reviewed_ec2_console" in manifest:
            from native_terraform_ec2_console import render_ec2_console_package, validate_ec2_review, generate_local_key
            review = manifest["reviewed_ec2_console"]
            validate_ec2_review(review)
            initialization = getattr(args, 'initialization', None)
            if review["access_mode"] == "public-ssh" and not initialization:
                target.mkdir(mode=0o700)
                public_key, key_hash = generate_local_key(target)
                files = render_ec2_console_package(review, public_key=public_key, private_key_sha256=key_hash, initialization=initialization)
            else:
                files = render_ec2_console_package(review, initialization=initialization)
                target.mkdir(mode=0o700)
        else:
            files = render_console_helm_package(manifest["reviewed_console_stage"], source,
                                                portable=getattr(args, 'portable', False))
            target.mkdir(mode=0o700)
        for name, text in files.items():
            with (target / name).open("x", encoding="utf-8") as stream:
                stream.write(text)
    except (EOFError, KeyboardInterrupt):
        print(tr("Terraform handoff cancelled."))
        return 130
    except (ValueError, KeyError, TypeError, OSError, RecursionError, subprocess.TimeoutExpired):
        print(tr("Native Console phase could not be exported. Use the original reviewed new EKS Console configuration and a new output directory."))
        return 1
    if not getattr(args, "portable", False):
        print(tr("Native Terraform phase files saved to {0}", str(target)))
        print(tr("Prepared target inputs are required. No Terraform command or cloud operation was executed."))
    return 0
