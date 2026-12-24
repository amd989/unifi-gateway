# -*- coding: utf-8 -*-
"""Tests for the remote MikroTik RouterOS collector (platform = routeros).

Addresses and MACs are documentation values (RFC 5737, locally administered MACs); the response shapes follow
an RB5009 on RouterOS 7.25."""
import configparser
import copy
import ipaddress
import json
import logging
import pathlib
import re

import pytest

import tools
from collectors import create_collector
from collectors.remote import RemoteApiError, RemoteHttpClient
from collectors.routeros import RouterOSCollector, make_client, parse_duration, parse_rate
from unifi_protocol import _build_uptime_stats

WAN_MAC = '02:00:00:00:00:08'
LAN_MAC = '02:00:00:00:00:0b'

GET = {
    '/rest/interface': [
        {'name': 'ether1', 'type': 'ether', 'mac-address': '02:00:00:00:00:01', 'running': 'true',
         'disabled': 'false', 'rx-byte': '10', 'tx-byte': '20'},
        {'name': 'ether8-wan', 'type': 'ether', 'mac-address': WAN_MAC.upper(), 'running': 'true',
         'disabled': 'false', 'rx-byte': '5000', 'tx-byte': '7000', 'rx-packet': '50', 'tx-packet': '70',
         'rx-error': '1', 'tx-error': '0', 'rx-drop': '2', 'tx-drop': '3'},
        {'name': 'bridge', 'type': 'bridge', 'mac-address': LAN_MAC.upper(), 'running': 'true',
         'disabled': 'false', 'rx-byte': '1000', 'tx-byte': '2000'},
        {'name': 'vlan20', 'type': 'vlan', 'mac-address': LAN_MAC.upper(), 'running': 'false',
         'disabled': 'false', 'rx-byte': '0', 'tx-byte': '0'},
        {'name': 'wg-office', 'type': 'wg', 'running': 'true', 'disabled': 'false'},
    ],
    '/rest/ip/address': [
        {'address': '192.0.2.1/24', 'interface': 'bridge', 'disabled': 'false', 'invalid': 'false'},
        {'address': '203.0.113.84/20', 'interface': 'ether8-wan', 'disabled': 'false', 'invalid': 'false'},
        {'address': '198.51.100.1/24', 'interface': 'vlan20', 'disabled': 'true', 'invalid': 'false'},
    ],
    # Both defaults are active; only the main table's is the WAN's
    '/rest/ip/route': [
        {'dst-address': '0.0.0.0/0', 'gateway': 'wg-office', 'immediate-gw': 'wg-office',
         'routing-table': 'via-office', 'active': 'true'},
        {'dst-address': '0.0.0.0/0', 'gateway': '203.0.113.1', 'immediate-gw': '203.0.113.1%ether8-wan',
         'routing-table': 'main', 'active': 'true'},
    ],
    '/rest/ip/dns': {'servers': '', 'dynamic-servers': '198.51.100.53,198.51.100.54'},
    '/rest/ip/dhcp-server/lease': [
        {'mac-address': '02:00:00:00:01:01', 'address': '192.0.2.143', 'host-name': 'tv',
         'expires-after': '23h59m12s', 'status': 'bound'},
        {'mac-address': '02:00:00:00:01:02', 'address': '192.0.2.98', 'expires-after': '1d', 'status': 'bound'},
        {'mac-address': '02:00:00:00:01:03', 'address': '192.0.2.99', 'status': 'waiting'},
    ],
    '/rest/ip/arp': [
        {'address': '192.0.2.143', 'mac-address': '02:00:00:00:01:01', 'interface': 'bridge', 'complete': 'true'},
        {'address': '192.0.2.200', 'interface': 'bridge', 'status': 'failed'},
        {'address': '203.0.113.1', 'mac-address': '02:00:00:00:02:01', 'interface': 'ether8-wan',
         'complete': 'true'},
    ],
    '/rest/system/resource': {'uptime': '4d56m17s', 'cpu-load': '3', 'total-memory': '1073741824',
                              'free-memory': '805306368', 'board-name': 'RB5009UG+S+', 'version': '7.25.3'},
    '/rest/system/identity': {'name': 'rt-branch'},
}
POST = {
    '/rest/interface/ethernet/monitor': [
        {'name': 'ether8-wan', 'rate': '1Gbps', 'status': 'link-ok', 'full-duplex': 'true'},
    ],
    # RouterOS repeats running totals on every row
    '/rest/ping': [
        {'seq': '0', 'time': '62ms668us', 'avg-rtt': '62ms668us', 'sent': '1', 'received': '1', 'packet-loss': '0'},
        {'seq': '1', 'status': 'timeout', 'sent': '2', 'received': '1', 'packet-loss': '50', 'avg-rtt': '62ms668us'},
        {'seq': '2', 'time': '64ms110us', 'avg-rtt': '63ms389us', 'sent': '3', 'received': '2', 'packet-loss': '33'},
    ],
}


