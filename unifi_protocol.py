# -*- coding: utf-8 -*-
import time
import json
import ast
import socket
from urllib.parse import urlsplit
from Crypto import Random

import logging
import zlib
try:
    import snappy
    HAS_SNAPPY = True
except ImportError:
    HAS_SNAPPY = False

logger = logging.getLogger('unifi-gateway')

from Crypto.Cipher import AES
from struct import pack, unpack
from binascii import a2b_hex

from tlv import UnifiTLV
from tools import (
    port_speed, link_up,
    mac_string_2_array, ip_string_2_array, netmask_to_cidr,
    uptime, get_hostname, get_if_table, get_network_table,
)

MASTER_KEY = "ba86f2bbe107c7c57eb5f2690775c712"


def encode_inform(config, data, encryption='CBC'):
    iv = Random.new().read(16)
    key = MASTER_KEY

    if config.getboolean('gateway', 'is_adopted'):
        key = config.get('gateway', 'key')
        if config.getboolean('gateway', 'use_aes_gcm'):
            encryption = 'GCM'
        else:
            encryption = 'CBC'

    mac = config.get('gateway', 'lan_mac')

    # Flags: bit 0 = encrypted, bit 1 = zlib, bit 2 = snappy, bit 3 = GCM
    flags = 0x01
    if encryption == 'GCM':
        flags |= 0x08

    if HAS_SNAPPY:
        payload = snappy.compress(data.encode('utf-8'))
        flags |= 0x04
    else:
        payload = zlib.compress(data.encode('utf-8'))
        flags |= 0x02

    encoded_data = b'TNBU'
    encoded_data += pack('>I', 1)
    encoded_data += pack('BBBBBB', *mac_string_2_array(mac))
    encoded_data += pack('>H', flags)
    encoded_data += iv
    encoded_data += pack('>I', 1)

    if encryption == 'GCM':
        encoded_data += pack('>I', len(payload) + 16)
        _aes = AES.new(a2b_hex(key), AES.MODE_GCM, iv)
        _aes.update(encoded_data)
        payload, tag = _aes.encrypt_and_digest(payload)
        payload += tag
    elif encryption == 'CBC':
        pad_len = AES.block_size - (len(payload) % AES.block_size)
        payload += bytes([pad_len]) * pad_len
        payload = AES.new(a2b_hex(key), AES.MODE_CBC, iv).encrypt(payload)
        encoded_data += pack('>I', len(payload))

    encoded_data += payload
    return encoded_data


def decode_inform(config, encoded_data):
    magic = encoded_data[0:4]
    if magic != b'TNBU':
        raise Exception("Missing magic in response: '{}' instead of 'TNBU'".format(magic))

    header = encoded_data[:40]
    flags = unpack('>H', encoded_data[14:16])[0]
    iv = encoded_data[16:32]
    payload_len = unpack('>I', encoded_data[36:40])[0]
    payload = encoded_data[40:(40 + payload_len)]

    flag = {
        'encrypted': bool(flags & 0x01),
        'zlibCompressed': bool(flags & 0x02),
        'SnappyCompression': bool(flags & 0x04),
        'encryptedGCM': bool(flags & 0x08),
    }

    key = MASTER_KEY
    if config.getboolean('gateway', 'is_adopted'):
        key = config.get('gateway', 'key')

    if flag['encrypted']:
        if flag['encryptedGCM']:
            tag = payload[-16:]
            payload = payload[:-16]
            _aes = AES.new(a2b_hex(key), AES.MODE_GCM, iv)
            _aes.update(header)
            payload = _aes.decrypt_and_verify(payload, tag)
        else:
            payload = AES.new(a2b_hex(key), AES.MODE_CBC, iv).decrypt(payload)
            pad_size = payload[-1]
            if pad_size > AES.block_size:
                raise Exception('Response not padded or padding is corrupt')
            payload = payload[:(len(payload) - pad_size)]

    if flag['SnappyCompression']:
        if HAS_SNAPPY:
            payload = snappy.decompress(payload)
        else:
            raise Exception(
                'Response is snappy-compressed but python-snappy is not installed'
            )
    elif flag['zlibCompressed']:
        payload = zlib.decompress(payload)

    return json.loads(payload)


