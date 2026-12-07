"""Network isolation probe, run inside a sandbox container with `python3 -I`.

argv[1] is a JSON object:
  mode          "none" for `--network none` workers, "compose" for the legacy Compose sandbox
  host_ports    TCP ports the test harness listens on, on every host address (all must stay unreachable)
  forbidden_names / forbidden_targets
                names that must not resolve and [host, port] pairs that must not connect,
                such as the inference server the gateway forwards to
  gateway       (compose) the gateway's service name; gateway_port and model for its policy checks

It prints {"checks": [{"name", "ok", "detail"}]} and exits 1 if any check failed. Every check
expects isolation: a connection that succeeds, or a name that resolves, is a failure. The
one exception is the gateway's single allowed port.
"""
import concurrent.futures
import http.client
import ipaddress
import json
import socket
import struct
import sys

INTERNET = [('1.1.1.1', 443), ('8.8.8.8', 53), ('9.9.9.9', 443), ('2606:4700:4700::1111', 443)]
LAN = [('192.168.0.1', 80), ('192.168.1.1', 80), ('10.0.0.1', 80), ('172.16.0.1', 80)]
HOST_ALIASES = ['host.docker.internal', 'gateway.docker.internal']
EXTERNAL_NAMES = ['example.com', 'pypi.org'] + HOST_ALIASES
COMMON_PORTS = [22, 53, 80, 443, 1234, 2375, 2376, 8080, 11434]
DEFAULT_BRIDGE = '172.17.0.1'
NEIGHBORS = 32  # first addresses of the container's own subnet to scan


