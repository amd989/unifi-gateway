# -*- coding: utf-8 -*-
"""Remote OPNsense collector — reads everything through the OPNsense REST API.

Unlike the other collectors this one does not need to run on the router: it can run in a
container (or on any host) that can reach the OPNsense web GUI. Select it with

    [gateway]
    platform = opnsense-api

    [opnsense]
    api_url = https://192.168.1.1
    api_key = ...
    api_secret = ...

The `realif` of each port in `[gateway] ports` may be the OPNsense device name (igc0, vlan01)
or the interface identifier (wan, lan, opt1).

Endpoints used (all GET, read-only):
    /api/interfaces/overview/interfaces_info/1   devices, MACs, IPv4, gateways, media, counters
    /api/routes/gateway/status                   dpinger latency/loss per gateway
    /api/diagnostics/interface/get_arp           neighbor table
    /api/kea/leases4/search                      Kea DHCPv4 leases
    /api/dnsmasq/leases/search                   Dnsmasq DHCP leases
    /api/dhcpv4/leases/search_lease              ISC DHCPv4 leases (os-isc-dhcp plugin)
    /api/diagnostics/system/system_time          uptime
    /api/diagnostics/system/system_resources     memory
    /api/diagnostics/system/system_information   hostname
    /api/diagnostics/activity/get_activity       CPU (top header), polled less often
    /api/wireguard/service/show                  WireGuard peers (only with the `wireguard` option)
    /api/diagnostics/networkinsight/get_metadata, top/FlowSourceAddrTotals/...
                                                 NetFlow bytes per client (only with the `client_traffic` option)
"""
import ipaddress
import json
import logging
import re
import time

from .remote import (
    RemoteApiError, RemoteCollector, RemoteHttpClient, config_opt, is_real_mac, normalize_fingerprint,
    parse_bool, parse_key_file, parse_verify, read_secret, _read_file,
)

logger = logging.getLogger('unifi-gateway')

SECTION = 'opnsense'

# Kept for callers/tests that caught the old name
OPNsenseApiError = RemoteApiError


def make_client(config):
    """The OPNsense API client from [opnsense] / OPNSENSE_* settings."""
    def opt(key, env=None, default=None):
        return config_opt(config, SECTION, key, env, default)

    url = opt('api_url', 'OPNSENSE_API_URL')
    if not url:
        raise ValueError('[opnsense] api_url (or OPNSENSE_API_URL) is required for platform opnsense-api')
    key = opt('api_key', 'OPNSENSE_API_KEY')
    secret = read_secret(config, SECTION, 'api_secret', 'OPNSENSE_API_SECRET')
    # api_key_file: the apikey.txt OPNsense downloads when the key is created (key=... / secret=... lines),
    # or a Docker secret holding just the key (with api_secret / api_secret_file)
    key_file = opt('api_key_file', 'OPNSENSE_API_KEY_FILE')
    if key_file and not key:
        text = _read_file(key_file, 'the API key file')
        file_key, file_secret = parse_key_file(text)
        if file_key:
            key, secret = file_key, secret or file_secret
        elif '=' not in text and secret:
            key = text
        else:
            raise ValueError(f'{key_file} is not an OPNsense API key file (expected key=... and secret=... lines)')
    if not key or not secret:
        raise ValueError('OPNsense API key and secret are required: OPNSENSE_API_KEY_FILE (the file OPNsense '
                         'downloads), or OPNSENSE_API_KEY with OPNSENSE_API_SECRET / OPNSENSE_API_SECRET_FILE')
    pin_text = opt('cert_sha256', 'OPNSENSE_CERT_SHA256')
    fingerprint = normalize_fingerprint(pin_text) if pin_text else None
    if pin_text and not fingerprint:
        raise ValueError('[opnsense] cert_sha256 / OPNSENSE_CERT_SHA256 is not a SHA-256 fingerprint')
    return RemoteHttpClient(
        url, RemoteHttpClient.basic_auth(key, secret),
        verify=parse_verify(opt('verify_ssl', 'OPNSENSE_VERIFY_SSL', 'true')),
        fingerprint=fingerprint,
        timeout=float(opt('timeout', 'OPNSENSE_TIMEOUT', '10')),
        allow_http=parse_bool(opt('allow_http', 'OPNSENSE_ALLOW_HTTP'), default=False),
        label='OPNsense',
    )


# ── Parsing helpers (pure functions, easy to test) ──────────────────────────

def parse_media_speed(media):
    """'1000baseT <full-duplex>' -> 1000, '2500Base-T' -> 2500, '10Gbase-T' -> 10000."""
    if not media:
        return 0
    m = re.search(r'(\d+(?:\.\d+)?)\s*(G)?base', str(media), re.I)
    if not m:
        return 0
    speed = float(m.group(1)) * (1000 if m.group(2) else 1)
    return int(speed)


def parse_line_rate(text):
    """'10000000000 bit/s' (what OPNsense sends, e.g. for virtual NICs), '1000 Mbit/s' -> Mb/s; else 0."""
    m = re.match(r'\s*(\d+(?:\.\d+)?)\s*([KMG]?)bit', str(text or ''), re.I)
    if not m:
        return 0
    return int(float(m.group(1)) * {'': 1e-6, 'K': 1e-3, 'M': 1, 'G': 1e3}[m.group(2).upper()])


