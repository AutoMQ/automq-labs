"""Report exclusions once per inventory read. Unknown is not an exclusion."""
from collections import Counter
import ipaddress

from i18n import tr


def inventory(ui, rows, reason, *, unknown=None):
    accepted, reasons = [], Counter()
    unchecked = 0
    for row in rows:
        why = reason(row)
        if why:
            reasons[why] += 1
        else:
            accepted.append(row)
            if unknown and unknown(row):
                unchecked += 1
    if not rows:
        ui.explain(tr('No resources returned. Refresh or go back to check the target.'))
    else:
        ui.explain(tr('Checked {0} · Selectable {1} · Excluded {2}', len(rows), len(accepted), sum(reasons.values())))
        for why, count in reasons.items():
            ui.explain(tr('• {0} · {1}', why, count))
        if unchecked:
            ui.explain(tr('Not yet verified · {0}. Check the selected resource before deployment.', unchecked))
        if not accepted:
            ui.explain(tr('No matches. Refresh after correcting the issue or go back to change the selection.'))
    return accepted


def permits(rule, port):
    proto = rule.get('IpProtocol')
    return proto == '-1' or (proto in ('tcp', '6') and type(rule.get('FromPort')) is int
                              and type(rule.get('ToPort')) is int and rule['FromPort'] <= port <= rule['ToPort'])


def coverage(permissions, port, source):
    """Return (overlap, complete). Never turn a CIDR into proof of a group reference."""
    inbound = [r for r in permissions if permits(r, port)]
    if source.startswith('sg-'):
        matched = any(peer.get('GroupId') == source for r in inbound for peer in r.get('UserIdGroupPairs', []))
        return matched, matched
    target = ipaddress.IPv4Network(source)
    ranges = []
    for rule in inbound:
        for item in rule.get('IpRanges', []):
            try:
                network = ipaddress.IPv4Network(item['CidrIp'])
            except (KeyError, ValueError, TypeError):
                continue
            if network.overlaps(target):
                ranges.append(network)
    return bool(ranges), any(target.subnet_of(net) for net in ipaddress.collapse_addresses(ranges))


def security_groups(ui, rows, vpc, rules, *, single=False):
    """One Console group must suffice. Other workloads may combine partial grants."""
    required = [(port, source) for port, source, *_ in rules]

    def reason(group):
        if group.get('VpcId') != vpc:
            return tr('Outside the selected VPC')
        permissions = group.get('IpPermissions')
        if not isinstance(permissions, list):
            return tr('Inbound rules unavailable · cannot verify')
        matches = [coverage(permissions, *pair) for pair in required]
        if single and not all(complete for _, complete in matches):
            return tr('Does not cover the management source on both TCP 22 and 8080')
        if not any(intersects for intersects, _ in matches):
            return tr('No matching inbound port and source')

    candidates = inventory(ui, rows, reason)
    if not candidates:
        return []
    combined = [rule for group in candidates for rule in group['IpPermissions']]
    missing = [f'TCP {port} · {source}' for port, source in required
               if not coverage(combined, port, source)[1]]
    if missing:
        ui.explain(tr('Even together the verified groups cannot cover {0}. Refresh after a network review or go back.', ', '.join(missing)))
        return []
    if not single and len(candidates) > 1:
        ui.explain(tr('Groups can complement one another. The wizard checks the combined rules after selection.'))
    ui.explain(tr('Review other inbound rules before reuse. Existing access is not narrowed.'))
    return candidates


def subnet_reason(row, vpc, minimum, zones=None):
    if row['VpcId'] != vpc:
        return tr('Outside the selected VPC')
    if row['State'] != 'available' or not row.get('CidrBlock'):
        return tr('Subnet unavailable or no IPv4 range')
    if zones and row['AvailabilityZone'] not in zones:
        return tr('Outside the selected zones')
    free = row.get('AvailableIpAddressCount')
    if type(free) is not int:
        return tr('Free IPv4 count unavailable · cannot verify')
    if free < minimum:
        return tr('Too few free IPv4 addresses for the planned resources')
