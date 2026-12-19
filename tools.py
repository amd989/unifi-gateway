# -*- coding: utf-8 -*-
import time
import socket

import psutil


def mac_string_2_array(mac):
    return [int(i, 16) for i in mac.split(':')]


def ip_string_2_array(ip):
    return [int(i) for i in ip.split('.')]


def netmask_to_cidr(netmask):
    return sum(bin(int(x)).count('1') for x in netmask.split('.'))


# A remote collector (e.g. opnsense-api) reports the router's uptime/hostname instead of this host's.
_uptime_fn = None
_hostname_fn = None


def set_host_provider(uptime_fn=None, hostname_fn=None):
    global _uptime_fn, _hostname_fn
    _uptime_fn = uptime_fn
    _hostname_fn = hostname_fn


def uptime():
    if _uptime_fn is not None:
        try:
            return int(_uptime_fn())
        except Exception:
            return 0
    try:
        return int(time.time() - psutil.boot_time())
    except Exception:
        try:
            with open('/proc/uptime', 'r') as f:
                return int(float(f.readline().split()[0]))
        except (IOError, OSError):
            return 0


def get_hostname():
    if _hostname_fn is not None:
        try:
            return _hostname_fn()
        except Exception:
            pass
    return socket.gethostname()


def port_speed(data, port):
    """Port speed in Mb/s: the port's "speed" from the config, else the detected link speed, else 1000."""
    if port.get('speed'):
        return int(port['speed'])
    return int(data.get('link_speeds', {}).get(port['ifname']) or 1000)


def link_up(data, iface):
    """Collectors that can tell (remote ones) report link state in data['link_up']; others are always up."""
    return bool(data.get('link_up', {}).get(iface, True))


def get_if_table(data, ports):
    ports_by_if = {d['ifname']: d for d in ports}
    if_list = [d['ifname'] for d in ports]
    wan_if = [d['ifname'] for d in ports if d['type'].lower() == 'wan'][0]
    if_table = []
    if_data = data.get('ifstat', {})

    for iface, info in if_data.items():
        if iface not in if_list or iface not in data.get('ip', {}):
            continue
        if_entry = {
            'drops': int(info['rx_dropped']) + int(info['tx_dropped']),
            'enable': True,
            'full_duplex': True,
            'ip': data['ip'][iface]['address'],
            'mac': data['macs'][iface],
            'name': iface,
            'netmask': data['ip'][iface]['netmask'],
            'num_port': 1,
            'rx_bytes': info['rx_bytes'],
            'rx_bps': info['rx_bps'],
            'rx_dropped': info['rx_dropped'],
            'rx_errors': info['rx_errors'],
            'rx_multicast': info['rx_multicast'],
            'rx_packets': info['rx_packets'],
            'speed': port_speed(data, ports_by_if[iface]),
            'tx_bytes': info['tx_bytes'],
            'tx_bps': info['tx_bps'],
            'tx_dropped': info['tx_dropped'],
            'tx_errors': info['tx_errors'],
            'tx_packets': info['tx_packets'],
            'up': link_up(data, iface),
            'uptime': uptime(),
        }
        ipv6 = [a.split('/')[0] for a in data['ip'][iface].get('ipv6', [])]
        if ipv6:
            if_entry['ipv6'] = ipv6
        if iface == wan_if:
            if 'gateway' in data['ip'].get(iface, {}):
                if_entry['gateways'] = [data['ip'][iface]['gateway']]
            if_entry['nameservers'] = data.get('nameservers', [])
            if_entry['latency'] = data.get('latency', 0)
            if_entry['speedtest_lastrun'] = data.get('speedtest', {}).get('lastrun', 0)
            if_entry['speedtest_ping'] = data.get('speedtest', {}).get('ping', 0)
            if_entry['speedtest_status'] = 'Idle'
            if_entry['xput_down'] = data.get('speedtest', {}).get('download', 0)
            if_entry['xput_up'] = data.get('speedtest', {}).get('upload', 0)
        if_table.append(if_entry)
    return if_table


def get_network_table(data, ports):
    ports_by_if = {d['ifname']: d for d in ports}
    if_list = [d['ifname'] for d in ports]
    lan_if = [d['ifname'] for d in ports if d['type'].lower() == 'lan'][0]
    wan_if = [d['ifname'] for d in ports if d['type'].lower() == 'wan'][0]
    network_table = []
    # Networks without a port of their own (VLANs), from collectors that find them
    networks = {n['ifname']: n for n in data.get('networks', [])}
    ports_by_if.update(networks)

    for iface in if_list + list(networks):
        if iface not in data.get('ip', {}):
            continue
        net_entry = {
            'address': '%s/%s' % (data['ip'][iface]['address'], netmask_to_cidr(data['ip'][iface]['netmask'])),
            'addresses': [
                '%s/%s' % (data['ip'][iface]['address'], netmask_to_cidr(data['ip'][iface]['netmask']))
            ],
            'autoneg': 'true',
            'duplex': 'full',
            'l1up': 'true' if link_up(data, iface) else 'false',
            'mac': networks[iface]['mac'] if iface in networks else data['macs'][iface],
            'mtu': '1500',
            'name': iface,
            'speed': str(port_speed(data, ports_by_if[iface])),
            'stats': get_net_stats(data, iface),
            'up': 'true' if link_up(data, iface) else 'false',
        }
        # Global IPv6 addresses (collectors that know them, e.g. opnsense-api) follow the IPv4 one
        net_entry['addresses'] += data['ip'][iface].get('ipv6', [])
        if iface == lan_if:
            net_entry['host_table'] = data.get('host_table', [])
            # UniFi OS controllers compare this sum with ipv4_active_leases to decide when to re-pull leases
            net_entry['active_dhcp_lease_count'] = len(data.get('dhcp_leases', [])) - sum(
                n.get('lease_count', 0) for n in networks.values())
        elif iface in networks:
            net_entry['host_table'] = networks[iface].get('host_table', [])
            net_entry['active_dhcp_lease_count'] = networks[iface].get('lease_count', 0)
        elif iface == wan_if:
            if 'gateway' in data['ip'].get(iface, {}):
                net_entry['gateways'] = [data['ip'][iface]['gateway']]
            net_entry['nameservers'] = data.get('nameservers', [])
        network_table.append(net_entry)
    return network_table


def get_net_stats(data, iface):
    if_stat = data.get('ifstat', {}).get(iface, {})
    return {
        'multicast': if_stat.get('rx_multicast', '0'),
        'rx_bps': if_stat.get('rx_bps', 0),
        'rx_bytes': if_stat.get('rx_bytes', '0'),
        'rx_dropped': if_stat.get('rx_dropped', '0'),
        'rx_errors': if_stat.get('rx_errors', '0'),
        'rx_multicast': if_stat.get('rx_multicast', '0'),
        'rx_packets': if_stat.get('rx_packets', '0'),
        'tx_bps': if_stat.get('tx_bps', 0),
        'tx_bytes': if_stat.get('tx_bytes', '0'),
        'tx_dropped': if_stat.get('tx_dropped', '0'),
        'tx_errors': if_stat.get('tx_errors', '0'),
        'tx_packets': if_stat.get('tx_packets', '0'),
    }
