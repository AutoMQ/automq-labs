"""Pure adapter for synthetic Terraform dependency metadata.

No file discovery, subprocess, registry requests, initialization, or executable
Terraform configuration. "known" means metadata was parsed, not that a
dependency is trustworthy, compatible, installed, or ready for deployment.
"""
import json
import re


PROVIDERS = frozenset(("hashicorp/aws", "hashicorp/http", "hashicorp/random",
                       "hashicorp/tls", "hashicorp/kubernetes", "hashicorp/helm",
                       "automq/automq"))
MODULES = frozenset((
    "byoc-examples/setup/aws/ec2/automq-console",
    "byoc-examples/setup/aws/ec2/automq-cluster",
    "byoc-examples/setup/aws/aws-automq-env/infrastructure",
    "byoc-examples/setup/aws/aws-automq-env/console",
    "byoc-examples/setup/aws/aws-automq-env/automq-example/instance",
    "byoc-examples/setup/aws/interactive-setup/software_deployment.py",
))
MAX_METADATA = 262144


def _version(value):
    return (value if type(value) is str and len(value) <= 32 and
            re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)
            else None)


def _revision(value):
    return value if type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) else None


def _flag(value):
    return value is None or type(value) is bool


def _text(value):
    return type(value) is str and len(value) <= MAX_METADATA


def _expected(values, permitted):
    if type(values) not in (tuple, list) or any(type(v) is not str or v not in permitted for v in values):
        raise ValueError("Unsupported dependency declaration")
    if len(values) != len(set(values)):
        raise ValueError("Duplicate dependency declaration")
    return values


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def decode_json(raw):
    return json.loads(raw, object_pairs_hook=unique_fields)


def normalize_cli(present=None, query_succeeded=None, version_json=None):
    """Accept a controlled query result supplied by a fixture, not a command."""
    result = {"status": "unknown", "present": None, "version": None}
    if not _flag(present) or not _flag(query_succeeded):
        return {**result, "status": "invalid"}
    result["present"] = present
    if present is False:
        return {**result, "status": "missing"}
    if present is not True or query_succeeded is not True:
        return result
    if not _text(version_json):
        return {**result, "status": "invalid"}
    try:
        metadata = decode_json(version_json)
    except (ValueError, RecursionError):
        return {**result, "status": "invalid"}
    if type(metadata) is not dict:
        return {**result, "status": "invalid"}
    version = _version(metadata.get("terraform_version"))
    return {**result, "status": "known" if version else "invalid", "version": version}


# Narrow grammar for the canonical generated lock format inspected at the
# pinned examples. This is not a general HCL parser. Unsupported or malformed
# syntax invalidates the whole snapshot rather than yielding partial matches.
_HEADER = re.compile(r'provider "registry\.terraform\.io/([a-z0-9_-]+/[a-z0-9_-]+)" \{')
_VERSION = re.compile(r'version\s*=\s*"([^"\n]*)"')
_CONSTRAINT = re.compile(r'constraints\s*=\s*"[^"\n]*"')
_HASH_LINE = re.compile(r'"[^"\n]+"\s*,?')


def _parse_lock(text):
    versions = {}
    provider, fields = None, {}
    hashes = False
    hash_item_needs_close = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if provider is None:
            match = _HEADER.fullmatch(line)
            if not match or match[1] in versions:
                raise ValueError("Unsupported lock metadata")
            provider, fields = match[1], {}
            continue
        if hashes:
            if line == "]":
                hashes = False
            elif hash_item_needs_close or not _HASH_LINE.fullmatch(line):
                raise ValueError("Unsupported lock metadata")
            else:
                # The trailing comma is optional only on the final item.
                # Comments and blank lines cannot substitute for a separator.
                hash_item_needs_close = not line.endswith(",")
            continue
        if line == "}":
            if "version" not in fields:
                raise ValueError("Missing provider version")
            versions[provider] = fields["version"]
            provider = None
            continue
        match = _VERSION.fullmatch(line)
        if match:
            version = _version(match[1])
            if "version" in fields or version is None:
                raise ValueError("Invalid provider version")
            fields["version"] = version
        elif _CONSTRAINT.fullmatch(line):
            if "constraints" in fields:
                raise ValueError("Duplicate constraint")
            fields["constraints"] = True
        elif re.fullmatch(r"hashes\s*=\s*\[", line):
            if "hashes" in fields:
                raise ValueError("Duplicate hashes field")
            fields["hashes"], hashes = True, True
            hash_item_needs_close = False
        else:
            raise ValueError("Unsupported lock metadata")
    if provider is not None or hashes:
        raise ValueError("Incomplete lock metadata")
    return versions