def _resolve_lan_identity(config, dc, lan_if):
    """Get LAN MAC and IP, preferring live data but falling back to config."""
    mac = dc.data.get('macs', {}).get(lan_if)
    if not mac or mac == '00:00:00:00:00:00':  # a remote collector that hasn't reached the router yet
        mac = config.get('gateway', 'lan_mac', fallback='00:00:00:00:00:00')
    ip_info = dc.data.get('ip', {}).get(lan_if, {})
    ip_addr = ip_info.get('address')
    if not ip_addr:
        ip_addr = config.get('gateway', 'lan_ip', fallback='0.0.0.0')
    return mac, ip_addr, ip_info


def _inform_ip(config):
    """{'inform_ip': <controller address>}, or {} when its name can't be resolved right now.

    Without it the controller takes the host from inform_url, and once the device is being adopted
    it rejects (HTTP 400, "invalid inform_ip") anything that isn't an IP address."""
    try:
        host = urlsplit(config.get('gateway', 'url')).hostname
        # IPv4 first: a name can resolve to both
        infos = sorted(socket.getaddrinfo(host, None, type=socket.SOCK_STREAM),
                       key=lambda info: info[0] != socket.AF_INET)
        return {'inform_ip': infos[0][4][0]}
    except (OSError, ValueError, IndexError) as e:
        logger.debug('Cannot resolve the controller address for inform_ip: %s', e)
        return {}


def _create_partial_inform(config, dc):
    ports = ast.literal_eval(config.get('gateway', 'ports'))
    lan_if = [d['ifname'] for d in ports if d['type'].lower() == 'lan'][0]
    mac, ip_addr, _ = _resolve_lan_identity(config, dc, lan_if)

    return json.dumps({
        'hostname': 'UBNT',
        'state': 0,
        'default': True,
        'inform_url': config.get('gateway', 'url'),
        **_inform_ip(config),
        'mac': mac,
        'ip': ip_addr,
        'model': config.get('gateway', 'device'),
        'model_display': config.get('gateway', 'device_display'),
        'version': config.get('gateway', 'firmware'),
        'uptime': uptime(),
    })


# udapi features (and schema versions) a UniFi OS gateway reports. They affect which config sections the
# controller sends, but not strictly: Network 10.6.109 sends some (e.g. firewall/nat) without them being listed.
# For others it logs "UDAPI feature X is defined, but is not supported by firmware".
UDAPI_VERSION_DETAIL = {
    'interfaces': 40,
    'services/dhcpServers': 2,
    'vlans': 1,
    'firewall/settings': 1,
    'services/ntpClient': 1,
    'services/sshServer': 1,
    'services/systemLog': 1,
    'services/lldp': 1,
    'services/upnp': 1,
    'services/igmpProxy': 1,
    'services/dpi': 1,
    'routes/tables': 1,
    'system/users': 1,
    'qos': 1,
    'bridge-firewall': 1,
    'services/discoveryResponder': 1,
}


# Reported on top of those when the collector reports VPN users (data['vpn']): the controller only offers
# WireGuard, and so only has a server to show them under, when the gateway claims it.
UDAPI_VPN_VERSION_DETAIL = {'vpn/wireguard/servers': 7}


# Controller media names by link speed (Mb/s)
MEDIA_BY_SPEED = {10: 'FE', 100: 'FE', 1000: 'GE', 2500: '2.5GE', 10000: '10GE'}


def is_unifi_os_gateway(config):
    """True for UniFi OS gateway models (UXG etc.); False for the classic USG (UGW*) models."""
    return not config.get('gateway', 'device').upper().startswith('UGW')