class FakeApi:
    """Stands in for RemoteHttpClient; honours RouterOS query filters (?key=value) like the real API."""

    def __init__(self):
        self.get_responses = copy.deepcopy(GET)
        self.post_responses = copy.deepcopy(POST)
        self.calls = []
        self.down = False
        self.failing = set()
        self.posts = []

    def begin_cycle(self):
        pass

    def _check(self, method, path):
        self.calls.append((method, path))
        if self.down:
            raise RemoteApiError(f'{method} {path}: connection refused', kind='connect')
        if path in self.failing:
            raise RemoteApiError(f'{method} {path}: HTTP 500', status=500)

    def get(self, path, params=None):
        self._check('GET', path)
        if path not in self.get_responses:
            raise RemoteApiError(f'GET {path}: HTTP 404', status=404)
        data = copy.deepcopy(self.get_responses[path])
        if params and isinstance(data, list):
            data = [r for r in data if all(str(r.get(k)) == str(v) for k, v in params.items())]
        return data

    def post(self, path, body=None):
        self._check('POST', path)
        self.posts.append((path, body))
        if path not in self.post_responses:
            raise RemoteApiError(f'POST {path}: HTTP 404', status=404)
        return copy.deepcopy(self.post_responses[path])


@pytest.fixture
def ros_config():
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        'global': {'pid_file': 'test.pid'},
        'gateway': {
            'platform': 'routeros',
            'ports': '[{"ifname":"eth0","name":"LAN","type":"lan","realif":"bridge"},'
                     '{"ifname":"eth1","name":"WAN","type":"wan","realif":"ether8-wan"}]',
            'is_adopted': 'True',
            'firmware': '4.4.57.5578372',
            'device': 'UXG',
            'ping_target': '1.1.1.1',
            'url': 'http://controller:8080/inform',
        },
        'routeros': {'url': 'https://192.0.2.1', 'username': 'unifi-gw', 'password': 'pw'},
        'provisioned': {},
    })
    return cfg