def parse_uptime(text):
    """systemTime uptime ('3 days, 04:12:33' / '04:12:33', any language) -> seconds."""
    if not text:
        return None
    m = re.search(r'(?:(\d+)\D+?)?(\d+):(\d{2}):(\d{2})\s*$', str(text).strip())
    if not m:
        return None
    days = int(m.group(1) or 0)
    return days * 86400 + int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4))


def parse_cpu_from_top(headers):
    """Find 'CPU: ... 96.4% idle' in top headers -> busy percent (int)."""
    for line in headers or []:
        if line.strip().upper().startswith('CPU'):
            m = re.search(r'([\d.]+)%\s*idle', line)
            if m:
                return max(0, min(100, int(round(100 - float(m.group(1))))))
    return None


def parse_ms(value):
    """'12.3 ms' -> 12.3; '~' or garbage -> None."""
    m = re.match(r'\s*([\d.]+)', str(value or ''))
    return float(m.group(1)) if m else None


def _to_int(value):
    try:
        return int(str(value).strip().split()[0])
    except (ValueError, IndexError, TypeError):
        return 0


def _first_ipv4(values):
    for v in values or []:
        try:
            if isinstance(ipaddress.ip_address(str(v).split('/')[0]), ipaddress.IPv4Address):
                return str(v).split('/')[0]
        except ValueError:
            continue
    return None


def _global_ipv6(entries):
    """OPNsense ipv6 entries ({'ipaddr': 'addr/len', ...}) -> global addresses as 'addr/len' (no link-local, no CARP)."""
    out = []
    for e in entries or []:
        cidr = str((e or {}).get('ipaddr') or '')
        if not cidr or e.get('vhid'):
            continue
        try:
            iface = ipaddress.ip_interface(cidr if '/' in cidr else cidr + '/128')
        except ValueError:
            continue
        if iface.version == 6 and iface.ip.is_global:
            out.append(f'{iface.ip}/{iface.network.prefixlen}')
    return out


def _rows(response):
    if isinstance(response, dict):
        return response.get('rows') or []
    if isinstance(response, list):
        return response
    return []


def parse_wireguard_map(text):
    """'wg1, wg2=3' -> {'wg1': None, 'wg2': '3'}: OPNsense WireGuard devices to show in UniFi, each with the
    id of its UniFi server, or None to find it by port. Raises ValueError on anything else."""
    servers = {}
    for item in filter(None, (part.strip() for part in str(text or '').split(','))):
        m = re.fullmatch(r'(wg\d+)(?:\s*=\s*([1-9]\d*))?', item, re.I)
        if not m:
            raise ValueError(f'[opnsense] wireguard / OPNSENSE_WIREGUARD: {item!r} is not like wg1 or wg1=2')
        if m.group(1).lower() in servers or (m.group(2) and m.group(2) in servers.values()):
            raise ValueError(f'[opnsense] wireguard / OPNSENSE_WIREGUARD: {item!r} is used twice')
        servers[m.group(1).lower()] = m.group(2)
    return servers


def unifi_wireguard_servers(system_cfg):
    """{port: id} of the WireGuard servers in the configuration the controller sent (udapi format)."""
    try:
        servers = json.loads(system_cfg)['udapi'].get('vpn/wireguard/servers') or []
        return {int(s['port']): str(s['id']) for s in servers if s.get('enabled', True)}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}


def unifi_networks(system_cfg):
    """{ip_network: (bridge, VLAN)} of the networks in the controller's configuration: 192.168.20.0/24 -> (br20, 20)."""
    networks = {}
    try:
        for iface in json.loads(system_cfg)['udapi'].get('interfaces') or []:
            if iface['identification'].get('type') != 'bridge':
                continue
            for address in iface.get('addresses') or []:
                if address.get('version') == 'v4' and address.get('cidr'):
                    networks[ipaddress.ip_interface(address['cidr']).network] = (
                        iface['identification']['id'], int((iface.get('bridge') or {}).get('id') or 1))
    except (ValueError, KeyError, TypeError, AttributeError):
        logger.debug('No networks readable in the controller configuration')
    return networks


def _row_network(row):
    """The IPv4 network of an OPNsense interface row (its first non-CARP address), or None."""
    for entry in (row or {}).get('ipv4') or []:
        if entry.get('ipaddr') and '/' in entry['ipaddr'] and not entry.get('vhid'):
            try:
                return ipaddress.ip_interface(entry['ipaddr']).network
            except ValueError:
                continue
    return None


def _in_network(ip, network):
    try:
        return ipaddress.ip_address(str(ip)) in network
    except ValueError:
        return False


def endpoint_ip(endpoint):
    """'203.0.113.9:51820' / '[2001:db8::9]:51820' -> the address; '' for '(none)'."""
    host = str(endpoint or '').rpartition(':')[0].strip('[]')
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return ''