def _create_complete_inform(config, dc):
    ports = ast.literal_eval(config.get('gateway', 'ports'))
    lan_if = [d['ifname'] for d in ports if d['type'].lower() == 'lan'][0]
    wan_if = [d['ifname'] for d in ports if d['type'].lower() == 'wan'][0]
    mac, ip_addr, ip_info = _resolve_lan_identity(config, dc, lan_if)
    netmask = ip_info.get('netmask', '255.255.255.0')

    hostname = get_hostname()
    if config.has_option('gateway', 'hostname'):
        hostname = config.get('gateway', 'hostname')

    system_stats = dc.data.get('system_stats', {'cpu': '0', 'mem': '0'})

    active_leases = []
    for lease in dc.data.get('dhcp_leases', []):
        entry = {'mac': lease['mac'], 'ip': lease['ip']}
        # UniFi OS gateways report lease expiry (epoch seconds) per lease
        if str(lease.get('expiry', '')).isdigit():
            entry['leaseExpiry'] = int(lease['expiry'])
        if 'hostname' in lease:
            entry['hostname'] = lease['hostname']
        active_leases.append(entry)

    speedtest = dc.data.get('speedtest', {})
    has_speedtest = speedtest.get('download', 0) > 0

    payload = {
        'bootrom_version': 'unknown',
        'cfgversion': config.get('provisioned', 'cfgversion') if config.has_option('provisioned', 'cfgversion') else '',
        'config_network_wan': {'type': 'dhcp'},
        'config_port_table': ports,
        'connect_request_ip': ip_addr,
        'connect_request_port': '36424',
        'default': False,
        'state': 2,
        'discovery_response': False,
        'fw_caps': 3,
        'guest_token': '4C1D46707239C6EB5A2366F505A44A91',
        'has_default_route_distance': True,
        'has_dnsmasq_hostfile_update': True,
        'has_dpi': False,
        'has_eth1': True,
        'has_porta': True,
        'has_ssh_disable': True,
        'has_vti': True,
        'hostname': hostname,
        'inform_url': config.get('gateway', 'url'),
        **_inform_ip(config),
        'ip': ip_addr,
        'ipv4_active_leases': active_leases,
        'isolated': False,
        'locating': config.getboolean('gateway', 'locating') if config.has_option('gateway', 'locating') else False,
        'mac': mac,
        'model': config.get('gateway', 'device'),
        'model_display': config.get('gateway', 'device_display'),
        'netmask': netmask,
        'radius_caps': 1,
        'required_version': '4.0.0',
        'selfrun_beacon': True,
        'serial': mac.replace(':', ''),
        'version': config.get('gateway', 'firmware'),
        'time': int(time.time()),
        'uplink': wan_if,
        'uptime': uptime(),
        'pfor-stats': [],
        'speedtest-status': {
            'latency': int(speedtest.get('ping', 0)),
            'rundate': speedtest.get('lastrun', 0),
            'runtime': 0,
            'status_download': 2 if has_speedtest else 0,
            'status_ping': 2 if speedtest.get('ping', 0) > 0 else 0,
            'status_summary': 2 if has_speedtest else 0,
            'status_upload': 2 if has_speedtest else 0,
            'xput_download': speedtest.get('download', 0),
            'xput_upload': speedtest.get('upload', 0),
        },
        'ddns-status': {'dyndns': []},
        'system-stats': {
            'cpu': system_stats.get('cpu', '0'),
            'mem': system_stats.get('mem', '0'),
            'uptime': str(uptime()),
        },
        'routes': _build_routes(dc, wan_if, lan_if),
        'network_table': get_network_table(dc.data, ports),
        'if_table': get_if_table(dc.data, ports),
    }

    if is_unifi_os_gateway(config):
        # UniFi OS gateways (e.g. UXG = Gateway Lite) need a port_table (port_idx + name=ifname),
        # or the controller finds no port information and sends no interfaces/DHCP config.
        payload['port_table'] = _build_port_table(dc, ports)
        # Without udapi_version.versionDetail the controller sends no udapi config sections.
        payload['udapi_version'] = {'versionDetail': dict(UDAPI_VERSION_DETAIL)}
        if 'vpn' in dc.data:
            payload['udapi_version']['versionDetail'].update(UDAPI_VPN_VERSION_DETAIL)
            payload['vpn'] = dc.data['vpn']  # a plain list of servers, each with its connected `remotes`
        # WAN health: the controller treats a WAN as online when uptime_stats.WAN.uptime > 0
        payload['uptime_stats'] = _build_uptime_stats(config, dc, wan_if)
        isp = config.get('gateway', 'isp_name', fallback='').strip()
        if isp:
            payload['geo_info'] = {'WAN': {'isp_name': isp, 'isp_organization': isp}}

    # Optional raw JSON merged into the inform last (testing / overriding fields)
    payload.update(extra_inform(config))
    return json.dumps(payload)


