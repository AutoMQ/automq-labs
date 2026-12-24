"""Native EC2 Console compute phase using the original reviewed target.

A dedicated public key and public SSH group are optional owned resources. Initialization must
use an independently reviewed application bootstrap; credentials never enter
this Terraform configuration, its variable file, or EC2 user data.
"""
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
from hashlib import sha256

from console import CONSOLE_EC2_INSTANCE_TYPE
from core import tags
from native_endpoint_rule import RULE, configure as configure_ingress, validate as validate_ingress
from i18n import tr
from native_terraform_foundation import inline_ipv4_rule

KIND = "native_terraform_ec2_console_compute"
PUBLIC_KIND = "native_terraform_ec2_console_public_compute"
PRIVATE_KEY = ".console-ssh-key"
VERSION = "6.13.0"
ADDRESSES = ("aws_ebs_volume.console_data", "aws_instance.console", "aws_volume_attachment.console_data")
GROUP_KIND = "native_terraform_ec2_console_private_group"
BOTH_KIND = "native_terraform_ec2_console_private_group_key"
GROUP_ADDRESSES = tuple(sorted((*ADDRESSES, "aws_security_group.console")))
KEY_KIND = "native_terraform_ec2_console_key_compute"
KEY_ADDRESSES = tuple(sorted((*ADDRESSES, "aws_key_pair.console")))
PUBLIC_ADDRESSES = tuple(sorted((*ADDRESSES, "aws_key_pair.console", "aws_security_group.console")))


def storage_suffix(review):
    if not review['efs']:
        return '_retained'
    return '_efs' if review['storage']['source'] == 'create' else '_reuse'


def compute_addresses(address):
    # Compare the exact storage variants to their original compute shape.
    from native_storage import mounts
    for base in (ADDRESSES, GROUP_ADDRESSES, KEY_ADDRESSES, PUBLIC_ADDRESSES):
        for items in ([], ['aws_volume_attachment.console_data'], mounts(1)):
            if address == sorted([n for n in base if n not in ADDRESSES] + ['aws_instance.console', *items]):
                return list(base)
    return address


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def reviewed_ec2_console(state):
    """Record only finite resource references from the review, never credentials."""
    config = state["console_config"]
    subnet = state["console_subnet"]
    group = config["security_group"]
    access = state.get("console_web_access", {})
    if access.get("mode") == "public-http" and access.get("sourceCidr") != group.get("SourceCidr"):
        raise ValueError("Console browser source differs from the approved IPv4")
    profile = state["console_role_profile"]
    ingress = state.get("service_access", {}).get("route53Ingress")
    if ingress is not None and (state.get("dns_mode") != "private"
                                or state["service_access"].get("verification") != "pending-terraform"
                                or ingress["cidr"] != subnet["CidrBlock"]):
        raise ValueError("Stale Route 53 choice")
    return {
        **({"route53_ingress": ingress} if ingress is not None else {}),
        "deployment": state["name"],
        "account": state["account"],
        "region": state["home"]["region"],
        "vpc": state["vpc"]["VpcId"],
        "subnet": subnet["SubnetId"],
        "availability_zone": subnet["AvailabilityZone"],
        "ami": config["ami"]["ImageId"],
        "root_device": config["ami"]["RootDeviceName"],
        "instance_type": CONSOLE_EC2_INSTANCE_TYPE,
        "profile_arn": profile["Arn"],
        "key_name": config["key_name"],
        "security_group": group.get("GroupId"),
        "generated_group": bool(group.get("CreateAtInstall")),
        "generated_key": bool(state.get("console_key_pair", {}).get("CreateAtInstall")),
        "access_mode": state.get("console_web_access", {}).get("mode", "private"),
        "efs": bool(state.get("console_efs")),
        **({"storage": state['console_efs']} if state.get('console_efs') else
           {"storage": dict(source='create', kind='ebs', zone=subnet['AvailabilityZone'])}
           if state.get('retain_console_volume') else {}),
        "group_plan": ({"name": group.get("GroupName"), "vpc": group.get("VpcId"),
                        "source": group.get("SourceCidr"), "ssh": bool(group.get("PublicSSH")),
                        "http": bool(group.get("PublicHTTP")), "https": bool(group.get("PublicHTTPS"))}
                       if group.get("CreateAtInstall") else None),
    }


