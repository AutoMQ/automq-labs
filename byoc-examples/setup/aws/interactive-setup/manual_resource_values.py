"""Local format checks for values supplied by the AWS deployment operator."""
import ipaddress
import re
import unicodedata
from urllib.parse import urlsplit

from core import SetupError
from i18n import tr


def pattern(expression, example):
    def parse(value):
        value = value.strip()
        if not re.fullmatch(expression, value):
            raise SetupError(tr('Check the format and enter a value such as {0}.', example))
        return value
    return parse


def ec2_id(kind):
    examples = {'subnet': 'subnet-0123456789abcdef0', 'sg': 'sg-0123456789abcdef0',
                'ami': 'ami-0123456789abcdef0'}
    return pattern(rf'{kind}-(?:[0-9a-f]{{8}}|[0-9a-f]{{17}})', examples[kind])


def ipv4_cidr(value):
    try:
        return str(ipaddress.IPv4Network(value.strip(), strict=True))
    except ValueError:
        raise SetupError(tr('Enter an IPv4 network address with its prefix length, such as 10.20.1.0/24.')) from None


def integer_at_least(minimum):
    def parse(value):
        if not re.fullmatch(r'[0-9]{1,9}', value.strip()) or int(value) < minimum:
            raise SetupError(tr('Enter a whole number of at least {0}.', minimum))
        return int(value)
    return parse


def nonempty_name(value):
    name = value.strip()
    if not name or name.startswith('-') or any(unicodedata.category(char).startswith('C') for char in name):
        raise SetupError(tr('Enter the complete AWS resource name. Omit surrounding quotes and control characters.'))
    return name


def hosted_zone_id(value):
    zone = value.strip().removeprefix('/hostedzone/')
    if not re.fullmatch(r'Z[A-Z0-9]+', zone):
        raise SetupError(tr('Enter the hosted zone ID that starts with Z. You can paste the ID with its /hostedzone/ prefix.'))
    return zone


def dns_name(value):
    name = value.strip().lower().rstrip('.')
    label = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
    if len(name) > 253 or not re.fullmatch(rf'{label}(?:\.{label})*', name):
        raise SetupError(tr('Enter the DNS name, such as kafka.example.internal.'))
    return name + '.'


def bucket_name(value):
    value = value.strip()
    if not value:
        raise SetupError(tr('The S3 bucket name is required.'),
                         recovery=(tr('Copy the name from the Amazon S3 bucket list and paste it here.'),))
    if value.startswith(('s3://', 'arn:', 'https://', 'http://')):
        raise SetupError(tr('This field needs the bucket name.'),
                         recovery=(tr('Paste only the bucket name, such as kafka-data-example.'),))
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', value) or '..' in value:
        raise SetupError(tr('The S3 bucket name does not match the required format.'),
                         recovery=(tr('Copy the bucket name from Amazon S3. It has 3–63 characters, uses lowercase letters, numbers, periods or hyphens, starts and ends with a letter or number, and contains no consecutive periods.'),))
    return value


def https_endpoint(value):
    endpoint = value.strip()
    try:
        parsed = urlsplit(endpoint)
        if (parsed.scheme == 'https' and parsed.hostname and parsed.port != 0
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and not any(char.isspace() or unicodedata.category(char).startswith('C') for char in endpoint)):
            return endpoint
    except ValueError:
        pass
    raise SetupError(tr('Paste the HTTPS endpoint shown in the workspace details.'))
