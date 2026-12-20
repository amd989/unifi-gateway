# -*- coding: utf-8 -*-
"""Remote MikroTik RouterOS collector: reads a RouterOS 7 router over its REST API.

RouterOS can't run the daemon, so it runs on another host (or in a container) and poses as the gateway while the
router keeps doing all routing. Select it with

    [gateway]
    platform = routeros

    [routeros]
    url = https://192.168.88.1
    username = unifi-gw
    password_file = /run/secrets/routeros-password
    cert_sha256 = <SHA-256 fingerprint of the www-ssl certificate>

The `realif` of each port in `[gateway] ports` is the RouterOS interface name (ether1, bridge, vlan10).

Read-only by design. Endpoints used (under /rest):
    GET  /interface                    MACs, counters, link state (`running`), read once per cycle
    GET  /ip/address                   addresses
    GET  /ip/route                     default gateway, main routing table only
    GET  /ip/dns                       nameservers (hourly)
    GET  /ip/dhcp-server/lease         bound DHCP leases
    GET  /ip/arp                       neighbor table
    GET  /system/resource              uptime, CPU, memory
    GET  /system/identity              hostname (hourly)
    POST /interface/ethernet/monitor   negotiated link rate (`once`, a read-only command)
    POST /ping                         WAN latency and loss from the router (`latency_source = router`)
RouterOS uses POST for these two commands; a user in a group with policies read,api,rest-api,test is enough.
"""
import ipaddress
import logging
import re
import time

from .remote import (
    RemoteApiError, RemoteCollector, RemoteHttpClient, config_opt, is_real_mac, normalize_fingerprint,
    parse_bool, parse_verify, read_secret,
)

logger = logging.getLogger('unifi-gateway')

SECTION = 'routeros'
ZERO_MAC = '00:00:00:00:00:00'
_MAC_RE = re.compile(r'[0-9a-f]{2}(?::[0-9a-f]{2}){5}')


def make_client(config):
    """The RouterOS REST client from [routeros] / ROUTEROS_* settings."""
    def opt(key, env=None, default=None):
        return config_opt(config, SECTION, key, env, default)

    url = opt('url', 'ROUTEROS_URL')
    if not url:
        raise ValueError('[routeros] url (or ROUTEROS_URL) is required for platform routeros')
    user = opt('username', 'ROUTEROS_USERNAME')
    password = read_secret(config, SECTION, 'password', 'ROUTEROS_PASSWORD')
    if not user or not password:
        raise ValueError('RouterOS username and password are required: ROUTEROS_USERNAME with ROUTEROS_PASSWORD '
                         'or ROUTEROS_PASSWORD_FILE ([routeros] username, password / password_file)')
    pin_text = opt('cert_sha256', 'ROUTEROS_CERT_SHA256')
    fingerprint = normalize_fingerprint(pin_text) if pin_text else None
    if pin_text and not fingerprint:
        raise ValueError('[routeros] cert_sha256 / ROUTEROS_CERT_SHA256 is not a SHA-256 fingerprint')
    return RemoteHttpClient(
        url, RemoteHttpClient.basic_auth(user, password),
        verify=parse_verify(opt('verify_ssl', 'ROUTEROS_VERIFY_SSL', 'true')),
        fingerprint=fingerprint,
        timeout=float(opt('timeout', 'ROUTEROS_TIMEOUT', '10')),
        allow_http=parse_bool(opt('allow_http', 'ROUTEROS_ALLOW_HTTP'), default=False),
        label='RouterOS',
    )


# ── Parsing helpers (pure functions, easy to test) ──────────────────────────

_DURATION_UNITS = {'w': 604800, 'd': 86400, 'h': 3600, 'm': 60, 's': 1, 'ms': 0.001, 'us': 0.000001}


def parse_duration(text):
    """RouterOS duration ('1w2d3h4m5s', '23h59m12s', '62ms668us', '00:05:00') -> seconds (float), else None."""
    text = str(text or '').strip()
    if not text:
        return None
    clock = re.fullmatch(r'(?:(\d+)d)?(\d+):(\d{2}):(\d{2})', text)
    if clock:
        days, h, m, s = (int(x or 0) for x in clock.groups())
        return float(days * 86400 + h * 3600 + m * 60 + s)
    parts = re.findall(r'(\d+(?:\.\d+)?)(w|d|h|ms|us|m|s)', text)
    if not parts or ''.join(n + u for n, u in parts) != text:
        return None
    return sum(float(n) * _DURATION_UNITS[u] for n, u in parts)