def validate_ec2_review(review):
    strings = {
        "deployment": r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}",
        "account": r"[0-9]{12}",
        "region": r"[a-z]{2}(?:-[a-z]+)+-[0-9]+",
        "vpc": r"vpc-[0-9a-f]{8,17}",
        "subnet": r"subnet-[0-9a-f]{8,17}",
        "availability_zone": r"[a-z0-9-]+",
        "ami": r"ami-[0-9a-f]{8,17}",
        "root_device": r"/dev/[A-Za-z0-9]+",
        "instance_type": r"t3\.large",
        "profile_arn": r"arn:aws(?:-cn|-us-gov)?:iam::[0-9]{12}:instance-profile/[A-Za-z0-9+=,.@_/-]+",
        "key_name": r"[A-Za-z0-9_.@+=,-]{1,255}",
        "access_mode": r"[a-z-]+",
    }
    flags = {"generated_group", "generated_key", "efs"}
    if isinstance(review, dict) and "route53_ingress" in review:
        validate_ingress(review["route53_ingress"])
        if not review["generated_group"] or review["subnet"] != review["route53_ingress"]["subnet"]:
            raise ValueError("Invalid Console source")
    if type(review) is not dict or set(review) - {"route53_ingress", "storage"} != set(strings) | flags | {"security_group", "group_plan"}:
        raise ValueError("Invalid EC2 Console review")
    if any(type(review[key]) is not str or not re.fullmatch(pattern, review[key]) for key, pattern in strings.items()):
        raise ValueError("Invalid EC2 Console review")
    if any(type(review[key]) is not bool for key in flags):
        raise ValueError("Invalid EC2 Console review")
    if not review["availability_zone"].startswith(review["region"]) or review["root_device"] == "/dev/sdf":
        raise ValueError("Inconsistent EC2 Console placement or device")
    if ":" + review["account"] + ":instance-profile/" not in review["profile_arn"]:
        raise ValueError("The reviewed Console instance profile belongs to another account")
    if review["efs"]:
        from native_storage import binding
        plan = review.get('storage') or {}
        if (plan.get('vpc') != review['vpc'] or plan.get('account') != review['account']
                or plan.get('name') != review['deployment'] or plan.get('region') != review['region']
                or plan.get('subnets') != [dict(zone=review['availability_zone'], id=review['subnet'])]
                or plan.get('securityGroup') != review['security_group']):
            raise ValueError('Unexpected Console EFS target')
        binding(plan)
    elif 'storage' in review and review['storage'] != dict(source='create', kind='ebs', zone=review['availability_zone']):
        raise ValueError('Invalid retained EBS target')
    if review["access_mode"] == "private" and review["generated_group"]:
        group = review["group_plan"]
        if (review["security_group"] is not None or type(group) is not dict
                or set(group) != {"name", "vpc", "source", "ssh", "http", "https"}
                or type(group["name"]) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", group["name"])
                or group["vpc"] != review["vpc"] or any(group[k] is not False for k in ("ssh", "http", "https"))
                or type(group["source"]) is not str or "/" not in group["source"]
                or ipaddress.IPv4Network(group["source"]).prefixlen == 0):
            raise ValueError("Invalid private Console management source or group")
    elif review["access_mode"] == "private":
        if (review["generated_group"] or review["group_plan"] is not None
                or type(review["security_group"]) is not str or not re.fullmatch(r"sg-[0-9a-f]{8,17}", review["security_group"])):
            raise ValueError("Private EC2 Console requires the original prepared group and key")
    elif review["access_mode"] in ("public-ssh", "public-http"):
        group = review["group_plan"]
        if (not review["generated_group"] or not review["generated_key"] or review["security_group"] is not None
                or type(group) is not dict or set(group) != {"name", "vpc", "source", "ssh", "http", "https"}
                or type(group["name"]) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", group["name"])
                or group["vpc"] != review["vpc"] or group["ssh"] is not True
                or group["http"] is not (review["access_mode"] == "public-http") or group["https"] is not False):
            raise ValueError("Public SSH review does not match the original dedicated key or group")
        source = ipaddress.IPv4Network(group["source"])
        if review["access_mode"] == "public-http" and group["source"] != str(source):
            raise ValueError("Expected an explicit IPv4 /32 for browser access")
        if source.prefixlen != 32 or not source.network_address.is_global or source.network_address.is_multicast:
            raise ValueError("Public SSH requires the original single approved public IPv4")
    else:
        raise ValueError("Unsupported native EC2 Console access mode")


