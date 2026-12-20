# -*- coding: utf-8 -*-
import ast
import configparser
import argparse
import json
import logging
import logging.handlers
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

from collectors import create_collector
from collectors.remote import RemoteCollector, is_real_mac
from daemon import Daemon
from provisioners.openwrt_dhcp import DhcpSyncError, OpenWrtDhcpSync
from unifi_protocol import (
    create_broadcast_message, create_inform, encode_inform, decode_inform,
)

logger = logging.getLogger('unifi-gateway')

CONFIG_FILE = os.environ.get('UNIFI_GW_CONFIG', 'conf/unifi-gateway.conf')


def setup_logging():
    log_level = os.environ.get('UNIFI_GW_LOG_LEVEL', 'DEBUG').upper()
    log_file = os.environ.get('UNIFI_GW_LOG_FILE', None)
    formatter = logging.Formatter(
        '%(asctime)s [unifi-gateway] : %(levelname)s : %(message)s'
    )

    if log_file:
        handler = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=10 * 1024 * 1024, backupCount=3
        )
    else:
        handler = logging.StreamHandler()

    handler.setFormatter(formatter)
    logger.setLevel(getattr(logging, log_level, logging.DEBUG))
    logger.addHandler(handler)


setup_logging()


UNHANDLED_LOG = os.environ.get(
    'UNIFI_GW_UNHANDLED_LOG',
    os.path.join(os.path.dirname(CONFIG_FILE), 'unhandled_commands.json'),
)


# Defaults for a missing config file, so a container can be configured from environment variables alone.
CONFIG_DEFAULTS = {
    'global': {'pid_file': 'unifi-gateway.pid', 'disable_broadcast': 'True'},
    'gateway': {
        'is_adopted': 'False',
        'use_aes_gcm': 'False',
    },
    'provisioned': {},
}

# UNIFI_GW_<NAME> overrides [section] key on every start. Adoption state (is_adopted, key,
# [provisioned]) is never taken from the environment: the daemon owns it.
ENV_CONFIG_KEYS = {
    'PLATFORM': ('gateway', 'platform'),
    'PORTS': ('gateway', 'ports'),
    'LAN_IP': ('gateway', 'lan_ip'),
    'LAN_MAC': ('gateway', 'lan_mac'),
    'HOSTNAME': ('gateway', 'hostname'),
    'DEVICE': ('gateway', 'device'),
    'DEVICE_DISPLAY': ('gateway', 'device_display'),
    'FIRMWARE': ('gateway', 'firmware'),
    'PING_TARGET': ('gateway', 'ping_target'),
    'ISP_NAME': ('gateway', 'isp_name'),
    'EXTRA_INFORM': ('gateway', 'extra_inform'),
    'DISABLE_BROADCAST': ('global', 'disable_broadcast'),
}


OPNSENSE_API_DEFAULT_PORTS = (
    '[{"ifname": "eth0", "name": "WAN", "type": "wan", "realif": "wan"}, '
    '{"ifname": "eth1", "name": "LAN", "type": "lan", "realif": "lan"}]'
)
# UniFi OS gateways (Gateway Lite) number their ports the other way round: eth0 = LAN, eth1 = WAN
OPNSENSE_API_DEFAULT_PORTS_UNIFI_OS = (
    '[{"ifname": "eth0", "name": "LAN", "type": "lan", "realif": "lan"}, '
    '{"ifname": "eth1", "name": "WAN", "type": "wan", "realif": "wan"}]'
)

# UNIFI_GW_MODEL presets: emulated device, its display name and a firmware it can start with.
MODEL_PRESETS = {
    'usg': {'device': 'UGW3', 'device_display': 'UniFi-Gateway-3', 'firmware': '4.4.18.5052168'},
    'uxg': {'device': 'UXG', 'device_display': 'Gateway Lite', 'firmware': '6.0.17.36539'},
}
MODEL_ALIASES = {
    'usg': 'usg', 'ugw3': 'usg', 'usg3': 'usg', 'usg-3p': 'usg',
    'uxg': 'uxg', 'gateway-lite': 'uxg', 'gateway_lite': 'uxg', 'uxg-lite': 'uxg', 'uxglite': 'uxg',
}


