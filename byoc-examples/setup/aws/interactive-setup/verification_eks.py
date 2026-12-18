"""Broker sockets via the verified Kubernetes API. No Pod exec or client upload."""
from ipaddress import IPv4Address
import re
import socket
from urllib.parse import urlsplit

from verification_runners import account, context, read, require, UUID
from verification_wire import Channel

PORTS = {'SASL_SSL': 9112, 'SSL': 9122, 'SASL_PLAINTEXT': 9102, 'PLAINTEXT': 9092}


def projection(fields):
    return 'jsonpath={range .items[*]}' + '{"|"}'.join('{' + field + '}' for field in fields) + '{"\\n"}{end}'


# Project metadata only. Do not capture Pod specs, command lines or environment.
PODS = projection(['.metadata.name', '.metadata.uid', '.status.podIP', '.spec.serviceAccountName',
                   '.metadata.ownerReferences[?(@.controller==true)].kind',
                   '.metadata.ownerReferences[?(@.controller==true)].name',
                   '.status.conditions[?(@.type=="Ready")].status',
                   '.spec.containers[*].ports[*].containerPort', '.metadata.deletionTimestamp'])


class PodRoute:
    def __init__(self, root, info, target):
        from native_private_zone import installed, verify_live
        from verification_flow import original_vars, checked_output, approved_kubeconfig
        account(info, read)
        instance = checked_output(root / 'kafka', 'instance_id')
        require(re.fullmatch('kf-[a-z0-9]+', instance))
        self.root = root
        self.instance = instance
        self.zone = info['private_zone']['name']
        self.bootstrap = instance + '.' + self.zone
        self.release = instance + '-automq-enterprise'
        self.namespace = info['namespace']
        self.account = info['workloads']['cluster']['serviceAccount']
        inputs = original_vars(root, 'kafka')['prepared_compute_specs']
        require(inputs['kubernetes_service_account'] == self.account and
                inputs['kubernetes_namespace'] == self.namespace)
        config = approved_kubeconfig(root, info)
        require(config)
        self.kube, _ = context(info, info['context'], self.namespace, read, config=config)
        require(read(self.kube + ['auth', 'can-i', 'create', 'pods', '--subresource=portforward'],
                     10, text=True).strip() == 'yes')
        zone = installed(root, info)
        require(inputs['dns_zone'] == zone)
        records = verify_live(info, zone, inspect_records=True)
        svc = read(self.kube + ['get', 'service', self.release + '-controller-loadbalancer', '-o', 'json'], 10)
        pods = read(self.kube + ['get', 'pods', '-l', 'app.kubernetes.io/instance=' + self.release,
                                 '-o', PODS], 10, text=True)
        self.bind(svc, pods, records, target['endpoints'])

    def bind(self, svc, pods, records, endpoints):
        meta, spec = svc['metadata'], svc['spec']
        selector = spec['selector']
        require(meta['name'] == self.release + '-controller-loadbalancer' and meta['namespace'] == self.namespace
                and meta['annotations']['meta.helm.sh/release-name'] == self.instance
                and meta['annotations']['meta.helm.sh/release-namespace'] == self.namespace
                and spec['type'] == 'LoadBalancer' and selector['app.kubernetes.io/instance'] == self.release
                and selector['app.kubernetes.io/component'] == 'controller')
        ingress, = svc['status']['loadBalancer']['ingress']
        self.ports = {}
        for protocol, servers in endpoints.items():
            host, port = servers.split(':')
            require(host.lower().rstrip('.') == self.bootstrap and port.isdecimal())
            row, = [r for r in spec['ports'] if r['port'] == int(port) and r['protocol'] == 'TCP']
            require(row['targetPort'] == PORTS[protocol])
            self.ports[protocol] = port
        require(len(set(self.ports.values())) == len(endpoints))
        self.pods, self.hosts = {}, {}
        for line in pods.splitlines():
            pod, uid, address, sa, kind, owner, ready, ports, deleting = line.split('|')
            require(kind == 'StatefulSet' and owner in (self.release + '-controller', self.release + '-broker')
                    and re.fullmatch(re.escape(owner) + '-[0-9]+', pod) and sa == self.account
                    and ready == 'True' and not deleting and re.fullmatch(UUID, uid)
                    and IPv4Address(address).is_private and address not in self.pods
                    and all(str(PORTS[k]) in ports.split() for k in endpoints))
            self.pods[address] = (pod, uid)
            self.hosts[address] = address
        controllers = [ip for ip, (pod, _) in self.pods.items() if pod.startswith(self.release + '-controller-')]
        require(controllers and len({uid for _, uid in self.pods.values()}) == len(self.pods)
                and len({name for name, _ in self.pods.values()}) == len(self.pods))
        self.first = sorted(controllers)[0]
        alias = False
        for row in records:
            name = row['Name'].lower().rstrip('.')
            if name == self.bootstrap:
                require(not alias and row['Type'] == 'CNAME' and len(row['ResourceRecords']) == 1
                        and row['ResourceRecords'][0]['Value'].rstrip('.') == ingress['hostname'].rstrip('.'))
                alias = True
            elif row['Type'] == 'A' and name.endswith('.' + self.zone):
                entry, = row['ResourceRecords']
                address = entry['Value']
                if address in self.pods:
                    require(name not in self.hosts)
                    self.hosts[name] = address
        require(alias)

    def resolve(self, protocol, endpoint, initial):
        name, port = endpoint.split(':')
        host = name.lower().rstrip('.')
        if initial:
            require(host == self.bootstrap and port == self.ports[protocol])
            address = self.first
        else:
            require(port == str(PORTS[protocol]) and host in self.hosts)
            address = self.hosts[host]
        return self.pods[address]

    def connections(self, stack, protocol, identity):
        from final_deployment import forward_console_process
        from verification_local import tls_context
        tls = tls_context(identity) if protocol.endswith('SSL') else None
        channels, mapped = {}, set()

        def dial(endpoint, left):
            if endpoint in channels:
                require(endpoint.split(':')[0].lower().rstrip('.') != self.bootstrap)
                return channels[endpoint]
            initial = not channels
            pod, uid = self.resolve(protocol, endpoint, initial)
            if not initial:
                require(uid not in mapped)
                mapped.add(uid)
            port = PORTS[protocol]
            command = self.kube + ['port-forward', '--address', '127.0.0.1', 'pod/' + pod, '0:' + str(port)]
            url, child = stack.enter_context(forward_console_process(
                self.root, command, None, ready=rb'^Forwarding from 127[.]0[.]0[.]1:(\d+) -> ' +
                str(port).encode() + rb'\b', guarded=True))
            require(child.poll() is None and urlsplit(url).hostname == '127.0.0.1')
            raw = stack.enter_context(socket.create_connection(('127.0.0.1', urlsplit(url).port), left()))
            actual = read(self.kube + ['get', 'pod', pod, '-o', 'jsonpath={.metadata.uid}'], left(), text=True)
            require(child.poll() is None and actual == uid)
            raw.settimeout(left())
            stream = stack.enter_context(tls.wrap_socket(raw, server_hostname=endpoint.split(':')[0])) if tls else raw
            channel = Channel(stream)
            if 'mechanism' in identity:
                require(identity['mechanism'].startswith('SCRAM-'))
                channel.authenticate(identity, left)
            channels[endpoint] = channel
            return channel

        return dial
