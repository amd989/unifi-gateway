"""inform_ip: the controller rejects a device it is adopting (HTTP 400) unless it gets an IP address."""
import json
import socket
from types import SimpleNamespace

import pytest

import unifi_protocol


def _info(family, address):
    return (family, socket.SOCK_STREAM, 6, '', (address, 0))


@pytest.fixture
def config(gateway_config):
    for k, v in {'url': 'http://controller:8080/inform', 'device': 'UGW3', 'device_display': 'USG',
                 'lan_ip': '192.168.1.1', 'lan_mac': '02:00:00:00:00:01'}.items():
        gateway_config.set('gateway', k, v)
    return gateway_config


@pytest.mark.real_inform_ip
def test_name_is_resolved_preferring_ipv4(config, monkeypatch):
    monkeypatch.setattr(unifi_protocol.socket, 'getaddrinfo', lambda host, *a, **k: {
        'controller': [_info(socket.AF_INET6, 'fd00::3'), _info(socket.AF_INET, '172.18.0.3')],
    }[host])
    assert unifi_protocol._inform_ip(config) == {'inform_ip': '172.18.0.3'}


@pytest.mark.real_inform_ip
@pytest.mark.parametrize('url,expected', [
    ('http://192.168.1.10:8080/inform', '192.168.1.10'),
    ('http://[fd00::3]:8080/inform', 'fd00::3'),
])
def test_address_is_passed_through(config, url, expected):
    config.set('gateway', 'url', url)
    assert unifi_protocol._inform_ip(config) == {'inform_ip': expected}


@pytest.mark.real_inform_ip
def test_unresolvable_name_is_left_out(config, monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror('nope')
    monkeypatch.setattr(unifi_protocol.socket, 'getaddrinfo', fail)
    assert unifi_protocol._inform_ip(config) == {}


@pytest.mark.parametrize('build', ['_create_partial_inform', '_create_complete_inform'])
def test_both_informs_carry_it(config, build):
    payload = json.loads(getattr(unifi_protocol, build)(config, SimpleNamespace(data={})))
    assert payload['inform_ip'] == '192.0.2.10'
    assert payload['inform_url'] == 'http://controller:8080/inform'
