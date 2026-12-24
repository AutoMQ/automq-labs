"""Prove the two pinned group preconditions when destroy has no check instances."""
import json
import re
from hashlib import sha256
from zipfile import BadZipFile, ZipFile

from native_terraform_foundation import ADDRESS, PURPOSES, render_security_group
from native_terraform_lifecycle import (CONTROL, NativeError, _digest, _json, _match_record,
                                        _package, _read_journal, _state_hash)

_AWS = "registry.terraform.io/hashicorp/aws"
_TARGET = dict(mode="managed", type="aws_security_group", name="group")
_CHECK = dict(address=dict(_TARGET, kind="resource", to_display=ADDRESS), status="unknown")


def _require(condition):
    if not condition:
        raise NativeError("The Terraform plan contains an unverified check.")


def _same(actual, expected):
    # Python otherwise equates JSON false with 0 and true with 1.
    return json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)


def _verify_archive(path, main, lock):
    # terraform show omits precondition expressions. Check the configuration
    # actually saved in the plan, without extracting anything to disk.
    members = {"tfplan", "tfstate", "tfstate-prev", ".terraform.lock.hcl",
               "tfconfig/m-/main.tf.json", "tfconfig/modules.json"}
    try:
        with ZipFile(path) as archive:
            _require(sorted(archive.namelist()) == sorted(members))
            for name, expected in (("tfconfig/m-/main.tf.json", main), (".terraform.lock.hcl", lock)):
                _require(archive.getinfo(name).file_size == len(expected) and archive.read(name) == expected)
            modules = "tfconfig/modules.json"
            _require(archive.getinfo(modules).file_size < 1024
                     and _json(archive.read(modules)) == [{"Key": "", "Dir": "."}])
    except (BadZipFile, RuntimeError, EOFError) as error:
        raise NativeError("The Terraform plan contains an unverified check.") from error


def _verify_inputs(root, path, plan, attrs):
    raw = (root / "ordinary.auto.tfvars.json").read_bytes()
    ordinary = _json(raw)["ordinary"]
    main = (root / "main.tf.json").read_bytes()
    group = _json(main)["resource"]["aws_security_group"]["group"]
    conditions = group["lifecycle"]["precondition"]
    # Pin the expressions independently of the renderer. A future template
    # with different checks must not inherit this proof.
    _require([row["condition"] for row in conditions] == [
        '${filesha256("${path.module}/ordinary.auto.tfvars.json") == "' + sha256(raw).hexdigest() + '"}',
        '${var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}',
    ])
    _require(_same(plan["variables"], {"ordinary": {"value": ordinary}}))
    from native_terraform_foundation import reviewed_rules
    rules = reviewed_rules(ordinary)
    source = dict(name=attrs["tags"]["automq-deployment"], account=ordinary["account"],
                  home={"region": ordinary["region"]}, vpc={"VpcId": ordinary["vpc"]},
                  client_cidrs=[cidr for _, cidr, _ in rules])
    if rules[0][1].startswith('sg-'):
        source.update(deploy_type='K8S', efs_node_source=rules[0][1])
    rendered = render_security_group(source, root.name, rules)
    _require(main == rendered["main.tf.json"].encode() and raw == rendered["ordinary.auto.tfvars.json"].encode())
    _verify_archive(path, main, (root / ".terraform.lock.hcl").read_bytes())
    _require(attrs["owner_id"] == ordinary["account"] and attrs["region"] == ordinary["region"]
             and attrs["vpc_id"] == ordinary["vpc"] and attrs["name"] == ordinary["name"]
             and attrs["tags_all"] == attrs["tags"] == group["tags"]
             and attrs["description"] == group["description"] and attrs["revoke_rules_on_delete"] is False
             and attrs["arn"] == f"arn:aws:ec2:{ordinary['region']}:{ordinary['account']}:security-group/{attrs['id']}")
    for direction in ("ingress", "egress"):
        _require(sorted(json.dumps(r, sort_keys=True) for r in attrs[direction])
                 == sorted(json.dumps(r, sort_keys=True) for r in group[direction]))


def prove_group_destroy(root, path, plan):
    """Only called under the lifecycle lock, for one exact managed delete."""
    _require(root.name in PURPOSES and path.parent == root / CONTROL and plan["format_version"] == "1.2"
             and plan["checks"] == [_CHECK] and plan["planned_values"] == {"root_module": {}}
             and plan["complete"] is True and plan["errored"] is False
             and not any(k in plan for k in ("diagnostics", "problems", "resource_drift",
                                               "deferred_changes", "action_invocations")))
    record = _read_journal(root / CONTROL)
    _require(record and record["stage"] in ("installed", "planned_destroy") and record["address"] == ADDRESS)
    _match_record(record, *_package(root), _state_hash(root))
    _require(_digest(root / ".terraform.lock.hcl") == record["lock_sha256"]
             and record["variables_sha256"] == sha256(b"{}\n").hexdigest())
    if record["stage"] == "planned_destroy":
        _require(path.name == record["plan_file"] and _digest(path, private=True) == record["plan_sha256"])

    state = _json((root / "terraform.tfstate").read_bytes())
    resource, = state["resources"]
    instance, = resource["instances"]
    attrs = instance["attributes"]
    identifier = attrs["id"]
    output = {"type": "string", "value": identifier}
    _require(state["version"] == 4 and re.fullmatch(r"sg-(?:[0-9a-f]{8}|[0-9a-f]{17})", identifier)
             and resource == dict(_TARGET, instances=[instance], provider=f'provider["{_AWS}"]')
             and not set(instance).intersection(("deposed", "index_key", "status"))
             and any(_same(state["outputs"], {"group_id": item}) for item in (output, dict(output, sensitive=False)))
             and state["check_results"] == [dict(object_kind="resource", config_addr=ADDRESS, status="pass",
                                                objects=[dict(object_addr=ADDRESS, status="pass")])])
    _verify_inputs(root, path, plan, attrs)

    row, = plan["resource_changes"]
    change = row["change"]
    target = dict(_TARGET, address=ADDRESS, provider_name=_AWS)
    _require(isinstance(change["before_sensitive"], dict))
    expected_change = dict(actions=["delete"], before=attrs, after=None, after_unknown={},
                           before_sensitive=change["before_sensitive"], after_sensitive=False)
    _require(_same(row, dict(target, change=expected_change)))
    prior = dict(target, schema_version=instance["schema_version"], values=attrs,
                 sensitive_values=change["before_sensitive"])
    _require(_same(plan["prior_state"]["values"], dict(root_module=dict(resources=[prior]),
                                                       outputs=dict(group_id=dict(output, sensitive=False)))))
    output_change = dict(actions=["delete"], before=identifier, after=None, after_unknown=False,
                         before_sensitive=False, after_sensitive=False)
    _require(_same(plan["output_changes"], {"group_id": output_change}))