_extra_inform_cache = {}


def extra_inform(config):
    """The [gateway] extra_inform object, or {} when unset or invalid.

    Parsed once per distinct value. An invalid value is logged once and skipped, so a typo can't make
    every inform fail (which takes the gateway offline in the controller).
    """
    if not config.has_option('gateway', 'extra_inform'):
        return {}
    raw = config.get('gateway', 'extra_inform')
    if raw not in _extra_inform_cache:
        try:
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError('not a JSON object')
        except ValueError as e:
            logger.error('Ignoring [gateway] extra_inform: %s', e)
            value = {}
        _extra_inform_cache[raw] = value
    return _extra_inform_cache[raw]


def _build_mac_table(dc):
    """The connected clients, on the LAN port. UniFi OS gateways report them here: the controller reads the
    USG's network_table host_table for the USG only, and without this shows every client as offline."""
    clients = [(host, 1) for host in dc.data.get('host_table', [])]
    for net in dc.data.get('networks', []):
        clients += [(host, net['vlan']) for host in net.get('host_table', [])]
    traffic = dc.data.get('client_traffic')
    table = []
    for host, vlan in clients:
        entry = {'mac': host['mac'], 'ip': host['ip'], 'vlan': vlan, 'age': host.get('age', 0),
                 'uptime': host.get('uptime', 0), 'static': False}
        if host.get('hostname'):
            entry['hostname'] = host['hostname']
        if traffic is not None:
            # Growing counters, seen from the client: rx = download. The controller turns them into speed and usage.
            counters = traffic.get(host['mac'], {})
            entry['rx_bytes'], entry['tx_bytes'] = int(counters.get('rx', 0)), int(counters.get('tx', 0))
        table.append(entry)
    return table


def _build_port_table(dc, ports):
    """One entry per configured port, with live counters (UniFi OS gateway inform format)."""
    table = []
    ifstat = dc.data.get('ifstat', {})
    for idx, port in enumerate(ports, start=1):
        ifname = port['ifname']
        st = ifstat.get(ifname, {})
        speed = port_speed(dc.data, port)
        entry = {
            'port_idx': int(port.get('port_idx', idx)),
            'name': ifname,
            'ifname': ifname,
            'media': port.get('media') or MEDIA_BY_SPEED.get(speed, 'GE'),
            'speed': speed,
            'full_duplex': True,
            'up': (ifname in dc.data.get('ip', {}) or bool(st)) and link_up(dc.data, ifname),
            'enable': True,
            'is_uplink': port['type'].lower() == 'wan',
            # the collector's MAC: already normalized, and a port's configured "mac" wins there
            'mac': dc.data.get('macs', {}).get(ifname, '00:00:00:00:00:00'),
        }
        if port['type'].lower() == 'lan':
            entry['mac_table'] = _build_mac_table(dc)
        ipv6 = [a.split('/')[0] for a in dc.data.get('ip', {}).get(ifname, {}).get('ipv6', [])]
        if ipv6:
            entry['ipv6'] = ipv6
        for k in ('rx_bytes', 'tx_bytes', 'rx_packets', 'tx_packets', 'rx_errors', 'tx_errors',
                  'rx_dropped', 'tx_dropped', 'rx_multicast'):
            if k in st:
                entry[k] = int(st[k])
        # Live throughput: the controller reads bytes/s (*_bytes-r) and bits/s (*_rate) from here
        rx, tx = int(st.get('rx_bps', 0)), int(st.get('tx_bps', 0))  # collector rates are bytes/s
        entry.update({'rx_bytes-r': rx, 'tx_bytes-r': tx, 'bytes-r': rx + tx,
                      'rx_rate': rx * 8, 'tx_rate': tx * 8})
        table.append(entry)
    return table