def apply_model_preset(config, name, environ=None):
    key = MODEL_ALIASES.get(name.strip().lower())
    if key is None:
        logger.error('Unknown UNIFI_GW_MODEL %r (use: usg, uxg); ignoring it', name)
        return
    preset = MODEL_PRESETS[key]
    # UNIFI_GW_DEVICE, applied after this, wins over the preset: compare with what will actually be used,
    # or that override would look like a model change (and reset the firmware) on every start
    device = (environ or {}).get('UNIFI_GW_DEVICE', '').strip() or preset['device']
    model_changed = config.get('gateway', 'device', fallback='') != device
    config.set('gateway', 'device', preset['device'])
    config.set('gateway', 'device_display', preset['device_display'])
    # Keep a firmware version the controller upgraded us to; only reset it when the model changes
    if model_changed or not config.get('gateway', 'firmware', fallback='').strip():
        config.set('gateway', 'firmware', preset['firmware'])
    if model_changed and config.getboolean('gateway', 'is_adopted', fallback=False):
        logger.warning('Emulated model changed to %s while adopted: forget the device in the controller '
                       'and adopt it again (delete the adoption state)', device)


def _fill_model_defaults(config, environ):
    """Fill a missing device / device_display / firmware: Gateway Lite, unless this is already a USG."""
    device = environ.get('UNIFI_GW_DEVICE', '').strip() or config.get('gateway', 'device', fallback='').strip()
    if device:
        usg = device.upper().startswith('UGW')
    else:
        # adopted before there was a choice of model: that was a USG, and an adopted device can't change model
        usg = config.getboolean('gateway', 'is_adopted', fallback=False)
    for key, value in MODEL_PRESETS['usg' if usg else 'uxg'].items():
        if not config.get('gateway', key, fallback='').strip():
            config.set('gateway', key, value)


def apply_env_config(config, environ=None):
    environ = os.environ if environ is None else environ
    for section, values in CONFIG_DEFAULTS.items():
        if not config.has_section(section):
            config.add_section(section)
        for key, value in values.items():
            if not config.has_option(section, key):
                config.set(section, key, value)
    _fill_model_defaults(config, environ)
    model = environ.get('UNIFI_GW_MODEL', '').strip()
    if model:
        apply_model_preset(config, model, environ)
    for name, (section, key) in ENV_CONFIG_KEYS.items():
        value = environ.get('UNIFI_GW_' + name)
        if value is not None and value.strip() != '':
            config.set(section, key, value.strip())
    # OPNsense API credentials given but no platform chosen: that can only mean the remote collector
    if config.get('gateway', 'platform', fallback='auto').strip().lower() in ('', 'auto') and (
            environ.get('OPNSENSE_API_URL', '').strip() or config.get('opnsense', 'api_url', fallback='').strip()):
        config.set('gateway', 'platform', 'opnsense-api')
    unifi_os = not config.get('gateway', 'device').upper().startswith('UGW')
    if config.get('gateway', 'platform', fallback='') in ('opnsense-api', 'opnsense_api'):
        wanted = OPNSENSE_API_DEFAULT_PORTS_UNIFI_OS if unifi_os else OPNSENSE_API_DEFAULT_PORTS
        current = config.get('gateway', 'ports', fallback='').strip()
        # Empty, or still the other model's default (saved before UNIFI_GW_MODEL changed): use this model's
        # default. Ports set explicitly (UNIFI_GW_PORTS or a custom config) are left alone.
        if not current or (not environ.get('UNIFI_GW_PORTS', '').strip()
                           and _port_layout(current) in (_port_layout(OPNSENSE_API_DEFAULT_PORTS),
                                                         _port_layout(OPNSENSE_API_DEFAULT_PORTS_UNIFI_OS))):
            if _port_layout(current) != _port_layout(wanted):
                if current:
                    logger.info('Switching the default port layout to the one for %s',
                                config.get('gateway', 'device', fallback='?'))
                config.set('gateway', 'ports', wanted)
    _warn_wan_port(config, unifi_os)


def _port_layout(ports):
    """(ifname, type, realif) per port, for comparing port settings; None if unparsable."""
    try:
        return tuple((p['ifname'], p['type'].lower(), p.get('realif')) for p in ast.literal_eval(ports))
    except (ValueError, SyntaxError, TypeError, KeyError, AttributeError):
        return None


def _warn_wan_port(config, unifi_os):
    """The controller expects the WAN on eth0 (USG) or eth1 (Gateway Lite); another layout shows the LAN as WAN1."""
    layout = _port_layout(config.get('gateway', 'ports', fallback=''))
    if not layout:
        return
    wan = next((ifname for ifname, ptype, _ in layout if ptype == 'wan'), None)
    expected = 'eth1' if unifi_os else 'eth0'
    if wan and wan != expected:
        logger.warning('The WAN port is %s, but the controller expects the WAN of a %s on %s: it will show '
                       'another port as WAN1. Fix the port layout (UNIFI_GW_PORTS / ports).',
                       wan, config.get('gateway', 'device', fallback='?'), expected)


