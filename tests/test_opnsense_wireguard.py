"""OPNsense WireGuard peers reported to the controller as VPN users ([opnsense] wireguard)."""
import json
import time

import pytest

import unifi_protocol
from collectors import create_collector
from collectors.opnsense_api import OPNsenseApiError, endpoint_ip, parse_wireguard_map, unifi_wireguard_servers
from tests.test_opnsense_api_collector import api_config, fake_api  # noqa: F401

SHOW = '/api/wireguard/service/show'


def peer(name, ip, status='online', device='wg1', rx=1000, tx=2000, **extra):
    return {'if': device, 'type': 'peer', 'public-key': f'key-{name}', 'name': name, 'peer-status': status,
            'allowed-ips': ip, 'endpoint': '203.0.113.9:40000', 'transfer-rx': rx, 'transfer-tx': tx, **extra}


def system_cfg(*servers):
    return json.dumps({'udapi': {'vpn/wireguard/servers': [
        {'id': str(i), 'port': port, 'enabled': True} for i, port in servers]}})


@pytest.fixture
def wg(api_config, fake_api):  # noqa: F811
    api_config.set('opnsense', 'wireguard', 'wg1')
    api_config.set('provisioned', 'system_cfg', system_cfg((3, 51820), (4, 51999)))
    api_config.set('gateway', 'device', 'UXG')
    fake_api.responses[SHOW] = {'rows': [
        {'if': 'wg1', 'type': 'interface', 'name': 'Home', 'listen-port': '51820', 'status': 'up', 'peer-status': 'offline'},
        peer('phone', '10.0.0.2/32'),
        peer('old laptop', '10.0.0.3/32', 'stale'),
        peer('never', '10.0.0.4/32', 'offline', endpoint='(none)'),
        peer('elsewhere', '10.9.0.2/32', device='wg2'),
    ]}
    return api_config, fake_api


def inform(config, collector):
    return json.loads(unifi_protocol._create_complete_inform(config, collector))


def test_only_online_peers_of_the_mapped_server(wg):
    config, _ = wg
    payload = inform(config, create_collector(config))
    server, = payload['vpn']
    assert (server['id'], server['interface']) == ('/vpn/wireguard/servers/3', 'wgsrv3')
    user, = server['remotes']
    assert (user['name'], user['tunnel_ip'], user['ip']) == ('phone', '10.0.0.2', '203.0.113.9')
    assert (user['rxBytes'], user['txBytes']) == (1000, 2000)
    assert payload['udapi_version']['versionDetail']['vpn/wireguard/servers'] == 7
    assert 'key-' not in json.dumps(payload)


def test_off_by_default(wg):
    config, api = wg
    config.remove_option('opnsense', 'wireguard')
    payload = inform(config, create_collector(config))
    assert 'vpn' not in payload and SHOW not in api.calls
    assert 'vpn/wireguard/servers' not in payload['udapi_version']['versionDetail']


def test_rates_and_uptime_between_cycles(wg, monkeypatch):
    config, api = wg
    collector = create_collector(config)
    api.responses[SHOW]['rows'][1].update({'transfer-rx': 2000, 'transfer-tx': 500})  # tx counter was reset
    real = time.time
    monkeypatch.setattr(time, 'time', lambda: real() + 10)
    collector.update()
    user, = collector.data['vpn'][0]['remotes']
    assert 700 <= user['rxRate'] <= 800 and user['txRate'] == 0
    assert user['uptime'] == 10


def test_a_peer_that_reconnects_starts_a_new_session(wg, monkeypatch):
    config, api = wg
    collector = create_collector(config)
    real = time.time
    for offset, status, expected in ((20, 'stale', None), (40, 'online', 0)):
        monkeypatch.setattr(time, 'time', lambda offset=offset: real() + offset)
        api.responses[SHOW]['rows'][1]['peer-status'] = status
        collector.update()
        assert [u['uptime'] for u in collector.data['vpn'][0]['remotes']] == ([] if expected is None else [expected])