def key_path(directory):
    """Ordinary deliveries keep application secrets outside the Terraform package."""
    if os.path.lexists(directory.parent / '.wizard-delivery'):
        if (directory / "manifest.json").is_file() and json.loads((directory / "manifest.json").read_bytes()).get("operator_key"):
            from native_console_key import prepare
            return prepare(directory)
        return directory.parent.parent / 'state' / 'records' / PRIVATE_KEY
    return directory / PRIVATE_KEY


def generate_local_key(directory, *, execute=subprocess.run):
    """Create a new local key with the original algorithm; no AWS API calls."""
    from native_terraform_lifecycle import _private_regular, _digest, NativeError
    key = key_path(directory)
    if os.path.lexists(key) or os.path.lexists(str(key) + ".pub"):
        raise ValueError("A native Console key already exists")
    result = execute(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)],
                     capture_output=True, timeout=15, check=False, umask=0o077)
    if result.returncode != 0:
        raise ValueError("Could not generate the original-type Console SSH key")
    try:
        _private_regular(key)
        public_path = Path(str(key) + ".pub")
        if public_path.is_symlink() or not public_path.is_file():
            raise ValueError("Missing generated public key")
        public = public_path.read_text(encoding="utf-8").strip()
        key_hash = _digest(key, private=True)
    except NativeError:
        raise ValueError("The generated Console key could not be verified") from None
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", public):
        raise ValueError("Invalid generated public key")
    return public, key_hash