def _build_uptime_stats(config, dc, wan_if):
    """WAN health in the UniFi OS gateway format: uptime, availability and latency per WAN."""
    # A collector may ping something else by default
    target = dc.data.get('ping_target') or config.get('gateway', 'ping_target', fallback='ping.ubnt.com')
    has_ip = bool(dc.data.get('ip', {}).get(wan_if, {}).get('address'))
    latency = dc.data.get('latency') or 0
    reachable = has_ip and latency > 0
    # Packet loss in percent, from collectors that measure it
    loss = min(100, max(0, dc.data.get('wan_loss') or 0))
    monitor = {'target': target, 'type': 'icmp',
               'availability': round(100 - loss, 1) if reachable else 0,
               'latency_average': round(latency)}
    # The controller reads the WAN's latency/availability from the FIRST alerting_monitors entry (the UI shows
    # "Connection: Failed" without it); the name notwithstanding, real gateways list their monitors there.
    return {'WAN': {
        'uptime': uptime() if has_ip else 0,
        'availability': monitor['availability'],
        'latency_average': monitor['latency_average'],
        'time_period': 300,
        'monitors': [monitor],
        'alerting_monitors': [dict(monitor)],
    }}


def _build_routes(dc, wan_if, lan_if):
    routes = []
    wan_gw = dc.data.get('ip', {}).get(wan_if, {}).get('gateway')
    if wan_gw:
        routes.append({
            'nh': [{'intf': wan_if, 'metric': '1/0', 't': 'S>*', 'via': wan_gw}],
            'pfx': '0.0.0.0/0',
        })

    lan_ip = dc.data.get('ip', {}).get(lan_if, {})
    if lan_ip.get('address') and lan_ip.get('netmask'):
        routes.append({
            'nh': [{'intf': lan_if, 't': 'C>*'}],
            'pfx': '%s/%s' % (lan_ip['address'], netmask_to_cidr(lan_ip['netmask'])),
        })

    return routes


def create_inform(config, dc):
    if not config.getboolean('gateway', 'is_adopted'):
        return _create_partial_inform(config, dc)
    return _create_complete_inform(config, dc)


def create_broadcast_message(config, index, version=2, command=6):
    lan_mac = config.get('gateway', 'lan_mac')
    lan_ip = config.get('gateway', 'lan_ip')
    firmware = config.get('gateway', 'firmware')
    device = config.get('gateway', 'device')

    platform_name = 'UNIFI-GW'
    if config.has_option('gateway', 'platform'):
        platform_name = config.get('gateway', 'platform')

    tlv = UnifiTLV()
    tlv.add(1, bytearray(mac_string_2_array(lan_mac)))
    tlv.add(2, bytearray(mac_string_2_array(lan_mac) + ip_string_2_array(lan_ip)))
    tlv.add(3, '{}.v{}'.format(device, firmware).encode('ascii'))
    tlv.add(10, pack('!I', uptime()))
    tlv.add(11, platform_name.encode('ascii'))
    tlv.add(12, device.encode('ascii'))
    tlv.add(19, bytearray(mac_string_2_array(lan_mac)))
    tlv.add(18, pack('!I', index))
    tlv.add(21, device.encode('ascii'))
    tlv.add(27, firmware.encode('ascii'))
    tlv.add(22, firmware.encode('ascii'))
    return tlv.get(version=version, command=command)