def normalize_lock(expected_providers, present=None, text=None):
    """Extract only selected provider versions; never output hashes or raw text."""
    expected = _expected(expected_providers, PROVIDERS)
    if not _flag(present):
        status, versions = "invalid", {}
    elif present is False:
        status, versions = "missing", {}
    elif present is None or text is None:
        status, versions = "unknown", {}
    elif not _text(text):
        status, versions = "invalid", {}
    else:
        try:
            versions = _parse_lock(text)
            status = "known"
        except ValueError:
            status, versions = "invalid", {}
    return {"status": status,
            "providers": {key: {"status": ("known" if key in versions else
                                          "missing" if status in ("known", "missing") else status),
                                "version": versions.get(key)} for key in expected}}


def _normalize_inventory(record, version_parser, provider=False):
    """Explicit typed inventory only. Missing evidence does not infer absence."""
    fields = ("present", "version", "initialized", "cached") if provider else ("present", "version", "initialized")
    empty = {key: None for key in fields}
    if record is None:
        return {"status": "unknown", **empty}
    if type(record) is not dict or set(record) != set(fields):
        return {"status": "invalid", **empty}
    if any(not _flag(record[key]) for key in fields if key != "version"):
        return {"status": "invalid", **empty}
    parsed = version_parser(record["version"])
    if record["version"] is not None and parsed is None:
        return {"status": "invalid", **empty}
    result = dict(record)
    result["version"] = parsed
    if result["present"] is False or result["initialized"] is False or (provider and result["cached"] is False):
        status = "missing"
    elif all(result[key] is True for key in fields if key != "version") and parsed is not None:
        status = "known"
    else:
        status = "unknown"
    return {"status": status, **result}


def normalize_inventory(expected_providers, expected_modules, provider_records=None, module_records=None):
    """Normalize injected metadata by declared identifiers, not directory names."""
    providers = _expected(expected_providers, PROVIDERS)
    modules = _expected(expected_modules, MODULES)
    def records(keys, supplied, parser, provider):
        if supplied is not None and type(supplied) is not dict:
            return {key: _normalize_inventory(False, parser, provider) for key in keys}
        supplied = supplied or {}
        return {key: _normalize_inventory(supplied.get(key), parser, provider) for key in keys}
    return {"providers": records(providers, provider_records, _version, True),
            "modules": records(modules, module_records, _revision, False)}


MESSAGES = {
    "known": ("Local metadata was parsed. Compatibility and execution are not verified.",
              "已解析本地元数据，尚未验证兼容性或实际执行。"),
    "missing": ("Required local metadata or preparation is missing. Prepare it and check again.",
                "缺少必需的本地元数据或准备工作。请准备后重新检查。"),
    "invalid": ("Local metadata could not be interpreted. Check the version or dependency record.",
                "无法识别本地元数据。请核对版本或依赖记录。"),
    "unknown": ("Local metadata is not checked or inconclusive. Do not treat this as ready.",
                "本地元数据尚未检查或无法确认，不应视为已就绪。"),
}


def metadata_review(expected_providers, expected_modules, *, cli=None, lock=None,
                    provider_records=None, module_records=None, language="en"):
    """Combine normalized values for preflight; no claim of execution readiness."""
    if language not in ("en", "zh-CN"):
        raise ValueError("Unsupported language")
    if cli is not None and (type(cli) is not dict or set(cli) != {"present", "query_succeeded", "version_json"}):
        cli = {"present": "invalid"}
    if lock is not None and (type(lock) is not dict or set(lock) != {"present", "text"}):
        lock = {"present": "invalid"}
    cli_result = normalize_cli(**(cli or {}))
    lock_result = normalize_lock(expected_providers, **(lock or {}))
    inventory = normalize_inventory(expected_providers, expected_modules, provider_records, module_records)
    loc = int(language == "zh-CN")
    observations = {}
    for key, evidence in inventory["providers"].items():
        locked = lock_result["providers"][key]
        # Preserve independent evidence; mismatches are visible, not reconciled.
        observations[key] = {**evidence, "lock_status": locked["status"], "lock_version": locked["version"],
                             "version_matches_lock": (evidence["version"] == locked["version"]
                                                      if evidence["version"] and locked["version"] else None)}
    return {"status": "metadata_only", "execution_available": False,
            "cli": cli_result, "lock": lock_result,
            "providers": observations, "modules": inventory["modules"],
            "messages": {key: msg[loc] for key, msg in MESSAGES.items()}}
