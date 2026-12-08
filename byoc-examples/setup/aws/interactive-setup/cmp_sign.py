#!/usr/bin/env python3
"""Emit curl configuration for one CMP create request; never sends requests itself."""
import argparse
from datetime import datetime, timezone
import hashlib
import hmac
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import shlex
import sys
from urllib.parse import urlsplit


CREATE_PATH = '/api/v1/instances'
METADATA_PATH = '/api/v1/system/metadata'
CREATE_CURL = ('curl --disable --config request.curl --fail-with-body --silent --show-error '
               '--connect-timeout 10 --max-time 120 --output create-response.json')
METADATA_CURL = ('curl --disable --config metadata.curl --fail --silent --show-error '
                 '--connect-timeout 10 --max-time 20')


def signature(body, access_key, secret_key, now, method="POST", path=CREATE_PATH, *, canonical_query=''):
    stamp = now.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    day = stamp[:8]
    scope = day + '/private/cmp/cmp_request'
    signed = 'x-automq-date'
    canonical = '\n'.join([method, path, canonical_query, signed + ':' + stamp + '\n', signed, hashlib.sha256(body).hexdigest()])
    to_sign = '\n'.join(['AUTOMQ-HMAC-SHA256', stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ('AUTOMQ' + secret_key).encode()
    for part in [day, 'private', 'cmp', 'cmp_request']:
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    digest = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    auth = f'AUTOMQ-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, Signature={digest}'
    return stamp, auth


def console_origin(url):
    if not isinstance(url, str) or '\\' in url or any(c.isspace() or ord(c) < 32 for c in url):
        raise ValueError('Use the Console origin, such as http://127.0.0.1:8080, without a path or credentials.')
    parsed = urlsplit(url)
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or parsed.port == 0):
        raise ValueError('Use the Console origin, such as http://127.0.0.1:8080, without a path or credentials.')
    return url.rstrip('/')


def public_http_console_origin(value):
    if not isinstance(value, str):
        raise ValueError('Expected a public IPv4 address.')
    address = IPv4Address(value)
    if not address.is_global or address.is_multicast:
        raise ValueError('Expected a public IPv4 address.')
    return f'http://{address}:8080'


def service_credentials(credential_file):
    credentials = json.loads(Path(credential_file).read_text())
    if not isinstance(credentials, dict):
        raise ValueError('The CMP credentials file must contain a JSON object with accessKey and secretKey.')
    ak, sk = credentials.get('accessKey'), credentials.get('secretKey')
    if any(isinstance(v, str) and v.startswith('REPLACE_') for v in [ak, sk]):
        raise ValueError('Replace accessKey and secretKey in cmp-credentials.json with your existing CMP service-account credentials.')
    if not all(isinstance(v, str) and re.fullmatch(r'[A-Za-z0-9]+', v) for v in [ak, sk]):
        raise ValueError('This command supports CMP alphanumeric access keys and secret keys.')
    return ak, sk


def creation_instance_id(response, name):
    if isinstance(response, dict) and response.get('name') == name:
        instance_id = response.get('instanceId')
        if isinstance(instance_id, str) and re.fullmatch(r'kf-[a-z0-9-]+', instance_id):
            return instance_id


def curl_config(url, request_file, credential_file, now=None, request_reference=None):
    request = Path(request_file).resolve()
    body = request.read_bytes()
    json.loads(body)
    return signed_curl_config(console_origin(url), service_credentials(credential_file),
                              now or datetime.now(timezone.utc), 'POST', CREATE_PATH, body,
                              request_reference or str(request))


def signed_curl_config(origin, credentials, now, method, path, body=b'', request_reference=None, *, direct=False):
    stamp, auth = signature(body, *credentials, now, method, path)
    def quoted(v):
        return '"' + v.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r') + '"'
    host = urlsplit(origin).hostname
    proxy = ['noproxy = ' + quoted(host)] if direct or host in ('localhost', '127.0.0.1', '::1') else []
    lines = [*proxy, 'url = ' + quoted(origin + path), 'request = ' + quoted(method)]
    if request_reference:
        lines.append('header = "Content-Type: application/json"')
    lines.extend(['header = ' + quoted('X-automq-date: ' + stamp), 'header = ' + quoted('Authorization: ' + auth)])
    if request_reference:
        lines.append('data-binary = ' + quoted('@' + request_reference))
    return '\n'.join(lines) + '\n'


def console_requirements(request, review=None):
    spec = request.get('spec', {})
    if not isinstance(spec, dict):
        raise ValueError('The Kafka creation request spec must be a JSON object.')
    metadata = {field: spec[field] for field in ('provider', 'scope', 'region', 'vpc') if spec.get(field)}
    if spec.get('deployType') in ('IAAS', 'K8S'):
        metadata['instancePlatform'] = spec['deployType']
    if review and review.get('environmentId'):
        metadata['environmentId'] = review['environmentId']
    return metadata


def metadata_check(command, requirements):
    checker = '''import json
import sys

try:
    expected = json.loads(sys.argv[1])
    actual = json.load(sys.stdin)
    if not isinstance(actual, dict):
        raise ValueError()
except ValueError:
    sys.exit('Console did not return readable deployment metadata.')

if actual.get('instancePlatform') != expected.get('instancePlatform'):
    names = {'IAAS': 'EC2', 'K8S': 'EKS'}
    platform = names.get(expected.get('instancePlatform'), 'the expected platform')
    reported = actual.get('instancePlatform')
    display = names.get(reported, 'unknown') if isinstance(reported, str) else 'unknown'
    sys.exit(f'Kafka requires Console on {platform}. The target Console reports {display}.')
if any(actual.get(key) != value for key, value in expected.items()):
    sys.exit('The target Console does not match the reviewed AWS account, region, VPC and environment.')
'''
    return f'''# Use a separate read-only signature to validate the target before sending the creation request.
if ! SETUP_METADATA=$({command}) ||
   ! printf '%s\\n' "$SETUP_METADATA" | python3 -c {shlex.quote(checker)} {shlex.quote(json.dumps(requirements))}; then
  printf '%s\\n' console-target > create-rejected
  rmdir .create-attempt
  echo 'The read-only check could not confirm the target Console. No creation request was sent.' >&2
  echo 'Open the target Console from this machine and check that it matches the reviewed deployment. Ask the sender to confirm the service account can read Console metadata and provide a fresh signed folder.' >&2
  exit 1
fi
'''


def generate_bundle(url, request_file, credential_file, output, *, connection_setup='', requirements=None,
                    local_execution=False, automatic_eks_check=False, direct=False):
    # For an EKS handoff, kubectl allocates the loopback port on the receiving machine.
    connect = ' --connect-to "127.0.0.1:8080:127.0.0.1:$SETUP_FORWARD_PORT"' if connection_setup else ''
    curl_command = CREATE_CURL + connect
    # Read and sign an immutable snapshot. No network calls or command execution.
    body = Path(request_file).read_bytes()
    request = json.loads(body)
    if not isinstance(request, dict):
        raise ValueError('Expected a Kafka creation request object.')
    requirements = requirements if requirements is not None else console_requirements(request)
    check_target = 'instancePlatform' in requirements
    credentials = service_credentials(credential_file)
    origin = console_origin(url)
    now = datetime.now(timezone.utc)
    output = Path(output).resolve()
    guarded = (output.parent / 'review.json').is_file() and (output.parent / 'deployment_operation.py').is_file()
    lock_start = 'automq_submit_reviewed_cluster() {\n' if guarded else ''
    lock_end = '''}
if [[ -f ../review.json && -f ../deployment_operation.py ]]; then
  export -f automq_submit_reviewed_cluster
  exec python3 ../deployment_operation.py --submit-signed-request
fi
automq_submit_reviewed_cluster
''' if guarded else ''
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    def save(name, content):
        with os.fdopen(os.open(output / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
            stream.write(content if isinstance(content, bytes) else content.encode())
    try:
        save('request.json', body)
        config = signed_curl_config(origin, credentials, now, 'POST', CREATE_PATH, body, 'request.json', direct=direct)
        save('request.curl', config)
        target = {'consoleUrl': origin}
        if local_execution:
            target['localExecution'] = True
        if automatic_eks_check:
            target['automaticEksCheck'] = True
        save('create-target.json', json.dumps(target) + '\n')
        if check_target:
            save('metadata.curl', signed_curl_config(origin, credentials, now, 'GET', METADATA_PATH, direct=direct))
        save('create-cluster.sh', '''#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
''' + lock_start + connection_setup + '''# Read BEFORE-CREATE.md. Run after Home is ACTIVE and a UsageBased subscription or trial is available.
if [ -e create-response.json ] || ! mkdir .create-attempt 2>/dev/null; then
  echo 'Submission is on hold because this folder has a response or an attempt record. Check the creation task for the Kafka cluster in the target Console.' >&2
  echo 'Keep this folder. If create-response.json contains the requested cluster name and ID, return it to the wizard operator to resume.' >&2
  exit 1
fi
rm -f create-rejected
''' + (metadata_check(METADATA_CURL + connect, requirements) if check_target else '') + '''SETUP_CURL_STATUS=0
SETUP_HTTP_STATUS=$(''' + curl_command + r''' --write-out '%{http_code}') || SETUP_CURL_STATUS=$?
if [ "$SETUP_CURL_STATUS" -ne 0 ] || [[ "$SETUP_HTTP_STATUS" != 2?? ]]; then
  SETUP_REJECTION="$SETUP_CURL_STATUS:$SETUP_HTTP_STATUS"
  if [[ "$SETUP_HTTP_STATUS" == 403 ]] && [ -f create-response.json ] &&
     grep -Eq '"code"[[:space:]]*:[[:space:]]*"Instance.NoAvailableSubscription"' create-response.json; then
    SETUP_REJECTION=subscription
    printf '%s\n' 'Console reported no available UsageBased subscription. Home ACTIVE does not prove subscription availability. Ask the environment owner to check its subscription or trial in AutoMQ Cloud and wait for Console to refresh the state.' >&2
  fi
  case "$SETUP_REJECTION" in
    5:*|6:*|7:*|22:401|22:403|subscription)
      [ ! -f create-response.json ] || mv create-response.json create-error.json
      printf '%s\n' "$SETUP_REJECTION" > create-rejected
      rmdir .create-attempt
      case "$SETUP_REJECTION" in
        22:401|22:403) echo 'Console rejected the creation request with an authorization error. Ask the sender to verify the Console service account and its cluster creation permission, then request a fresh signed folder.' >&2 ;;
        subscription) : ;; # The subscription remedy is printed above.
        *) echo 'This machine could not establish a connection to Console. Open the same Console URL from this machine to check access, or ask the sender to sign for a machine that can reach Console.' >&2 ;;
      esac
      ;;
    *) echo 'Creation has not been confirmed. Console may already have received the request.' >&2
       echo 'Check the creation task in the target Console. Keep this folder and send any create-response.json to the wizard operator for verification before doing anything else.' >&2 ;;
  esac
  if [ "$SETUP_CURL_STATUS" -eq 0 ]; then exit 1; fi
  exit "$SETUP_CURL_STATUS"
fi
printf '%s\n' 'Response saved to create-response.json. Return it to the wizard operator to check readiness and obtain the Kafka bootstrap address.'
''' + lock_end)
        save('BEFORE-CREATE.md', '''# Before creating the cluster

1. Complete Console installation, initialization and IAM authorization.
2. Wait for Home to show ACTIVE. CMP uploads environment metadata to the Ops Bucket and Home refreshes it asynchronously (about 60 seconds per job in the reviewed code).
3. Verify that this environment has an available UsageBased subscription or trial.
4. Run create-cluster.sh on a machine that can reach the selected Console URL.

If Home remains INSTALLED, check Console initialization, the Ops Bucket policy, environment metadata and Home synchronization. If CMP returns Instance.NoAvailableSubscription, check billing availability before signing and submitting again.
''' + ('\nThe first request is a read-only Console target check. Run this bundle with Bash, curl and Python 3.\n' if check_target else ''))
    except Exception:
        for name in ['request.json', 'request.curl', 'metadata.curl', 'create-target.json', 'create-cluster.sh', 'BEFORE-CREATE.md']:
            (output / name).unlink(missing_ok=True)
        output.rmdir()
        raise
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('console_url')
    parser.add_argument('--request', default='cluster-request.json')
    parser.add_argument('--credentials', default='cmp-credentials.json')
    parser.add_argument('--output', required=True, help='New directory for the signed curl bundle')
    args = parser.parse_args()
    try:
        output = generate_bundle(args.console_url, args.request, args.credentials, args.output)
        print(f'Generated signed curl bundle in {output}.')
        print('On this machine, run the following command if it can reach Console.')
        print(shlex.join(['bash', str((output / 'create-cluster.sh').resolve())]))
        print('See BEFORE-CREATE.md for initialization and subscription requirements.')
    except FileExistsError:
        print('The signing output directory already exists. Keep it so its submission state can be verified. '
              'If it was already used, use its creation receipt to recover. Choose a new output directory '
              'only after confirming that the previous signed request will not be submitted.', file=sys.stderr)
        return 1
    except json.JSONDecodeError:
        print('The signing command could not read a JSON input. Use the cluster request from the original '
              'deployment directory and a valid local CMP service account credentials file. Then sign again. '
              'No creation request was sent by the signing command.', file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError):
        print('The signing command stopped before it could produce a signed request. From the original '
              'deployment directory, use the Console URL without a path or credentials, the reviewed cluster '
              'request JSON and the Console service account credentials file with its actual key values. '
              'Verify that the output location is writable, then sign again.', file=sys.stderr)
        return 1
    return 0

if __name__ == '__main__':
    sys.exit(main())