def test_missing_privilege_is_logged_once_and_harmless(wg, caplog):
    config, api = wg
    real_get = api.get

    def get(path, params=None):
        if path == SHOW:
            api.calls.append(path)
            raise OPNsenseApiError(f'GET {path}: HTTP 403', status=403)
        return real_get(path, params)
    api.get = get
    collector = create_collector(config)
    collector.update()
    collector.update()
    assert collector.data['vpn'] == [] and collector.data['macs']
    assert len([r for r in caplog.records if 'WireGuard status privilege' in r.getMessage()]) == 1
    assert api.calls.count(SHOW) == 1   # not asked again every cycle


def test_users_are_dropped_once_the_router_is_stale(wg):
    config, api = wg
    collector = create_collector(config)
    api.down = True
    collector.update()
    assert len(collector.data['vpn'][0]['remotes']) == 1
    collector._last_ok -= collector.STALE_AFTER + 1
    collector.update()
    assert collector.data['vpn'] == []


@pytest.mark.parametrize('row,online', [
    ({'latest-handshake-age': 30}, True), ({'latest-handshake-age': 900}, False),
    ({'latest-handshake': 0}, False), ({'latest-handshake': 1000000 - 20}, True),
])
def test_online_without_peer_status(wg, row, online):
    config, _ = wg
    assert create_collector(config)._peer_online(row, 1000000) is online


def test_no_server_in_unifi_says_what_to_create_then_picks_it_up(wg, caplog):
    config, _ = wg
    config.set('provisioned', 'system_cfg', system_cfg((1, 51999)))
    caplog.set_level('INFO')
    collector = create_collector(config)
    collector.update()
    hints = [r.getMessage() for r in caplog.records if 'has no WireGuard server' in r.getMessage()]
    assert len(hints) == 1
    assert 'port 51820' in hints[0] and 'name "phone", IPv4 address 10.0.0.2' in hints[0]
    payload = inform(config, collector)
    assert payload['vpn'] == []
    assert 'vpn/wireguard/servers' in payload['udapi_version']['versionDetail']   # or UniFi wouldn't offer it

    config.set('provisioned', 'system_cfg', system_cfg((1, 51999), (2, 51820)))
    collector.update()
    assert collector.data['vpn'][0]['id'] == '/vpn/wireguard/servers/2'
    assert collector.data['vpn'][0]['remotes'][0]['name'] == 'phone'


def test_no_hint_before_the_controller_sent_a_config(wg, caplog):
    config, _ = wg
    config.remove_option('provisioned', 'system_cfg')
    assert create_collector(config).data['vpn'] == []
    assert not [r for r in caplog.records if 'WireGuard' in r.getMessage()]


def test_unknown_device_is_named(wg, caplog):
    config, _ = wg
    config.set('opnsense', 'wireguard', 'wg7')
    create_collector(config)
    assert any('no running WireGuard device wg7' in r.getMessage() for r in caplog.records)


def test_explicit_server_number_wins(wg):
    config, _ = wg
    config.set('opnsense', 'wireguard', 'wg1=9')
    assert create_collector(config).data['vpn'][0]['id'] == '/vpn/wireguard/servers/9'


@pytest.mark.parametrize('raw', [None, '', 'firewall {', '[]', '{"udapi": null}', '{"udapi": {"vpn/wireguard/servers": [{}]}}'])
def test_unreadable_controller_config_has_no_servers(raw):
    assert unifi_wireguard_servers(raw) == {}


def test_parsers():
    assert parse_wireguard_map('wg1, WG2=5') == {'wg1': None, 'wg2': '5'}
    assert parse_wireguard_map(None) == {}
    for bad in ('wan', 'wg1=0', 'wg1=x', 'wg1=1,wg2=1', 'wg1,wg1=2'):
        with pytest.raises(ValueError):
            parse_wireguard_map(bad)
    assert endpoint_ip('[2001:db8::9]:51820') == '2001:db8::9'
    assert endpoint_ip('(none)') == ''