def render_ec2_console_package(review, *, public_key=None, private_key_sha256=None, initialization=None):
    validate_ec2_review(review)
    web = review["access_mode"] == "public-http"
    if web and (not initialization or len(initialization) != 2):
        raise ValueError("Direct HTTP requires the current pinned initialization")
    public = review["access_mode"] == "public-ssh" or web
    private_group = review["generated_group"] and not public
    if private_group and not initialization:
        raise ValueError("A private dedicated group requires the cloud-init delivery")
    deferred = bool(initialization and review["generated_key"])
    if deferred:
        if (not re.fullmatch("automq-console-[a-f0-9]{16}", review["key_name"])
                or public_key is not None or private_key_sha256 is not None):
            raise ValueError("Invalid dedicated operator key")
    elif review["generated_key"] and not public:
        raise ValueError("Dedicated keys require the cloud-init delivery")
    elif public:
        if (type(public_key) is not str or not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", public_key)
                or type(private_key_sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", private_key_sha256)):
            raise ValueError("The public Console key must be generated locally")
    elif public_key is not None or private_key_sha256 is not None:
        raise ValueError("Unexpected native generated key")
    ordinary = dict(review)
    ordinary["name"] = name = f'automq-setup-{review["deployment"]}-console'
    if public and not deferred:
        ordinary["public_key"] = public_key
    ordinary_text = _json({"ordinary": ordinary})
    digest = sha256(ordinary_text.encode()).hexdigest()
    instance_tags = {"Name": name, **{row["Key"]: row["Value"] for row in tags(review["deployment"], "console")}}
    volume_tags = {"Name": name, **{row["Key"]: row["Value"] for row in tags(review["deployment"], "console-volume")}}
    checks = [
        ('filesha256("${path.module}/ordinary.auto.tfvars.json") == ' + json.dumps(digest),
         "The original EC2 Console review file changed."),
        ('var.ordinary == jsondecode(file("${path.module}/ordinary.auto.tfvars.json")).ordinary',
         "The reviewed EC2 Console configuration must not be overridden."),
    ]
    root = {
        "terraform": {"required_version": ">= 1.9.0, < 2.0.0",
                      "required_providers": {"aws": {"source": "hashicorp/aws", "version": "= " + VERSION}}},
        "variable": {"ordinary": {"type": "any", "nullable": False}},
        "provider": {"aws": {"region": "${var.ordinary.region}", "allowed_account_ids": ["${var.ordinary.account}"]}},
        "resource": {
            "aws_instance": {"console": {
                "ami": "${var.ordinary.ami}", "instance_type": "${var.ordinary.instance_type}",
                "subnet_id": "${var.ordinary.subnet}", "availability_zone": "${var.ordinary.availability_zone}",
                "vpc_security_group_ids": ["${aws_security_group.console.id}" if review["generated_group"] else "${var.ordinary.security_group}"],
                "iam_instance_profile": review["profile_arn"].rsplit("/", 1)[-1],
                "key_name": "${aws_key_pair.console.key_name}" if public or deferred else "${var.ordinary.key_name}",
                "associate_public_ip_address": public,
                "root_block_device": {"volume_size": 20, "volume_type": "gp3", "encrypted": True,
                                      "delete_on_termination": True, "tags": volume_tags},
                "metadata_options": {"http_endpoint": "enabled", "http_tokens": "required"},
                "tags": instance_tags,
                "lifecycle": {"precondition": [{"condition": "${" + expr + "}", "error_message": msg}
                                               for expr, msg in checks]},
            }},
            "aws_ebs_volume": {"console_data": {
                "availability_zone": "${var.ordinary.availability_zone}", "size": 20, "type": "gp3",
                "encrypted": True, "tags": volume_tags,
            }},
            "aws_volume_attachment": {"console_data": {
                "device_name": "/dev/sdf", "volume_id": "${aws_ebs_volume.console_data.id}",
                "instance_id": "${aws_instance.console.id}", "force_detach": False,
                "stop_instance_before_detaching": True,
            }},
        },
        "output": {
            "instance_id": {"value": "${aws_instance.console.id}"},
            "private_ip": {"value": "${aws_instance.console.private_ip}"},
            "data_volume_id": {"value": "${aws_ebs_volume.console_data.id}"},
        },
    }
    if review["generated_group"]:
        group = review["group_plan"]
        group_tags = {"Name": group["name"], **{row["Key"]: row["Value"] for row in tags(review["deployment"], "console-sg")}}
        # Legacy public SSH never exposed a web listener.
        root["resource"]["aws_security_group"] = {"console": {
            "name": "${var.ordinary.group_plan.name}", "vpc_id": "${var.ordinary.vpc}",
            "description": "AutoMQ Console management access", "tags": group_tags,
            "ingress": [inline_ipv4_rule({"protocol": "tcp", "from_port": port, "to_port": port,
                                          "cidr_blocks": ["${var.ordinary.group_plan.source}"]})
                        for port in ((22,) if public and not web else (22, 8080))],
            "egress": [inline_ipv4_rule({"protocol": "-1", "from_port": 0, "to_port": 0,
                                         "cidr_blocks": ["0.0.0.0/0"]})],
            "revoke_rules_on_delete": False,
        }}
    if public:
        root["resource"]["aws_key_pair"] = {"console": {
            "key_name": "${var.ordinary.key_name}", "public_key": "${var.ordinary.public_key}",
        }}
        root["output"]["public_ip"] = {"value": "${aws_instance.console.public_ip}"}
    if deferred:
        root["resource"]["aws_key_pair"] = {"console": {
            "key_name": "${var.ordinary.key_name}",
            "public_key": '${trimspace(file("${path.module}/${var.ordinary.key_name}.pub"))}',
            "tags": {row["Key"]: row["Value"] for row in tags(review["deployment"], "console-key")},
        }}
    if 'storage' in review:
        if not initialization:
            raise ValueError('Storage requires the native Console root')
        from native_storage import network, upstream, retained, binding
        plan = review['storage']
        resources = root['resource']
        del resources['aws_ebs_volume']
        if plan['source'] == 'create':
            upstream(root)
        if review['efs']:
            del resources['aws_volume_attachment'], root['output']['data_volume_id']
            root['output']['file_system_id'] = {'value': binding(plan)[0]}
            if plan['source'] == 'create':
                for kind, items in network(plan, plan.get('securityGroup', '${aws_security_group.console.id}')).items():
                    resources.setdefault(kind, {}).update(items)
                resources['aws_instance']['console']['depends_on'] = ['aws_efs_mount_target.az0']
        else:
            resources['aws_volume_attachment']['console_data']['volume_id'] = retained('data_volume_id')
            root['output']['data_volume_id']['value'] = retained('data_volume_id')
    if initialization:
        from native_terraform_cloud_init import configure
        configure(root, review, *initialization)
    if "route53_ingress" in review:
        if not initialization:
            raise ValueError("Missing Console initialization")
        configure_ingress(root, review)
    files = {"main.tf.json": _json(root), "ordinary.auto.tfvars.json": ordinary_text}
    if deferred:
        files["prepare-console-key.py"] = Path(__file__).with_name("native_console_key.py").read_text()
    files["README.md"] = "\n\n".join([
        "# " + tr("Native EC2 Console compute phase"),
        *([tr('Console mounts its retained data at /data. Check the storage root or external owner before installation.')] if 'storage' in review else []),
        tr("Test access from {0} only. TCP 8080 serves the browser over cleartext HTTP. TCP 22 protects initialization and management API traffic.", review["group_plan"]["source"]) if web else
        tr("Terraform creates one private Console security group for TCP 22 and 8080 from {0}. Uninstall removes this group and any dedicated key pair, never a reused key.", review["group_plan"]["source"]) if private_group else
        tr('Console instance and system disk') if 'storage' in review else
        tr("This root owns the EC2 instance, data volume, attachment and dedicated EC2 key pair. The private key remains on the operator’s machine.") if deferred and not public else
        tr("This root owns only a new Console EC2 instance, its dedicated encrypted data volume and attachment. The reviewed VPC, subnet, security group, instance profile and key pair remain external.") if not public else
        tr("This root owns the new Console EC2 instance, dedicated encrypted EBS volume, attachment, and the original reviewed dedicated SSH security group and key pair. Only the approved source IPv4 can use SSH."),
        tr('Cloud-init waits for the original runtime file and checks its digest before starting Console. Follow the delivery instructions in the bundle README.') if initialization else
        tr("Terraform does not initialize the Console application. Do not start Kafka until the Console is independently initialized and verified. Never place the original bootstrap credentials in Terraform variables or EC2 user data."),
        tr('Require a TLS mount of the reviewed access point. Never start Console on an empty local directory.') if review['efs'] else
        tr("The data volume is detached only after the instance is stopped; review data retention and backups before uninstall."),
    ]) + "\n"
    if "route53_ingress" in review:
        from native_endpoint_rule import consent
        files["README.md"] += "\n" + consent(review["route53_ingress"]) + "\n"
    files["manifest.json"] = _json({
        "schema_version": 1, "kind": (BOTH_KIND if deferred else GROUP_KIND) if private_group else PUBLIC_KIND if public else KEY_KIND if deferred else KIND, "status": "requires_prepared_target",
        "provider_version": VERSION, "owned_resource": list(PUBLIC_ADDRESSES if public or (private_group and deferred) else GROUP_ADDRESSES if private_group else KEY_ADDRESSES if deferred else ADDRESSES),
        **({"operator_key": "ed25519-v1"} if deferred else {"private_key_sha256": private_key_sha256} if public else {}),
        "mode": "new_console", "platform": "ec2", "required_external_inputs": sorted(set(root["variable"]) - {"ordinary"}),
        "bound_review_fields": [], "file_sha256": {name: sha256(text.encode()).hexdigest() for name, text in files.items()},
    })
    if 'storage' in review:
        manifest = json.loads(files['manifest.json'])
        manifest['kind'] += storage_suffix(review)
        manifest['owned_resource'] = sorted(k + '.' + n for k, rows in resources.items() for n in rows
                                            if k + '.' + n != RULE)
        files['manifest.json'] = _json(manifest)
    if "route53_ingress" in review:
        manifest = json.loads(files["manifest.json"])
        manifest["kind"] += "_endpoint"
        manifest["owned_resource"] = sorted([*manifest["owned_resource"], RULE])
        files["manifest.json"] = _json(manifest)
    return files