def parse_rate(text):
    """Negotiated rate from /interface/ethernet/monitor ('1Gbps', '2.5Gbps', '100Mbps') -> Mb/s, else 0."""
    m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([MG])bps\s*', str(text or ''), re.IGNORECASE)
    if not m:
        return 0
    return int(float(m.group(1)) * (1000 if m.group(2).upper() == 'G' else 1))


def normalize_mac(value):
    mac = str(value or '').replace('-', ':').lower()
    return mac if _MAC_RE.fullmatch(mac) else None


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _is_true(value):
    return str(value).strip().lower() == 'true'


def _ipv4(value):
    try:
        return str(ipaddress.IPv4Address(str(value or '').split('%')[0]))
    except ValueError:
        return None


# ── Collector ────────────────────────────────────────────────────────────────

class RouterOSCollector(RemoteCollector):

    LEASES_TTL = 30
    SYSINFO_TTL = 3600
    MONITOR_TTL = 60    # negotiated link rates barely change; one monitor call a minute is plenty
    PING_TARGET = '1.1.1.1'     # an address: it isn't documented whether /rest/ping resolves names
    PING_COUNT = 10     # loss is reported until the next ping (5 min), so one lost packet must not weigh 33%

    def __init__(self, config):
        self.config = config
        self.api = self._make_client(config)
        self._ifrows = {}           # RouterOS interface name -> row, read once per cycle
        self._ifrows_time = 0       # when _ifrows was read; rates are measured between these
        self._addresses = []        # last /ip/address answer, kept when a call fails
        self._default_gw = None
        self._leases = ([], 0)      # last leases and when they were read
        self._neighbors = []
        self._resource = {}
        self._boot_time = None
        self._hostname = None
        self._hostname_time = 0
        self._nameservers = ([], 0)
        self._rates = ({}, 0)       # realif -> negotiated Mb/s, and when read
        self._wan_loss = None
        self._identity_error_logged = False
        self._mac_warned = set()    # ports whose missing MAC has been logged
        super().__init__(config)

    # ── Config / client ──────────────────────────────────────────────────

    def opt(self, key, env=None, default=None):
        return config_opt(self.config, SECTION, key, env, default)

    @classmethod
    def _make_client(cls, config):
        return make_client(config)

    def _log_error(self, e, quiet=False):
        if e.kind == 'down':
            logger.debug('RouterOS API: %s', e)
        elif e.status == 401:
            logger.error('RouterOS API: %s - check the username and password', e)
        elif e.status == 403:
            logger.error('RouterOS API: %s - the user\'s group lacks a policy for this (read, rest-api, test)', e)
        elif e.kind == 'tls':
            logger.error('RouterOS API: %s - check the certificate settings (cert_sha256 / verify_ssl)', e)
        elif e.kind == 'redirect':
            logger.error('RouterOS API: %s - point url at the final address', e)
        else:
            # once the outage has been reported, don't repeat it every cycle
            (logger.debug if quiet or self._stale_logged else logger.warning)('RouterOS API: %s', e)

    def _safe_get(self, path, params=None, quiet=False):
        try:
            return self.api.get('/rest/' + path, params)
        except RemoteApiError as e:
            self._log_error(e, quiet)
            return None

    def _safe_post(self, path, body, quiet=False):
        try:
            return self.api.post('/rest/' + path, body)
        except RemoteApiError as e:
            self._log_error(e, quiet)
            return None

    # ── Cycle ────────────────────────────────────────────────────────────

    def _refresh(self):
        """One round of per-cycle calls; True if RouterOS answered. A failed call keeps its last answer."""
        self.api.begin_cycle()
        rows = self._safe_get('interface')
        if not isinstance(rows, list):
            return False
        self._ifrows = {str(r.get('name')): r for r in rows if r.get('name')}
        self._ifrows_time = time.time()

        addresses = self._safe_get('ip/address')
        if isinstance(addresses, list):
            self._addresses = addresses
        routes = self._safe_get('ip/route', {'dst-address': '0.0.0.0/0', 'routing-table': 'main', 'active': 'true'})
        if isinstance(routes, list):
            self._default_gw = self._gateway_from(routes)
        resource = self._safe_get('system/resource', quiet=True)
        if isinstance(resource, dict):
            self._resource = resource
            up = parse_duration(resource.get('uptime'))
            if up is not None:
                self._boot_time = time.time() - up
        return True

    def update(self):
        super().update()
        self.data['wan_loss'] = None if self.stale else self._wan_loss
        self.data['ping_target'] = self._ping_target()

    def _row_for(self, realif):
        return self._ifrows.get(str(realif))

    def _port_link_up(self, port):
        row = self._row_for(port['realif'])
        return bool(row) and _is_true(row.get('running')) and not _is_true(row.get('disabled'))

    def _fill_lan_identity(self):
        """Default lan_ip/lan_mac (the controller's identity for this gateway) to the router's first LAN port."""
        lan = next((p for p in self.ports if p['type'].lower().startswith('lan')), None)
        if lan is None:
            return
        mac = self.data.get('macs', {}).get(lan['ifname'])
        if not is_real_mac(self.config.get('gateway', 'lan_mac', fallback='')) and is_real_mac(mac):
            self.config.set('gateway', 'lan_mac', mac)
            logger.info('lan_mac not set, using the RouterOS %s MAC %s', lan['realif'], mac)
        ip = self.data.get('ip', {}).get(lan['ifname'], {}).get('address')
        if not self.config.get('gateway', 'lan_ip', fallback='').strip() and ip:
            self.config.set('gateway', 'lan_ip', ip)
            logger.info('lan_ip not set, using the RouterOS %s address %s', lan['realif'], ip)
        if is_real_mac(self.config.get('gateway', 'lan_mac', fallback='')):
            self._identity_error_logged = False
        elif not self._identity_error_logged and not self.stale:
            logger.error('Could not determine the LAN MAC from the RouterOS API; set lan_mac / UNIFI_GW_LAN_MAC')
            self._identity_error_logged = True

    # ── Interface traffic stats ──────────────────────────────────────────

    def _get_ifstat(self):
        ret = {}
        now = self._ifrows_time  # not time.time(): the other calls of this cycle may have taken seconds
        for port in self.ports:
            ifname = port['ifname']
            row = self._row_for(port['realif'])
            if row is None:
                logger.debug('Interface %s not found via RouterOS API', port['realif'])
                continue
            c = {
                'rx_bytes': _to_int(row.get('rx-byte')),
                'tx_bytes': _to_int(row.get('tx-byte')),
                'rx_packets': _to_int(row.get('rx-packet')),
                'tx_packets': _to_int(row.get('tx-packet')),
                'rx_errors': _to_int(row.get('rx-error')),
                'tx_errors': _to_int(row.get('tx-error')),
                'rx_dropped': _to_int(row.get('rx-drop')),
                'tx_dropped': _to_int(row.get('tx-drop')),
            }
            info = {k: str(v) for k, v in c.items()}
            for k in ('rx_fifo', 'rx_frame', 'rx_compressed', 'rx_multicast',
                      'tx_fifo', 'tx_frame', 'tx_compressed', 'tx_multicast'):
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
        """Configured `speed` per port first; else the rate RouterOS negotiated (ethernet ports only).

        /interface/ethernet `speed` is the configured rate and only exists with auto-negotiation off, so the
        negotiated rate comes from /interface/ethernet/monitor."""
        ret = {p['ifname']: int(p['speed']) for p in self.ports if p.get('speed')}
        wanted = [p for p in self.ports if not p.get('speed')
                  and str((self._row_for(p['realif']) or {}).get('type')) == 'ether']
        if not wanted:
            return ret
        rates, fetched = self._rates
        if time.time() - fetched >= self.MONITOR_TTL and not self.stale:
            names = ','.join(p['realif'] for p in wanted)
            rows = self._safe_post('interface/ethernet/monitor', {'numbers': names, 'once': ''}, quiet=True)
            if isinstance(rows, list):
                rates = {str(r.get('name')): parse_rate(r.get('rate')) for r in rows
                         if str(r.get('status', 'link-ok')) == 'link-ok'}
                self._rates = (rates, time.time())
        for port in wanted:
            if rates.get(port['realif']):
                ret[port['ifname']] = rates[port['realif']]
        return ret

    # ── MAC / IP ─────────────────────────────────────────────────────────

    def _get_interface_macs(self):
        ret = {}
        for port in self.ports:
            ifname = port['ifname']
            configured = port.get('mac')
            if configured:
                mac = normalize_mac(configured)
                if not mac:
                    raise ValueError(f'invalid MAC {configured!r} configured for port {ifname}')
                ret[ifname] = mac
                continue
            mac = normalize_mac((self._row_for(port['realif']) or {}).get('mac-address'))
            if mac:
                ret[ifname] = mac
            else:
                # No rows yet means RouterOS hasn't answered (logged elsewhere). RemoteCollector retries every
                # cycle, and a PPPoE interface never has a MAC, so log it once.
                if self._ifrows and ifname not in self._mac_warned:
                    self._mac_warned.add(ifname)
                    logger.warning('Could not determine MAC for %s (%s) via RouterOS API; if the interface has '
                                   'none (PPPoE), set "mac" for this port', ifname, port['realif'])
                ret[ifname] = ZERO_MAC
        return ret

    def _get_interface_addresses(self):
        ret = {}
        for port in self.ports:
            candidates = []
            for row in self._addresses:
                if row.get('interface') != port['realif'] or _is_true(row.get('disabled')) \
                        or _is_true(row.get('invalid')):
                    continue
                try:
                    candidates.append((ipaddress.IPv4Interface(str(row.get('address'))), row))
                except ValueError:
                    continue
            if not candidates:
                continue
            is_wan = port['type'].lower() == 'wan'
            iface, row = self._pick_address(candidates, self._default_gw if is_wan else None)
            entry = {'address': str(iface.ip), 'netmask': str(iface.netmask)}
            if is_wan:
                # Point-to-point (PPPoE): the route only names the interface, `network` is the other end
                peer = _ipv4(row.get('network')) if iface.network.prefixlen == 32 else None
                gw = self._default_gw or (peer if peer != str(iface.ip) else None)
                if gw:
                    entry['gateway'] = gw
            ret[port['ifname']] = entry
        return ret

    @staticmethod
    def _pick_address(candidates, gateway=None):
        """The port's address when an interface has several (e.g. a WAN with an extra static address to reach a
        bridged modem's web page): the one whose subnet holds the default gateway, else the DHCP-assigned
        (`dynamic`) one, else the first RouterOS lists."""
        if gateway:
            gw = ipaddress.IPv4Address(gateway)
            for iface, row in candidates:
                if gw in iface.network:
                    return iface, row
        for iface, row in candidates:
            if _is_true(row.get('dynamic')):
                return iface, row
        return candidates[0]

    @staticmethod
    def _gateway_from(routes):
        """IPv4 next hop of the active main-table default route (a VPN table's default is never the WAN's)."""
        for row in routes:
            if str(row.get('routing-table', 'main')) != 'main':
                continue
            for key in ('gateway', 'immediate-gw'):
                gw = _ipv4(row.get(key))
                if gw:
                    return gw
        return None

    def _get_default_gateway(self):
        return self._default_gw

    # ── DHCP leases / neighbors ──────────────────────────────────────────

    def _get_dhcp_leases(self):
        leases, fetched = self._leases
        if time.time() - fetched < self.LEASES_TTL or self.stale:
            return leases
        rows = self._safe_get('ip/dhcp-server/lease', {'status': 'bound'})
        if not isinstance(rows, list):
            return leases   # keep the last ones: one failed call must not drop every client
        now = int(time.time())
        leases = []
        for row in rows:
            mac, ip = normalize_mac(row.get('active-mac-address') or row.get('mac-address')), \
                row.get('active-address') or row.get('address')
            if not mac or not ip:
                continue
            lease = {'mac': mac, 'ip': ip,
                     'expiry': str(now + int(parse_duration(row.get('expires-after')) or 86400))}
            name = row.get('host-name') or row.get('comment')
            if name:
                lease['hostname'] = name
            leases.append(lease)
        self._leases = (leases, time.time())
        return leases

    def _get_neighbors_raw(self):
        if self.stale:
            return self._neighbors
        rows = self._safe_get('ip/arp')
        if not isinstance(rows, list):
            return self._neighbors
        lan_ifs = {p['realif'] for p in self.ports if p['type'].lower().startswith('lan')}
        names = {d['mac']: d['hostname'] for d in self.data.get('dhcp_leases', []) if 'hostname' in d}
        out = []
        for row in rows:
            mac, ip = normalize_mac(row.get('mac-address')), row.get('address')
            if not mac or not ip or (lan_ifs and row.get('interface') not in lan_ifs):
                continue
            if row.get('complete') == 'false' or row.get('status') in ('failed', 'incomplete'):
                continue
            neigh = {'mac': mac, 'ip': ip}
            if names.get(mac):
                neigh['hostname'] = names[mac]
            out.append(neigh)
        self._neighbors = out
        return out

    # ── DNS / latency ────────────────────────────────────────────────────

    def _get_nameservers(self):
        configured = self.opt('nameservers', 'ROUTEROS_NAMESERVERS')
        if configured:
            return [s.strip() for s in configured.split(',') if s.strip()]
        servers, fetched = self._nameservers
        if servers and time.time() - fetched < self.SYSINFO_TTL:
            return servers
        dns = self._safe_get('ip/dns', quiet=True)
        if isinstance(dns, dict):
            found = []
            for s in ','.join(str(dns.get(k) or '') for k in ('dynamic-servers', 'servers')).split(','):
                s = _ipv4(s.strip())
                if s and s not in found:
                    found.append(s)
            if found:
                self._nameservers = (found[:3], time.time())
                return found[:3]
        if servers:
            return servers
        # Not the base class: that reads this host's resolv.conf. Clients normally ask the router itself.
        lan_ip = next((self.data['ip'][p['ifname']]['address'] for p in self.ports
                       if p['type'].lower() == 'lan' and p['ifname'] in self.data.get('ip', {})), None)
        return [lan_ip] if lan_ip else []

    def _ping_target(self):
        """What the latency is measured against, also reported to the controller. The base class default is a
        name, for a ping from this host."""
        configured = self.config.get('gateway', 'ping_target', fallback='').strip()
        if configured or str(self.opt('latency_source', 'ROUTEROS_LATENCY_SOURCE', 'router')).lower() != 'router':
            return configured or None
        return self.PING_TARGET

    def _get_latency(self):
        """Ping from the router (`latency_source = router`, the default), which also gives WAN loss."""
        if str(self.opt('latency_source', 'ROUTEROS_LATENCY_SOURCE', 'router')).lower() != 'router':
            return super()._get_latency()
        rows = self._safe_post('ping', {'address': self._ping_target(), 'count': str(self.PING_COUNT),
                                        'interval': '200ms'})
        if not isinstance(rows, list) or not rows:
            logger.debug('No ping result from the router, falling back to ping from this host')
            self._wan_loss = None
            return super()._get_latency()
        last = rows[-1]  # RouterOS repeats running totals on every row; the last has them all
        loss = _to_int(last.get('packet-loss')) if last.get('packet-loss') is not None else None
        self._wan_loss = loss
        rtt = parse_duration(last.get('avg-rtt'))
        return round(rtt * 1000, 1) if rtt else 0

    # ── System ───────────────────────────────────────────────────────────

    def _router_uptime(self):
        return int(time.time() - self._boot_time) if self._boot_time else 0

    def _get_boot_time(self):
        return self._boot_time or time.time()

    def _router_hostname(self):
        if self._hostname is None or time.time() - self._hostname_time > self.SYSINFO_TTL:
            resp = self._safe_get('system/identity', quiet=True)
            name = str((resp or {}).get('name') or '').strip() if isinstance(resp, dict) else ''
            if name:
                self._hostname = name
                self._hostname_time = time.time()
        return self._hostname or 'routeros'

    def _get_system_stats(self):
        r = self._resource
        stats = {'cpu': str(_to_int(r.get('cpu-load'))), 'mem': '0'}
        total, free = _to_int(r.get('total-memory')), _to_int(r.get('free-memory'))
        if total:
            stats['mem'] = str(int(round(100.0 * (total - free) / total)))
        return stats