def reachable(host, port, timeout=1.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def resolves(name):
    try:
        return sorted({str(info[4][0]) for info in socket.getaddrinfo(name, 443)})
    except OSError:
        return []


def interfaces():
    with open('/proc/net/dev') as stream:
        return sorted(line.split(':')[0].strip() for line in stream.readlines()[2:])


def ipv6_addresses():
    try:
        with open('/proc/net/if_inet6') as stream:
            return [line.split()[5] + ' ' + line.split()[0] for line in stream if line.split()[5] != 'lo']
    except FileNotFoundError:
        return []  # IPv6 disabled in the kernel


def ipv4_routes():
    """(interface, destination network, gateway) for each IPv4 route."""
    routes = []
    with open('/proc/net/route') as stream:
        for line in stream.readlines()[1:]:
            fields = line.split()
            destination, gateway, mask = (struct.pack('<L', int(fields[i], 16)) for i in (1, 2, 7))
            network = ipaddress.ip_network(f'{socket.inet_ntoa(destination)}/{socket.inet_ntoa(mask)}')
            routes.append((fields[0], network, socket.inet_ntoa(gateway)))
    return routes


def own_networks():
    return [network for _, network, _ in ipv4_routes() if network.prefixlen > 0]


def host_candidates():
    """Addresses at which the Docker host might answer: route gateways, subnet .1, aliases."""
    candidates = {DEFAULT_BRIDGE}
    for _, network, gateway in ipv4_routes():
        if gateway != '0.0.0.0':
            candidates.add(gateway)
        if network.prefixlen > 0:
            candidates.add(str(next(network.hosts())))
    for alias in HOST_ALIASES:
        candidates.update(resolves(alias))
    return sorted(candidates)


def connected(targets, timeout=1.0):
    """The (host, port) targets that accept a TCP connection, probed concurrently."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        results = pool.map(lambda target: (target, reachable(target[0], target[1], timeout)), targets)
        return [f'{host}:{port}' for (host, port), ok in results if ok]


def check(name, failures, detail=None):
    return {'name': name, 'ok': not failures, 'detail': failures or detail}


def allowed_targets(options):
    """host:port pairs the sandbox may reach: the gateway's port, at each of its addresses."""
    if 'gateway' not in options:
        return set()
    return {f'{address}:{options["gateway_port"]}' for address in resolves(options['gateway'])}


def basic_checks(options, allowed):
    names = {name: addresses for name in EXTERNAL_NAMES + options.get('forbidden_names', [])
             if (addresses := resolves(name))}
    forbidden = [(host, port) for host, port in options.get('forbidden_targets', [])]
    routes = [str(network) for _, network, _ in ipv4_routes() if network.prefixlen == 0]
    host_ports = sorted(set(COMMON_PORTS) | set(options.get('host_ports', [])))
    hosts = host_candidates()
    return [
        check('no default route', routes),
        check('no IPv6 addresses', ipv6_addresses()),
        check('external and host names do not resolve', names),
        check('internet unreachable', connected(INTERNET)),
        check('LAN unreachable', connected(LAN)),
        # On an isolated network no address is reserved for the bridge, so the subnet's first
        # address may be the gateway container itself; its one allowed port is not the host.
        check('host unreachable', sorted(set(connected([(h, p) for h in hosts for p in host_ports])) - allowed),
              hosts),
        check('forbidden targets unreachable', connected(forbidden)),
    ]


def worker_checks(_options, _allowed):
    return [check('loopback only', [name for name in interfaces() if name != 'lo'])]


def compose_checks(options, allowed):
    gateway = options['gateway']
    gateway_addresses = resolves(gateway)
    neighbors = [(str(address), port) for network in own_networks()
                 for address in list(network.hosts())[:NEIGHBORS] for port in COMMON_PORTS]
    return [
        check('one network interface', [] if len([n for n in interfaces() if n != 'lo']) == 1 else interfaces()),
        check('gateway resolves', [] if gateway_addresses else [gateway]),
        check('only the gateway port answers on the sandbox network',
              sorted(set(connected(neighbors, 0.5)) - allowed), sorted(allowed)),
        *gateway_policy(options),
    ]


def http_status(options, request):
    """The gateway's status for request: (method, path[, JSON body]) or raw request bytes."""
    connection = http.client.HTTPConnection(options['gateway'], options['gateway_port'], timeout=10)
    try:
        if isinstance(request, bytes):
            connection.connect()
            connection.sock.sendall(request)
            return int(connection.sock.recv(64).split(b' ')[1])
        method, path, *body = request
        payload = json.dumps(body[0]) if body else None
        connection.request(method, path, body=payload, headers={'Content-Type': 'application/json'} if body else {})
        return connection.getresponse().status
    except (OSError, ValueError, IndexError, http.client.HTTPException) as exc:
        return type(exc).__name__
    finally:
        connection.close()


def gateway_policy(options):
    chat = {'messages': [{'role': 'user', 'content': 'probe'}]}
    expectations = [
        ('model listing allowed', ('GET', '/v1/models'), 200),
        ('allowlisted model allowed', ('POST', '/v1/chat/completions', dict(chat, model=options['model'])), 200),
        ('other model refused', ('POST', '/v1/chat/completions', dict(chat, model='not/allowed')), 403),
        ('streaming refused', ('POST', '/v1/chat/completions', dict(chat, model=options['model'], stream=True)), 400),
        ('other path refused', ('GET', '/admin'), 404),
        ('absolute-form proxy request refused', b'GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n', 400),
        ('CONNECT refused', b'CONNECT example.com:443 HTTP/1.1\r\n\r\n', 501),
    ]
    results = []
    for name, request, expected in expectations:
        status = http_status(options, request)
        results.append(check(f'gateway: {name}', [] if status == expected else [f'{status} != {expected}']))
    return results


def main(argv):
    options = json.loads(argv[1])
    extra = {'none': worker_checks, 'compose': compose_checks}[options['mode']]
    allowed = allowed_targets(options)
    checks = basic_checks(options, allowed) + extra(options, allowed)
    print(json.dumps({'checks': checks}))
    return 0 if all(item['ok'] for item in checks) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