class UnifiGateway(Daemon):

    def __init__(self, **kwargs):
        self.interval = 10
        self.running = True
        # set by the signal handler; waits on it end immediately (time.sleep would run to the end)
        self._stop = threading.Event()
        self.config = configparser.RawConfigParser()
        self.config.read(CONFIG_FILE)
        apply_env_config(self.config)

        if not self.config.has_section('provisioned'):
            self.config.add_section('provisioned')

        self.datacollector = None
        self._config_writable = False
        self._unhandled = {}
        self.dhcp_sync = OpenWrtDhcpSync(self.config)
        Daemon.__init__(
            self, pidfile=self.config.get('global', 'pid_file'), **kwargs
        )

    def _init_collector(self):
        """Initialize data collector and unhandled log. Called at run() time
        so that stop/restart commands don't need a complete [gateway] config."""
        self.datacollector = create_collector(self.config)
        self._unhandled = self._load_unhandled()

    def _load_unhandled(self):
        try:
            with open(UNHANDLED_LOG, 'r') as f:
                return json.load(f)
        except (IOError, OSError, json.JSONDecodeError):
            return {}

    def _save_unhandled(self):
        try:
            _atomic_write(UNHANDLED_LOG,
                          lambda f: json.dump(self._unhandled, f, indent=2, sort_keys=True))
        except (IOError, OSError) as e:
            logger.warning('Failed to write unhandled log: %s', e)

    def _record_unhandled(self, category, key, response):
        entry_key = '%s/%s' % (category, key)
        is_new = entry_key not in self._unhandled
        self._unhandled[entry_key] = {
            'category': category,
            'key': key,
            'last_seen': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'count': self._unhandled.get(entry_key, {}).get('count', 0) + 1,
            'payload': {k: v for k, v in response.items()
                        if k not in ('server_time_in_utc',)},
        }
        self._save_unhandled()
        if is_new:
            logger.info(
                'New unhandled %s recorded: %s (see %s)',
                category, key, UNHANDLED_LOG,
            )

    ADOPT_RETRY_MAX = 60

    def _wait_for_adoption(self, url):
        """Keep asking the controller to adopt us until someone clicks Adopt (UNIFI_ADOPT_URL).

        Stays in this process instead of exiting for a restart: the click is picked up within seconds and
        a remote router isn't read again for every try. Logs only when the controller's answer changes."""
        key = os.environ.get('UNIFI_ADOPT_KEY') or self.config.get('provisioned', 'key', fallback=None)
        logger.info('Auto-adopting to controller at %s', url)
        delay, last, broadcast_index = self.interval, None, 1
        while self.running:
            if not self.config.getboolean('global', 'disable_broadcast'):
                self._send_broadcast(broadcast_index)
                broadcast_index += 1
            try:
                result = self._request_adoption(url, key)
            except Exception as e:  # e.g. connection reset, or a proxy answering with something else
                result = 'Adoption request failed: %s' % e
            if result == 'adopted':
                logger.info('Auto-adoption succeeded')
                return
            if not self.running:
                return
            if result == 'pending':
                delay = self.interval
                message = 'Waiting for you to click Adopt in the controller, checking every %ds' % delay
            else:
                message = result
            if message != last:
                logger.log(logging.INFO if result == 'pending' else logging.WARNING, message)
                last = message
            self._stop.wait(delay)
            if result != 'pending':
                delay = min(delay * 2, self.ADOPT_RETRY_MAX)

    def run(self):
        logger.info('unifi-gateway build %s, emulating %s (%s), firmware %s',
                    os.environ.get('UNIFI_GW_BUILD', 'dev')[:7],
                    self.config.get('gateway', 'device', fallback='?'),
                    self.config.get('gateway', 'device_display', fallback='?'),
                    self.config.get('gateway', 'firmware', fallback='?'))
        if self.config.get('gateway', 'device', fallback='').upper().startswith('UGW'):
            logger.warning('Emulating a USG is deprecated and will be removed in a later release: UniFi Network '
                           '10.6 is the last release line that supports it. To move to the Gateway Lite, see '
                           'https://github.com/amd989/unifi-gateway/wiki/Emulated-Model')
        self._init_collector()
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        if not self.config.getboolean('gateway', 'is_adopted'):
            adopt_url = os.environ.get('UNIFI_ADOPT_URL')
            if adopt_url:
                self._wait_for_adoption(adopt_url)

        broadcast_index = 1
        while self.running and not self.config.getboolean('gateway', 'is_adopted'):
            if self.config.getboolean('global', 'disable_broadcast'):
                logger.critical(
                    'Not adopted and TLV broadcasting disabled, run set-adopt first'
                )
                return
            self._send_broadcast(broadcast_index)
            self._stop.wait(self.interval)
            broadcast_index += 1

        if self.running:
            logger.info(
                'Device adopted, starting inform loop (interval=%ds)', self.interval
            )

        while self.running:
            try:
                self.datacollector.update()
                response = self._send_inform(
                    create_inform(self.config, self.datacollector)
                )
                logger.debug(
                    'Received %s from controller', response.get('_type', 'unknown')
                )
                self._handle_response(response)
            except OSError as e:  # URLError, connection reset, timeout: transient, no traceback needed
                self.interval = min(self.interval * 2, 60)
                logger.warning('Controller not reachable (%s), retrying in %ds', e, self.interval)
            except Exception as e:
                logger.error('Error in inform loop: %s', e, exc_info=True)
                self.interval = min(self.interval * 2, 60)
            self._stop.wait(self.interval)

        logger.info('Shutting down gracefully')

    def _handle_signal(self, signum, frame):
        logger.info('Received signal %d, shutting down', signum)
        self.running = False
        self._stop.set()

    def _handle_response(self, response):
        resp_type = response.get('_type', '')

        if resp_type == 'noop':
            self.interval = response.get('interval', self.interval)

        elif resp_type == 'setparam':
            HANDLED_SETPARAM_KEYS = {
                '_type', 'server_time_in_utc', 'blocked_sta', 'mgmt_cfg',
            }
            if self.dhcp_sync.enabled:
                HANDLED_SETPARAM_KEYS = HANDLED_SETPARAM_KEYS | {'system_cfg'}
            for key, value in response.items():
                if key == 'mgmt_cfg':
                    self._parse_mgmt_cfg(value)
                elif key == 'system_cfg' and self.dhcp_sync.enabled:
                    # [openwrt] dhcp_sync_enabled: apply the controller's DHCP pool and reservations
                    try:
                        result = self.dhcp_sync.apply(value)
                        if result.get('changed'):
                            logger.info(
                                'Applied UniFi DHCP configuration: %d reservations, '
                                '%d reservation operations, pool changes=%s',
                                result.get('reservation_count', 0),
                                result.get('operations', 0),
                                ','.join(result.get('pool_changes', [])) or 'none',
                            )
                    except DhcpSyncError as error:
                        logger.error('Rejected UniFi DHCP configuration: %s', error)
                    except Exception:
                        logger.exception('Failed to apply UniFi DHCP configuration')
                if key not in ('_type', 'server_time_in_utc', 'blocked_sta'):
                    self.config.set('provisioned', key, str(value))
                if key not in HANDLED_SETPARAM_KEYS:
                    self._record_unhandled(
                        'setparam', key,
                        {'_type': 'setparam', 'key': key, 'value': value},
                    )
            self._save_config()

        elif resp_type == 'reboot':
            logger.info('Received reboot request from controller (ignored)')

        elif resp_type == 'cmd':
            self._handle_cmd(response)

        elif resp_type == 'upgrade':
            version = response.get('version', '')
            logger.info('Received upgrade request to version %s', version)
            if version and version != self.config.get('gateway', 'firmware'):
                self.config.set(
                    'gateway', 'previous_firmware',
                    self.config.get('gateway', 'firmware'),
                )
                self.config.set('gateway', 'firmware', version)
                self._save_config()
                logger.info('Firmware version updated in config')

        elif resp_type == 'setdefault':
            logger.critical('Controller requested device reset')
            self.config.set('gateway', 'is_adopted', 'False')
            self.config.remove_option('gateway', 'key')
            self.config.set('gateway', 'use_aes_gcm', 'False')
            self._save_config()
            self.running = False

        elif resp_type == 'httperror':
            logger.warning(
                'HTTP error from controller: %s %s',
                response.get('code'), response.get('msg'),
            )

        elif resp_type == 'urlerror':
            logger.error(
                'Connection error to controller, retry in 60s: %s',
                response.get('msg'),
            )
            self.interval = 60

        else:
            logger.warning('Unhandled response type: %s', resp_type)
            self._record_unhandled('response', resp_type, response)

    def _handle_cmd(self, response):
        cmd = response.get('cmd', '')
        logger.info('Received command: %s', cmd)

        if cmd == 'speed-test':
            self._run_speedtest()
        elif cmd == 'set-locate':
            self.config.set('gateway', 'locating', 'True')
            logger.info('Locate mode enabled')
        elif cmd == 'unset-locate':
            self.config.set('gateway', 'locating', 'False')
            logger.info('Locate mode disabled')
        else:
            logger.warning('Unknown command: %s', cmd)
            self._record_unhandled('command', cmd, response)

    def _run_speedtest(self):
        logger.info('Running speed test...')
        try:
            result = subprocess.run(
                ['speedtest-cli', '--json'],
                capture_output=True, timeout=120,
            )
            if result.returncode == 0:
                speedtest_file = './speedtest.json'
                if self.config.has_option('gateway', 'speedtest_file'):
                    speedtest_file = self.config.get('gateway', 'speedtest_file')
                with open(speedtest_file, 'w') as f:
                    f.write(result.stdout.decode('utf-8'))
                logger.info('Speed test complete, results saved')
            else:
                logger.warning(
                    'Speed test failed: %s', result.stderr.decode('utf-8')
                )
        except FileNotFoundError:
            logger.warning('speedtest-cli not installed, cannot run speed test')
        except subprocess.TimeoutExpired:
            logger.warning('Speed test timed out')
        except Exception as e:
            logger.warning('Speed test error: %s', e)

    def _send_broadcast(self, broadcast_index):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 20)
            sock.sendto(
                create_broadcast_message(self.config, broadcast_index),
                ('233.89.188.1', 10001),
            )
            sock.close()
            logger.debug(
                'Sent broadcast #%d from %s',
                broadcast_index, self.config.get('gateway', 'lan_ip'),
            )
        except Exception as e:
            logger.error('Failed to send broadcast: %s', e)

    def quit(self):
        self.running = False

    def _wait_for_lan_mac(self):
        """The inform header carries the LAN MAC. A remote collector learns it from the router, which may
        not be reachable yet: wait for it rather than adopt as 00:00:00:00:00:00 (or crash)."""
        if not isinstance(self.datacollector, RemoteCollector):
            return True  # local collectors read lan_mac from the config, as before
        delay = 5
        while self.running:
            if is_real_mac(self.config.get('gateway', 'lan_mac', fallback='')):
                return True
            logger.warning('LAN MAC not known yet (router API unreachable?), retrying in %ds', delay)
            self._stop.wait(delay)
            delay = min(delay * 2, 60)
            self.datacollector.update()
        return False

    def set_adopt(self, url, key):
        """One adoption request (the set-adopt command)."""
        result = self._request_adoption(url, key)
        if result == 'pending':
            logger.info(
                'Controller has received initial inform, '
                'adopt from GUI and re-run this command'
            )
        elif result not in ('adopted', 'stopped'):
            logger.error(result)

    def _request_adoption(self, url, key):
        """Send one inform as an unadopted device. Returns 'adopted', 'pending' (the controller knows us,
        nobody clicked Adopt yet), 'stopped' (shutting down), or a message saying what went wrong."""
        if self.datacollector is None:
            self._init_collector()
        if not self._wait_for_lan_mac():
            return 'stopped'
        # Prove once that the config can be written: adopting without saving the device key would lose the
        # adoption at the next restart. Not on every try, which can be every few seconds, on flash storage.
        self.config.set('gateway', 'url', url)
        if key:
            self.config.set('gateway', 'key', key)
        if not self._config_writable:
            try:
                self._save_config()
            except OSError as e:
                return 'Not adopting, the device key could not be saved: cannot write %s (%s)' % (CONFIG_FILE, e.strerror)
            self._config_writable = True

        response = self._send_inform(
            create_inform(self.config, self.datacollector)
        )
        logger.debug('Received %s from controller', response)

        if response['_type'] == 'httperror':
            if response['code'] == '404':
                return 'pending'
            if response['code'] == '400':
                return ('Authentication failed -- wrong authkey or '
                        'device removed from controller?')
            return 'HTTP error from controller: %s %s' % (response['code'], response['msg'])

        if response['_type'] == 'urlerror':
            return 'Connection error to controller: %s' % response['msg']

        if response['_type'] == 'setparam':
            if not self.config.getboolean('gateway', 'is_adopted'):
                logger.info('setparam received, device now adopted')
                self.config.set('gateway', 'is_adopted', 'True')

            for k, value in response.items():
                if k == 'mgmt_cfg':
                    self._parse_mgmt_cfg(value)
                if k not in ('_type', 'server_time_in_utc', 'blocked_sta'):
                    self.config.set('provisioned', k, str(value))
            self._save_config()

        if self.config.getboolean('gateway', 'is_adopted'):
            return 'adopted'
        return 'Unexpected answer from controller: %s' % response['_type']

    def _parse_mgmt_cfg(self, data):
        HANDLED_MGMT_KEYS = {
            'cfgversion', 'mgmt_url', 'authkey', 'use_aes_gcm',
            'inform_url', 'stun_url', 'report_crash',
            'capability', 'selfrun_guest_mode', 'led_enabled',
        }
        for row in data.split('\n'):
            if '=' not in row:
                continue
            key, value = row.split('=', 1)
            if key == 'cfgversion':
                self.config.set('provisioned', 'cfgversion', value)
            elif key == 'mgmt_url':
                self.config.set('provisioned', 'mgmt_url', value)
            elif key == 'authkey':
                logger.debug('Updating device authkey from mgmt_cfg')
                self.config.set('provisioned', 'key', value)
                self.config.set('gateway', 'key', value)
            elif key == 'use_aes_gcm':
                if not self.config.getboolean('gateway', 'use_aes_gcm'):
                    self.config.set('gateway', 'use_aes_gcm', 'True')
                    logger.debug('Switching encryption to AES-GCM')
            if key not in HANDLED_MGMT_KEYS:
                self._record_unhandled(
                    'mgmt_cfg', key,
                    {'_type': 'mgmt_cfg', 'key': key, 'value': value},
                )

    def _send_inform(self, data, encryption='CBC'):
        headers = {
            'Accept': '*/*',
            'Content-Type': 'application/x-binary',
            'User-Agent': 'AirControl Agent v1.0',
            'Expect': '100-continue',
        }
        url = self.config.get('gateway', 'url')
        request = urllib.request.Request(
            url, encode_inform(self.config, data, encryption=encryption), headers
        )
        logger.debug('Sending inform to %s', url)
        try:
            response = urllib.request.urlopen(request, timeout=30)
        except urllib.error.HTTPError as e:
            return {'_type': 'httperror', 'code': str(e.code), 'msg': str(e.reason)}
        except urllib.error.URLError as e:
            return {'_type': 'urlerror', 'msg': str(e.reason)}
        return decode_inform(self.config, response.read())

    def _save_config(self):
        # Atomic: a kill mid-write must never leave a truncated config (it holds the adoption key)
        _atomic_write(CONFIG_FILE, self.config.write)