@pytest.fixture
def fake_api(monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(RouterOSCollector, '_make_client', classmethod(lambda cls, config: api))
    yield api
    tools.set_host_provider()


@pytest.fixture
def collector(ros_config, fake_api):
    return create_collector(ros_config)


class TestParsers:

    @pytest.mark.parametrize('text,secs', [
        ('4d56m17s', 4 * 86400 + 56 * 60 + 17),
        ('1w2d3h4m5s', 604800 + 2 * 86400 + 3 * 3600 + 4 * 60 + 5),
        ('23h59m12s', 86352),
        ('62ms668us', 0.062668),
        ('850us', 0.00085),
        ('1s2ms', 1.002),
        ('00:05:00', 300),
        ('2d03:00:01', 2 * 86400 + 3 * 3600 + 1),
        ('', None), (None, None), ('never', None), ('5x', None),
    ])
    def test_duration(self, text, secs):
        assert parse_duration(text) == pytest.approx(secs) if secs is not None else parse_duration(text) is None

    @pytest.mark.parametrize('text,speed', [
        ('1Gbps', 1000), ('2.5Gbps', 2500), ('10Gbps', 10000), ('100Mbps', 100), ('10Mbps', 10),
        ('', 0), (None, 0), ('unknown', 0),
    ])
    def test_rate(self, text, speed):
        assert parse_rate(text) == speed


class TestClient:

    def test_plain_http_needs_allow_http(self, ros_config):
        ros_config.set('routeros', 'url', 'http://192.0.2.1')
        with pytest.raises(ValueError, match='allow_http'):
            make_client(ros_config)
        ros_config.set('routeros', 'allow_http', 'true')
        assert make_client(ros_config).base_url == 'http://192.0.2.1'

    def test_credentials_from_env_and_file(self, ros_config, tmp_path, monkeypatch):
        ros_config.remove_option('routeros', 'password')
        with pytest.raises(ValueError, match='password'):
            make_client(ros_config)
        secret = tmp_path / 'routeros-password'
        secret.write_text('from-file\n')
        monkeypatch.setenv('ROUTEROS_PASSWORD_FILE', str(secret))
        monkeypatch.setenv('ROUTEROS_URL', 'https://192.0.2.9')
        api = make_client(ros_config)
        assert api.base_url == 'https://192.0.2.9'
        assert api._headers['Authorization'] == RemoteHttpClient.basic_auth('unifi-gw', 'from-file')

    def test_cert_pin_validated(self, ros_config):
        ros_config.set('routeros', 'cert_sha256', 'not-a-fingerprint')
        with pytest.raises(ValueError, match='cert_sha256'):
            make_client(ros_config)
        ros_config.set('routeros', 'cert_sha256', 'AB:' * 31 + 'AB')
        assert make_client(ros_config)


    def test_sample_config_loads(self, tmp_path):
        path = pathlib.Path(__file__).parent.parent / 'conf' / 'unifi-gateway.routeros.sample.conf'
        example = re.sub(r'^# (\w+ = )', r'\1', path.read_text(encoding='utf-8'), flags=re.M)  # every option on
        secret = tmp_path / 'pw'
        secret.write_text('pw\n')
        example = example.replace('/run/secrets/routeros-password', str(secret)).replace('AB:CD:...', 'AB:' * 31 + 'AB')
        cfg = configparser.RawConfigParser()    # as unifi_gateway.py reads it: no comments after a value
        cfg.read_string(example)
        client = make_client(cfg)
        assert client.base_url == 'https://192.168.88.1' and client.timeout == 10
        assert [p['ifname'] + p['type'] for p in json.loads(cfg.get('gateway', 'ports'))] == ['eth0lan', 'eth1wan']


class TestCollector:

    def test_factory_selects_routeros(self, collector):
        assert isinstance(collector, RouterOSCollector)

    def test_interfaces_read_once_per_cycle(self, collector, fake_api):
        fake_api.calls.clear()
        collector.update()
        assert fake_api.calls.count(('GET', '/rest/interface')) == 1

    def test_macs_and_lan_identity(self, collector, ros_config):
        assert collector.data['macs'] == {'eth0': LAN_MAC, 'eth1': WAN_MAC}
        assert ros_config.get('gateway', 'lan_mac') == LAN_MAC
        assert ros_config.get('gateway', 'lan_ip') == '192.0.2.1'

    def test_configured_mac_wins_and_is_validated(self, ros_config, fake_api):
        ros_config.set('gateway', 'ports', '[{"ifname":"eth0","name":"LAN","type":"lan","realif":"bridge",'
                                           '"mac":"02-00-00-00-AA-01"}]')
        assert create_collector(ros_config).data['macs'] == {'eth0': '02:00:00:00:aa:01'}
        ros_config.set('gateway', 'ports', '[{"ifname":"eth0","name":"LAN","type":"lan","realif":"bridge",'
                                           '"mac":"nope"}]')
        with pytest.raises(ValueError, match='invalid MAC'):
            create_collector(ros_config)

    def test_macs_filled_once_router_answers(self, ros_config, fake_api):
        fake_api.down = True
        dc = create_collector(ros_config)
        assert dc.data['macs'] == {'eth0': '00:00:00:00:00:00', 'eth1': '00:00:00:00:00:00'}
        assert dc.data['link_up'] == {'eth0': False, 'eth1': False}
        fake_api.down = False
        dc.update()
        assert dc.data['macs'] == {'eth0': LAN_MAC, 'eth1': WAN_MAC}
        assert dc.data['link_up'] == {'eth0': True, 'eth1': True}

    def test_addresses_and_main_table_gateway(self, collector, fake_api):
        ip = collector.data['ip']
        assert ip['eth0'] == {'address': '192.0.2.1', 'netmask': '255.255.255.0'}
        assert ip['eth1'] == {'address': '203.0.113.84', 'netmask': '255.255.240.0', 'gateway': '203.0.113.1'}
        assert collector._get_default_gateway() == '203.0.113.1'

    def test_wan_with_extra_address_for_the_modem(self, collector, fake_api):
        # A static address to reach a bridged modem's web page, listed before the DHCP one (as RouterOS does)
        fake_api.get_responses['/rest/ip/address'].insert(0, {
            'address': '192.168.100.10/24', 'interface': 'ether8-wan', 'disabled': 'false', 'invalid': 'false',
            'dynamic': 'false'})
        fake_api.get_responses['/rest/ip/address'][2]['dynamic'] = 'true'
        collector.update()
        assert collector.data['ip']['eth1'] == {
            'address': '203.0.113.84', 'netmask': '255.255.240.0', 'gateway': '203.0.113.1'}

    def test_address_pick_without_gateway(self):
        rows = [{'address': '192.168.100.10/24', 'dynamic': 'false'}, {'address': '203.0.113.84/20', 'dynamic': 'true'}]
        candidates = [(ipaddress.IPv4Interface(r['address']), r) for r in rows]
        assert str(RouterOSCollector._pick_address(candidates)[0].ip) == '203.0.113.84'   # DHCP-assigned wins
        assert str(RouterOSCollector._pick_address(candidates[:1])[0].ip) == '192.168.100.10'

    def test_vpn_table_default_never_picked(self):
        routes = [{'gateway': '198.51.100.9', 'routing-table': 'via-office', 'active': 'true'},
                  {'gateway': 'pppoe-out1', 'immediate-gw': 'pppoe-out1', 'routing-table': 'main'}]
        assert RouterOSCollector._gateway_from(routes) is None
        assert RouterOSCollector._gateway_from(
            [{'gateway': 'ether1', 'immediate-gw': '203.0.113.1%ether1', 'routing-table': 'main'}]) == '203.0.113.1'

    def test_ifstat_counters_and_rates(self, collector, fake_api):
        st = collector.data['ifstat']['eth1']
        assert st['rx_bytes'] == '5000' and st['tx_bytes'] == '7000'
        assert st['rx_errors'] == '1' and st['rx_dropped'] == '2' and st['tx_dropped'] == '3'
        assert st['rx_bps'] == 0
        wan = next(r for r in fake_api.get_responses['/rest/interface'] if r['name'] == 'ether8-wan')
        wan['rx-byte'], wan['tx-byte'] = '15000', '1000'   # tx counter reset -> 0, not negative
        collector._prev_time -= 10
        collector.update()
        st = collector.data['ifstat']['eth1']
        assert 900 <= st['rx_bps'] <= 1000
        assert st['tx_bps'] == 0

    def test_link_speeds(self, collector, fake_api):
        # bridge has no negotiated rate; only ethernet ports are monitored, in one call
        assert collector.data['link_speeds'] == {'eth1': 1000}
        assert ('/rest/interface/ethernet/monitor', {'numbers': 'ether8-wan', 'once': ''}) in fake_api.posts

    def test_configured_speed_skips_monitor(self, ros_config, fake_api):
        ros_config.set('gateway', 'ports', '[{"ifname":"eth1","name":"WAN","type":"wan","realif":"ether8-wan",'
                                           '"speed":2500}]')
        dc = create_collector(ros_config)
        assert dc.data['link_speeds'] == {'eth1': 2500}
        assert ('POST', '/rest/interface/ethernet/monitor') not in fake_api.calls

    def test_link_state_from_running(self, collector, fake_api):
        wan = next(r for r in fake_api.get_responses['/rest/interface'] if r['name'] == 'ether8-wan')
        wan['running'] = 'false'
        collector.update()
        assert collector.data['link_up'] == {'eth0': True, 'eth1': False}

    def test_leases_bound_only(self, collector):
        leases = {d['mac']: d for d in collector.data['dhcp_leases']}
        assert set(leases) == {'02:00:00:00:01:01', '02:00:00:00:01:02'}
        assert leases['02:00:00:00:01:01']['hostname'] == 'tv'
        assert leases['02:00:00:00:01:01']['ip'] == '192.0.2.143'

    def test_neighbors_lan_only_and_complete(self, collector):
        assert collector._get_neighbors_raw() == [{'mac': '02:00:00:00:01:01', 'ip': '192.0.2.143', 'hostname': 'tv'}]

    def test_failed_cycle_keeps_clients_and_addresses(self, collector, fake_api):
        before_leases = collector.data['dhcp_leases']
        before_ip = collector.data['ip']
        before_neigh = collector._get_neighbors_raw()
        fake_api.failing = {'/rest/ip/address', '/rest/ip/dhcp-server/lease', '/rest/ip/arp'}
        collector._leases = (collector._leases[0], 0)   # force a lease read this cycle
        collector.update()
        assert collector.data['dhcp_leases'] == before_leases
        assert collector.data['ip'] == before_ip
        assert collector._get_neighbors_raw() == before_neigh

    def test_router_uptime_and_hostname(self, collector):
        assert abs(collector._router_uptime() - (4 * 86400 + 56 * 60 + 17)) <= 2
        assert collector._router_hostname() == 'rt-branch'
        # the inform reports the router, not the host the daemon runs on
        assert tools.uptime() == collector._router_uptime()

    def test_system_stats(self, collector):
        assert collector.data['system_stats'] == {'cpu': '3', 'mem': '25'}

    def test_nameservers(self, collector, ros_config):
        assert collector.data['nameservers'] == ['198.51.100.53', '198.51.100.54']
        ros_config.set('routeros', 'nameservers', '192.0.2.1')
        assert collector._get_nameservers() == ['192.0.2.1']

    def test_latency_and_loss_from_router(self, collector, fake_api):
        assert collector.data['latency'] == pytest.approx(63.4)
        assert collector.data['wan_loss'] == 33
        assert ('/rest/ping', {'address': '1.1.1.1', 'count': '10', 'interval': '200ms'}) in fake_api.posts

    def test_stale_router_reports_links_down(self, collector, fake_api):
        fake_api.down = True
        collector._last_ok -= collector.STALE_AFTER + 1
        collector.update()
        assert collector.data['link_up'] == {'eth0': False, 'eth1': False}
        assert collector.data['wan_loss'] is None

    def test_nameservers_never_from_this_host(self, ros_config, fake_api):
        fake_api.get_responses['/rest/ip/dns'] = {'servers': '2001:db8::1', 'dynamic-servers': ''}
        assert create_collector(ros_config).data['nameservers'] == ['192.0.2.1']    # the router's LAN address
        fake_api.down = True
        assert create_collector(ros_config).data['nameservers'] == []

    def test_pppoe_wan(self, ros_config, fake_api, caplog):
        ros_config.set('gateway', 'ports', '[{"ifname":"eth0","name":"LAN","type":"lan","realif":"bridge"},'
                                           '{"ifname":"eth1","name":"WAN","type":"wan","realif":"pppoe-out1"}]')
        fake_api.get_responses['/rest/interface'].append({'name': 'pppoe-out1', 'type': 'pppoe-out', 'running': 'true'})
        fake_api.get_responses['/rest/ip/address'].append(
            {'address': '203.0.113.84/32', 'network': '203.0.113.1', 'interface': 'pppoe-out1'})
        fake_api.get_responses['/rest/ip/route'] = [
            {'dst-address': '0.0.0.0/0', 'gateway': 'pppoe-out1', 'immediate-gw': 'pppoe-out1',
             'routing-table': 'main', 'active': 'true'}]
        with caplog.at_level(logging.WARNING, logger='unifi-gateway'):
            dc = create_collector(ros_config)
            dc.update()
            dc.update()
        assert dc.data['ip']['eth1']['gateway'] == '203.0.113.1'
        assert len([r for r in caplog.records if 'Could not determine MAC for eth1' in r.getMessage()]) == 1

    def test_reports_the_target_it_pings(self, ros_config, fake_api):
        ros_config.remove_option('gateway', 'ping_target')
        dc = create_collector(ros_config)
        pinged = next(body['address'] for path, body in fake_api.posts if path == '/rest/ping')
        assert _build_uptime_stats(ros_config, dc, 'eth1')['WAN']['monitors'][0]['target'] == pinged == '1.1.1.1'
        ros_config.set('gateway', 'ping_target', '9.9.9.9')
        dc.update()
        assert _build_uptime_stats(ros_config, dc, 'eth1')['WAN']['monitors'][0]['target'] == '9.9.9.9'