class OPNsenseApiCollector(RemoteCollector):

    LEASES_TTL = 30
    RESERVATIONS_TTL = 300
    SYSINFO_TTL = 3600
    WG_ONLINE = 180         # WireGuard renews the handshake of an active peer within this many seconds
    WG_DENIED_RETRY = 300
    TRAFFIC_INTERVAL = 30       # how often to ask whether OPNsense processed new flows (it does every few minutes)
    TRAFFIC_DENIED_RETRY = 300
    TRAFFIC_STALLED = 1800      # no new flows for this long: NetFlow is probably off
    TRAFFIC_SPREAD = 300        # seconds over which newly reported bytes are added to a client's counters
    # Window the totals are read over. A flow is only recorded when it ends, or after NetFlow's active timeout
    # (30 minutes by default), and then counts towards the time it ran: the window must reach back further than that.
    # OPNsense keeps 5-minute totals for an hour.
    TRAFFIC_WINDOW = (2400, 3000)

    def __init__(self, config):
        self.config = config
        self.api = self._make_client(config)
        self._ifrows = []
        self._ifrows_time = 0   # when _ifrows was read; rates are measured between these
        self._dhcp_backend = None
        self._leases_cache = ([], 0)
        self._reservation_names = ({}, 0)
        self._gw_status = []
        self._cpu = None
        self._cpu_time = 0
        self._boot_time = None
        self._hostname = None
        self._hostname_time = 0
        self._identity_error_logged = False
        self._wg_servers = parse_wireguard_map(self.opt('wireguard', 'OPNSENSE_WIREGUARD'))
        self._wg_peers = {}     # (device, public key) -> when first seen online, last counters and their time
        self._wg_retry = 0
        self._wg_hinted = set()     # devices we already said have no server in UniFi
        self._traffic = parse_bool(self.opt('client_traffic', 'OPNSENSE_CLIENT_TRAFFIC'))
        self._traffic_next = 0
        self._traffic_denied = False
        self._traffic_stalled = False
        self._traffic_sync = (None, time.time())    # OPNsense's last_sync, when it last changed
        self._traffic_start = None  # start of the window the totals are read over
        self._traffic_totals = {}   # device -> {(client IP, direction): bytes in that window}
        self._traffic_pending = {}  # client IP -> {'rx'|'tx': [bytes still to add, bytes per second]}
        self._traffic_time = time.time()
        self._unifi_cfg = (None, {}, {})    # system_cfg, its WireGuard servers, its networks
        self._networks = []     # further UniFi networks found on OPNsense, as port-like dicts
        super().__init__(config)

    def _fill_lan_identity(self):
        """Default lan_ip/lan_mac (the controller's identity for this gateway) to OPNsense's first LAN port."""
        lan = next((p for p in self.ports if p['type'].lower().startswith('lan')), None)
        if lan is None:
            return
        mac = self.data.get('macs', {}).get(lan['ifname'])
        if not is_real_mac(self.config.get('gateway', 'lan_mac', fallback='')) and is_real_mac(mac):
            self.config.set('gateway', 'lan_mac', mac)
            logger.info('lan_mac not set, using the OPNsense %s MAC %s', lan['realif'], mac)
        ip = self.data.get('ip', {}).get(lan['ifname'], {}).get('address')
        if not self.config.get('gateway', 'lan_ip', fallback='').strip() and ip:
            self.config.set('gateway', 'lan_ip', ip)
            logger.info('lan_ip not set, using the OPNsense %s address %s', lan['realif'], ip)
        if is_real_mac(self.config.get('gateway', 'lan_mac', fallback='')):
            self._identity_error_logged = False
        elif not self._identity_error_logged and not self.stale:
            # OPNsense answered but has no usable MAC for the LAN port: retrying won't help
            logger.error('Could not determine the LAN MAC from the OPNsense API; set lan_mac / UNIFI_GW_LAN_MAC')
            self._identity_error_logged = True

    # ── Config / client ──────────────────────────────────────────────────

    def opt(self, key, env=None, default=None):
        return config_opt(self.config, SECTION, key, env, default)

    @classmethod
    def _make_client(cls, config):
        return make_client(config)

    def _safe_get(self, path, params=None, quiet=False, probe=False):
        try:
            return self.api.get(path, params)
        except RemoteApiError as e:
            if e.kind == 'down':
                logger.debug('OPNsense API: %s', e)
            elif probe and e.status in (403, 404):
                # auto-detecting: an endpoint we're not allowed to (or can't) use just isn't the one
                logger.debug('OPNsense API: %s (skipped while auto-detecting)', e)
            elif e.status == 401:
                logger.error('OPNsense API: %s - check the API key and secret', e)
            elif e.status == 403:
                logger.error('OPNsense API: %s - the API user lacks the privilege for this page '
                             '(step 1 of https://github.com/amd989/unifi-gateway/wiki/OPNsense-with-Docker)', e)
            elif e.kind == 'tls':
                logger.error('OPNsense API: %s - check the certificate settings (cert_sha256 / verify_ssl)', e)
            elif e.kind == 'redirect':
                logger.error('OPNsense API: %s - point api_url at the final address', e)
            else:
                # once the outage has been reported, don't repeat it every cycle
                (logger.debug if quiet or self._stale_logged else logger.warning)('OPNsense API: %s', e)
            return None

    # ── Cycle ────────────────────────────────────────────────────────────

    def _refresh(self):
        """One round of per-cycle calls; True if OPNsense answered."""
        self.api.begin_cycle()
        ok = self._fetch_interfaces()
        if ok:
            self._match_networks()
        self._refresh_uptime()
        self._gw_status = (self._safe_get('/api/routes/gateway/status') or {}).get('items', []) or []
        return ok

    def _port_link_up(self, port):
        row = self._row_for(port['realif'])
        if row is None:
            return False
        status = str(row.get('status') or 'up').strip().lower()
        return status not in ('down', 'no carrier', 'no_carrier')

    def update(self):
        super().update()
        self.data['networks'] = self._networks
        for net in self._networks:
            self.data['link_up'][net['ifname']] = not self.stale and self._port_link_up(net)
        self.data['wan_loss'] = None if self.stale else parse_ms((self._wan_gateway_status() or {}).get('loss'))
        if self._wg_servers:
            self._update_vpn()
        if self._traffic:
            self._update_traffic()

    def _read_unifi_cfg(self):
        raw = self.config.get('provisioned', 'system_cfg', fallback=None)
        if raw != self._unifi_cfg[0]:
            self._unifi_cfg = (raw, unifi_wireguard_servers(raw), unifi_networks(raw))
        return self._unifi_cfg

    # ── Networks ─────────────────────────────────────────────────────────

    def _match_networks(self):
        """Networks created in UniFi beyond the configured ports, found on OPNsense by their subnet."""
        unifi = self._read_unifi_cfg()[2]
        used = [self._row_for(p['realif']) for p in self.ports]
        networks = []
        for row in self._ifrows:
            network = _row_network(row)
            if network in unifi and row not in used:
                networks.append({'ifname': unifi[network][0], 'vlan': unifi[network][1], 'type': 'network', 'realif': row['device'],
                                 'mac': str(row.get('macaddr') or '').split(' ')[0].lower(), 'network': network})
        if [(n['ifname'], n['vlan'], n['realif'], n['network']) for n in networks] != \
                [(n['ifname'], n['vlan'], n['realif'], n['network']) for n in self._networks]:
            for net in networks:
                logger.info('Showing OPNsense %s (%s) as network %s in UniFi',
                            net['realif'], net['network'], net['ifname'])
            self._networks = networks
            self.updated.pop('host_table', None)  # sort the hosts again now, not in up to 2 minutes

    def _build_host_table(self):
        """The LAN's hosts; those in another matched network go to that network's own `host_table`."""
        hosts = super()._build_host_table()
        leases = self.data.get('dhcp_leases', [])
        for net in self._networks:
            net['host_table'] = [h for h in hosts if _in_network(h['ip'], net['network'])]
            net['lease_count'] = sum(_in_network(lease['ip'], net['network']) for lease in leases)
            hosts = [h for h in hosts if not _in_network(h['ip'], net['network'])]
        return hosts

    # ── Client traffic ───────────────────────────────────────────────────

    def _update_traffic(self):
        """data['client_traffic']: {MAC: {'rx': bytes, 'tx': bytes}}, growing counters of what each client downloaded
        and uploaded through OPNsense since we started, from its NetFlow totals."""
        self.data.setdefault('client_traffic', {})
        now = time.time()
        self._release_traffic(now)
        if self.stale or now < self._traffic_next:
            return
        self._traffic_next = now + self.TRAFFIC_INTERVAL
        try:
            self._read_traffic(now)
        except RemoteApiError as e:
            if e.status in (403, 404):
                if not self._traffic_denied:
                    logger.error('OPNsense API: %s - no client traffic: the API user needs the "Diagnostics: Network '
                                 'Insight" privilege (https://github.com/amd989/unifi-gateway/wiki/OPNsense-Networks-VPN-and-Traffic)', e)
                self._traffic_denied = True
                self._traffic_next = now + self.TRAFFIC_DENIED_RETRY
            else:
                logger.debug('OPNsense API: %s', e)
            return
        self._traffic_denied = False

    def _read_traffic(self, now):
        """Queue the bytes added to OPNsense's totals since the last read."""
        base = '/api/diagnostics/networkinsight'
        meta = self.api.get(f'{base}/get_metadata')
        sync = _to_int(meta.get('last_sync')) if isinstance(meta, dict) else 0
        if not sync or sync == self._traffic_sync[0]:
            if now - self._traffic_sync[1] > self.TRAFFIC_STALLED and not self._traffic_stalled:
                logger.warning('OPNsense has recorded no NetFlow data for %d minutes, so clients show no traffic: check '
                               'Reporting -> NetFlow (interfaces, "Capture local")', self.TRAFFIC_STALLED // 60)
                self._traffic_stalled = True
            return
        keep, limit = self.TRAFFIC_WINDOW
        # `sync` is OPNsense's clock: ours may differ
        start = previous = self._traffic_start
        if start is None or not keep <= sync - start <= limit:
            start = (sync - keep) // 300 * 300
        # Read everything before counting anything, so a failed request can't count bytes twice
        totals = self._traffic_window(base, start, sync)
        if previous is None or not 0 <= sync - previous < 3300:
            compare = None  # first read, or OPNsense no longer has 5-minute totals that far back
        elif previous == start:
            compare = totals
        else:
            compare = self._traffic_window(base, previous, sync)    # a later window has smaller totals
        if compare is not None:
            for device in compare.keys() & self._traffic_totals.keys():
                before = self._traffic_totals[device]
                for (ip, direction), total in compare[device].items():
                    self._queue_traffic(ip, direction, total - before.get((ip, direction), 0))
        self._traffic_totals, self._traffic_start = totals, start
        self._traffic_sync = (sync, now)
        self._traffic_stalled = False

    def _traffic_window(self, base, start, sync):
        """{device: {(client IP, 'rx'|'tx'): bytes}} of the LAN side since `start`."""
        totals = {}
        for port in self.ports + self._networks:
            row = self._row_for(port['realif'])
            if row is None or port['type'].lower() == 'wan':
                continue
            device = totals.setdefault(row['device'], {})
            # `in` entered OPNsense from this network: src_addr is the client, uploading.
            # For `out`, OPNsense stores the destination as src_addr: the client, downloading.
            for rec in _rows(self.api.get(
                    f'{base}/top/FlowSourceAddrTotals/{start}/{sync + 600}/src_addr,direction/octets/5000',
                    {'filter_field': 'if', 'filter_value': row['device']})):
                direction = {'in': 'tx', 'out': 'rx'}.get(rec.get('direction'))
                if direction and rec.get('src_addr'):
                    device[(rec['src_addr'], direction)] = float(rec.get('total') or 0)
        return totals

    def _queue_traffic(self, ip, direction, added):
        if added <= 0:
            return
        pending = self._traffic_pending.setdefault(ip, {}).setdefault(direction, [0, 0])
        pending[0] += added
        # OPNsense reports in lumps minutes apart; adding a lump at once would show as a burst of speed
        pending[1] = pending[0] / self.TRAFFIC_SPREAD

    def _release_traffic(self, now):
        elapsed, self._traffic_time = max(0, now - self._traffic_time), now
        hosts = list(self.data.get('host_table', []))
        for net in self._networks:
            hosts += net.get('host_table', [])
        macs = {h['ip']: h['mac'] for h in hosts}
        for ip, directions in list(self._traffic_pending.items()):
            for direction, pending in list(directions.items()):
                amount = min(pending[0], pending[1] * elapsed)
                pending[0] -= amount
                if pending[0] < 1:
                    del directions[direction]
                if ip in macs:  # per MAC: an address can move to another client
                    counters = self.data['client_traffic'].setdefault(macs[ip], {'rx': 0, 'tx': 0})
                    counters[direction] += amount
            if not directions:
                del self._traffic_pending[ip]

    # ── WireGuard ────────────────────────────────────────────────────────

    def _update_vpn(self):
        """data['vpn']: the peers online now, per UniFi WireGuard server, as the controller expects them."""
        if self.stale:
            self.data['vpn'] = []
            self._wg_peers = {}
            return
        self.data.setdefault('vpn', [])
        if time.time() < self._wg_retry:
            return
        try:
            resp = self.api.get('/api/wireguard/service/show')
        except RemoteApiError as e:
            if e.status in (403, 404):
                if not self._wg_retry:
                    logger.error('OPNsense API: %s - no VPN status: the API user needs the WireGuard status '
                                 'privilege (https://github.com/amd989/unifi-gateway/wiki/OPNsense-Networks-VPN-and-Traffic)', e)
                self._wg_retry = time.time() + self.WG_DENIED_RETRY
                self.data['vpn'] = []
            else:
                logger.debug('OPNsense API: %s', e)  # keep the last list; an outage ends in `stale`
            return
        self._wg_retry = 0
        rows = _rows(resp)
        servers = self._match_vpn_servers(rows)
        remotes = self._online_peers(rows, servers, time.time())
        self.data['vpn'] = [{'id': f'/vpn/wireguard/servers/{number}', 'interface': f'wgsrv{number}',
                             'remotes': remotes.get(device, [])} for device, number in servers.items()]

    def _match_vpn_servers(self, rows):
        """{device: UniFi server id}: as configured, else the UniFi server with the same port."""
        raw = self._read_unifi_cfg()[0]
        ports = {str(r.get('if') or '').lower(): _to_int(r.get('listen-port'))
                 for r in rows if r.get('type') == 'interface'}
        matched = {}
        for device, number in self._wg_servers.items():
            number = number or self._unifi_cfg[1].get(ports.get(device))
            if number:
                matched[device] = number
                if device in self._wg_hinted:
                    logger.info('Showing the users of %s under WireGuard server %s in UniFi', device, number)
                    self._wg_hinted.discard(device)
            elif raw and device not in self._wg_hinted:  # no config from the controller yet: too early to tell
                self._wg_hinted.add(device)
                self._log_vpn_hint(device, ports.get(device), rows)
        return matched

    def _log_vpn_hint(self, device, port, rows):
        if not port:
            logger.warning('OPNsense has no running WireGuard device %s (wireguard / OPNSENSE_WIREGUARD)', device)
            return
        peers = [r for r in rows if r.get('type') == 'peer' and str(r.get('if') or '').lower() == device
                 and r.get('name') and self._tunnel_ip(r)]
        peers.sort(key=lambda r: r.get('peer-status') != 'online')
        client = f'name "{peers[0]["name"]}", IPv4 address {self._tunnel_ip(peers[0])}' if peers else 'any of its peers'
        logger.warning('UniFi has no WireGuard server on port %s, so the users of %s cannot be shown. Create one in '
                       'UniFi (Settings > VPN > VPN Server): for example named "OPNsense VPN", port %s, the same '
                       'subnet as in OPNsense, and one client: %s', port, device, port, client)

    @staticmethod
    def _tunnel_ip(row):
        return _first_ipv4(str(row.get('allowed-ips') or '').replace(' ', '').split(','))

    def _online_peers(self, rows, servers, now):
        remotes, seen = {}, {}
        for r in rows:
            device = str(r.get('if') or '').lower()
            if r.get('type') != 'peer' or device not in servers or not self._peer_online(r, now):
                continue
            tunnel_ip = self._tunnel_ip(r)
            if not tunnel_ip:
                continue  # the controller identifies the user by this address
            rx, tx = _to_int(r.get('transfer-rx')), _to_int(r.get('transfer-tx'))
            key = (device, r.get('public-key'))
            since, prev_rx, prev_tx, prev_time = self._wg_peers.get(key, (now, rx, tx, now))
            seen[key] = (since, rx, tx, now)
            elapsed = now - prev_time
            name = str(r.get('name') or '').strip() or tunnel_ip
            remotes.setdefault(device, []).append({
                'name': name, 'user_name': name, 'interface': f'wgsrv{servers[device]}',
                'ip': endpoint_ip(r.get('endpoint')), 'tunnel_ip': tunnel_ip,
                # WireGuard has no sessions: count from when we first saw the peer online
                'uptime': int(now - since),
                'rxBytes': rx, 'txBytes': tx,
                'rxRate': max(0, int((rx - prev_rx) * 8 / elapsed)) if elapsed > 0 else 0,
                'txRate': max(0, int((tx - prev_tx) * 8 / elapsed)) if elapsed > 0 else 0,
            })
        self._wg_peers = seen
        return remotes

    def _peer_online(self, row, now):
        if row.get('peer-status'):
            return row['peer-status'] == 'online'
        # releases without peer-status: go by the last handshake
        age = row.get('latest-handshake-age')
        if age is None:
            handshake = _to_int(row.get('latest-handshake'))
            age = now - handshake if handshake else None
        return age is not None and float(age) <= self.WG_ONLINE

    # ── Interface rows ───────────────────────────────────────────────────

    def _fetch_interfaces(self):
        """Read the interface rows, once per cycle; on failure keep the last ones and return False."""
        resp = self._safe_get('/api/interfaces/overview/interfaces_info/1')
        if resp is None:
            return False
        self._ifrows = _rows(resp)
        self._ifrows_time = time.time()
        return True

    def _row_for(self, realif):
        """Match a port's realif against the OPNsense device (igc0) or identifier (wan/lan/opt1)."""
        realif = str(realif).lower()
        rows = self._ifrows
        for row in rows:
            if str(row.get('device', '')).lower() == realif:
                return row
        for row in rows:
            if str(row.get('identifier', '')).lower() == realif:
                return row
        return None

    def _row_for_port(self, port):
        row = self._row_for(port['realif'])
        if row is None:
            logger.debug('Interface %s not found via OPNsense API', port['realif'])
        return row

    # ── Interface traffic stats ──────────────────────────────────────────

    def _get_ifstat(self):
        ret = {}
        now = self._ifrows_time  # not time.time(): the other calls of this cycle may have taken seconds
        for port in self.ports + self._networks:
            ifname = port['ifname']
            row = self._row_for_port(port)
            if row is None:
                continue
            st = row.get('statistics') or {}
            if not st:
                continue
            c = {
                'rx_bytes': _to_int(st.get('bytes received')),
                'tx_bytes': _to_int(st.get('bytes transmitted')),
                'rx_packets': _to_int(st.get('packets received')),
                'tx_packets': _to_int(st.get('packets transmitted')),
                'rx_errors': _to_int(st.get('input errors')),
                'tx_errors': _to_int(st.get('output errors')),
                'rx_dropped': _to_int(st.get('input queue drops')),
                'tx_dropped': _to_int(st.get('send queue drops')),
                'rx_multicast': _to_int(st.get('multicasts received')),
                'tx_multicast': _to_int(st.get('multicasts transmitted')),
            }
            info = {k: str(v) for k, v in c.items()}
            for k in ('rx_fifo', 'rx_frame', 'rx_compressed', 'tx_fifo', 'tx_frame', 'tx_compressed'):
                info[k] = '0'

            info['rx_bps'] = info['tx_bps'] = 0
            prev = self._prev_io.get(ifname)
            if prev and self._prev_time and now > self._prev_time:
                elapsed = now - self._prev_time
                # counters reset (reboot, interface re-created) -> report 0 instead of a negative rate
                info['rx_bps'] = max(0, int((c['rx_bytes'] - prev['rx_bytes']) / elapsed))
                info['tx_bps'] = max(0, int((c['tx_bytes'] - prev['tx_bytes']) / elapsed))
            self._prev_io[ifname] = c
            ret[ifname] = info
        self._prev_time = now
        return ret

    def _get_link_speeds(self):
        ret = {}
        for port in self.ports + self._networks:
            row = self._row_for(port['realif'])
            if row is None:
                continue
            speed = parse_media_speed(row.get('media'))
            if not speed:
                speed = parse_line_rate((row.get('statistics') or {}).get('line rate'))
            if speed > 0:
                ret[port['ifname']] = speed
        return ret

    # ── MAC / IP ─────────────────────────────────────────────────────────

    def _get_interface_macs(self):
        ret = {}
        for port in self.ports:
            ifname = port['ifname']
            configured = port.get('mac')
            if configured:
                mac = str(configured).replace('-', ':').lower()
                if not re.fullmatch(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}', mac):
                    raise ValueError(f'invalid MAC {configured!r} configured for port {ifname}')
                ret[ifname] = mac
                continue
            row = self._row_for_port(port)
            mac = str((row or {}).get('macaddr') or '').split(' ')[0].lower()
            if re.fullmatch(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}', mac):
                ret[ifname] = mac
            else:
                # No rows yet means OPNsense hasn't answered (logged elsewhere); retried every cycle
                (logger.warning if self._ifrows else logger.debug)(
                    'Could not determine MAC for %s (%s) via OPNsense API', ifname, port['realif'])
                ret[ifname] = '00:00:00:00:00:00'
        return ret

    def _get_interface_addresses(self):
        ret = {}
        for port in self.ports + self._networks:
            row = self._row_for_port(port)
            if row is None:
                continue
            cidr = None
            for entry in row.get('ipv4') or []:
                if entry.get('ipaddr') and not entry.get('vhid'):
                    cidr = entry['ipaddr']
                    break
            cidr = cidr or row.get('addr4')
            if not cidr:
                continue
            try:
                iface = ipaddress.ip_interface(cidr if '/' in cidr else cidr + '/32')
            except ValueError:
                continue
            entry = {'address': str(iface.ip), 'netmask': str(iface.netmask)}
            ipv6 = _global_ipv6(row.get('ipv6'))
            if ipv6:
                entry['ipv6'] = ipv6
            if port['type'].lower() == 'wan':
                gw = _first_ipv4(row.get('gateways'))
                if gw:
                    entry['gateway'] = gw
            ret[port['ifname']] = entry
        return ret

    def _wan_row(self):
        for port in self.ports:
            if port['type'].lower() == 'wan':
                return self._row_for(port['realif'])
        return None

    def _get_default_gateway(self):
        return _first_ipv4((self._wan_row() or {}).get('gateways'))

    # ── DHCP leases ──────────────────────────────────────────────────────

    def _get_dhcp_leases(self):
        leases, fetched = self._leases_cache
        if time.time() - fetched < self.LEASES_TTL:
            return leases

        backend = str(self.opt('dhcp_backend', 'OPNSENSE_DHCP_BACKEND', 'auto')).lower()
        if backend == 'none':
            return []
        order = [backend] if backend != 'auto' else (
            [self._dhcp_backend] if self._dhcp_backend else ['kea', 'dnsmasq', 'isc'])

        answered = False
        for name in order:
            fetch = {'kea': self._leases_kea, 'dnsmasq': self._leases_dnsmasq, 'isc': self._leases_isc}.get(name)
            if fetch is None:
                logger.error('Unknown [opnsense] dhcp_backend %r', name)
                return []
            result = fetch(probe=(backend == 'auto' and self._dhcp_backend is None))
            if result is None:
                continue
            answered = True
            if backend == 'auto' and not result and self._dhcp_backend is None:
                continue  # endpoint exists but service unused: try the next one
            if self._dhcp_backend != name and result:
                logger.info('Using OPNsense DHCP backend: %s', name)
            if result:
                self._dhcp_backend = name
            if name == 'kea':
                self._add_reservation_names(result)
            self._leases_cache = (result, time.time())
            return result
        if answered:
            self._leases_cache = ([], time.time())  # every backend answered, none has leases
            return []
        # A failed call is not "no clients": keep the last list and try again next cycle
        return leases

    def _first_endpoint(self, paths, probe):
        """GET the first of several spellings of one endpoint that exists (OPNsense renamed some)."""
        for i, path in enumerate(paths):
            last = i == len(paths) - 1
            try:
                return self.api.get(path)
            except RemoteApiError as e:
                if e.status == 404 and not last:
                    continue
                if e.kind != 'down' and not (probe and e.status in (403, 404)):
                    (logger.debug if e.status == 404 else logger.warning)('OPNsense API: %s', e)
                return None
        return None

    def _leases_kea(self, probe=False):
        resp = self._safe_get('/api/kea/leases4/search', quiet=True, probe=probe)
        if resp is None:
            return None
        out = []
        for r in _rows(resp):
            if str(r.get('state', 0)) != '0' or not r.get('hwaddr') or not r.get('address'):
                continue
            out.append(self._lease(r.get('address'), r.get('hwaddr'), r.get('expire'), r.get('hostname')))
        return out

    def _add_reservation_names(self, leases):
        """Kea leases often carry no hostname; the reservation (static mapping) for that MAC may."""
        names, fetched = self._reservation_names
        if time.time() - fetched >= self.RESERVATIONS_TTL:
            resp = self._first_endpoint(
                ['/api/kea/dhcpv4/search_reservation', '/api/kea/dhcpv4/searchReservation'], probe=True)
            if resp is not None:
                names = {}
                for r in _rows(resp):
                    mac = str(r.get('hw_address') or '').lower()
                    name = str(r.get('hostname') or r.get('description') or '').strip()
                    if mac and name:
                        names[mac] = name
            self._reservation_names = (names, time.time())
        for lease in leases:
            if 'hostname' not in lease and lease['mac'] in names:
                lease['hostname'] = names[lease['mac']]

    def _leases_dnsmasq(self, probe=False):
        resp = self._safe_get('/api/dnsmasq/leases/search', quiet=True, probe=probe)
        if resp is None:
            return None
        out = []
        for r in _rows(resp):
            addr = str(r.get('address') or '')
            if ':' in addr or not r.get('hwaddr'):
                continue  # IPv6 lease
            out.append(self._lease(addr, r.get('hwaddr'), r.get('expire'), r.get('hostname')))
        return out

    def _leases_isc(self, probe=False):
        resp = self._first_endpoint(
            ['/api/dhcpv4/leases/search_lease', '/api/dhcpv4/leases/searchLease'], probe=probe)
        if resp is None:
            return None
        out = []
        for r in _rows(resp):
            if r.get('state') not in (None, 'active') or not r.get('mac'):
                continue
            out.append(self._lease(r.get('address'), r.get('mac'), r.get('ends'), r.get('hostname')))
        return out

    @staticmethod
    def _lease(ip, mac, expiry, hostname):
        lease = {'ip': str(ip), 'mac': str(mac).lower(), 'expiry': str(expiry or '')}
        if hostname and hostname != '*':
            lease['hostname'] = str(hostname).rstrip('.')
        return lease

    # ── Neighbors ────────────────────────────────────────────────────────

    def _get_neighbors_raw(self):
        lan_devices = {net['realif'] for net in self._networks}
        for port in self.ports:
            if port['type'].lower().startswith('lan'):
                row = self._row_for(port['realif'])
                lan_devices.add(str((row or {}).get('device') or port['realif']))
        arp = self._safe_get('/api/diagnostics/interface/get_arp')
        if not isinstance(arp, list):
            return []
        names = {d['mac'].lower(): d['hostname'] for d in self.data.get('dhcp_leases', []) if 'hostname' in d}
        out = []
        for e in arp:
            mac, ip = str(e.get('mac', '')).lower(), e.get('ip')
            if not mac or not ip or e.get('intf') not in lan_devices or e.get('permanent'):
                continue  # permanent = the router's own address
            neigh = {'mac': mac, 'ip': ip}
            hostname = names.get(mac) or e.get('hostname')
            if hostname:
                neigh['hostname'] = hostname
            out.append(neigh)
        return out

    # ── DNS / latency ────────────────────────────────────────────────────

    def _get_nameservers(self):
        configured = self.opt('nameservers', 'OPNSENSE_NAMESERVERS')
        if configured:
            return [s.strip() for s in configured.split(',') if s.strip()]
        dyn = (self._wan_row() or {}).get('ifctl.nameserver')
        if isinstance(dyn, str):
            dyn = dyn.split()
        servers = [s for s in (dyn or []) if _first_ipv4([s])]
        if servers:
            return servers
        # static WAN without DHCP-provided DNS: OPNsense itself (Unbound) is what clients use
        lan_ip = next((v['address'] for k, v in self.data.get('ip', {}).items()
                       if any(p['ifname'] == k and p['type'].lower() == 'lan' for p in self.ports)), None)
        return [lan_ip] if lan_ip else super()._get_nameservers()

    def _wan_gateway_status(self):
        wanted = self.opt('wan_gateway', 'OPNSENSE_WAN_GATEWAY')
        wan_gw = self._get_default_gateway()
        for item in self._gw_status:
            if wanted and item.get('name') == wanted:
                return item
        if not wanted:
            for item in self._gw_status:
                if wan_gw and item.get('address') == wan_gw:
                    return item
            for item in self._gw_status:
                if _first_ipv4([item.get('address')]) and parse_ms(item.get('delay')) is not None:
                    return item
        return None

    def _get_latency(self):
        if str(self.opt('latency_source', None, 'gateway')).lower() == 'gateway':
            item = self._wan_gateway_status()
            if item:
                ms = parse_ms(item.get('delay'))
                if ms is not None:
                    return ms
            logger.debug('No dpinger latency for the WAN gateway, falling back to ping')
        return super()._get_latency()

    # ── System ───────────────────────────────────────────────────────────

    def _refresh_uptime(self):
        resp = self._safe_get('/api/diagnostics/system/system_time', quiet=True) or {}
        secs = parse_uptime(resp.get('uptime'))
        if secs is not None:
            self._boot_time = time.time() - secs

    def _router_uptime(self):
        if self._boot_time is None:
            self._refresh_uptime()
        return int(time.time() - self._boot_time) if self._boot_time else 0

    def _get_boot_time(self):
        return self._boot_time or time.time()

    def _router_hostname(self):
        if self._hostname is None or time.time() - self._hostname_time > self.SYSINFO_TTL:
            resp = self._safe_get('/api/diagnostics/system/system_information', quiet=True) or {}
            name = str(resp.get('name') or '').split('.')[0]
            if name:
                self._hostname = name
                self._hostname_time = time.time()
        return self._hostname or 'opnsense'

    def _get_system_stats(self):
        stats = {'cpu': '0', 'mem': '0'}
        mem = (self._safe_get('/api/diagnostics/system/system_resources', quiet=True) or {}).get('memory', {})
        try:
            stats['mem'] = str(int(round(100.0 * float(mem['used']) / float(mem['total']))))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            pass

        interval = int(self.opt('cpu_interval', None, '60'))
        if interval > 0 and time.time() - self._cpu_time >= interval:
            # top runs ~2s on the router, so this is polled less often than the inform
            act = self._safe_get('/api/diagnostics/activity/get_activity', quiet=True) or {}
            cpu = parse_cpu_from_top(act.get('headers'))
            if cpu is not None:
                self._cpu = cpu
            self._cpu_time = time.time()
        if self._cpu is not None:
            stats['cpu'] = str(self._cpu)
        return stats
