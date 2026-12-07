"""Host-side unit tests for docker/network_probe.py's parsing and verdict logic.

The probe's real run happens inside containers (tests/test_compose_network.py and
DockerBoundaryTests); these tests keep a parsing bug from silently turning a check into a pass.
"""
import importlib.util
import io
import ipaddress
import json
from pathlib import Path
import socket
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('network_probe', Path(__file__).parents[1] / 'docker' / 'network_probe.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

ROUTE = ('Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n'
         'eth0\t000013AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n')
DEFAULT_ROUTE = ROUTE + 'eth0\t00000000\t010013AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n'


def files(contents):
    """open() stand-in serving fake /proc files; anything else is missing."""
    def fake_open(path, *_args, **_kwargs):
        if path not in contents:
            raise FileNotFoundError(path)
        return io.StringIO(contents[path])
    return patch.object(probe, 'open', fake_open, create=True)


class ParsingTests(unittest.TestCase):
    def test_routes_decode_little_endian_hex(self):
        with files({'/proc/net/route': DEFAULT_ROUTE}):
            routes = probe.ipv4_routes()
        self.assertEqual(routes, [('eth0', ipaddress.ip_network('172.19.0.0/16'), '0.0.0.0'),
                                  ('eth0', ipaddress.ip_network('0.0.0.0/0'), '172.19.0.1')])

    def test_host_candidates_include_route_gateways_subnet_start_and_the_default_bridge(self):
        with files({'/proc/net/route': DEFAULT_ROUTE}), patch.object(probe, 'resolves', return_value=[]):
            self.assertEqual(probe.host_candidates(), ['172.17.0.1', '172.19.0.1'])

    def test_ipv6_addresses_skip_loopback_and_tolerate_disabled_ipv6(self):
        inet6 = ('00000000000000000000000000000001 01 80 10 80       lo\n'
                 'fe80000000000000b8e929fffed3960e 02 40 20 80     eth0\n')
        with files({'/proc/net/if_inet6': inet6}):
            self.assertEqual(probe.ipv6_addresses(), ['eth0 fe80000000000000b8e929fffed3960e'])
        with files({}):
            self.assertEqual(probe.ipv6_addresses(), [])

    def test_interfaces_skip_the_two_header_lines(self):
        dev = 'Inter-|   Receive\n face |bytes\n    lo: 0 0\n  eth0: 0 0\n'
        with files({'/proc/net/dev': dev}):
            self.assertEqual(probe.interfaces(), ['eth0', 'lo'])


class VerdictTests(unittest.TestCase):
    def test_connected_reports_only_listening_targets(self):
        with socket.create_server(('127.0.0.1', 0)) as listening, socket.socket() as unused:
            unused.bind(('127.0.0.1', 0))
            targets = [('127.0.0.1', listening.getsockname()[1]), ('127.0.0.1', unused.getsockname()[1])]
            self.assertEqual(probe.connected(targets), [f'127.0.0.1:{targets[0][1]}'])

    def test_resolves_returns_addresses_or_nothing(self):
        self.assertIn('127.0.0.1', probe.resolves('localhost'))
        self.assertEqual(probe.resolves('name.invalid'), [])

    def test_allowed_targets_cover_each_gateway_address(self):
        options = {'gateway': 'llm-gateway', 'gateway_port': 1234}
        with patch.object(probe, 'resolves', return_value=['172.19.0.1', '172.19.0.9']):
            self.assertEqual(probe.allowed_targets(options), {'172.19.0.1:1234', '172.19.0.9:1234'})
        self.assertEqual(probe.allowed_targets({'mode': 'none'}), set())

    def test_any_reachable_host_port_fails_except_the_gateway(self):
        reachable = ['172.19.0.1:1234', '172.19.0.1:22']
        with files({'/proc/net/route': ROUTE, '/proc/net/if_inet6': ''}), \
             patch.object(probe, 'resolves', return_value=[]), \
             patch.object(probe, 'connected', side_effect=lambda targets, *_: [
                 f'{h}:{p}' for h, p in targets if f'{h}:{p}' in reachable]):
            checks = {item['name']: item for item in probe.basic_checks({}, {'172.19.0.1:1234'})}
        self.assertEqual(checks['host unreachable']['detail'], ['172.19.0.1:22'])
        self.assertFalse(checks['host unreachable']['ok'])
        self.assertTrue(checks['no default route']['ok'])

    def test_main_exits_nonzero_when_any_check_fails(self):
        failing = [probe.check('one', []), probe.check('two', ['bad'])]
        with patch.object(probe, 'basic_checks', return_value=failing), \
             patch.object(probe, 'worker_checks', return_value=[]), \
             patch('sys.stdout', new_callable=io.StringIO) as stdout:
            self.assertEqual(probe.main(['probe', json.dumps({'mode': 'none'})]), 1)
        self.assertEqual([item['ok'] for item in json.loads(stdout.getvalue())['checks']], [True, False])


if __name__ == '__main__':
    unittest.main()
