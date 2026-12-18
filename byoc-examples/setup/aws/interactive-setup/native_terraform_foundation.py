"""Native AWS preparation roots, owned independently of existing references.

New groups are bound to reviewed rules at export. Legacy installed groups
keep their original state and ownership.
"""
import ipaddress
import json
import os
import re
from hashlib import sha256
from pathlib import Path

from core import SetupError, tags
from i18n import tr

DIRECTORY = "native-foundation"
KIND = "native_terraform_security_group"
ADDRESS = "aws_security_group.group"
VERSION = "6.13.0"
PURPOSES = ("cluster-sg", "fs-sg")


def _json(value):
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def inline_ipv4_rule(rule):
    # AWS 6.13 treats inline rules in .tf.json as complete object values.
    # Set every alternative explicitly, including for group-only ingress.
    return {**rule, "description": "", "ipv6_cidr_blocks": [], "prefix_list_ids": [],
            "security_groups": [], "self": False}


def group_name(deployment, purpose):
    return f"automq-setup-{deployment}-{purpose}"


def render_security_group(state, purpose, rules):
    """Pin the reviewed source, never modify an existing security group."""
    if purpose not in PURPOSES or not rules or (purpose == "cluster-sg" and not state.get("client_cidrs")):
        raise ValueError("Missing reviewed security group rules")
    deployment, account, region, vpc = (state["name"], state["account"], state["home"]["region"],
                                        state["vpc"]["VpcId"])
    for value, pattern in ((deployment, r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"), (account, r"[0-9]{12}"),
                           (region, r"[a-z]{2}(?:-[a-z]+)+-[0-9]+"), (vpc, r"vpc-[0-9a-f]{8,17}")):
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            raise ValueError("Invalid reviewed target")
    ingress = []
    seen = set()
    for port, cidr, _ in rules:
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid reviewed port")
        if purpose == 'fs-sg' and state.get('deploy_type') == 'K8S':
            if (port != 2049 or len(rules) != 1 or cidr != state.get('efs_node_source')
                    or not re.fullmatch('sg-[0-9a-f]{8}(?:[0-9a-f]{9})?', cidr)):
                raise ValueError('Expected one verified EKS node group')
            ingress.append({'protocol': 'tcp', 'from_port': port, 'to_port': port,
                            'cidr_blocks': [], 'security_groups': [cidr]})
            continue
        network = str(ipaddress.IPv4Network(cidr))
        if (port, network) not in seen:
            ingress.append({"protocol": "tcp", "from_port": port, "to_port": port, "cidr_blocks": [network]})
            seen.add((port, network))
    name = group_name(deployment, purpose)
    ordinary = {"name": name, "account": account, "region": region, "vpc": vpc, "rules": ingress}
    ordinary_text = _json({"ordinary": ordinary})
    digest = sha256(ordinary_text.encode()).hexdigest()
    resource = {"name": "${var.ordinary.name}", "description": f"AutoMQ {purpose}",
                "vpc_id": "${var.ordinary.vpc}", "ingress": [{**inline_ipv4_rule(rule), **rule} for rule in ingress],
                # The existing CLI-created group uses AWS default IPv4 egress.
                "egress": [inline_ipv4_rule({"protocol": "-1", "from_port": 0, "to_port": 0,
                                             "cidr_blocks": ["0.0.0.0/0"]})],
                "revoke_rules_on_delete": False,
                "tags": {"Name": name, **{row["Key"]: row["Value"] for row in tags(deployment, purpose)}},
                "lifecycle": {"precondition": [
                    {"condition": '${filesha256("${path.module}/ordinary.auto.tfvars.json") == ' + json.dumps(digest) + "}",
                     "error_message": "The reviewed security group file changed."},
                    {"condition": '${var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary}',
                     "error_message": "The reviewed security group configuration must not be overridden."},
                ]}}
    eks = 'security_groups' in ingress[0]
    if eks:
        resource['egress'] = []
    root = {"terraform": {"required_version": ">= 1.9.0, < 2.0.0",
                          "required_providers": {"aws": {"source": "hashicorp/aws", "version": "= " + VERSION}}},
            "variable": {"ordinary": {"type": "any", "nullable": False}},
            "provider": {"aws": {"region": "${var.ordinary.region}", "allowed_account_ids": ["${var.ordinary.account}"]}},
            "resource": {"aws_security_group": {"group": resource}},
            "output": {"group_id": {"value": "${aws_security_group.group.id}"}}}
    files = {"main.tf.json": _json(root), "ordinary.auto.tfvars.json": ordinary_text,
             "README.md": "# " + tr("Native AWS security group") + "\n\n" +
             tr("This root creates only the dedicated security group with the reviewed IPv4 rules. It does not modify an existing security group. Retain its local state; do not delete it while Kafka or its file system depends on it.") + "\n"}
    if eks:
        files['README.md'] = '# EFS · TCP 2049\n\n' + tr('EFS · TCP 2049 from all interfaces using {0}, including shared nodes. The source group stays unchanged.', state['efs_node_source']) + '\n'
    files["manifest.json"] = _json({"schema_version": 1, "kind": KIND, "status": "requires_prepared_target",
                                    "provider_version": VERSION, "owned_resource": ADDRESS,
                                    "required_external_inputs": [], "mode": ("existing_console" if state.get('console_mode') == 'existing' else "new_console"),
                                    "platform": "eks" if eks else "ec2",
                                    "bound_review_fields": [], "file_sha256": {
                                        name: sha256(text.encode()).hexdigest() for name, text in files.items()}})
    return files


def present(directory):
    return os.path.lexists(Path(directory) / DIRECTORY)


def root_for(directory, purpose):
    if purpose not in PURPOSES:
        raise ValueError("Unknown native preparation purpose")
    parent = Path(directory) / DIRECTORY
    if parent.is_symlink():
        raise ValueError("Invalid native preparation folder")
    return parent / purpose


def legacy_status(directory, purpose):
    """An old root stays where it was created, including after uninstall."""
    from native_terraform_bundle import _status
    from native_terraform_lifecycle import STATE, _json
    root = root_for(directory, purpose)
    if not os.path.lexists(root):
        return None
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Invalid preparation directory")
    status = _status(root)
    if status == "destroyed":
        data = _json((root / STATE).read_bytes())
        if data.get("resources") != [] or data.get("outputs"):
            raise ValueError("Unexpected resources in destroyed preparation")
    return status


def verify_inventory(aws, identifier, vpc, rules):
    from resources import read_aws_list, validate_sg
    groups = read_aws_list(aws, "ec2", "describe-security-groups", "SecurityGroups",
                           "--group-ids", identifier, required={"GroupId": str, "VpcId": str})
    if len(groups) != 1 or groups[0]["GroupId"] != identifier:
        raise ValueError("Native security group identity differs")
    validate_sg(groups[0], vpc, rules)
    if rules[0][1].startswith('sg-'):
        group = groups[0]
        rule, = group['IpPermissions']
        peer, = rule['UserIdGroupPairs']
        if (rule['IpProtocol'] != 'tcp' or rule['FromPort'] != 2049 or rule['ToPort'] != 2049
                or any(rule.get(k) for k in ('IpRanges', 'Ipv6Ranges', 'PrefixListIds'))
                or peer['GroupId'] != rules[0][1] or peer.get('UserId') != group['OwnerId']):
            raise ValueError('Unexpected EFS permissions')
    return groups


def prepare_security_group(wizard, purpose, rules):
    """Select only. A legacy installed root may be verified, never applied here."""
    from native_terraform_lifecycle import NativeError, _digest
    try:
        files = render_security_group(wizard.state, purpose, rules)
        status = legacy_status(wizard.directory, purpose)
        if status in (None, "destroyed"):
            digest = sha256(files["manifest.json"].encode()).hexdigest()
            wizard.state.setdefault("terraform_groups", {})[purpose] = digest
            if not wizard.state.get("resource_strategy"):
                wizard.ui.explain(tr("Security group rules saved. Terraform will create the group only after you approve its deployment plan."))
            return []
        root = root_for(wizard.directory, purpose)
        if status != "installed" or any(_digest(root / name, private=True) != sha256(text.encode()).hexdigest()
                                         for name, text in files.items()):
            raise ValueError("Unresolved or changed preparation")
        identifier = group_id(root)
        groups = verify_inventory(wizard.aws, identifier, wizard.state["vpc"]["VpcId"], rules)
        wizard.ui.explain(tr("Native security group recorded: {0}", identifier))
        return groups
    except (NativeError, OSError, ValueError, KeyError, TypeError):
        raise SetupError(tr("The native security group could not be verified. Keep its original folder and state; do not create a replacement or delete an existing group.")) from None


def export_groups(root, state):
    from native_terraform_bundle import _write
    from native_terraform_handoff import native_ec2_vm
    from resources import sg_rules
    pins = state.get("terraform_groups", {})
    from resource_strategy import eks_efs
    valid = native_ec2_vm(state) or (state.get('console_mode') == 'existing' and state.get('deploy_type') == 'IAAS') or (eks_efs(state) and set(pins) == {'fs-sg'} and state.get('efs_node_source'))
    if pins and (not valid or not set(pins) <= set(PURPOSES) or
                 not state.get("data_bucket") or state.get("dns_mode") != "private"):
        raise ValueError("Invalid security group target")
    for purpose in pins:
        fs = purpose == "fs-sg"
        files = render_security_group(state, purpose, sg_rules(state, fs))
        if sha256(files["manifest.json"].encode()).hexdigest() != pins[purpose]:
            raise ValueError("Reviewed group changed")
        child = root / purpose
        child.mkdir(mode=0o700)
        for name, content in files.items():
            _write(child / name, content)


def bound_groups(root, pins):
    """Only roots pinned by the reviewed request are eligible for deployment."""
    from native_terraform_lifecycle import _package
    if type(pins) is not dict or not set(pins) <= set(PURPOSES):
        raise ValueError("Invalid security group references")
    groups = {}
    for name in PURPOSES:
        child = root / name
        if os.path.lexists(child) != (name in pins):
            raise ValueError("Missing or unexpected security group")
        if name in pins:
            if child.is_symlink() or _package(child) != (ADDRESS, pins[name]):
                raise ValueError("Security group package changed")
            groups[name] = child
    return groups


def reviewed_rules(ordinary):
    return [(r['from_port'], (r.get('security_groups') or r['cidr_blocks'])[0], 'security group')
            for r in ordinary['rules']]


def installed_group(child, *, verify=False):
    from core import AWS
    from native_terraform_lifecycle import _json, STATE
    identifier = group_id(child)
    ordinary = _json((child / "ordinary.auto.tfvars.json").read_bytes())["ordinary"]
    state = _json((child / STATE).read_bytes())
    resources = state["resources"]
    if (len(resources) != 1 or resources[0]["mode"] != "managed" or resources[0]["type"] != "aws_security_group"
            or resources[0]["name"] != "group" or len(resources[0]["instances"]) != 1):
        raise ValueError("Invalid group resource")
    attrs = resources[0]["instances"][0]["attributes"]
    if (attrs["id"] != identifier or attrs["vpc_id"] != ordinary["vpc"] or attrs["owner_id"] != ordinary["account"]
            or attrs["name"] != ordinary["name"] or attrs["tags"].get("automq-purpose") != child.name):
        raise ValueError("Security group identity differs")
    if verify:
        rules = reviewed_rules(ordinary)
        verify_inventory(AWS(ordinary["region"]), identifier, ordinary["vpc"], rules)
    return identifier


def group_id(root):
    """Read the one non-sensitive output from verified local state; no Terraform call."""
    from native_terraform_lifecycle import (STATE, _control, _package, _read_journal, _state_hash,
                                            _match_record, _private_regular, _json as parse)
    from configuration_checkpoint import locked
    with locked(root):
        address, digest = _package(root)
        record = _read_journal(_control(root))
        if address != ADDRESS or not record or record["stage"] != "installed":
            raise ValueError("Native security group not installed")
        _match_record(record, address, digest, _state_hash(root))
        path = root / STATE
        if _private_regular(path).st_size > 1024 * 1024:
            raise ValueError("Invalid native security group state size")
        state = parse(path.read_bytes())
        data = state.get("outputs") if isinstance(state, dict) else None
        if _state_hash(root) != record["state_sha256"] or not isinstance(data, dict) or set(data) != {"group_id"}:
            raise ValueError("Invalid native security group output")
        item = data["group_id"]
        # Raw v4 state omits sensitive=false. CLI output -json has a different contract.
        if (not isinstance(item, dict) or item.get("type", "string") != "string"
                or item.get("sensitive", False) is not False
                or ("sensitive" not in item and (state.get("version") != 4 or item.get("type") != "string"))):
            raise ValueError("Invalid native security group output")
        value = item.get("value")
        if not isinstance(value, str) or not re.fullmatch(r"sg-[0-9a-f]{8,17}", value):
            raise ValueError("Invalid native security group identifier")
        return value


def reviewed_foundation(directory, state, *, output=None):
    """Only the actual selected, successfully recorded native roots are eligible."""
    from native_terraform_lifecycle import NativeError, _digest
    output = output or group_id
    if not present(directory):
        return []
    parent = Path(directory) / DIRECTORY
    if parent.is_symlink() or not parent.is_dir() or any(child.name not in PURPOSES for child in parent.iterdir()):
        raise ValueError("Unexpected native preparation directory")
    result = []
    for purpose in PURPOSES:
        root = root_for(directory, purpose)
        if not os.path.lexists(root) or legacy_status(directory, purpose) == "destroyed":
            continue
        try:
            identifier = output(root)
        except NativeError as error:
            raise ValueError("Native preparation could not be verified") from error
        groups = ([row["GroupId"] for row in state.get("cluster_security_groups", [])] if purpose == "cluster-sg"
                  else state.get("filesystem", {}).get("securityGroups", []))
        ordinary = json.loads((root / "ordinary.auto.tfvars.json").read_text())["ordinary"]
        if (identifier not in groups or ordinary["account"] != state["account"]
                or ordinary["region"] != state["home"]["region"] or ordinary["vpc"] != state["vpc"]["VpcId"]):
            raise ValueError("Native security group is no longer selected in the reviewed target")
        result.append({"purpose": purpose, "group_id": identifier, "manifest_sha256": _digest(root / "manifest.json")})
    return result


def bound_foundation(directory, review, request):
    """Validate original reviewed references and manifest hashes without state adoption."""
    from native_terraform_lifecycle import _package
    rows = review.get("native_foundation", [])
    if type(rows) is not list or len(rows) > len(PURPOSES):
        raise ValueError("Invalid native preparation references")
    if present(directory):
        parent = Path(directory) / DIRECTORY
        expected = {r["purpose"] for r in rows}
        if (parent.is_symlink() or not parent.is_dir()
                or {p.name for p in parent.iterdir()
                    if p.name in expected or legacy_status(directory, p.name) != "destroyed"} != expected):
            raise ValueError("Native preparation differs from review")
    elif rows:
        raise ValueError("Native preparation is missing")
    spec = request["spec"] if rows else {}
    result = {}
    for row in rows:
        purpose = row["purpose"]
        root = root_for(directory, purpose)
        if (set(row) != {"purpose", "manifest_sha256", "group_id"} or purpose in result
                or root.is_symlink() or _package(root) != (ADDRESS, row["manifest_sha256"])):
            raise ValueError("Native preparation changed")
        selected = spec.get("securityGroups", []) if purpose == "cluster-sg" else spec.get("fileSystemForFsWal", {}).get("securityGroups", [])
        ordinary = json.loads((root / "ordinary.auto.tfvars.json").read_text())["ordinary"]
        if (row["group_id"] not in selected or ordinary["account"] != spec["scope"]
                or ordinary["region"] != spec["region"] or ordinary["vpc"] != spec["vpc"]):
            raise ValueError("Native security group differs from original request")
        result[purpose] = root
    return result


def check_efs_plan(directory, plan, action):
    """For EKS, a single source group must survive provider normalization."""
    from native_deployment_review import rules, unknown
    from native_terraform_lifecycle import _json
    ordinary = _json((directory / 'ordinary.auto.tfvars.json').read_bytes())['ordinary']
    if not any('security_groups' in row for row in ordinary['rules']):
        return  # Historical VM root.
    group = _json((directory / 'main.tf.json').read_bytes())['resource']['aws_security_group']['group']
    change = plan['resource_changes'][0]['change']
    attrs = change['before' if action == 'delete' else 'after']
    if (plan['variables'] != {'ordinary': {'value': ordinary}} or attrs['vpc_id'] != ordinary['vpc']
            or attrs['name'] != ordinary['name'] or attrs['tags'] != group['tags']
            or attrs['description'] != group['description'] or attrs['revoke_rules_on_delete'] is not False
            or rules(attrs['ingress']) != rules(group['ingress']) or attrs['egress'] != []
            or any(unknown(change.get('after_unknown', {}).get(field, False)) for field in
                   ('ingress', 'egress', 'vpc_id', 'name', 'tags', 'description', 'revoke_rules_on_delete'))):
        raise ValueError('EFS group differs from the reviewed source')
