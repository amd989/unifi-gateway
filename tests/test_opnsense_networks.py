"""ISP name, WAN packet loss, and OPNsense networks matched to the ones created in UniFi."""
import json

import pytest

import unifi_protocol
from collectors import create_collector
from collectors.opnsense_api import unifi_networks
from tests.test_opnsense_api_collector import api_config, fake_api  # noqa: F401

IOT_HOST = {'mac': '22:22:22:22:22:22', 'ip': '10.0.10.7', 'intf': 'vlan01', 'permanent': False, 'hostname': 'camera'}


def system_cfg(**bridges):
    return json.dumps({'udapi': {'interfaces': [
        {'identification': {'id': 'eth1', 'type': 'ethernet'}, 'addresses': [{'cidr': None, 'version': 'v4'}]},
        *({'identification': {'id': name, 'type': 'bridge'}, 'bridge': {'id': int(name[2:])}, 'addresses': [{'cidr': cidr, 'version': 'v4'}]}
          for name, cidr in bridges.items())]}})


@pytest.fixture
def config(api_config, fake_api):  # noqa: F811
    api_config.set('gateway', 'device', 'UXG')
    api_config.set('gateway', 'ports', '[{"ifname":"eth0","name":"LAN","type":"lan","realif":"lan"},'
                                       '{"ifname":"eth1","name":"WAN","type":"wan","realif":"wan"}]')
    api_config.set('provisioned', 'system_cfg', system_cfg(br0='192.168.1.1/24', br20='10.0.10.1/24'))
    fake_api.responses['/api/diagnostics/interface/get_arp'].append(IOT_HOST)
    fake_api.responses['/api/kea/leases4/search']['rows'].append(
        {'address': '10.0.10.8', 'hwaddr': '33:33:33:33:33:33', 'expire': 1790000000, 'hostname': 'tv', 'state': 0})
    return api_config


def inform(config, collector=None):
    return json.loads(unifi_protocol._create_complete_inform(config, collector or create_collector(config)))


def tables(payload):
    return {n['name']: n for n in payload['network_table']}


def test_hosts_go_to_the_network_with_their_subnet(config):
    payload = inform(config)
    nets = tables(payload)
    assert list(nets) == ['eth0', 'eth1', 'br20']
    assert nets['br20']['address'] == '10.0.10.1/24' and nets['br20']['up'] == 'true'
    assert nets['br20']['mac'] == 'aa:bb:cc:00:00:02'
    assert {h['ip'] for h in nets['br20']['host_table']} == {'10.0.10.7', '10.0.10.8'}
    assert all(h['ip'].startswith('192.168.1.') for h in nets['eth0']['host_table'])
    assert nets['br20']['active_dhcp_lease_count'] == 1
    assert nets['eth0']['active_dhcp_lease_count'] + 1 == len(payload['ipv4_active_leases'])
    assert [p['name'] for p in payload['port_table']] == ['eth0', 'eth1']   # not a physical port
    assert {i['name'] for i in payload['if_table']} == {'eth0', 'eth1'}


def test_gateway_lite_lists_clients_on_the_lan_port_by_vlan(config):
    ports = {p['name']: p for p in inform(config)['port_table']}
    clients = {c['ip']: c for c in ports['eth0']['mac_table']}
    assert clients['10.0.10.7']['vlan'] == 20 and clients['10.0.10.7']['hostname'] == 'camera'
    assert clients['192.168.1.50']['vlan'] == 1 and clients['192.168.1.50']['mac'] == '11:22:33:44:55:66'
    assert len(clients) == len(ports['eth0']['mac_table'])
    assert 'mac_table' not in ports['eth1']


def test_hosts_of_a_network_unifi_does_not_know_stay_on_the_lan(config):
    config.set('provisioned', 'system_cfg', system_cfg(br0='192.168.1.1/24', br30='172.16.0.1/24'))
    nets = tables(inform(config))
    assert list(nets) == ['eth0', 'eth1']
    assert '10.0.10.8' in {h['ip'] for h in nets['eth0']['host_table']}


def test_network_created_later_is_picked_up_without_a_restart(config):
    cfg = config.get('provisioned', 'system_cfg')
    config.remove_option('provisioned', 'system_cfg')
    collector = create_collector(config)
    assert collector.data['networks'] == []
    config.set('provisioned', 'system_cfg', cfg)
    collector.update()
    assert {h['ip'] for h in tables(inform(config, collector))['br20']['host_table']} == {'10.0.10.7', '10.0.10.8'}


def test_hosts_survive_cycles_that_do_not_rebuild_the_table(config):
    collector = create_collector(config)
    collector.update()
    assert len(tables(inform(config, collector))['br20']['host_table']) == 2


def test_network_already_mapped_to_a_port_is_not_repeated(config):
    ports = json.loads(config.get('gateway', 'ports'))
    config.set('gateway', 'ports', json.dumps(ports + [
        {'ifname': 'eth2', 'name': 'IOT', 'type': 'lan2', 'realif': 'opt1'}]))
    assert list(tables(inform(config))) == ['eth0', 'eth1', 'eth2']


def test_network_goes_down_with_a_stale_router(config, fake_api):  # noqa: F811
    collector = create_collector(config)
    fake_api.down = True
    collector._last_ok -= collector.STALE_AFTER + 1
    collector.update()
    assert tables(inform(config, collector))['br20']['up'] == 'false'
    assert collector.data['wan_loss'] is None


@pytest.mark.parametrize('raw', [None, '', '[]', '{"udapi": null}', '{"udapi": {"interfaces": [{}]}}'])
def test_unreadable_controller_config_has_no_networks(raw):
    assert unifi_networks(raw) == {}


@pytest.mark.parametrize('loss,availability', [('0.0 %', 100), ('2.5 %', 97.5), ('100.0 %', 0), ('~', 100)])
def test_packet_loss_lowers_wan_availability(config, fake_api, loss, availability):  # noqa: F811
    fake_api.responses['/api/routes/gateway/status']['items'][1]['loss'] = loss
    wan = inform(config)['uptime_stats']['WAN']
    assert wan['availability'] == wan['alerting_monitors'][0]['availability'] == availability


def test_isp_name_is_optional(config):
    assert 'geo_info' not in inform(config)
    config.set('gateway', 'isp_name', 'Example Fiber')
    assert inform(config)['geo_info']['WAN']['isp_name'] == 'Example Fiber'
