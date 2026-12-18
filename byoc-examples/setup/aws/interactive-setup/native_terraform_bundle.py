"""Compose reviewed native prepared-target stages into one ordered lifecycle."""
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

from configuration_checkpoint import locked
from core import SetupError
from i18n import tr
from native_terraform_metadata import decode_json, unique_fields
from native_console_ssh import ConsoleSSHError
from native_terraform_lifecycle import (
    CONTROL, KafkaCreateUnconfirmed, NativeError, explain_kafka_create, SENSITIVE_STATE_WARNING, _digest, _exists, _match_record, _package,
    _read_journal, _state_hash, lifecycle,
)

MARKER = ".automq-native-bundle"
MANIFEST = "bundle.json"


def _write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(data)


def export_bundle(args):
    """Create a new bundle only; no Terraform calls or original directory writes."""
    from native_terraform_handoff import run_native_console_package, run_native_package

    try:
        source = args.terraform_input
        with source.open(encoding="utf-8") as stream:
            review = json.load(stream, object_pairs_hook=unique_fields)
        if review.get("kind") != "ordinary-terraform-handoff" or review.get("input_source") != "wizard_review":
            raise ValueError("Original wizard review required")
        mode, platform = review["mode"], review["platform"]
        if mode not in ("new_console", "existing_console", "direct_eks") or platform not in ("ec2", "eks"):
            raise ValueError("Unsupported reviewed mode")
        ec2 = mode == "new_console" and "reviewed_ec2_console" in review
        binding = None
        cloud = ec2 and getattr(args, 'wizard_delivery', False)
        initialization = None
        if ec2:
            from native_terraform_ec2_console import validate_ec2_review
            from native_terraform_ec2_bootstrap import bind_source, verify_source, prepared_kafka_inputs, _read_private, sensitive_state_required
            from native_terraform_handoff import NATIVE_UNMAPPED
            from native_terraform_package import render_package
            if platform != "ec2":
                raise ValueError("Native EC2 Console bundle currently supports VM Kafka only")
            gaps = review.get("native_unmapped", [])
            if gaps:
                if type(gaps) is not list or any(gap not in NATIVE_UNMAPPED for gap in gaps):
                    raise ValueError("Unknown native gap")
                print(tr("Native Terraform package cannot preserve all reviewed Console features. No package was generated."))
                for gap in gaps:
                    print(tr(NATIVE_UNMAPPED[gap]))
                return 1
            try:
                validate_ec2_review(review["reviewed_ec2_console"])
                binding = bind_source(source, cloud=cloud)
                _, paths = verify_source(binding)
                if cloud:
                    initialization = (paths['console/automq-console.service'].read_text(),
                                      binding['sha256']['console/runtime.env'])
                original = _read_private(paths["review"])
                if review["reviewed_target"] != {"environment_id": original["environmentId"]}:
                    raise ValueError("Original environment ID differs")
                original_request = _read_private(paths["cluster-request"])
                from deployment_layout import records_directory
                from native_terraform_foundation import bound_foundation, group_id
                for purpose, child in bound_foundation(records_directory(Path(binding["source"])), review, original_request).items():
                    expected = next(row["group_id"] for row in review["native_foundation"] if row["purpose"] == purpose)
                    if group_id(child) != expected:
                        raise ValueError("Native preparation output differs from review")
                candidate = render_package(review["ordinary_request"], binding=review["reviewed_target"],
                                           storage=review.get("reviewed_storage"), metadata=review.get("reviewed_metadata"),
                                           security_choices=review.get("reviewed_security_choices"),
                                           feature_choices=review.get("reviewed_feature_choices"))
                ordinary = json.loads(candidate["ordinary.auto.tfvars.json"])["ordinary"]
                if review.get("terraform_groups") and not cloud:
                    raise ValueError("Deferred groups require wizard delivery")
                mapped = prepared_kafka_inputs(original_request, original, "", ordinary,
                                               deferred=review.get("terraform_groups", {}))
                choices = review.get("reviewed_feature_choices", {"metrics_exporter": False, "instance_configs": False})
                if any((name in mapped["prepared_features"]) != enabled for name, enabled in choices.items()):
                    raise ValueError("Optional features differ from original review")
                if sensitive_state_required(original_request) and not getattr(args, "wizard_delivery", False):
                    print(tr(SENSITIVE_STATE_WARNING))
            except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError, AttributeError):
                print(tr("The native EC2 Console bundle could not preserve the reviewed configuration. Check the original EBS Console and VM Kafka configuration, required resource references, TLS material and supported native features. No package was created."))
                return 1
        elif mode == "new_console" and "reviewed_console_stage" not in review:
            print(tr('Cannot prepare this Console configuration with the Terraform bundle. Check the supported Console platform, storage and access options.'))
            return 1
        root = args.terraform_native_bundle
        root.mkdir(mode=0o700)
        # Mark even an incomplete export; a child of this bundle must not be
        # executed independently of its sibling and the bundle record.
        _write(root / MARKER, "1\n")
        if getattr(args, 'wizard_delivery', False):
            _write(root / '.wizard-delivery', '1')
        names = ["console", "kafka"] if mode == "new_console" else ["kafka"]
        for name in names:
            common = {"terraform_input": source, "bundle_export": True, "initialization": initialization,
                      "portable": getattr(args, "wizard_delivery", False)}
            if name == "console":
                result = run_native_console_package(SimpleNamespace(**common, terraform_native_console_package=root / name))
            else:
                result = run_native_package(SimpleNamespace(**common, terraform_native_package=root / name,
                                                            prepared=getattr(args, "prepared", None)))
            if result != 0:
                print(tr("Native bundle export is incomplete. Use a new directory after resolving the reported issue."))
                return result
        if mode == 'direct_eks' and getattr(args, 'wal_volume', None):
            from native_storage import wal_volume
            wal_volume(root / 'kafka', *args.wal_volume)
        manifest = {"schema_version": 1, "mode": mode, "platform": platform,
                    "stages": [{"name": name, "manifest_sha256": _digest(root / name / "manifest.json")} for name in names]}
        if ec2:
            manifest["schema_version"] = 3 if cloud else 2
            manifest["bootstrap"] = {**binding, 'source': '..'} if cloud else binding
        _write(root / MANIFEST, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        if getattr(args, 'wizard_delivery', False):
            return 0
        _write(root / "README.md", "\n\n".join([
            "# " + tr("Native Terraform deployment bundle"),
            tr("This bundle contains prepared-target native resource roots, not automatic infrastructure preparation."),
            *([tr("Terraform creates the reviewed EC2 Console and its EBS volume; the existing secure SSH initializer configures the Console application. The original private reviewed files must remain available. Kafka is configured from the original VM review, and both native resource stages are removed in reverse order.")] if ec2 else []),
            *([tr("The original Terraform-owned preparation roots stay in the original deployment folder. The bundle removes them only after Kafka and Console are removed. Do not move or delete their state.")] if ec2 and review.get("native_foundation") else []),
            tr("Prepare and independently verify the prerequisites listed in each stage before continuing."),
            tr("For this EC2 bundle, use --terraform-native-deploy with the bundle directory; Kafka inputs and credentials come from the original private review. For private access only, use --terraform-console-ssh-key if your original SSH key is not available by default.") if ec2 else
            tr("Use --terraform-native-deploy with this bundle directory and --terraform-vars for the Kafka inputs. For a new EKS Console also supply --terraform-console-vars. The wizard installs Console before Kafka and uninstalls in reverse order."),
            tr("Use --preview to save the next plan only, --terraform-native-resume to apply that exact plan, and --terraform-native-status to inspect the local stages. Do not execute the child directories separately or mix native and legacy operations."),
        ]) + "\n")
        print(tr("Native deployment bundle saved to {0}", str(root)))
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print(tr("Native bundle export failed. Use the original reviewed wizard handoff and a new output directory."))
        return 1


def _checked_bundle(root):
    if (root / MARKER).is_symlink() or (root / MARKER).read_text() != "1\n":
        raise ValueError("Invalid bundle marker")
    path = root / MANIFEST
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("Invalid bundle manifest")
    manifest = decode_json(path.read_bytes())
    ec2 = manifest.get("schema_version") in (2, 3)
    fields = {"schema_version", "mode", "platform", "stages"} | ({"bootstrap"} if ec2 else set())
    if (set(manifest) != fields or manifest["schema_version"] not in (1, 2, 3)
            or manifest["mode"] not in ("new_console", "existing_console", "direct_eks")
            or manifest["platform"] not in ("ec2", "eks")
            or (ec2 and (manifest["mode"], manifest["platform"]) != ("new_console", "ec2"))):
        raise ValueError("Invalid bundle")
    names = ["console", "kafka"] if manifest["mode"] == "new_console" else ["kafka"]
    if [row["name"] for row in manifest["stages"]] != names:
        raise ValueError("Invalid stage ordering")
    for row in manifest["stages"]:
        name = row["name"]
        child = root / name
        if child.is_symlink() or not child.is_dir():
            raise ValueError("Invalid native stage directory")
        address, digest = _package(child)
        if name == "console" and ec2:
            from native_terraform_ec2_console import ADDRESSES, PUBLIC_ADDRESSES, KEY_ADDRESSES, GROUP_ADDRESSES
            from native_endpoint_rule import RULE
            from native_terraform_ec2_console import compute_addresses
            if compute_addresses([item for item in address if item != RULE]) not in (list(ADDRESSES), list(KEY_ADDRESSES), list(GROUP_ADDRESSES), list(PUBLIC_ADDRESSES)):
                raise ValueError("Unknown Console stage")
            expected = address
        else:
            expected = "helm_release.console" if name == "console" else (
                "helm_release.kafka" if manifest["mode"] == "direct_eks" else "automq_kafka_instance.kafka")
        if manifest['mode'] == 'direct_eks' and address == ['helm_release.volume', 'helm_release.kafka']:
            expected = address
        if address != expected or digest != row["manifest_sha256"]:
            raise ValueError("Native stage changed")
    return manifest, names


def _status(child):
    with locked(child):
        address, digest = _package(child)
        control = child / CONTROL
        if _exists(control) and (control.is_symlink() or not control.is_dir()):
            raise ValueError("Invalid native lifecycle folder")
        record = _read_journal(control)
        state_hash = _state_hash(child)
        if record is None:
            if state_hash is not None or _exists(child / "terraform.tfstate.backup"):
                raise ValueError("Unowned stage state")
            return "new"
        if address == 'terraform_data.delivery' and record['stage'] == 'uncertain' and state_hash:
            from native_console_init import failed_receipt
            failed_receipt(child, record)
            return 'delivery_failed'
        _match_record(record, address, digest, state_hash)
        return record["stage"]


def _inspection_stages(root, names):
    # Include the retained dependency in read-only status/preflight, never in destroy order.
    if _exists(root / '.wizard-delivery') and _exists(root / 'delivery.json'):
        from native_terraform_delivery import load
        from native_data_bucket import check_binding
        info = load(root.resolve())
        from native_stages import sequence
        from native_runtime_secret import STAGE, bound
        if 'retained_data_bucket' in info:
            check_binding(root, info)
        managed = _exists(root / STAGE)
        if managed:
            bound(root, info)
        names = sequence(info, managed_secret=managed)
    return names


def _show_plan_files(ui, root, stages):
    """List local artifacts on explicit status requests, never authorize a plan."""
    for name in dict.fromkeys(stages):
        control = root / name / CONTROL
        if control.is_symlink() or (root / name).is_symlink() or not control.is_dir():
            continue
        for plan in sorted(control.glob('plan-*.tfplan')):
            if not re.fullmatch(r'plan-[0-9a-f]{32}\.tfplan', plan.name) or plan.is_symlink():
                continue
            if plan.is_file():
                ui.explain(tr('Stored plan for {0} (may be historical)', name))
                ui.show(str(plan))


def bundle_lifecycle(ui, root, operation, variables=None, *, console_variables=None, preview=False,
                     invoke=lifecycle, console_ssh_key=None, bootstrap=None, review_delivery=None, stage_check=None):
    """Keep every stage under the delivery review or its own independent confirmation."""
    import native_eks_forward as forwarding
    from native_removal_review import RemovalReview
    try:
        root = Path(root).absolute()
        if operation != 'status' and _exists(root / '.wizard-delivery') and review_delivery is None:
            raise ValueError('Use the original deployment folder')
        with locked(root):
            manifest, names = _checked_bundle(root)
            from native_runtime_iam import STAGE, input_file, ready
            info = {}
            if _exists(root / '.wizard-delivery') and _exists(root / 'delivery.json'):
                from native_terraform_delivery import load
                info = load(root)
            iam = bool(info.get('runtime_iam'))
            if iam and names == ['kafka']:
                names = [STAGE, *names]
            if review_delivery is not None:
                approved_names = {*info.get('terraform_groups', {}), *names}
                if iam:
                    approved_names.add(STAGE)
                if info.get('console_init_sha256'):
                    approved_names.add('console-init')
                execute = invoke
                if isinstance(review_delivery, RemovalReview):
                    review_delivery.plan_stage = execute

                def invoke(ui, child, *args, **kwargs):
                    if child.parent == root and child.name in approved_names:
                        if iam and child.name == STAGE:
                            if any(_status(root / s['name']) not in ('new', 'destroyed') for s in info['stages']):
                                raise ValueError('IAM consumers still owned')
                            args = (args[0], input_file(root, info))
                        elif iam and child.name in ('console', 'kafka') and (
                                args[0] == 'deploy' or (args[0] == 'resume' and _status(child) == 'planned_create')):
                            ready(ui, root, info)
                        kwargs['review_delivery'] = review_delivery
                        if info.get('terraform_groups') and info.get('input_sha256') and child.name == 'kafka':
                            from native_terraform_foundation import installed_group
                            from native_terraform_delivery import _bind_output
                            creating = args[0] == 'deploy' or (args[0] == 'resume' and _status(child) == 'planned_create')
                            if creating:
                                for group in info['terraform_groups']:
                                    identifier = installed_group(root / group, verify=True)
                                    if group == 'cluster-sg' and info['mode'] == 'existing_console':
                                        ui.explain(tr('Before Kafka, ask the existing Console owner to verify ec2:RunInstances for this exact group ARN. Terraform will not modify the existing role.'))
                                        ui.explain(f"arn:aws:ec2:{info['region']}:{info['account']}:security-group/{identifier}")
                                    field = 'prepared_filesystem' if group == 'fs-sg' else 'prepared_compute_specs'
                                    _bind_output(root, info, args[1], field, 'security_groups', [identifier])
                        if child.name == 'kafka' and info.get('eks_forward'):
                            if stage_check is None:
                                raise ValueError('Missing EKS Console preflight')
                            with forwarding.connection(root, info):
                                approved = stage_check(child, args[1])
                                if not isinstance(approved, dict):
                                    return 1
                                return execute(ui, child, *args, provider_env=approved, **kwargs)
                        if stage_check is not None:
                            approved = stage_check(child, args[1])
                            if not approved:
                                return 1
                            if isinstance(approved, dict):
                                kwargs['provider_env'] = approved
                    return execute(ui, child, *args, **kwargs)

            if info.get('input_sha256') and operation != 'status':
                names = [*info.get('terraform_groups', {}), *names]
            statuses = {name: _status(root / name) for name in names}
            if any(statuses[n] != 'installed' and any(statuses[c] not in ('new', 'destroyed') for c in names[i+1:])
                   for i, n in enumerate(names) if n in ('cluster-sg', 'fs-sg')):
                raise ValueError('Missing EFS security group dependency')
            if ("console" in names and statuses["kafka"] not in ("new", "destroyed")
                    and statuses["console"] != "installed"):
                raise ValueError("Unsafe stage ordering")
            if operation == 'status':
                inspected = _inspection_stages(root, names)
                _show_plan_files(ui, root, inspected)
                for name in inspected:
                    status = statuses[name] if name in statuses else _status(root / name)
                    ui.explain(tr("Native stage {0}: {1}", name, status))
            elif not review_delivery:
                for name in names:
                    ui.explain(tr("Native stage {0}: {1}", name, statuses[name]))
            if manifest["schema_version"] in (2, 3):
                if manifest["schema_version"] == 3:
                    if manifest["bootstrap"]["source"] != '..' or not _exists(root / '.wizard-delivery'):
                        raise ValueError('Unexpected source')
                    manifest["bootstrap"]["source"] = str(root.parent)
                elif operation != 'status' and bootstrap is None:
                    ui.explain(tr('This earlier bundle used an SSH installer. Use its original version to manage existing resources. No changes were made.'))
                    return 1
                from native_terraform_ec2_bootstrap import ec2_bundle_lifecycle
                from native_deployment_review import DeploymentApproval
                approval = review_delivery if isinstance(review_delivery, DeploymentApproval) else None
                return ec2_bundle_lifecycle(ui, root, manifest["bootstrap"], statuses, operation, variables,
                                           console_variables, preview, console_ssh_key, invoke, bootstrap, approval=approval,
                                           native_init=bool(info.get("console_init_sha256")))
            if console_ssh_key is not None:
                raise ValueError("SSH key is only used by a native EC2 Console bundle")
            if operation == "status":
                return 0
            if (variables is None or ("console" in names and console_variables is None)
                    or ("console" not in names and console_variables is not None)):
                ui.explain(tr("Supply the original external variable file for each native stage."))
                return 1
            inputs = {"console": console_variables, "kafka": variables, STAGE: None, 'fs-sg': None, 'cluster-sg': None}
            if (STAGE in statuses and statuses['kafka'] not in ('new', 'destroyed')
                    and statuses[STAGE] != 'installed'):
                raise ValueError('Missing Kafka IAM dependency')
            if operation == "resume":
                pending = [name for name in names if statuses[name] in ("planned_create", "planned_destroy")]
                if len(pending) != 1:
                    ui.explain(tr('The wizard cannot identify a single saved plan to resume. Check --terraform-native-status for this bundle before continuing.'))
                    return 1
                name = pending[0]
                if name in ('fs-sg', 'cluster-sg') and any(statuses[n] not in ('new', 'destroyed') for n in names[names.index(name)+1:]):
                    raise ValueError('Unsafe EFS group ordering')
                if ((statuses[name] == "planned_create" and name == "kafka" and "console" in names
                     and statuses["console"] != "installed")
                        or (statuses[name] == "planned_destroy" and name == "console"
                            and statuses["kafka"] not in ("new", "destroyed"))):
                    raise ValueError("Unsafe native stage ordering")
                return invoke(ui, root / name, "resume", inputs[name], preview=preview, bundle_root=root)
            if operation not in ("deploy", "uninstall"):
                raise ValueError("Invalid operation")
            if operation == "uninstall" and all(statuses[name] == "new" for name in names):
                ui.explain(tr("No successfully recorded native resource is eligible for uninstall."))
                return 1
            for name in (names if operation == "deploy" else reversed(names)):
                current = statuses[name]
                if operation == "deploy":
                    if current == "installed":
                        continue
                    if current not in ("new", "planned_create"):
                        raise ValueError("Native stage cannot be installed")
                    if name == "kafka" and "console" in names:
                        ui.explain(tr("Verify that the installed Console and its API are ready before preparing Kafka."))
                    expected = "installed"
                else:
                    if current in ("new", "destroyed"):
                        continue
                    if current not in ("installed", "planned_destroy"):
                        raise ValueError("Native stage cannot be uninstalled")
                    expected = "destroyed"
                result = invoke(ui, root / name, operation, inputs[name], preview=preview, bundle_root=root)
                if result != 0:
                    return result
                # Preview, cancellation and a saved plan are not completion.
                if preview or _status(root / name) != expected:
                    return 0
            if not isinstance(review_delivery, RemovalReview):
                ui.explain(tr('Local state is recorded for the requested Terraform stages. Verify the services and resources separately.'))
            return 0
    except forwarding.ForwardError as error:
        ui.explain(error.message)
        return 1
    except ConsoleSSHError as error:
        if operation == 'uninstall':
            from native_console_ssh import explain_removal_failure
            explain_removal_failure(ui, error)
            return 1
        ui.show_error(tr('Console SSH check failed'), error)
        if operation == 'deploy':
            ui.explain(tr('Console installation is recorded. The Kafka stage did not start in this run.'))
        else:
            ui.explain(tr('No further stage started. Check the original stage records before continuing.'))
        return 1
    except KafkaCreateUnconfirmed:
        explain_kafka_create(ui)
        if operation == 'status' and info.get('mode') == 'new_console' and info.get('platform') == 'ec2':
            from native_kafka_recovery import report_attempt
            report_attempt(ui, root)
        return 1
    except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError, AttributeError):
        ui.explain(tr('The wizard could not verify the bundle state or stage order. No later stage started. Check --terraform-native-status for the original bundle.'))
        return 1
    except KeyboardInterrupt:
        ui.explain(tr("Native bundle operation interrupted. Check native lifecycle status before continuing."))
        return 130


def check_bundle(root):
    """Report each local dependency independently, without initializing anything."""
    from native_terraform_check import run_check
    try:
        with locked(root):
            _, names = _checked_bundle(root)
            names = _inspection_stages(root, names)
            failed = False
            for name in names:
                if name == 'console-init':  # Built-in terraform_data has no provider to install.
                    continue
                print(tr("Checking native stage: {0}", name))
                result = run_check(root / name)
                if result == 130:
                    return result
                failed |= result != 0
            return 1 if failed else 0
    except (NativeError, SetupError, OSError, ValueError, KeyError, TypeError, AttributeError):
        print(tr('The wizard could not verify the bundle state or stage order. No later stage started. Check --terraform-native-status for the original bundle.'))
        return 1