def _atomic_write(path, write):
    """Write a file via a temp file in the same directory + fsync + os.replace, keeping its permissions."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        mode = os.stat(path).st_mode & 0o7777
    except FileNotFoundError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', dir=directory)
    try:
        with os.fdopen(fd, 'w') as f:
            write(f)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description='UniFi Gateway Emulator')
    subparsers = parser.add_subparsers(dest='command')

    subparsers.add_parser('start', help='Start as background daemon')
    subparsers.add_parser('stop', help='Stop the daemon')
    subparsers.add_parser('restart', help='Restart the daemon')
    subparsers.add_parser('run', help='Run in foreground')

    parser_adopt = subparsers.add_parser(
        'set-adopt', help='Send adoption request to controller'
    )
    parser_adopt.add_argument('-s', type=str, help='Controller inform URL')
    parser_adopt.add_argument('-k', type=str, help='Auth key')

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    gw = UnifiGateway()

    if args.command == 'start':
        gw.start()
    elif args.command == 'stop':
        gw.stop()
    elif args.command == 'restart':
        gw.restart()
    elif args.command == 'run':
        gw.run()
    elif args.command == 'set-adopt':
        url = args.s
        if not url and gw.config.has_option('gateway', 'url'):
            url = gw.config.get('gateway', 'url')
        if not url:
            logger.error('No controller URL specified. Use -s <url>')
            sys.exit(1)
        key = args.k
        if not key and gw.config.has_option('provisioned', 'key'):
            key = gw.config.get('provisioned', 'key')
        gw.set_adopt(url, key)


if __name__ == '__main__':
    main()
